"""Hyprland HotkeyProvider: runtime Lua binds + FIFO events.

There is no client-side global-hotkey API on Wayland (and no
GlobalShortcuts portal on most Hyprland installs), so the app registers its
binds inside the compositor with ``hl.bind(...)`` via ``hyprctl eval``.
Each bind runs a one-line FIFO write; the resident app reads the FIFO and
drives the switchers.

Hold-to-cycle semantics map as:

* ``Alt + Tab``        -> FIFO ``S:Alt+Tab``  (trigger/cycle forward)
* ``Alt + Shift + Tab``-> FIFO ``P:Alt+Tab``  (trigger/cycle backward)
* releasing ``Alt_L/R``-> FIFO ``C``          (commit)
* Escape               -> handled by the focused overlay (Qt)

The modifier-release bind is ``non_consuming`` so a plain Alt press still
reaches the focused app (menus, AltGr, …). It fires even when Alt was part of
a chord because a one-key chord never triggers Hyprland's sub-chord
suppression (that only applies to chords with 2+ non-modifier keys).
"""

from __future__ import annotations

import os
import shlex
import socket
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QObject, QTimer, Signal

from ...backends.base import HotkeyProvider, SwitcherHandler
from .backend import (
    eval_expr,
    eval_lua,
    hyprctl_json,
    hyprland_debug,
    lua_string,
)
from .ipc import EventServer

_MOD_ALIASES = {
    "super": "SUPER",
    "cmd": "SUPER",
    "command": "SUPER",
    "meta": "SUPER",
    "alt": "ALT",
    "option": "ALT",
    "opt": "ALT",
    "ctrl": "CTRL",
    "control": "CTRL",
    "shift": "SHIFT",
}

# Canonical Hyprland modifier order (also used to dedupe key strings).
_MOD_ORDER = ("SUPER", "CTRL", "ALT", "SHIFT")

# Chord modifiers whose release commits the switcher. Shift only selects a
# direction, matching the macOS provider, which excludes it from the
# "modifiers held" set.
_COMMIT_KEYSYMS = {
    "ALT": (("Alt_L", "ALT_L"), ("Alt_R", "ALT_R")),
    "SUPER": (("Super_L", "SUPER_L"), ("Super_R", "SUPER_R")),
    "CTRL": (("Control_L", "CTRL_L"), ("Control_R", "CTRL_R")),
}

_KEY_TO_KEYSYM = {
    "tab": "Tab",
    "return": "Return",
    "enter": "KP_Enter",
    "space": "space",
    "escape": "Escape",
    "esc": "Escape",
    "backspace": "BackSpace",
    "delete": "Delete",
    "home": "Home",
    "end": "End",
    "pageup": "Prior",
    "pagedown": "Next",
    "up": "Up",
    "down": "Down",
    "left": "Left",
    "right": "Right",
    "`": "grave",
    "-": "minus",
    "=": "equal",
    "[": "bracketleft",
    "]": "bracketright",
    "\\": "backslash",
    ";": "semicolon",
    "'": "apostrophe",
    ",": "comma",
    ".": "period",
    "/": "slash",
}
for _f in range(1, 13):
    _KEY_TO_KEYSYM[f"f{_f}"] = f"F{_f}"


def _keysym_for(key: str) -> str:
    token = key.strip().lower()
    if token in _KEY_TO_KEYSYM:
        return _KEY_TO_KEYSYM[token]
    if len(token) == 1 and token.isalnum():
        return token.upper()
    raise ValueError(f"unsupported key for Hyprland: {key!r}")


@dataclass(frozen=True)
class ParsedChord:
    chord: str
    mods: tuple[str, ...]
    key: str  # Hyprland keysym name
    shift: bool

    @property
    def keys_string(self) -> str:
        return " + ".join([*self.mods, self.key])

    def with_shift(self) -> "ParsedChord | None":
        if self.shift:
            return None
        mods = [m for m in _MOD_ORDER if m in (*self.mods, "SHIFT")]
        return ParsedChord(self.chord, tuple(mods), self.key, True)

    def modifier_keysyms(self) -> list[str]:
        out: list[str] = []
        for mod in self.mods:
            if mod == "SHIFT":
                continue
            out.extend(xkb for xkb, _hl in _COMMIT_KEYSYMS.get(mod, ()))
        return out


def parse_chord(chord: str) -> ParsedChord:
    """Parse a portable chord (``Alt+Tab``) into Hyprland terms."""
    parts = [p.strip() for p in chord.split("+") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"hotkey chord needs a modifier: {chord!r}")
    mods: list[str] = []
    for tok in parts[:-1]:
        mod = _MOD_ALIASES.get(tok.lower())
        if mod is None:
            raise ValueError(f"unknown modifier: {tok!r}")
        if mod not in mods:
            mods.append(mod)
    key = _keysym_for(parts[-1])
    mods.sort(key=_MOD_ORDER.index)
    return ParsedChord(chord, tuple(mods), key, "SHIFT" in mods)


