"""个人观看与群放送两个时钟的端到端契约。"""

from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nexus.journal import CST
from nexus.models import DataItem, Episode, WatchItem
from nexus.services.groups import GroupDirectory, configure, display
from nexus.services.personal import member_key, username_of, week_bounds
from nexus.services.tracking import schedule
from nexus.sources.bangumi import BangumiSource


def row(progress, sid=101):
    return {
        "subject_id": sid,
        "subject": {"name_cn": "日落列车", "eps": 12},
        "type": 3,
        "ep_status": progress,
        "updated_at": datetime.now(CST).isoformat(),
        "rate": 8,
    }


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("abc123", "abc123"),
        ("https://bgm.tv/user/uno?tab=2", "uno"),
        ("1234", "1234"),
        ("@alice_2", "alice_2"),
    ],
)
def test_public_user_input(raw, expected):
    assert username_of(raw) == expected


@pytest.mark.parametrize(
    "bad",
    ["https://example.org/user/123", "https://bgm.tv/subject/123", "-", "a" * 60, "Bearer private"],
)
def test_no_private_token_input(bad):
    with pytest.raises(ValueError):
        username_of(bad)


async def test_public_api_pagination_never_uses_admin_token():
    http = SimpleNamespace(
        fetch_json=AsyncMock(
            side_effect=[
                {"total": 3, "data": [row(1), {**row(2, 102), "private": True}]},
                {"total": 3, "data": [row(4, 103)]},
            ]
        )
    )
    source = BangumiSource(http, access_token="not-used")
    result = await source.public_collections("user")
    assert [r["subject_id"] for r in result] == [101, 103]
    assert [call.kwargs["params"]["offset"] for call in http.fetch_json.await_args_list] == [0, 2]
    assert all(
        "Authorization" not in call.kwargs["headers"] for call in http.fetch_json.await_args_list
    )


async def test_missing_page_never_returns_partial_snapshot():
    http = SimpleNamespace(
        fetch_json=AsyncMock(side_effect=[{"total": 3, "data": [row(1)]}, {"total": 3, "data": []}])
    )
    with pytest.raises(ValueError):
        await BangumiSource(http).public_collections("user")


async def test_account_isolation_baseline_and_deltas(flow):
    m = member_key(flow.a, "viewer")
    assert m == member_key(flow.b, "viewer") and m != member_key(
        "alternate:GroupMessage:1", "viewer"
    )
    flow.h.bangumi.public_collections.return_value = [row(7)]
    await flow.p.bind(m, "uno")
    assert not await flow.db.query("SELECT * FROM personal_events")
    assert not await flow.p.records(member_key(flow.a, "peer"))
    assert not await flow.db.list_watch()
    flow.h.bangumi.public_collections.return_value = [row(9)]
    assert await flow.p.sync(m) == (1, 1)
    assert await flow.p.sync(m) == (1, 0)
    report = await flow.p.report(m, datetime.now(CST))
    assert "净增 2 集" in report.subtitle and "7 → 9" in report.lines[0]
    assert "Bangumi" in (await flow.p.manual(m, flow.a, "101", "+1")).text
    assert (await flow.p.records(m))[0]["progress"] == 9
    await flow.p.weekly(m, flow.a, "开")
    await flow.p.weekly(m, flow.b, "开")
    await flow.p.weekly(m, flow.a, "关")
    assert [r["umo"] for r in await flow.db.query("SELECT * FROM weekly_targets")] == [flow.b]
    await flow.p.unbind(m, "确认")
    for table in ("weekly_targets", "personal_accounts", "personal_list", "personal_events"):
        assert not await flow.db.query(f"SELECT * FROM {table}")


async def test_failed_sync_preserves_prior_state(flow):
    flow.h.bangumi.public_collections.return_value = [row(7)]
    await flow.p.bind("main:user", "uno")
    flow.h.bangumi.public_collections.side_effect = ValueError("upstream error")
    with pytest.raises(ValueError):
        await flow.p.sync("main:user")
    assert (await flow.p.records("main:user"))[0]["progress"] == 7


async def test_weekly_only_publishes_where_requested_once(flow):
    monday = datetime(2027, 1, 4, 20, 1, tzinfo=CST)
    assert (
        datetime.fromtimestamp(week_bounds(monday, True)[0], CST).date().isoformat() == "2026-12-28"
    )
    await flow.p.weekly("main:123", flow.b, "开")
    await flow.p.tick(monday, flow.n)
    await flow.p.tick(monday + timedelta(minutes=20), flow.n)
    assert flow.send.await_count == 1 and flow.send.await_args.args[0] == flow.b


