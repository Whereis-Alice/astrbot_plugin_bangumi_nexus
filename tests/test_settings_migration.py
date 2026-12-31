"""宿主先校验 schema，之后才会实例化插件。覆盖实际加载顺序和多供应商失败场景。"""

import asyncio
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from nexus.activity import ActivityLog
from nexus.config import load_config
from nexus.render import theme_keys
from nexus.services.base import llm_text
from nexus.settings import (
    FIELDS,
    GROUPS,
    SCHEMA,
    SECTIONS,
    flatten_settings,
    migrate_settings,
    write_patch,
)


def astr_config(path):
    from astrbot.core.config.astrbot_config import AstrBotConfig

    return AstrBotConfig(config_path=str(path), schema=copy.deepcopy(SCHEMA))


def test_host_preserves_flat_config_once(tmp_path):
    path = tmp_path / "flat.json"
    legacy = {
        k: copy.deepcopy(meta["default"])
        for k, meta in SCHEMA.items()
        if meta.get("invisible") and k in SECTIONS
    }
    assert len(legacy) >= 76
    legacy.update(
        card_renderer="html",
        card_theme="sakura",
        persona_provider_id="p1",
        translate_provider_id="p2",
        webhook_token="example only",
        rss_enabled=False,
        push_targets=["demo:GroupMessage:11"],
        webhook_targets=["demo:GroupMessage:22"],
        webhook_enabled=True,
        anirss_password="sample",
        rss_interval_minutes=47,
    )
    path.write_text(json.dumps(legacy), encoding="utf-8-sig")
    raw = astr_config(path)
    assert migrate_settings(raw)
    raw.save_config()
    reloaded = astr_config(path)
    assert not migrate_settings(reloaded)
    flattened = flatten_settings(reloaded)
    for key, value in legacy.items():
        expected = [value] if key in {"translate_provider_id", "persona_provider_id"} else value
        assert flattened[key] == expected, key
        assert reloaded[key] == SCHEMA[key]["default"]
    assert not flattened["rss_error_notify"]
    assert not reloaded["webhook_token"]
    write_patch(reloaded, {"card_theme": "folio", "persona_provider_id": ["p2", "p1"]})
    reloaded.save_config()
    again = astr_config(path)
    assert not migrate_settings(again)
    conf = load_config(again, themes=theme_keys())
    assert conf.card_theme == "folio"
    assert conf.persona_provider_id == ("p2", "p1")
    assert conf.translate_provider_id == ("p2",)
    assert conf.webhook_token == legacy["webhook_token"]
    assert conf.rss_interval_minutes == 47
    assert "example only" not in json.dumps(conf.payload())


def test_first_install_group_values_and_different_themes(tmp_path):
    raw = astr_config(tmp_path / "config.json")
    raw[SECTIONS["card_theme"]]["card_theme"] = "transit"
    assert migrate_settings(raw)
    conf = load_config(raw, themes=theme_keys())
    assert conf.card_theme == "transit"
    assert conf.persona_provider_id == conf.translate_provider_id == ()
    assert not conf.rss_error_notify
    assert all(v["collapsed"] and v["type"] == "object" for v in GROUPS.values())
    assert set(FIELDS["card_theme"]["options"]) == set(theme_keys())
    assert set(FIELDS["webui_theme"]["options"]) == set(theme_keys())
    for key in ("translate_provider_id", "persona_provider_id"):
        assert FIELDS[key]["type"] == "list" and FIELDS[key]["_special"] == "select_providers"


def test_fresh_group_defaults_dont_consume_other_legacy_fields():
    raw = {"card_renderer": "text", "persona_provider_id": "one"}
    assert not migrate_settings(raw)
    assert load_config(raw, themes=theme_keys()).persona_provider_id == ("one",)


@pytest.mark.parametrize("first", ["error", "empty", "wrong", "timeout"])
async def test_llm_order_and_validation(first):
    seen = []

    async def generate(**kwargs):
        key = kwargs["chat_provider_id"]
        seen.append(key)
        if key == "a":
            if first == "timeout":
                await asyncio.sleep(5)
            if first == "error":
                raise RuntimeError("fixture detail")
            return SimpleNamespace(completion_text={"empty": " ", "wrong": "第九集"}[first])
        return SimpleNamespace(completion_text=" 第十集 ")

    deps = SimpleNamespace(
        context=SimpleNamespace(llm_generate=generate),
        activity=ActivityLog(),
        conf=SimpleNamespace(llm_timeout_seconds=0.06),
    )
    answer = await llm_text(
        deps, "测试", provider_id=["a", "b", "c"], validator=lambda s: s == "第十集"
    )
    assert answer == "第十集"
    assert seen == ["a", "b"]
    assert "fixture detail" not in str(deps.activity.recent(20))


async def test_follow_session_provider_and_empty_fallback():
    context = SimpleNamespace(
        llm_generate=AsyncMock(
            side_effect=[SimpleNamespace(completion_text="ok"), ValueError(), ValueError()]
        ),
        get_current_chat_provider_id=AsyncMock(return_value="from_group"),
    )
    deps = SimpleNamespace(
        context=context, activity=ActivityLog(), conf=SimpleNamespace(llm_timeout_seconds=1)
    )
    assert await llm_text(deps, "查询", umo="group") == "ok"
    context.get_current_chat_provider_id.assert_awaited_once_with("group")
    assert context.llm_generate.await_args.kwargs["chat_provider_id"] == "from_group"
    assert await llm_text(deps, "查询", provider_id=("A", "B")) == ""
    assert context.llm_generate.await_count == 3
