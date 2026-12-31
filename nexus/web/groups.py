"""按选中会话管理作品、日程、收件范围与可逆的数据校正。"""

from __future__ import annotations

import asyncio
import itertools
import json
import sqlite3
import time
from collections import defaultdict
from collections.abc import Mapping
from typing import Any

from .. import journal
from ..services.base import Deps
from ..services.delivery import drain
from ..services.groups import configure, group_values
from ..sources.mikan import feed_ids

TABLES = {"watch": "watchlist", "sub": "subscriptions"}
EDITABLE = {
    "watch": {
        "progress",
        "status",
        "total",
        "note",
        "score",
        "subject_id",
        "title",
        "weekday",
        "cover",
    },
    "sub": {"subject_id", "url", "enabled"},
}
STAGES = {
    "airing": "放送",
    "rss_update": "资源",
    "download_complete": "下载",
    "rename_complete": "入库",
    "anirss": "下载器",
}


def checked_row(conn: sqlite3.Connection, umo: str, category: str, row_id: int) -> dict[str, Any]:
    table = TABLES[category]
    row = conn.execute(f"SELECT * FROM {table} WHERE id=? AND umo=?", (row_id, umo)).fetchone()
    if not row:
        raise ValueError("所选群里找不到这条记录，请刷新")
    return dict(row)


def change(
    conn: sqlite3.Connection,
    umo: str,
    category: str,
    row_id: int,
    fields: dict[str, Any],
    *,
    expected: dict[str, Any] | None = None,
    record: bool = True,
) -> int:
    row = checked_row(conn, umo, category, row_id)
    if not fields or not set(fields) <= EDITABLE[category]:
        raise ValueError("无效的修改字段")
    if expected and any(row.get(k) != v for k, v in expected.items()):
        raise ValueError("预览后数据已修改，请重新核对")
    if (
        category == "watch"
        and fields.get("subject_id")
        and conn.execute(
            "SELECT 1 FROM watchlist WHERE umo=? AND subject_id=? AND id!=?",
            (umo, fields["subject_id"], row_id),
        ).fetchone()
    ):
        raise ValueError("本群已有此条目，不能自动合并")
    before = {k: row[k] for k in fields}
    if before == fields:
        return 0
    updates = dict(fields)
    if category == "watch":
        updates["updated_at"] = time.time()
    assignments = ",".join(f"{k}=?" for k in updates)
    try:
        conn.execute(
            f"UPDATE {TABLES[category]} SET {assignments} WHERE id=? AND umo=?",
            (*updates.values(), row_id, umo),
        )
    except sqlite3.IntegrityError as error:
        raise ValueError("本群已有同名条目，未更改") from error
    if "subject_id" in fields and before["subject_id"] != fields["subject_id"]:
        conn.execute(
            "UPDATE deliveries SET state='silent',reason='资料已重新关联' WHERE owner=? AND channel=? AND source_id=? AND state IN ('pending','digest','retry')",
            (umo, "watch" if category == "watch" else "rss", row_id),
        )
    if not record:
        return 0
    return int(
        conn.execute(
            "INSERT INTO audit_changes(umo,category,row_id,before_json,after_json,at) VALUES(?,?,?,?,?,?)",
            (umo, category, row_id, json.dumps(before), json.dumps(fields), time.time()),
        ).lastrowid
        or 0
    )


def undo(conn: sqlite3.Connection, umo: str, audit_id: int) -> None:
    row = conn.execute(
        "SELECT * FROM audit_changes WHERE id=? AND umo=? AND undone=0", (audit_id, umo)
    ).fetchone()
    if not row:
        raise ValueError("找不到可撤销的修改")
    change(
        conn,
        umo,
        row["category"],
        row["row_id"],
        json.loads(row["before_json"]),
        expected=json.loads(row["after_json"]),
        record=False,
    )
    conn.execute("UPDATE audit_changes SET undone=1 WHERE id=?", (audit_id,))


