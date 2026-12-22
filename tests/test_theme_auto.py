"""Automatic palette matching, Hyprland accent fallback, and glass material."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

from alttabber.core import theme
from alttabber.core.config import Config, load_config, save_config
from alttabber.core.theme import (
    OverlayPalette,
    glass_overlay_palette,
    glass_enabled_for,
    hyprland_accent_palette,
    load_overlay_palette,
    parse_hyprland_accent,
    resolve_overlay_palette,
)


def test_pywal_palette_json_normalizes_special_and_colors(tmp_path: Path) -> None:
    path = tmp_path / "colors.json"
    path.write_text(
        json.dumps(
            {
                "special": {
                    "background": "#101010",
                    "foreground": "#eeeeee",
                    "cursor": "#ffffff",
                    "selection": "#333333",
                },
                "colors": {
                    "color0": "#000000",
                    "color1": "#cc0000",
                    "color2": "#00cc00",
                    "color4": "#33aaff",
                    "color7": "#dddddd",
                    "color8": "#777777",
                },
            }
        ),
        encoding="utf-8",
    )
    pal = load_overlay_palette(path)
    assert pal.background == "#101010"
    assert pal.text == "#eeeeee"
    assert pal.panel == "#000000"
    assert pal.accent == "#33aaff"
    assert pal.accent_text == "#000000"
    assert pal.muted == "#777777"
    assert pal.field_border == "rgba(119,119,119,97)"
    assert pal.hover == "rgba(119,119,119,51)"
    assert pal.separator == "rgba(119,119,119,56)"


def test_wallust_palette_with_colors_in_special(tmp_path: Path) -> None:
    path = tmp_path / "wallust.json"
    palette = {
        "background": "#111111",
        "foreground": "#f0f0f0",
        **{f"color{i}": "#101010" for i in range(16)},
    }
    palette["color0"] = "#121212"
    palette["color4"] = "#ff8800"
    palette["color8"] = "#555555"
    path.write_text(
        json.dumps({"special": palette, "colors": {}}), encoding="utf-8"
    )
    loaded = load_overlay_palette(path)
    assert loaded.background == "#111111"
    assert loaded.text == "#f0f0f0"
    assert loaded.panel == "#121212"
    assert loaded.accent == "#ff8800"
    assert loaded.muted == "#555555"


def test_matugen_nested_camelcase_palette(tmp_path: Path) -> None:
    path = tmp_path / "matugen.json"
    path.write_text(
        json.dumps(
            {
                "colors": {
                    "surface": "#0f1720",
                    "onSurface": "#e2e8f0",
                    "onSurfaceVariant": "#94a3b8",
                    "primary": "#66ccff",
                    "onPrimary": "#001122",
                    "outline": "#334455",
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = load_overlay_palette(path)
    assert loaded.panel == "#0f1720"
    assert loaded.text == "#e2e8f0"
    assert loaded.muted == "#94a3b8"
    assert loaded.accent == "#66ccff"
    assert loaded.accent_text == "#001122"
    assert loaded.field_border == "#334455"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("rgba(33ccffee) rgba(00ff99ee) 45deg", "#33ccff"),
        ("66ffff00 0deg", "#ffff00"),
        ("0 0deg", None),
        ("rgba(51, 204, 255, 0.9)", "#33ccff"),
        ("rgb(33ccff)", "#33ccff"),
        ("0xff0088cc", "#0088cc"),
    ],
)
def test_parse_hyprland_accent(raw: str, expected: str | None) -> None:
    assert parse_hyprland_accent(raw) == expected


def test_hyprland_accent_palette_uses_contrast_text() -> None:
    dark = hyprland_accent_palette("#112233")
    assert dark.accent == "#112233"
    assert dark.accent_text == "#ffffff"
    bright = hyprland_accent_palette("#ffee00")
    assert bright.accent_text == "#000000"


def test_hyprland_accent_cache_and_errors(monkeypatch) -> None:
    from alttabber.platform.hyprland import backend
    from alttabber.platform.hyprland import theme as ht

    calls: list[tuple[str, ...]] = []
    responses = [
        {"gradient": "ff33ccff 45deg"},
        {"gradient": "ff00ff00 0deg"},
    ]

    def fake_hyprctl_json(*args: str):
        calls.append(args)
        response = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(response, Exception):
            raise response
        return response

    monkeypatch.setattr(backend, "available", lambda: True)
    monkeypatch.setattr(backend, "hyprctl_json", fake_hyprctl_json)
    ht.clear_cache()
    try:
        assert ht.accent_color() == "#33ccff"
        assert ht.accent_color() == "#33ccff"
        assert len(calls) == 1
        assert ht.accent_color(force=True) == "#00ff00"
        assert len(calls) == 2
    finally:
        ht.clear_cache()


def test_resolve_auto_picks_newest_valid_candidate_glob(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(theme, "DEFAULT_PALETTE_CANDIDATES", ())
    older = tmp_path / "palette-old.json"
    newer = tmp_path / "palette-new.json"
    broken = tmp_path / "palette-broken.json"
    older.write_text('{"background": "#111111"}', encoding="utf-8")
    newer.write_text('{"background": "#222222"}', encoding="utf-8")
    broken.write_text("not json", encoding="utf-8")
    os.utime(older, (1_000_000, 1_000_000))
    os.utime(newer, (2_000_000, 2_000_000))
    os.utime(broken, (3_000_000, 3_000_000))

    cfg = Config()
    cfg.theme.source = "auto"
    cfg.theme.palette_candidates = [str(tmp_path / "palette-*.json")]
    result = resolve_overlay_palette(cfg)
    assert result.palette.background == "#222222"
    assert result.source == f"file:{newer}"
    err = capsys.readouterr().err
    assert "could not load theme palette" in err
    assert "palette-broken.json" in err


def test_explicit_palette_file_wins_over_auto_candidates(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setattr(theme, "DEFAULT_PALETTE_CANDIDATES", ())
    candidate = tmp_path / "candidate.json"
    explicit = tmp_path / "explicit.json"
    candidate.write_text('{"background": "#111111"}', encoding="utf-8")
    explicit.write_text('{"background": "#abcdef"}', encoding="utf-8")
    cfg = Config()
    cfg.theme.palette_file = str(explicit)
    cfg.theme.palette_candidates = [str(candidate)]
    result = resolve_overlay_palette(cfg)
    assert result.palette.background == "#abcdef"
    assert result.source == f"file:{explicit}"


def test_source_none_disables_auto_and_hyprland(monkeypatch) -> None:
    monkeypatch.setattr(
        theme, "_hyprland_accent", lambda: (_ for _ in ()).throw(AssertionError)
    )
    cfg = Config()
    cfg.theme.source = "none"
    result = resolve_overlay_palette(cfg)
    assert result.palette == OverlayPalette()
    assert result.source == "default"


def test_source_auto_falls_back_to_hyprland_accent(monkeypatch) -> None:
    monkeypatch.setattr(theme, "DEFAULT_PALETTE_CANDIDATES", ())
    monkeypatch.setattr(theme, "_hyprland_accent", lambda: "#112233")
    cfg = Config()
    cfg.theme.source = "auto"
    result = resolve_overlay_palette(cfg)
    assert result.source == "hyprland"
    assert result.palette.accent == "#112233"
    assert result.palette.background == OverlayPalette().background


def test_source_hyprland_ignores_candidate_files(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(theme, "DEFAULT_PALETTE_CANDIDATES", ())
    candidate = tmp_path / "candidate.json"
    candidate.write_text('{"background": "#111111"}', encoding="utf-8")
    monkeypatch.setattr(theme, "_hyprland_accent", lambda: "#445566")
    cfg = Config()
    cfg.theme.source = "hyprland"
    cfg.theme.palette_candidates = [str(candidate)]
    result = resolve_overlay_palette(cfg)
    assert result.source == "hyprland"
    assert result.palette.accent == "#445566"
    assert result.palette.background == OverlayPalette().background


def test_theme_config_roundtrip(tmp_path: Path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        """
schema_version = 1
[theme]
palette_file = "~/palette.json"
material = "glass"
source = "hyprland"
palette_candidates = ["~/a.json", "~/.config/q/*/colors.json"]
""",
        encoding="utf-8",
    )
    cfg = load_config(path)
    assert cfg.theme.palette_file == "~/palette.json"
    assert cfg.theme.material == "glass"
    assert cfg.theme.source == "hyprland"
    assert cfg.theme.palette_candidates == [
        "~/a.json",
        "~/.config/q/*/colors.json",
    ]
    save_config(cfg, path)
    reloaded = load_config(path)
    assert reloaded.theme.material == "glass"
    assert reloaded.theme.source == "hyprland"
    assert reloaded.theme.palette_candidates == cfg.theme.palette_candidates


def test_glass_overlay_palette_lowers_alpha_and_preserves_content() -> None:
    base = OverlayPalette(
        background="#101010",
        panel="rgba(20,20,20,235)",
        field_bg="#ffffff",
        field_border="rgba(255,255,255,15%)",
        hover="rgba(255,255,255,12%)",
        separator="rgba(255,255,255,10%)",
        text="#abcdef",
        muted="#999999",
        accent="#ff00aa",
        accent_text="#000000",
    )
    glass = glass_overlay_palette(base)
    assert glass.background == "rgba(16,16,16,20)"
    assert glass.panel == "rgba(20,20,20,13)"
    assert glass.field_bg == "rgba(255,255,255,26)"
    assert glass.field_border == "rgba(255,255,255,66)"
    assert glass.hover == "rgba(255,255,255,31)"
    assert glass.separator == "rgba(255,255,255,56)"
    assert glass.text == base.text
    assert glass.muted == "rgba(171,205,239,217)"
    assert glass_overlay_palette(OverlayPalette()).text == "#ffffff"
    assert glass.accent == base.accent
    assert glass.accent_text == base.accent_text


def test_glass_overlay_palette_adapts_to_light_palette() -> None:
    base = OverlayPalette(
        background="rgba(246,246,248,242)",
        panel="rgba(255,255,255,235)",
        field_bg="#ffffff",
        field_border="rgba(0,0,0,15%)",
        hover="rgba(0,0,0,7%)",
        separator="rgba(0,0,0,9%)",
        text="#1d1d1f",
        muted="#6e6e73",
    )
    glass = glass_overlay_palette(base)
    assert glass.background == "rgba(246,246,248,20)"
    assert glass.panel == "rgba(255,255,255,13)"
    assert glass.field_bg == "rgba(255,255,255,26)"
    assert glass.field_border == "rgba(0,0,0,31)"
    assert glass.hover == "rgba(0,0,0,26)"
    assert glass.separator == "rgba(0,0,0,36)"
    assert glass.text == "#1d1d1f"


def test_default_overlay_palette_follows_macos_light_appearance(monkeypatch) -> None:
    monkeypatch.setattr(theme.sys, "platform", "darwin")
    monkeypatch.setattr(theme, "_system_prefers_light", lambda: True)
    assert theme.default_overlay_palette() == theme.LIGHT_OVERLAY_PALETTE
    monkeypatch.setattr(theme, "_system_prefers_light", lambda: False)
    assert theme.default_overlay_palette() == OverlayPalette()
    monkeypatch.setattr(theme.sys, "platform", "linux")
    monkeypatch.setattr(theme, "_system_prefers_light", lambda: True)
    assert theme.default_overlay_palette() == OverlayPalette()


def test_glass_enabled_only_on_macos_when_available(monkeypatch) -> None:
    import alttabber.platform.macos.glass as glass

    cfg = Config()
    cfg.theme.material = "glass"
    monkeypatch.setattr(theme.sys, "platform", "linux")
    assert glass_enabled_for(cfg) is False
    monkeypatch.setattr(theme.sys, "platform", "darwin")
    monkeypatch.setattr(glass, "should_enable", lambda material: material == "glass")
    assert glass_enabled_for(cfg) is True
    monkeypatch.setattr(glass, "should_enable", lambda material: False)
    assert glass_enabled_for(cfg) is False
    cfg.theme.material = "solid"
    assert glass_enabled_for(cfg) is False


def test_glass_module_is_safe_noop_outside_macos(monkeypatch) -> None:
    from alttabber.platform.macos import glass

    monkeypatch.setattr(glass.sys, "platform", "linux")
    assert glass.glass_available() is False
    assert glass.liquid_glass_available() is False
    assert glass.should_enable("glass") is False
    assert glass.apply_glass(object(), enabled=True) is False


def test_apply_glass_installs_and_removes_with_fake_appkit(monkeypatch) -> None:
    import types

    from alttabber.platform.macos import glass

    class FakeLayer:
        def __init__(self) -> None:
            self.corner_radius = None
            self.masks_to_bounds = None

        def setCornerRadius_(self, value) -> None:
            self.corner_radius = value

        def setMasksToBounds_(self, value) -> None:
            self.masks_to_bounds = value

    class FakeView:
        def __init__(self, frame=(0.0, 0.0, 640.0, 400.0)) -> None:
            self._frame = frame
            self.subviews: list = []
            self._superview = None
            self.autoresizing = None
            self.layer_obj = FakeLayer()
            self.material = None
            self.blending = None
            self.state = None
            self.emphasized = None

        def frame(self):
            return self._frame

        def bounds(self):
            _x, _y, w, h = self._frame
            return (0.0, 0.0, w, h)

        def setFrame_(self, value) -> None:
            self._frame = value

        def setAutoresizingMask_(self, value) -> None:
            self.autoresizing = value

        def setWantsLayer_(self, value) -> None:
            self.wants_layer = value

        def layer(self):
            return self.layer_obj

        def addSubview_(self, view) -> None:
            self.subviews.append(view)
            view._superview = self

        def addSubview_positioned_relativeTo_(self, view, _position, relative) -> None:
            index = self.subviews.index(relative)
            if _position < 0:
                self.subviews.insert(index, view)
            else:
                self.subviews.insert(index + 1, view)
            view._superview = self

        def superview(self):
            return self._superview

        def removeFromSuperview(self) -> None:
            if self._superview is not None:
                try:
                    self._superview.subviews.remove(self)
                except ValueError:
                    pass
                self._superview = None

        def setMaterial_(self, value) -> None:
            self.material = value

        def setBlendingMode_(self, value) -> None:
            self.blending = value

        def setState_(self, value) -> None:
            self.state = value

        def setEmphasized_(self, value) -> None:
            self.emphasized = value

    class FakeColor:
        @staticmethod
        def clearColor():
            return "clear"

    class FakeVisualEffectView(FakeView):
        pass

    class FakeWorkspace:
        def __init__(self) -> None:
            self.reduce = False

        def accessibilityDisplayShouldReduceTransparency(self) -> bool:
            return self.reduce

    workspace = FakeWorkspace()

    class FakeWorkspaceClass:
        @staticmethod
        def sharedWorkspace():
            return workspace

    class FakeAllocator:
        def __init__(self, view_cls) -> None:
            self._view_cls = view_cls

        def initWithFrame_(self, frame):
            return self._view_cls(frame)

    appkit = types.ModuleType("AppKit")
    appkit.NSView = type(
        "NSView", (), {"alloc": staticmethod(lambda: FakeAllocator(FakeView))}
    )
    appkit.NSVisualEffectView = type(
        "NSVisualEffectView",
        (),
        {"alloc": staticmethod(lambda: FakeAllocator(FakeVisualEffectView))},
    )
    appkit.NSColor = FakeColor
    appkit.NSWorkspace = FakeWorkspaceClass
    appkit.NSViewWidthSizable = 2
    appkit.NSViewHeightSizable = 16
    appkit.NSVisualEffectMaterialPopover = 6
    appkit.NSVisualEffectBlendingModeBehindWindow = 0
    appkit.NSVisualEffectStateActive = 0
    monkeypatch.setitem(sys.modules, "AppKit", appkit)

    class FakeWindow:
        def __init__(self) -> None:
            self.host = FakeView()
            self.old_content = FakeView()
            self.old_content._superview = self.host
            self.host.subviews.append(self.old_content)
            self.content = self.old_content
            self.opaque = True
            self.bg = "original"

        def contentView(self):
            return self.content

        def setContentView_(self, view) -> None:
            self.content = view

        def isOpaque(self) -> bool:
            return self.opaque

        def setOpaque_(self, value) -> None:
            self.opaque = bool(value)

        def backgroundColor(self):
            return self.bg

        def setBackgroundColor_(self, value) -> None:
            self.bg = value

    window = FakeWindow()
    monkeypatch.setattr(glass, "_ns_window", lambda widget: window)
    monkeypatch.setattr(glass.sys, "platform", "darwin")
    widget = types.SimpleNamespace()

    assert glass.apply_glass(widget, enabled=True, radius=14.0) is True
    # Qt's content view stays the window's contentView so Qt keeps managing
    # window geometry; the effect is installed as a sibling below it.
    assert window.content is window.old_content
    assert window.contentView() is window.old_content
    container = next(v for v in window.host.subviews if v is not window.old_content)
    effect = container.subviews[0]
    assert effect.material == 6
    assert effect.blending == 0
    assert effect.state == 0
    assert container.layer_obj.corner_radius == 14.0
    assert container.layer_obj.masks_to_bounds is True
    assert window.isOpaque() is False
    assert window.backgroundColor() == "clear"
    assert window.host.subviews.index(container) < window.host.subviews.index(
        window.old_content
    )

    # Second call refreshes in place.
    assert glass.apply_glass(widget, enabled=True, radius=18.0) is True
    assert window.content is window.old_content
    assert container.layer_obj.corner_radius == 18.0
    assert window.host.subviews.count(container) == 1

    # Reduce Transparency forces fallback and removes the effect view.
    workspace.reduce = True
    assert glass.apply_glass(widget, enabled=True, radius=18.0) is False
    assert window.content is window.old_content
    assert container not in window.host.subviews
    assert window.isOpaque() is True
    assert window.bg == "original"
    assert not hasattr(widget, "_alttabber_glass_state")


def test_apply_glass_uses_liquid_glass_when_available(monkeypatch) -> None:
    import types

    from alttabber.platform.macos import glass

    class FakeGlassView:
        def __init__(self, frame=(0.0, 0.0, 640.0, 400.0)) -> None:
            self._frame = frame
            self.autoresizing = None
            self.corner_radius = None
            self.style = None
            self._superview = None
            self.wants_layer = False

            class _Layer:
                corner_radius = None
                masks_to_bounds = False
                masked_corners = None

                def setCornerRadius_(inner_self, value) -> None:
                    inner_self.corner_radius = value

                def setMasksToBounds_(inner_self, value) -> None:
                    inner_self.masks_to_bounds = bool(value)

                def isGeometryFlipped(inner_self) -> bool:
                    return False

                def setMaskedCorners_(inner_self, value) -> None:
                    inner_self.masked_corners = value

            self._layer = _Layer()

        def setWantsLayer_(self, value) -> None:
            self.wants_layer = bool(value)

        def layer(self):
            return self._layer

        def frame(self):
            return self._frame

        def bounds(self):
            _x, _y, w, h = self._frame
            return (0.0, 0.0, w, h)

        def setFrame_(self, value) -> None:
            self._frame = value

        def setAutoresizingMask_(self, value) -> None:
            self.autoresizing = value

        def setCornerRadius_(self, value) -> None:
            self.corner_radius = value

        def setStyle_(self, value) -> None:
            self.style = value

        def superview(self):
            return self._superview

        def removeFromSuperview(self) -> None:
            if self._superview is not None:
                try:
                    self._superview.subviews.remove(self)
                except ValueError:
                    pass
                self._superview = None

    class FakeView:
        def __init__(self) -> None:
            self._superview = None
            self.subviews: list = []
            self.autoresizing = None
            self._frame = (0.0, 0.0, 640.0, 400.0)

        def frame(self):
            return self._frame

        def bounds(self):
            _x, _y, w, h = self._frame
            return (0.0, 0.0, w, h)

        def setFrame_(self, value) -> None:
            self._frame = value

        def setAutoresizingMask_(self, value) -> None:
            self.autoresizing = value

        def superview(self):
            return self._superview

        def addSubview_positioned_relativeTo_(self, view, _position, relative) -> None:
            index = self.subviews.index(relative)
            if _position < 0:
                self.subviews.insert(index, view)
            else:
                self.subviews.insert(index + 1, view)
            view._superview = self

        def removeFromSuperview(self) -> None:
            if self._superview is not None:
                try:
                    self._superview.subviews.remove(self)
                except ValueError:
                    pass
                self._superview = None

    class FakeAllocator:
        def __init__(self, view_cls) -> None:
            self._view_cls = view_cls

        def initWithFrame_(self, frame):
            return self._view_cls(frame)

    class FakeColor:
        @staticmethod
        def clearColor():
            return "clear"

    class FakeWorkspace:
        @staticmethod
        def accessibilityDisplayShouldReduceTransparency() -> bool:
            return False

    class FakeWorkspaceClass:
        @staticmethod
        def sharedWorkspace():
            return FakeWorkspace()

    appkit = types.ModuleType("AppKit")
    appkit.NSView = type(
        "NSView", (), {"alloc": staticmethod(lambda: FakeAllocator(FakeView))}
    )
    appkit.NSGlassEffectView = type(
        "NSGlassEffectView",
        (),
        {"alloc": staticmethod(lambda: FakeAllocator(FakeGlassView))},
    )
    appkit.NSVisualEffectView = type(
        "NSVisualEffectView", (), {"alloc": staticmethod(lambda: None)}
    )
    appkit.NSColor = FakeColor
    appkit.NSWorkspace = FakeWorkspaceClass
    appkit.NSViewWidthSizable = 2
    appkit.NSViewHeightSizable = 16
    appkit.NSGlassEffectViewStyleRegular = 0
    monkeypatch.setitem(sys.modules, "AppKit", appkit)

    class FakeWindow:
        def __init__(self) -> None:
            self.host = FakeView()
            self.old_content = FakeView()
            self.old_content._superview = self.host
            self.host.subviews.append(self.old_content)
            self.content = self.old_content
            self.opaque = True
            self.bg = "original"
            self.shadow = False
            self.invalidated = 0

        def contentView(self):
            return self.content

        def setContentView_(self, view) -> None:
            self.content = view

        def isOpaque(self) -> bool:
            return self.opaque

        def setOpaque_(self, value) -> None:
            self.opaque = bool(value)

        def backgroundColor(self):
            return self.bg

        def setBackgroundColor_(self, value) -> None:
            self.bg = value

        def setHasShadow_(self, value) -> None:
            self.shadow = bool(value)

        def invalidateShadow(self) -> None:
            self.invalidated += 1

    window = FakeWindow()
    monkeypatch.setattr(glass, "_ns_window", lambda widget: window)
    monkeypatch.setattr(glass.sys, "platform", "darwin")
    widget = types.SimpleNamespace()

    assert glass.apply_glass(widget, enabled=True, radius=16.0) is True
    # The Qt content view must remain NSWindow.contentView.
    assert window.content is window.old_content
    top = next(v for v in window.host.subviews if v is not window.old_content)
    assert isinstance(top, FakeGlassView)
    assert top.corner_radius == 16.0
    assert top.style == 0
    assert top.wants_layer is True
    assert top.layer().corner_radius == 16.0
    assert top.layer().masks_to_bounds is True
    assert window.host.subviews.index(top) < window.host.subviews.index(
        window.old_content
    )
    assert window.isOpaque() is False
    assert window.backgroundColor() == "clear"
    assert window.shadow is True

    # A dock clips the layer to rounded inner corners only; NSGlassEffectView's
    # uniform view radius must be zero so it cannot round the screen-side corners.
    assert (
        glass.apply_glass(
            widget,
            enabled=True,
            radius=16.0,
            rounded_corners=("top-right", "bottom-right"),
        )
        is True
    )
    assert top.corner_radius == 0.0
    assert top.layer().corner_radius == 16.0
    assert top.layer().masked_corners == 10

    # A screen-edge side overhangs the window by radius + 2 so the glass rim
    # and rounded corners sit outside while the free edges stay put.
    assert (
        glass.apply_glass(
            widget,
            enabled=True,
            radius=16.0,
            rounded_corners=("top-right", "bottom-right"),
            flush_sides=("left",),
        )
        is True
    )
    assert top.frame() == (-18.0, 0.0, 658.0, 400.0)
    assert top.layer().masked_corners == 10
    assert (
        glass.apply_glass(
            widget,
            enabled=True,
            radius=16.0,
            rounded_corners=("top-left", "bottom-left"),
            flush_sides=("right",),
        )
        is True
    )
    assert top.frame() == (0.0, 0.0, 658.0, 400.0)
    assert (
        glass.apply_glass(
            widget,
            enabled=True,
            radius=16.0,
            rounded_corners=("bottom-left", "bottom-right"),
            flush_sides=("top",),
        )
        is True
    )
    assert top.frame() == (0.0, 0.0, 640.0, 418.0)
    assert (
        glass.apply_glass(
            widget,
            enabled=True,
            radius=16.0,
            rounded_corners=("top-left", "top-right"),
            flush_sides=("bottom",),
        )
        is True
    )
    assert top.frame() == (0.0, -18.0, 640.0, 418.0)

    # Refresh updates radius in place; all-rounded corners use the view shape.
    assert glass.apply_glass(widget, enabled=True, radius=20.0) is True
    assert window.content is window.old_content
    assert top.corner_radius == 20.0
    assert top.layer().corner_radius == 20.0
    assert top.layer().masked_corners == 15
    assert window.host.subviews.count(top) == 1

    # Disabling removes the glass sibling and restores the window background.
    assert glass.apply_glass(widget, enabled=False) is False
    assert window.content is window.old_content
    assert top not in window.host.subviews
    assert window.isOpaque() is True
    assert window.bg == "original"
    assert not hasattr(widget, "_alttabber_glass_state")


def test_glass_frame_flush_sides_and_flipped_host() -> None:
    from alttabber.platform.macos import glass

    base = (10.0, 20.0, 300.0, 200.0)
    assert glass._glass_frame(base, 10.0, None, False) == base
    assert glass._glass_frame(base, 10.0, ("left",), False) == (
        -2.0,
        20.0,
        312.0,
        200.0,
    )
    assert glass._glass_frame(base, 10.0, ("right",), False) == (
        10.0,
        20.0,
        312.0,
        200.0,
    )
    assert glass._glass_frame(base, 10.0, ("top",), False) == (
        10.0,
        20.0,
        300.0,
        212.0,
    )
    assert glass._glass_frame(base, 10.0, ("bottom",), False) == (
        10.0,
        8.0,
        300.0,
        212.0,
    )
    # Flipped hosts measure y downward: top extends upward, bottom downward.
    assert glass._glass_frame(base, 10.0, ("top",), True) == (
        10.0,
        8.0,
        300.0,
        212.0,
    )
    assert glass._glass_frame(base, 10.0, ("bottom",), True) == (
        10.0,
        20.0,
        300.0,
        212.0,
    )


def test_apply_glass_moves_to_replacement_window(monkeypatch) -> None:
    import types

    from alttabber.platform.macos import glass

    class FakeView:
        def __init__(self, frame=(0.0, 0.0, 640.0, 400.0)) -> None:
            self._frame = frame
            self._superview = None
            self.subviews: list = []

        def frame(self):
            return self._frame

        def bounds(self):
            _x, _y, w, h = self._frame
            return (0.0, 0.0, w, h)

        def setFrame_(self, value) -> None:
            self._frame = value

        def setAutoresizingMask_(self, value) -> None:
            self.autoresizing = value

        def superview(self):
            return self._superview

        def addSubview_positioned_relativeTo_(self, view, _position, relative) -> None:
            index = self.subviews.index(relative)
            if _position < 0:
                self.subviews.insert(index, view)
            else:
                self.subviews.insert(index + 1, view)
            view._superview = self

        def removeFromSuperview(self) -> None:
            if self._superview is not None:
                try:
                    self._superview.subviews.remove(self)
                except ValueError:
                    pass
                self._superview = None

    class FakeGlassView(FakeView):
        def setCornerRadius_(self, value) -> None:
            self.corner_radius = value

        def setStyle_(self, value) -> None:
            self.style = value

    class FakeWindow:
        def __init__(self) -> None:
            self.host = FakeView()
            self.content = FakeView()
            self.content._superview = self.host
            self.host.subviews.append(self.content)
            self.opaque = True
            self.bg = "original"

        def contentView(self):
            return self.content

        def isOpaque(self) -> bool:
            return self.opaque

        def setOpaque_(self, value) -> None:
            self.opaque = bool(value)

        def backgroundColor(self):
            return self.bg

        def setBackgroundColor_(self, value) -> None:
            self.bg = value

        def setHasShadow_(self, value) -> None:
            self.shadow = bool(value)

        def invalidateShadow(self) -> None:
            pass

    class FakeAllocator:
        def initWithFrame_(self, frame):
            return FakeGlassView(frame)

    class FakeColor:
        @staticmethod
        def clearColor():
            return "clear"

    class FakeWorkspace:
        @staticmethod
        def accessibilityDisplayShouldReduceTransparency() -> bool:
            return False

    class FakeWorkspaceClass:
        @staticmethod
        def sharedWorkspace():
            return FakeWorkspace()

    appkit = types.ModuleType("AppKit")
    appkit.NSView = type("NSView", (), {})
    appkit.NSGlassEffectView = type(
        "NSGlassEffectView",
        (),
        {"alloc": staticmethod(lambda: FakeAllocator())},
    )
    appkit.NSVisualEffectView = type("NSVisualEffectView", (), {})
    appkit.NSColor = FakeColor
    appkit.NSWorkspace = FakeWorkspaceClass
    appkit.NSViewWidthSizable = 2
    appkit.NSViewHeightSizable = 16
    appkit.NSGlassEffectViewStyleRegular = 0
    monkeypatch.setitem(sys.modules, "AppKit", appkit)
    monkeypatch.setattr(glass.sys, "platform", "darwin")

    old_window = FakeWindow()
    widget = types.SimpleNamespace()
    monkeypatch.setattr(glass, "_ns_window", lambda _widget: old_window)
    assert glass.apply_glass(widget, enabled=True, radius=16.0) is True
    old_glass = widget._alttabber_glass_state["container"]
    assert old_glass in old_window.host.subviews

    # Qt recreated the native NSWindow; install glass on the new one and
    # remove the stale effect from the previous window's frame view.
    new_window = FakeWindow()
    monkeypatch.setattr(glass, "_ns_window", lambda _widget: new_window)
    assert glass.apply_glass(widget, enabled=True, radius=16.0) is True
    new_glass = widget._alttabber_glass_state["container"]
    assert old_glass not in old_window.host.subviews
    assert new_window.contentView() is new_window.content
    assert new_glass in new_window.host.subviews
    assert new_window.host.subviews.index(new_glass) < new_window.host.subviews.index(
        new_window.content
    )


def test_switcher_glass_uses_one_unified_surface(qapp) -> None:
    from alttabber.core.switcher import SwitcherOverlay

    overlay = SwitcherOverlay()
    try:
        base = OverlayPalette()
        overlay.set_overlay_palette(glass_overlay_palette(base), solid=base)
        overlay.set_glass_enabled(True)
        assert "SwitcherOverlay{background:rgba(24,24,27,20);" in overlay.styleSheet()
        assert "background:transparent" in overlay._container.styleSheet()
        assert "background:transparent" in overlay._preview_label.styleSheet()
        overlay.set_glass_enabled(False)
        assert "SwitcherOverlay{background:rgba(24,24,27,242);" in overlay.styleSheet()
        assert "background:transparent" in overlay._container.styleSheet()
        assert "background:transparent" in overlay._preview_label.styleSheet()
    finally:
        overlay.deleteLater()


def test_switcher_glass_tint_is_actually_painted(qapp) -> None:
    from PySide6.QtGui import QImage

    from alttabber.core.switcher import SwitcherOverlay

    overlay = SwitcherOverlay()
    try:
        base = OverlayPalette()
        overlay.set_overlay_palette(glass_overlay_palette(base), solid=base)
        overlay.set_glass_enabled(True)
        overlay.resize(300, 200)
        image = QImage(300, 200, QImage.Format_ARGB32_Premultiplied)
        image.fill(0)
        overlay.render(image)
        assert image.pixelColor(150, 4).alpha() == 20
        assert image.pixelColor(0, 0).alpha() == 0  # rounded corner
    finally:
        overlay.deleteLater()


def test_close_button_only_on_selected_or_hovered_tile(qapp) -> None:
    from alttabber.core.switcher import _ItemWidget

    tile = _ItemWidget(None, "Notes", closable=True)
    try:
        assert tile._close_btn.isHidden()
        tile.set_selected(True)
        assert not tile._close_btn.isHidden()
        tile.set_selected(False)
        assert tile._close_btn.isHidden()
    finally:
        tile.deleteLater()


def test_ui_glass_material_falls_back_to_solid_on_linux(monkeypatch, qapp) -> None:
    from alttabber.core.dmenu import PickerWindow
    from alttabber.core.palette import PaletteWindow

    monkeypatch.setattr(theme.sys, "platform", "linux")
    cfg = Config()
    cfg.theme.source = "none"
    cfg.theme.material = "glass"
    picker = PickerWindow(cfg, ["one", "two"])
    palette = PaletteWindow(cfg)
    try:
        assert picker._glass_requested is False
        assert palette._glass_requested is False
        assert "rgba(24,24,27,242)" in picker.styleSheet()
        assert "rgba(24,24,27,242)" in palette.styleSheet()
    finally:
        picker.deleteLater()
        palette.deleteLater()


def test_settings_has_theme_controls_for_platform(qapp) -> None:
    from alttabber.core.settings import SettingsDialog

    dlg = SettingsDialog(Config())
    try:
        if sys.platform.startswith("linux"):
            assert dlg._palette_source is not None
            assert {
                dlg._palette_source.itemData(i)
                for i in range(dlg._palette_source.count())
            } == {"auto", "hyprland", "none"}
        if sys.platform == "darwin":
            assert dlg._glass_surfaces is not None
    finally:
        dlg.deleteLater()


def test_appearance_switch_overrides_system_and_round_trips(
    tmp_path, monkeypatch
) -> None:
    monkeypatch.setattr(theme.sys, "platform", "darwin")
    monkeypatch.setattr(theme, "_hyprland_accent", lambda: None)
    path = tmp_path / "config.toml"
    cfg = Config()
    cfg.theme.source = "none"
    assert cfg.theme.appearance == "system"
    for system_light in (True, False):
        monkeypatch.setattr(theme, "_system_prefers_light", lambda: system_light)
        for value, expected in (
            ("light", theme.LIGHT_OVERLAY_PALETTE),
            ("dark", OverlayPalette()),
            ("system", theme.LIGHT_OVERLAY_PALETTE if system_light else OverlayPalette()),
        ):
            cfg.theme.appearance = value
            save_config(cfg, path)
            reloaded = load_config(path)
            assert reloaded.theme.appearance == value
            assert resolve_overlay_palette(reloaded).palette == expected

    path.write_text('schema_version = 1\n[theme]\nappearance = "purple"\n')
    assert load_config(path).theme.appearance == "system"


def test_hyprland_accent_respects_light_appearance(monkeypatch) -> None:
    monkeypatch.setattr(theme, "_hyprland_accent", lambda: "#ff0000")
    cfg = Config()
    cfg.theme.source = "hyprland"
    cfg.theme.appearance = "light"
    result = resolve_overlay_palette(cfg)
    assert result.source == "hyprland"
    assert result.palette.accent == "#ff0000"
    assert result.palette.text == theme.LIGHT_OVERLAY_PALETTE.text


def test_settings_saves_appearance(qapp, monkeypatch) -> None:
    from alttabber.core import settings

    cfg = Config()
    cfg.theme.appearance = "dark"
    saved = []
    monkeypatch.setattr(settings, "save_config", saved.append)
    dlg = settings.SettingsDialog(cfg)
    try:
        assert dlg._appearance.value() == "dark"
        next(
            b for b, v in dlg._appearance._button_values.items() if v == "light"
        ).click()
        dlg._launch_at_login.setChecked(dlg._launch_at_login_init)
        dlg._on_save()
        assert saved[0].theme.appearance == "light"
    finally:
        dlg.deleteLater()

def test_masked_corner_bits_map_each_dock_side(monkeypatch) -> None:
    from alttabber.platform.macos import glass

    # AppKit layers are y-up; top corners are the MaxY bits.
    assert glass._masked_corner_bits(("top-right", "bottom-right"), False) == 10
    assert glass._masked_corner_bits(("top-left", "bottom-left"), False) == 5
    assert glass._masked_corner_bits(("bottom-right", "bottom-left"), False) == 3
    assert glass._masked_corner_bits(("top-left", "top-right"), False) == 12
    assert glass._masked_corner_bits(None, False) == 15
    # Flipped layers put MinY at the visual top.
    assert glass._masked_corner_bits(("top-right", "bottom-right"), True) == 10
    assert glass._masked_corner_bits(("top-left", "top-right"), True) == 3


def test_set_corner_radius_sets_masked_corners() -> None:
    from alttabber.platform.macos import glass

    class Layer:
        def __init__(self) -> None:
            self.radius = None
            self.masks = None
            self.masked = None

        def setCornerRadius_(self, value) -> None:
            self.radius = value

        def setMasksToBounds_(self, value) -> None:
            self.masks = value

        def isGeometryFlipped(self) -> bool:
            return False

        def setMaskedCorners_(self, value) -> None:
            self.masked = value

    class View:
        def __init__(self) -> None:
            self._layer = Layer()

        def setWantsLayer_(self, value) -> None:
            pass

        def layer(self):
            return self._layer

    view = View()
    glass._set_corner_radius(view, 22.0, ("top-right", "bottom-right"))
    assert view._layer.radius == 22.0
    assert view._layer.masks is True
    assert view._layer.masked == 10

    # Re-applying with all corners resets the mask back to all four.
    glass._set_corner_radius(view, 22.0, None)
    assert view._layer.masked == 15
