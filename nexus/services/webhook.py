"""下载器事件接收、按群分发和资源记账。群追番与用户已看不会被自动推进。"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from astrbot.api import logger

from ..episode_numbers import episode_label, episode_number, inner_episode, progress_episode
from ..models import Notification, Subject
from ..titles import qualify_season
from .base import Deps
from .groups import download_allowed
from .notifier import Notifier
from .search import RESOLVE_CANDIDATES, pick_by_season
from .watchlist import (
    WatchlistService,
    ensure_watch,
)

# 事件标识 → 本插件内部 kind。AutoBangumi 各版本字段名不统一，
# 这里把见过的写法全列出来，识别不出再走字段推断。
EVENT_ALIASES: dict[str, str] = {
    "new_episode": "new_episode",
    "new": "new_episode",
    "update": "new_episode",
    "rss_update": "new_episode",
    "download_start": "download_start",
    "download_started": "download_start",
    "start": "download_start",
    "download_complete": "download_complete",
    "download_completed": "download_complete",
    "download": "download_complete",
    "complete": "download_complete",
    "rename_complete": "rename_complete",
    "rename_completed": "rename_complete",
    "rename": "rename_complete",
    "download_error": "download_error",
    "download_failed": "download_error",
    "error": "download_error",
    "rss_error": "rss_error",
    "rss_failed": "rss_error",
    # —— ani-rss（NotificationStatusEnum）——
    # ani-rss 的 Webhook body 只能塞占位符，「${action}」 出来是中文动作名、
    # 「${emoji}」 是对应表情。两种都收，用户就不必在 body 里手写死事件名。
    "开始下载": "download_start",
    "🎈": "download_start",
    "下载完成": "download_complete",
    "🎉": "download_complete",
    "缺少集数": "episode_missing",
    "缺集": "episode_missing",
    "episode_missing": "episode_missing",
    "missing": "episode_missing",
    "omit": "episode_missing",
    "⛔": "episode_missing",
    "发生错误": "download_error",
    "❌": "download_error",
    "订阅完结": "series_completed",
    "series_completed": "series_completed",
    "subscription_completed": "series_completed",
    "🎊": "series_completed",
    "摸鱼检测": "idle_warning",
    "摸鱼": "idle_warning",
    "idle_warning": "idle_warning",
    "procrastinating": "idle_warning",
    "🐟": "idle_warning",
    # —— 整理入库（ani-rss 无此状态，AutoBangumi 有）——
    "整理完成": "rename_complete",
    "重命名完成": "rename_complete",
}

# 事件 → 事件描述短语，用作卡片副标题。
KIND_PHRASE = {
    "new_episode": "新集已更新",
    "download_start": "开始下载",
    "download_complete": "下载完成",
    "rename_complete": "已整理入库",
    "download_error": "下载失败",
    "rss_error": "RSS 抓取异常",
    "episode_missing": "缺集提醒",
    "series_completed": "本季完结",
    "idle_warning": "久未更新",
    "test": "连通性测试",
}

# 这些事件意味着「这一集已经能看了」，可以顺手推进追番进度。
PROGRESS_KINDS = frozenset({"rename_complete", "download_complete"})

# 订阅级提醒没有本次单集，ani-rss 占位符默认给出的 1 不能当作真实集号。
SERIES_KINDS = frozenset({"series_completed", "idle_warning", "rss_error", "episode_missing"})

#: 自动建了追番条目时追加到卡片正文的一行。
#: 悄悄改用户数据是大忌，卡片里必须能看出「表里为什么多了一条」。
AUTO_WATCH_LINE = "已自动加入追番表"

# 归一化事件串时要抹掉的装饰字符。有人喜欢在模板里写 「[下载完成]」。
_EVENT_TRIM = "[]【】()（）「」<>《》:：·|/\\'\"“”"

# 这些别名太通用（一句话里随便就能撞上 「start」），只允许精确命中，不参与
# 宽松的子串匹配，免得把一整段描述文本误判成事件名。
_STRICT_ONLY = frozenset(
    {"new", "start", "update", "download", "complete", "rename", "error", "missing", "omit"}
)

# 宽松匹配的候选表：长别名排前面，「download_error」 才不会被 「download」 抢走。
_LOOSE_ALIASES: tuple[tuple[str, str], ...] = tuple(
    sorted(
        ((key, kind) for key, kind in EVENT_ALIASES.items() if key not in _STRICT_ONLY),
        key=lambda pair: len(pair[0]),
        reverse=True,
    )
)

# 请求头里可以带 token 的几种常见写法。
TOKEN_HEADERS = ("x-webhook-token", "x-token", "authorization")

# 上游没有封面时塞的占位图。原样当封面渲染会得到一张空白，不如干脆不给，
# 让 「_cover_for」 去 Bangumi 补一张真海报。
PLACEHOLDER_COVERS = ("docs.wushuo.top/null.png", "/null.png")

# 「S01E05」/「s1e5.5」 这类进度串。ani-rss 的 「${text}」 天然带它，
# 于是就算用户没在 body 里单独写 episode 字段，进度回填也不会失效。
EPISODE_PATTERN = re.compile(r"S(\d{1,2})E(\d+(?:\.\d+)?)(?![\d.])", re.IGNORECASE)

#: 链接里的 Bangumi 条目 ID。ani-rss 每条通知都带 「${bgmUrl}」，这是全链路唯一
#: 零歧义的作品标识 —— 靠标题反查季度必然出错（Bangumi 搜索压根不认季度后缀），
#: 拿到 ID 就不用猜。
SUBJECT_URL_PATTERN = re.compile(r"(?:bgm|bangumi)\.tv/subject/(\d+)")

#: 疑似本机路径的行。上游 「${message}」 默认文案会把下载目录整段带上，
#: 原样播进群里等于公开自己的磁盘结构，没人需要知道。
_LOCAL_PATH = re.compile(r"[A-Za-z]:[\\/]|/(?:root|home|mnt|media|srv|opt|vol\w*|downloads?)/")

#: 「${message}」 回落入卡时逐行清掉的残渣：模板里没填上的空字段、纯 emoji 行。
_EMPTY_FIELD = re.compile(r"^[\w \u4e00-\u9fff]{1,12}[:：]\s*$")


class WebhookAuthError(Exception):
    """token 校验失败。"""


class WebhookService:
    """Webhook 事件的解析、路由与投递。"""

    def __init__(
        self,
        deps: Deps,
        *,
        notifier: Notifier,
        watchlist: WatchlistService | None = None,
    ) -> None:
        self._deps = deps
        self._notifier = notifier
        self._watchlist = watchlist
        self._received = 0
        self._rejected = 0
        self._delivered = 0
        self._silenced = 0
        self._created = 0
        self._last_at = 0.0
        self._last_kind = ""

    # ------------------------------------------------------------------
    # 入口
    # ------------------------------------------------------------------
    async def handle(
        self,
        raw: Any,
        *,
        token: str = "",
        headers: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        """处理一次 Webhook 请求，返回可直接 JSON 化的结果。

        任何异常都会被上层转成 HTTP 4xx/5xx；这里只负责业务判断。
        """
        deps = self._deps
        conf = deps.conf
        if not conf.webhook_enabled:
            raise WebhookAuthError("Webhook 未启用，请先在插件配置里打开 webhook_enabled")
        self._verify(conf.webhook_token, token, headers)

        payload = _as_mapping(raw)
        if payload is None:
            raise ValueError("请求体不是 JSON 对象")

        self._received += 1
        notification = await self.build(payload)
        self._last_at = time.time()
        self._last_kind = notification.kind

        targets = await self.targets_for(notification)
        silent = notification.kind in self.silent_kinds() or (
            notification.kind == "rss_error" and not conf.rss_error_notify
        )
        if not targets:
            deps.activity.warn("webhook", f"{notification.title} 没有匹配的推送目标")
            return {"ok": True, "kind": notification.kind, "delivered": 0, "targets": 0}

        # 先记账，再发卡片。
        # 通知链路要拉封面、调人格 LLM、渲染卡片，任何一步炸了都不该让
        # 「这集已经入库」这条既成事实丢掉；回填只碰数据库，几乎不会失败。
        # 也正因如此，静默事件同样要回填 —— 静默的意义就是「只记账，不刷屏」。
        created: tuple[str, ...] = ()
        if notification.kind in PROGRESS_KINDS:
            created = await self._sync_watchlist(notification, targets)
        # 所有目标同事务入队，只给确实补建了条目的目标添加说明。
        overrides = {}
        if created:
            with_note = replace(notification, lines=(*notification.lines, AUTO_WATCH_LINE))
            if set(created) == set(targets):
                notification = with_note
            else:
                overrides = dict.fromkeys(created, with_note)
        sent = await self._notifier.dispatch(
            notification,
            targets,
            channel="webhook",
            silent="已按设置静默" if silent else "",
            overrides=overrides,
            record=conf.webhook_auto_progress and notification.kind in PROGRESS_KINDS,
        )
        if silent:
            self._silenced += 1
        self._delivered += sent
        tail = "静默记账" if silent else f"→ {sent}/{len(targets)}"
        deps.activity.info("webhook", f"{notification.title} · {notification.kind} {tail}")
        return {
            "ok": True,
            "kind": notification.kind,
            "title": notification.title,
            "delivered": sent,
            "targets": len(targets),
            "silent": silent,
            "created": len(created),
        }

    def silent_kinds(self) -> frozenset[str]:
        """配置里声明的「只记录事件、不发卡片」集合。

        用户可能写内部 kind（「download_complete」）、上游中文动作名（「下载完成」）
        甚至 emoji，统一折成内部 kind 再比对，免得因为写法不同而静默失效。
        """
        folded: set[str] = set()
        for item in self._deps.conf.webhook_silent_kinds:
            token = str(item).strip()
            if not token:
                continue
            folded.add(fold_event(token) or token.lower())
        return frozenset(folded)

    def _verify(self, expected: str, token: str, headers: Mapping[str, str] | None) -> None:
        """校验 token。没配 token 就不校验，但 README 会明确劝配。"""
        if not expected:
            return
        provided = token.strip()
        if not provided and headers:
            lowered = {str(key).lower(): str(value) for key, value in headers.items()}
            for name in TOKEN_HEADERS:
                value = lowered.get(name, "").strip()
                if value:
                    provided = value.removeprefix("Bearer ").removeprefix("bearer ").strip()
                    break
        if provided != expected:
            self._rejected += 1
            self._deps.activity.warn("webhook", "token 校验失败，已拒绝")
            raise WebhookAuthError("token 不匹配")

    # ------------------------------------------------------------------
    # 解析
    # ------------------------------------------------------------------
    async def build(self, raw: Mapping[str, Any]) -> Notification:
        """原始 JSON → 「Notification」。"""
        kind = classify(raw)
        title = _first(raw, "title", "official_title", "name", "bangumi_name") or "未知番剧"
        season = _as_int(_first(raw, "season", "season_num"))
        episode = episode_number(_first(raw, "episode", "episode_num", "ep"))
        # ani-rss 的驼峰字段是订阅统计，可能是资源条数或最大集号，不能覆盖本次事件。
        # 其他下载器显式提供的季内集数别名仍保留，避免破坏已有自定义接入。
        current = episode_number(_first(raw, "current_episode", "current_ep"))
        subscription_progress = _as_int(_first(raw, "currentEpisodeNumber"))
        total = _as_int(_first(raw, "total_episodes", "totalEpisodeNumber", "total_ep", "eps"))
        cover = _first(raw, "poster_url", "poster", "image", "cover")
        if cover and any(mark in cover for mark in PLACEHOLDER_COVERS):
            cover = ""
        link = _first(raw, "url", "link", "torrent_url", "web_url")
        error = _first(raw, "error_msg", "error", "err_msg")
        message = _first(raw, "message", "msg", "text")
        if not episode:
            # body 里没写集数字段时，从正文里的 「S01E05」 反推，
            # 这样最小化的 ani-rss 模板也能驱动进度回填。
            hint_season, hint_episode = parse_episode_marker(message)
            episode = hint_episode
            season = season or hint_season
        if kind in SERIES_KINDS:
            episode = current = 0.0
        # 条目 ID 从链接里捡：显式字段 → 「url」 → 连 「${message}」 都翻一遍，
        # 用户的 body 模板哪种写法都不至于白丢这个信息。
        subject_id = parse_subject_id(
            _first(raw, "subject_id", "bgm_id", "bangumi_id", "bgm_url", "bgmUrl"),
            link,
            message,
        )
        # 条目详情最多取一次，总集数和封面共用 —— 两处各自去查会把同一个 ID 打两遍；
        # 虽然有 HTTP 缓存兜着，缓存过期那一刻仍然是实打实的两发请求。模板已经把这
        # 两样都给全了（或明确不要封面）就一次都不查。
        needs_subject = bool(subject_id) and (
            not total or (not cover and self._deps.conf.enable_cross_match)
        )
        subject = await self._subject_for(subject_id) if needs_subject else None
        if subject is not None:
            # 模板里没写总集数就从条目上取 —— 卡片上那句「共 12 集」不该因为用户的
            # body 少填一个占位符就消失，回填时的连续编号判定也要靠它。
            total = total or int(subject.total_episodes or 0)
        if subject_id:
            # 季内集数：只给了连续编号（第三季的第 3 集写成 27）时，去分集表把它换回
            # 3。这一步只在编号明显超出总集数时才真的发请求，普通番剧零额外开销。
            current = current or await self._inner_for(subject_id, episode, total)

        lines: list[str] = []
        inner = current or episode
        unresolved = bool(total and int(inner) > total)
        event_episode = 0.0 if unresolved else inner
        marker = _episode_marker(season, event_episode) if event_episode else ""
        progress = _progress_line(season, episode, current, total, unresolved=unresolved)
        if progress:
            lines.append(progress)
        if event_episode and not event_episode.is_integer():
            lines.append("小数集数 / 特别篇：保留原编号，不回填正片进度")
        if subscription_progress:
            lines.append(f"订阅统计：{subscription_progress}（不代表本次下载集数）")
        details = 0
        for label, key in (
            ("种子", "torrent_name"),
            ("文件", "file_name"),
            ("大小", "size"),
            ("下载器", "downloader"),
            ("媒体库", "library"),
            ("字幕组", "subgroup"),
            ("评分", "score"),
        ):
            value = _first(raw, key, f"{key}s")
            if value:
                lines.append(f"{label}：{value}")
                details += 1
        if error:
            lines.append(f"错误：{error}")
            details += 1
        if message and not details and not inner:
            # 结构化字段一个都没解析出来才回落到上游原文 —— 解析成功时它整段都是
            # 重复内容（同样的进度、字幕组、评分再说一遍），还会顺带把本机下载路径
            # 播进群里。详见 「_message_fallback」。
            lines.extend(_message_fallback(message))
        if not lines:
            lines.append("上游没有给更多细节。")

        # 下载器把季度单独放在 「season」 字段，标题里常常一个字都不提。这里先合成
        # 带季度的展示标题，卡片标题、封面检索、追番匹配、进度回填四处就都是同一个
        # 字符串，不会出现「卡片写第一季、进度记到第三季」这种自相矛盾。
        display_title = qualify_season(title, season)
        if not cover:
            cover = await self._cover_for(display_title, subject_id, subject=subject)

        subtitle = KIND_PHRASE.get(kind, "番剧通知")
        # 人格只读本次事件，源编号、总集数和订阅统计只留在卡片上供核对。
        persona_lines = [display_title, subtitle]
        persona_lines.append(
            f"本次事件：{marker}" if marker else "本次集数未确认，请勿自行补写集数。"
        )
        subgroup = _first(raw, "subgroup", "subgroups")
        if subgroup:
            persona_lines.append(f"字幕组：{subgroup}")
        persona_lines.append("只转述上述事实，集数必须保持原值，不要自行换算或使用其他编号。")
        # 留下足够复核的数字，不记录 Body、请求头、令牌或本机下载路径。
        diagnostic = (
            f"Webhook 集数 subject={subject_id} kind={kind} "
            f"episode={episode:g} subscription={subscription_progress} "
            f"event={event_episode:g} total={total} unresolved={unresolved}"
        )
        self._deps.activity.info("webhook", diagnostic)
        logger.info(f"[我的番剧] {diagnostic}")
        if marker and kind == "new_episode":
            subtitle = f"{marker} · {subtitle}"
        return Notification(
            kind=kind,
            title=display_title,
            lines=tuple(lines),
            subtitle=subtitle,
            link=link,
            cover=cover,
            payload={
                "source": _first(raw, "source", "from") or "webhook",
                "event_id": _first(raw, "event_id", "eventId", "notification_id"),
                "season": season,
                "episode": episode,
                "current_episode": current,
                "event_episode": event_episode,
                "subscription_progress": subscription_progress,
                "persona_facts": "\n".join(persona_lines),
                "event_marker": marker,
                "total_episodes": total,
                "subject_id": subject_id,
            },
        )

    async def _cover_for(
        self, title: str, subject_id: int = 0, *, subject: Subject | None = None
    ) -> str:
        """上游没给海报时去 Bangumi 找一张，失败就算了。

        有条目 ID 就直接取那一条 —— 这是唯一不会认错季度的路径；「subject」 让调用方把
        已经取过的详情递进来，省掉重复请求。没有 ID 才退回搜索，并且多取几条交给
        「pick_by_season」 重排：Bangumi 的 「sort=match」 无视季度后缀，第三季的关键词
        照样把第一季排在首位，只取第一条必然拿错封面。
        """
        deps = self._deps
        if not title or not deps.conf.enable_cross_match:
            return ""
        if subject_id:
            if subject is None:
                subject = await self._subject_for(subject_id)
            if subject and subject.image:
                return subject.image
        try:
            found = await deps.hub.bangumi.search(title, limit=RESOLVE_CANDIDATES)
        except Exception:  # noqa: BLE001
            return ""
        picked = pick_by_season(title, found)
        return picked.image if picked else ""

    async def _subject_for(self, subject_id: int) -> Subject | None:
        """取一次条目详情，取不到返回 None（调用方一律当「不知道」处理）。

        故意不受 「enable_cross_match」 约束 —— 那个开关管的是「除 Bangumi 之外还查
        几家」（见配置项说明「关闭则只查 Bangumi，更快」），而这里查的正是 Bangumi，
        且用的是上游给定的条目 ID，零歧义、零搜索。
        """
        try:
            return await self._deps.hub.bangumi.subject(subject_id)
        except Exception:  # noqa: BLE001 - 条目可能已被删除或 API 抖动
            return None

    async def _inner_for(self, subject_id: int, episode: float, total: int) -> float:
        """编号超出本季总集数才查分集表，避免对已做偏移的集数重复换算。

        不再使用两集容差：12 集续季的源编号 13 恰好可能是季内第 1 集。
        查不到明确映射时由调用方标为未确认，不能以列表下标补出一个集号。
        """
        if not subject_id or episode <= 0 or total <= 0:
            return 0
        if episode <= total:
            return 0
        try:
            episodes = await self._deps.hub.bangumi.episodes(subject_id)
        except Exception:  # noqa: BLE001 - 分集表只是增强，拿不到就退回原样
            return 0
        inner = inner_episode(episodes, episode)
        if inner:
            self._deps.activity.info(
                "webhook", f"连续编号 {episode:g} 按 Bangumi 分集表还原为第 {inner:g} 集"
            )
        return inner

    # ------------------------------------------------------------------
    # 路由
    # ------------------------------------------------------------------
    async def targets_for(self, notification: Notification) -> tuple[str, ...]:
        deps = self._deps
        fixed = self._notifier.resolve_targets(self.fixed_targets())
        explicit = [
            row["umo"]
            for row in await deps.store.all_prefs()
            if row["key"] == "webhook_mode" and row["value"] in {"all", "selected", "watching"}
        ]
        targets = []
        for umo in dict.fromkeys((*fixed, *explicit)):
            if await download_allowed(deps, umo, notification, fixed=umo in fixed):
                targets.append(umo)
        return tuple(targets)

    def fixed_targets(self) -> tuple[str, ...]:
        """下载接收方与放送日历完全独立。"""
        return self._deps.conf.webhook_targets

    async def _sync_watchlist(
        self, notification: Notification, targets: tuple[str, ...]
    ) -> tuple[str, ...]:
        """可选的自动建条联动，仅对固定目标且未选片的群生效。"""
        deps = self._deps
        if self._watchlist is None or not deps.conf.webhook_auto_watch:
            return ()
        fixed = self._notifier.resolve_targets(self.fixed_targets())
        allowed = [
            t
            for t in targets
            if t in fixed
            and await deps.store.get_pref(t, "webhook_mode", "inherit") in {"inherit", "all"}
        ]
        created = await ensure_watch(
            deps,
            self._watchlist,
            title=notification.title,
            targets=allowed,
            cover=notification.cover,
            channel="webhook",
            total=_as_int(notification.payload.get("total_episodes")),
            subject_id=_as_int(notification.payload.get("subject_id")),
        )
        self._created += len(created)
        return created

    async def selftest(self, umo: str = "") -> dict[str, Any]:
        """给 WebUI 的「发一条测试通知」按钮用。"""
        notification = Notification(
            kind="test",
            title="我的番剧 Webhook 自检",
            lines=("这是一条测试通知。", "看到这张卡说明 Webhook 到消息平台的链路是通的。"),
            subtitle=KIND_PHRASE["test"],
        )
        targets = (umo,) if umo else self._notifier.resolve_targets(self.fixed_targets())
        sent = await self._notifier.dispatch(notification, targets)
        return {"ok": bool(sent), "delivered": sent, "targets": len(targets)}

    def stats(self) -> dict[str, Any]:
        return {
            "received": self._received,
            "rejected": self._rejected,
            "delivered": self._delivered,
            "silenced": self._silenced,
            "silent_kinds": sorted(self.silent_kinds()),
            "last_at": self._last_at,
            "last_kind": self._last_kind,
            "route": self._deps.conf.webhook_route,
            "enabled": self._deps.conf.webhook_enabled,
            "token_set": bool(self._deps.conf.webhook_token),
            # 下面四项给管理页拼「ani-rss 该怎么填」的示例用。
            # 令牌本身绝不外传，只报「设了没有」。
            "port": self._deps.conf.webhook_port,
            "bind": self._deps.conf.webhook_bind,
            "auto_progress": self._deps.conf.webhook_auto_progress,
            "auto_watch": self._deps.conf.webhook_auto_watch,
            "created": self._created,
            "notify_watchers": self._deps.conf.webhook_notify_watchers,
            "targets": list(self.fixed_targets()),
            "targets_own": bool(self._deps.conf.webhook_targets),
        }


# ---------------------------------------------------------------------------
# 纯函数：分类与字段提取（便于单测）
# ---------------------------------------------------------------------------
def fold_event(text: str) -> str:
    """把五花八门的事件写法折成内部 kind，折不出来返回空串。

    上游写法实在太杂：AutoBangumi 用 「download_complete」，ani-rss 用中文动作名，
    图省事的人会在 body 里写 「${emoji}${action}」 得到 「🎉下载完成」，还有人爱加
    方括号或空格。所以分三步：原样精确匹配 → 归一化分隔符后精确匹配 → 子串匹配。
    """
    raw = (text or "").strip().lower()
    if not raw:
        return ""
    squeezed = re.sub(r"[\s\-.]+", "_", raw.strip(_EVENT_TRIM).strip()).strip("_")
    for candidate in (raw, squeezed):
        mapped = EVENT_ALIASES.get(candidate)
        if mapped:
            return mapped
    for key, kind in _LOOSE_ALIASES:
        if key in raw:
            return kind
    return ""


def classify(raw: Mapping[str, Any]) -> str:
    """识别事件类型：先看显式字段，再按字段组合推断。"""
    explicit = _first(raw, "event", "type", "event_type", "notify_type", "action")
    if explicit:
        mapped = fold_event(explicit)
        if mapped:
            return mapped

    error = _first(raw, "error_msg", "error", "err_msg")
    if error:
        haystack = (error + " " + _first(raw, "message", "msg")).lower()
        return "rss_error" if "rss" in haystack else "download_error"

    blob = json.dumps(raw, ensure_ascii=False, default=str).lower()
    if _first(raw, "file_name", "filename"):
        return "rename_complete" if "rename" in blob else "download_complete"
    if _first(raw, "torrent_name", "torrent") and "start" in blob:
        return "download_start"
    return "new_episode"


def _episode_marker(season: int, episode: float) -> str:
    """拼出 「第 2 季第 07 集」 这样的进度串。"""
    parts = []
    if season:
        parts.append(f"第 {season} 季")
    if episode:
        parts.append(f"第 {episode_label(episode)} 集")
    return "".join(parts)


def _progress_line(
    season: int, episode: float, current: float, total: int, *, unresolved: bool = False
) -> str:
    """展示本次事件编号；转换成功才并列源编号，失败时明确说明未确认。"""
    inner = current or episode
    if unresolved:
        source = f"S{season:02d}E{episode_label(inner)}" if season else f"E{episode_label(inner)}"
        return f"源编号：{source} · 共 {total} 集（本季集数未确认，不回填进度）"
    text = _episode_marker(season, inner)
    if not text:
        return ""
    if total:
        text += f" · 共 {total} 集"
    if current and episode and current != episode:
        source = (
            f"S{season:02d}E{episode_label(episode)}" if season else f"E{episode_label(episode)}"
        )
        text += f"（源编号 {source}）"
    return f"进度：{text}"


def parse_subject_id(*texts: str) -> int:
    """从链接或正文里抠出 Bangumi 条目 ID，抠不到返回 0。

    纯数字的显式字段（「subject_id": 598058」）也认，所以第一段先试直接转整数。
    """
    for text in texts:
        value = (text or "").strip()
        if not value:
            continue
        if value.isdigit():
            return _as_int(value)
        match = SUBJECT_URL_PATTERN.search(value)
        if match:
            return _as_int(match.group(1))
    return 0


def _message_fallback(message: str) -> list[str]:
    """把上游 「${message}」 拆成能入卡的几行。

    ani-rss 的 「${message}」 是它自带的整段通知文案：标题、进度、评分、下载路径一应
    俱全，还夹着模板里没填上的空字段残渣（「TMDB: 」）和一串庆祝 emoji。只有在我们
    一个结构化字段都没解析出来时才会走到这里，即便如此也得先洗一遍：

    * 本机路径行直接丢 —— 群里没人需要知道你的 D 盘目录结构；
    * 「字段名：」 后面空着的行丢掉 —— 那是用户模板里没填的占位符；
    * 纯符号/emoji 行丢掉。
    """
    kept: list[str] = []
    for raw_line in message.splitlines():
        line = raw_line.strip()
        if not line or _LOCAL_PATH.search(line) or _EMPTY_FIELD.match(line):
            continue
        if not any(char.isalnum() or "\u4e00" <= char <= "\u9fff" for char in line):
            continue
        if line not in kept:
            kept.append(line)
    return kept[:8]


def _first(raw: Mapping[str, Any], *keys: str) -> str:
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            return str(value).strip()
    return ""


def parse_episode_marker(text: str) -> tuple[int, float]:
    """只接受正文中唯一的季集编号；多集缺集通知不能随便挑第一集。"""
    markers = {
        (_as_int(match[1]), episode_number(match[2]))
        for match in EPISODE_PATTERN.finditer(text or "")
    }
    return markers.pop() if len(markers) == 1 else (0, 0.0)


def _as_int(value: Any) -> int:
    """季号、条目 ID 与总集数只接受正整数，拒绝小数及非有限值。"""
    return progress_episode(value)


def _as_mapping(raw: Any) -> Mapping[str, Any] | None:
    """请求体可能是 dict、JSON 字符串或 bytes，三种都收。"""
    if isinstance(raw, Mapping):
        return raw
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            return None
        return parsed if isinstance(parsed, Mapping) else None
    return None


__all__ = [
    "EVENT_ALIASES",
    "KIND_PHRASE",
    "PLACEHOLDER_COVERS",
    "WebhookAuthError",
    "WebhookService",
    "classify",
    "fold_event",
    "inner_episode",
    "parse_episode_marker",
    "parse_subject_id",
]
