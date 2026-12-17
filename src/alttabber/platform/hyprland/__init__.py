"""Hyprland (Wayland) platform backend for Alt-Tabber.

Only :func:`available` is imported eagerly: it touches no Qt, so headless
paths (``alttabber --list``) can import provider modules without loading
PySide6. Qt-dependent classes resolve on first attribute access.
"""

from __future__ import annotations

from .backend import available

__all__ = [
    "available",
    "EventServer",
    "HyprlandHotkeyProvider",
    "HyprlandWindowProvider",
]


def __getattr__(name: str):
    if name == "EventServer":
        from .ipc import EventServer

        return EventServer
    if name == "HyprlandHotkeyProvider":
        from .hotkeys import HyprlandHotkeyProvider

        return HyprlandHotkeyProvider
    if name == "HyprlandWindowProvider":
        from .windows import HyprlandWindowProvider

        return HyprlandWindowProvider
    raise AttributeError(name)
