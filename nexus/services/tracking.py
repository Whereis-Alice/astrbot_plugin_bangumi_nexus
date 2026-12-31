"""群追番放送监测与一次性日程。只看正片分集，绝不以 RSS 或下载代替放送。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from .. import journal
from ..journal import CST, JST
from ..models import DataItem, Episode, Notification, WatchItem
from ..render import build_notice_card
from ..titles import parse_broadcast
from .airing import _broadcast_date, exact_date
from .base import Deps, Reply, make_card, style_for
from .delivery import drain
from .groups import configure


@dataclass(frozen=True)
class Showing:
    episode: Episode
    day: date
    when: datetime | None

    @property
    def key(self) -> str:
        return str(self.episode.id) if self.episode.id else f"n{self.episode.number:g}"

    def due(self, now: datetime) -> bool:
        # 缺少时刻时，待放送日结束才标记，不能在当天零点提前通知。
        return self.when <= now if self.when else self.day < now.date()


def schedule(episodes: list[Episode], data: DataItem | None) -> list[Showing]:
    slot = parse_broadcast(data.broadcast) if data else None
    result = []
    for ep in episodes:
        stamp = exact_date(ep.airdate)
        if not stamp or not ep.number or not float(ep.number).is_integer():
            continue
        day = _broadcast_date(stamp, data)
        moment = None
        if slot and (day.isoweekday() == slot.air_weekday or slot.interval_days == 1):
            clock = slot.start.astimezone(JST).timetz()
            moment = datetime.combine(day, clock).astimezone(CST)
            day = moment.date()
        result.append(Showing(ep, day, moment))
    return result


def _advance(
    conn: sqlite3.Connection, watch: WatchItem, episodes: list[Showing], now: datetime
) -> int:
    valid = conn.execute(
        "SELECT 1 FROM watchlist WHERE id=? AND umo=? AND subject_id=? AND status='watching'",
        (watch.id, watch.umo, watch.subject_id),
    ).fetchone()
    if not valid:
        return 0
    baseline = conn.execute(
        "SELECT * FROM air_baseline WHERE watch_id=? AND subject_id=?", (watch.id, watch.subject_id)
    ).fetchone()
    known = set(json.loads(baseline["known"])) if baseline else set()
    floor = (
        max(
            date.fromisoformat(baseline["last_day"]) - timedelta(days=1),
            now.date() - timedelta(days=7),
        )
        if baseline
        else now.date()
    )
    aired = [i for i in episodes if i.due(now)]
    fresh = []
    for show in aired:
        if show.key in known:
            continue
        ep = show.episode
        journal.fact(
            conn,
            umo=watch.umo,
            source="airing",
            uid=journal.event_id(watch.subject_id, show.key),
            subject_id=watch.subject_id,
            title=watch.title,
            episode=ep.number,
            original=ep.sort,
            at=(show.when or datetime.combine(show.day, datetime.min.time(), CST)).timestamp(),
            detail=show.day.isoformat(),
        )
        if baseline and show.day >= floor:
            fresh.append(show)
        known.add(show.key)
    conn.execute(
        "INSERT OR REPLACE INTO air_baseline VALUES(?,?,?,?)",
        (watch.id, watch.subject_id, now.date().isoformat(), json.dumps(sorted(known))),
    )
    if not fresh:
        return 0
    numbers = "、".join(f"{i.episode.number:g}" for i in fresh)
    label = f"第 {numbers} 集"
    summary = f"{label} · 正片放送更新"
    info = f"放送记录 · {fresh[-1].day:%Y-%m-%d}"
    notice = Notification(
        "airing",
        watch.title,
        subtitle=summary,
        lines=(info, "来源 · Bangumi 正片分集"),
        cover=watch.cover,
        link=f"https://bgm.tv/subject/{watch.subject_id}",
        payload={
            "subject_id": watch.subject_id,
            "episode": fresh[-1].episode.number,
            "persona_facts": f"群追番《{watch.title}》{label}已到放送时间。只说明放送，不推测字幕或下载状态。",
        },
    )
    key = journal.event_id("watch", watch.subject_id, [i.key for i in fresh])
    return journal.enqueue(conn, notice, watch.umo, key, channel="watch", source_id=watch.id)


class Tracking:
    def __init__(self, deps: Deps) -> None:
        self.deps = deps
        self._gate = asyncio.Semaphore(min(4, deps.conf.max_concurrency))
        self._cached: dict[int, tuple[float, list[Showing]]] = {}
        self._retry_at: dict[int, datetime] = {}
        self._locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    async def series(self, sid: int, *, force: bool = False) -> list[Showing] | None:
        async with self._locks[sid], self._gate:
            cached = self._cached.get(sid)
            if cached and cached[0] > time.monotonic() and not force:
                return cached[1]
            try:
                # 单次请求默认允许 20 秒。外层还要给连接等待、长篇分页和短暂重试留时间。
                conf = self.deps.conf
                budget = conf.http_timeout_seconds * (1 + min(conf.http_max_retries, 1)) + 5
                episodes = await asyncio.wait_for(
                    self.deps.hub.bangumi.episodes(sid, recent=True),
                    timeout=min(130, max(30, budget)),
                )
            except Exception as error:  # noqa: BLE001
                self.deps.activity.warn(
                    "watch", f"条目 {sid} 暂无分集响应 · {type(error).__name__}"
                )
                return None
            try:
                data = await asyncio.wait_for(
                    self.deps.hub.bangumi_data.by_bangumi_id(sid), timeout=8
                )
            except Exception:  # noqa: BLE001 - 无时刻仍可用于日表
                data = None
            result = schedule(episodes, data)
            if len(self._cached) > 600:
                self._cached.clear()
            self._cached[sid] = (time.monotonic() + 300, result)
            return result

    async def prime(self, watch: WatchItem) -> None:
        episodes = await self.series(watch.subject_id)
        if episodes is None:
            self._retry_at.setdefault(watch.subject_id, datetime.now(CST) + timedelta(minutes=2))
            return
        await self.deps.store.atomic(
            lambda conn: _advance(conn, watch, episodes, datetime.now(CST))
        )

    def retry_due(self, now: datetime) -> bool:
        return any(moment <= now for moment in self._retry_at.values())

    async def poll(
        self, now: datetime, notifier: Any, *, force: bool = False, retry_only: bool = False
    ) -> int:
        store = self.deps.store
        watches = await store.list_watch(status="watching")
        by_id = defaultdict(list)
        for watch in watches:
            if watch.subject_id:
                by_id[watch.subject_id].append(watch)

        # 同一条目只补查一次。若仍不可用，等下次正常轮询；退追或换季的群不再参与。
        for sid in self._retry_at.keys() - by_id.keys():
            self._retry_at.pop(sid, None)
        wanted = (
            [sid for sid, at in self._retry_at.items() if at <= now] if retry_only else list(by_id)
        )

        async def check(sid: int) -> None:
            entries = await self.series(sid, force=force)
            if entries is None:
                if retry_only:
                    self._retry_at.pop(sid, None)
                else:
                    self._retry_at[sid] = now + timedelta(minutes=2)
                return
            await store.atomic(lambda c: [_advance(c, w, entries, now) for w in by_id[sid]])
            self._retry_at.pop(sid, None)

        await asyncio.gather(*(check(i) for i in wanted))
        return await drain(self.deps, notifier, channel="watch")

    async def sequels(self, now: datetime) -> None:
        store = self.deps.store
        watches = [
            w
            for w in await store.list_watch()
            if w.status in {"watching", "finished"} and w.subject_id
        ]

        async def check(sid: int) -> None:
            async with self._gate:
                try:
                    found = await asyncio.wait_for(self.deps.hub.bangumi.sequels(sid), timeout=18)
                except Exception:  # noqa: BLE001
                    return
            for subject in found:
                starts = exact_date(subject.air_date)
                if not starts or not (
                    now.date() - timedelta(days=7) <= starts <= now.date() + timedelta(days=90)
                ):
                    continue
                for watch in watches:
                    if watch.subject_id != sid or any(
                        w.umo == watch.umo and w.subject_id == subject.id for w in watches
                    ):
                        continue
                    key = journal.event_id("sequel", sid, subject.id)
                    notice = Notification(
                        "sequel",
                        subject.display_name,
                        subtitle=f"《{watch.title}》的 TV 续集",
                        lines=(
                            f"首播 {starts} · Bangumi 续集关系",
                            f"确认追番请发 /追番 {subject.id}",
                        ),
                        cover=subject.image,
                        payload={"subject_id": subject.id},
                    )
                    await store.atomic(
                        lambda c, n=notice, w=watch, k=key: journal.enqueue(
                            c, n, w.umo, k, channel="watch", source_id=w.id
                        )
                    )

        await asyncio.gather(*(check(sid) for sid in {w.subject_id for w in watches}))

    async def today(self, umo: str, now: datetime) -> tuple[Notification | None, int]:
        watches = [
            i for i in await self.deps.store.list_watch(umo, status="watching") if i.subject_id
        ]
        schedules = await asyncio.gather(*(self.series(i.subject_id) for i in watches))
        missing = sum(s is None for s in schedules)
        rows = []
        for watch, shows in zip(watches, schedules, strict=True):
            for show in shows or ():
                if show.day != now.date():
                    continue
                clock = show.when.strftime("%H:%M") if show.when else "时刻待定"
                rows.append((clock, f"{clock} · {watch.title} · 第 {show.episode.number:g} 集"))
        if not rows:
            return None, missing
        lines = [text for _, text in sorted(rows)]
        subtitle = f"{now:%m 月 %d 日} · {len(rows)} 集 · 北京时间"
        if missing:
            subtitle += f" · {missing} 部资料暂缺"
        return Notification(
            "watch_today", "本群今日追番表", subtitle=subtitle, lines=tuple(lines)
        ), missing

    async def command(self, umo: str, args: str) -> Reply:
        parts = args.split()
        store = self.deps.store
        if parts:
            if parts[0] in {"状态", "设置"}:
                enabled = await store.get_pref(umo, "today_enabled") == "1"
                clock = await store.get_pref(umo, "today_time", "08:30")
                return Reply.plain(
                    f"本群今日追番表 · {'已开启' if enabled else '已关闭'} · 每日 {clock}（北京时间）"
                )
            if parts[0] in {"关", "关闭", "off"}:
                await configure(self.deps, umo, {"today_enabled": False})
                return Reply.plain("已关闭本群今日追番表。追番更新提醒不受影响。")
            if parts[0] not in {"开", "开启", "on"}:
                return Reply.plain(
                    "用 /本群今天 查看。设置请发 /今日追番表 开 08:30 或 /今日追番表 关。"
                )
            clock = parts[1] if len(parts) > 1 else await store.get_pref(umo, "today_time", "08:30")
            await configure(self.deps, umo, {"today_enabled": True, "today_time": clock})
            return Reply.plain(
                f"将于每天 {clock}（北京时间）推送本群今日追番表。没有当天放送的正片时跳过。"
            )
        notice, missing = await self.today(umo, datetime.now(CST))
        if not notice:
            return Reply.plain(
                "本群追番今天暂无已确认的正片放送。"
                + (f"另有 {missing} 部暂时无法核对。" if missing else "")
            )
        theme, _ = await style_for(self.deps, umo)
        html = build_notice_card(
            theme,
            eyebrow="TODAY",
            title=notice.title,
            subtitle=notice.subtitle,
            lines=notice.lines,
            width=self.deps.conf.card_width,
        )
        return Reply(
            text=notice.plain_text(),
            card=make_card(
                html,
                plain=notice.plain_text(),
                title=notice.title,
                theme=theme,
                width=self.deps.conf.card_width,
                eyebrow="TODAY",
            ),
        )

    async def daily(self, now: datetime, notifier: Any) -> int:
        store = self.deps.store
        targets = await store.sessions_with_pref("today_enabled", "1")
        sent = 0
        for umo in targets:
            slot = await store.get_pref(umo, "today_time", "08:30")
            hour, minute = map(int, slot.split(":"))
            seconds = (
                now - now.replace(hour=hour, minute=minute, second=0, microsecond=0)
            ).total_seconds()
            if not 0 <= seconds < 1800:
                continue
            key = journal.event_id("today", now.date().isoformat())
            if await store.query(
                "SELECT 1 FROM deliveries WHERE event_key=? AND target=?", (key, umo)
            ):
                continue
            notice, missing = await self.today(umo, now)
            if missing and seconds < 300:
                continue
            if not notice and missing:
                continue
            reason = "" if notice else "本群今日无放送"
            entry = notice or Notification("watch_today", "本群今日追番表")
            task_id = await store.atomic(
                lambda c, n=entry, t=umo, k=key, s=reason: journal.enqueue(
                    c, n, t, k, channel="today", silent=s
                )
            )
            if task_id:
                sent += await drain(self.deps, notifier, ids=[task_id], persona=False)
        return sent
