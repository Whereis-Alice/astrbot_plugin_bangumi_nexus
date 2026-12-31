"""仅由本人发起的个人追番。身份为平台实例 + 发送者，不借用所在群的共享进度。"""

from __future__ import annotations

import asyncio
import re
import sqlite3
import time
from collections import defaultdict
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from .. import journal
from ..http import FetchError
from ..journal import CST
from ..models import Notification
from ..render import build_notice_card
from .base import Deps, Reply, make_card, parse_switch, style_for
from .delivery import drain
from .search import SearchService

STATUS = {1: "planned", 2: "finished", 3: "watching", 4: "paused", 5: "dropped"}
LABELS = {
    "planned": "想看",
    "finished": "看过",
    "watching": "在看",
    "paused": "搁置",
    "dropped": "抛弃",
}


def member_key(umo: str, sender: str) -> str:
    if not sender or ":" not in umo:
        raise ValueError("当前平台未提供可用的账号标识")
    return f"{umo.split(':', 1)[0]}:{sender}"


def username_of(value: str) -> str:
    raw = value.strip().removeprefix("@")
    if "://" in raw:
        url = urlsplit(raw)
        if url.hostname not in {
            "bgm.tv",
            "bangumi.tv",
            "chii.in",
            "www.bgm.tv",
            "www.bangumi.tv",
        } or not url.path.startswith("/user/"):
            raise ValueError("请使用 Bangumi 个人主页，或仅填写公开用户名。")
        raw = url.path.split("/")[2]
    if not re.fullmatch("[a-zA-Z0-9_]{1,32}", raw) or raw.startswith(("abk_", "sk_")):
        raise ValueError("只需公开用户名或个人主页链接，请勿发送访问令牌。")
    return raw


def week_bounds(now: datetime, previous: bool = False) -> tuple[float, float]:
    date = now.astimezone(CST)
    monday = date.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(
        days=date.weekday() + 7 * int(previous)
    )
    return monday.timestamp(), (monday + timedelta(days=7)).timestamp()


def _timestamp(text: str, fallback: float) -> float:
    try:
        value = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
        if value.tzinfo is None:
            value = value.replace(tzinfo=CST)
        return min(fallback, value.timestamp())
    except (TypeError, ValueError, OverflowError):
        return fallback


def _snapshot(
    conn: sqlite3.Connection,
    member: str,
    profile: dict[str, Any],
    rows: list[dict[str, Any]],
    observed: float,
) -> tuple[int, int]:
    prior = conn.execute("SELECT * FROM personal_accounts WHERE member=?", (member,)).fetchone()
    if prior and prior["bgm_id"] != profile["id"]:
        raise ValueError("当前已关联另一个账号。如需更换，请先解绑。")
    existing = {
        row["subject_id"]: row
        for row in conn.execute(
            "SELECT * FROM personal_list WHERE member=? AND source='bangumi'", (member,)
        )
    }
    conn.execute(
        "INSERT OR REPLACE INTO personal_accounts VALUES(?,?,?,?,?,?)",
        (member, profile["id"], profile["username"], profile["nickname"], observed, ""),
    )
    conn.execute("DELETE FROM personal_list WHERE member=? AND source='bangumi'", (member,))
    changed = 0
    for item in rows:
        sid = int(item["subject_id"])
        old = existing.get(sid)
        subject = item.get("subject") or {}
        title = str(subject.get("name_cn") or subject.get("name") or f"条目 {sid}")[:180]
        progress = max(0, int(item.get("ep_status") or 0))
        total = int(subject.get("total_episodes") or subject.get("eps") or 0)
        status = STATUS[int(item["type"])]
        at = _timestamp(item.get("updated_at", ""), observed)
        if old and old["progress"] != progress:
            # ep_status 是累计进度，不能从状态推测用户一次看完了整部。
            if at <= old["changed"]:
                at = observed
            conn.execute(
                "INSERT INTO personal_events(member,subject_id,title,old_progress,progress,source,at,observed) VALUES(?,?,?,?,?,?,?,?)",
                (member, sid, title, old["progress"], progress, "bangumi", at, observed),
            )
            changed += 1
        conn.execute(
            "INSERT INTO personal_list VALUES(?,?,?,?,?,?,?,?,?,?)",
            (
                member,
                sid,
                title,
                progress,
                total,
                status,
                int(item.get("rate") or 0),
                "bangumi",
                at,
                observed,
            ),
        )
    return len(rows), changed


