"""Linux (XDG autostart) launch-at-login support.

Writes ``~/.config/autostart/alttabber.desktop`` pointing at this Python
environment. Autostart entries are honored by Hyprland via
``exec-once = …``-style session startup helpers (uwsm, hyprland-autoname,
systemd-xdg-autostart, …) or by the desktop session manager.
"""

from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path


def _data_home() -> Path:
    env = os.environ.get("XDG_DATA_HOME")
    return Path(env) if env else Path.home() / ".local" / "share"


def _autostart_path() -> Path:
    config_home = os.environ.get("XDG_CONFIG_HOME")
    base = Path(config_home) if config_home else Path.home() / ".config"
    return base / "autostart" / "alttabber.desktop"


def _command() -> str:
    """Command that starts the resident app in this environment."""
    return " ".join(
        shlex.quote(part)
        for part in (sys.executable, "-m", "alttabber")
        if part
    )


def desktop_entry_path() -> Path:
    return _data_home() / "applications" / "alttabber.desktop"


def ensure_desktop_entry(icon: Path | None = None) -> bool:
    """Install the .desktop file Qt's StatusNotifier/tray portal looks up.

    Without a desktop entry matching the Wayland app_id, Qt fails to register
    a tray item ("App info not found"). Rewrites only when content changes.
    """
    path = desktop_entry_path()
    icon_line = f"Icon={icon}\n" if icon is not None else ""
    content = (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Alt-Tabber\n"
        "Comment=Window switcher and launcher\n"
        f"Exec={_command()}\n"
        f"{icon_line}"
        "Terminal=false\n"
        "StartupWMClass=alttabber\n"
        "X-GNOME-UsesNotifications=true\n"
    )
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == content:
            return True
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    except OSError:
        return False
    return True


def is_launch_at_login() -> bool:
    return _autostart_path().is_file()


def set_launch_at_login(enabled: bool) -> bool:
    """Enable/disable the autostart entry. Returns success."""
    path = _autostart_path()
    if not enabled:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            return False
        return True
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            "[Desktop Entry]\n"
            "Type=Application\n"
            "Name=Alt-Tabber\n"
            f"Exec={_command()}\n"
            "Terminal=false\n"
            "X-GNOME-Autostart-enabled=true\n",
            encoding="utf-8",
        )
    except OSError:
        return False
    return True
