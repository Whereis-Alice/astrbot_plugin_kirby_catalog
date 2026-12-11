"""Resolve the settings layout and migrate values saved before it was grouped."""

import json
from collections.abc import Iterator, Mapping
from copy import deepcopy
from functools import lru_cache
from pathlib import Path
from typing import Any

_MIGRATED = "config_layout_migrated"
_MISSING = object()


def _fields(
    schema: Mapping[str, Any], parents: tuple[str, ...] = ()
) -> Iterator[tuple[tuple[str, ...], dict]]:
    for key, node in schema.items():
        path = (*parents, key)
        if node["type"] == "object":
            yield from _fields(node["items"], path)
        else:
            yield path, node


@lru_cache(maxsize=1)
def _layout() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]], dict]:
    schema = json.loads(
        Path(__file__).with_name("_conf_schema.json").read_text(encoding="utf-8")
    )
    paths, legacy, defaults = {}, {}, {}
    for path, node in _fields(schema):
        key = path[-1]
        if key == _MIGRATED:
            continue
        if node.get("invisible"):
            legacy[key] = path
        else:
            paths[key] = path
            defaults[key] = node["default"]
    return paths, legacy, defaults


def _read(config: Mapping[str, Any], path: tuple[str, ...]) -> Any:
    value: Any = config
    for part in path:
        if not isinstance(value, Mapping):
            return _MISSING
        value = value.get(part, _MISSING)
    return value


def migrate_layout(config: dict[str, Any]) -> bool:
    """Copy old overrides once, after AstrBot fills the new groups' defaults."""
    if config.get(_MIGRATED):
        return False

    paths, legacy, defaults = _layout()
    for key, previous in legacy.items():
        path = paths[key]
        value = _read(config, previous)
        if value is _MISSING or value is None or value == defaults[key]:
            continue
        current = _read(config, path)
        if current is not _MISSING and current != defaults[key]:
            continue
        group = config
        for part in path[:-1]:
            child = group.get(part)
            if not isinstance(child, dict):
                child = {}
                group[part] = child
            group = child
        group[key] = deepcopy(value)
    config[_MIGRATED] = True
    return True


def get_setting(config: Mapping[str, Any], key: str, default: Any) -> Any:
    paths, legacy, _ = _layout()
    value = config.get(key, default)
    if value == default and key in paths:
        grouped = _read(config, paths[key])
        if grouped is _MISSING and key in legacy and not config.get(_MIGRATED):
            grouped = _read(config, legacy[key])
        if grouped is not _MISSING:
            value = grouped
    return default if value is None else value
