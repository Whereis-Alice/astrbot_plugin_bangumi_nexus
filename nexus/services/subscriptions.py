"""RSS 订阅的增删改查与轮询。

上游 「astrbot_plugin_rsshub」 用了一整套 DDD 分层来做同样的事，这里只保留必要的
行为，并补了三个它没有的东西：

1. **只给番名也能订阅** —— 先跨源匹配出 Mikan 的番剧 ID，再拼出单番 RSS，
   用户不必自己去 Mikan 翻页找 「bangumiId」；
2. **新订阅静默入库** —— 建立订阅时先把当前全部条目标记为已读，
   否则第一次轮询会把整个 RSS 历史一次性推出来（上游的经典翻车点）；
3. **故障默认静默** —— 后台记录拉取结果，按配置决定首次失败是否提醒。

Copyright (C) 2026 Whereis-Alice and AstrBot Plugin Authors.
Licensed under the GNU Affero General Public License v3.0 or later.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import Mapping, Sequence
from typing import Any

from ..config import RENDERERS
from ..constants import (
    EXCLUDE_PRESETS,
    MAX_SUBSCRIPTIONS_PER_SESSION,
    PICK_MAX_OPTIONS,
)
from ..links import append_caption, link_caption
from ..models import FeedItem, MatchResult, MikanGroup, Notification, Subscription
from ..render import build_feed_card, build_notice_card, build_picker_card, theme_keys
from ..sources.mikan import feed_ids
from ..sources.rss import (
    dmhy_feed,
    mikan_bangumi_feed,
    mikan_group_feed,
    normalize_feed_url,
    rsshub_feed,
)
from . import feeds
from .base import (
    PREF_DAILY,
    PREF_RENDERER,
    PREF_TARGET,
    PREF_THEME,
    Deps,
    Reply,
    blocked_by,
    cover_uri,
    effective_excludes,
    excludes_for,
    expand_excludes,
    global_excludes,
    make_card,
    parse_switch,
    set_excludes,
    style_for,
)
from .feeds import peak_episode as _peak_episode
from .picker import PICK_NOTE, PickOption

FEED_PREFIXES = ("http://", "https://", "rsshub:", "mikan:", "dmhy:", "/")
RAW_NOTE = "raw"


def _looks_like_feed(token: str) -> bool:
    """判断一个 token 是不是订阅地址（而不是番名的一部分）。"""

    lowered = token.strip().lower()
    return bool(lowered) and lowered.startswith(FEED_PREFIXES)


def split_target(text: str) -> tuple[str, str]:
    """把 「名称 地址」 拆开。

    从右边切而不是从左边切：番名里可以有空格，订阅地址里不可能有。
    末尾那一段不像地址时，就认为用户只给了名称。
    """

    stripped = text.strip()
    parts = stripped.rsplit(None, 1)
    if len(parts) == 2 and _looks_like_feed(parts[1]):
        return parts[0].strip(), parts[1].strip()
    return stripped, ""


class SubscriptionService:
    """订阅表的门面，同时也是 RSS 轮询的执行体。"""

    def __init__(self, deps: Deps) -> None:
        self._deps = deps
        self._polls = 0
        self._pushed = 0

    # ------------------------------------------------------------------
    # /sub
    # ------------------------------------------------------------------
    async def add(
        self, umo: str, raw: str, *, sender: str = "", subject_id: int = 0, offer: bool = True
    ) -> Reply:
        name, target = split_target(raw)
        if not name:
            return Reply.plain(
                "用法：/sub <番名或 Bangumi ID> [RSS 地址]。默认订阅全部发布，回复序号固定字幕组。"
            )
        if not target:
            return await self._offer(umo, name, sender=sender, offer=offer)
        deps = self._deps
        url = normalize_feed_url(
            target, rsshub_base=deps.conf.rsshub_base, mikan_base=deps.conf.mikan_base
        )
        mid, gid = feed_ids(url)
        if mid:
            mapped = await self._mapped_id(mid)
            if mapped and subject_id and mapped != subject_id:
                return Reply.plain(
                    f"蜜柑指向 Bangumi {mapped}，所选条目为 {subject_id}，请先核对，订阅未修改。"
                )
            subject_id = mapped or subject_id
            if not gid:
                return await self._subscribe_groups(
                    umo, sender, name, name, mid, url, subject_id, "", offer=offer
                )
        return await self._commit(umo, name=name, target=target, subject_id=subject_id)

    async def _mapped_id(self, mid: str) -> int:
        try:
            return await asyncio.wait_for(self._deps.hub.mikan.subject_id(mid), 10)
        except Exception:  # noqa: BLE001 - 站点暂时不可用仍可订阅明确给出的来源
            return 0

    async def _offer(self, umo: str, name: str, *, sender: str = "", offer: bool = True) -> Reply:
        deps = self._deps
        match = await deps.matcher.by_title(name)
        title = match.subject.display_name if match.subject else name
        if name.isdecimal() and not match.subject:
            return Reply.plain("找不到这个 Bangumi 条目，请核对编号。")
        sid = match.subject.id if match.subject else 0
        cover = match.subject.image if match.subject else ""
        mid = match.mikan_id
        if not mid:
            for query in dict.fromkeys(
                filter(None, (title, match.subject.name if match.subject else ""))
            ):
                try:
                    mid = str(await asyncio.wait_for(deps.hub.mikan.search_id(query), 8) or "")
                except Exception:  # noqa: BLE001
                    mid = ""
                if mid:
                    break
        if mid:
            mapped = await self._mapped_id(mid)
            if sid and mapped and mapped != sid:
                return Reply.plain(
                    f"「{title}」是 Bangumi {sid}，蜜柑番组 {mid} 指向 {mapped}。请核对季度后指定 RSS 地址，未创建订阅。"
                )
            return await self._subscribe_groups(
                umo,
                sender,
                title,
                title,
                mid,
                mikan_bangumi_feed(deps.conf.mikan_base, mid),
                sid or mapped,
                cover,
                offer=offer,
            )
        if not match.mikan_rss:
            return Reply.plain(
                f"没能找到「{title}」的 RSS。可指定地址，例如 /sub {title} mikan:3141。"
            )
        return await self._commit(
            umo,
            name=title,
            target=match.mikan_rss,
            subject_id=sid,
            cover=cover,
            notes=("没有找到单番组，已使用关键词源，可能包含同名作品。",),
        )

    async def _subscribe_groups(
        self,
        umo: str,
        sender: str,
        name: str,
        title: str,
        mid: str,
        url: str,
        sid: int,
        cover: str,
        *,
        offer: bool = True,
    ) -> Reply:
        deps = self._deps
        # 先提交全源。后续查询异常、用户不回复、机器人重启均不影响订阅生效。
        sub = Subscription(
            0,
            umo,
            name,
            url,
            subject_id=sid,
            excludes=expand_excludes(await excludes_for(deps, umo)),
        )
        try:
            saved = await deps.store.add_subscription(sub, create_only=True)
        except ValueError as error:
            return Reply.plain(str(error))
        if not saved.enabled:
            return Reply.plain(f"「{saved.name}」已暂停。请在群管理页确认后恢复，原订阅已保留。")
        current_mid, current_group = feed_ids(saved.url)
        if current_mid != mid:
            return Reply.plain(f"「{name}」已订阅其它来源，未覆盖。请在群管理页换源。")

        async def options() -> tuple[MikanGroup, ...]:
            if not offer or not deps.conf.rss_pick_source:
                return ()
            try:
                return await asyncio.wait_for(deps.hub.mikan.groups(mid), 10)
            except Exception:  # noqa: BLE001
                return ()

        async def baseline() -> None:
            if deps.conf.rss_first_poll_silent and saved is sub:
                await self._silence_history(saved)

        groups, _ = await asyncio.gather(options(), baseline())
        mode = f"已固定发布组 #{current_group}" if current_group else "已订阅全部源"
        if not groups:
            return Reply(
                text=f"「{name}」{mode}。"
                + (
                    "暂时没有可选的字幕组或压制组，稍后可重新 /sub 选源。"
                    if offer and deps.conf.rss_pick_source
                    else ""
                ),
                subscription_name=saved.name,
            )
        return await self._offer_card(
            umo,
            name=name,
            title=title,
            mikan_id=mid,
            groups=groups,
            subject_id=saved.subject_id,
            cover=cover,
            sub=saved,
            sender=sender,
            mode=mode,
        )

    async def _mikan_groups(
        self, name: str, match: MatchResult
    ) -> tuple[str, tuple[MikanGroup, ...]]:
        """拿到 Mikan 番组 id 与字幕组列表。

        「bangumi-data」 登记的 「mikan_id」 最可靠，缺了才退回 Mikan 站内搜索 ——
        搜索按用户原话搜一次，不中再用 Bangumi 的正式标题搜（多为日文原名）。
        """
        deps = self._deps
        mikan_id = match.mikan_id
        if not mikan_id:
            for query in dict.fromkeys(part for part in (name, match.title) if part):
                found = await deps.hub.mikan.search_id(query)
                if found:
                    mikan_id = str(found)
                    break
        if not mikan_id:
            return "", ()
        return mikan_id, await deps.hub.mikan.groups(mikan_id)

    async def _offer_card(
        self,
        umo: str,
        *,
        name: str,
        title: str,
        mikan_id: str,
        groups: Sequence[MikanGroup],
        subject_id: int,
        cover: str,
        sub: Subscription,
        sender: str,
        mode: str,
    ) -> Reply:
        """发出选源卡并开一个等待序号的会话。"""

        deps = self._deps
        conf = deps.conf
        options = self._build_options(mikan_id, groups)
        if feed_ids(sub.url)[1]:
            options = (
                *options,
                PickOption(0, "全部源", mikan_bangumi_feed(conf.mikan_base, mikan_id)),
            )
        session = deps.picker.open(
            umo,
            kind="sub",
            sender=sender,
            sub_id=sub.id,
            original_url=sub.url,
            name=name,
            options=options,
            subject_id=subject_id,
            cover=cover,
        )
        theme, _ = await style_for(deps, umo)
        chosen = await excludes_for(deps, umo)
        hint = f"3 分钟内回复序号固定一个组，或发「选源 {session.code} 1」。不回复则保持{mode.removeprefix('已订阅').removeprefix('已')}。"
        html = build_picker_card(
            theme,
            title=title or name,
            options=tuple(
                (str(item.index), item.label, item.detail, " / ".join(item.tags))
                for item in options[:PICK_MAX_OPTIONS]
            ),
            subtitle=f"{mode} · {len(groups)} 个字幕组 / 压制组",
            cover=await cover_uri(deps, cover),
            hint=hint,
            excludes=chosen,
            width=conf.card_width,
        )
        plain = "\n".join(
            [
                f"「{title or name}」{mode}。可选字幕组 / 压制组：",
                *(
                    f"{item.index}. {item.label}"
                    + (f"（{' / '.join(item.tags)}）" if item.tags else "")
                    for item in options
                ),
                hint,
            ]
        )
        return Reply(
            text=plain,
            card=make_card(
                html,
                plain=plain,
                title=title or name,
                eyebrow="PICK A SOURCE",
                theme=theme,
                width=conf.card_width,
            ),
            notes=(PICK_NOTE, session.code),
            caption="\n".join(f"{o.index}. {o.label}" for o in options[PICK_MAX_OPTIONS:]),
        )

    def _build_options(self, mikan_id: str, groups: Sequence[MikanGroup]) -> tuple[PickOption, ...]:
        """把字幕组列表编号、配好单组 RSS 地址。

        聊天侧的选源卡与 WebUI 的选源面板共用它：两条入口看到的候选必须
        完全一致，否则「在面板里挑的第 2 个」和「在群里回的 2」会指向不同的组。
        """
        base = self._deps.conf.mikan_base
        return tuple(
            PickOption(
                index=index,
                label=group.name,
                url=mikan_group_feed(base, mikan_id, group.id),
                detail=_group_detail(group),
                group_id=group.id,
                tags=group.tags,
            )
            for index, group in enumerate(groups, start=1)
        )

    async def pick_options(self, name: str) -> tuple[PickOption, ...]:
        """列出一部番可选的单组 RSS 源。WebUI 的「选源」按钮走这里。

        不开选源会话：面板上是点按钮直接订，没有「等一个数字回复」这一步。
        """
        name = name.strip()
        if not name:
            return ()
        match = await self._deps.matcher.by_title(name)
        mikan_id, groups = await self._mikan_groups(name, match)
        if not mikan_id or not groups:
            return ()
        return self._build_options(mikan_id, groups)

    async def choose(self, umo: str, index: int, *, sender: str = "", code: str = "") -> Reply:
        deps = self._deps
        session = deps.picker.get(umo, sender, code=code)
        if session is None:
            return Reply.plain("选源已过期，原订阅保持不变。重新发 /sub 即可再选。")
        option = session.option(index)
        if option is None:
            return Reply.plain(f"列表里没有第 {index} 项。")
        deps.picker.drop(umo, sender, code=session.code)
        if session.kind != "sub" or not session.sub_id:
            return Reply.plain("选择已失效，请重新发 /sub。")
        changed = await deps.store.execute(
            "UPDATE subscriptions SET url=? WHERE id=? AND umo=? AND name=? AND url=? AND enabled=1 AND subject_id=?",
            (
                option.url,
                session.sub_id,
                umo,
                session.name,
                session.original_url,
                session.subject_id,
            ),
        )
        if not changed:
            return Reply.plain("这条订阅已被更改、暂停或移除，未覆盖。请重新发 /sub。")
        if deps.conf.rss_first_poll_silent and option.url != session.original_url:
            sub = await deps.store.find_subscription(umo, session.name)
            if sub and sub.id == session.sub_id and sub.url == option.url:
                await self._silence_history(sub)
        return Reply.plain(
            f"「{session.name}」已切换到{option.label}。"
            if not option.group_id
            else f"「{session.name}」已固定为「{option.label}」，只推这个组的新资源。"
        )

    async def _commit(
        self,
        umo: str,
        *,
        name: str,
        target: str,
        subject_id: int = 0,
        cover: str = "",
        notes: Sequence[str] = (),
    ) -> Reply:
        """把一个已经确定的地址落库，并回一张结果卡。"""

        deps = self._deps
        conf = deps.conf
        url = normalize_feed_url(target, rsshub_base=conf.rsshub_base, mikan_base=conf.mikan_base)
        if not url:
            return Reply.plain("这个地址我看不懂，给一个 http(s) 开头的 RSS 链接吧。")

        excludes = expand_excludes(await excludes_for(deps, umo))
        existing = await deps.store.find_subscription(umo, name)
        if existing:
            return Reply.plain(f"「{name}」已有订阅，保留原来源与过滤条件。请在面板里换源。")
        try:
            ok, detail, count = await asyncio.wait_for(deps.hub.rss.probe(url), timeout=12)
        except Exception as exc:  # noqa: BLE001
            ok, detail, count = False, type(exc).__name__, 0
        sub = Subscription(
            id=0,
            umo=umo,
            name=name,
            url=url,
            enabled=True,
            subject_id=subject_id,
            excludes=excludes,
            error="" if ok else detail,
        )
        try:
            saved = await deps.store.add_subscription(sub, create_only=True)
            if saved is not sub:
                return Reply.plain(f"「{name}」已订阅，原有设置已保留。")
        except ValueError as error:
            return Reply.plain(str(error))

        silenced = 0
        if ok and conf.rss_first_poll_silent:
            silenced = await self._silence_history(sub)
        await deps.store.set_subscription_state(
            sub.id, last_checked=time.time() if ok else 0.0, error="" if ok else detail
        )

        lines = [f"名称：{sub.name}"]
        if ok:
            lines.append(f"探测：正常，当前 {count} 条")
            lines.append(f"最新：{detail}")
            if silenced:
                lines.append(f"已把现有 {silenced} 条标记为已读，只推之后的新条目")
        else:
            lines.append(f"探测：失败（{detail}）")
            lines.append("订阅仍然建好了，下一轮会自动重试")
        if subject_id:
            lines.append(f"关联条目：Bangumi ID {subject_id}")
        if excludes:
            head = "、".join(excludes[:6])
            tail = f" 等 {len(excludes)} 项" if len(excludes) > 6 else ""
            lines.append(f"已套用本会话排除项：{head}{tail}")
        lines.extend(notes)
        reply = await self._notice(
            umo,
            eyebrow="SUBSCRIBE",
            title="订阅已就绪" if ok else "订阅已建立（源暂时不可用）",
            subtitle=f"每 {conf.rss_interval_minutes} 分钟检查一次",
            lines=lines,
            cover=cover,
            link=url,
            stamp="FEED" if ok else "ALERT",
        )
        reply.subscription_name = sub.name
        return reply

    async def _silence_history(self, sub: Subscription) -> int:
        """把订阅当前已有的条目一次性标记为已读，返回条数。"""

        deps = self._deps
        try:
            items = await asyncio.wait_for(deps.hub.rss.poll(sub.url, limit=200, ttl=0), timeout=12)
        except Exception as error:  # noqa: BLE001 - 静默失败不影响订阅建立
            deps.activity.warn("rss", f"{sub.name} 初次同步失败 · {type(error).__name__}")
            reason = type(error).__name__
            await deps.store.atomic(lambda conn: feeds.failed(conn, sub, reason, False))
            return 0
        blocked = await effective_excludes(deps, sub.umo)
        matched = [
            item
            for item in items
            if sub.matches(item.title) and not blocked_by(item.title, blocked)
        ]
        await deps.store.atomic(
            lambda conn: feeds.collect(conn, sub, matched, deps.conf, baseline_only=True)
        )
        return len(matched)

    # ------------------------------------------------------------------
    # /sub_exclude
    # ------------------------------------------------------------------
    async def excludes(self, umo: str, raw: str) -> Reply:
        """管理「本会话排除项」。

        为什么做成会话级而不是「每条订阅各设一份」：用户想屏蔽的东西
        （繁体、720p、合集、生肉）几乎不随番剧变化，逐条去设等于让人放弃。
        这里存一份会话清单，新订阅自动套用，「apply」 还能一次刷到已有订阅上。
        """
        deps = self._deps
        action, value = _split_action(raw)
        current = list(await excludes_for(deps, umo))
        words = [word for word in re.split(r"[\s,，、|]+", value) if word]

        if action in {"preset", "预设", "presets"}:
            return await self._notice(
                umo,
                eyebrow="EXCLUDE PRESETS",
                title="可用的排除预设",
                subtitle="用 /sub_exclude add <名字> 直接勾上",
                lines=[
                    *(f"{name}｜命中：{'、'.join(items)}" for name, items in EXCLUDE_PRESETS),
                    "",
                    "想让所有会话都生效？在 Dashboard 的「全局排除项」里填，这里只管本会话。",
                ],
                stamp="FILTER",
            )
        if action in {"add", "加", "添加", "屏蔽"}:
            if not words:
                return Reply.plain(
                    "用法：/sub_exclude add 繁体 720p，预设名用 /sub_exclude preset 看。"
                )
            current = await set_excludes(deps, umo, [*current, *words])
        elif action in {"del", "delete", "rm", "remove", "删", "删除"}:
            if not words:
                return Reply.plain("用法：/sub_exclude del 繁体")
            drop = {word.lower() for word in words}
            current = await set_excludes(
                deps, umo, [item for item in current if item.lower() not in drop]
            )
        elif action in {"clear", "清空", "重置"}:
            current = await set_excludes(deps, umo, ())
        elif action in {"apply", "同步", "刷新"}:
            touched = await deps.store.apply_excludes(umo, expand_excludes(current))
            return await self._notice(
                umo,
                eyebrow="EXCLUDE",
                title=f"已把本会话排除项刷到 {touched} 条订阅",
                subtitle="全局层无需回刷，每轮轮询都会现取",
                lines=self._exclude_lines(tuple(current), global_excludes(deps)),
                stamp="FILTER",
            )
        elif action not in {"", "list", "查看", "show"}:
            return Reply.plain(
                "用法：/sub_exclude [list|add <词>|del <词>|clear|preset|apply]\n"
                "add/del 可以一次给多个词，用空格或逗号分隔。"
            )

        shared = global_excludes(deps)
        return await self._notice(
            umo,
            eyebrow="EXCLUDE",
            title="本会话排除项" if current else "本会话还没设排除项",
            subtitle="全局层由 Dashboard 配置，这里叠加在它之上",
            lines=self._exclude_lines(tuple(current), shared),
            stamp="FILTER",
        )

    @staticmethod
    def _exclude_lines(chosen: tuple[str, ...], shared: tuple[str, ...] = ()) -> list[str]:
        """把三层来源和「实际过滤哪些词」分开展示。

        为什么要把层次写清楚：用户最常见的困惑是「我明明删掉了排除项，怎么还在过滤」——
        因为过滤有三层（Dashboard 全局层、本会话层、单条订阅自己的 「excludes」），
        指令只能改中间那层。不写明白就只能靠猜。

        「已勾选」和「实际过滤」也分开：勾的是 「繁体」，真正参与过滤的是
        「繁体 / 繁日 / CHT / BIG5」，只显示前者会让人以为漏了写法，
        只显示后者又看不懂自己勾过什么。
        """
        lines: list[str] = []
        if shared:
            lines.append(f"全局层（{len(shared)}，Dashboard 设）：{'、'.join(shared)}")
        if chosen:
            lines.append(f"本会话（{len(chosen)}）：{'、'.join(chosen)}")
        else:
            lines.append("本会话：还没勾，/sub_exclude add 繁体 720p 开始。")
        merged = tuple(dict.fromkeys((*shared, *chosen)))
        expanded = expand_excludes(merged)
        if expanded and len(expanded) != len(merged):
            lines.append(f"两层合并后实际过滤（{len(expanded)}）：{'、'.join(expanded)}")
        lines.append("命中任一词的发布都会被丢掉，大小写不敏感。")
        lines.append("预设清单：/sub_exclude preset")
        return lines

    # ------------------------------------------------------------------
    # /unsub /unsub_all
    # ------------------------------------------------------------------
    async def remove(self, umo: str, name: str) -> Reply:
        name = name.strip()
        if not name:
            return Reply.plain("用法：/unsub <名称>，名称用 /sub_list 查。")
        sub = await self._find(umo, name)
        if sub is None:
            return Reply.plain(f"这个会话里没有叫「{name}」的订阅。")
        await self._deps.store.delete_subscription(sub.id)
        self._deps.activity.info("rss", f"退订 {sub.name}")
        return Reply.plain(f"已退订「{sub.name}」。")

    async def clear(self, umo: str) -> Reply:
        removed = await self._deps.store.delete_subscriptions(umo)
        if not removed:
            return Reply.plain("这个会话本来就没有订阅。")
        return Reply.plain(f"已清空这个会话的 {removed} 条订阅。")

    # ------------------------------------------------------------------
    # /sub_list /sub_state /sub_status
    # ------------------------------------------------------------------
    async def listing(self, umo: str) -> Reply:
        deps = self._deps
        subs = await deps.store.list_subscriptions(umo)
        if not subs:
            return Reply.plain("还没有订阅。试试 /sub 迷宫饭 —— 只给名字我会自己找源。")
        lines = []
        for index, sub in enumerate(subs, start=1):
            flag = "启用" if sub.enabled else "暂停"
            checked = _stamp(sub.last_checked)
            tail = f"上次检查 {checked}" if checked else "尚未检查"
            if sub.error:
                tail = f"异常：{sub.error[:60]}"
            lines.append(f"{index}. {sub.name}（{flag}）· {tail}")
            lines.append(f"    {sub.url}")
        target = await deps.store.get_pref(umo, PREF_TARGET)
        if target:
            lines.append(f"推送目标已改为：{target}")
        return await self._notice(
            umo,
            eyebrow="SUBSCRIPTIONS",
            title=f"订阅清单（{len(subs)}/{MAX_SUBSCRIPTIONS_PER_SESSION}）",
            subtitle="/sub_state <名称> 看单条详情",
            lines=lines,
        )

    async def state(self, umo: str, name: str) -> Reply:
        sub = await self._find(umo, name.strip())
        if sub is None:
            return Reply.plain(f"没找到「{name.strip()}」这条订阅。")
        lines = [
            f"状态：{'启用' if sub.enabled else '暂停'}",
            f"上次检查：{_stamp(sub.last_checked) or '尚未检查'}",
            f"最近条目：{sub.last_item or '—'}",
            f"创建于：{_stamp(sub.created_at) or '—'}",
        ]
        if sub.keywords:
            lines.append("关键词：" + "、".join(sub.keywords))
        if sub.excludes:
            lines.append("排除词：" + "、".join(sub.excludes))
        if sub.error:
            lines.append(f"最近错误：{sub.error}")
        return await self._notice(
            umo,
            eyebrow="SUBSCRIPTION",
            title=sub.name,
            subtitle="订阅详情",
            lines=lines,
            link=sub.url,
        )

    async def status(self, umo: str, snapshot: Mapping[str, Any] | None = None) -> Reply:
        """轮询任务总览：给 「/sub_status」 用。"""

        deps = self._deps
        conf = deps.conf
        subs = await deps.store.list_subscriptions(umo)
        enabled = sum(1 for sub in subs if sub.enabled)
        broken = [sub.name for sub in subs if sub.error]
        lines = [
            f"轮询总开关：{'开' if conf.rss_enabled else '关'}",
            f"轮询间隔：{conf.rss_interval_minutes} 分钟",
            f"本会话订阅：{enabled} 启用 / {len(subs)} 总数",
            f"单源单轮上限：{conf.rss_max_items_per_poll} 条",
            f"去重记录保留：{conf.rss_history_days} 天",
        ]
        if snapshot:
            for label, key in (
                ("调度器", "running"),
                ("下次轮询", "next_rss"),
                ("下次播报", "next_push"),
                ("已轮询轮次", "polls"),
            ):
                value = snapshot.get(key)
                if value not in (None, ""):
                    lines.append(f"{label}：{_readable(value)}")
        if broken:
            lines.append("异常源：" + "、".join(broken[:6]))
        daily = await deps.store.get_pref(umo, PREF_DAILY)
        lines.append(f"本会话每日播报：{'开' if daily == '1' else '关'}")
        return await self._notice(
            umo,
            eyebrow="STATUS",
            title="订阅与推送状态",
            subtitle="我的番剧运行情况",
            lines=lines,
        )

    # ------------------------------------------------------------------
    # /sub_test
    # ------------------------------------------------------------------
    async def test(self, umo: str, token: str) -> Reply:
        """试拉一次：参数既可以是订阅名，也可以是任意地址。"""

        deps = self._deps
        conf = deps.conf
        token = token.strip()
        if not token:
            return Reply.plain("用法：/sub_test <名称|RSS地址>")
        sub = await self._find(umo, token)
        url = (
            sub.url
            if sub is not None
            else normalize_feed_url(token, rsshub_base=conf.rsshub_base, mikan_base=conf.mikan_base)
        )
        if not url:
            return Reply.plain("这个参数既不是订阅名，也不像一个地址。")
        started = time.monotonic()
        try:
            items = await deps.hub.rss.poll(url, limit=conf.rss_max_items_per_poll, ttl=0)
        except Exception as error:  # noqa: BLE001
            return Reply.plain(f"拉取失败：{error}")
        elapsed = time.monotonic() - started
        if not items:
            return Reply.plain(
                f"能连上（{elapsed:.1f}s），但没解析出条目。确认这是 RSS/Atom 地址。"
            )
        theme, _ = await style_for(deps, umo)
        html = build_feed_card(
            theme,
            sub.name if sub is not None else "订阅测试",
            items,
            width=conf.card_width,
            subtitle=f"{url}｜耗时 {elapsed:.1f}s（测试拉取，不计入去重）",
        )
        plain = "\n".join([f"测试通过，{len(items)} 条：", *(f"· {item.title}" for item in items)])
        return Reply(
            text=plain,
            card=make_card(
                html,
                plain=plain,
                title=sub.name if sub is not None else "订阅测试",
                eyebrow="FEED TEST",
                subtitle=url,
                theme=theme,
                width=conf.card_width,
            ),
        )

    # ------------------------------------------------------------------
    # 批量启停
    # ------------------------------------------------------------------
    async def set_enabled(self, umo: str, enabled: bool) -> Reply:
        changed = await self._deps.store.set_subscriptions_enabled(umo, enabled)
        if not changed:
            return Reply.plain("没有需要改动的订阅。")
        word = "恢复" if enabled else "暂停"
        return Reply.plain(f"已{word}这个会话的 {changed} 条订阅（订阅记录还留着）。")

    # ------------------------------------------------------------------
    # 导入导出
    # ------------------------------------------------------------------
    async def export(self, umo: str) -> Reply:
        payload = await self._deps.store.export_all(umo)
        text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return Reply(text=text, notes=(RAW_NOTE,))

    async def import_payload(self, umo: str, raw: str) -> Reply:
        raw = raw.strip()
        if not raw:
            return Reply.plain("用法：/sub_import <JSON>，JSON 用 /sub_export 导出。")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as error:
            return Reply.plain(f"这段 JSON 解析不了：{error}")
        if not isinstance(payload, dict):
            return Reply.plain("JSON 顶层应该是一个对象。")
        counters = await self._deps.store.import_all(payload, umo=umo)
        return Reply.plain(
            "导入完成：追番 {watchlist} 条、订阅 {subscriptions} 条、偏好 {prefs} 条，跳过 {skipped} 条。".format(
                **counters
            )
        )

    # ------------------------------------------------------------------
    # 会话偏好
    # ------------------------------------------------------------------
    async def profile(self, umo: str, action: str, value: str) -> Reply:
        """「/sub_profile get|set <主题|渲染器>」。"""

        deps = self._deps
        action = action.strip().lower()
        value = value.strip().lower()
        themes = theme_keys()
        if action in {"", "get", "查看"}:
            theme, renderer = await style_for(deps, umo)
            return Reply.plain(
                f"当前会话卡片主题：{theme}\n渲染方式：{renderer}\n"
                f"可选主题：{'、'.join(themes)}\n可选渲染：{'、'.join(RENDERERS)}"
            )
        if action not in {"set", "设置"}:
            return Reply.plain("用法：/sub_profile get 或 /sub_profile set <主题|渲染器>")
        if not value:
            return Reply.plain("要设成什么？主题：" + "、".join(themes))
        if value in themes:
            await deps.store.set_pref(umo, PREF_THEME, value)
            return Reply.plain(f"这个会话的卡片主题改成 {value} 了。")
        if value in RENDERERS:
            await deps.store.set_pref(umo, PREF_RENDERER, value)
            return Reply.plain(f"这个会话的渲染方式改成 {value} 了。")
        if value in {"reset", "默认", "重置"}:
            await deps.store.set_pref(umo, PREF_THEME, "")
            await deps.store.set_pref(umo, PREF_RENDERER, "")
            return Reply.plain("已恢复跟随全局配置。")
        return Reply.plain(
            f"不认识「{value}」。主题：{'、'.join(themes)}；渲染：{'、'.join(RENDERERS)}"
        )

    async def session(self, umo: str, action: str, value: str) -> Reply:
        """「/sub_session get|set [会话ID]」：把本会话的推送改投到别处。

        典型用法是在管理群里配好订阅，但让通知发到另一个群。
        """

        deps = self._deps
        action = action.strip().lower()
        value = value.strip()
        if action in {"", "get", "查看"}:
            target = await deps.store.get_pref(umo, PREF_TARGET)
            return Reply.plain(
                f"当前会话 ID：{umo}\n推送目标：{target or '（就发在本会话）'}\n"
                "改投别处：/sub_session set <会话ID>；恢复：/sub_session set 本会话"
            )
        if action not in {"set", "设置"}:
            return Reply.plain("用法：/sub_session get 或 /sub_session set <会话ID>")
        if not value or value in {"本会话", "self", "reset", "默认"}:
            await deps.store.set_pref(umo, PREF_TARGET, "")
            return Reply.plain("推送目标已恢复为本会话。")
        await deps.store.set_pref(umo, PREF_TARGET, value)
        return Reply.plain(f"这个会话的订阅通知以后会发到：{value}")

    async def daily(self, umo: str, switch: str) -> Reply:
        """「/日历订阅 开|关」：让本会话加入每日新番播报。"""

        deps = self._deps
        wanted = parse_switch(switch)
        if wanted is None:
            current = await deps.store.get_pref(umo, PREF_DAILY)
            return Reply.plain(
                f"本会话每日播报：{'开' if current == '1' else '关'}\n用 /日历订阅 开 或 /日历订阅 关 切换。"
            )
        await deps.store.set_pref(umo, PREF_DAILY, "1" if wanted else "")
        times = "、".join(deps.conf.push_times) or "未配置"
        if wanted:
            return Reply.plain(f"好，以后每天 {times} 在这里播报当日新番。")
        return Reply.plain("已关闭本会话的每日新番播报。")

    # ------------------------------------------------------------------
    # /rsshelp
    # ------------------------------------------------------------------
    async def help(self, umo: str) -> Reply:
        conf = self._deps.conf
        lines = [
            "完整地址：/sub 迷宫饭 https://mikanani.me/RSS/Bangumi?bangumiId=3141",
            "Mikan 单番：/sub 迷宫饭 mikan:3141",
            "Mikan 搜索：/sub 迷宫饭 mikan:迷宫饭",
            f"RSSHub 路由：/sub 每日放送 rsshub:/bangumi/tv/calendar/today（当前实例 {conf.rsshub_base}）",
            "动漫花园：/sub 迷宫饭 dmhy:迷宫饭 简体",
            "只给名字：/sub 迷宫饭 —— 自动匹配 Mikan 番剧 ID",
            "—",
            "/sub_test <名称|地址> 试拉一次，不影响去重记录",
            "/sub_list 看清单，/sub_state <名称> 看单条",
            "/sub_stop 暂停全部，/activate_subs 恢复全部",
            "/sub_session set <会话ID> 把通知改投到别的群",
            "/sub_profile set <主题> 换这个会话的卡片主题",
            "/sub_export 与 /sub_import 搬家备份",
        ]
        return await self._notice(
            umo,
            eyebrow="RSS HELP",
            title="订阅地址怎么写",
            subtitle="支持简写，不用背域名",
            lines=lines,
            stamp="HELP",
        )

    # ------------------------------------------------------------------
    # 轮询
    # ------------------------------------------------------------------
    async def poll(self, *, umo: str = "", force: bool = False) -> list[tuple[str, Notification]]:
        """轮询订阅，返回 「[(目标会话, 通知)]」，实际投递交给 Notifier。

        服务层不碰消息发送，这样 WebUI 的「立即检查」按钮和定时任务可以走同一条路径。
        """

        deps = self._deps
        conf = deps.conf
        subs = await deps.store.list_subscriptions(umo, enabled_only=True)
        if not subs:
            return []
        self._polls += 1
        gate = asyncio.Semaphore(max(1, conf.max_concurrency))

        async def one(sub: Subscription) -> tuple[str, Notification] | None:
            async with gate:
                return await self._poll_one(sub, force=force)

        outcomes = await asyncio.gather(*(one(sub) for sub in subs), return_exceptions=True)
        results: list[tuple[str, Notification]] = []
        for sub, outcome in zip(subs, outcomes, strict=False):
            if isinstance(outcome, Exception):
                deps.activity.error("rss", f"{sub.name} 轮询异常：{outcome}")
                continue
            if outcome is not None:
                results.append(outcome)
        self._pushed += len(results)
        return results

    async def _poll_one(self, sub: Subscription, *, force: bool) -> tuple[str, Notification] | None:
        deps = self._deps
        conf = deps.conf
        ttl = 0.0 if force else max(30.0, conf.rss_interval_minutes * 30.0)
        try:
            items = await deps.hub.rss.poll(sub.url, limit=120, ttl=ttl)
        except Exception as error:  # noqa: BLE001
            return await self._on_failure(sub, str(error)[:200])

        blocked = await effective_excludes(deps, sub.umo)
        matched = [
            item
            for item in items
            if sub.matches(item.title) and not blocked_by(item.title, blocked)
        ]
        cover = ""
        mapping = {}
        if (
            sub.subject_id
            and matched
            and await deps.store.filter_unseen((item.uid for item in matched), sub.umo)
        ):
            try:
                subject = await deps.hub.bangumi.subject(sub.subject_id)
                if subject is not None:
                    cover = subject.image
                    total = subject.total_episodes or subject.eps
                    if total and _peak_episode(matched) > total:
                        episodes = await deps.hub.bangumi.episodes(sub.subject_id)
                        mapping = {
                            int(ep.sort): int(ep.ep)
                            for ep in episodes
                            if ep.ep > 0
                            and ep.sort > total
                            and float(ep.ep).is_integer()
                            and float(ep.sort).is_integer()
                        }
            except Exception as error:  # noqa: BLE001 - 资料缺失不阻塞订阅
                deps.activity.warn("rss", f"{sub.name} 附加资料暂不可用 · {type(error).__name__}")
        result = await deps.store.atomic(
            lambda conn: feeds.collect(
                conn,
                sub,
                matched,
                conf,
                cover=cover,
                episode_map=mapping,
                filtered=len(items) - len(matched),
            )
        )
        if sub.error:
            deps.activity.info("rss", f"{sub.name} 已恢复正常")
        return result

    async def _merge_across_polls(
        self, sub: Subscription, fresh: list[FeedItem]
    ) -> tuple[list[FeedItem], int]:
        """跨轮次的同集归并：这一集之前推过了，就不再为它的其它版本发第二条通知。

        为什么必须跨轮次：同一个字幕组对同一集从四个片源各压一版，发布日期是**跨天**的
        （实测 CR 8/31、Baha 与 B-Global 9/1、ABEMA 还能再晚五天）。单次轮询内的归并
        只能收拢「同一批到达」的版本，先到的那一版当轮就推走，第二天后到的又是全新
        条目，一集照样刷两三条 —— 归并对这类组基本失效。

        语义是**先到先得**：跨轮次没法预知后面还会不会出更合口味的版本，所以谁先到推谁。
        真要锁定某个片源（比如「只要 Baha」），用排除项把其它片源挡在门外才是对的做法。
        例外是修订版：「01v2」 的修订号更高，照推 —— 那是字幕组在修错，压过初版才合理。

        返回 「(要推的条目, 被跳过的条数)」。窗口设为 0 等于关掉这一层。
        """

        conf = self._deps.conf
        window = conf.rss_episode_dedup_window_hours
        if window <= 0 or not fresh:
            return fresh, 0
        known = await self._deps.store.recent_episodes(sub.umo, sub.id, window_hours=float(window))
        keep, rows = feeds.merge_prior(fresh, known)
        skipped = len(fresh) - len(keep)
        if rows:
            await self._deps.store.remember_episodes(sub.umo, sub.id, rows)
        if skipped:
            self._deps.activity.info("rss", f"{sub.name} 跳过 {skipped} 条已推过那一集的其它版本")
        return keep, skipped

    async def _on_failure(self, sub: Subscription, detail: str) -> tuple[str, Notification] | None:
        """记录失败。只在「从正常变为失败」的那一次发告警，避免每轮刷屏。"""

        deps = self._deps
        deps.activity.warn("rss", f"{sub.name} 拉取失败，将自动重试")
        return await deps.store.atomic(
            lambda conn: feeds.failed(conn, sub, detail, deps.conf.rss_error_notify)
        )

    async def target_for(self, umo: str) -> str:
        """订阅通知实际要发到哪个会话（可被 「/sub_session」 改投）。"""

        try:
            target = await self._deps.store.get_pref(umo, PREF_TARGET)
        except Exception:  # noqa: BLE001
            target = ""
        return target or umo

    # ------------------------------------------------------------------
    # 给追番流程用的源推荐
    # ------------------------------------------------------------------
    def suggest(self, match: MatchResult) -> tuple[tuple[str, str], ...]:
        """一部番可用的订阅源候选，「/追番」 之后顺手推荐给用户。"""

        conf = self._deps.conf
        # 「MatchResult.title」 在一个源都没命中时返回占位串 「未知番剧」，
        # 直接拿它去拼动漫花园关键词源，等于让用户订上一条永远搜不到东西的 feed。
        # 所以这里要求至少有一个「认得出是哪部番」的源。
        identified = any((match.subject, match.season, match.data_item, match.anime1))
        title = match.title if identified else ""
        options: list[tuple[str, str]] = []
        if match.mikan_rss:
            label = "Mikan 单番" if match.data_item and match.data_item.mikan_id else "Mikan 搜索"
            options.append((label, match.mikan_rss))
        if title:
            options.append(("动漫花园", dmhy_feed(title)))
            if match.subject is not None and match.subject.id:
                options.append(
                    (
                        "RSSHub 条目",
                        rsshub_feed(conf.rsshub_base, f"/bangumi/tv/subject/{match.subject.id}"),
                    )
                )
        return tuple(options)

    # ------------------------------------------------------------------
    # 工具
    # ------------------------------------------------------------------
    async def _find(self, umo: str, name: str) -> Subscription | None:
        if not name:
            return None
        found = await self._deps.store.find_subscription(umo, name)
        if found is not None:
            return found
        if name.isdigit():
            index = int(name)
            subs = await self._deps.store.list_subscriptions(umo)
            if 1 <= index <= len(subs):
                return subs[index - 1]
        return None

    async def _notice(
        self,
        umo: str,
        *,
        eyebrow: str,
        title: str,
        lines: Sequence[str],
        subtitle: str = "",
        cover: str = "",
        link: str = "",
        stamp: str = "NOTICE",
    ) -> Reply:
        """把一组文本行包成通知卡；订阅相关的回复大多是这种形态。"""

        deps = self._deps
        conf = deps.conf
        theme, _ = await style_for(deps, umo)
        cover_data = await cover_uri(deps, cover)
        html = build_notice_card(
            theme,
            eyebrow=eyebrow,
            title=title,
            lines=list(lines),
            subtitle=subtitle,
            cover=cover_data,
            width=conf.card_width,
            stamp=stamp,
        )
        plain = "\n".join([title, *(line for line in lines if str(line).strip())])
        caption = link_caption([("订阅源", link)]) if conf.show_watch_text else ""
        plain = append_caption(plain, caption)
        return Reply(
            text=plain,
            caption=caption,
            card=make_card(
                html,
                plain=plain,
                title=title,
                eyebrow=eyebrow,
                subtitle=subtitle,
                theme=theme,
                width=conf.card_width,
            ),
        )

    def stats(self) -> dict[str, int]:
        return {"polls": self._polls, "pushed": self._pushed}


def _split_action(raw: str) -> tuple[str, str]:
    """把 「add 繁体 720p」 拆成 (动作, 其余参数)。"""

    tokens = str(raw or "").strip().split(maxsplit=1)
    action = tokens[0].strip().lower() if tokens else ""
    return action, tokens[1].strip() if len(tokens) > 1 else ""


def _group_detail(group: MikanGroup) -> str:
    """选源列表里那行小字：最后更新日期 + 一条真实发布标题。

    给样例标题是刻意的 —— 组名看不出简繁和画质，一条真实标题能看出来。
    """
    parts = [
        f"更新 {group.updated}" if group.updated else "",
        group.samples[0] if group.samples else "",
    ]
    return " · ".join(part for part in parts if part)


def _stamp(moment: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(moment)) if moment else ""


def _readable(value: Any) -> str:
    if isinstance(value, bool):
        return "运行中" if value else "已停止"
    if isinstance(value, float) and value > 1_000_000_000:
        return _stamp(value)
    return str(value)


__all__ = ["RAW_NOTE", "SubscriptionService", "split_target"]
