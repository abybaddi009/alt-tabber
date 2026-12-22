"""Native macOS glass support for overlay windows.

Qt's ``WA_TranslucentBackground`` only clears the window; real glass needs a
native AppKit view. On macOS 26+ this uses ``NSGlassEffectView`` (Liquid
Glass) in its Regular style, which adapts to the backdrop per pixel so text
stays legible over mixed content; Clear does not and needs a heavy tint. On
older macOS it falls back to ``NSVisualEffectView`` with the
appearance-adaptive ``Popover`` material. Both are inserted as siblings below
Qt's content view rather than replacing ``NSWindow.contentView``: Qt keeps
managing the window's geometry and resizes normally.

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
_NS_VISUAL_EFFECT_MATERIAL_POPOVER = 6
_NS_VISUAL_EFFECT_BLENDING_MODE_BEHIND_WINDOW = 0
_NS_VISUAL_EFFECT_STATE_ACTIVE = 0
_NS_GLASS_EFFECT_VIEW_STYLE_REGULAR = 0


def _dbg(message: str) -> None:
    if os.environ.get("ALTTABBER_DEBUG_MACOS") == "1":
        print(f"[alttabber macos glass] {message}", file=sys.stderr, flush=True)


def _liquid_glass_class():
    """Return AppKit's NSGlassEffectView class when usable, else None."""
    if sys.platform != "darwin":
        return None
    try:
        import AppKit  # type: ignore

        cls = getattr(AppKit, "NSGlassEffectView", None)
        if cls is None:
            return None
        resolver = getattr(AppKit, "NSClassFromString", None)
        if resolver is not None:
            try:
                if resolver("NSGlassEffectView") is None:
                    return None
            except Exception:
                pass
        return cls
    except Exception:
        return None


def liquid_glass_available() -> bool:
    """True on macOS 26+ when AppKit exposes NSGlassEffectView."""
    return _liquid_glass_class() is not None


def glass_available() -> bool:
    """True on macOS when AppKit exposes a native glass/effect view."""
    if sys.platform != "darwin":
        return False
    try:
        import AppKit  # type: ignore

        return bool(
            _liquid_glass_class() is not None
            or getattr(AppKit, "NSVisualEffectView", None) is not None
        )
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


def _has_native_cocoa_window() -> bool:
    """True unless Qt is using a non-native platform plugin (e.g. offscreen)."""
    try:
        from PySide6.QtGui import QGuiApplication  # type: ignore

        app = QGuiApplication.instance()
        return app is None or app.platformName() == "cocoa"
    except Exception:
        return True


