"""Alt-Tabber entry point."""

from __future__ import annotations

import sys


def _run_ipc(argv: list[str]) -> int:
    """Forward an event from a Hyprland bind / user script to the resident app."""
    try:
        index = argv.index("--ipc")
    except ValueError:
        return 2
    event = argv[index + 1] if index + 1 < len(argv) else ""
    if not event:
        print("usage: alt-tabber --ipc <next|prev|commit|cancel|launcher>", file=sys.stderr)
        return 2
    from .platform.hyprland.ipc import fifo_path, send_event

    if not send_event(event):
        print(
            f"alttabber: no running instance listening on {fifo_path()}",
            file=sys.stderr,
        )
        return 1
    return 0


def main() -> int:
    argv = sys.argv[1:]
    if "--ipc" in argv:
        return _run_ipc(sys.argv)
    if argv == ["--daemon"]:
        # Explicit spelling of the default resident mode; keep Qt's argv clean.
        sys.argv = [sys.argv[0]]
    elif argv:
        from .core.cli import is_cli_invocation

        if is_cli_invocation(argv):
            from .core.cli import main as cli_main

            return cli_main(argv)

    if sys.platform.startswith("linux"):
        # Qt's tray portal resolves the app_id through the desktop database;
        # without this entry it logs "App info not found" and shows no tray
        # icon on Wayland. Must exist before QApplication starts.
        try:
            from .core.paths import logo_path
            from .platform.hyprland.launch_at_login import ensure_desktop_entry

            ensure_desktop_entry(logo_path())
        except Exception:
            pass

    from PySide6.QtWidgets import QApplication

    # Hyprland's app_id for our toplevels: window rules and the hotkey
    # provider both match on "alttabber".
    QApplication.setDesktopFileName("alttabber")
    app = QApplication(sys.argv)
    app.setApplicationName("Alt-Tabber")
    app.setQuitOnLastWindowClosed(False)  # stay resident via tray

    from .core.app import AltTabberApp
    from .core.config import ConfigError

    try:
        return AltTabberApp(app).start()
    except ConfigError as exc:
        print(f"alttabber: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
