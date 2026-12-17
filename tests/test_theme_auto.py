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
    assert glass.background == "rgba(16,16,16,107)"
    assert glass.panel == "rgba(20,20,20,87)"
    assert glass.field_bg == "rgba(255,255,255,61)"
    assert glass.field_border == "rgba(255,255,255,107)"
    assert glass.hover == "rgba(255,255,255,56)"
    assert glass.separator == "rgba(255,255,255,71)"
    assert glass.text == base.text
    assert glass.muted == base.muted
    assert glass.accent == base.accent
    assert glass.accent_text == base.accent_text


def test_glass_enabled_only_on_macos_when_available(monkeypatch) -> None:
    import alttabber.platform.macos.glass as glass

    cfg = Config()
    cfg.theme.material = "glass"
    assert glass_enabled_for(cfg) is False
    monkeypatch.setattr(theme.sys, "platform", "darwin")
    monkeypatch.setattr(glass, "should_enable", lambda material: material == "glass")
    assert glass_enabled_for(cfg) is True
    monkeypatch.setattr(glass, "should_enable", lambda material: False)
    assert glass_enabled_for(cfg) is False
    cfg.theme.material = "solid"
    assert glass_enabled_for(cfg) is False


def test_glass_module_is_safe_noop_outside_macos() -> None:
    from alttabber.platform.macos import glass

    assert glass.glass_available() is False
    if sys.platform != "darwin":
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
            self.superview = None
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
            view.superview = self

        def removeFromSuperview(self) -> None:
            if self.superview is not None:
                try:
                    self.superview.subviews.remove(self)
                except ValueError:
                    pass
                self.superview = None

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
    appkit.NSVisualEffectMaterialHUDWindow = 13
    appkit.NSVisualEffectBlendingModeBehindWindow = 0
    appkit.NSVisualEffectStateActive = 0
    monkeypatch.setitem(sys.modules, "AppKit", appkit)

    class FakeWindow:
        def __init__(self) -> None:
            self.old_content = FakeView()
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
    container = window.content
    assert container is not window.old_content
    assert window.old_content in container.subviews
    effect = container.subviews[0]
    assert effect.material == 13
    assert effect.blending == 0
    assert effect.state == 0
    assert container.layer_obj.corner_radius == 14.0
    assert container.layer_obj.masks_to_bounds is True
    assert window.isOpaque() is False
    assert window.backgroundColor() == "clear"
    assert container.subviews.index(effect) < container.subviews.index(
        window.old_content
    )

    # Second call refreshes in place.
    assert glass.apply_glass(widget, enabled=True, radius=18.0) is True
    assert window.content is container
    assert container.layer_obj.corner_radius == 18.0

    # Reduce Transparency forces fallback and restores the original content.
    workspace.reduce = True
    assert glass.apply_glass(widget, enabled=True, radius=18.0) is False
    assert window.content is window.old_content
    assert window.isOpaque() is True
    assert window.bg == "original"
    assert not hasattr(widget, "_alttabber_glass_state")


def test_ui_glass_material_falls_back_to_solid_on_linux(qapp) -> None:
    from alttabber.core.dmenu import PickerWindow
    from alttabber.core.palette import PaletteWindow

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
