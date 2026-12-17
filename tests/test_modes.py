"""External script mode protocol (NDJSON stdio) and picker integration tests."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from PySide6.QtCore import QTimer

from alttabber.core import cli, modes


def _script(tmp_path: Path, name: str, body: str) -> Path:
    path = tmp_path / name
    path.write_text(body)
    return path


def _install_auto_picker(monkeypatch, driver) -> None:
    orig_show = modes.ModePickerWindow.show_picker

    def show(self) -> None:
        orig_show(self)

        def poll() -> None:
            if driver(self):
                return
            QTimer.singleShot(10, poll)

        QTimer.singleShot(0, poll)

    monkeypatch.setattr(modes.ModePickerWindow, "show_picker", show)


def test_script_mode_remote_query_activate_and_jsonl(monkeypatch, qapp, tmp_path, capsys) -> None:
    marker = tmp_path / "marker.txt"
    script = _script(
        tmp_path,
        "dynamic.py",
        """
import json, sys, pathlib
marker = pathlib.Path(sys.argv[1])
ITEMS = [
    {"id": "alpha", "label": "Alpha", "detail": "first"},
    {"id": "beta", "label": "Beta", "detail": "second"},
]
def send(message):
    sys.stdout.write(json.dumps(message) + "\\n")
    sys.stdout.flush()
for line in sys.stdin:
    message = json.loads(line)
    kind = message.get("type")
    if kind == "init":
        q = message.get("query", "").lower()
        send({"type": "items", "filter": "mode", "items": [i for i in ITEMS if q in i["label"].lower()]})
    elif kind == "query":
        q = message.get("query", "").lower()
        send({"type": "items", "filter": "mode", "seq": message.get("seq"), "items": [i for i in ITEMS if q in i["label"].lower()]})
    elif kind == "activate":
        marker.write_text(",".join(message.get("selected", [])))
        send({"type": "result", "ok": True})
""",
    )
    monkeypatch.setattr(cli, "_maybe_apply_rules", lambda: None)
    state = {"typed": False}

    def drive(picker) -> bool:
        if not picker._mode_entries:
            return False
        if not state["typed"]:
            picker._field.setText("bet")
            state["typed"] = True
            return False
        if [entry.label for entry in picker._mode_entries] != ["Beta"]:
            return False
        picker._accept()
        return True

    _install_auto_picker(monkeypatch, drive)
    rc = cli.main(
        ["--mode", f"{sys.executable} {script} {marker}", "--format", "jsonl"]
    )
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record == {
        "kind": "mode",
        "mode": "dynamic.py",
        "id": "beta",
        "label": "Beta",
        "detail": "second",
    }
    assert marker.read_text() == "beta"


def test_static_script_mode_exits_and_returns_record(monkeypatch, qapp, tmp_path, capsys) -> None:
    script = _script(
        tmp_path,
        "static.py",
        """
import json, sys
sys.stdout.write(json.dumps({"type": "items", "items": [{"id": "once", "label": "Once"}]}) + "\\n")
sys.stdout.flush()
""",
    )
    monkeypatch.setattr(cli, "_maybe_apply_rules", lambda: None)

    def drive(picker) -> bool:
        if not picker._mode_entries:
            return False
        picker._accept()
        return True

    _install_auto_picker(monkeypatch, drive)
    rc = cli.main(["--mode", f"{sys.executable} {script}", "--format", "jsonl"])
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["id"] == "once"


def test_script_mode_start_failure_exits_2(monkeypatch, qapp, capsys) -> None:
    monkeypatch.setattr(cli, "_maybe_apply_rules", lambda: None)
    rc = cli.main(["--mode", "/definitely/missing/alttabber-mode"])
    assert rc == 2
    assert "could not start mode" in capsys.readouterr().err


def test_mode_picker_multi_select_emits_entries(qapp) -> None:
    from alttabber.core.config import Config

    picker = modes.ModePickerWindow(Config(), multi_select=True)
    picker.set_entries(
        [
            modes.ModeItem("a", "Alpha", "one"),
            modes.ModeItem("b", "Beta", "two"),
            modes.ModeItem("c", "Gamma", "three"),
        ]
    )
    selected: list[list[modes.ModeItem]] = []
    picker.chosen.connect(selected.append)
    picker._toggle_current()
    picker._move_selection(True)
    picker._toggle_current()
    picker._accept()
    assert [item.id for item in selected[0]] == ["a", "b"]
    picker.deleteLater()
