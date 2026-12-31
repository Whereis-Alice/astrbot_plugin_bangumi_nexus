"""模拟从采集到消息平台的完整事务，包括重载、并发、过滤与分群。"""

import asyncio
import time
from dataclasses import replace

from nexus import journal
from nexus.models import FeedItem, Notification, Subscription, WatchItem
from nexus.services.delivery import drain
from nexus.services.groups import configure


def feed(i):
    return FeedItem(str(i), f"[组] 日落列车 - {i:02d} [Baha]", link=f"https://example.org/item/{i}")


async def rss(flow):
    return await flow.db.add_subscription(
        Subscription(0, flow.a, "日落列车", "https://example.org/feed", subject_id=101)
    )


async def test_first_failure_silent_then_first_success_baseline(flow):
    sub = await rss(flow)
    flow.h.rss.poll.side_effect = [
        RuntimeError("522"),
        [feed(1), feed(2)],
        [feed(1), feed(2), feed(3)],
    ]
    assert await flow.s.run_rss() == 0
    assert "522" in (await flow.db.find_subscription(flow.a, sub.name)).error
    assert not await flow.db.query("SELECT * FROM feed_baseline")
    assert not flow.d.engine.render.called and not flow.send.called
    assert await flow.s.run_rss() == 0
    assert await flow.s.run_rss() == 1
    assert flow.send.await_count == 1
    assert "03" in flow.send.await_args.args[1].chain[0].text


async def test_failure_after_success_queue_recovers_after_restart(flow):
    await rss(flow)
    assert await flow.s.run_rss() == 0
    flow.h.rss.poll.return_value = [feed(1)]
    flow.send.side_effect = [False, True]
    assert await flow.s.run_rss() == 0
    await flow.db.close()
    await flow.db.initialize()
    assert await flow.s.run_rss(force=True) == 1
    assert await flow.s.run_rss(force=True) == 0
    rows = await journal.history(flow.db, flow.a)
    assert [r["attempts"] for r in rows if r["state"] == "accepted"] == [2]


async def test_rss_atomic_rollback(flow, monkeypatch):
    await rss(flow)
    await flow.s.run_rss()
    flow.h.rss.poll.return_value = [feed(4)]

    def fail(*a, **kw):
        raise ValueError("write failed")

    with monkeypatch.context() as block:
        block.setattr(journal, "enqueue", fail)
        await flow.s.run_rss()
    assert not await flow.db.seen("4", flow.a)
    assert not await flow.db.query("SELECT * FROM episode_facts")
    assert not await flow.db.query("SELECT * FROM episode_history")
    assert await flow.s.run_rss() == 1


async def test_overflow_and_forward_ownership(flow):
    await rss(flow)
    await flow.db.set_pref(flow.a, "push_target", flow.b)
    await flow.db.upsert_watch(WatchItem(0, flow.b, 101, "日落列车", progress=3))
    await flow.s.run_rss()
    flow.h.rss.poll.return_value = [feed(i) for i in range(1, 8)]
    assert await flow.s.run_rss() == 1
    assert flow.send.await_args.args[0] == flow.b
    assert len(await flow.db.query("SELECT * FROM episode_facts WHERE umo=?", (flow.a,))) == 7
    assert not await flow.db.query("SELECT * FROM episode_facts WHERE umo=?", (flow.b,))
    assert (await flow.db.list_watch(flow.b))[0].progress == 3
    assert not await flow.db.query("SELECT * FROM personal_events")


async def test_repeated_webhook_retries_only_failed_group(flow):
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a, flow.b))
    calls = []

    async def send(umo, chain):
        calls.append(umo)
        return umo == flow.a or calls.count(flow.b) > 1

    flow.send.side_effect = send
    data = {"event": "下载完成", "title": "日落列车", "subject_id": 101, "episode": 4}
    for expected in (1, 1, 0):
        assert (await flow.hook.handle(data))["delivered"] == expected
    assert calls.count(flow.a) == 1 and calls.count(flow.b) == 2
    assert len(await flow.db.query("SELECT * FROM deliveries WHERE state='accepted'")) == 2
    assert not await flow.db.list_watch()


async def test_unknown_receipt_and_manual_retry(flow):
    flow.send.side_effect = asyncio.TimeoutError
    notice = Notification("test", "test")
    assert await flow.n.dispatch(notice, [flow.a]) == 0
    assert await flow.n.dispatch(notice, [flow.a]) == 0
    (row,) = await journal.history(flow.db, flow.a)
    assert row["state"] == "review"
    assert not await journal.manual_retry(flow.db, flow.b, row["id"])
    assert await journal.manual_retry(flow.db, flow.a, row["id"])
    flow.send.side_effect = None
    assert await drain(flow.d, flow.n) == 1
    assert not await journal.manual_retry(flow.db, flow.a, row["id"])


async def test_concurrent_drains_send_only_once(flow):
    await journal.enqueue_targets(
        flow.db, Notification("test", "test"), [flow.a], window=10, channel="event"
    )
    await asyncio.gather(*(drain(flow.d, flow.n) for _ in range(8)))
    assert flow.send.await_count == 1


