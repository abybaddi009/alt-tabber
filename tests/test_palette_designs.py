"""Coverage for the Palette settings tab, modal styles and dock design."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from PySide6.QtCore import QEvent, QObject, QPoint, QPointF, QRect, Qt, Signal
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest
from alttabber.backends.base import AppInfo, AppProvider, WindowInfo, WindowProvider
from alttabber.core import palette as palette_mod
from alttabber.core import settings
from alttabber.core.config import Config, load_config, save_config
from alttabber.core.palette import PaletteWindow
from alttabber.core.palette_views import dock_metrics


class _FakeScreen:
    def __init__(self, rect: QRect) -> None:
        self._rect = rect

    def availableGeometry(self) -> QRect:
        return self._rect


class _FakeWindowProvider(WindowProvider):
    def __init__(self, windows: list[WindowInfo]) -> None:
        self.windows = list(windows)
        self.activated: list[int] = []
        self.closed: list[int] = []

    def list_windows(self) -> list[WindowInfo]:
        return list(self.windows)

    def activate_window(self, window_id: int) -> bool:
        self.activated.append(window_id)
        return True

    def activate_app(self, bundle_id: str) -> bool:
        return True

    def close_window(self, window_id: int) -> bool:
        self.closed.append(window_id)
        self.windows = [w for w in self.windows if w.window_id != window_id]
        return True


class _FakeAppProvider(AppProvider):
    def __init__(self, apps: list[AppInfo]) -> None:
        self.apps = list(apps)
        self.launched: list[str] = []

    def list_apps(self) -> list[AppInfo]:
        return list(self.apps)

    def launch(self, bundle_path: str) -> bool:
        self.launched.append(bundle_path)
        return True


class _RecordingCache(QObject):
    changed = Signal(int)

    def __init__(self) -> None:
        super().__init__()
        self.retained: list[set[int]] = []
        self.discarded: list[int] = []

    def snapshot(self) -> dict:
        return {}

    def retain(self, live: set[int]) -> list[int]:
        self.retained.append(set(live))
        return []

    def discard(self, window_id: int) -> None:
        self.discarded.append(int(window_id))


class _RecordingPreviewService:
    def __init__(self) -> None:
        self.cache = _RecordingCache()
        self.requests: list[tuple[list[int], int | None]] = []

    def sync_windows(self, window_ids) -> list[int]:
        return self.cache.retain(set(int(w) for w in window_ids))

    def discard_window(self, window_id: int) -> None:
        self.cache.discard(window_id)

    def request_foreground(self, provider, window_ids, *, selected_id=None) -> bool:
        self.requests.append((list(window_ids), selected_id))
        return True


def _windows(n: int, *, title: str = "Window") -> list[WindowInfo]:
    return [
        WindowInfo(
            app_name=f"App{i % 4}",
            window_title=f"{title} {i}: a long descriptive window title",
            window_id=100 + i,
            bundle_id=f"win.app.{i % 4}",
        )
        for i in range(n)
    ]


def _apps(n: int = 2) -> list[AppInfo]:
    return [
        AppInfo(
            name=f"Application {i}",
            bundle_path=f"/Applications/Application{i}.app",
            bundle_id=f"unopened.app.{i}",
        )
        for i in range(n)
    ]


def _config(**palette_values) -> Config:
    cfg = Config()
    cfg.theme.source = "none"
    cfg.theme.material = "solid"
    for key, value in palette_values.items():
        setattr(cfg.palette, key, value)
    return cfg


def _show(
    qapp,
    monkeypatch,
    cfg: Config,
    *,
    windows: list[WindowInfo] | None = None,
    apps: list[AppInfo] | None = None,
    query: str = "",
    mode: str = "all",
    rect: QRect | None = None,
    preview_service=None,
    reduce_motion: bool = True,
) -> tuple[PaletteWindow, _FakeWindowProvider, _FakeAppProvider]:
    screen = _FakeScreen(rect or QRect(0, 0, 1600, 1000))
    monkeypatch.setattr(palette_mod, "target_screen", lambda *a, **k: screen)
    monkeypatch.setattr(palette_mod, "reduce_motion", lambda: reduce_motion)
    if preview_service is None:
        preview_service = _RecordingPreviewService()
    pal = PaletteWindow(cfg, preview_service=preview_service)
    wp = _FakeWindowProvider(windows or [])
    ap = _FakeAppProvider(apps or [])
    pal.set_providers(wp, ap)
    pal.activate_window.connect(wp.activate_window)
    pal.activate_app.connect(wp.activate_app)
    pal.launch_app.connect(ap.launch)
    pal.show_palette(query, mode=mode)
    qapp.processEvents()
    return pal, wp, ap


def _dispose(qapp, pal: PaletteWindow) -> None:
    pal.hide()
    qapp.removeEventFilter(pal)
    pal.deleteLater()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


# ---------------------------------------------------------------------------
# Config: old files and round-trips
# ---------------------------------------------------------------------------


def test_old_config_with_thumbnails_off_loads_as_small(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[palette]\n'
        "max_results = 7\n"
        "windows_first = false\n"
        "overview_enabled = false\n"
        "overview_columns = 5\n"
    )
    cfg = load_config(path)
    assert cfg.palette.max_results == 7
    assert cfg.palette.windows_first is False
    assert cfg.palette.design == "modal"
    assert cfg.palette.style == "small"
    assert cfg.palette.panel_size == "standard"
    assert cfg.palette.position == "center"
    assert cfg.palette.dock_side == "right"
    assert cfg.palette.icon_size == "medium"
    assert cfg.palette.remember_search is False
    assert not hasattr(cfg.palette, "overview_enabled")
    assert not hasattr(cfg.palette, "overview_columns")


def test_old_config_with_thumbnails_on_loads_as_thumbnails(tmp_path) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        "[palette]\noverview_enabled = true\noverview_columns = 6\nmax_results = 12\n"
    )
    cfg = load_config(path)
    assert cfg.palette.style == "thumbnails"
    assert cfg.palette.max_results == 12


def test_new_palette_settings_save_and_reload(tmp_path) -> None:
    path = tmp_path / "config.toml"
    cfg = _config(
        design="dock",
        style="small",
        panel_size="large",
        position="upper",
        dock_side="left",
        icon_size="large",
        max_results=37,
        windows_first=False,
        remember_search=True,
    )
    save_config(cfg, path)
    loaded = load_config(path)
    assert loaded.palette.design == "dock"
    assert loaded.palette.style == "small"
    assert loaded.palette.panel_size == "large"
    assert loaded.palette.position == "upper"
    assert loaded.palette.dock_side == "left"
    assert loaded.palette.icon_size == "large"
    assert loaded.palette.max_results == 37
    assert loaded.palette.windows_first is False
    assert loaded.palette.remember_search is True


# ---------------------------------------------------------------------------
# Settings dialog
# ---------------------------------------------------------------------------


def test_settings_sidebar_has_palette_after_switcher(qapp) -> None:
    dlg = settings.SettingsDialog(_config())
    try:
        titles = [dlg._sidebar.item(i).text() for i in range(dlg._sidebar.count())]
        assert titles.index("Palette") == titles.index("Switcher") + 1
        palette_page = dlg._stack.widget(2)
        general_page = dlg._stack.widget(0)
        for control in (
            dlg._palette_design,
            dlg._palette_style,
            dlg._palette_panel_size,
            dlg._palette_position,
            dlg._palette_side,
            dlg._palette_icon_size,
            dlg._max_results,
            dlg._palette_result_order,
            dlg._palette_remember,
        ):
            assert palette_page.isAncestorOf(control)
            assert not general_page.isAncestorOf(control)
    finally:
        dlg.deleteLater()


def test_settings_palette_rows_follow_design(qapp) -> None:
    for design in ("modal", "dock"):
        dlg = settings.SettingsDialog(_config(design=design))
        try:
            assert dlg._palette_design.value() == design
            modal_hidden = design == "dock"
            for row in dlg._palette_modal_rows:
                assert row.isHidden() is modal_hidden
            for row in dlg._palette_dock_rows:
                assert row.isHidden() is (not modal_hidden)
            # Always-visible settings are not part of either conditional list.
            for always in (dlg._palette_design, dlg._max_results, dlg._palette_result_order, dlg._palette_remember):
                assert not always.isHidden()
        finally:
            dlg.deleteLater()

    dlg = settings.SettingsDialog(_config(design="modal"))
    try:
        dock_btn = next(
            b for b, v in dlg._palette_design._button_values.items() if v == "dock"
        )
        dock_btn.click()
        assert all(r.isHidden() for r in dlg._palette_modal_rows)
        assert all(not r.isHidden() for r in dlg._palette_dock_rows)
        modal_btn = next(
            b for b, v in dlg._palette_design._button_values.items() if v == "modal"
        )
        modal_btn.click()
        assert all(not r.isHidden() for r in dlg._palette_modal_rows)
        assert all(r.isHidden() for r in dlg._palette_dock_rows)
    finally:
        dlg.deleteLater()


def test_settings_saves_every_palette_setting(qapp, monkeypatch) -> None:
    cfg = _config()
    saved = []
    monkeypatch.setattr(settings, "save_config", saved.append)
    dlg = settings.SettingsDialog(cfg)
    try:
        def click(control, value: str) -> None:
            next(
                b for b, v in control._button_values.items() if v == value
            ).click()

        click(dlg._palette_style, "small")
        click(dlg._palette_panel_size, "large")
        click(dlg._palette_position, "upper")
        click(dlg._palette_design, "dock")
        click(dlg._palette_side, "left")
        click(dlg._palette_icon_size, "large")
        click(dlg._palette_result_order, "best_match")
        click(dlg._palette_remember, "on")
        dlg._max_results.setValue(37)
        dlg._on_save()
        saved_cfg = saved[0]
        assert saved_cfg.palette.design == "dock"
        assert saved_cfg.palette.style == "small"
        assert saved_cfg.palette.panel_size == "large"
        assert saved_cfg.palette.position == "upper"
        assert saved_cfg.palette.dock_side == "left"
        assert saved_cfg.palette.icon_size == "large"
        assert saved_cfg.palette.max_results == 37
        assert saved_cfg.palette.windows_first is False
        assert saved_cfg.palette.remember_search is True
    finally:
        dlg.deleteLater()


# ---------------------------------------------------------------------------
# Modal styles
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "style,kind",
    [("thumbnails", "thumbnails"), ("icons", "icons"), ("small", "small")],
)
def test_modal_styles_include_windows_and_apps(
    qapp, monkeypatch, style: str, kind: str
) -> None:
    pal, _wp, _ap = _show(
        qapp,
        monkeypatch,
        _config(style=style, max_results=50),
        windows=_windows(3),
        apps=_apps(2),
    )
    try:
        assert pal._active_kind == kind
        assert pal._active_view is not None
        assert any(r.is_window for r in pal._results)
        assert any(not r.is_window for r in pal._results)
        if kind == "thumbnails":
            assert pal._list.count() == len(pal._results)
            assert pal._overview._container.count() == 3
        elif kind == "icons":
            assert len(pal._active_view._tiles) == len(pal._results)
        else:
            assert len(pal._active_view._rows) == len(pal._results)
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize("design,style,side", [
    ("modal", "thumbnails", "right"),
    ("modal", "icons", "right"),
    ("modal", "small", "right"),
    ("dock", "thumbnails", "left"),
    ("dock", "thumbnails", "right"),
    ("dock", "thumbnails", "top"),
    ("dock", "thumbnails", "bottom"),
])
def test_palette_handles_zero_windows_with_apps(
    qapp, monkeypatch, design: str, style: str, side: str
) -> None:
    cfg = _config(design=design, style=style, dock_side=side, max_results=12)
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, windows=[], apps=_apps(1))
    try:
        assert len(pal._results) == 1
        assert pal._results[0].is_window is False
        if pal._active_kind == "thumbnails":
            assert pal._list.count() == 1
            assert pal._overview._container.count() == 0
        elif pal._active_kind == "icons":
            assert len(pal._active_view._tiles) == 1
        elif pal._active_kind == "dock_horizontal":
            assert len(pal._active_view._tiles) == 1
        else:
            assert len(pal._active_view._rows) == 1
    finally:
        _dispose(qapp, pal)


def test_modal_panel_size_and_position(qapp, monkeypatch) -> None:
    screen = QRect(100, 40, 1600, 1000)
    for panel_size, expected_scale in (("compact", 0.85), ("standard", 1.0), ("large", 1.16)):
        for position in ("center", "upper"):
            pal, _wp, _ap = _show(
                qapp,
                monkeypatch,
                _config(panel_size=panel_size, position=position),
                rect=screen,
            )
            try:
                w = round(900 * expected_scale)
                h = round(560 * expected_scale)
                assert pal.width() == w
                assert pal.height() == h
                assert pal.x() == screen.center().x() - w // 2
                if position == "upper":
                    expected_y = max(
                        screen.top(),
                        min(
                            screen.top() + screen.height() - h,
                            screen.top() + max(0, screen.height() // 3 - h // 2),
                        ),
                    )
                else:
                    expected_y = screen.center().y() - h // 2
                assert pal.y() == expected_y
                if position == "upper":
                    assert pal.windowTitle() == "Alt-Tabber Palette Upper"
                else:
                    assert pal.windowTitle() == "Alt-Tabber Palette"
            finally:
                _dispose(qapp, pal)


# ---------------------------------------------------------------------------
# Dock placement and sizing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["left", "right", "top", "bottom"])
def test_dock_placement_on_all_sides(qapp, monkeypatch, side: str) -> None:
    area = QRect(100, 40, 1400, 900)
    cfg = _config(design="dock", dock_side=side, icon_size="medium")
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, rect=area)
    try:
        assert pal.windowTitle() == f"Alt-Tabber Dock {side.capitalize()}"
        metrics = dock_metrics("medium", 1.0)
        sheet = pal.styleSheet()
        assert "border:none" in sheet
        square = palette_mod._DOCK_SCREEN_CORNERS[side]
        for corner, radius in pal._corner_radii().items():
            expected = 0 if corner in square else palette_mod.DOCK_RADIUS
            assert radius == expected
            assert f"border-{corner}-radius:{expected}px" in sheet
        if side in ("left", "right"):
            assert pal.width() == min(metrics.vertical_width, area.width())
            assert pal.height() < area.height()
            assert pal.x() == (
                area.x() if side == "left" else area.x() + area.width() - pal.width()
            )
            assert pal.y() == area.y() + (area.height() - pal.height()) // 2
            assert pal._dock_start.x() == (
                area.x() - pal.width() if side == "left" else area.x() + area.width()
            )
        else:
            assert pal.width() < area.width()
            assert pal.height() == min(metrics.horizontal_height, area.height())
            assert pal.x() == area.x() + (area.width() - pal.width()) // 2
            assert pal.y() == (
                area.y() if side == "top" else area.y() + area.height() - pal.height()
            )
            assert pal._dock_start.y() == (
                area.y() - pal.height() if side == "top" else area.y() + area.height()
            )
        assert pal._dock_target == pal.pos()
        assert pal._dock_title.isHidden() is (side in ("left", "right"))
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize("side", ["left", "right", "top", "bottom"])
def test_dock_renders_square_screen_edge_and_rounded_inner_corners(
    qapp, monkeypatch, side: str
) -> None:
    area = QRect(0, 0, 1400, 900)
    cfg = _config(design="dock", dock_side=side, icon_size="medium")
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, rect=area)
    try:
        image = pal.grab().toImage()
        w, h = image.width(), image.height()
        corners = {
            "top-left": (0, 0),
            "top-right": (w - 1, 0),
            "bottom-left": (0, h - 1),
            "bottom-right": (w - 1, h - 1),
        }
        square = palette_mod._DOCK_SCREEN_CORNERS[side]
        for corner, (x, y) in corners.items():
            alpha = image.pixelColor(x, y).alpha()
            if corner in square:
                assert alpha > 0, f"{side} {corner} should touch the screen edge"
            else:
                assert alpha == 0, f"{side} {corner} should stay rounded"
    finally:
        _dispose(qapp, pal)


def test_dock_passes_flush_side_to_glass(qapp, monkeypatch) -> None:
    from alttabber.platform.macos import glass as glass_mod

    calls = []
    monkeypatch.setattr(
        glass_mod, "apply_glass", lambda widget, **kwargs: calls.append(kwargs) or True
    )
    for side in ("top", "bottom", "left", "right"):
        cfg = _config(design="dock", dock_side=side)
        pal = PaletteWindow(cfg)
        try:
            pal._glass_requested = True
            pal._apply_glass_surface()
            assert calls[-1]["flush_sides"] == (side,)
            assert calls[-1]["rounded_corners"] == tuple(
                corner
                for corner in palette_mod._ALL_CORNERS
                if corner not in palette_mod._DOCK_SCREEN_CORNERS[side]
            )
        finally:
            pal.close()
    cfg = _config(design="modal")
    pal = PaletteWindow(cfg)
    try:
        pal._glass_requested = True
        pal._apply_glass_surface()
        assert calls[-1]["flush_sides"] == ()
    finally:
        pal.close()


def test_modal_keeps_all_four_corners_rounded(qapp, monkeypatch) -> None:
    cfg = _config(design="modal")
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, rect=QRect(0, 0, 1400, 900))
    try:
        assert pal._rounded_corners() == palette_mod._ALL_CORNERS
        assert all(
            radius == palette_mod.OVERLAY_RADIUS
            for radius in pal._corner_radii().values()
        )
        image = pal.grab().toImage()
        w, h = image.width(), image.height()
        for x, y in ((0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1)):
            assert image.pixelColor(x, y).alpha() == 0
    finally:
        _dispose(qapp, pal)


def test_dock_respects_available_geometry_offsets(qapp, monkeypatch) -> None:
    # Simulated macOS menu bar / Dock margins from the chosen screen.
    area = QRect(0, 25, 1440, 875)
    for side in ("top", "bottom", "left", "right"):
        pal, _wp, _ap = _show(
            qapp, monkeypatch, _config(design="dock", dock_side=side), rect=area
        )
        try:
            assert pal.y() >= area.top()
            assert pal.y() + pal.height() <= area.top() + area.height()
            assert pal.x() >= area.left()
            assert pal.x() + pal.width() <= area.left() + area.width()
            if side in ("left", "right"):
                assert pal.x() == (
                    area.left()
                    if side == "left"
                    else area.left() + area.width() - pal.width()
                )
            else:
                assert pal.y() == (
                    area.top()
                    if side == "top"
                    else area.top() + area.height() - pal.height()
                )
        finally:
            _dispose(qapp, pal)


def test_dock_slides_in_and_respects_reduce_motion(qapp, monkeypatch) -> None:
    cfg = _config(design="dock", dock_side="right")
    pal, _wp, _ap = _show(
        qapp, monkeypatch, cfg, rect=QRect(0, 0, 1400, 900), reduce_motion=False
    )
    try:
        assert pal._anim is not None
        assert pal._anim.duration() == 140
        assert pal._anim.endValue() == pal._dock_target
        assert pal._anim.startValue() == pal._dock_start
        # Typing works immediately, without waiting for the slide animation.
        QTest.keyClicks(pal._field, "ab")
        assert pal._field.text() == "ab"
        pal._anim.stop()
    finally:
        _dispose(qapp, pal)

    pal2, _wp2, _ap2 = _show(
        qapp, monkeypatch, cfg, rect=QRect(0, 0, 1400, 900), reduce_motion=True
    )
    try:
        assert pal2._anim is None
        assert pal2.pos() == pal2._dock_target
    finally:
        _dispose(qapp, pal2)


def test_dock_icon_size_changes_icon_text_and_thickness() -> None:
    small = dock_metrics("small", 1.0)
    medium = dock_metrics("medium", 1.0)
    large = dock_metrics("large", 1.0)
    for field in (
        "icon_px",
        "title_px",
        "subtitle_px",
        "row_h",
        "tile_w",
        "tile_h",
        "vertical_width",
        "search_h",
        "margin",
        "spacing",
        "horizontal_height",
    ):
        a, b, c = getattr(small, field), getattr(medium, field), getattr(large, field)
        assert a < b < c, field
    scaled = dock_metrics("medium", 1.2)
    assert scaled.icon_px > medium.icon_px
    assert scaled.title_px > medium.title_px
    assert scaled.vertical_width > medium.vertical_width
    assert scaled.horizontal_height > medium.horizontal_height


def test_dock_respects_ui_size(qapp, monkeypatch) -> None:
    sizes = {}
    for ui_size in ("small", "large"):
        cfg = _config(design="dock", dock_side="right", icon_size="medium")
        cfg.ui_size = ui_size
        pal, _wp, _ap = _show(qapp, monkeypatch, cfg)
        try:
            sizes[ui_size] = (
                pal.width(),
                pal._active_view._metrics.row_h,
                pal._scale,
            )
        finally:
            _dispose(qapp, pal)
    assert sizes["large"][0] > sizes["small"][0]
    assert sizes["large"][1] > sizes["small"][1]
    assert sizes["large"][2] > sizes["small"][2]


# ---------------------------------------------------------------------------
# Keyboard navigation and visibility
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("design,style,side", [
    ("modal", "thumbnails", "right"),
    ("modal", "icons", "right"),
    ("modal", "small", "right"),
    ("dock", "thumbnails", "right"),
    ("dock", "thumbnails", "left"),
    ("dock", "thumbnails", "top"),
    ("dock", "thumbnails", "bottom"),
])
def test_search_box_left_right_keeps_text_cursor_unless_layout_uses_it(
    qapp, monkeypatch, design: str, style: str, side: str
) -> None:
    cfg = _config(
        design=design, style=style, dock_side=side, max_results=50
    )
    pal, _wp, _ap = _show(
        qapp, monkeypatch, cfg, windows=_windows(6), apps=_apps(2)
    )
    try:
        pal._field.setText("a")
        pal._refresh("a")
        pal._field.setCursorPosition(1)
        before_selection = pal._active_view.current_index()
        layout_uses_lr = pal._active_view.handles_key(Qt.Key_Right)
        QTest.keyClick(pal._field, Qt.Key_Left)
        if layout_uses_lr:
            assert pal._field.cursorPosition() == 1
            assert pal._active_view.handles_key(Qt.Key_Left)
        else:
            assert pal._field.cursorPosition() == 0
            assert pal._active_view.current_index() == before_selection
    finally:
        _dispose(qapp, pal)


def test_icon_grid_arrow_keys_follow_visual_grid(qapp, monkeypatch) -> None:
    pal, _wp, _ap = _show(
        qapp,
        monkeypatch,
        _config(style="icons", max_results=50),
        windows=_windows(12),
        apps=_apps(2),
    )
    try:
        view = pal._active_view
        rows = view._rows()
        assert len(rows) >= 2 and len(rows[0]) >= 2
        view.set_current_index(0, emit=False)
        QTest.keyClick(pal._field, Qt.Key_Right)
        assert view.current_index() == rows[0][1]
        QTest.keyClick(pal._field, Qt.Key_Down)
        assert view.current_index() in rows[1]
        QTest.keyClick(pal._field, Qt.Key_Left)
        QTest.keyClick(pal._field, Qt.Key_Up)
        assert view.current_index() == 0
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize("style_or_side", ["small", "thumbnails", "left", "top"])
def test_arrow_keys_follow_each_layout(qapp, monkeypatch, style_or_side: str) -> None:
    if style_or_side in ("small", "thumbnails"):
        cfg = _config(style=style_or_side, max_results=50)
    else:
        cfg = _config(design="dock", dock_side=style_or_side, max_results=50)
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, windows=_windows(8), apps=_apps(2))
    try:
        view = pal._active_view
        view.set_current_index(0, emit=False)
        if pal._design() == "dock" and pal._dock_side() in ("top", "bottom"):
            QTest.keyClick(pal._field, Qt.Key_Right)
            assert view.current_index() == 1
            QTest.keyClick(pal._field, Qt.Key_Left)
            assert view.current_index() == 0
        else:
            QTest.keyClick(pal._field, Qt.Key_Down)
            assert view.current_index() == 1
            QTest.keyClick(pal._field, Qt.Key_Up)
            assert view.current_index() == 0
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize("kind", ["icons", "small", "left", "right", "top", "bottom"])
def test_selected_item_scrolls_into_view_with_many_results(
    qapp, monkeypatch, kind: str
) -> None:
    if kind in ("icons", "small"):
        cfg = _config(style=kind, max_results=100)
    else:
        cfg = _config(design="dock", dock_side=kind, max_results=100)
    pal, _wp, _ap = _show(
        qapp,
        monkeypatch,
        cfg,
        windows=_windows(45, title="A very long window title"),
        apps=[],
        rect=QRect(0, 0, 1600, 900),
    )
    try:
        view = pal._active_view
        assert len(pal._results) == 45
        if kind == "icons":
            view.set_current_index(44, emit=False)
            qapp.processEvents()
            assert view._scroll.verticalScrollBar().value() > 0
            tile = view._tiles[44]
            pos = tile.mapTo(view._scroll.viewport(), QPoint(0, 0))
            assert pos.y() >= 0
            assert pos.y() + tile.height() <= view._scroll.viewport().height() + 1
        elif kind == "small":
            view.set_current_index(44, emit=False)
            qapp.processEvents()
            assert view._list.verticalScrollBar().value() > 0
            rect = view._list.visualItemRect(view._list.item(44))
            assert rect.bottom() <= view._list.viewport().height() + 1
        elif kind in ("left", "right"):
            view.set_current_index(44, emit=False)
            qapp.processEvents()
            assert view._list.verticalScrollBar().value() > 0
            row = view._rows[44]
            pos = row.mapTo(view._list.viewport(), QPoint(0, 0))
            assert pos.y() >= 0
            assert pos.y() + row.height() <= view._list.viewport().height() + 1
        else:
            view.set_current_index(44, emit=False)
            qapp.processEvents()
            assert view._scroll.horizontalScrollBar().value() > 0
            tile = view._tiles[44]
            pos = tile.mapTo(view._scroll.viewport(), QPoint(0, 0))
            assert pos.x() >= 0
            assert pos.x() + tile.width() <= view._scroll.viewport().width() + 1
            # The strip must fit vertically despite the horizontal scrollbar.
            assert view._inner.height() <= view._scroll.viewport().height()
    finally:
        _dispose(qapp, pal)


# ---------------------------------------------------------------------------
# Overflow at 0, 1, 12 and 40+ windows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("count", [0, 1, 12, 45])
@pytest.mark.parametrize(
    "style_or_side", ["thumbnails", "icons", "small", "left", "right", "top", "bottom"]
)
def test_views_do_not_overflow_panel(qapp, monkeypatch, count: int, style_or_side: str) -> None:
    if style_or_side in ("thumbnails", "icons", "small"):
        cfg = _config(style=style_or_side, max_results=100)
    else:
        cfg = _config(design="dock", dock_side=style_or_side, max_results=100)
    pal, _wp, _ap = _show(
        qapp,
        monkeypatch,
        cfg,
        windows=_windows(count),
        apps=[],
        rect=QRect(0, 0, 1600, 900),
    )
    try:
        assert pal.width() > 0 and pal.height() > 0
        assert pal._stack.currentWidget() is pal._active_view
        view_rect = pal._stack.currentWidget().geometry()
        assert view_rect.right() <= pal._stack.contentsRect().right()
        assert view_rect.bottom() <= pal._stack.contentsRect().bottom()
        kind = pal._active_kind
        if kind == "thumbnails":
            assert pal._list.count() == min(count, 100)
            assert pal._overview._container.width() <= pal._overview.width()
            if count:
                for i in range(pal._overview._container.count()):
                    tile = pal._overview._container.tile(i)
                    assert tile.geometry().right() <= pal._overview._container.width()
                    assert tile.geometry().bottom() <= pal._overview._container.height()
        elif kind in ("icons", "dock_horizontal"):
            scroll = pal._active_view._scroll
            container = (
                pal._active_view._container
                if kind == "icons"
                else pal._active_view._inner
            )
            viewport = scroll.viewport()
            if kind == "icons":
                assert container.width() <= max(viewport.width(), pal._active_view.width())
                assert scroll.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
                for tile in pal._active_view._tiles:
                    assert tile.geometry().right() <= container.width()
                    assert tile.geometry().bottom() <= container.height()
            else:
                assert scroll.verticalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
                assert container.height() <= viewport.height()
                for tile in pal._active_view._tiles:
                    assert tile.geometry().right() <= container.width()
                    assert tile.geometry().bottom() <= container.height()
        else:
            view = pal._active_view
            assert view._list.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
            for row in view._rows:
                assert row.width() <= view._list.viewport().width() + 1
                assert row.x() >= 0
                assert row.geometry().right() <= view._list.viewport().width() + 1
    finally:
        _dispose(qapp, pal)


# ---------------------------------------------------------------------------
# Preview capture gating
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "design,style,side,expects",
    [
        ("modal", "thumbnails", "right", True),
        ("modal", "icons", "right", False),
        ("modal", "small", "right", False),
        ("dock", "thumbnails", "right", False),
        ("dock", "thumbnails", "top", False),
    ],
)
def test_only_thumbnail_style_starts_palette_captures(
    qapp, monkeypatch, design: str, style: str, side: str, expects: bool
) -> None:
    service = _RecordingPreviewService()
    cfg = _config(design=design, style=style, dock_side=side, max_results=20)
    pal, _wp, _ap = _show(
        qapp,
        monkeypatch,
        cfg,
        windows=_windows(3),
        apps=_apps(1),
        preview_service=service,
    )
    try:
        assert bool(service.requests) is expects
        if expects:
            ids, _selected = service.requests[0]
            assert set(ids) == {100, 101, 102}
        else:
            assert service.requests == []
    finally:
        _dispose(qapp, pal)


def test_switcher_previews_remain_enabled() -> None:
    from alttabber.core.app import AltTabberApp

    def enabled(style: str, switcher_previews: bool) -> bool:
        cfg = _config(style=style)
        cfg.switcher.show_previews = switcher_previews
        pal = SimpleNamespace(_wants_previews=lambda: style == "thumbnails")
        dummy = SimpleNamespace(_palette=pal, config=cfg)
        return AltTabberApp._previews_enabled(dummy)

    assert enabled("thumbnails", False) is True
    assert enabled("icons", False) is False
    assert enabled("small", False) is False
    assert enabled("icons", True) is True
    assert enabled("small", True) is True


# ---------------------------------------------------------------------------
# Shared behavior across views
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "design,style,side",
    [
        ("modal", "thumbnails", "right"),
        ("modal", "icons", "right"),
        ("modal", "small", "right"),
        ("dock", "thumbnails", "left"),
        ("dock", "thumbnails", "right"),
        ("dock", "thumbnails", "top"),
        ("dock", "thumbnails", "bottom"),
    ],
)
def test_shared_search_modes_mru_and_activation(
    qapp, monkeypatch, design: str, style: str, side: str
) -> None:
    from alttabber.core.mru import MRUTracker, WindowMRUTracker

    cfg = _config(
        design=design, style=style, dock_side=side, max_results=50
    )
    pal, wp, ap = _show(
        qapp, monkeypatch, cfg, windows=_windows(5), apps=_apps(2)
    )
    try:
        assert len(pal._results) == 7

        # Search filters shared across every layout.
        pal._refresh("Window 3")
        assert pal._results[0].window_id == 103

        # Windows-only and apps-only modes.
        pal.show_palette("", mode="windows")
        qapp.processEvents()
        assert pal._results and all(r.is_window for r in pal._results)
        pal.show_palette("", mode="apps")
        qapp.processEvents()
        assert pal._results and all(not r.is_window for r in pal._results)

        # Recency order is shared.
        mru = MRUTracker()
        mru.touch("unopened.app.1")
        wmru = WindowMRUTracker()
        wmru.touch(101)
        wmru.touch(104)
        pal.set_mru(mru, wmru)
        pal.show_palette("", mode="all")
        qapp.processEvents()
        names = [r.name for r in pal._results]
        assert names.index("Window 4: a long descriptive window title") < names.index(
            "Window 1: a long descriptive window title"
        )
        assert names.index("Application 1") < names.index("Application 0")

        # Click-to-open and close signals work for the active layout.
        pal.show_palette("", mode="all")
        qapp.processEvents()
        view = pal._active_view
        if pal._active_kind == "icons":
            target = view._tiles[1]
            QTest.mouseClick(target, Qt.LeftButton)
        elif pal._active_kind == "dock_horizontal":
            target = view._tiles[1]
            QTest.mouseClick(target, Qt.LeftButton)
        elif pal._active_kind in ("small", "dock_vertical"):
            target = view._rows[1]
            QTest.mouseClick(target, Qt.LeftButton)
        else:
            item = view._list.item(1)
            view._on_item_clicked(item)
        selected = pal._results[1]
        if selected.is_window:
            assert wp.activated and selected.window_id in wp.activated
        else:
            assert ap.launched and selected.bundle_path in ap.launched
        assert not pal.isVisible()

        # Closing a window via each layout's close button updates the results.
        pal.show_palette("", mode="all")
        qapp.processEvents()
        view = pal._active_view
        close_ids = [r.window_id for r in pal._results if r.is_window]
        if pal._active_kind == "icons":
            tile = view._tiles[0]
            tile.set_selected(True)
            assert tile._close_btn is not None
            tile._close_btn.click()
        elif pal._active_kind == "dock_horizontal":
            tile = view._tiles[0]
            tile.set_selected(True)
            assert tile._close_btn is not None
            tile._close_btn.click()
        elif pal._active_kind in ("small", "dock_vertical"):
            row = view._rows[0]
            assert row._close_btn is not None
            row._close_btn.click()
        else:
            view._overview._on_tile_close(close_ids[0])
        qapp.processEvents()
        assert wp.closed == [close_ids[0]]
        assert all(r.window_id != close_ids[0] for r in pal._results)
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize(
    "design,style,side",
    [
        ("modal", "icons", "right"),
        ("modal", "small", "right"),
        ("dock", "thumbnails", "right"),
        ("dock", "thumbnails", "top"),
    ],
)
def test_hover_selection_in_new_views(
    qapp, monkeypatch, design: str, style: str, side: str
) -> None:
    cfg = _config(design=design, style=style, dock_side=side, max_results=50)
    pal, _wp, _ap = _show(qapp, monkeypatch, cfg, windows=_windows(4), apps=[])
    try:
        view = pal._active_view
        # Hover is ignored until armed by a real mouse move over the palette.
        if pal._active_kind == "icons":
            view._on_tile_hovered(2)
            assert view.current_index() == 0
            view.set_hover_armed(True)
            view._on_tile_hovered(2)
        elif pal._active_kind == "dock_horizontal":
            view._on_tile_hovered(2)
            assert view.current_index() == 0
            view.set_hover_armed(True)
            view._on_tile_hovered(2)
        else:
            view._on_row_hovered(2)
            assert view.current_index() == 0
            view.set_hover_armed(True)
            view._on_row_hovered(2)
        assert view.current_index() == 2
        if design == "dock" and side in ("top", "bottom"):
            assert pal._dock_title.text() == pal._results[2].name
    finally:
        _dispose(qapp, pal)


# ---------------------------------------------------------------------------
# Remember last search
# ---------------------------------------------------------------------------


def test_remember_last_search_selected_until_quit(qapp, monkeypatch) -> None:
    cfg = _config(remember_search=True)
    pal, _wp, _ap = _show(
        qapp, monkeypatch, cfg, windows=_windows(2), apps=[], query="hello"
    )
    try:
        # An explicit initial query wins and becomes the remembered query after
        # an explicit edit; the field selects restored text so typing replaces.
        pal._field.setText("Window 1")
        pal._schedule_refresh("Window 1")
        pal._refresh("Window 1")
        pal.hide_palette()
        pal.show_palette()
        qapp.processEvents()
        assert pal._field.text() == "Window 1"
        assert pal._field.selectedText() == "Window 1"
        QTest.keyClicks(pal._field, "x")
        assert pal._field.text() == "x"

        # Explicit initial query takes priority over the remembered value.
        pal.hide_palette()
        pal.show_palette(initial_query="explicit")
        qapp.processEvents()
        assert pal._field.text() == "explicit"

        # Turning the setting off stops restoring and stops remembering.
        pal.hide_palette()
        pal.config.palette.remember_search = False
        pal._field.setText("not remembered")
        pal._schedule_refresh("not remembered")
        pal.hide_palette()
        pal.show_palette()
        qapp.processEvents()
        assert pal._field.text() == ""
    finally:
        _dispose(qapp, pal)


def test_remember_search_is_not_written_to_disk(tmp_path) -> None:
    path = tmp_path / "config.toml"
    cfg = _config(remember_search=True)
    save_config(cfg, path)
    text = path.read_text()
    assert "remember_search" in text
    assert "hello" not in text


# ---------------------------------------------------------------------------
# Dismissal behavior
# ---------------------------------------------------------------------------


def test_app_event_filter_only_installed_while_palette_is_visible(
    qapp, monkeypatch
) -> None:
    pal, _wp, _ap = _show(qapp, monkeypatch, _config(), windows=_windows(2))
    try:
        assert pal._app_filter_installed is True
        pal.hide_palette()
        assert pal._app_filter_installed is False
        pal.show_palette()
        assert pal._app_filter_installed is True
    finally:
        _dispose(qapp, pal)


@pytest.mark.parametrize("side", ["left", "top"])
def test_dock_dismisses_on_escape_outside_click_selection_and_repeat(
    qapp, monkeypatch, side: str
) -> None:
    from alttabber.core.app import AltTabberApp

    cfg = _config(design="dock", dock_side=side, max_results=20)
    pal, wp, _ap = _show(qapp, monkeypatch, cfg, windows=_windows(2), apps=[])
    try:
        assert pal.isVisible()
        QTest.keyClick(pal._field, Qt.Key_Escape)
        assert not pal.isVisible()

        pal.show_palette()
        qapp.processEvents()
        outside_global = pal.frameGeometry().bottomRight() + QPoint(200, 200)
        event = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(0, 0),
            QPointF(outside_global),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        pal.eventFilter(pal, event)
        assert not pal.isVisible()

        pal.show_palette()
        qapp.processEvents()
        pal._activate_selected()
        assert not pal.isVisible()
        assert wp.activated

        # A second hotkey press toggles the dock closed like the modal.
        dummy = SimpleNamespace(
            _palette=pal,
            _hide_switcher_overlays=lambda: None,
        )
        AltTabberApp._show_palette(dummy)
        assert pal.isVisible()
        AltTabberApp._show_palette(dummy)
        assert not pal.isVisible()
    finally:
        _dispose(qapp, pal)
