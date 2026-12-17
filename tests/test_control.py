"""Control-socket client/server protocol tests."""

from __future__ import annotations

import threading
import time

from alttabber.core import control
from alttabber.core.control_server import ControlServer


def _client_in_thread(payload: dict, result: dict, kwargs: dict | None = None) -> None:
    result["response"] = control.request(payload, **(kwargs or {}))


def _pump_until(qapp, done: threading.Event, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not done.is_set() and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    qapp.processEvents()


def test_request_returns_none_without_daemon(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert control.request({"cmd": "ping"}, wait_timeout=0.5) is None


def test_ping_roundtrip_over_unix_socket(tmp_path, monkeypatch, qapp) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    seen: list[dict] = []

    def handler(payload, respond):
        seen.append(payload)
        respond({"ok": True, "pong": payload.get("value")})

    server = ControlServer(handler)
    ok, err = server.start()
    assert ok, err
    try:
        result: dict = {}
        thread = threading.Thread(
            target=_client_in_thread,
            args=({"cmd": "ping", "value": 7}, result),
        )
        thread.start()
        deadline = time.monotonic() + 2.0
        while thread.is_alive() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        thread.join(timeout=1.0)
        assert result["response"] == {"ok": True, "pong": 7}
        assert seen == [{"cmd": "ping", "value": 7}]
    finally:
        server.stop()


def test_deferred_response_and_busy_style_second_connection(tmp_path, monkeypatch, qapp) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    pending: dict = {}

    def handler(payload, respond):
        pending["respond"] = respond

    server = ControlServer(handler)
    ok, err = server.start()
    assert ok, err
    try:
        result: dict = {}
        done = threading.Event()

        def run():
            result["response"] = control.request({"cmd": "show"}, wait_timeout=None)
            done.set()

        thread = threading.Thread(target=run)
        thread.start()
        deadline = time.monotonic() + 2.0
        while "respond" not in pending and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        assert "respond" in pending
        pending["respond"]({"ok": True, "selection": {"kind": "window", "id": 9}})
        _pump_until(qapp, done)
        thread.join(timeout=1.0)
        assert result["response"] == {
            "ok": True,
            "selection": {"kind": "window", "id": 9},
        }
    finally:
        server.stop()


def test_stale_socket_file_is_replaced(tmp_path, monkeypatch, qapp) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    sock = tmp_path / "alttabber.sock"
    sock.write_text("not a socket", encoding="utf-8")
    server = ControlServer(lambda payload, respond: respond({"ok": True}))
    ok, err = server.start()
    assert ok, err
    try:
        result: dict = {}
        thread = threading.Thread(
            target=_client_in_thread,
            args=({"cmd": "ping"}, result, {"wait_timeout": 1.0}),
        )
        thread.start()
        deadline = time.monotonic() + 2.0
        while thread.is_alive() and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.005)
        thread.join(timeout=1.0)
        assert result.get("response") == {"ok": True}
    finally:
        server.stop()


def test_app_control_show_returns_selection_and_cancel() -> None:
    from types import SimpleNamespace

    from alttabber.core.app import AltTabberApp
    from alttabber.core.matcher import Result

    class FakePalette:
        def __init__(self) -> None:
            self.shown: list[tuple[str, str]] = []

        def show_palette(self, initial_query="", mode="all") -> None:
            self.shown.append((initial_query, mode))

    fake = SimpleNamespace(
        _providers_ready=True,
        _palette=FakePalette(),
        _control_pending=None,
        _hide_switcher_overlays=lambda: None,
    )
    responses: list[dict] = []
    AltTabberApp._handle_control(
        fake,
        {"cmd": "show", "mode": "apps", "query": "fi"},
        responses.append,
    )
    assert fake._palette.shown == [("fi", "apps")]
    assert responses == []
    result = Result(
        name="Files",
        subtitle="Application",
        icon_path=None,
        score=0.0,
        is_window=False,
        bundle_id="files",
        bundle_path="/x/files.desktop",
        app_name="Files",
    )
    AltTabberApp._on_palette_selection(fake, result)
    assert responses[0]["ok"] is True
    assert responses[0]["selection"]["kind"] == "app"
    assert responses[0]["selection"]["id"] == "files"
    assert fake._control_pending is None

    AltTabberApp._handle_control(
        fake, {"cmd": "show", "mode": "windows"}, responses.append
    )
    AltTabberApp._on_palette_dismissed(fake)
    assert responses[-1] == {"ok": False, "cancelled": True}
    assert fake._control_pending is None

    AltTabberApp._handle_control(fake, {"cmd": "ping"}, responses.append)
    assert responses[-1]["ok"] is True


def test_control_server_adopts_systemd_socket(tmp_path, monkeypatch, qapp) -> None:
    import json
    import os
    import socket

    from PySide6.QtNetwork import QLocalSocket

    from alttabber.core.control_server import ControlServer

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    path = tmp_path / "alttabber.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(path))
    sock.listen(8)
    fd = sock.detach()
    from alttabber.core import control_server as cs

    monkeypatch.setattr(cs, "_systemd_listen_fd", lambda: fd)
    server = ControlServer(
        lambda request, respond: respond({"ok": True, "cmd": request.get("cmd")})
    )
    server_closed_fd = False
    try:
        ok, error = server.start()
        assert ok, error
        assert server.adopted
        server_closed_fd = True
        client = QLocalSocket()
        client.connectToServer(str(path))
        assert client.waitForConnected(1000)
        client.write(b'{"cmd":"ping"}\n')
        client.flush()
        deadline = time.monotonic() + 2.0
        while client.bytesAvailable() == 0 and time.monotonic() < deadline:
            qapp.processEvents()
            time.sleep(0.01)
        response = json.loads(bytes(client.readAll()).decode())
        assert response == {"ok": True, "cmd": "ping"}
        client.disconnectFromServer()
        server.stop()
        # systemd owns this path; the daemon must leave it for the socket unit.
        assert path.exists()
    finally:
        server.stop()
        try:
            path.unlink()
        except OSError:
            pass
        if not server_closed_fd:
            try:
                os.close(fd)
            except OSError:
                pass


def test_systemd_listen_fd_parsing(monkeypatch) -> None:
    import os

    from alttabber.core import control_server as cs

    monkeypatch.setenv("LISTEN_PID", str(os.getpid()))
    monkeypatch.setenv("LISTEN_FDS", "2")
    monkeypatch.setenv("LISTEN_FDNAMES", "other.sock:alttabber.sock")
    assert cs._systemd_listen_fd() == 4
    monkeypatch.setenv("LISTEN_FDNAMES", "other.sock")
    assert cs._systemd_listen_fd() is None
    monkeypatch.setenv("LISTEN_PID", str(os.getpid() + 1))
    assert cs._systemd_listen_fd() is None


def test_app_control_shutdown_quits(qapp) -> None:
    from types import SimpleNamespace

    from alttabber.core.app import AltTabberApp

    quit_called: list[bool] = []
    fake = SimpleNamespace(
        _providers_ready=True,
        _palette=None,
        _control_pending=None,
        _hide_switcher_overlays=lambda: None,
        qt_app=SimpleNamespace(quit=lambda: quit_called.append(True)),
    )
    responses: list[dict] = []
    AltTabberApp._handle_control(fake, {"cmd": "shutdown"}, responses.append)
    assert responses == [{"ok": True}]
    assert not quit_called
    deadline = time.monotonic() + 1.0
    while not quit_called and time.monotonic() < deadline:
        qapp.processEvents()
        time.sleep(0.005)
    assert quit_called == [True]


def test_takeover_sends_shutdown_and_waits(monkeypatch) -> None:
    from alttabber.core.app import AltTabberApp
    from alttabber.core import control

    app = AltTabberApp.__new__(AltTabberApp)
    calls: list[str] = []
    responses = iter([
        {"ok": True, "pid": 123},
        {"ok": True},
        None,
    ])

    def fake_request(payload, wait_timeout=None):
        calls.append(payload["cmd"])
        return next(responses)

    monkeypatch.setattr(control, "request", fake_request)
    monkeypatch.setattr("alttabber.core.app.time.sleep", lambda _s: None)
    assert app._takeover_existing() == "taken"
    assert calls == ["ping", "shutdown", "ping"]


def test_takeover_leaves_systemd_managed_instance_alone(monkeypatch) -> None:
    from alttabber.core.app import AltTabberApp
    from alttabber.core import control

    app = AltTabberApp.__new__(AltTabberApp)
    calls: list[str] = []

    def fake_request(payload, wait_timeout=None):
        calls.append(payload["cmd"])
        return {"ok": True, "pid": 123, "adopted": True}

    monkeypatch.setattr(control, "request", fake_request)
    assert app._takeover_existing() == "managed"
    assert calls == ["ping"]
