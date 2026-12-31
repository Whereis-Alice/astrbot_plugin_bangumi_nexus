"""Dashboard 分组与旧配置迁移。宿主会在构造插件前清理 schema 没有声明的键。"""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from typing import Any


def _schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    with path.open(encoding="utf-8-sig") as file:
        return json.load(file)


SCHEMA = _schema()
GROUPS = {
    key: entry
    for key, entry in SCHEMA.items()
    if entry["type"] == "object" and not entry.get("invisible")
}
SECTIONS = {field: group for group, meta in GROUPS.items() for field in meta["items"]}
FIELDS = {key: GROUPS[group]["items"][key] for key, group in SECTIONS.items()}


def migrate_settings(raw: Any) -> bool:
    """把原值移入分组，仅在宿主提供分组结构时运行一次。

    隐藏键用于让 AstrBot 保留尚未迁移的值。迁移后重置它们，尤其不能留下第二份口令。
    旧版渲染器默认值为 auto，兼容键默认留空，便于区分旧安装和新安装。
    """
    if not isinstance(raw, MutableMapping) or raw.get("grouped_config"):
        return False
    if not all(isinstance(raw.get(key), MutableMapping) for key in GROUPS):
        return False
    old = bool(raw.get("card_renderer")) or any(
        k in raw and raw[k] != SCHEMA[k].get("default") for k in SECTIONS if k in SCHEMA
    )
    for key, group in SECTIONS.items():
        if key not in SCHEMA or key not in raw:
            continue
        value = raw[key]
        if old and value is not None and (key != "card_renderer" or value):
            if FIELDS[key].get("_special") == "select_providers" and isinstance(value, str):
                value = [value] if value.strip() else []
            raw[group][key] = value
        raw[key] = copy.deepcopy(SCHEMA[key].get("default"))
    raw["grouped_config"] = True
    return True


def flatten_settings(raw: Any) -> Any:
    if not isinstance(raw, Mapping):
        return raw
    values = dict(raw)
    for group in GROUPS:
        section = raw.get(group)
        if isinstance(section, Mapping):
            values.update(section)
    return values


def write_patch(config: MutableMapping[str, Any], patch: Mapping[str, Any]) -> None:
    for key, value in patch.items():
        group = SECTIONS[key]
        section = config.get(group)
        if isinstance(section, MutableMapping):
            section[key] = value
        else:
            config[key] = value
