"""CLI parsing, dmenu I/O, and list output tests."""

from __future__ import annotations

import io
import json

from alttabber.backends.base import AppInfo, WindowInfo
from alttabber.core import cli


class FakeWindows:
    def __init__(self):
        self.activated: list[int] = []
        self.windows = [
            WindowInfo(app_name="Terminal", window_title="Shell", window_id=20, bundle_id="term"),
            WindowInfo(app_name="Firefox", window_title="Docs", window_id=10, bundle_id="firefox"),
        ]

    def list_windows(self):
        return list(self.windows)

    def frontmost_window_id(self):
        return 10

    def activate_window(self, _id):
        self.activated.append(_id)
        return True

    def activate_app(self, _id):
        return True


class FakeApps:
    def __init__(self):
        self.apps = [
            AppInfo(name="Firefox", bundle_path="/x/firefox.desktop", bundle_id="firefox"),
        ]

    def list_apps(self):
        return list(self.apps)

    def launch(self, _path):
        return True


def test_cli_invocation_detection() -> None:
    assert cli.is_cli_invocation(["--list", "apps"])
    assert cli.is_cli_invocation(["--show=windows"])
    assert cli.is_cli_invocation(["--dmenu"])
    assert cli.is_cli_invocation(["--list=apps"])
    assert cli.is_cli_invocation(["--config=/tmp/x.toml"])
    assert not cli.is_cli_invocation([])
    assert not cli.is_cli_invocation(["--ipc", "next"])


def test_dmenu_separator_decoding() -> None:
    assert cli._parse_sep("\\n") == "\n"
    assert cli._parse_sep("\\0") == "\0"
    assert cli._parse_sep("\\t") == "\t"
    assert cli._parse_sep("|") == "|"


def test_list_windows_jsonl(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "build_providers", lambda cfg: (FakeWindows(), FakeApps()))
    rc = cli.main(["--list", "windows", "--format", "jsonl"])
    assert rc == 0
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [rec["window_id"] for rec in lines] == [10, 20]
    assert lines[0]["kind"] == "window"
    assert lines[0]["app"] == "Firefox"


def test_list_apps_query_text(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "build_providers", lambda cfg: (FakeWindows(), FakeApps()))
    rc = cli.main(["--list", "apps", "--query", "fire"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "Firefox"


def test_dmenu_text_output_and_separator(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_run_picker", lambda cfg, items, args: [items[0]])
    monkeypatch.setattr("sys.stdin", io.StringIO("alpha\0beta\0"))
    rc = cli.main(["--dmenu", "--sep", "\\0"])
    assert rc == 0
    assert capsys.readouterr().out == "alpha\0"


def test_dmenu_jsonl_output(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_run_picker", lambda cfg, items, args: ["beta"])
    monkeypatch.setattr("sys.stdin", io.StringIO("alpha\nbeta\n"))
    rc = cli.main(["--dmenu", "--format", "jsonl"])
    assert rc == 0
    rec = json.loads(capsys.readouterr().out)
    assert rec == {"kind": "dmenu", "value": "beta"}


def test_dmenu_cancel_and_empty_input_exit_nonzero(monkeypatch, capsys) -> None:
    monkeypatch.setattr(cli, "_run_picker", lambda cfg, items, args: None)
    monkeypatch.setattr("sys.stdin", io.StringIO("alpha\nbeta\n"))
    assert cli.main(["--dmenu"]) == 1
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert cli.main(["--dmenu"]) == 1
    assert capsys.readouterr().out == ""


def test_show_forwards_to_daemon_response(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "alttabber.core.control.request",
        lambda payload, **kwargs: {
            "ok": True,
            "selection": {"kind": "window", "id": 10, "label": "Docs", "window_id": 10},
        },
    )
    assert cli.main(["--show", "windows", "--format", "jsonl"]) == 0
    assert json.loads(capsys.readouterr().out)["window_id"] == 10


def test_show_daemon_cancel_and_error_exit_codes(monkeypatch, capsys) -> None:
    monkeypatch.setattr(
        "alttabber.core.control.request",
        lambda payload, **kwargs: {"ok": False, "cancelled": True},
    )
    assert cli.main(["--show", "windows"]) == 1
    monkeypatch.setattr(
        "alttabber.core.control.request",
        lambda payload, **kwargs: {"ok": False, "error": "busy"},
    )
    assert cli.main(["--show", "windows"]) == 2
    assert "busy" in capsys.readouterr().err


def test_no_daemon_skips_control_socket(monkeypatch, capsys) -> None:
    called = {"n": 0}

    def fake_request(*_args, **_kwargs):
        called["n"] += 1
        return None

    monkeypatch.setattr("alttabber.core.control.request", fake_request)
    monkeypatch.setattr(cli, "_run_show_once", lambda cfg, mode, query, fmt: 7)
    assert cli.main(["--show", "windows", "--no-daemon"]) == 7
    assert called["n"] == 0


def test_show_oneshot_activates_and_prints_record(monkeypatch, capsys, qapp) -> None:
    from PySide6.QtCore import QObject, QTimer, Signal

    from alttabber.core.matcher import Result

    class DummyMru:
        def touch(self, _key):
            pass

        def order(self, keys):
            return keys

    class FakePalette(QObject):
        selection_made = Signal(object)
        dismissed = Signal()

        def __init__(self, _cfg):
            super().__init__()
            self.shown: tuple[str, str] | None = None

        def set_providers(self, _wp, _ap):
            pass

        def set_mru(self, _mru, _wmru):
            pass

        def show_palette(self, initial_query="", mode="all"):
            self.shown = (initial_query, mode)
            if initial_query == "cancel":
                QTimer.singleShot(0, self.dismissed.emit)
                return
            result = Result(
                name="Docs",
                subtitle="Firefox",
                icon_path=None,
                score=0.0,
                is_window=True,
                window_id=30,
                bundle_id="firefox",
                app_name="Firefox",
            )
            QTimer.singleShot(0, lambda: self.selection_made.emit(result))

        def hide_palette(self):
            pass

    windows = FakeWindows()
    monkeypatch.setattr(cli, "build_providers", lambda _cfg: (windows, FakeApps()))
    monkeypatch.setattr(cli, "_maybe_apply_rules", lambda: False)
    monkeypatch.setattr(cli, "MRUTracker", DummyMru)
    monkeypatch.setattr(cli, "WindowMRUTracker", DummyMru)
    monkeypatch.setattr("alttabber.core.palette.PaletteWindow", FakePalette)

    rc = cli.main(
        ["--show", "windows", "--no-daemon", "--query", "doc", "--format", "jsonl"]
    )
    assert rc == 0
    record = json.loads(capsys.readouterr().out)
    assert record["kind"] == "window" and record["window_id"] == 30
    assert windows.activated == [30]

    rc = cli.main(["--show", "windows", "--no-daemon", "--query", "cancel"])
    assert rc == 1
    assert capsys.readouterr().out == ""
