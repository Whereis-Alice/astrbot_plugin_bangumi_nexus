"""异步发送，明确区分失败、结果不明和平台接受。"""

from __future__ import annotations

import asyncio
from collections import defaultdict
from typing import Any

from .. import journal
from ..models import Notification
from .base import Deps


class ReceiptUnknown(Exception):
    """已调用平台发送接口，但无法确定平台是否接受。"""


def _summary(rows: list[dict[str, Any]]) -> Notification:
    lines = []
    for row in rows:
        item = journal.decode(row["body"])
        episode = item.payload.get("event_episode") or item.payload.get("episode")
        mark = f"第 {episode:g} 集" if isinstance(episode, (float, int)) and episode else ""
        lines.append(" · ".join(dict.fromkeys(s for s in (item.title, mark, item.subtitle) if s)))
    return Notification(
        "digest", "追番动态汇总", lines=tuple(lines), subtitle=f"共 {len(lines)} 条动态"
    )


async def drain(
    deps: Deps,
    notifier: Any,
    *,
    ids: list[int] | None = None,
    owner: str = "",
    channel: str = "",
    force: bool = False,
    persona: bool | None = None,
) -> int:
    if ids == []:
        return 0
    store = deps.store
    rows = await journal.claim(
        store,
        ids=ids,
        owner=owner,
        channel=channel,
        force=force,
        limit=min(len(ids), 500) if ids else 60,
    )
    groups = defaultdict(list)
    for row in rows:
        groups[(row["target"], 0 if row["state"] == "digest" else row["id"])].append(row)
    gate = asyncio.Semaphore(deps.conf.send_concurrency)

    async def send(batch: list[dict[str, Any]]) -> bool:
        async with gate:
            sendable = []
            for row in batch:
                muted = await _muted(deps, row)
                if muted:
                    await journal.finish(store, [row], False, silent=True, reason=muted)
                else:
                    sendable.append(row)
            if not sendable:
                return False
            target = sendable[0]["target"]
            try:
                item = (
                    _summary(sendable) if len(sendable) > 1 else journal.decode(sendable[0]["body"])
                )
                if persona is None and item.kind not in {
                    "personal_week",
                    "watch_today",
                    "rss_error",
                    "digest",
                }:
                    accepted = await notifier.send(item, target)
                else:
                    accepted = await notifier.send(item, target, persona=bool(persona))
            except ReceiptUnknown:
                await journal.finish(store, sendable, False, unknown=True)
                return False
            except Exception as error:  # noqa: BLE001 - 一个目标的故障不能中断其它群
                deps.activity.warn("notify", f"生成通知失败 · {type(error).__name__}")
                accepted = False
            await journal.finish(store, sendable, accepted)
            return bool(accepted)

    return sum(await asyncio.gather(*(send(group) for group in groups.values())))


async def _muted(deps: Deps, row: dict[str, Any]) -> str:
    conf, store, kind = deps.conf, deps.store, row["kind"]
    if kind == "rss_error" and not conf.rss_error_notify:
        return "订阅故障提醒已关闭"
    if row["channel"] == "rss":
        found = await store.query(
            "SELECT enabled,subject_id,error FROM subscriptions WHERE id=? AND umo=?",
            (row["source_id"], row["owner"]),
        )
        if not found or not found[0]["enabled"]:
            return "已退订或暂停"
        if kind == "rss_error" and not found[0]["error"]:
            return "订阅已恢复"
        if row["subject_id"] and row["subject_id"] != found[0]["subject_id"]:
            return "条目关联已更改"
        if (await store.get_pref(row["owner"], "push_target") or row["owner"]) != row["target"]:
            return "收件目标已更改"
    if row["channel"] == "watch":
        found = await store.query(
            "SELECT 1 FROM watchlist WHERE id=? AND umo=? AND (status='watching' OR (?='sequel' AND status='finished'))",
            (row["source_id"], row["target"], kind),
        )
        if (
            not found
            or not conf.watch_updates_enabled
            or await store.get_pref(row["target"], "watch_updates") == "0"
        ):
            return "已停止追番或关闭提醒"
        if kind == "sequel" and not conf.sequel_enabled:
            return "续季提醒已关闭"
    if kind == "watch_today" and await store.get_pref(row["target"], "today_enabled") != "1":
        return "今日追番表已关闭"
    if row["channel"] == "personal":
        targets = await store.query(
            "SELECT member FROM weekly_targets WHERE umo=?", (row["target"],)
        )
        if not any(journal.event_id(t["member"]) == row["owner"] for t in targets):
            return "周报已关闭"
    if row["channel"] == "webhook":
        from .groups import download_allowed
        from .webhook import fold_event

        if kind in {
            fold_event(str(value).strip()) or str(value).strip().lower()
            for value in conf.webhook_silent_kinds
        }:
            return "下载事件已设置为静默"
        if not conf.webhook_enabled or not await download_allowed(
            deps, row["target"], journal.decode(row["body"])
        ):
            return "下载接收范围已更改"
    return ""
