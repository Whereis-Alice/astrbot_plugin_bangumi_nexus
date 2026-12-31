"""Webhook 事件归类与独立监听端口解析单测。

上游 Webhook 字段五花八门，「classify」是唯一的收敛点，错判会导致推送文案
完全对不上事件。ani-rss 更极端：它的 body 只能塞占位符，事件名出来是中文
动作名或 emoji，所以别名表一旦漏项，「下载完成」 就会被当成 「新集更新」，
进度回填静静失效。这里把这些边界全部钉死。

后半段测的是独立监听端口本身：裸 HTTP 解析、超时分工（读用 「READ_TIMEOUT」、
办事用 「ACK_TIMEOUT」）、以及「慢事件先回 202、后台照样发完」这条线上踩过的坑。

最后一段测的是追番表联动的接线：补条目只认固定名单、两个开关互不牵连、
非进度事件绝不动表。相似度判定本身在 「tests/test_progress_backfill.py」 里
用真 「Store」 测过，这里不重复。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any, cast

import pytest

from nexus.config import NexusConfig
from nexus.episode_numbers import episode_number
from nexus.models import Episode, Subject
from nexus.services import webhook
from nexus.web import listener


class _Activity:
    def info(self, scope: str, text: str) -> None: ...

    def warn(self, scope: str, text: str) -> None: ...

    def error(self, scope: str, text: str) -> None: ...


class _Bangumi:
    """封面一律搜不到 —— 解析层用例不该碰网络。

    「subject」/「episodes」 也给了空实现：「build」 拿到条目 ID 之后会去补总集数和
    季内集数，缺了这两个方法，凡是 body 里带 bgm.tv 链接的用例都会炸在
    「AttributeError」 上 —— 而那跟被测的解析逻辑毫无关系。
    """

    async def search(self, keyword: str, *, limit: int = 1) -> list[Any]:
        return []

    async def subject(self, subject_id: int) -> Any:
        return None

    async def episodes(self, subject_id: int, *, limit: int = 100) -> list[Episode]:
        return []


def _service(conf: NexusConfig, *, bangumi: Any = None) -> webhook.WebhookService:
    """只装配解析层用得到的依赖，「notifier」/「store」 都不参与。

    「bangumi」 可以换成别的存根，用来给「连续编号还原」喂真实分集表并数调用次数。
    """

    deps = cast(
        Any,
        SimpleNamespace(
            conf=conf,
            activity=_Activity(),
            hub=SimpleNamespace(bangumi=bangumi or _Bangumi()),
        ),
    )
    return webhook.WebhookService(deps, notifier=cast(Any, SimpleNamespace()))


class TestClassify:
    """按显式事件名 → 错误文本 → 字段特征三级推断。"""

    @pytest.mark.parametrize("alias", ["new_episode", "new", "update", "rss_update"])
    def test_explicit_new_episode(self, alias: str) -> None:
        assert webhook.classify({"event": alias}) == "new_episode"

    @pytest.mark.parametrize(
        ("alias", "kind"),
        [
            ("download_start", "download_start"),
            ("download_started", "download_start"),
            ("start", "download_start"),
            ("download_complete", "download_complete"),
            ("download_completed", "download_complete"),
            ("download", "download_complete"),
            ("complete", "download_complete"),
            ("rename_complete", "rename_complete"),
            ("rename_completed", "rename_complete"),
            ("rename", "rename_complete"),
            ("download_error", "download_error"),
            ("download_failed", "download_error"),
            ("error", "download_error"),
            ("rss_error", "rss_error"),
            ("rss_failed", "rss_error"),
        ],
    )
    def test_all_aliases(self, alias: str, kind: str) -> None:
        assert webhook.classify({"type": alias}) == kind

    def test_alias_is_case_insensitive(self) -> None:
        assert webhook.classify({"type": "Download_Complete"}) == "download_complete"

    def test_rss_error_from_message(self) -> None:
        assert webhook.classify({"error_msg": "RSS 抓取失败"}) == "rss_error"

    def test_generic_error_from_message(self) -> None:
        assert webhook.classify({"error_msg": "磁盘满了"}) == "download_error"

    def test_file_name_implies_download_complete(self) -> None:
        assert webhook.classify({"file_name": "x.mkv"}) == "download_complete"

    def test_rename_hint_wins_over_file_name(self) -> None:
        payload = {"file_name": "x.mkv", "note": "rename done"}
        assert webhook.classify(payload) == "rename_complete"

    def test_torrent_status_start(self) -> None:
        assert webhook.classify({"torrent_name": "x", "status": "start"}) == "download_start"

    def test_empty_defaults_to_new_episode(self) -> None:
        assert webhook.classify({}) == "new_episode"


class TestKindTables:
    """文案表与进度回填集合必须与事件枚举保持同步。"""

    def test_every_kind_has_phrase(self) -> None:
        for kind in set(webhook.EVENT_ALIASES.values()):
            assert kind in webhook.KIND_PHRASE

    def test_progress_kinds(self) -> None:
        assert {"rename_complete", "download_complete"} == webhook.PROGRESS_KINDS

    def test_token_headers(self) -> None:
        assert webhook.TOKEN_HEADERS == (
            "x-webhook-token",
            "x-token",
            "authorization",
        )


class TestListenerHelpers:
    """独立端口监听器的裸 HTTP 解析：路由、长度、令牌。"""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("Nexus/Notify/", "/nexus/notify"),
            ("/a?b=c", "/a"),
            ("", "/"),
        ],
    )
    def test_normalize_route(self, raw: str, expected: str) -> None:
        assert listener._normalize_route(raw) == expected

    def test_content_length(self) -> None:
        assert listener._content_length({"content-length": "12"}) == 12

    def test_content_length_missing_or_invalid(self) -> None:
        assert listener._content_length({}) == 0
        assert listener._content_length({"content-length": "abc"}) == 0

    def test_content_length_is_clamped(self) -> None:
        """超大声明值要被夹住，避免恶意 header 触发巨额分配。"""

        huge = {"content-length": str(listener.MAX_BODY_BYTES * 10)}
        assert listener._content_length(huge) == listener.MAX_BODY_BYTES + 1

    def test_token_from_bearer(self) -> None:
        assert listener._token_from({"authorization": "Bearer abc"}) == "abc"

    def test_token_from_custom_header(self) -> None:
        assert listener._token_from({"x-webhook-token": "abc"}) == "abc"

    def test_token_missing(self) -> None:
        assert listener._token_from({}) == ""


class TestPayloadShape:
    """确保 classify 能吃下真实 JSON 串反序列化出来的结构。"""

    def test_from_json_blob(self) -> None:
        raw = json.loads('{"event":"Download Completed","file_name":"a.mkv"}')
        assert webhook.classify(raw) == "download_complete"


class TestAniRssAliases:
    """ani-rss 的 「${action}」/「${emoji}」 必须能直接当事件名用。"""

    @pytest.mark.parametrize(
        ("action", "kind"),
        [
            ("开始下载", "download_start"),
            ("下载完成", "download_complete"),
            ("缺少集数", "episode_missing"),
            ("发生错误", "download_error"),
            ("订阅完结", "series_completed"),
            ("摸鱼检测", "idle_warning"),
        ],
    )
    def test_chinese_action(self, action: str, kind: str) -> None:
        assert webhook.classify({"event": action}) == kind

    @pytest.mark.parametrize(
        ("emoji", "kind"),
        [
            ("🎈", "download_start"),
            ("🎉", "download_complete"),
            ("⛔", "episode_missing"),
            ("❌", "download_error"),
            ("🎊", "series_completed"),
            ("🐟", "idle_warning"),
        ],
    )
    def test_emoji_action(self, emoji: str, kind: str) -> None:
        assert webhook.classify({"event": emoji}) == kind

    def test_completed_still_means_download(self) -> None:
        """「订阅完结」 的英文别名不能把 「complete」 系列从下载完成那边抢走。"""

        assert webhook.classify({"event": "complete"}) == "download_complete"
        assert webhook.classify({"event": "download_completed"}) == "download_complete"

    def test_series_completed_english(self) -> None:
        assert webhook.classify({"event": "series_completed"}) == "series_completed"


class TestEpisodeNumbers:
    """集数解析：ani-rss 只保证正文里有 「S01E05」，字段可能一个都没有。"""

    def test_marker_from_text(self) -> None:
        assert webhook.parse_episode_marker("药屋少女的呢喃 S02E07 下载完成") == (2, 7)

    def test_marker_is_case_insensitive(self) -> None:
        assert webhook.parse_episode_marker("s1e12") == (1, 12)

    def test_marker_absent(self) -> None:
        assert webhook.parse_episode_marker("没有集数信息") == (0, 0)

    def test_marker_empty(self) -> None:
        assert webhook.parse_episode_marker("") == (0, 0)

    def test_half_episode_is_not_an_integer_progress(self) -> None:
        """特别篇不能截断成正片进度。"""

        assert webhook._as_int("5.5") == 0

    def test_int_string_with_spaces(self) -> None:
        assert webhook._as_int(" 7 ") == 7

    def test_non_numeric(self) -> None:
        assert webhook._as_int("第七集") == 0

    def test_blank(self) -> None:
        assert webhook._as_int("") == 0


class TestBuildFromAniRss:
    """最小化的 ani-rss body 也要能长出一张完整卡片。"""

    async def test_episode_falls_back_to_message(self) -> None:
        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build(
            {
                "event": "下载完成",
                "title": "药屋少女的呢喃",
                "message": "🎉 药屋少女的呢喃 S02E07 下载完成",
            }
        )
        assert note.kind == "download_complete"
        assert note.payload["episode"] == 7
        assert note.payload["season"] == 2
        assert "进度：第 2 季第 07 集" in note.lines

    async def test_text_key_is_read(self) -> None:
        """ani-rss 的 「${text}」 常被直接塞进 「text」 字段。"""

        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build({"event": "开始下载", "title": "X", "text": "X S01E03"})
        assert note.payload["episode"] == 3

    async def test_placeholder_cover_dropped(self) -> None:
        """ani-rss 没封面时会塞占位图，原样渲染会开天窗。"""

        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build(
            {
                "event": "开始下载",
                "title": "X",
                "poster_url": "https://docs.wushuo.top/null.png",
            }
        )
        assert note.cover == ""

    async def test_real_cover_kept(self) -> None:
        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build(
            {"event": "开始下载", "title": "X", "poster_url": "https://img/a.jpg"}
        )
        assert note.cover == "https://img/a.jpg"

    async def test_subgroup_and_score_lines(self) -> None:
        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build(
            {"event": "下载完成", "title": "X", "subgroup": "Baha", "score": "8.1"}
        )
        assert "字幕组：Baha" in note.lines
        assert "评分：8.1" in note.lines

    async def test_series_completed_subtitle(self) -> None:
        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build({"event": "订阅完结", "title": "X"})
        assert note.subtitle == "本季完结"


class Test事件集数与订阅统计:
    @pytest.mark.parametrize("aggregate", ["7", "10", "24", "${currentEpisodeNumber}"])
    async def test_补下第8集不受订阅统计影响(self, aggregate: str) -> None:
        service = _service(NexusConfig(enable_cross_match=False))
        note = await service.build(
            {
                "event": "下载完成",
                "title": "某番",
                "episode": "8",
                "currentEpisodeNumber": aggregate,
                "totalEpisodeNumber": "12",
            }
        )
        assert note.payload["event_episode"] == 8
        assert note.lines[0] == "进度：第 08 集 · 共 12 集"
        assert "订阅统计" not in note.payload["persona_facts"]
        assert "共 12 集" not in note.payload["persona_facts"]

    async def test_只有订阅统计不凭空报成下载集号(self) -> None:
        note = await _service(NexusConfig(enable_cross_match=False)).build(
            {"event": "下载完成", "title": "某番", "currentEpisodeNumber": "10"}
        )
        assert note.payload["event_episode"] == 0
        assert not any("第 10 集" in line for line in note.lines)

    @pytest.mark.parametrize("value", ["NaN", "Infinity", "-1", "1-12", "${episode}"])
    def test_非法编号不进入卡片或数据库(self, value: str) -> None:
        assert episode_number(value) == 0

    @pytest.mark.parametrize("body", [{"episode": "12.5"}, {"message": "某番 S01E12.5 下载完成"}])
    async def test_特别篇保留小数(self, body: dict[str, str]) -> None:
        note = await _service(NexusConfig(enable_cross_match=False)).build(
            {"title": "某番", "event": "下载完成", "totalEpisodeNumber": "12", **body}
        )
        assert note.payload["event_episode"] == 12.5
        assert "第 12.5 集" in note.lines[0]

    @pytest.mark.parametrize("event", ["订阅完结", "缺少集数", "RSS 抓取异常", "摸鱼检测"])
    async def test_订阅级事件不采用占位符默认的第1集(self, event: str) -> None:
        note = await _service(NexusConfig(enable_cross_match=False)).build(
            {
                "event": event if event != "RSS 抓取异常" else "rss_error",
                "title": "某番",
                "episode": "1",
                "currentEpisodeNumber": "12",
            }
        )
        assert note.payload["event_episode"] == 0

    def test_多集正文不能挑第一集(self) -> None:
        assert webhook.parse_episode_marker("缺少 S01E03、S01E05") == (0, 0)

    def test_半集不误命中整集(self) -> None:
        assert webhook.inner_episode([Episode(id=1, sort=27.5, ep=3.5)], 27) == 0
        assert webhook.inner_episode([Episode(id=1, sort=27.5, ep=3.5)], 27.5) == 3.5

    def test_重复映射不能猜(self) -> None:
        assert (
            webhook.inner_episode([Episode(id=1, sort=27, ep=3), Episode(id=2, sort=27, ep=4)], 27)
            == 0
        )


# 《超超超超超喜欢你的100个女朋友 第三季》（Bangumi 598058）的真实分集表：季内集数
# 1~12 对应连续编号 25~36 —— 前两季各 12 集，字幕组的文件名接着往下数。
_S3_NUMBERS: tuple[tuple[int, int], ...] = tuple((ep, ep + 24) for ep in range(1, 13))


def _s3_episodes(*, with_ep: bool = True) -> list[Episode]:
    """构造那张分集表。「with_ep=False」 模拟上游漏填 「ep」 字段的老条目。"""

    return [
        Episode(id=900000 + sort, sort=float(sort), ep=float(ep) if with_ep else 0.0)
        for ep, sort in _S3_NUMBERS
    ]


class _S3Bangumi:
    """会说话的 Bangumi 存根：给出 12 集的条目和 25~36 的分集表，并数调用次数。"""

    def __init__(self, *, with_ep: bool = True, eps: int = 12) -> None:
        self._with_ep = with_ep
        self._eps = eps
        self.subject_calls = 0
        self.episode_calls = 0

    async def search(self, keyword: str, *, limit: int = 1) -> list[Any]:
        return []

    async def subject(self, subject_id: int) -> Any:
        self.subject_calls += 1
        return Subject(id=subject_id, name="100 Girlfriends S3", total_episodes=self._eps)

    async def episodes(self, subject_id: int, *, limit: int = 100) -> list[Episode]:
        self.episode_calls += 1
        return _s3_episodes(with_ep=self._with_ep)


async def test_总集数未定的Webhook不会因已录入集数阻止第四集回填() -> None:
    bgm = _S3Bangumi(eps=0)

    async def lookup(sid: int) -> Subject:
        return Subject(id=sid, name="正在连载", eps=3, total_episodes=0)

    bgm.subject = lookup
    note = await _service(NexusConfig(enable_cross_match=False), bangumi=bgm).build(
        {"event": "下载完成", "title": "正在连载", "episode": "4", "subject_id": "1"}
    )
    assert note.payload["total_episodes"] == 0
    assert note.payload["event_episode"] == 4
    assert bgm.episode_calls == 0


class Test分集表反查:
    """「inner_episode」：拿字幕组的连续编号去 Bangumi 分集表里换季内集数。"""

    def test_命中真实分集表(self) -> None:
        eps = _s3_episodes()
        assert webhook.inner_episode(eps, 25) == 1
        assert webhook.inner_episode(eps, 27) == 3
        assert webhook.inner_episode(eps, 36) == 12

    def test_对不上宁可放弃(self) -> None:
        """差一点也返回 0 —— 猜错集数会直接写进追番进度，比不猜更糟。"""

        eps = _s3_episodes()
        assert webhook.inner_episode(eps, 24) == 0
        assert webhook.inner_episode(eps, 37) == 0
        assert webhook.inner_episode(eps, 99) == 0

    def test_非正数直接退出(self) -> None:
        assert webhook.inner_episode(_s3_episodes(), 0) == 0
        assert webhook.inner_episode(_s3_episodes(), -3) == 0

    def test_空表不炸(self) -> None:
        assert webhook.inner_episode([], 27) == 0

    def test_上游漏了ep字段不按下标猜集数(self) -> None:
        """分集表可能分页或缺集，缺映射就留给用户核对。"""

        eps = _s3_episodes(with_ep=False)
        assert webhook.inner_episode(eps, 25) == 0
        assert webhook.inner_episode(eps, 27) == 0
        assert webhook.inner_episode(eps, 36) == 0


class Test连续编号自动还原:
    """本次事件只有连续编号时，靠 Bangumi 分集表还原。

    这是 1.2.9 的主线：用户的 ani-rss 模板只给了 「${episode}」，年番第三季推来的是
    27，卡片会写「第 27 集 · 共 12 集」，回填还会把 12 集的条目直接顶成假完结。
    """

    @staticmethod
    def _body(**extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "event": "下载完成",
            "title": "超超超超超喜欢你的100个女朋友 第三季",
            "season": "3",
            "episode": "27",
            "url": "https://bgm.tv/subject/598058",
        }
        payload.update(extra)
        return payload

    async def test_年番第三季的27还原成第3集(self) -> None:
        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body())
        assert note.payload["subject_id"] == 598058
        assert note.payload["episode"] == 27
        assert note.payload["current_episode"] == 3
        assert note.payload["total_episodes"] == 12
        assert "进度：第 3 季第 03 集 · 共 12 集（源编号 S03E27）" in note.lines
        assert bangumi.subject_calls == 1
        assert bangumi.episode_calls == 1

    async def test_订阅统计存在也必须按本次编号查表(self) -> None:
        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body(currentEpisodeNumber="10", totalEpisodeNumber="12"))
        assert note.payload["current_episode"] == 3
        assert bangumi.subject_calls == 0
        assert bangumi.episode_calls == 1
        assert note.payload["subscription_progress"] == 10

    async def test_普通番剧不查分集表(self) -> None:
        """编号没超出总集数就是普通番剧，两个数本来一样，不该为此多打一次 API。"""

        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body(season="1", episode="7"))
        assert note.payload["current_episode"] == 0
        assert bangumi.subject_calls == 1
        assert bangumi.episode_calls == 0
        assert "进度：第 1 季第 07 集 · 共 12 集" in note.lines

    async def test_只超出两集也查表避免续季开头报错(self) -> None:
        """12 集续季的 13、14 可能正是季内第 1、2 集。"""

        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        await service.build(self._body(episode="14"))
        assert bangumi.episode_calls == 1

    async def test_没有条目ID就整段跳过(self) -> None:
        """磁力链接里没有条目 ID，此时宁可什么都不补。"""

        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body(url="magnet:?xt=urn:btih:deadbeef"))
        assert note.payload["subject_id"] == 0
        assert note.payload["current_episode"] == 0
        assert bangumi.subject_calls == 0
        assert bangumi.episode_calls == 0

    async def test_分集表拉不到就退回原样(self) -> None:
        class _Broken(_S3Bangumi):
            async def episodes(self, subject_id: int, *, limit: int = 100) -> list[Episode]:
                raise RuntimeError("分集接口抖了")

        service = _service(NexusConfig(enable_cross_match=False), bangumi=_Broken())
        note = await service.build(self._body())
        assert note.payload["current_episode"] == 0
        assert "源编号：S03E27 · 共 12 集（本季集数未确认，不回填进度）" in note.lines
        assert note.payload["event_episode"] == 0

    async def test_条目拉不到也不拦主流程(self) -> None:
        """总集数是判定前提，取不到就判不出「超出总集数」，安静退回原样。"""

        class _Broken(_S3Bangumi):
            async def subject(self, subject_id: int) -> Any:
                raise RuntimeError("条目没了")

        service = _service(NexusConfig(enable_cross_match=False), bangumi=_Broken())
        note = await service.build(self._body())
        assert note.payload["total_episodes"] == 0
        assert note.payload["current_episode"] == 0
        assert "进度：第 3 季第 27 集" in note.lines

    async def test_还原结果正是回填读的那个数(self) -> None:
        """「_sync_watchlist」 取 「current_episode or episode」，还原后才不会假完结。"""

        service = _service(NexusConfig(enable_cross_match=False), bangumi=_S3Bangumi())
        note = await service.build(self._body())
        payload = note.payload
        assert (payload["current_episode"] or payload["episode"]) == 3

    async def test_纯数字条目ID字段也认(self) -> None:
        """有人把 「subject_id」 直接写成数字，别因为不是链接就丢掉。"""

        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body(url="", subject_id="598058"))
        assert note.payload["current_episode"] == 3

    async def test_没有集数就不去猜(self) -> None:
        bangumi = _S3Bangumi()
        service = _service(NexusConfig(enable_cross_match=False), bangumi=bangumi)
        note = await service.build(self._body(episode="", message=""))
        assert note.payload["current_episode"] == 0
        assert bangumi.episode_calls == 0


class TestSilentKinds:
    """静默事件：只回填进度、不发卡片，写法要容错。"""

    def test_internal_id(self) -> None:
        service = _service(NexusConfig(webhook_silent_kinds=("download_complete",)))
        assert service.silent_kinds() == frozenset({"download_complete"})

    def test_chinese_name_is_folded(self) -> None:
        service = _service(NexusConfig(webhook_silent_kinds=("下载完成",)))
        assert service.silent_kinds() == frozenset({"download_complete"})

    def test_mixed_case_and_blanks(self) -> None:
        service = _service(
            NexusConfig(webhook_silent_kinds=("Download_Start", "", "  ", "开始下载"))
        )
        assert service.silent_kinds() == frozenset({"download_start"})

    def test_default_is_empty(self) -> None:
        assert _service(NexusConfig()).silent_kinds() == frozenset()

    def test_unknown_token_kept_verbatim(self) -> None:
        """认不出的写法原样留着，至少不会误伤别的事件。"""

        service = _service(NexusConfig(webhook_silent_kinds=("whatever",)))
        assert service.silent_kinds() == frozenset({"whatever"})


class TestFoldEvent:
    """事件名归一化。真实用户会在模板里写出各种意想不到的花样。"""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("🎈开始下载", "download_start"),
            ("🎉下载完成", "download_complete"),
            ("⛔缺少集数", "episode_missing"),
            ("❌发生错误", "download_error"),
            ("🎊订阅完结", "series_completed"),
            ("🐟摸鱼检测", "idle_warning"),
            ("🎈 开始下载", "download_start"),
            ("[下载完成]", "download_complete"),
            ("【下载完成】", "download_complete"),
        ],
    )
    def test_emoji_prefixed_action(self, text: str, expected: str) -> None:
        """「${emoji}${action}」 拼出来的串必须照样认得出。"""

        assert webhook.fold_event(text) == expected
        assert webhook.classify({"event": text}) == expected

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("download complete", "download_complete"),
            ("Download-Complete", "download_complete"),
            ("download started", "download_start"),
            ("  DOWNLOAD_ERROR  ", "download_error"),
        ],
    )
    def test_separator_variants(self, text: str, expected: str) -> None:
        """空格、连字符、大小写都归一化到下划线小写。"""

        assert webhook.fold_event(text) == expected

    def test_longer_alias_wins(self) -> None:
        """「download_error」 不能被更短的 「download」 抢走。"""

        assert webhook.fold_event("[download_error]") == "download_error"
        assert webhook.fold_event("rss_error") == "rss_error"
        assert webhook.fold_event("rss_update") == "new_episode"

    def test_generic_alias_needs_exact_hit(self) -> None:
        """通用短词只精确命中，一整段标题文本不该被误判成事件名。"""

        assert webhook.fold_event("start") == "download_start"
        assert webhook.fold_event("【ANi】某番 - 05 [1080P]") == ""
        assert webhook.fold_event("restart the container") == ""

    def test_unknown_returns_blank(self) -> None:
        assert webhook.fold_event("") == ""
        assert webhook.fold_event("   ") == ""
        assert webhook.fold_event("test") == ""

    def test_classify_falls_back_when_unfolded(self) -> None:
        """折不出来时还是走字段推断，不能因为归一化失败就崩。"""

        assert webhook.classify({"event": "test"}) == "new_episode"
        assert webhook.classify({"event": "unknown", "file_name": "x.mkv"}) == "download_complete"


class _Recorder:
    """把活动日志收下来，好断言 202 分支与后台失败真的留了痕迹。"""

    def __init__(self) -> None:
        self.infos: list[str] = []
        self.warns: list[str] = []

    def info(self, scope: str, text: str) -> None:
        self.infos.append(text)

    def warn(self, scope: str, text: str) -> None:
        self.warns.append(text)

    def error(self, scope: str, text: str) -> None:
        self.warns.append(text)


class _Writer:
    """「asyncio.StreamWriter」 的最小替身，只记下写出去的字节。"""

    def __init__(self, peer: str = "203.0.113.9") -> None:
        self.chunks: list[bytes] = []
        self.closed = False
        self._peer = (peer, 54321)

    def get_extra_info(self, name: str) -> Any:
        return self._peer if name == "peername" else None

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True

    @property
    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", "replace")


def _reader(raw: bytes, *, eof: bool = True) -> asyncio.StreamReader:
    """喂真字节的流。不 「feed_eof」 就能模拟「写一半就发呆」的对端。"""

    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    if eof:
        reader.feed_eof()
    return reader


def _raw(
    method: str = "POST",
    path: str = "/nexus/notify",
    *,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> bytes:
    """手搓一条 HTTP 请求。用真字节而不是打桩，才盯得住解析层。"""

    fields = dict(headers or {})
    if body and not any(key.lower() == "content-length" for key in fields):
        fields["Content-Length"] = str(len(body))
    head = method + " " + path + " HTTP/1.1\r\n"
    for key, value in fields.items():
        head += key + ": " + value + "\r\n"
    return head.encode("latin-1") + b"\r\n" + body


async def _ok_handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
    return {"ok": True, "echo": payload, "token": token}


def _listen(handler: Any, *, activity: Any = None) -> listener.WebhookListener:
    """构造一个不真正 bind 端口的监听器：这几组用例只走内部方法。"""

    return listener.WebhookListener(
        handler=handler,
        route="nexus/notify",
        port=19520,
        token_missing=False,
        activity=cast(Any, activity if activity is not None else _Activity()),
    )


class TestReadRequest:
    """裸字节 → 「_Request」 的解析边界。"""

    async def test_parses_request(self) -> None:
        raw = _raw(headers={"X-Webhook-Token": "abc"}, body=b'{"a":1}')
        request = await listener._read_request(_reader(raw))
        assert request.method == "POST"
        assert request.path == "/nexus/notify"
        assert request.headers["x-webhook-token"] == "abc"
        assert request.body == b'{"a":1}'

    async def test_query_and_fragment_dropped(self) -> None:
        request = await listener._read_request(_reader(_raw(path="/nexus/notify?x=1#f")))
        assert request.path == "/nexus/notify"

    async def test_method_is_upper_cased(self) -> None:
        request = await listener._read_request(_reader(_raw(method="get")))
        assert request.method == "GET"

    async def test_declared_body_too_large(self) -> None:
        raw = _raw(headers={"Content-Length": str(listener.MAX_BODY_BYTES * 4)})
        with pytest.raises(listener._RequestTooLarge):
            await listener._read_request(_reader(raw))

    async def test_malformed_request_line(self) -> None:
        with pytest.raises(listener._MalformedRequest):
            await listener._read_request(_reader(b"POST\r\n\r\n"))

    async def test_header_line_too_long(self) -> None:
        raw = _raw(headers={"X-Pad": "p" * (listener.MAX_LINE_BYTES + 16)})
        with pytest.raises(ValueError):
            await listener._read_request(_reader(raw))

    async def test_too_many_headers(self) -> None:
        headers = {"X-Pad-" + str(i): "v" for i in range(listener.MAX_HEADERS + 4)}
        with pytest.raises(ValueError):
            await listener._read_request(_reader(_raw(headers=headers)))

    async def test_empty_stream_is_incomplete(self) -> None:
        with pytest.raises(asyncio.IncompleteReadError):
            await listener._read_request(_reader(b""))


class TestServeOnce:
    """请求 → 「(状态码, 响应体)」 的路由与错误映射。"""

    async def test_probe_needs_no_token(self) -> None:
        lst = _listen(_ok_handler)
        status, body = await lst._serve_once(_reader(_raw(method="GET")))
        assert status == 200
        assert body["ready"] is True

    async def test_options_is_no_content(self) -> None:
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(_raw(method="OPTIONS", path="/anything")))
        assert status == 204

    async def test_unknown_path_is_404(self) -> None:
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(_raw(path="/nope")))
        assert status == 404

    async def test_put_is_405(self) -> None:
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(_raw(method="PUT")))
        assert status == 405

    async def test_bad_json_is_400(self) -> None:
        lst = _listen(_ok_handler)
        status, body = await lst._serve_once(_reader(_raw(body=b"not-json")))
        assert status == 400
        assert "JSON" in body["error"]

    async def test_bad_json_is_counted_and_logged(self) -> None:
        """400 也要留痕：真出事时唯一的记录曾经只在 nginx 的 access log 里。"""

        rec = _Recorder()
        lst = _listen(_ok_handler, activity=rec)
        status, _ = await lst._serve_once(_reader(_raw(body=b"not-json")))
        assert status == 400
        stats = lst.stats()
        assert stats["malformed"] == 1
        assert stats["repaired"] == 0
        # 没进业务层就不该记进 requests，否则「收到多少条」会虚高。
        assert stats["requests"] == 0
        assert any("不是合法 JSON" in text for text in rec.warns)

    async def test_missing_quotes_are_rescued(self) -> None:
        """ani-rss 模板漏了 「${message}」 那对引号时，事件不能跟着一起丢。"""

        rec = _Recorder()
        body = '{"event":"download_complete","title":"药屋","message":第 3 集完成}'
        lst = _listen(_ok_handler, activity=rec)
        status, resp = await lst._serve_once(_reader(_raw(body=body.encode("utf-8"))))
        assert status == 200
        assert resp["echo"]["event"] == "download_complete"
        assert resp["echo"]["message"] == "第 3 集完成"
        stats = lst.stats()
        assert stats["repaired"] == 1
        assert stats["malformed"] == 0
        assert stats["requests"] == 1
        # 救回来了也要提醒：不然用户永远不知道自己一直在吃容错兜底。
        assert any("容错" in text for text in rec.warns)

    async def test_empty_body_becomes_object(self) -> None:
        lst = _listen(_ok_handler)
        status, body = await lst._serve_once(_reader(_raw()))
        assert status == 200
        assert body["echo"] == {}

    async def test_oversized_body_is_413(self) -> None:
        raw = _raw(headers={"Content-Length": str(listener.MAX_BODY_BYTES * 4)})
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(raw))
        assert status == 413

    async def test_bad_request_line_is_400(self) -> None:
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(b"OOPS\r\n\r\n"))
        assert status == 400

    async def test_long_header_is_431(self) -> None:
        raw = _raw(headers={"X-Pad": "p" * (listener.MAX_LINE_BYTES + 16)})
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(raw))
        assert status == 431

    async def test_slow_client_is_408(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """读超时要回 408 而不是 400：是对端没写完，不是内容不合法。"""

        monkeypatch.setattr(listener, "READ_TIMEOUT", 0.05)
        lst = _listen(_ok_handler)
        reader = _reader(b"POST /nexus/notify HTTP/1.1\r\n", eof=False)
        status, body = await lst._serve_once(reader)
        assert status == 408
        assert body["error"] == "请求读取超时"

    async def test_token_and_payload_are_forwarded(self) -> None:
        seen: dict[str, Any] = {}

        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            seen["payload"] = payload
            seen["token"] = token
            seen["custom"] = headers.get("x-custom", "")
            return {"ok": True}

        raw = _raw(
            headers={"Authorization": "Bearer secret", "X-Custom": "1"},
            body=b'{"event":"download_complete"}',
        )
        lst = _listen(handler)
        status, _ = await lst._serve_once(_reader(raw))
        assert status == 200
        assert seen["token"] == "secret"
        assert seen["payload"]["event"] == "download_complete"
        assert seen["custom"] == "1"
        assert lst.stats()["requests"] == 1

    async def test_auth_error_is_401(self) -> None:
        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            raise webhook.WebhookAuthError("令牌不对")

        lst = _listen(handler)
        status, body = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 401
        assert body["error"] == "令牌不对"

    async def test_value_error_is_400(self) -> None:
        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            raise ValueError("缺少标题")

        lst = _listen(handler)
        status, body = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 400
        assert body["error"] == "缺少标题"


class TestDeferredInvoke:
    """这一组盯的是线上真出过的事故：人格 LLM 比读超时还慢。

    旧代码把「读请求」和「办事情」塞进同一个 15 秒 「wait_for」，于是 LLM 一慢
    就同时踩两个坑：既回 400 让推送端以为失败（可能重推），又把正在投递的
    协程取消掉（通知发一半）。现在必须是「先回 202，后台跑完」。
    """

    async def test_slow_handler_gets_202(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(listener, "ACK_TIMEOUT", 0.05)
        finished = asyncio.Event()

        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            await asyncio.sleep(0.15)
            finished.set()
            return {"ok": True, "late": True}

        recorder = _Recorder()
        lst = _listen(handler, activity=recorder)
        status, body = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 202
        assert body["pending"] is True
        assert lst.stats()["deferred"] == 1
        assert lst.stats()["pending"] == 1
        task = next(iter(lst._pending))

        # 关键断言：回过 202 之后任务必须还活着，不能被 「wait_for」 顺手取消。
        assert await asyncio.wait_for(task, timeout=2.0) == {"ok": True, "late": True}
        assert finished.is_set()
        assert lst.stats()["pending"] == 0
        assert any("202" in text for text in recorder.infos)

    async def test_deferred_failure_is_logged(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """202 之后再炸，就只剩活动日志能兜底，别让它静默消失。"""

        monkeypatch.setattr(listener, "ACK_TIMEOUT", 0.05)

        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            await asyncio.sleep(0.1)
            raise ValueError("番剧标题为空")

        recorder = _Recorder()
        lst = _listen(handler, activity=recorder)
        status, _ = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 202
        task = next(iter(lst._pending))
        with pytest.raises(ValueError):
            await task
        assert any("后台处理被拒绝" in text for text in recorder.warns)

    async def test_fast_handler_is_not_deferred(self) -> None:
        lst = _listen(_ok_handler)
        status, _ = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 200
        assert lst.stats()["deferred"] == 0
        assert lst.stats()["pending"] == 0


class TestDrainOnStop:
    """热重载时已受理的通知宁可多等几秒，也不要留下半截状态。"""

    async def test_stop_waits_for_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(listener, "ACK_TIMEOUT", 0.02)
        monkeypatch.setattr(listener, "DRAIN_TIMEOUT", 3.0)
        finished = asyncio.Event()

        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            await asyncio.sleep(0.1)
            finished.set()
            return {"ok": True}

        lst = _listen(handler)
        status, _ = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 202
        await lst.stop()
        assert finished.is_set()
        assert lst.stats()["pending"] == 0

    async def test_stop_cancels_stuck_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(listener, "ACK_TIMEOUT", 0.02)
        monkeypatch.setattr(listener, "DRAIN_TIMEOUT", 0.05)

        async def handler(payload: Any, *, token: str, headers: Any) -> dict[str, Any]:
            await asyncio.sleep(30)
            return {"ok": True}

        lst = _listen(handler)
        status, _ = await lst._serve_once(_reader(_raw(body=b"{}")))
        assert status == 202
        task = next(iter(lst._pending))
        await lst.stop()
        with pytest.raises(asyncio.CancelledError):
            await task


class TestOnClient:
    """连接层：响应真写回去了，被拒的请求也真记了一笔。"""

    async def test_writes_response_and_closes(self) -> None:
        lst = _listen(_ok_handler)
        writer = _Writer()
        await lst._on_client(cast(Any, _reader(_raw(body=b"{}"))), cast(Any, writer))
        assert writer.text.startswith("HTTP/1.1 200 OK")
        assert "application/json" in writer.text
        assert writer.closed is True

    async def test_rejection_is_counted_with_peer(self) -> None:
        recorder = _Recorder()
        lst = _listen(_ok_handler, activity=recorder)
        writer = _Writer("198.51.100.7")
        await lst._on_client(cast(Any, _reader(_raw(path="/nope"))), cast(Any, writer))
        assert writer.text.startswith("HTTP/1.1 404 ")
        assert lst.stats()["errors"] == 1
        assert any("198.51.100.7" in text for text in recorder.warns)

    async def test_client_hangup_writes_nothing(self) -> None:
        """对端半途断开时别硬写响应，也别记成服务端错误。"""

        raw = b"POST /nexus/notify HTTP/1.1\r\nContent-Length: 20\r\n\r\nabc"
        lst = _listen(_ok_handler)
        writer = _Writer()
        await lst._on_client(cast(Any, _reader(raw)), cast(Any, writer))
        assert writer.chunks == []
        assert lst.stats()["errors"] == 0


class TestListenerStartGuards:
    """裸端点绝不开：这条约束比「功能可用」优先。"""

    async def test_refuses_without_token(self) -> None:
        recorder = _Recorder()
        lst = listener.WebhookListener(
            handler=_ok_handler,
            route="nexus/notify",
            port=19521,
            token_missing=True,
            activity=cast(Any, recorder),
        )
        assert await lst.start() is False
        assert lst.running is False
        assert any("webhook_token" in text for text in recorder.warns)

    async def test_port_zero_is_opt_out(self) -> None:
        lst = listener.WebhookListener(
            handler=_ok_handler, route="nexus/notify", port=0, token_missing=False
        )
        assert await lst.start() is False
        assert lst.stats()["uptime"] == 0


class TestResponseBytes:
    """裸 HTTP 响应的字节形状。"""

    def test_reason_covers_every_used_code(self) -> None:
        for code in (200, 202, 204, 400, 401, 404, 405, 408, 413, 431, 500, 503):
            assert listener._REASON[code]

    def test_no_content_has_empty_body(self) -> None:
        raw = listener._response(204, {"ignored": True}).decode("utf-8")
        assert raw.startswith("HTTP/1.1 204 No Content")
        assert "Content-Length: 0" in raw
        assert raw.endswith("\r\n\r\n")

    def test_accepted_carries_json(self) -> None:
        raw = listener._response(202, {"ok": True}).decode("utf-8")
        assert raw.startswith("HTTP/1.1 202 Accepted")
        assert raw.endswith('{"ok": true}')

    def test_peer_of_survives_broken_writer(self) -> None:
        class _Broken:
            def get_extra_info(self, name: str) -> Any:
                raise RuntimeError("连接已经没了")

        assert listener._peer_of(cast(Any, _Broken())) == ""
        assert listener._peer_of(cast(Any, _Writer("192.0.2.5"))) == "192.0.2.5"


class _Notifier:
    """会记账的 「Notifier」 替身。

    形状必须和真 Notifier 一致：「resolve_targets」 是同步的、「dispatch」 是 async 的。
    写反了的话 「targets_for」 会 await 到一个 tuple —— 线上直接炸，单测却照过。
    """

    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[str, ...]]] = []
        self._seen: list[Any] | None = None

    def watch(self, sink: list[Any]) -> None:
        """把发出去的 「Notification」 原件也收一份 —— 要断言卡片正文时用。"""

        self._seen = sink

    def resolve_targets(self, targets: Any) -> tuple[str, ...]:
        return tuple(str(item).strip() for item in targets if str(item).strip())

    async def dispatch(self, notification: Any, targets: Any, **options: Any) -> int:
        if options.get("silent"):
            return 0
        picked = tuple(targets)
        if self._seen is not None:
            self._seen.append(notification)
        self.sent.append((notification.kind, picked))
        return len(picked)


class _Store:
    """路由层只要 「list_watch」；自动补追番还要写库，所以把两个写方法也记下来。"""

    def __init__(self, rows: tuple[tuple[str, str, str], ...] = ()) -> None:
        self._rows = rows
        self.created: list[tuple[str, str]] = []
        self.updated: list[tuple[int, int]] = []

    async def all_prefs(self):
        return [{"umo": row[0], "key": "webhook_mode", "value": "watching"} for row in self._rows]

    async def get_pref(self, umo, key, default=""):
        return (
            "watching" if key == "webhook_mode" and umo in {r[0] for r in self._rows} else default
        )

    async def list_watch(self, umo: str = "", *, status="") -> list[Any]:
        return [
            SimpleNamespace(umo=row[0], title=row[1], status=row[2], subject_id=0)
            for row in self._rows
            if (not umo or umo == row[0]) and (not status or status == row[2])
        ]

    async def upsert_watch(self, item: Any, **kwargs) -> Any:
        self.created.append((item.umo, item.title))
        item.id = len(self.created)
        return item

    async def update_watch(self, row_id: int, **fields: Any) -> None:
        self.updated.append((row_id, int(fields.get("progress", 0))))


GROUP_UMO = "default:GroupMessage:1091576468"
FRIEND_UMO = "default:FriendMessage:2127074778"
OTHER_UMO = "default:GroupMessage:1078946249"


def _routed(
    conf: NexusConfig,
    *,
    rows: tuple[tuple[str, str, str], ...] = (),
) -> tuple[webhook.WebhookService, _Notifier]:
    """装上记账 notifier 与追番表的服务实例，用来验证「卡片发给谁」。"""

    notifier = _Notifier()
    deps = cast(
        Any,
        SimpleNamespace(
            conf=conf,
            activity=_Activity(),
            hub=SimpleNamespace(bangumi=_Bangumi()),
            store=_Store(rows),
        ),
    )
    return webhook.WebhookService(deps, notifier=cast(Any, notifier)), notifier


class TestFixedTargets:
    """Webhook 链的固定收件人：「webhook_targets」 优先，留空退回 「push_targets」。

    拆成两个字段是为了让「下载通知进群、每日播报留私聊」这种常见搭配不用互相
    牵扯；而退回规则保证老配置（根本没有这个字段）行为一字不变。
    """

    def test_专用名单优先(self) -> None:
        service, _ = _routed(NexusConfig(webhook_targets=(GROUP_UMO,), push_targets=(FRIEND_UMO,)))
        assert service.fixed_targets() == (GROUP_UMO,)

    def test_留空不复用日历名单(self) -> None:
        service, _ = _routed(NexusConfig(push_targets=(FRIEND_UMO,)))
        assert service.fixed_targets() == ()

    def test_两个都空就是空(self) -> None:
        service, _ = _routed(NexusConfig())
        assert service.fixed_targets() == ()

    def test_stats_报告名单与来源(self) -> None:
        own, _ = _routed(NexusConfig(webhook_targets=(GROUP_UMO,), push_targets=(FRIEND_UMO,)))
        assert own.stats()["targets"] == [GROUP_UMO]
        assert own.stats()["targets_own"] is True
        fallback, _ = _routed(NexusConfig(push_targets=(FRIEND_UMO,)))
        assert fallback.stats()["targets"] == []
        assert fallback.stats()["targets_own"] is False

    async def test_关掉追番联动只发固定名单(self) -> None:
        service, _ = _routed(
            NexusConfig(
                webhook_targets=(GROUP_UMO,),
                push_targets=(FRIEND_UMO,),
                webhook_notify_watchers=False,
                enable_cross_match=False,
            ),
            rows=((FRIEND_UMO, "药屋少女的呢喃", "watching"),),
        )
        note = await service.build({"event": "下载完成", "title": "药屋少女的呢喃"})
        assert await service.targets_for(note) == (GROUP_UMO,)

    async def test_打开追番联动会并上追番会话(self) -> None:
        service, _ = _routed(
            NexusConfig(
                webhook_targets=(GROUP_UMO,),
                webhook_notify_watchers=True,
                enable_cross_match=False,
            ),
            rows=(
                (FRIEND_UMO, "药屋少女的呢喃", "watching"),
                (OTHER_UMO, "跃动青春", "watching"),
            ),
        )
        note = await service.build({"event": "下载完成", "title": "药屋少女的呢喃"})
        assert await service.targets_for(note) == (GROUP_UMO, FRIEND_UMO)

    async def test_rss_错误不打扰追番会话(self) -> None:
        """抓取失败属于运维信息，只报给固定名单。"""

        service, _ = _routed(
            NexusConfig(
                webhook_targets=(GROUP_UMO,),
                webhook_notify_watchers=True,
                enable_cross_match=False,
            ),
            rows=((FRIEND_UMO, "药屋少女的呢喃", "watching"),),
        )
        note = await service.build(
            {"event": "rss_error", "title": "药屋少女的呢喃", "error_msg": "RSS 抓取失败"}
        )
        assert note.kind == "rss_error"
        assert await service.targets_for(note) == (GROUP_UMO,)

    async def test_自检发给专用名单(self) -> None:
        service, notifier = _routed(
            NexusConfig(webhook_targets=(GROUP_UMO,), push_targets=(FRIEND_UMO,))
        )
        result = await service.selftest()
        assert result == {"ok": True, "delivered": 1, "targets": 1}
        assert notifier.sent == [("test", (GROUP_UMO,))]


class _Watchlist:
    """「WatchlistService」 替身，只实现自动补追番用到的两件事。

    「matching_titles」 按会话给答案而不是真算相似度 —— 相似度已经在
    「tests/test_progress_backfill.py」 里用真 「Store」 测过，这里要验的是接线：
    哪些会话会被查、哪些会话会被建。
    """

    def __init__(self, *, has: tuple[str, ...] = ()) -> None:
        self._has = has
        self.asked: list[str] = []
        self.resolved: list[tuple[str, int]] = []

    async def matching_titles(self, umo: str, title: str, *, threshold: float = 0.0) -> list[Any]:
        self.asked.append(umo)
        if umo not in self._has:
            return []
        row = SimpleNamespace(id=9, umo=umo, title=title, status="watching", progress=0, total=0)
        return [row]

    async def resolve_subject(self, title: str, *, subject_id: int = 0) -> Any:
        """线上会去 Bangumi 借元数据；这里一律搜不到，走「宁可少几个字段」那条路。"""

        self.resolved.append((title, subject_id))
        return None


def _wired(
    conf: NexusConfig,
    *,
    rows: tuple[tuple[str, str, str], ...] = (),
    has: tuple[str, ...] = (),
) -> tuple[webhook.WebhookService, _Notifier, _Store, _Watchlist]:
    """接上追番表的服务实例，用来验证「表会不会被动、被动的是谁」。"""

    notifier = _Notifier()
    store = _Store(rows)
    watchlist = _Watchlist(has=has)
    deps = cast(
        Any,
        SimpleNamespace(
            conf=conf,
            activity=_Activity(),
            hub=SimpleNamespace(bangumi=_Bangumi()),
            store=store,
        ),
    )
    service = webhook.WebhookService(
        deps, notifier=cast(Any, notifier), watchlist=cast(Any, watchlist)
    )
    return service, notifier, store, watchlist


def _download(**extra: Any) -> dict[str, Any]:
    """一条典型的 ani-rss 「下载完成」 请求体。"""

    body: dict[str, Any] = {"event": "下载完成", "title": "药屋少女的呢喃", "episode": "3"}
    body.update(extra)
    return body


class Test首推补追番接线:
    """下载器第一次推某部番过来时，追番表该长出这一条 —— 但只在该长的地方长。"""

    @staticmethod
    def _conf(**extra: Any) -> NexusConfig:
        base: dict[str, Any] = {
            "webhook_enabled": True,
            "webhook_targets": (GROUP_UMO,),
            "webhook_auto_watch": True,
            "enable_cross_match": False,
        }
        base.update(extra)
        return NexusConfig(**base)

    async def test_表里没有就建并且卡片照发(self) -> None:
        service, notifier, store, _ = _wired(self._conf())
        result = await service.handle(_download())
        assert result["created"] == 1
        assert store.created == [(GROUP_UMO, "药屋少女的呢喃")]
        assert notifier.sent[0][1] == (GROUP_UMO,)

    async def test_卡片末行交代这件事(self) -> None:
        """悄悄改用户的清单是不礼貌的，卡片必须说一声。"""

        service, notifier, _, _ = _wired(self._conf())
        seen: list[Any] = []
        notifier.watch(seen)
        await service.handle(_download())
        assert seen[0].lines[-1] == webhook.AUTO_WATCH_LINE

    async def test_关掉开关就不动清单(self) -> None:
        service, notifier, store, _ = _wired(self._conf(webhook_auto_watch=False))
        seen: list[Any] = []
        notifier.watch(seen)
        result = await service.handle(_download())
        assert result["created"] == 0
        assert store.created == []
        assert webhook.AUTO_WATCH_LINE not in seen[0].lines

    async def test_两个开关互不牵连(self) -> None:
        """想「只把清单建好、进度我自己点」的人也存在，补条目不能挂在回填开关底下。"""

        service, _, store, _ = _wired(self._conf(webhook_auto_progress=False))
        result = await service.handle(_download())
        assert result["created"] == 1
        assert store.updated == []

    async def test_单独记下载事件不推进追番进度(self) -> None:
        service, _, store, _ = _wired(self._conf(webhook_auto_watch=False), has=(GROUP_UMO,))
        await service.handle(_download())
        assert store.created == []
        assert store.updated == []

    @pytest.mark.parametrize(
        ("episode", "aggregate", "expected"),
        [("8", "10", []), ("12.5", "12", []), ("27", "10", []), ("", "10", [])],
    )
    async def test_所有集数都不写入已看(
        self, episode: str, aggregate: str, expected: list[tuple[int, int]]
    ) -> None:
        service, _, store, _ = _wired(self._conf(webhook_auto_watch=False), has=(GROUP_UMO,))
        await service.handle(
            _download(episode=episode, currentEpisodeNumber=aggregate, totalEpisodeNumber="12")
        )
        assert store.updated == expected

    async def test_表里已有就不重复建(self) -> None:
        service, _, store, _ = _wired(self._conf(), has=(GROUP_UMO,))
        result = await service.handle(_download())
        assert result["created"] == 0
        assert store.created == []

    async def test_只给固定名单建条目(self) -> None:
        """追番联动派生出来的会话本来就有条目，往它们那儿再建毫无意义。"""

        service, notifier, store, watchlist = _wired(
            self._conf(webhook_notify_watchers=True),
            rows=((OTHER_UMO, "药屋少女的呢喃", "watching"),),
        )
        await service.handle(_download())
        assert notifier.sent[0][1] == (GROUP_UMO, OTHER_UMO)
        assert store.created == [(GROUP_UMO, "药屋少女的呢喃")]
        assert watchlist.asked == [GROUP_UMO]

    async def test_非进度事件绝不动清单(self) -> None:
        """「开始下载」/「新集更新」 只是通知，谈不上「我要追」。"""

        service, _, store, _ = _wired(self._conf())
        result = await service.handle(_download(event="new_episode"))
        assert result["created"] == 0
        assert store.created == []

    async def test_静默事件照样建照样回填(self) -> None:
        """静默的意思是「只记账、不刷屏」，记账本身不能跟着一起静默。"""

        service, notifier, store, _ = _wired(self._conf(webhook_silent_kinds=("下载完成",)))
        result = await service.handle(_download())
        assert (result["silent"], result["created"], result["delivered"]) == (True, 1, 0)
        assert store.created == [(GROUP_UMO, "药屋少女的呢喃")]
        assert notifier.sent == []

    async def test_没有收件人时什么都不做(self) -> None:
        """一个目标都解析不出来，说明配置还没填完，别在这时候擅自改数据。"""

        service, _, store, _ = _wired(NexusConfig(webhook_enabled=True, enable_cross_match=False))
        result = await service.handle(_download())
        assert result["targets"] == 0
        assert store.created == []

    def test_两条链的回填默认一致(self) -> None:
        """两个默认值打架的话，默认装一遍就会得到「条目建了、进度不动」这种半坏状态。"""

        conf = NexusConfig()
        assert (conf.webhook_auto_progress, conf.rss_auto_progress) == (True, True)

    async def test_stats_报告开关与累计条数(self) -> None:
        service, _, _, _ = _wired(self._conf())
        await service.handle(_download())
        stats = service.stats()
        assert stats["auto_watch"] is True
        assert stats["created"] == 1
