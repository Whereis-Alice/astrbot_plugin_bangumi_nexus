"""SQLite 通知队列。采集、去重、入队共用事务，平台回执按目标单独记账。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from typing import Any

from .models import FeedItem, Notification
from .store import Store

CST = timezone(timedelta(hours=8))
JST = timezone(timedelta(hours=9))
MODES = {
    "independent": "各自提醒",
    "calendar": "只收日历",
    "release": "只收订阅",
    "library": "只收入库",
    "evening": "晚间汇总",
}
STATES = {
    "pending": "等待投递",
    "retry": "等待重试",
    "accepted": "平台已接受",
    "review": "待核对",
    "silent": "已静默",
    "digest": "等待汇总",
    "sending": "投递中",
}
MAX_ROUNDS = 5


def event_id(*parts: object) -> str:
    value = json.dumps(parts, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(value.encode()).hexdigest()


def encode(notice: Notification) -> str:
    return json.dumps(asdict(notice), ensure_ascii=False, separators=(",", ":"))


def decode(body: str) -> Notification:
    data = json.loads(body)
    data["lines"] = tuple(data["lines"])
    if "feed_items" in data["payload"]:
        data["payload"]["feed_items"] = [FeedItem(**i) for i in data["payload"]["feed_items"]]
    return Notification(**data)


def fact(
    conn: sqlite3.Connection,
    *,
    umo: str,
    source: str,
    uid: str,
    subject_id: int,
    title: str,
    episode: float,
    original: float = 0,
    revision: int = 1,
    detail: str = "",
    at: float = 0,
) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO episode_facts VALUES(?,?,?,?,?,?,?,?,?,?)",
        (
            umo,
            source,
            uid,
            subject_id,
            title,
            episode,
            original or episode,
            revision,
            detail[:500],
            at or time.time(),
        ),
    )


def preferences(conn: sqlite3.Connection, umo: str) -> dict[str, str]:
    return dict(conn.execute("SELECT key,value FROM session_prefs WHERE umo=?", (umo,)))


def next_slot(timestamp: float, slot: str) -> float:
    current = datetime.fromtimestamp(timestamp, CST)
    hour, minute = map(int, slot.split(":"))
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return target.timestamp()


def disposition(
    prefs: dict[str, str], sid: int, channel: str, kind: str, now: float
) -> tuple[str, str, float]:
    if channel not in {"rss", "watch", "webhook"}:
        return "pending", "", now
    mode = (prefs.get(f"mode:{sid}") if sid else "") or prefs.get("notify_mode", "independent")
    if channel == "watch" and prefs.get("watch_updates") == "0":
        return "silent", "群追番提醒已关闭", now
    if (
        mode == "calendar"
        or (mode == "release" and channel != "rss")
        or (mode == "library" and kind != "rename_complete")
    ):
        return "silent", MODES[mode], now
    if mode == "evening":
        return "digest", "晚间汇总", next_slot(now, prefs.get("evening_time") or "21:00")
    start, end = prefs.get("quiet_start", ""), prefs.get("quiet_end", "")
    clock = datetime.fromtimestamp(now, CST).strftime("%H:%M")
    if (
        start
        and end
        and ((start <= clock < end) if start <= end else (clock >= start or clock < end))
    ):
        return "digest", "免打扰时段合并", next_slot(now, end)
    return "pending", "", now


def enqueue(
    conn: sqlite3.Connection,
    notice: Notification,
    target: str,
    key: str,
    *,
    channel: str,
    owner: str = "",
    source_id: int = 0,
    silent: str = "",
    window: int | None = None,
) -> int:
    """返回新任务或同一失败目标的编号。不会把已成功、待核对的目标再发一次。"""
    now = time.time()
    prev = conn.execute(
        "SELECT id,state,created FROM deliveries WHERE event_key=? AND target=?", (key, target)
    ).fetchone()
    if prev:
        if prev["state"] in {"pending", "retry"}:
            if silent:
                conn.execute(
                    "UPDATE deliveries SET state='silent',reason=?,body='',updated=? WHERE id=?",
                    (silent, now, prev["id"]),
                )
                return 0
            return prev["id"]
        if (
            window is None
            or prev["state"] not in {"accepted", "silent"}
            or now - prev["created"] < window
        ):
            return 0
        conn.execute("UPDATE deliveries SET event_key=event_key||':'||id WHERE id=?", (prev["id"],))
    sid = int(notice.payload.get("subject_id") or 0)
    state, reason, due = disposition(preferences(conn, target), sid, channel, notice.kind, now)
    if silent:
        state, reason = "silent", silent
    row = conn.execute(
        "INSERT INTO deliveries(event_key,target,owner,channel,source_id,subject_id,kind,title,body,state,reason,next_at,created,updated)"
        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            key,
            target,
            owner or target,
            channel,
            source_id,
            sid,
            notice.kind,
            notice.title,
            "" if state == "silent" else encode(notice),
            state,
            reason,
            due,
            now,
            now,
        ),
    )
    return int(row.lastrowid or 0) if state == "pending" else 0


async def enqueue_targets(
    store: Store,
    notice: Notification,
    targets: Iterable[str],
    *,
    window: int,
    channel: str,
    silent: str = "",
    record: bool = False,
    overrides: Mapping[str, Notification] | None = None,
) -> list[int]:
    payload = notice.payload
    sid = int(payload.get("subject_id") or 0)
    ep = float(payload.get("event_episode") or 0)
    source = payload.get("source") or channel
    identity = payload.get("event_id") or (ep if ep else notice.dedup_key())
    key = event_id(
        channel,
        source,
        notice.kind,
        sid or notice.title,
        payload.get("season"),
        identity,
        payload.get("revision", 1),
    )

    def insert(conn: sqlite3.Connection) -> list[int]:
        ids = []
        for target in dict.fromkeys(targets):
            if not target:
                continue
            if record:
                fact(
                    conn,
                    umo=target,
                    source=notice.kind,
                    uid=key,
                    subject_id=sid,
                    title=notice.title,
                    episode=ep,
                    original=float(payload.get("episode") or 0),
                    detail=notice.subtitle,
                )
            queued = enqueue(
                conn,
                (overrides or {}).get(target, notice),
                target,
                key,
                channel=channel,
                window=window,
                silent=silent,
            )
            if queued:
                ids.append(queued)
        return ids

    return await store.atomic(insert)


async def claim(
    store: Store,
    *,
    ids: Sequence[int] | None = None,
    owner: str = "",
    channel: str = "",
    force: bool = False,
    limit: int = 40,
) -> list[dict[str, Any]]:
    now = time.time()

    def work(conn: sqlite3.Connection) -> list[dict[str, Any]]:
        conn.execute(
            "UPDATE deliveries SET state='review',reason='上次投递中断，回执未知',updated=? WHERE state='sending' AND updated<?",
            (now, now - 600),
        )
        clauses = ["state IN ('pending','retry','digest')"]
        args: list[Any] = []
        if ids is not None:
            if not ids:
                return []
            clauses.append("id IN (" + ",".join("?" for _ in ids) + ")")
            args.extend(ids)
        if owner:
            clauses.append("owner=?")
            args.append(owner)
        if channel:
            clauses.append("channel=?")
            args.append(channel)
        if not force:
            clauses.append("next_at<=?")
            args.append(now)
        else:
            clauses.append("state!='digest' OR next_at<=?")
            args.append(now)
        where = " AND ".join(f"({c})" for c in clauses)
        rows = [
            dict(row)
            for row in conn.execute(
                f"SELECT * FROM deliveries WHERE {where} ORDER BY next_at,id LIMIT ?",
                (*args, limit),
            )
        ]
        # 排队期间可能切换群模式、单番规则或免打扰时间。对已到点的汇总
        # 只检查静默规则，不能每次领取都把它顺延到明晚。
        ready = []
        settings = {}
        for row in rows:
            target = row["target"]
            if target not in settings:
                settings[target] = preferences(conn, target)
            state, reason, due = disposition(
                settings[target], row["subject_id"], row["channel"], row["kind"], now
            )
            if state == "silent" or (state == "digest" and row["state"] != "digest"):
                conn.execute(
                    "UPDATE deliveries SET state=?,reason=?,updated=?,next_at=?,body=CASE WHEN ?='silent' THEN '' ELSE body END WHERE id=?",
                    (state, reason, now, due, state, row["id"]),
                )
                continue
            ready.append(row)
        conn.executemany(
            "UPDATE deliveries SET state='sending',attempts=attempts+1,updated=? WHERE id=?",
            [(now, row["id"]) for row in ready],
        )
        return ready

    return await store.atomic(work)


async def finish(
    store: Store,
    rows: Sequence[dict[str, Any]],
    accepted: bool,
    *,
    unknown: bool = False,
    reason: str = "",
    silent: bool = False,
) -> None:
    now = time.time()

    def work(conn: sqlite3.Connection) -> None:
        for row in rows:
            attempts = row["attempts"] + 1
            state = "accepted" if accepted else ("digest" if row["state"] == "digest" else "retry")
            note = reason
            if silent:
                state = "silent"
            elif unknown:
                state, note = "review", "平台回执未知，请先核对群消息"
            elif not accepted and attempts >= MAX_ROUNDS:
                state, note = "review", "多次投递失败，请检查目标后重试"
            elif not accepted:
                note = note or "平台未接受，稍后再试"
            retry = now + min(3600, 60 * 2 ** min(6, attempts - 1))
            conn.execute(
                "UPDATE deliveries SET state=?,reason=?,updated=?,next_at=?,body=CASE WHEN ? IN ('accepted','silent') THEN '' ELSE body END WHERE id=? AND state='sending'",
                (state, note, now, retry if state in {"retry", "digest"} else 0, state, row["id"]),
            )

    await store.atomic(work)


async def history(store: Store, umo: str, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
    return await store.query(
        "SELECT id,owner,target,channel,source_id,subject_id,kind,title,state,reason,attempts,next_at,created,updated "
        "FROM deliveries WHERE (owner=? OR target=?) AND instr(lower(title),lower(?))>0 ORDER BY id DESC LIMIT ?",
        (umo, umo, query.strip(), min(200, limit)),
    )


async def manual_retry(store: Store, umo: str, row_id: int) -> bool:
    return bool(
        await store.execute(
            "UPDATE deliveries SET state='pending',next_at=0,reason='手动重试',attempts=0 "
            "WHERE id=? AND target=? AND state IN ('retry','review') AND body!=''",
            (row_id, umo),
        )
    )
