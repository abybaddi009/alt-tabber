"""Hyprland theme accent detection for automatic overlay palette matching.

Hyprland does not expose a full desktop palette. It does expose border color
options (``general:col.active_border``), which is enough to match the overlay's
accent to the compositor theme while keeping readable built-in surfaces.
Results are cached briefly so opening the overlay does not spawn ``hyprctl``
on every key release.
"""

from __future__ import annotations

import time

from ...core.theme import parse_hyprland_accent

_ACTIVE_BORDER_OPTION = "general:col.active_border"
_CACHE_TTL_SECONDS = 2.0
_cache: tuple[float, str | None] | None = None


def clear_cache() -> None:
    """Drop the cached accent (tests and explicit theme reloads)."""
    global _cache
    _cache = None


def _raw_option_value(data: object) -> str:
    if not isinstance(data, dict):
        return ""
    for key in ("gradient", "str", "custom", "value"):
        value = data.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return ""


def accent_color(*, force: bool = False) -> str | None:
    """Return the active border color as ``#rrggbb``, or ``None``.

    Transparent/unset borders (the common ``"0 0deg"`` default) return None.
    """
    global _cache
    from . import backend

    if not backend.available():
        return None
    now = time.monotonic()
    if not force and _cache is not None and now - _cache[0] < _CACHE_TTL_SECONDS:
        return _cache[1]
    accent: str | None = None
    try:
        data = backend.hyprctl_json("getoption", _ACTIVE_BORDER_OPTION)
    except Exception:
        data = None
    accent = parse_hyprland_accent(_raw_option_value(data))
    _cache = (now, accent)
    return accent