async def test_next_episode_does_not_jump_a_gap(flow):
    m = "main:U"
    await flow.p.manual(m, flow.a, "101", "5")
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a,))
    for ep in (6, 8):
        await flow.hook.handle(
            {"title": "日落列车", "subject_id": 101, "event": "rename_complete", "episode": ep}
        )
    answer = await flow.p.waiting(m, flow.a)
    assert (
        "第 6 集已入库" in answer.text
        and "缺第 7 集" in answer.text
        and "第 8 集已入库" in answer.text
    )
    assert "暂无" in (await flow.p.waiting(m, flow.b)).text
    assert "暂无" in (await flow.p.waiting("main:other", flow.a)).text
    await flow.p.manual(m, flow.a, "101", "撤销")
    assert (await flow.p.records(m))[0]["progress"] == 0


def test_japanese_midnight_cross_year():
    show = schedule(
        [Episode(1, 25, 1, airdate="2027-01-01")],
        DataItem("甲", (), broadcast="R/2026-12-31T15:30:00.000Z/P7D"),
    )[0]
    assert show.day.isoformat() == "2026-12-31"
    assert not show.due(datetime(2026, 12, 31, 23, 29, tzinfo=CST))
    assert show.due(datetime(2026, 12, 31, 23, 30, tzinfo=CST))


async def test_follow_first_silent_only_regular_aired_new(flow):
    await flow.db.upsert_watch(WatchItem(0, flow.a, 101, "日落列车"))
    await flow.db.upsert_watch(WatchItem(0, flow.b, 101, "日落列车"))
    await configure(flow.d, flow.b, {"watch_updates": False})
    flow.h.bangumi.episodes.return_value = [
        Episode(1, 25, 1, airdate="2026-12-24"),
        Episode(2, 26, 2, airdate="2026-12-31"),
        Episode(3, 27, 2.5, airdate="2026-12-31"),
        Episode(4, 28, 3, airdate="2027-01-07"),
    ]
    start = datetime(2026, 12, 31, 10, tzinfo=CST)
    assert await flow.t.poll(start, flow.n) == 0
    assert flow.h.bangumi.episodes.await_count == 1
    assert await flow.t.poll(start + timedelta(days=1), flow.n) == 1
    assert await flow.t.poll(start + timedelta(days=1), flow.n) == 0
    assert flow.send.await_args.args[0] == flow.a
    assert "第 2 集" in flow.send.await_args.args[1].chain[0].text
    assert not await flow.db.list_subscriptions()


async def test_today_persistent_across_restart_and_no_empty_messages(flow):
    now = datetime(2027, 1, 1, 8, 30, tzinfo=CST)
    await flow.db.upsert_watch(WatchItem(0, flow.a, 101, "本群"))
    await flow.db.upsert_watch(WatchItem(0, flow.a, 102, "弃坑", status="dropped"))
    await flow.db.upsert_watch(WatchItem(0, flow.b, 101, "另一群"))
    flow.h.bangumi.episodes.return_value = [
        Episode(1, 1, airdate="2027-01-01"),
        Episode(2, 2, airdate="2027-01-02"),
    ]
    assert await flow.t.daily(now, flow.n) == 0
    await flow.t.command(flow.a, "开 08:30")
    assert await flow.t.daily(now - timedelta(minutes=1), flow.n) == 0
    assert await flow.t.daily(now, flow.n) == 1
    text = flow.send.await_args.args[1].chain[0].text
    assert (
        "本群 · 第 1 集" in text
        and "另一群" not in text
        and "弃坑" not in text
        and "第 2 集" not in text
    )
    await flow.db.close()
    await flow.db.initialize()
    assert await flow.t.daily(now + timedelta(minutes=10), flow.n) == 0
    assert await flow.t.daily(now + timedelta(days=3), flow.n) == 0
    assert flow.send.await_count == 1
    await flow.t.command(flow.a, "关")
    assert await flow.t.daily(now + timedelta(days=1), flow.n) == 0


async def test_group_labels_use_adapter_and_cache(flow):
    client = SimpleNamespace(
        get_group_list=AsyncMock(return_value=[{"group_id": 1, "group_name": "动画社"}])
    )
    platform = SimpleNamespace(
        meta=lambda: SimpleNamespace(id="main", name="aiocqhttp"), get_client=lambda: client
    )
    flow.d.context.platform_manager = SimpleNamespace(platform_insts=[platform])
    directory = GroupDirectory(flow.d)
    assert display(flow.a, (await directory.names())[flow.a]) == "动画社（1）"
    assert (await directory.names())[flow.a] == "动画社"
    client.get_group_list.assert_awaited_once()


async def test_synchronisation_does_not_turn_local_baseline_into_weekly_delta(flow):
    member = "main:local"
    await flow.p.manual(member, flow.a, "101", "2")
    flow.h.bangumi.public_collections.return_value = [row(9)]
    await flow.p.bind(member, "uno")
    flow.h.bangumi.public_collections.return_value = [row(10)]
    await flow.p.sync(member)
    report = await flow.p.report(member, datetime.now(CST))
    assert "净增 1 集" in report.subtitle
    assert "9 → 10" in report.lines[0]


