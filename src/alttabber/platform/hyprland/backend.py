"""Hyprland backend helpers: hyprctl JSON queries, Lua eval, dispatchers.

A Wayland client cannot enumerate other clients or move focus itself. Every
window operation therefore goes through Hyprland's IPC (`hyprctl`), and every
global-hotkey / window-rule operation goes through the compositor's Lua config
state (`hyprctl eval`).

Hyprland 0.57 removed the legacy `hyprctl keyword bind` handler ("unknown
request"), so runtime binds use `hl.bind(...)` Lua snippets evaluated in the
compositor. Those live until a config reload; callers re-apply on
``configreloaded`` (see ``hotkeys.HyprlandHotkeyProvider``).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

_HYPRCTL = "hyprctl"


class HyprlandError(RuntimeError):
    """hyprctl failed or Hyprland is not reachable."""


def available() -> bool:
    """True when this process is running under Hyprland with hyprctl present.

    Checks both the environment marker Hyprland sets for its children and the
    binary itself, so importing the provider cannot fail on a non-Hyprland
    Linux session.
    """
    return bool(os.environ.get("HYPRLAND_INSTANCE_SIGNATURE")) and (
        shutil.which(_HYPRCTL) is not None
    )


def _run(*args: str, timeout: float = 2.0) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            [_HYPRCTL, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HyprlandError(f"hyprctl {' '.join(args)} failed: {exc}") from exc


def hyprctl_json(*args: str) -> object:
    """Run ``hyprctl -j ARGS`` and parse its JSON result.

    Returns ``{}`` when the compositor prints nothing (e.g. no active window),
    which is what ``hyprctl -j activewindow`` does for an empty workspace.
    """
    proc = _run("-j", *args)
    text = (proc.stdout or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        raise HyprlandError(f"hyprctl -j {' '.join(args)} returned invalid JSON") from exc


def dispatch_lua(expression: str) -> bool:
    """Run a Lua dispatcher expression (Hyprland >= 0.57 ``hyprctl dispatch``)."""
    proc = _run("dispatch", expression)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0 and not out.lower().startswith(("error", "warning"))


def dispatch_focus(selector: str) -> bool:
    """Focus a window by selector (``address:0x…``, ``class:…``, ...)."""
    return dispatch_lua(f"hl.dsp.focus({{ window = {lua_string(selector)} }})")


def dispatch_close(selector: str) -> bool:
    """Close a window by selector."""
    return dispatch_lua(f"hl.dsp.window.close({{ window = {lua_string(selector)} }})")


def eval_lua(code: str) -> bool:
    """Evaluate Lua in the compositor's config state (``hyprctl eval``)."""
    proc = _run("eval", code)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return proc.returncode == 0 and out != "" and not out.startswith("error")


def eval_expr(code: str) -> str | None:
    """Evaluate a Lua expression and return its printed value.

    Uses ``hyprctl repl`` (``eval`` only reports ``ok``). Returns None on
    error so callers can distinguish "unknown" from a false result.
    """
    proc = _run("repl", code)
    out = ((proc.stdout or "") + (proc.stderr or "")).strip()
    if proc.returncode != 0 or not out or out.startswith("error"):
        return None
    return out


def lua_string(value: str) -> str:
    """Quote ``value`` as a Lua double-quoted string literal."""
    escaped = (
        value.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
    )
    return f'"{escaped}"'


def hyprland_debug(msg: str) -> None:
    if os.environ.get("ALTTABBER_DEBUG_HYPRLAND") == "1":
        print(f"[alttabber hyprland] {msg}", file=sys.stderr, flush=True)