class GroupAdmin:
    def __init__(self, deps: Deps, wiring: Any) -> None:
        self.deps = deps
        self.wiring = wiring

    async def view(self, umo: str) -> dict[str, Any]:
        if not umo:
            raise ValueError("请选择一个群")
        store = self.deps.store
        raw = await store.query("SELECT key,value FROM session_prefs WHERE umo=?", (umo,))
        rules = group_values({r["key"]: r["value"] for r in raw})
        watches, subs = await asyncio.gather(store.list_watch(umo), store.list_subscriptions(umo))
        works: dict[str, Any] = {}

        def work(sid: int, title: str) -> dict[str, Any]:
            key = str(sid) if sid else "title:" + title
            return works.setdefault(
                key,
                {
                    "id": sid,
                    "title": title,
                    "watch": None,
                    "subscriptions": [],
                    "stages": {},
                    "issues": [],
                },
            )

        for item in watches:
            entry = work(item.subject_id, item.title)
            entry["watch"] = {
                "id": item.id,
                "status": item.status,
                "label": item.status_label,
                "progress": item.progress,
                "total": item.total,
                "cover": item.cover,
            }
            if item.total and item.progress > item.total:
                entry["issues"].append(f"历史进度 {item.progress_label}，请核对总集数")
            if not item.subject_id:
                entry["issues"].append("追番缺少 Bangumi 编号")
        for sub in subs:
            entry = work(sub.subject_id, sub.name)
            mid, gid = feed_ids(sub.url)
            entry["subscriptions"].append(
                {
                    "id": sub.id,
                    "name": sub.name,
                    "enabled": sub.enabled,
                    "mikan": mid,
                    "group": gid,
                    "error": sub.error,
                }
            )
            if sub.error:
                entry["issues"].append("订阅最近一次拉取失败")
            if any(
                i.title == sub.name
                and i.subject_id
                and sub.subject_id
                and i.subject_id != sub.subject_id
                for i in watches
            ):
                entry["issues"].append("同名订阅与追番指向不同条目")
        entries = await store.query(
            "SELECT subject_id,title,source,episode,original,revision,at,detail FROM episode_facts WHERE umo=? ORDER BY at DESC",
            (umo,),
        )
        collected = defaultdict(set)
        for row in entries:
            sid, source, ep = row["subject_id"], row["source"], row["episode"]
            key = str(sid) if sid else "title:" + row["title"]
            if key not in works and source in {"airing", "rss_update"}:
                continue
            entry = work(sid, row["title"])
            stage = entry["stages"].setdefault(
                source,
                {"label": STAGES.get(source, source), "peak": 0, "at": row["at"], "missing": []},
            )
            if ep > 0 and float(ep).is_integer():
                stage["peak"] = max(stage["peak"], int(ep))
                collected[(key, source)].add(int(ep))
        for (key, source), numbers in collected.items():
            if len(numbers) > 1 and source != "anirss":
                gap = []
                ordered = sorted(numbers)
                for low, high in itertools.pairwise(ordered):
                    gap.extend(range(low + 1, min(high, low + 9)))
                    if len(gap) >= 8:
                        break
                works[key]["stages"][source]["missing"] = gap[:8]
        records = [
            r for r in await journal.history(store, umo, limit=120) if r["channel"] != "personal"
        ]
        changes = await store.query(
            "SELECT id,category,row_id,at FROM audit_changes WHERE umo=? AND undone=0 ORDER BY id DESC LIMIT 10",
            (umo,),
        )
        return {
            "umo": umo,
            "settings": rules,
            "items": list(works.values()),
            "history": records,
            "changes": changes,
            "states": journal.STATES,
            "modes": journal.MODES,
            "webhook_enabled": self.deps.conf.webhook_enabled,
            "watchers_enabled": self.deps.conf.webhook_notify_watchers,
            "fixed": umo in self.wiring.notifier.resolve_targets(self.deps.conf.webhook_targets),
            "calendar": umo in self.wiring.notifier.resolve_targets(self.deps.conf.push_targets),
            "target": rules.get("push_target") or umo,
            "personal_reports": (
                await store.query("SELECT COUNT(*) AS n FROM weekly_targets WHERE umo=?", (umo,))
            )[0]["n"],
        }

    async def action(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        umo = str(payload.get("umo") or "").strip()
        if not umo:
            raise ValueError("请选择一个群")
        op = str(payload.get("op") or "")
        store = self.deps.store
        row_id = int(payload.get("id") or 0)
        if op == "save":
            return {
                "ok": True,
                "settings": await configure(self.deps, umo, payload.get("patch") or {}),
            }
        if op == "undo":
            await store.atomic(lambda c: undo(c, umo, row_id))
            return {"ok": True}
        if op == "retry":
            if not await journal.manual_retry(store, umo, row_id):
                raise ValueError("目标已改变或不需要重试")
            sent = await drain(self.deps, self.wiring.notifier, ids=[row_id])
            return {"ok": True, "sent": sent}
        if op == "facts":
            title = str(payload.get("title") or "")
            rows = await store.query(
                "SELECT source,episode,original,revision,detail,at FROM episode_facts WHERE umo=? AND subject_id=? AND (?!=0 OR title=?) ORDER BY at DESC LIMIT 200",
                (umo, row_id, row_id, title),
            )
            return {"items": rows}
        if op == "verify":
            return {"items": await self.verify(umo)}
        if op in {"preview", "rebind"}:
            category = str(payload.get("category") or "")
            sid = int(payload.get("subject_id") or 0)
            if category not in TABLES or sid <= 0:
                raise ValueError("请填写目标 Bangumi 条目编号")
            row = await store.atomic(lambda c: checked_row(c, umo, category, row_id))
            subject = await self.deps.hub.bangumi.subject(sid)
            if not subject or subject.type != 2 or subject.id != sid:
                raise ValueError("未查到目标动画条目")
            fields = {"subject_id": subject.id}
            if category == "watch":
                fields.update(
                    title=subject.display_name,
                    total=subject.total_episodes or row["total"],
                    cover=subject.image or row["cover"],
                    weekday=subject.air_weekday or row["weekday"],
                )
            before = {k: row[k] for k in fields}
            expected = {
                **before,
                **{k: row[k] for k in ("url", "name", "progress", "status") if k in row},
            }
            token = journal.event_id(umo, category, row_id, expected, fields)
            if op == "preview":
                return {
                    "before": before,
                    "after": fields,
                    "token": token,
                    "name": subject.display_name,
                    "title": row.get("title") or row.get("name"),
                    "type": subject.platform,
                    "year": subject.air_date[:4],
                    "total": subject.total_episodes,
                    "progress": row.get("progress"),
                }
            if payload.get("token") != token:
                raise ValueError("资料已更改，请重新预览")
            audit = await store.atomic(
                lambda c: change(c, umo, category, row_id, fields, expected=expected)
            )
            return {"ok": True, "undo": audit}
        raise ValueError("未知的群操作")

    async def verify(self, umo: str) -> list[dict[str, Any]]:
        gate = asyncio.Semaphore(3)

        async def inspect_sub(sub: Any) -> dict[str, Any]:
            mid, _ = feed_ids(sub.url)
            external = 0
            if mid:
                async with gate:
                    try:
                        external = await asyncio.wait_for(
                            self.deps.hub.mikan.subject_id(mid), timeout=12
                        )
                    except Exception:  # noqa: BLE001
                        pass
            return {
                "id": sub.id,
                "name": sub.name,
                "subject_id": sub.subject_id,
                "mikan": mid,
                "external": external,
                "result": "未核实"
                if not external
                else ("一致" if external == sub.subject_id else "待核对"),
            }

        return list(
            await asyncio.gather(
                *(inspect_sub(i) for i in await self.deps.store.list_subscriptions(umo))
            )
        )
