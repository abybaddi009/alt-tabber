"""Tests for the Hyprland backend that don't require a live compositor."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from alttabber.platform.hyprland.apps import (
    _usable,
    expand_exec,
    parse_desktop_entry,
)
from alttabber.platform.hyprland.hotkeys import parse_chord
from alttabber.platform.hyprland.ipc import EventServer, send_event
from alttabber.platform.hyprland.launch_at_login import (
    desktop_entry_path,
    ensure_desktop_entry,
    is_launch_at_login,
    set_launch_at_login,
)
from alttabber.platform.hyprland.windows import HyprlandWindowProvider


def test_parse_chord_maps_modifiers_and_keysyms() -> None:
    chord = parse_chord("Alt+Tab")
    assert chord.mods == ("ALT",)
    assert chord.key == "Tab"
    assert chord.keys_string == "ALT + Tab"
    assert chord.modifier_keysyms() == ["Alt_L", "Alt_R"]
    assert chord.with_shift().keys_string == "ALT + SHIFT + Tab"


def test_parse_chord_canonicalizes_modifier_order() -> None:
    chord = parse_chord("Shift+Ctrl+T")
    assert chord.mods == ("CTRL", "SHIFT")
    assert chord.keys_string == "CTRL + SHIFT + T"
    assert chord.with_shift() is None


def test_parse_chord_maps_punctuation_and_rejects_unknown_keys() -> None:
    assert parse_chord("Super+`").key == "grave"
    assert parse_chord("Alt+Shift+Tab").mods == ("ALT", "SHIFT")
    with pytest.raises(ValueError):
        parse_chord("Alt+NoSuchKey")


def test_window_ids_are_stable_and_fit_qt_signals() -> None:
    provider = HyprlandWindowProvider()
    first = provider._window_id("0x55d2279c9c20")
    assert first == provider._window_id("0x55d2279c9c20")
    second = provider._window_id("0x55d2279c9c21")
    assert second != first
    # Qt Signal(int) marshals C ints; real Hyprland addresses are 64-bit.
    assert first < 2**31
    assert second < 2**31
    assert provider._address(first) == "0x55d2279c9c20"
    # Stable across processes (fresh provider) so persisted MRU agrees.
    other = HyprlandWindowProvider()
    assert other._window_id("0x55d2279c9c20") == first
    assert other._address(first) == "0x55d2279c9c20"


def test_desktop_entry_parse_and_exec_expansion(tmp_path: Path) -> None:
    entry_file = tmp_path / "test-app.desktop"
    entry_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Test App\n"
        "Exec=test --flag %U %c %i %k %%\n"
        "Icon=test-icon\n",
        encoding="utf-8",
    )
    entry = parse_desktop_entry(entry_file)
    assert entry["Name"] == "Test App"
    assert _usable(entry, {"hyprland"})
    assert expand_exec(entry["Exec"], entry, entry_file) == [
        "test",
        "--flag",
        "Test App",
        "--icon",
        "test-icon",
        str(entry_file),
        "%",
    ]


def test_desktop_entry_unescapes_and_hides_nodisplay(tmp_path: Path) -> None:
    entry_file = tmp_path / "hidden.desktop"
    entry_file.write_text(
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Hidden\\sApp\n"
        "NoDisplay=true\n",
        encoding="utf-8",
    )
    entry = parse_desktop_entry(entry_file)
    assert entry["Name"] == "Hidden App"
    assert not _usable(entry, {"hyprland"})


def test_desktop_entry_install_and_autostart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    icon = tmp_path / "logo.png"
    icon.write_bytes(b"png")

    assert ensure_desktop_entry(icon)
    installed = desktop_entry_path().read_text(encoding="utf-8")
    assert "StartupWMClass=alttabber" in installed
    assert f"Icon={icon}" in installed

    assert not is_launch_at_login()
    assert set_launch_at_login(True)
    assert is_launch_at_login()
    autostart = Path(os.environ["XDG_CONFIG_HOME"]) / "autostart" / "alttabber.desktop"
    assert "X-GNOME-Autostart-enabled=true" in autostart.read_text(encoding="utf-8")
    assert set_launch_at_login(False)
    assert not is_launch_at_login()


def test_event_server_replaces_stale_regular_file(qapp, tmp_path: Path) -> None:
    path = tmp_path / "events.fifo"
    path.write_text("stale", encoding="utf-8")
    server = EventServer(path)
    assert server.start()
    assert stat.S_ISFIFO(path.stat().st_mode)
    second = EventServer(path)
    assert not second.start()
    assert not path.is_symlink()

    received: list[str] = []
    server.event_received.connect(received.append)
    assert send_event("next", path)
    for _ in range(3):
        qapp.processEvents()
    assert received == ["next"]
    server.stop()
    assert not path.exists()


def _png_bytes() -> bytes:
    from PySide6.QtCore import QBuffer
    from PySide6.QtGui import QImage

    image = QImage(8, 8, QImage.Format.Format_ARGB32)
    image.fill(0xFF336699)
    buffer = QBuffer()
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    assert image.save(buffer, "PNG")
    data = bytes(buffer.data())
    buffer.close()
    return data


def test_capture_preview_uses_foreign_toplevel_id(monkeypatch) -> None:
    from alttabber.platform.hyprland import windows as hw

    provider = hw.HyprlandWindowProvider()
    provider._clients[5] = {"stableId": "18000008"}
    calls: list[list[str]] = []

    class Result:
        returncode = 0
        stdout = _png_bytes()
        stderr = b""

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        return Result()

    monkeypatch.setattr(hw.subprocess, "run", fake_run)
    data = provider.capture_preview(5)
    assert data
    assert calls and calls[0][:2] == ["grim", "-T"]
    assert calls[0][2] == "18000008"
    assert "-g" not in calls[0]


def test_capture_preview_retries_crashed_grim(monkeypatch) -> None:
    from alttabber.platform.hyprland import windows as hw

    provider = hw.HyprlandWindowProvider()
    provider._clients[5] = {"stableId": "18000048"}
    calls = {"n": 0}

    class Result:
        def __init__(self, code: int, out: bytes) -> None:
            self.returncode = code
            self.stdout = out
            self.stderr = b""

    def fake_run(cmd, **_kwargs):
        calls["n"] += 1
        if calls["n"] < 3:
            return Result(-11, b"")
        return Result(0, _png_bytes())

    monkeypatch.setattr(hw.subprocess, "run", fake_run)
    monkeypatch.setattr(hw.time, "sleep", lambda _s: None)
    assert provider.capture_preview(5)
    assert calls["n"] == 3


def test_capture_preview_without_stable_id_skips_grim(monkeypatch) -> None:
    from alttabber.platform.hyprland import windows as hw

    provider = hw.HyprlandWindowProvider()
    provider._clients[5] = {"address": "0x55d2"}
    called = False

    def fake_run(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("grim must not run without a stableId")

    monkeypatch.setattr(hw.subprocess, "run", fake_run)
    assert provider.capture_preview(5) is None
    assert not called


def test_ipc_commit_cancel_aliases_drive_active_switcher(qapp) -> None:
    from alttabber.platform.hyprland.hotkeys import HyprlandHotkeyProvider

    class Handler:
        def __init__(self) -> None:
            self.calls: list[str] = []

        def on_commit(self) -> None:
            self.calls.append("commit")

        def on_cancel(self) -> None:
            self.calls.append("cancel")

    provider = HyprlandHotkeyProvider()
    handler = Handler()
    provider._active = ("Alt+Tab", handler)
    provider._on_event("commit")
    provider._active = ("Alt+Tab", handler)
    provider._on_event("cancel")
    assert handler.calls == ["commit", "cancel"]


def test_rebuild_unbinds_stale_own_binds_without_touching_others(
    monkeypatch, qapp
) -> None:
    from alttabber.platform.hyprland import hotkeys as hk

    provider = hk.HyprlandHotkeyProvider()
    provider._started = True
    provider._discrete["Super+A"] = lambda: None
    provider._switchers["Alt+Tab"] = (hk.parse_chord("Alt+Tab"), object())
    provider._bound_keys = ["SUPER + PREVIOUS"]

    existing = [
        {
            "description": "alttabber:L:SUPER + O",
            "key": "O",
            "modmask": 64,
            "release": False,
        },
        {
            "description": "alttabber:S:ALT + `",
            "key": "grave",
            "modmask": 8,
            "release": False,
        },
        {
            "description": "Quickshell launcher",
            "key": "Q",
            "modmask": 64,
            "release": False,
        },
    ]
    codes: list[str] = []
    monkeypatch.setattr(hk, "hyprctl_json", lambda *_args: existing)
    monkeypatch.setattr(hk, "eval_lua", lambda code: codes.append(code) or True)

    assert provider._rebuild()
    code = codes[-1]
    assert '"SUPER + O"' in code
    assert '"ALT + grave"' in code
    assert '"SUPER + PREVIOUS"' in code
    assert '"SUPER + Q"' not in code
    assert 'hl.bind("SUPER + A"' in code
    assert 'hl.bind("ALT + Tab"' in code
    assert '"ALT_L"' in code
    assert "SUPER + A" in provider._bound_keys
