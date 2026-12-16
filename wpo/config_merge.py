"""Layered JSON configuration: later layers override earlier ones key by key."""

from __future__ import annotations

import copy


def merge_config(base: dict, *overrides: dict) -> dict:
    """`base` with each override applied in order; objects merge per key, any other value replaces.

    The result shares no object with its inputs, so mutating a merged config never reaches
    module-level defaults or another config built from the same layers.
    """
    merged = copy.deepcopy(base)
    for override in overrides:
        _apply(merged, override)
    return merged


def _apply(target: dict, override: dict) -> None:
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            _apply(target[key], value)
        else:
            target[key] = copy.deepcopy(value)