def _event_command(event: str, fifo: Path) -> str:
    """Shell command a Hyprland bind runs to write one FIFO event.

    ``timeout`` bounds the write so a bind left behind by a crashed instance
    cannot leave blocked shell processes when the FIFO has no reader.
    """
    script = f"printf '%s\\n' {shlex.quote(event)} > {shlex.quote(str(fifo))}"
    return f"timeout 0.3 sh -c {shlex.quote(script)}"


_MODMASKS = {"SHIFT": 1, "CTRL": 4, "ALT": 8, "SUPER": 64}
_DESCRIPTION_PREFIX = "alttabber:"


@dataclass
class _Binding:
    keys_string: str
    event: str
    flags: dict[str, object]
    ident: tuple[str, int, bool]  # (keysym, modmask, release)

    @property
    def modmask(self) -> int:
        parts = self.keys_string.split(" + ")
        mask = 0
        for mod in parts[:-1]:
            mask |= _MODMASKS.get(mod, 0)
        sided = {
            "ALT_L": "ALT", "ALT_R": "ALT",
            "SUPER_L": "SUPER", "SUPER_R": "SUPER",
            "CTRL_L": "CTRL", "CTRL_R": "CTRL",
            "SHIFT_L": "SHIFT", "SHIFT_R": "SHIFT",
        }
        if parts[-1] in sided:
            mask |= _MODMASKS[sided[parts[-1]]]
        return mask

    @property
    def release(self) -> bool:
        return bool(self.flags.get("release"))


_SIDED_KEYS = frozenset(
    {
        "ALT_L", "ALT_R",
        "SUPER_L", "SUPER_R",
        "CTRL_L", "CTRL_R",
        "SHIFT_L", "SHIFT_R",
    }
)


def _bind_keys_string(bind: dict) -> str:
    """Recover the ``hl.unbind`` key string for a compositor bind entry."""
    key = str(bind.get("key") or "")
    if key.upper() in _SIDED_KEYS:
        return key.upper()
    try:
        mask = int(bind.get("modmask") or 0)
    except (TypeError, ValueError):
        mask = 0
    mods = [mod for mod in _MOD_ORDER if mask & _MODMASKS[mod]]
    return " + ".join([*mods, key])


def _existing_own_bindings() -> list[tuple[tuple[str, int, bool], str]]:
    """Own binds already present in the compositor, with their unbind keys.

    Binds left behind by a crash or SIGKILL still point at the same FIFO, so
    re-registering them would double every keypress. Return both the bind
    ident and the key string needed to unbind stale ones on reconcile.
    """
    try:
        data = hyprctl_json("binds")
    except Exception:
        return []
    if not isinstance(data, list):
        return []
    out: list[tuple[tuple[str, int, bool], str]] = []
    for bind in data:
        description = str(bind.get("description") or "")
        if not description.startswith(_DESCRIPTION_PREFIX):
            continue
        try:
            ident = (
                str(bind.get("key", "")).upper(),
                int(bind.get("modmask") or 0),
                bool(bind.get("release")),
            )
        except (TypeError, ValueError):
            continue
        out.append((ident, _bind_keys_string(bind)))
    return out


def _lua_flag_value(value: object) -> str:
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, str):
        return lua_string(value)
    return str(value)


class _ConfigReloadWatcher(QObject):
    """Watch Hyprland's event socket for ``configreloaded``."""

    config_reloaded = Signal()

    def __init__(self) -> None:
        super().__init__()
        self._stop = threading.Event()
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        signature = os.environ.get("HYPRLAND_INSTANCE_SIGNATURE", "")
        runtime = os.environ.get("XDG_RUNTIME_DIR", "")
        if not signature or not runtime:
            return
        path = Path(runtime) / "hypr" / signature / ".socket2.sock"
        if not path.exists():
            return
        self._thread = threading.Thread(
            target=self._run, args=(path,), daemon=True, name="hyprland-events"
        )
        self._thread.start()

    def _run(self, path: Path) -> None:
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.connect(str(path))
        except OSError:
            return
        self._sock = sock
        try:
            stream = sock.makefile("r", encoding="utf-8", errors="ignore")
            while not self._stop.is_set():
                line = stream.readline()
                if not line:
                    break
                if line.startswith("configreloaded"):
                    self.config_reloaded.emit()
        except OSError:
            pass
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass


class HyprlandHotkeyProvider(HotkeyProvider):
    def __init__(
        self,
        server: EventServer | None = None,
        install_binds: bool = True,
    ) -> None:
        self._server = server or EventServer()
        self._install_binds = install_binds
        self._server.event_received.connect(self._on_event)
        self._discrete: dict[str, Callable[[], None]] = {}
        self._switchers: dict[str, tuple[ParsedChord, SwitcherHandler]] = {}
        self._active: tuple[str, SwitcherHandler] | None = None
        self._bound_keys: list[str] = []
        self._started = False
        self._watcher = _ConfigReloadWatcher()
        self._watcher.config_reloaded.connect(self._on_config_reloaded)

    # ---- registration ----

    def register(self, chord: str, callback) -> None:
        parsed = parse_chord(chord)
        self.unregister(chord)
        self._discrete[parsed.chord] = callback
        self._rebuild()

    def register_switcher(self, chord: str, handler: SwitcherHandler) -> None:
        parsed = parse_chord(chord)
        self.unregister(chord)
        self._switchers[parsed.chord] = (parsed, handler)
        self._rebuild()

    def unregister(self, chord: str) -> None:
        self._discrete.pop(chord, None)
        removed = self._switchers.pop(chord, None)
        if removed is not None and self._active is not None:
            if self._active[0] == chord:
                self._active = None
        self._rebuild()

    # ---- lifecycle ----

    def start(self) -> None:
        if self._started:
            return
        if not self._server.start():
            raise RuntimeError(
                "another Alt-Tabber instance already owns the keybind FIFO "
                f"({self._server.path})"
            )
        self._started = True
        self._watcher.start()
        if not self._install_binds:
            # The shell (e.g. Quickshell) declares the binds itself and
            # sends events to the FIFO or via --ipc; callbacks still work.
            return
        if not self._rebuild():
            print(
                "alttabber: could not register Hyprland keybinds; "
                "run with ALTTABBER_DEBUG_HYPRLAND=1 for details",
                file=sys.stderr,
            )

    def stop(self) -> None:
        if not self._started:
            return
        self._started = False
        self._unbind_all()
        self._active = None
        self._watcher.stop()
        self._server.stop()

    def _on_config_reloaded(self) -> None:
        # Dynamic binds, window rules, and the FIFO reader's Lua-visible
        # state survive a config reload only if re-applied.
        from . import rules

        rules.apply_rules()
        self._rebuild()

    # ---- event handling ----

    def _on_event(self, event: str) -> None:
        hyprland_debug(f"event {event!r} active={self._active[0] if self._active else None}")
        if event in ("C", "commit"):
            self._commit()
        elif event in ("X", "cancel"):
            self._cancel()
        elif event.startswith(("S:", "P:")):
            self._on_switcher_press(event[0] == "S", event[2:])
        elif event.startswith("L:"):
            if self._active is not None:
                self._cancel(callback=False)
            callback = self._discrete.get(event[2:])
            if callback is not None:
                callback()
        elif event in ("next", "prev"):
            # Friendly aliases for manually bound CLI events: drive the
            # app switcher (the first registered switcher).
            if self._switchers:
                if self._active is None:
                    first = next(iter(self._switchers))
                    self._on_switcher_press(event == "next", first)
                else:
                    self._on_switcher_press(event == "next", self._active[0])
        elif event == "launcher":
            if self._active is not None:
                self._cancel(callback=False)
            if self._discrete:
                callback = next(iter(self._discrete.values()))
                callback()

    def _on_switcher_press(self, forward: bool, chord: str) -> None:
        binding = self._switchers.get(chord)
        if binding is None:
            return
        _parsed, handler = binding
        if self._active is not None and self._active[0] == chord:
            hyprland_debug(f"cycle {_parsed.chord!r} forward={forward}")
            handler.on_cycle(not forward)
            return
        if self._active is not None:
            # Another switcher's chord: cancel the old session first.
            self._active[1].on_cancel()
        self._active = (chord, handler)
        handler.on_trigger(not forward)
        # A tap whose modifier was already released can deliver the commit
        # before the trigger (independent bind processes race). Check live
        # modifier state so the overlay cannot get stuck open.
        held = self._modifiers_held(_parsed)
        hyprland_debug(f"trigger/cycle {_parsed.chord!r} held={held}")
        if held is False and self._active is not None and self._active[0] == chord:
            QTimer.singleShot(30, self._commit)

    def _modifiers_held(self, parsed: ParsedChord) -> bool | None:
        keysyms = parsed.modifier_keysyms()
        if not keysyms:
            return True
        expr = " or ".join(
            f"hl.is_key_down({lua_string(k)})" for k in keysyms
        )
        result = eval_expr(f"return ({expr}) and true or false")
        if result is None:
            return None
        return result == "true"

    def _commit(self) -> None:
        if self._active is None:
            return
        handler = self._active[1]
        self._active = None
        handler.on_commit()

    def _cancel(self, callback: bool = True) -> None:
        if self._active is None:
            return
        handler = self._active[1]
        self._active = None
        if callback:
            handler.on_cancel()

    # ---- bind generation ----

    def _bindings(self) -> list[_Binding]:
        bindings: list[_Binding] = []
        claimed: set[str] = set()

        def add(keys: str, event: str, flags: dict[str, object] | None = None) -> None:
            if keys in claimed:
                return
            claimed.add(keys)
            all_flags = dict(flags or {})
            all_flags["description"] = f"{_DESCRIPTION_PREFIX}{event}"
            binding = _Binding(keys, event, all_flags, ("", 0, False))
            binding.ident = (keys.split(" + ")[-1].upper(), binding.modmask, binding.release)
            bindings.append(binding)

        # Discrete chords first: a launcher chord must win over a switcher's
        # optional Tab alias, never fire both.
        for chord in self._discrete:
            parsed = parse_chord(chord)
            add(parsed.keys_string, f"L:{parsed.chord}")

        for chord, (parsed, _handler) in self._switchers.items():
            add(parsed.keys_string, f"S:{parsed.chord}", {"repeating": True})
            reverse = parsed.with_shift()
            if reverse is not None:
                add(reverse.keys_string, f"P:{parsed.chord}", {"repeating": True})

        # Modifier release commits whichever switcher session is active.
        # Only the modifiers the configured switcher chords actually use:
        # every release bind owns its key string via hl.unbind on stop, so
        # avoiding unused modifiers keeps user binds (e.g. Super_L) intact.
        required_mods = {
            mod
            for parsed, _handler in self._switchers.values()
            for mod in parsed.mods
            if mod != "SHIFT"
        }
        for mod in _MOD_ORDER:
            if mod not in required_mods:
                continue
            for _xkb, hl_name in _COMMIT_KEYSYMS.get(mod, ()):
                add(
                    hl_name,
                    "C",
                    {
                        "release": True,
                        "non_consuming": True,
                        "ignore_mods": True,
                        # Hyprland's shadow pass would otherwise disable a
                        # bare-modifier release bind once a chord using that
                        # modifier has fired (the app-switcher case).
                        "transparent": True,
                    },
                )

        # Match the macOS provider: Tab/Shift+Tab cycles during a session
        # even when the switcher chord itself is not Tab. Only when the
        # modifiers + Tab are not already a real chord (default Alt+Tab is),
        # so the app switcher keeps priority.
        for chord, (parsed, _handler) in self._switchers.items():
            if parsed.key != "Tab":
                add(
                    " + ".join([*parsed.mods, "Tab"]),
                    f"S:{parsed.chord}",
                    {"repeating": True},
                )
                add(
                    " + ".join([*parsed.mods, "SHIFT", "Tab"]),
                    f"P:{parsed.chord}",
                    {"repeating": True},
                )
        return bindings

    def _bindings_lua(self, bindings: list[_Binding], unbind: list[str]) -> str:
        lines: list[str] = []
        if unbind:
            quoted = ", ".join(lua_string(k) for k in unbind)
            lines.append(f"for _, k in ipairs({{ {quoted} }}) do hl.unbind(k) end")
        for binding in bindings:
            flags = ""
            if binding.flags:
                parts = ", ".join(
                    f"{name} = {_lua_flag_value(value)}"
                    for name, value in binding.flags.items()
                )
                flags = f", {{ {parts} }}"
            command = _event_command(binding.event, self._server.path)
            lines.append(
                f"hl.bind({lua_string(binding.keys_string)}, "
                f"hl.dsp.exec_cmd({lua_string(command)}){flags})"
            )
        return "\n".join(lines)

    def _rebuild(self) -> bool:
        if not self._started or not self._install_binds:
            return True
        bindings = self._bindings()
        # Reconcile idempotently: unbind every bind carrying our ownership
        # description (including stale chords left by a crash or a config
        # change) plus keys we registered earlier, then register the desired
        # set once. Never touches binds owned by Quickshell or the user.
        existing = _existing_own_bindings()
        unbind: list[str] = []
        for _ident, keys_string in existing:
            if keys_string and keys_string not in unbind:
                unbind.append(keys_string)
        for keys_string in self._bound_keys:
            if keys_string and keys_string not in unbind:
                unbind.append(keys_string)
        code = self._bindings_lua(bindings, unbind)
        ok = eval_lua(code)
        if ok:
            self._bound_keys = [b.keys_string for b in bindings]
        else:
            from .backend import hyprland_debug

            hyprland_debug("hotkey registration failed")
        return ok

    def _unbind_all(self) -> None:
        if not self._bound_keys:
            return
        quoted = ", ".join(lua_string(k) for k in self._bound_keys)
        eval_lua(f"for _, k in ipairs({{ {quoted} }}) do hl.unbind(k) end")
        self._bound_keys = []
