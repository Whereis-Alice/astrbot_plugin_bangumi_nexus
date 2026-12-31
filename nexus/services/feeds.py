"""单次 RSS 快照的事务处理。网络访问在进入事务之前完成。"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Sequence

from .. import journal
from ..config import NexusConfig
from ..dedup import dedupe_releases, episode_number, revision, series_key
from ..models import FeedItem, Notification, Subscription


def peak_episode(items: Sequence[FeedItem]) -> int:
    return max((int(n) for item in items if (n := episode_number(item.title)).isdigit()), default=0)


def merge_prior(
    fresh: list[FeedItem], known: dict[tuple[str, str], int]
) -> tuple[list[FeedItem], list[tuple[str, str, int, str]]]:
    keep = []
    rows = []
    for item in fresh:
        episode = episode_number(item.title)
        if episode:
            key = (series_key(item.title), episode)
            rev = revision(item.title)
            if known.get(key, 0) >= rev:
                continue
            known[key] = rev
            rows.append((*key, rev, item.title))
        keep.append(item)
    return keep, rows


def collect(
    conn: sqlite3.Connection,
    sub: Subscription,
    matched: Sequence[FeedItem],
    conf: NexusConfig,
    *,
    cover: str = "",
    baseline_only: bool = False,
    episode_map: dict[int, int] | None = None,
    filtered: int = 0,
) -> tuple[str, Notification] | None:
    # 同步期间可能已换源、改绑、停用或退订。绝不把旧源结果写回新源。
    row = conn.execute(
        "SELECT * FROM subscriptions WHERE id=? AND umo=? AND url=? AND subject_id=? AND enabled=1",
        (sub.id, sub.umo, sub.url, sub.subject_id),
    ).fetchone()
    if not row:
        return None
    now = time.time()
    prefs = journal.preferences(conn, sub.umo)
    target = prefs.get("push_target") or sub.umo
    first = not conn.execute(
        "SELECT 1 FROM feed_baseline WHERE sub_id=? AND url=?", (sub.id, sub.url)
    ).fetchone()
    conn.execute("INSERT OR REPLACE INTO feed_baseline VALUES(?,?,?)", (sub.id, sub.url, now))
    conn.execute(
        "UPDATE subscriptions SET last_checked=?,last_item=?,error='' WHERE id=?",
        (now, matched[0].title if matched else row["last_item"], sub.id),
    )
    fresh = []
    for item in matched:
        added = conn.execute(
            "INSERT OR IGNORE INTO push_history(uid,umo,at) VALUES(?,?,?)", (item.uid, sub.umo, now)
        ).rowcount
        if added:
            fresh.append(item)
        else:
            conn.execute(
                "UPDATE push_history SET at=? WHERE umo=? AND uid=?", (now, sub.umo, item.uid)
            )
        if conf.rss_auto_progress and (added or first):
            raw = peak_episode([item])
            ep = (episode_map or {}).get(raw, raw)
            journal.fact(
                conn,
                umo=sub.umo,
                uid=journal.event_id(sub.id, item.uid),
                source="rss_update",
                subject_id=sub.subject_id,
                title=sub.name,
                episode=ep,
                original=raw,
                revision=revision(item.title),
                detail=item.title,
                at=item.published_ts,
            )
    reason = ""
    if baseline_only or (first and conf.rss_first_poll_silent):
        reason = "首次成功，已静默建立基线"
    elif not fresh:
        reason = f"已过滤 {filtered} 条，暂无新资源" if filtered else "暂无新资源"
    merged = carried = 0
    if conf.rss_episode_dedup and fresh:
        outcome = dedupe_releases(fresh, prefer=conf.rss_episode_prefer)
        merged = outcome.merged
        fresh = list(outcome.kept)
        window = conf.rss_episode_dedup_window_hours
        if window:
            known = {
                (r["series_key"], r["episode"]): r["revision"]
                for r in conn.execute(
                    "SELECT * FROM episode_history WHERE umo=? AND sub_id=? AND at>=?",
                    (sub.umo, sub.id, now - window * 3600),
                )
            }
            before = len(fresh)
            fresh, rows = merge_prior(fresh, known)
            carried = before - len(fresh)
            conn.executemany(
                "INSERT OR REPLACE INTO episode_history VALUES(?,?,?,?,?,?,?)",
                [
                    (sub.umo, sub.id, series, episode, rev, title[:300], now)
                    for series, episode, rev, title in rows
                ],
            )
            if not fresh and not reason:
                reason = f"同集版本已合并 {carried} 条"
    if reason:
        key = journal.event_id("rss-log", sub.id, sub.url, reason, int(now // 86400))
        journal.enqueue(
            conn,
            Notification("rss_update", sub.name, payload={"subject_id": sub.subject_id}),
            target,
            key,
            channel="rss",
            owner=sub.umo,
            source_id=sub.id,
            silent=reason,
        )
        return None
    limited = fresh[: max(1, conf.rss_max_items_per_poll)]
    hidden = len(fresh) - len(limited)
    lines = [i.title for i in limited]
    if hidden:
        lines.append(f"另有 {hidden} 条，完整记录见群管理页")
    if merged or carried:
        lines.append(f"已合并同集的 {merged + carried} 个版本")
    peak = peak_episode(fresh)
    notification = Notification(
        "rss_update",
        sub.name,
        lines=tuple(lines),
        subtitle=f"{len(fresh)} 条新资源" + (f" · 另有 {hidden} 条见管理页" if hidden else ""),
        link=limited[0].link,
        cover=cover,
        payload={
            "feed_items": limited,
            "subscription": sub.name,
            "subject_id": sub.subject_id,
            "hidden": hidden,
            "merged": merged,
            "carried": carried,
            "episode": (episode_map or {}).get(peak, peak),
        },
    )
    key = journal.event_id("rss", sub.id, sorted(i.uid for i in fresh))
    queued = journal.enqueue(
        conn, notification, target, key, channel="rss", owner=sub.umo, source_id=sub.id
    )
    return (target, notification) if queued else None


def failed(
    conn: sqlite3.Connection, sub: Subscription, detail: str, notify: bool
) -> tuple[str, Notification] | None:
    now = time.time()
    row = conn.execute(
        "SELECT error FROM subscriptions WHERE id=? AND url=? AND enabled=1", (sub.id, sub.url)
    ).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE subscriptions SET last_checked=?,error=? WHERE id=?", (now, detail[:300], sub.id)
    )
    if row["error"]:
        return None
    target = journal.preferences(conn, sub.umo).get("push_target") or sub.umo
    notice = Notification(
        "rss_error", sub.name, subtitle="订阅暂时不可用", lines=("将在下一轮重试，详情见管理页。",)
    )
    key = journal.event_id("rss_error", sub.id, now)
    queued = journal.enqueue(
        conn,
        notice,
        target,
        key,
        channel="rss",
        owner=sub.umo,
        source_id=sub.id,
        silent="" if notify else "拉取失败，群提醒已关闭",
    )
    return (target, notice) if queued else None