async def test_per_group_selection_and_id_conflicts(flow):
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a,), webhook_notify_watchers=True)
    await flow.db.upsert_watch(WatchItem(0, flow.b, 102, "同名", progress=4))
    msg = {"event": "下载完成", "title": "同名", "episode": 9, "subject_id": 101}
    await configure(
        flow.d,
        flow.a,
        {"webhook_mode": "selected", "webhook_selection": [{"id": 102, "title": "同名"}]},
    )
    assert (await flow.hook.handle(msg))["targets"] == 0
    await configure(flow.d, flow.b, {"webhook_mode": "watching"})
    assert (await flow.hook.handle(msg))["targets"] == 0
    assert (await flow.hook.handle({**msg, "subject_id": 102}))["targets"] == 2
    assert (await flow.db.list_watch(flow.b))[0].progress == 4
    await configure(flow.d, flow.a, {"webhook_mode": "off"})
    assert (await flow.hook.handle({**msg, "subject_id": 102, "episode": 10}))["targets"] == 1


async def test_webhook_rss_error_never_reaches_persona_or_card(flow):
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a,), persona_reply_enabled=True)
    result = await flow.hook.handle(
        {"event": "rss_error", "title": "日落列车", "message": "RSS 522"}
    )
    assert result["silent"] and result["delivered"] == 0
    flow.d.engine.render.assert_not_awaited()
    flow.send.assert_not_awaited()


async def test_digest_and_rule_override(flow):
    await configure(flow.d, flow.a, {"notify_mode": "evening", "mode:103": "calendar"})
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a,))
    for sid in (101, 102, 103):
        await flow.hook.handle(
            {"event": "下载完成", "title": str(sid), "subject_id": sid, "episode": 1}
        )
    assert not flow.send.called
    await flow.db.execute("UPDATE deliveries SET next_at=?", (time.time() - 1,))
    assert await drain(flow.d, flow.n) == 1
    assert len(await flow.db.query("SELECT id FROM deliveries WHERE state='accepted'")) == 2


async def test_pause_cancels_pending(flow):
    sub = await rss(flow)
    await flow.s.run_rss()
    flow.h.rss.poll.return_value = [feed(1)]
    flow.send.return_value = False
    await flow.s.run_rss()
    await flow.db.set_subscription_state(sub.id, enabled=False)
    assert await drain(flow.d, flow.n, force=True) == 0
    assert flow.send.await_count == 1


async def test_change_group_rules_cancels_waiting_digest(flow):
    await configure(flow.d, flow.a, {"notify_mode": "evening"})
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a,))
    await flow.hook.handle({"event": "下载完成", "title": "列车", "subject_id": 101, "episode": 1})
    await configure(flow.d, flow.a, {"mode:101": "calendar"})
    await flow.db.execute("UPDATE deliveries SET next_at=0")
    assert await drain(flow.d, flow.n) == 0
    assert (await journal.history(flow.db, flow.a))[0]["state"] == "silent"
    flow.send.assert_not_awaited()


async def test_retry_suppressed_after_rebind(flow):
    sub = await rss(flow)
    await flow.s.run_rss()
    flow.send.return_value = False
    flow.h.rss.poll.return_value = [feed(1)]
    await flow.s.run_rss()
    await flow.db.execute("UPDATE subscriptions SET subject_id=808 WHERE id=?", (sub.id,))
    assert await drain(flow.d, flow.n, force=True) == 0
    assert flow.send.await_count == 1
    assert not await flow.db.query("SELECT * FROM deliveries WHERE body!=''")


async def test_webhook_auto_created_message_only_for_applicable_group(flow):
    flow.d.conf = replace(flow.d.conf, webhook_targets=(flow.a, flow.b), webhook_auto_watch=True)
    await configure(
        flow.d,
        flow.b,
        {"webhook_mode": "selected", "webhook_selection": [{"id": 101, "title": "日落列车"}]},
    )
    result = await flow.hook.handle(
        {"event": "下载完成", "title": "日落列车", "episode": 2, "subject_id": 101}
    )
    assert result["delivered"] == 2 and result["created"] == 1
    texts = {call.args[0]: call.args[1].chain[0].text for call in flow.send.await_args_list}
    assert "已自动加入追番表" in texts[flow.a] and "已自动加入追番表" not in texts[flow.b]
    assert not await flow.db.list_watch(flow.b)


async def test_rss_error_retry_suppressed_after_recovery(flow):
    await rss(flow)
    flow.d.conf = replace(flow.d.conf, rss_error_notify=True)
    flow.send.return_value = False
    flow.h.rss.poll.side_effect = [RuntimeError("522"), [feed(1)]]
    await flow.s.run_rss()
    flow.send.return_value = True
    assert await flow.s.run_rss(force=True) == 0
    assert flow.send.await_count == 1
    rows = await journal.history(flow.db, flow.a)
    assert any(i["kind"] == "rss_error" and i["state"] == "silent" for i in rows)
