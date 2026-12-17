"""Hyprland helpers for Alt-Tabber's own overlay surfaces.

Wayland clients cannot focus themselves; they can only request activation
(xdg-activation). Under Hyprland that request is occasionally dropped when it
races the surface's first map, leaving the overlay visible but with keyboard
focus still on the window underneath. Dispatching focus explicitly after show
makes Up/Down/Escape and typing reliably reach the palette and switcher.
"""

from __future__ import annotations

import re

from .backend import dispatch_focus, hyprland_debug


def ensure_focused(title: str) -> bool:
    """Give keyboard focus to the overlay window with ``title``.

    Returns whether a window was actually focused. Safe to call after the
    overlay was hidden again: the dispatcher then reports "window not found"
    and nothing changes.
    """
    if title:
        selector = f"title:^{re.escape(title)}$"
        if dispatch_focus(selector):
            hyprland_debug(f"overlay focus -> {title!r}")
            return True
    # Qt exports the application name as the Wayland title when
    # QWidget.windowTitle() is empty, so a missing Qt title must still focus
    # by app class rather than silently leaving keys on the window below.
    if dispatch_focus("class:alttabber"):
        hyprland_debug(f"overlay focus -> class fallback ({title!r})")
        return True
    hyprland_debug(f"overlay focus failed for {title!r}")
    return False
