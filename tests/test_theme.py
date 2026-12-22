"""Overlay palette file tests (Quickshell/matugen-style colors)."""

from __future__ import annotations

from pathlib import Path

import pytest

from alttabber.core.config import Config
from alttabber.core.theme import (
    OverlayPalette,
    load_overlay_palette,
    overlay_palette_from_config,
)


def test_toml_palette_accepts_shell_alias_names(tmp_path: Path) -> None:
    path = tmp_path / "palette.toml"
    path.write_text(
        'surface = "#101c23"\n'
        'on_surface = "#e6dccb"\n'
        'on_surface_variant = "#8b99a5"\n'
        'primary = "#6fd0b8"\n'
        'on_primary = "#070b0f"\n',
        encoding="utf-8",
    )
    pal = load_overlay_palette(path)
    assert pal.panel == "#101c23"
    assert pal.text == "#e6dccb"
    assert pal.muted == "#8b99a5"
    assert pal.accent == "#6fd0b8"
    assert pal.accent_text == "#070b0f"


def test_json_palette_accepts_nested_overlay_table(tmp_path: Path) -> None:
    path = tmp_path / "palette.json"
    path.write_text(
        '{"overlay": {"background": "#070b0f", "text": "#ffffff"}}',
        encoding="utf-8",
    )
    pal = load_overlay_palette(path)
    assert pal.background == "#070b0f"
    assert pal.text == "#ffffff"
    assert pal.panel == OverlayPalette().panel


def test_config_falls_back_to_defaults_on_bad_palette_file(tmp_path: Path, capsys) -> None:
    cfg = Config()
    cfg.theme.palette_file = str(tmp_path / "missing.toml")
    pal = overlay_palette_from_config(cfg)
    assert pal == OverlayPalette()
    assert "could not load theme palette" in capsys.readouterr().err


def test_invalid_palette_file_raises(tmp_path: Path) -> None:
    path = tmp_path / "bad.toml"
    path.write_text("not = [valid", encoding="utf-8")
    with pytest.raises(Exception):
        load_overlay_palette(path)


def test_palette_window_uses_configured_palette_file(tmp_path: Path, qapp) -> None:
    from alttabber.core.palette import PaletteWindow

    path = tmp_path / "palette.toml"
    path.write_text('background = "#123456"\ntext = "#abcdef"\n', encoding="utf-8")
    cfg = Config()
    cfg.theme.material = "solid"
    cfg.theme.palette_file = str(path)
    palette = PaletteWindow(cfg)
    try:
        assert palette._overlay.background == "#123456"
        assert "#123456" in palette.styleSheet()
        assert "#abcdef" in palette._field.styleSheet()
    finally:
        palette.deleteLater()
