"""The palette's overview grid must show every window without overflowing."""

import pytest
from PySide6.QtGui import QPixmap

from alttabber.core import palette as palette_mod
from alttabber.core.config import Config
from alttabber.core.switcher import _WindowEntry


@pytest.mark.parametrize("ui_size", ["small", "medium", "large"])
@pytest.mark.parametrize("size", [(900, 560), (1344, 773), (1632, 950)])
def test_overview_grid_fits_below_results(qapp, monkeypatch, ui_size, size) -> None:
    cfg = Config()
    cfg.ui_size = ui_size
    win = palette_mod.PaletteWindow(cfg)
    monkeypatch.setattr(win, "_apply_glass_surface", lambda: None)
    preview = QPixmap(640, 400)
    preview.fill()
    try:
        for i in range(8):
            win._list.addItem(f"result {i}")
        win.setFixedSize(*size)
        overview = win._overview
        overview.show()
        win.show()
        # Up then down again: a big grid must not hold the overview open.
        for n in (1, 4, 6, 12, 20, 30, 45, 12):
            # Every third window has no preview (yet).
            overview.set_entries(
                [_WindowEntry(i + 1, f"w{i}", "app", None, None) for i in range(n)],
                {i + 1: preview for i in range(n) if i % 3},
            )
            qapp.processEvents()
            grid = overview._container
            assert grid.count() == n
            assert grid.width() <= overview.width(), n
            assert grid.height() <= overview.height(), n
            assert len({grid.tile(i).size().toTuple() for i in range(n)}) == 1
            assert overview.y() >= win._list.geometry().bottom()
            assert win._list.height() == min(
                win._list.maximumHeight(), win._list.sizeHint().height()
            )
            assert overview.mapTo(win, overview.rect().bottomLeft()).y() < size[1] - 15
    finally:
        win.hide()
        win.deleteLater()


def test_few_windows_get_full_size_tiles() -> None:
    assert palette_mod._compute_tile_size(4, 1300, 500) == (220, 138, 1.0)


def test_tiles_keep_aspect_ratio_when_shrunk() -> None:
    pw, ph, _ = palette_mod._compute_tile_size(30, 1300, 500)
    assert pw < 220
    assert pw / ph == pytest.approx(220 / 138, rel=0.05)


def test_grid_tiles_recolor_when_palette_changes(qapp) -> None:
    from alttabber.core.theme import LIGHT_OVERLAY_PALETTE

    grid = palette_mod._OverviewGrid()
    try:
        grid.resize(800, 400)
        entries = [_WindowEntry(1, "w", "app", None, None)]
        grid.set_entries(entries)
        grid.set_overlay_palette(LIGHT_OVERLAY_PALETTE)
        grid.set_entries(entries)
        assert grid._container.tile(0)._overlay == LIGHT_OVERLAY_PALETTE
    finally:
        grid.deleteLater()


@pytest.mark.parametrize("ui_size, scale", [("small", 1.0), ("large", 1.4)])
def test_palette_is_a_compact_centered_panel(
    qapp, monkeypatch, ui_size, scale
) -> None:
    from types import SimpleNamespace

    from PySide6.QtCore import QRect

    cfg = Config()
    cfg.ui_size = ui_size
    win = palette_mod.PaletteWindow(cfg)
    monkeypatch.setattr(win, "_apply_glass_surface", lambda: None)
    monkeypatch.setattr(win, "_start_preview_capture", lambda: None)
    monkeypatch.setattr(win, "_refresh", lambda text: None)
    try:
        for area in (QRect(0, 0, 2560, 1400), QRect(0, 0, 800, 500)):
            screen = SimpleNamespace(availableGeometry=lambda: area)
            monkeypatch.setattr(palette_mod, "target_screen", lambda *a: screen)
            win.show_palette()
            assert win.width() == min(round(900 * scale), area.width() - 96)
            assert win.height() == min(round(560 * scale), area.height() - 96)
            win.hide()
    finally:
        win.hide()
        win.deleteLater()
