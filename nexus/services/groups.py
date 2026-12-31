"""分群设置、群名缓存与下载事件筛选。UMO（包含实例 ID）始终用作存储键。"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
from collections.abc import Mapping
from typing import Any

from ..journal import MODES, preferences
from ..models import Notification
from ..render import theme_keys
from .base import Deps
from .identity import precise_match

GROUP_DEFAULTS = {
    "watch_updates": "1",
    "today_enabled": "0",
    "today_time": "08:30",
    "notify_mode": "independent",
    "evening_time": "21:00",
    "quiet_start": "",
    "quiet_end": "",
    "webhook_mode": "inherit",
    "webhook_selection": "[]",
    "card_theme": "",
    "card_renderer": "",
    "group_alias": "",
    "daily_digest": "",
    "push_target": "",
    "feed_excludes": "",
}
DOWNLOAD_MODES = {"inherit", "off", "all", "watching", "selected"}


def display(umo: str, name: str = "") -> str:
    parts = umo.split(":", 2)
    if len(parts) != 3:
        return name or umo
    _, kind, ident = parts
    return f"{name.strip() or ('群聊' if kind == 'GroupMessage' else '私聊')}（{ident}）"


def selection(raw: str) -> list[dict[str, Any]]:
    try:
        values = json.loads(raw)
        if not isinstance(values, list):
            return []
        return [
            {"id": max(0, int(v.get("id") or 0)), "title": str(v.get("title") or "").strip()[:180]}
            for v in values[:300]
            if isinstance(v, dict) and (v.get("id") or v.get("title"))
        ]
    except (TypeError, ValueError):
        return []


def group_values(raw: dict[str, str]) -> dict[str, Any]:
    data = {
        **GROUP_DEFAULTS,
        **{k: v for k, v in raw.items() if k in GROUP_DEFAULTS or k.startswith("mode:")},
    }
    data["webhook_selection"] = selection(data["webhook_selection"])
    return data


async def configure(deps: Deps, umo: str, patch: Mapping[str, Any]) -> dict[str, Any]:
    if not umo or not isinstance(patch, Mapping):
        raise ValueError("请先选择群聊")
    updated = {}
    for key, value in patch.items():
        text = str(value).strip()
        if key in {"watch_updates", "today_enabled", "daily_digest"}:
            text = "1" if value in {True, "1", "true", "on"} else "0"
        elif key in {"quiet_start", "quiet_end", "today_time", "evening_time"}:
            if (text or not key.startswith("quiet")) and not re.fullmatch(
                r"(?:[01]\d|2[0-3]):[0-5]\d", text
            ):
                raise ValueError("请使用 24 小时时间，如 08:30")
        elif key == "notify_mode" or re.fullmatch(r"mode:[1-9]\d*", key):
            if text not in MODES and not (key.startswith("mode:") and not text):
                raise ValueError("未知提醒方式")
        elif key == "webhook_mode":
            if text not in DOWNLOAD_MODES:
                raise ValueError("未知的下载接收范围")
        elif key == "webhook_selection":
            if not isinstance(value, list) or len(value) > 300:
                raise ValueError("请提交作品列表，最多 300 部")
            cleaned = selection(json.dumps(value))
            if len(cleaned) != len(value):
                raise ValueError("每部作品至少需要一个名称或条目编号")
            text = json.dumps(cleaned, ensure_ascii=False)
        elif (key == "card_theme" and (not text or text in theme_keys())) or (
            key == "card_renderer" and text in {"", "auto", "html", "raster", "text", "t2i"}
        ):
            pass
        elif key == "group_alias":
            text = text[:80]
        else:
            raise ValueError("不支持的群设置")
        updated[key] = text

    def apply(conn: sqlite3.Connection) -> dict[str, Any]:
        raw = {**preferences(conn, umo), **updated}
        if bool(raw.get("quiet_start")) != bool(raw.get("quiet_end")):
            raise ValueError("免打扰时间需要同时设置起点和终点")
        if raw.get("webhook_mode") == "selected" and not selection(
            raw.get("webhook_selection", "")
        ):
            raise ValueError("请选择至少一部作品，或将下载接收范围改为关闭")
        conn.executemany(
            "INSERT OR REPLACE INTO session_prefs VALUES(?,?,?)",
            [(umo, k, v) for k, v in updated.items()],
        )
        return group_values(raw)

    return await deps.store.atomic(apply)


async def download_allowed(
    deps: Deps, umo: str, notice: Notification, *, fixed: bool | None = None
) -> bool:
    mode = await deps.store.get_pref(umo, "webhook_mode", "inherit")
    if mode == "inherit":
        if fixed is None:
            from .notifier import Notifier

            fixed = umo in Notifier(deps).resolve_targets(deps.conf.webhook_targets)
        return fixed
    if mode == "all":
        return True
    if mode == "off" or notice.kind == "rss_error":
        return False
    sid = int(notice.payload.get("subject_id") or 0)
    if mode == "watching" and deps.conf.webhook_notify_watchers:
        candidates = [
            (item.subject_id, item.title)
            for item in await deps.store.list_watch(umo, status="watching")
        ]
    elif mode == "selected":
        candidates = [
            (item["id"], item["title"])
            for item in selection(await deps.store.get_pref(umo, "webhook_selection"))
        ]
    else:
        return False
    return any(precise_match(sid, notice.title, i, t) for i, t in candidates)


class GroupDirectory:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self.refreshed = 0.0
        self.lock = asyncio.Lock()

    async def names(self, *, refresh: bool = False) -> dict[str, str]:
        async with self.lock:
            if refresh or not self.refreshed or time.monotonic() - self.refreshed > 900:
                manager = getattr(self.deps.context, "platform_manager", None)
                platforms = getattr(manager, "platform_insts", ()) or ()
                await asyncio.gather(*(self._read(platform) for platform in platforms))
                self.refreshed = time.monotonic()
        return {
            row["umo"]: row["name"]
            for row in await self.deps.store.query("SELECT * FROM group_directory")
        }

    async def _read(self, platform: Any) -> None:
        try:
            meta = platform.meta()
            getter = getattr(platform, "get_group_list", None)
            if not getter and meta.name == "aiocqhttp":
                getter = platform.get_client().get_group_list
            if not getter:
                return
            groups = await asyncio.wait_for(getter(), timeout=5)
            if isinstance(groups, dict):
                groups = groups.get("data") or []
            values = []
            for item in groups:
                if isinstance(item, dict):
                    gid = item.get("group_id") or item.get("id")
                    name = item.get("group_name") or item.get("name")
                else:
                    gid, name = getattr(item, "group_id", None), getattr(item, "group_name", None)
                if gid and name:
                    values.append((f"{meta.id}:GroupMessage:{gid}", str(name)[:120], time.time()))
            if values:
                await self.deps.store.atomic(
                    lambda c: (
                        c.executemany(
                            "INSERT OR REPLACE INTO group_directory VALUES(?,?,?)", values
                        ).rowcount
                    )
                )
        except Exception as error:  # noqa: BLE001
            self.deps.activity.warn("groups", f"群名刷新失败，沿用缓存 · {type(error).__name__}")
