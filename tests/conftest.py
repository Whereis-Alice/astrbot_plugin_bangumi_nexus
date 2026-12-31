"""pytest 公共装置。

单测直接 import 插件包，因此需要把插件根目录塞进「sys.path」，
否则 pytest 从仓库根启动时找不到「nexus」顶层包。
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from types import ModuleType

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
PLUGIN_PACKAGE = PLUGIN_ROOT.name

# 两条路径都要加：
# 「插件根」让 「from nexus import ...」 这种子包直连生效；
# 「插件根的上一级」让插件目录本身能当包导入，这是 「main.py」 唯一可行的导入姿势。
for _entry in (str(PLUGIN_ROOT), str(PLUGIN_ROOT.parent)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

FIXTURES = PLUGIN_ROOT / "tests" / "fixtures"


def plugin_module(name: str) -> ModuleType:
    """以「插件包.子模块」的形式导入插件模块。

    「main.py」 里写的是相对导入（from .nexus import ...），
    直接 「import main」 会抛 「attempted relative import with no known parent package」，
    必须按 AstrBot 真实的加载方式（插件目录即包）导入才能复现线上行为。
    """

    return importlib.import_module(f"{PLUGIN_PACKAGE}.{name}")


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    """离线 HTML / JSON 样本目录，避免单测联网。"""

    return FIXTURES


@pytest.fixture(scope="session")
def read_fixture(fixtures_dir: Path):
    """按文件名读取 fixture 文本，统一 UTF-8，避免 Windows 默认 GBK 解码失败。"""

    def _read(name: str) -> str:
        return (fixtures_dir / name).read_text(encoding="utf-8")

    return _read


@pytest.fixture
async def flow(tmp_path):
    """真实 SQLite 和服务组合。网络、平台发送和绘图是边界替身。"""
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    from nexus.activity import ActivityLog
    from nexus.config import NexusConfig
    from nexus.models import MatchResult, MikanGroup, Subject
    from nexus.services.notifier import Notifier
    from nexus.services.picker import PickRegistry
    from nexus.services.scheduler import Scheduler
    from nexus.services.search import SearchService
    from nexus.services.subscriptions import SubscriptionService
    from nexus.services.watchlist import WatchlistService
    from nexus.services.webhook import WebhookService
    from nexus.store import Store

    store = Store(tmp_path / "test.db")
    await store.initialize()
    series = Subject(101, "日落列车", total_episodes=12, platform="TV")
    match = MatchResult(
        subject=series, mikan_id="80", mikan_rss="https://example.org/RSS/Bangumi?bangumiId=80"
    )
    hub = NS(
        bangumi=NS(
            subject=AsyncMock(return_value=series),
            search=AsyncMock(return_value=[series]),
            public_user=AsyncMock(return_value={"username": "uno", "nickname": "山海", "id": 789}),
            public_collections=AsyncMock(return_value=[]),
            episodes=AsyncMock(return_value=[]),
            next_episode=AsyncMock(return_value=None),
            sequels=AsyncMock(return_value=[]),
        ),
        mikan=NS(
            subject_id=AsyncMock(return_value=101),
            groups=AsyncMock(
                return_value=[MikanGroup(901, "小风字幕"), MikanGroup(902, "云端压制")]
            ),
        ),
        rss=NS(poll=AsyncMock(return_value=[]), probe=AsyncMock(return_value=(True, "ok", 1))),
        bangumi_data=NS(by_bangumi_id=AsyncMock(return_value=None)),
    )
    deps = NS(
        store=store,
        hub=hub,
        conf=NexusConfig(
            card_renderer="text",
            persona_reply_enabled=False,
            enable_cross_match=False,
            show_watch_text=False,
            webhook_enabled=True,
            send_max_retries=1,
            mikan_base="https://example.org",
        ),
        activity=ActivityLog(),
        picker=PickRegistry(),
        context=NS(send_message=AsyncMock(return_value=True)),
        http=NS(data_uris=AsyncMock(return_value={})),
        engine=NS(render=AsyncMock(return_value=None)),
        matcher=NS(
            by_title=AsyncMock(return_value=match),
            enrich=AsyncMock(return_value=match),
            next_air_label=lambda m: "",
            all_links=lambda m: [],
        ),
    )
    search = SearchService(deps)
    notifier = Notifier(deps)
    subs = SubscriptionService(deps)
    watch = WatchlistService(deps, search)
    scheduler = Scheduler(
        deps, search=search, subscriptions=subs, notifier=notifier, watchlist=watch
    )
    hook = WebhookService(deps, notifier=notifier, watchlist=watch)
    try:
        yield NS(
            d=deps,
            db=store,
            watch=watch,
            sub=subs,
            s=scheduler,
            n=notifier,
            hook=hook,
            p=scheduler.personal,
            t=scheduler.tracking,
            a="main:GroupMessage:1",
            b="main:GroupMessage:2",
            send=deps.context.send_message,
            h=hub,
        )
    finally:
        await scheduler.stop()
        await store.close()