def should_enable(material: str) -> bool:
    """Whether overlays should render with native glass for ``material``."""
    return (
        material == "glass"
        and glass_available()
        and _has_native_cocoa_window()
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
        window = state.get("window")
        container = state.get("container")
        effect = state.get("effect")
        if container is not None:
            try:
                container.removeFromSuperview()
            except Exception:
                pass
        if effect is not None and effect is not container:
            try:
                effect.removeFromSuperview()
            except Exception:
                pass
        if window is not None:
            try:
                prev_opaque = state.get("prev_opaque")
                if prev_opaque is not None:
                    window.setOpaque_(bool(prev_opaque))
                prev_bg = state.get("prev_bg")
                if prev_bg is not None:
                    window.setBackgroundColor_(prev_bg)
                if hasattr(window, "setHasShadow_"):
                    window.setHasShadow_(True)
                if hasattr(window, "invalidateShadow"):
                    window.invalidateShadow()
            except Exception as exc:
                _dbg(f"restore window background: {exc!r}")
    except Exception as exc:
        _dbg(f"remove glass: {exc!r}")
    finally:
        try:
            delattr(widget, "_alttabber_glass_state")
        except Exception:
            pass


def apply_glass(
    widget, enabled: bool, *, radius: float = 16.0, shadow: bool = True
) -> bool:
    """Install/refresh or remove native glass on ``widget``'s NSWindow.

    Returns ``True`` only when native glass is active after the call. Callers
    must use solid styling whenever this returns ``False`` (including when
    glass was requested but the platform/accessibility settings disallow it).

    Pass ``shadow=False`` for very large windows: macOS outlines those with a
    coarse shadow shape that shows as jagged lines outside the rounded corners.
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
            container = state.get("container")
            try:
                attached = (
                    container is not None
                    and container.superview() is not None
                    and ns_window.contentView() is state.get("old_content")
                )
            except Exception:
                attached = False
            if attached:
                if state.get("kind") == "liquid":
                    try:
                        container.setCornerRadius_(float(max(0.0, radius)))
                        container.setStyle_(
                            getattr(
                                AppKit,
                                "NSGlassEffectViewStyleRegular",
                                _NS_GLASS_EFFECT_VIEW_STYLE_REGULAR,
                            )
                        )
                    except Exception as exc:
                        _dbg(f"refresh liquid glass: {exc!r}")
                    _set_corner_radius(container, radius)
                else:
                    _set_corner_radius(container, radius)
                ns_window.setOpaque_(False)
                ns_window.setBackgroundColor_(AppKit.NSColor.clearColor())
                return True
        if isinstance(state, dict):
            _remove_glass(widget)

        old_content = ns_window.contentView()
        if old_content is None:
            return False
        host = old_content.superview()
        if host is None:
            return False

        width_sizable = getattr(
            AppKit, "NSViewWidthSizable", _NS_VIEW_WIDTH_SIZABLE
        )
        height_sizable = getattr(
            AppKit, "NSViewHeightSizable", _NS_VIEW_HEIGHT_SIZABLE
        )
        mask = width_sizable | height_sizable

        prev_opaque = bool(ns_window.isOpaque())
        try:
            prev_bg = ns_window.backgroundColor()
        except Exception:
            prev_bg = None

        liquid_cls = _liquid_glass_class()
        if liquid_cls is not None:
            # Liquid Glass (macOS 26+). Keep Qt's QNSView as the window's
            # contentView so Qt can still resize/move the NSWindow; the
            # glass view sits directly below it in the frame view.
            container = liquid_cls.alloc().initWithFrame_(old_content.frame())
            container.setAutoresizingMask_(mask)
            try:
                container.setStyle_(
                    getattr(
                        AppKit,
                        "NSGlassEffectViewStyleRegular",
                        _NS_GLASS_EFFECT_VIEW_STYLE_REGULAR,
                    )
                )
            except Exception as exc:
                _dbg(f"set liquid glass style: {exc!r}")
            try:
                container.setCornerRadius_(float(max(0.0, radius)))
            except Exception as exc:
                _dbg(f"set liquid glass corner radius: {exc!r}")
            _set_corner_radius(container, radius)
            host.addSubview_positioned_relativeTo_(
                container,
                getattr(AppKit, "NSWindowBelow", -1),
                old_content,
            )
            container.setFrame_(old_content.frame())
            kind = "liquid"
            effect = None
        else:
            container = AppKit.NSView.alloc().initWithFrame_(old_content.frame())
            container.setAutoresizingMask_(mask)
            _set_corner_radius(container, radius)

            effect = AppKit.NSVisualEffectView.alloc().initWithFrame_(
                container.bounds()
            )
            effect.setAutoresizingMask_(mask)
            effect.setMaterial_(
                getattr(
                    AppKit,
                    "NSVisualEffectMaterialPopover",
                    _NS_VISUAL_EFFECT_MATERIAL_POPOVER,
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

            # Keep the effect directly behind Qt's content view in the
            # frame view, without replacing NSWindow.contentView.
            container.addSubview_(effect)
            host.addSubview_positioned_relativeTo_(
                container,
                getattr(AppKit, "NSWindowBelow", -1),
                old_content,
            )
            container.setFrame_(old_content.frame())
            kind = "visual"

        ns_window.setOpaque_(False)
        ns_window.setBackgroundColor_(AppKit.NSColor.clearColor())
        if hasattr(ns_window, "setHasShadow_"):
            ns_window.setHasShadow_(shadow)
        if hasattr(ns_window, "invalidateShadow"):
            ns_window.invalidateShadow()
        setattr(
            widget,
            "_alttabber_glass_state",
            {
                "window": ns_window,
                "container": container,
                "effect": effect,
                "kind": kind,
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
