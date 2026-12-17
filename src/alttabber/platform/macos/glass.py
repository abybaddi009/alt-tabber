"""Native macOS glass (NSVisualEffectView) support for overlay windows.

Qt's ``WA_TranslucentBackground`` only clears the window; real vibrancy needs
an ``NSVisualEffectView`` in the AppKit hierarchy. This module wraps the
window's existing Qt content view in a container so the effect view sits
behind Qt's rendering instead of covering it, and clips the container to the
overlay's rounded corners.

All AppKit access is lazy and guarded by ``sys.platform`` so importing this
module on Linux/Windows is harmless. Every failure returns ``False``; callers
fall back to the solid palette.
"""

from __future__ import annotations

import os
import sys

from .overlay import _ns_window

# AppKit enum fallbacks (macOS 10.14+); named constants are preferred below.
_NS_VIEW_WIDTH_SIZABLE = 2
_NS_VIEW_HEIGHT_SIZABLE = 16
_NS_VISUAL_EFFECT_MATERIAL_HUD_WINDOW = 13
_NS_VISUAL_EFFECT_BLENDING_MODE_BEHIND_WINDOW = 0
_NS_VISUAL_EFFECT_STATE_ACTIVE = 0


def _dbg(message: str) -> None:
    if os.environ.get("ALTTABBER_DEBUG_MACOS") == "1":
        print(f"[alttabber macos glass] {message}", file=sys.stderr, flush=True)


def glass_available() -> bool:
    """True on macOS when AppKit exposes NSVisualEffectView."""
    if sys.platform != "darwin":
        return False
    try:
        import AppKit  # type: ignore

        return hasattr(AppKit, "NSVisualEffectView")
    except Exception:
        return False


def reduce_transparency() -> bool:
    """Respect macOS Accessibility -> Display -> Reduce transparency."""
    if sys.platform != "darwin":
        return False
    try:
        import AppKit  # type: ignore

        workspace = AppKit.NSWorkspace.sharedWorkspace()
        method = getattr(workspace, "accessibilityDisplayShouldReduceTransparency", None)
        if method is not None:
            return bool(method())
    except Exception as exc:
        _dbg(f"reduce_transparency: {exc!r}")
    return False


def should_enable(material: str) -> bool:
    """Whether overlays should render with native glass for ``material``."""
    return (
        material == "glass"
        and glass_available()
        and not reduce_transparency()
    )


def _set_corner_radius(container, radius: float) -> None:
    try:
        container.setWantsLayer_(True)
        layer = container.layer()
        if layer is not None:
            layer.setCornerRadius_(float(max(0.0, radius)))
            layer.setMasksToBounds_(True)
    except Exception as exc:
        _dbg(f"set corner radius: {exc!r}")


def _remove_glass(widget) -> None:
    state = getattr(widget, "_alttabber_glass_state", None)
    if not isinstance(state, dict):
        return
    try:
        import AppKit  # type: ignore

        window = state.get("window")
        effect = state.get("effect")
        old_content = state.get("old_content")
        if effect is not None:
            try:
                effect.removeFromSuperview()
            except Exception:
                pass
        if window is not None and old_content is not None:
            try:
                old_content.removeFromSuperview()
            except Exception:
                pass
            try:
                old_content.setAutoresizingMask_(
                    getattr(AppKit, "NSViewWidthSizable", _NS_VIEW_WIDTH_SIZABLE)
                    | getattr(AppKit, "NSViewHeightSizable", _NS_VIEW_HEIGHT_SIZABLE)
                )
                window.setContentView_(old_content)
            except Exception as exc:
                _dbg(f"restore content view: {exc!r}")
        if window is not None:
            try:
                prev_opaque = state.get("prev_opaque")
                if prev_opaque is not None:
                    window.setOpaque_(bool(prev_opaque))
                prev_bg = state.get("prev_bg")
                if prev_bg is not None:
                    window.setBackgroundColor_(prev_bg)
            except Exception as exc:
                _dbg(f"restore window background: {exc!r}")
    except Exception as exc:
        _dbg(f"remove glass: {exc!r}")
    finally:
        try:
            delattr(widget, "_alttabber_glass_state")
        except Exception:
            pass


