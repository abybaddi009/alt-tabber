"""Palette mode filtering and selection/dismissal signals."""

from __future__ import annotations

from alttabber.backends.base import AppInfo, WindowInfo
from alttabber.core.config import Config
from alttabber.core.palette import PaletteWindow


class FakeWindows:
    def list_windows(self):
        return [
            WindowInfo(app_name="Firefox", window_title="Docs", window_id=10, bundle_id="firefox")
        ]

    def activate_window(self, _id):
        return True

    def frontmost_window_center(self):
        return None


class FakeApps:
    def list_apps(self):
        return [
            AppInfo(name="Files", bundle_path="/x/files.desktop", bundle_id="files")
        ]

    def launch(self, _path):
        return True


def _palette() -> PaletteWindow:
    cfg = Config()
    cfg.palette.overview_enabled = False
    palette = PaletteWindow(cfg)
    palette.set_providers(FakeWindows(), FakeApps())
    return palette


def test_windows_mode_keeps_only_windows(qapp) -> None:
    palette = _palette()
    try:
        palette._mode = "windows"
        palette._refresh("")
        assert palette._results
        assert all(r.is_window for r in palette._results)
    finally:
        palette.deleteLater()


def test_apps_mode_keeps_only_apps(qapp) -> None:
    palette = _palette()
    try:
        palette._mode = "apps"
        palette._refresh("")
        assert [r.name for r in palette._results] == ["Files"]
        assert all(not r.is_window for r in palette._results)
    finally:
        palette.deleteLater()


def test_long_result_elides_without_horizontal_scroll(qapp) -> None:
    from PySide6.QtCore import Qt

    long_title = "A very long window title " * 80

    class LongWindows(FakeWindows):
        def list_windows(self):
            return [
                WindowInfo(
                    app_name="Firefox",
                    window_title=long_title,
                    window_id=10,
                    bundle_id="firefox",
                )
            ]

    palette = _palette()
    try:
        palette.set_providers(LongWindows(), FakeApps())
        palette._mode = "windows"
        palette._refresh("")
        palette.resize(900, 560)
        palette.show()
        qapp.processEvents()

        assert palette._list.horizontalScrollBarPolicy() == Qt.ScrollBarAlwaysOff
        assert palette._list.textElideMode() == Qt.ElideRight
        assert palette._list.horizontalScrollBar().maximum() == 0
        item = palette._list.item(0)
        assert item.text() == long_title
        assert not palette._list.horizontalScrollBar().isVisible()
    finally:
        palette.hide()
        palette.deleteLater()


def test_show_palette_applies_initial_query_and_mode(monkeypatch, qapp) -> None:
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest

    monkeypatch.setattr(
        "alttabber.platform.hyprland.overlay.ensure_focused",
        lambda _title: True,
    )
    palette = _palette()
    launched: list[str] = []
    selections: list = []
    try:
        palette.launch_app.connect(launched.append)
        palette.selection_made.connect(selections.append)
        palette.show_palette(initial_query="fil", mode="apps")
        assert palette._field.text() == "fil"
        assert [r.name for r in palette._results] == ["Files"]
        QTest.keyClick(palette._field, Qt.Key_Return)
        assert launched == ["/x/files.desktop"]
        assert len(selections) == 1
        assert not palette.isVisible()
    finally:
        palette.hide_palette()
        palette.deleteLater()


def test_selection_made_then_dismissed(qapp) -> None:
    palette = _palette()
    events: list[str] = []
    selections: list = []
    try:
        palette.selection_made.connect(lambda r: (selections.append(r), events.append("select")))
        palette.dismissed.connect(lambda: events.append("dismiss"))
        palette._mode = "apps"
        palette._refresh("")
        palette._list.setCurrentRow(0)
        palette._activate_selected()
        assert len(selections) == 1
        assert selections[0].name == "Files"
        assert events == ["select", "dismiss"]
    finally:
        palette.deleteLater()