class PersonalService:
    def __init__(self, deps: Deps, search: SearchService) -> None:
        self.deps = deps
        self.search = search
        self._locks: defaultdict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._retry_after: dict[str, float] = {}

    async def account(self, member: str) -> dict[str, Any]:
        rows = await self.deps.store.query(
            "SELECT * FROM personal_accounts WHERE member=?", (member,)
        )
        return rows[0] if rows else {}

    async def sync(self, member: str, username: str = "") -> tuple[int, int]:
        async with self._locks[member]:
            deps = self.deps
            before = await self.account(member)
            if not username and not before:
                raise ValueError("还没有关联公开主页。用 /绑定Bangumi 用户名 即可。")
            name = username_of(username or before["username"])
            try:
                profile = await deps.hub.bangumi.public_user(name)
                if before and before["bgm_id"] != profile["id"]:
                    raise ValueError("已关联其他账号。要更换请先 /解绑Bangumi 确认。")
                rows = await deps.hub.bangumi.public_collections(profile["username"])
                result = await deps.store.atomic(
                    lambda c: _snapshot(c, member, profile, rows, time.time())
                )
                self._retry_after.pop(member, None)
                return result
            except (FetchError, asyncio.TimeoutError, ValueError, KeyError, TypeError) as error:
                if isinstance(error, FetchError) and error.status == 404:
                    message = "未找到公开账号。设置过用户名后请改用用户名或主页链接。"
                elif isinstance(error, ValueError) and str(error).startswith("已关联"):
                    raise
                else:
                    message = "未能读取完整的公开动画收藏，已保留上次同步结果。"
                if before and not username:
                    await deps.store.execute(
                        "UPDATE personal_accounts SET error=? WHERE member=?", (message, member)
                    )
                raise ValueError(message) from error

    async def bind(self, member: str, args: str) -> Reply:
        if not args:
            account = await self.account(member)
            if not account:
                return Reply.plain(
                    "发 /绑定Bangumi 用户名 或个人主页链接，仅同步公开动画收藏。请勿在群里发送令牌。"
                )
            return Reply.plain(
                f"已关联 @{account['username']} · 上次同步 {datetime.fromtimestamp(account['synced'], CST):%m-%d %H:%M}。可用 /同步Bangumi 手动刷新。"
            )
        before = await self.account(member)
        count, changed = await self.sync(member, args)
        footer = f"更新 {changed} 部进度。" if before else "已建立起点，历史集数不计入本周。"
        return Reply.plain(
            f"已关联 Bangumi 公开主页，同步 {count} 部动画。{footer}\n/我的追番 看进度 · /个人追番周报 查看 · /个人追番周报 开 让本群每周收到你的周报。"
        )

    async def unbind(self, member: str, confirm: str) -> Reply:
        if confirm.strip() != "确认":
            return Reply.plain(
                "解绑会删除同步的 Bangumi 数据并关闭所有群的个人周报。保留手动记录。请发 /解绑Bangumi 确认。"
            )
        async with self._locks[member]:

            def remove(conn: sqlite3.Connection) -> None:
                conn.execute("DELETE FROM personal_accounts WHERE member=?", (member,))
                for table in ("personal_list", "personal_events"):
                    conn.execute(
                        f"DELETE FROM {table} WHERE member=? AND source='bangumi'", (member,)
                    )
                conn.execute("DELETE FROM weekly_targets WHERE member=?", (member,))
                conn.execute(
                    "DELETE FROM deliveries WHERE channel='personal' AND owner=?",
                    (journal.event_id(member),),
                )

            await self.deps.store.atomic(remove)
            self._retry_after.pop(member, None)
        return Reply.plain("已解除关联，删除同步记录并关闭个人周报。")

    async def records(self, member: str) -> list[dict[str, Any]]:
        return await self.deps.store.query(
            "SELECT * FROM personal_list p WHERE member=? AND (source='bangumi' OR NOT EXISTS ("
            "SELECT 1 FROM personal_list b WHERE b.member=p.member AND b.subject_id=p.subject_id AND b.source='bangumi')) "
            "ORDER BY changed DESC,subject_id",
            (member,),
        )

    async def refresh(self, member: str, *, max_age: int = 300) -> str:
        account = await self.account(member)
        if (
            account
            and self.deps.conf.personal_sync_minutes
            and time.time() - account["synced"] >= max_age
        ):
            try:
                await self.sync(member)
            except ValueError:
                return "同步暂不可用，显示上次记录"
        return ""

    async def manual(self, member: str, umo: str, query: str, token: str = "") -> Reply:
        if not query:
            return Reply.plain("用 /个人追番 番名 或 /看到 番名 +1 记录本人进度。")
        records = await self.records(member)
        exact = [i for i in records if query in (i["title"], str(i["subject_id"]))]
        if len(exact) > 1:
            return Reply.plain("有重名作品，请使用 Bangumi 条目 ID。")
        sid = exact[0]["subject_id"] if exact else 0
        if not sid:
            shared = await self.deps.store.find_watch(umo, query)
            if shared and shared.title == query:
                sid = shared.subject_id
        subject = None
        if not sid:
            subject = await self.search.resolve(query)
            if not subject or subject.type != 2:
                return Reply.plain("没找到对应动画，请使用 Bangumi 条目 ID。")
            sid = subject.id
        if not subject and not any(i["subject_id"] == sid for i in records):
            subject = await self.deps.hub.bangumi.subject(sid)

        def write(conn: sqlite3.Connection) -> str:
            old = conn.execute(
                "SELECT * FROM personal_list WHERE member=? AND subject_id=? ORDER BY source LIMIT 1",
                (member, sid),
            ).fetchone()
            if old and old["source"] == "bangumi":
                return f"「{old['title']}」由 Bangumi 同步，当前已看 {old['progress']} 集。请在 Bangumi 更新后使用 /同步Bangumi。"
            if not old and not subject:
                return "暂时没有查到这部番，请稍后再试。"
            progress = old["progress"] if old else 0
            total = old["total"] if old else subject.total_episodes
            title = old["title"] if old else subject.display_name
            now = time.time()
            if token == "撤销":
                entry = conn.execute(
                    "SELECT * FROM personal_events WHERE member=? AND subject_id=? AND source='local' ORDER BY id DESC LIMIT 1",
                    (member, sid),
                ).fetchone()
                if not entry or entry["progress"] != progress:
                    return "没有可撤销的手动进度。"
                new = entry["old_progress"]
                conn.execute("DELETE FROM personal_events WHERE id=?", (entry["id"],))
            elif token:
                if not re.fullmatch(r"[+-]?\d{1,5}", token):
                    return "请填写集数、+1 或 撤销。"
                new = int(token) + (progress if token[0] in "+-" else 0)
                if new < 0 or (total and new > total):
                    return f"集数超出范围，保留 {progress}/{total or '未知'}。请核对季度。"
                if new != progress:
                    conn.execute(
                        "INSERT INTO personal_events(member,subject_id,title,old_progress,progress,source,at,observed) VALUES(?,?,?,?,?,?,?,?)",
                        (member, sid, title, progress, new, "local", now, now),
                    )
            else:
                new = progress
            status = "finished" if total and new == total else "watching"
            conn.execute(
                "INSERT OR REPLACE INTO personal_list VALUES(?,?,?,?,?,?,?,?,?,?)",
                (member, sid, title, new, total, status, 0, "local", now, now),
            )
            return f"「{title}」个人进度 {progress} → {new}/{total or '未知'} · 仅本地。" + (
                f"撤销用 /看到 {sid} 撤销" if token and token != "撤销" else ""
            )

        async with self._locks[member]:
            return Reply.plain(await self.deps.store.atomic(write))

    async def overview(self, member: str, umo: str, args: str = "") -> Reply:
        note = await self.refresh(member)
        status = "watching"
        page = 1
        for option in args.split():
            if option.isdecimal():
                page = int(option)
            elif option == "全部":
                status = ""
            elif option in LABELS.values():
                status = next(k for k, v in LABELS.items() if v == option)
        items = [i for i in await self.records(member) if not status or i["status"] == status]
        if not items:
            return Reply.plain(
                (note + "。 " if note else "")
                + "这里还没有记录。用 /绑定Bangumi 用户名 或 /个人追番 番名 添加。可用 /我的追番 全部 查看全部状态。"
            )
        pages = (len(items) + 9) // 10
        page = min(pages, max(1, page))
        lines = []
        for item in items[(page - 1) * 10 : page * 10]:
            origin = "Bangumi" if item["source"] == "bangumi" else "手动"
            rating = f" · 我的评分 {item['rating']}" if item["rating"] else ""
            lines.append(
                f"{item['title']} · {item['progress']}/{item['total'] or '?'} · {LABELS[item['status']]} · {origin}{rating}"
            )
        sub = f"{len(items)} 部 · {page}/{pages} 页" + (f" · {note}" if note else "")
        return await self.card(umo, "我的追番", sub, lines, "PERSONAL")

    async def waiting(self, member: str, umo: str) -> Reply:
        note = await self.refresh(member)
        rows = await self.deps.store.query(
            "SELECT subject_id,source,episode FROM episode_facts WHERE umo=? AND subject_id>0 AND episode>0",
            (umo,),
        )
        by_id: dict[int, dict[str, set[int]]] = defaultdict(lambda: defaultdict(set))
        for row in rows:
            if float(row["episode"]).is_integer():
                by_id[row["subject_id"]][row["source"]].add(int(row["episode"]))
        lines = []
        for item in await self.records(member):
            sid = item["subject_id"]
            if item["status"] != "watching" or sid not in by_id:
                continue
            facts = by_id[sid]
            start = item["progress"] + 1
            for label, episodes in (
                ("已入库", facts["rename_complete"]),
                ("已下载", facts["download_complete"] | facts["rename_complete"]),
                ("字幕已发", facts["rss_update"]),
                ("已放送", facts["airing"]),
            ):
                if not episodes or max(episodes) < start:
                    continue
                end = start
                while end in episodes:
                    end += 1
                if end == start:
                    line = f"缺少第 {start} 集记录 · 第 {max(episodes)} 集{label}"
                else:
                    number = str(start) if end == start + 1 else f"{start}–{end - 1}"
                    line = f"第 {number} 集{label}"
                    if max(episodes) > end:
                        line += f" · 缺第 {end} 集 · 第 {max(episodes)} 集{label}"
                lines.append(f"{item['title']} · {line}")
                break
        if not lines:
            return Reply.plain("当前群暂无能与本人进度对应的新集。用 /我的追番 查看记录。")
        return await self.card(
            umo, "我的待看", note or "仅依据当前群记录 · 从下一集开始", lines[:15], "UP NEXT"
        )

    async def report(self, member: str, now: datetime, *, previous: bool = False) -> Notification:
        start, end = week_bounds(now, previous)
        records = await self.deps.store.query(
            "SELECT * FROM personal_events WHERE member=? AND at>=? AND at<? ORDER BY at,id",
            (member, start, end),
        )
        # 同一条目从本地转到 Bangumi 时两个起点不同，不能直接相减。
        # 已有远端进度变化就用远端净增，否则只看本地已记录的增量。
        by_id = defaultdict(lambda: defaultdict(list))
        for row in records:
            by_id[row["subject_id"]][row["source"]].append(row)
        lines = []
        total = 0
        for sources in by_id.values():
            changes = sources.get("bangumi") or sources["local"]
            old = changes[0]["old_progress"]
            latest = changes[-1]
            delta = latest["progress"] - old
            if delta <= 0:
                continue
            total += delta
            source = "Bangumi" if latest["source"] == "bangumi" else "手动"
            lines.append(f"{latest['title']} · {old} → {latest['progress']} 集 · {source}")
        period = f"{datetime.fromtimestamp(start, CST):%m.%d} — {datetime.fromtimestamp(end - 1, CST):%m.%d}"
        count = len(lines)
        if count > 12:
            lines = [*lines[:12], f"另有 {count - 12} 部，详见 /我的追番 全部"]
        if not lines:
            lines.append(
                ("上周没有" if previous else "本周尚无") + "可确认的新增观看。首次同步只建立起点。"
            )
        upcoming = [
            r
            for r in await self.records(member)
            if r["status"] == "watching"
            and r["subject_id"] in by_id
            and (not r["total"] or r["progress"] < r["total"])
        ]
        if upcoming:
            lines.append(
                "下次从这里继续 · "
                + " / ".join(f"{r['title']} 第 {r['progress'] + 1} 集" for r in upcoming[:3])
            )
        account = await self.account(member)
        if account.get("error"):
            lines.append("同步暂不可用，统计截至上次成功同步。")
        return Notification(
            "personal_week",
            "个人追番周报",
            subtitle=f"{period} · {count} 部 · 净增 {total} 集",
            lines=tuple(lines),
        )

    async def weekly(self, member: str, umo: str, args: str) -> Reply:
        switch = parse_switch(args)
        store = self.deps.store
        if switch is True:
            await store.execute(
                "INSERT OR IGNORE INTO weekly_targets VALUES(?,?,?)", (member, umo, time.time())
            )
            return Reply.plain(
                f"已开启本会话个人周报。每周一 {self.deps.conf.weekly_time}（北京时间）在这里公开上周观看变化，关闭用 /个人追番周报 关。"
            )
        if switch is False:
            await store.execute(
                "DELETE FROM weekly_targets WHERE member=? AND umo=?", (member, umo)
            )
            await store.execute(
                "UPDATE deliveries SET state='silent',reason='已关闭周报',body='' WHERE channel='personal' AND owner=? AND target=? AND state IN ('pending','retry','review')",
                (journal.event_id(member), umo),
            )
            return Reply.plain("已关闭你在这个会话的个人周报。")
        if args == "状态":
            on = await store.query(
                "SELECT 1 FROM weekly_targets WHERE member=? AND umo=?", (member, umo)
            )
            return Reply.plain("本会话个人周报" + ("已开启" if on else "已关闭"))
        if args not in {"", "本周", "上周"}:
            return Reply.plain("可用 /个人追番周报 [本周、上周、开、关、状态]。")
        await self.refresh(member, max_age=60)
        report = await self.report(member, datetime.now(CST), previous=args == "上周")
        return await self.card(umo, report.title, report.subtitle, list(report.lines), "WEEKLY")

    async def card(
        self, umo: str, title: str, subtitle: str, lines: list[str], label: str
    ) -> Reply:
        theme, _ = await style_for(self.deps, umo)
        plain = "\n".join([title, subtitle, *lines])
        width = self.deps.conf.card_width
        html = build_notice_card(
            theme, eyebrow=label, title=title, subtitle=subtitle, lines=lines, width=width
        )
        return Reply(
            text=plain,
            card=make_card(
                html,
                plain=plain,
                title=title,
                subtitle=subtitle,
                eyebrow=label,
                width=width,
                theme=theme,
            ),
        )

    async def tick(self, now: datetime, notifier: Any) -> None:
        store = self.deps.store
        minutes = self.deps.conf.personal_sync_minutes
        if minutes:
            stale = await store.query(
                "SELECT member FROM personal_accounts WHERE synced<=? ORDER BY synced",
                (now.timestamp() - max(minutes, 5) * 60,),
            )
            stale = [r for r in stale if self._retry_after.get(r["member"], 0) <= now.timestamp()][
                :20
            ]
            gate = asyncio.Semaphore(2)

            async def refresh_one(member: str) -> None:
                async with gate:
                    try:
                        await asyncio.wait_for(self.sync(member), timeout=75)
                    except (ValueError, asyncio.TimeoutError) as error:
                        if isinstance(error, asyncio.TimeoutError):
                            await store.execute(
                                "UPDATE personal_accounts SET error=? WHERE member=?",
                                ("同步超时", member),
                            )
                        self._retry_after[member] = now.timestamp() + 1800
                        self.deps.activity.warn("personal", "个人同步未完成，已保留上次结果")

            await asyncio.gather(*(refresh_one(i["member"]) for i in stale))
        if now.weekday() != 0 or now.strftime("%H:%M") < self.deps.conf.weekly_time:
            return
        start, _ = week_bounds(now, True)
        hour, minute = map(int, self.deps.conf.weekly_time.split(":"))
        scheduled = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        targets = await store.query(
            "SELECT * FROM weekly_targets WHERE enabled_at<=?", (scheduled.timestamp(),)
        )
        refreshed = set()
        for row in targets:
            member, umo = row["member"], row["umo"]
            key = journal.event_id("weekly", member, start)
            if await store.query(
                "SELECT id FROM deliveries WHERE event_key=? AND target=?", (key, umo)
            ):
                continue
            # 用户的同步间隔可能超过一天。周报出发前补读一次，失败沿用完整快照。
            if (
                minutes
                and member not in refreshed
                and self._retry_after.get(member, 0) <= now.timestamp()
            ):
                refreshed.add(member)
                try:
                    await asyncio.wait_for(self.refresh(member, max_age=60), timeout=75)
                except asyncio.TimeoutError:
                    await store.execute(
                        "UPDATE personal_accounts SET error=? WHERE member=?", ("同步超时", member)
                    )
            report = await self.report(member, now, previous=True)
            account = await self.account(member)
            label = account.get("nickname") or ("用户 · " + member.split(":", 1)[1][-4:])
            notice = Notification(
                "personal_week", f"{label} 的追番周报", lines=report.lines, subtitle=report.subtitle
            )

            def enqueue_week(
                conn: sqlite3.Connection, member=member, umo=umo, key=key, notice=notice
            ) -> int:
                if not conn.execute(
                    "SELECT 1 FROM weekly_targets WHERE member=? AND umo=?", (member, umo)
                ).fetchone():
                    return 0
                return journal.enqueue(
                    conn, notice, umo, key, channel="personal", owner=journal.event_id(member)
                )

            task_id = await store.atomic(enqueue_week)
            if task_id:
                await drain(self.deps, notifier, ids=[task_id], persona=False)
