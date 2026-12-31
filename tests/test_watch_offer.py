"""追番不打开选源。订阅先保存全部源，只有发起人可在有效期内换成固定组。"""

import asyncio
from dataclasses import replace

import pytest

from nexus.models import MikanGroup, WatchItem
from nexus.services.picker import PICK_NOTE
from nexus.sources.mikan import feed_ids, parse_subject_id


async def test_follow_does_not_subscribe(flow):
    reply, _ = await flow.watch.add(flow.a, "101")
    assert "仅加入群追番" in reply.text
    assert not await flow.db.list_subscriptions()
    assert not flow.d.picker.get(flow.a)
    assert len(await flow.db.list_watch(flow.a)) == 1


async def test_follow_by_id_keeps_history(flow):
    item = await flow.db.upsert_watch(
        WatchItem(0, flow.a, 101, "旧译名", progress=7, note="原备注")
    )
    await flow.watch.add(flow.a, "101")
    assert (await flow.db.list_watch(flow.a)) == [item]


@pytest.mark.parametrize("count", [0, 1, 2, 16])
async def test_all_release_groups_are_opt_out(flow, count):
    flow.h.mikan.groups.return_value = [MikanGroup(101 + i, f"压制 {i}") for i in range(count)]
    reply = await flow.sub.add(flow.a, "101", sender="alice")
    (sub,) = await flow.db.list_subscriptions(flow.a)
    assert not await flow.db.list_watch(flow.a)
    assert (sub.subject_id, feed_ids(sub.url)) == (101, ("80", ""))
    assert "全部源" in reply.text
    if count:
        assert PICK_NOTE in reply.notes
        session = flow.d.picker.get(flow.a, "alice")
        assert len(session.options) == count
        session.created_at -= 200
        assert not flow.d.picker.resolve(flow.a, "1", "alice")
        assert feed_ids((await flow.db.list_subscriptions(flow.a))[0].url) == ("80", "")


async def test_concurrent_senders_independent(flow):
    await asyncio.gather(
        flow.sub.add(flow.a, "甲 mikan:80", sender="A"),
        flow.sub.add(flow.a, "乙 mikan:81", sender="B"),
    )
    picker = flow.d.picker
    assert picker.resolve(flow.a, "1", "C") is None
    assert picker.resolve(flow.b, "1", "A") is None
    assert picker.resolve(flow.a, "1", "A")[0].name == "甲"
    assert picker.resolve(flow.a, "1", "B")[0].name == "乙"
    await flow.sub.choose(flow.a, 2, sender="A")
    assert feed_ids((await flow.db.find_subscription(flow.a, "甲")).url) == ("80", "902")
    assert feed_ids((await flow.db.find_subscription(flow.a, "乙")).url) == ("81", "")


async def test_two_cards_require_quote_or_code(flow):
    await flow.sub.add(flow.a, "甲 mikan:80", sender="A")
    session = flow.d.picker.get(flow.a, "A")
    flow.d.picker.note_message(flow.a, "42", "A", session.code)
    await flow.sub.add(flow.a, "乙 mikan:81", sender="A")
    assert flow.d.picker.resolve(flow.a, "1", "A") is None
    assert flow.d.picker.resolve(flow.a, "选源 " + session.code + " 1", "A")[0].name == "甲"
    assert flow.d.picker.resolve(flow.a, "2", "A", "42")[0].name == "甲"


@pytest.mark.parametrize("op", ["unsubscribe", "pause", "change"])
async def test_stale_card_cannot_restore_or_overwrite(flow, op):
    await flow.sub.add(flow.a, "101", sender="A")
    (sub,) = await flow.db.list_subscriptions(flow.a)
    if op == "unsubscribe":
        await flow.db.delete_subscription(sub.id)
    elif op == "pause":
        await flow.db.set_subscription_state(sub.id, enabled=False)
    else:
        await flow.db.add_subscription(replace(sub, url="https://example.org/new"))
    before = await flow.db.list_subscriptions()
    assert "未覆盖" in (await flow.sub.choose(flow.a, 1, sender="A")).text
    assert await flow.db.list_subscriptions() == before


async def test_mikan_conflict_does_not_write(flow):
    flow.h.mikan.subject_id.return_value = 222
    reply = await flow.sub.add(flow.a, "101", sender="A")
    assert "核对" in reply.text and not await flow.db.list_subscriptions()
    assert parse_subject_id('<a href="https://bgm.tv/subject/222">主页</a>') == 222
    assert parse_subject_id("https://bgm.tv/subject/222 https://bangumi.tv/subject/333") == 0
