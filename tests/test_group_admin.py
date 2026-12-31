"""群管理接口的并发、数据隔离、预览和撤销。"""

from types import SimpleNamespace

import pytest

from nexus.models import Subscription, WatchItem
from nexus.render import CardEngine, resolve_theme, theme_keys
from nexus.web.api import PREVIEW_KINDS, NexusService, NexusWebError, _preview_request


@pytest.fixture
def ui(flow):
    return NexusService(flow.d, SimpleNamespace(notifier=flow.n, subs=flow.sub))


async def test_rebind_is_scoped_reversible_and_keeps_feed(flow, ui):
    url = "https://example.org/RSS/Bangumi?bangumiId=80&subgroupid=901"
    a = await flow.db.add_subscription(Subscription(0, flow.a, "日落列车", url, subject_id=9))
    b = await flow.db.add_subscription(Subscription(0, flow.b, "日落列车", url, subject_id=9))
    args = {"umo": flow.a, "category": "sub", "subject_id": 101, "id": a.id}
    with pytest.raises(ValueError, match="所选群"):
        await ui.groups.action(dict(args, op="preview", id=b.id))
    preview = await ui.groups.action(dict(args, op="preview"))
    assert preview["before"] == {"subject_id": 9}
    assert (await flow.db.list_subscriptions(flow.a))[0].subject_id == 9
    with pytest.raises(ValueError, match="预览"):
        await ui.groups.action(dict(args, op="rebind"))
    done = await ui.groups.action(dict(args, op="rebind", token=preview["token"]))
    new = (await flow.db.list_subscriptions(flow.a))[0]
    assert new.url == url and new.subject_id == 101
    assert (await flow.db.list_subscriptions(flow.b))[0].subject_id == 9
    undo = {"umo": flow.a, "op": "undo", "id": done["undo"]}
    with pytest.raises(ValueError, match="撤销"):
        await ui.groups.action(dict(undo, umo=flow.b))
    await ui.groups.action(undo)
    assert (await flow.db.list_subscriptions(flow.a))[0] == a
    with pytest.raises(ValueError, match="撤销"):
        await ui.groups.action(undo)


@pytest.mark.parametrize("when", ["during_lookup", "before_submit"])
async def test_preview_cannot_overwrite_concurrent_progress(flow, ui, when):
    old = await flow.db.upsert_watch(WatchItem(0, flow.a, 9, "日落列车", progress=3, total=6))
    args = {"umo": flow.a, "category": "watch", "subject_id": 101, "id": old.id}
    preview = await ui.groups.action(dict(args, op="preview"))
    subject = flow.h.bangumi.subject.return_value

    async def update(_):
        await ui.watch_action({"umo": flow.a, "id": old.id, "op": "progress", "value": 4})
        return subject

    if when == "during_lookup":
        flow.h.bangumi.subject.side_effect = update
    else:
        await update(0)
    with pytest.raises(ValueError, match="预览"):
        await ui.groups.action(dict(args, op="rebind", token=preview["token"]))
    item = (await flow.db.list_watch(flow.a))[0]
    assert item.progress == 4 and item.subject_id == 9


async def test_progress_undo_cannot_erase_another_edit(flow, ui):
    old = await flow.db.upsert_watch(WatchItem(0, flow.a, 9, "日落列车", progress=3, total=6))
    args = {"umo": flow.a, "id": old.id, "op": "progress"}
    with pytest.raises(ValueError, match="所选群"):
        await ui.watch_action(dict(args, umo=flow.b, value=1))
    first = await ui.watch_action(dict(args, value=4))
    await ui.watch_action(dict(args, value=5))
    with pytest.raises(ValueError, match="预览"):
        await ui.groups.action({"umo": flow.a, "op": "undo", "id": first["undo"]})
    assert (await flow.db.list_watch(flow.a))[0].progress == 5


async def test_import_shows_conflicts_before_writing_and_does_not_copy_routes(flow, ui):
    await flow.db.upsert_watch(WatchItem(0, flow.a, 9, "日落列车", progress=3, total=6))
    package = {
        "watchlist": [
            {"umo": flow.b, "title": "日落列车", "subject_id": 101, "progress": 6},
            {"umo": flow.b, "title": "新作", "subject_id": 99},
        ],
        "prefs": [
            {"umo": flow.b, "key": "push_target", "value": flow.b},
            {"umo": flow.b, "key": "webhook_mode", "value": "all"},
        ],
    }
    for strategy in ("replace", "merge", "skip"):
        plan = await ui.import_payload(package, flow.a, preview=True, strategy=strategy)
        assert [row["action"] for row in plan["changes"]] == ["conflict", "add"]
        assert len(await flow.db.list_watch(flow.a)) == 1
    result = await ui.import_payload(package, flow.a, strategy="replace")
    assert result["counts"]["skipped"] == 3
    assert {(w.subject_id, w.progress) for w in await flow.db.list_watch(flow.a)} == {
        (9, 3),
        (99, 0),
    }
    assert not await flow.db.list_watch(flow.b)
    assert not await flow.db.get_pref(flow.a, "push_target")
    assert not await flow.db.get_pref(flow.a, "webhook_mode")
    with pytest.raises(NexusWebError):
        await ui.import_payload(package, "")


async def test_source_switch_rejects_wrong_group_or_obsolete_choice(flow, ui):
    url = "https://example.org/RSS/Bangumi?bangumiId=80"
    sub = await flow.db.add_subscription(Subscription(0, flow.a, "日落列车", url, subject_id=101))
    args = {
        "umo": flow.a,
        "id": sub.id,
        "op": "source",
        "mikan_id": "80",
        "group_id": "901",
        "original_url": url,
    }
    with pytest.raises(ValueError, match="所选群"):
        await ui.sub_action(dict(args, umo=flow.b))
    with pytest.raises(NexusWebError, match="发布列表"):
        await ui.sub_action(dict(args, group_id="999"))
    result = await ui.sub_action(args)
    with pytest.raises(NexusWebError, match="源已变更"):
        await ui.sub_action(dict(args, group_id="902"))
    assert "subgroupid=901" in (await flow.db.list_subscriptions(flow.a))[0].url
    await ui.groups.action({"umo": flow.a, "op": "undo", "id": result["undo"]})
    assert (await flow.db.list_subscriptions(flow.a))[0].url == url
    assert not await flow.db.query("SELECT * FROM feed_baseline")
    flow.send.assert_not_called()


@pytest.mark.parametrize("theme", theme_keys())
def test_all_kinds_preview_and_text_have_sample_data(theme):
    assert {"weekly", "today", "picker"} <= set(PREVIEW_KINDS)
    for kind in PREVIEW_KINDS:
        req = _preview_request(kind, resolve_theme(theme), "!", width=858)
        assert req.html and req.theme == theme
        if kind == "help":
            assert "!追番" in req.plain and req.width > 858
        else:
            assert req.width == 858 and "阿涅摩伊" in req.plain
        if kind in {"weekly", "picker", "today"}:
            assert req.title in req.html and req.title in req.plain


async def test_text_preview_uses_actual_rendering_chain(flow, ui, tmp_path):
    flow.d.engine = CardEngine(None, tmp_path)
    payload = await ui.preview_payload("transit", "weekly", "text")
    assert payload["mime"].startswith("text/plain") and not payload["data_uri"]
    assert "净增 3 集" in payload["text"]
    assert payload["bytes"] == len(payload["text"].encode())
    flow.send.assert_not_called()