async def test_manual_only_and_previous_week(flow):
    member = "main:historic"
    flow.h.bangumi.public_collections.return_value = [row(1)]
    await flow.p.bind(member, "uno")
    flow.d.conf = replace(flow.d.conf, personal_sync_minutes=0)
    await flow.db.execute("UPDATE personal_accounts SET synced=0")
    await flow.p.overview(member, flow.b)
    await flow.p.weekly(member, flow.a, "上周")
    flow.h.bangumi.public_collections.assert_awaited_once()
    await flow.db.execute(
        "INSERT INTO personal_events(member,subject_id,title,old_progress,progress,source,at,observed) VALUES(?,101,'日落列车',1,3,'bangumi',?,?)",
        (member, *([datetime(2027, 1, 3, 23, 59, tzinfo=CST).timestamp()] * 2)),
    )
    monday = datetime(2027, 1, 4, 0, 5, tzinfo=CST)
    assert "净增 2 集" in (await flow.p.report(member, monday, previous=True)).subtitle
    assert "净增 0 集" in (await flow.p.report(member, monday)).subtitle


async def test_public_collection_progress_required():
    http = SimpleNamespace(
        fetch_json=AsyncMock(return_value={"total": 1, "data": [{"subject_id": 101, "type": 3}]})
    )
    with pytest.raises(ValueError, match="已看集数"):
        await BangumiSource(http).public_collections("uno")


@pytest.mark.parametrize("recovers", [True, False])
async def test_only_failed_series_gets_one_recheck_across_groups(flow, recovers):
    now = datetime(2027, 1, 4, 12, 0, tzinfo=CST)
    for group in [flow.a, flow.b]:
        await flow.db.upsert_watch(WatchItem(0, group, 101, "慢响应"))
    await flow.db.upsert_watch(WatchItem(0, flow.a, 102, "正常"))
    hits = []

    async def lookup(sid, **kwargs):
        hits.append(sid)
        if sid == 101 and (hits.count(sid) == 1 or not recovers):
            raise TimeoutError
        return [Episode(1, 1, airdate="2027-01-02")]

    flow.h.bangumi.episodes.side_effect = lookup
    assert await flow.t.poll(now, flow.n) == 0
    assert sorted(hits) == [101, 102]
    assert len(await flow.db.query("select * from air_baseline")) == 1
    assert not flow.t.retry_due(now + timedelta(minutes=1))
    late = now + timedelta(minutes=2)
    assert flow.t.retry_due(late)
    flow.s._next_watch = now + timedelta(minutes=30)
    flow.d.conf = replace(flow.d.conf, rss_enabled=False, push_enabled=False)
    await flow.s._tick(late, now)
    await flow.s._jobs["airing"]
    assert hits.count(101) == 2 and hits.count(102) == 1
    assert not flow.t.retry_due(now + timedelta(minutes=18))
    assert len(await flow.db.query("SELECT * FROM air_baseline")) == (3 if recovers else 1)
    assert flow.s._next_watch == now + timedelta(minutes=30)
    flow.send.assert_not_called()


async def test_retry_does_not_fetch_unfollowed_show(flow):
    now = datetime.now(CST)
    await flow.db.upsert_watch(WatchItem(0, flow.a, 101, "旧作品"))
    flow.h.bangumi.episodes.side_effect = TimeoutError
    await flow.t.poll(now, flow.n)
    await flow.db.execute("DELETE FROM watchlist")
    await flow.t.poll(now + timedelta(minutes=3), flow.n, retry_only=True)
    flow.h.bangumi.episodes.assert_awaited_once()
    assert not flow.t.retry_due(now + timedelta(minutes=4))


@pytest.mark.parametrize(
    "first,second",
    [
        ({"error": "offline"}, None),
        ({"total": 3, "data": []}, None),
        ({"total": 200, "data": [{"id": 2}]}, {"data": []}),
    ],
)
async def test_recent_malformed_page_never_starts_baseline(first, second):
    api = BangumiSource(SimpleNamespace(fetch_json=AsyncMock(side_effect=[first, second])))
    with pytest.raises(ValueError, match="分集"):
        await api.episodes(101, recent=True)


async def test_timed_out_auto_sync_marks_unchanged_weekly_snapshot(flow, monkeypatch):
    m = "main:long"
    flow.h.bangumi.public_collections.return_value = [row(7)]
    await flow.p.bind(m, "uno")
    await flow.db.execute("UPDATE personal_accounts SET synced=0 WHERE member=?", (m,))
    monkeypatch.setattr(flow.p, "sync", AsyncMock(side_effect=TimeoutError))
    now = datetime.now(CST)
    await flow.p.tick(now, flow.n)
    assert "同步超时" in (await flow.p.account(m))["error"]
    assert (await flow.p.records(m))[0]["progress"] == 7
    assert "上次成功同步" in (await flow.p.report(m, now)).lines[-1]
