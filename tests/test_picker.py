"""dmenu picker filtering and selection tests."""

from __future__ import annotations

from alttabber.core.config import Config
from alttabber.core.dmenu import PickerWindow, filter_items


def test_filter_items_fuzzy_ranks_best_first() -> None:
    items = ["alpha", "bravo", "charlie", "delta"]
    assert filter_items(items, "") == [0, 1, 2, 3]
    assert filter_items(items, "bravo")[0] == 1
    assert filter_items(items, "charlie")[0] == 2
    assert filter_items(items, "zzzz") == []


def test_picker_accepts_current_match_after_filtering(qapp) -> None:
    picker = PickerWindow(Config(), ["alpha", "beta", "gamma"])
    selected: list[list[str]] = []
    picker.accepted.connect(selected.append)
    picker._field.setText("bet")
    assert picker._visible == [1]
    picker._accept()
    assert selected == [["beta"]]
    picker.deleteLater()


def test_picker_multi_select_marks_and_returns_original_order(qapp) -> None:
    picker = PickerWindow(
        Config(), ["alpha", "beta", "gamma"], multi_select=True
    )
    selected: list[list[str]] = []
    picker.accepted.connect(selected.append)
    picker._toggle_current()  # marks alpha
    picker._move_selection(True)
    picker._toggle_current()  # marks beta
    picker._move_selection(True)
    picker._toggle_current()  # marks gamma
    picker._accept()
    assert selected == [["alpha", "beta", "gamma"]]
    picker.deleteLater()


def test_picker_multi_select_enter_without_marks_takes_current(qapp) -> None:
    picker = PickerWindow(
        Config(), ["alpha", "beta", "gamma"], multi_select=True
    )
    selected: list[list[str]] = []
    picker.accepted.connect(selected.append)
    picker._move_selection(True)
    picker._accept()
    assert selected == [["beta"]]
    picker.deleteLater()


def test_picker_cancel_emits_no_selection(qapp) -> None:
    picker = PickerWindow(Config(), ["alpha", "beta"])
    accepted: list = []
    cancelled: list = []
    picker.accepted.connect(accepted.append)
    picker.cancelled.connect(lambda: cancelled.append(True))
    picker._cancel()
    assert accepted == []
    assert cancelled == [True]
    picker.deleteLater()


def test_picker_query_initial_filter(qapp) -> None:
    picker = PickerWindow(Config(), ["alpha", "beta", "gamma"], query="bet")
    assert picker._visible[0] == 1
    selected: list[list[str]] = []
    picker.accepted.connect(selected.append)
    picker._accept()
    assert selected == [["beta"]]
    picker.deleteLater()


def test_cli_run_picker_selects_filtered_item(monkeypatch, qapp) -> None:
    from types import SimpleNamespace

    from PySide6.QtCore import QTimer

    from alttabber.core import cli, dmenu

    monkeypatch.setattr(cli, "_maybe_apply_rules", lambda: None)

    def fake_show(self) -> None:
        self.show()
        self._field.setText("bet")
        QTimer.singleShot(0, self._accept)

    monkeypatch.setattr(dmenu.PickerWindow, "show_picker", fake_show)
    args = SimpleNamespace(multi_select=False, query="")
    assert cli._run_picker(Config(), ["alpha", "beta", "gamma"], args) == ["beta"]