def apply_glass(widget, enabled: bool, *, radius: float = 16.0) -> bool:
    """Install/refresh or remove native glass on ``widget``'s NSWindow.

    Returns ``True`` only when native glass is active after the call. Callers
    must use solid styling whenever this returns ``False`` (including when
    glass was requested but the platform/accessibility settings disallow it).
    """
    if sys.platform != "darwin":
        return False
    if not enabled or not glass_available() or reduce_transparency():
        _remove_glass(widget)
        return False
    try:
        import AppKit  # type: ignore

        ns_window = _ns_window(widget)
        if ns_window is None:
            _dbg("no NSWindow for widget")
            _remove_glass(widget)
            return False

        state = getattr(widget, "_alttabber_glass_state", None)
        if isinstance(state, dict) and state.get("window") is ns_window:
            try:
                current = ns_window.contentView()
            except Exception:
                current = None
            if current is state.get("container"):
                _set_corner_radius(current, radius)
                ns_window.setOpaque_(False)
                ns_window.setBackgroundColor_(AppKit.NSColor.clearColor())
                return True
        if isinstance(state, dict):
            _remove_glass(widget)

        old_content = ns_window.contentView()
        if old_content is None:
            return False

        width_sizable = getattr(
            AppKit, "NSViewWidthSizable", _NS_VIEW_WIDTH_SIZABLE
        )
        height_sizable = getattr(
            AppKit, "NSViewHeightSizable", _NS_VIEW_HEIGHT_SIZABLE
        )
        container = AppKit.NSView.alloc().initWithFrame_(old_content.frame())
        container.setAutoresizingMask_(width_sizable | height_sizable)
        _set_corner_radius(container, radius)

        effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
            container.bounds()
        )
        effect.setAutoresizingMask_(width_sizable | height_sizable)
        effect.setMaterial_(
            getattr(
                AppKit,
                "NSVisualEffectMaterialHUDWindow",
                _NS_VISUAL_EFFECT_MATERIAL_HUD_WINDOW,
            )
        )
        effect.setBlendingMode_(
            getattr(
                AppKit,
                "NSVisualEffectBlendingModeBehindWindow",
                _NS_VISUAL_EFFECT_BLENDING_MODE_BEHIND_WINDOW,
            )
        )
        effect.setState_(
            getattr(
                AppKit,
                "NSVisualEffectStateActive",
                _NS_VISUAL_EFFECT_STATE_ACTIVE,
            )
        )
        effect.setEmphasized_(False)

        prev_opaque = bool(ns_window.isOpaque())
        try:
            prev_bg = ns_window.backgroundColor()
        except Exception:
            prev_bg = None

        # Keep Qt's content view above the effect view inside the container.
        # Replace the window's contentView first so AppKit releases the old
        # content view from the frame view before we reparent it.
        container.addSubview_(effect)
        ns_window.setContentView_(container)
        try:
            old_content.removeFromSuperview()
        except Exception:
            pass
        old_content.setFrame_(container.bounds())
        old_content.setAutoresizingMask_(width_sizable | height_sizable)
        container.addSubview_(old_content)

        ns_window.setOpaque_(False)
        ns_window.setBackgroundColor_(AppKit.NSColor.clearColor())
        setattr(
            widget,
            "_alttabber_glass_state",
            {
                "window": ns_window,
                "container": container,
                "effect": effect,
                "old_content": old_content,
                "prev_opaque": prev_opaque,
                "prev_bg": prev_bg,
            },
        )
        return True
    except Exception as exc:
        _dbg(f"apply glass failed: {exc!r}")
        _remove_glass(widget)
        return False
