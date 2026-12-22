# Alt-Tabber on Hyprland (Wayland) — design

Goal: make the existing macOS app run natively on Hyprland: Alt+Tab app switcher,
Alt+\` per-app window switcher, Super+A launcher, MRU ordering, previews, tray,
settings, autostart. No Qt platform changes, no extra runtime dependencies.

## Constraints found on the target system (Hyprland 0.57.2)

| Constraint | Consequence |
|---|---|
| A Wayland client cannot register global hotkeys itself | The app installs Hyprland binds at runtime via `hyprctl eval` (Lua config API). |
| `hyprctl keyword bind …` no longer exists in 0.57 (`unknown request`) | Use the Lua API: `hl.bind(...)` / `hl.unbind(...)`; eval survives until a Hyprland config reload. |
| `org.freedesktop.portal.GlobalShortcuts` is not exposed by the portal backend here | Do not depend on it. |
| Bare-modifier release binds are hit by Hyprland's shadow pass once a chord using that modifier fires | Register them with `{ release = true, transparent = true, non_consuming = true, ignore_mods = true }`; verified against 0.57.2. |
| Wayland ignores `QWindow::move()` and absolute placement | Overlays rely on Hyprland window rules: `float`, `center`/`move`, `decorate=false`, `focus_on_activate=true`. |
| `grim -T <stableId>` captures a single foreign toplevel, including occluded windows and windows on hidden special workspaces | Previews use `hyprctl clients[].stableId` with `grim -T`; captures are serialized and retried because grim occasionally crashes on concurrent toplevel exports. `at`/`size` are only used for layout, never for previews. |

## Event path

```mermaid
flowchart LR
  key[Alt+Tab] --> bind[Hyprland Lua bind]
  bind -- "hl.exec_cmd" --> fifo["printf next > $XDG_RUNTIME_DIR/alttabber.fifo"]
  fifo --> server[Qt QSocketNotifier]
  server --> switcher[SwitcherController]
  alt[Alt release] --> rel[bind release=true, non_consuming=true]
  rel -- commit --> fifo
```

A FIFO is used instead of `alt-tabber --ipc` so a key press costs one shell
builtin, not a Python interpreter start (~60 ms), and writes stay ordered.

## Minimal bind code (what the app installs)

```lua
-- S: forward press, P: reverse press (chord is encoded in the event)
hl.bind("ALT + Tab", hl.dsp.exec_cmd("timeout 0.3 sh -c 'printf \'%s\\n\' \'S:Alt+Tab\' > /run/user/1000/alttabber.fifo'"),
        { repeating = true, description = "alttabber:S:Alt+Tab" })
hl.bind("ALT + SHIFT + Tab", hl.dsp.exec_cmd("…'P:Alt+Tab'…"), { repeating = true })

-- commit on modifier release; transparent is required: the regular shadow
-- pass would otherwise disable this bind after Alt+Tab fired.
hl.bind("ALT_L", hl.dsp.exec_cmd("…'C'…"),
        { release = true, transparent = true, non_consuming = true,
          ignore_mods = true, description = "alttabber:C" })
hl.bind("ALT_R", hl.dsp.exec_cmd("…'C'…"), { release = true, transparent = true,
        non_consuming = true, ignore_mods = true })

-- launcher: L:<chord>
hl.bind("SUPER + A", hl.dsp.exec_cmd("…'L:Super+A'…"), { description = "alttabber:L:Super+A" })
```

Escape is not a compositor bind: the overlay takes keyboard focus, so Qt
handles Escape, hides, and the later `C` event is ignored because the overlay
is no longer visible.

## Minimal window rule code

```lua
if _G.__alttabber_rules then
  for _, r in ipairs(_G.__alttabber_rules) do r:set_enabled(false) end
end
_G.__alttabber_rules = {
  hl.window_rule({ name = "alttabber-main", match = { class = "^alttabber$" },
                   float = true, center = true, decorate = false, no_shadow = true,
                   focus_on_activate = true }),
  hl.window_rule({ name = "alttabber-switcher",
                   match = { class = "^alttabber$", title = "^Alt-Tabber Switcher$" },
                   float = true, move = { "(monitor_w - window_w) * 0.5",
                                          "(monitor_h * 0.4) - (window_h * 0.5)" } }),
  -- Palette windows carry their design/position in the title:
  -- "Alt-Tabber Palette", "Alt-Tabber Palette Upper", or
  -- "Alt-Tabber Dock Left|Right|Top|Bottom".
  hl.window_rule({ name = "alttabber-palette-center",
                   match = { class = "^alttabber$", title = "^Alt-Tabber Palette$" },
                   move = { "(monitor_w - window_w) * 0.5",
                            "(monitor_h - window_h) * 0.5" } }),
  hl.window_rule({ name = "alttabber-dock-right",
                   match = { class = "^alttabber$", title = "^Alt-Tabber Dock Right$" },
                   move = { "(monitor_w - window_w)", "0" } }),
}
```

The app installs rules for the centered/upper palette and for all four dock
edges (`Alt-Tabber Dock Left`, `Right`, `Top`, `Bottom`). Wayland still
forbids client-side placement, so the dock edge is expressed as a Hyprland
`move` rule rather than `QWindow.move()`. Hyprland has no macOS-style menu bar
or Dock exclusive zones; the rules attach the dock to the monitor edge.

## Minimal Python mapping (module layout)

```python
# platform/hyprland/backend.py
def hyprctl_json(*args):                       # ["clients", "monitors", "activewindow"]
    out = subprocess.run(["hyprctl", "-j", *args], capture_output=True, text=True, timeout=2)
    return json.loads(out.stdout or "{}")

def dispatch_focus(selector):
    # Legacy `hyprctl dispatch focuswindow address:…` is gone in 0.57;
    # dispatch takes a Lua dispatcher object.
    return subprocess.run(["hyprctl", "dispatch",
                           f'hl.dsp.focus({{ window = "{selector}" }})'],
                          capture_output=True, timeout=2)

# Windows: Hyprland addresses are 64-bit and Qt Signal(int) marshals C ints,
# so the provider maps address -> stable small int (and back for dispatch).
window_id = provider._window_id(client["address"])
dispatch_focus(f"address:{provider._address(window_id)}")

# Apps: parse .desktop entries (Name, Exec, Icon), launch Exec with
# subprocess.Popen(..., start_new_session=True); resolve icon names to files.

# Hotkeys: one FIFO + QSocketNotifier; eval Lua bind strings on start/reload,
# unbind on stop; re-apply on Hyprland "configreloaded".
```

## Files

| File | Change |
|---|---|
| `platform/hyprland/{backend,windows,apps,hotkeys,ipc,rules,launch_at_login}.py` | new backend |
| `core/app.py` | pick Linux/Hyprland backend; fix `_show_palette` reload indirection; stop providers on quit |
| `core/switcher.py` | take focus on Wayland so Esc/Enter/click work; overlay title for rules |
| `core/settings.py` | launch-at-login on Linux (XDG autostart) |
| `__main__.py` | `--ipc EVENT` fallback; set Wayland app_id |
| `README.md`, `PLAN.md` | document Hyprland support |

## Verification (run on Hyprland 0.57.2)

1. `pytest`: 55 passed, including chord mapping, desktop entries, synthetic
   window ids, FIFO stale-file recovery and round trip.
2. Injected real key events with a throwaway virtual-keyboard tool:
   Alt+Tab showed the switcher focused above tiled windows; a second Tab
   changed the selection; releasing Alt activated it.
3. Alt+Shift+Tab produced the `P:` event and cycled backward.
4. Escape during a session hid the overlay and the Alt release did not
   activate anything.
5. Super+A opened the palette (super+key bind), Escape dismissed it back to the
   previously focused window; previews rendered from `grim`.
6. `close_window` on a disposable client dispatched the Lua close and the
   client disappeared.

## Known limitations

- Hotkeys are Hyprland-only (Sway/KDE/GNOME need their own providers).
- Reloading Hyprland's config drops runtime binds/rules; the app re-applies them
  when it receives `configreloaded` on the Hyprland event socket.
- Overlays open on the active monitor; Wayland forbids choosing an arbitrary
  monitor position from the client.
- Previews are screen-region crops (`grim`), so occluded portions show whatever
  is on top; Hyprland exposes no per-window screencopy.


## Quickshell integration and one-shot CLI

On a Quickshell desktop, Quickshell owns the bar, tray, launcher entries and
theme. Alt-Tabber is the switcher engine behind a small invocation contract:

```sh
alt-tabber --list windows --format jsonl
alt-tabber --list apps --query firefox --format jsonl
alt-tabber --show windows --format jsonl
printf 'one\ntwo\n' | alt-tabber --dmenu
```

- Exit codes: `0` selected, `1` cancelled (or no stdin candidates for
  `--dmenu`), `2` usage/error. Results go to stdout; diagnostics to stderr.
- `--list` is headless: it never imports Qt, never shows an overlay and never
  writes MRU state. `--show` and `--dmenu` are one-shot: no tray, desktop
  entry, FIFO or binds. Hyprland window rules for class `^alttabber$` are
  applied so the overlay floats/centers; the resident app owns clearing them.
- Selection records (`--format jsonl`):

| Mode | Record |
|---|---|
| window | `{"kind":"window","id":<int window_id>,"label":...,"app":...,"app_id":...,"detail":...}` |
| app | `{"kind":"app","id":<bundle_id or name>,"label":...,"path":...,"icon":...}` |
| dmenu | `{"kind":"dmenu","value":...}` |
| script mode | `{"kind":"mode","mode":<name>,"id":...,"label":...,"detail":...,"icon":...}` |

  `id` for windows is derived from the Hyprland client address with
  `blake2b`, so it is stable across Alt-Tabber processes (persisted MRU and
  one-shot invocations agree on which window an id means).

### Control socket (warm daemon)

The resident app listens on `$XDG_RUNTIME_DIR/alttabber.sock` (fallback
`/tmp/alttabber-<uid>.sock`). One JSON object per connection, newline
terminated; one JSON response line; the server closes the connection after
responding.

Request:

```json
{"cmd":"show","mode":"windows","query":""}
{"cmd":"ping"}
{"cmd":"shutdown"}
```

Response:

```json
{"ok":true,"selection":{"kind":"window","id":123,"label":"Docs","window_id":123}}
{"ok":false,"cancelled":true}
{"ok":false,"error":"busy"}
```

`mode` is `"all"`, `"apps"` or `"windows"`; `query` pre-fills the overlay
search field. `shutdown` asks the resident daemon to exit cleanly (used by
single-instance takeover and service restart). `alt-tabber --show <mode>` automatically uses this socket when a
daemon is running and `--no-daemon` / `--config` are not given, so the client
only prints the result. Quickshell can call the CLI via `Process` or talk to
the socket directly:

```qml
Process {
    command: ["alt-tabber", "--show", "windows", "--format", "jsonl"]
    stdout: StdioCollector {
        onStreamFinished: {
            if (this.text.trim().length === 0) return // cancelled (exit 1)
            const sel = JSON.parse(this.text)
            // sel.kind === "window": focus sel.window_id
            // sel.kind === "app": launch sel.path
            console.log(sel)
        }
    }
}
```

For a warm overlay without spawning the CLI, open a Unix socket in Quickshell
and send the `show` request above.

### Bind ownership and shell settings

By default the resident app installs its own Hyprland Lua binds and clears
them on exit. If Quickshell declares the binds instead, set:

```toml
show_tray = false
[hyprland]
install_binds = false
```

Alt-Tabber still starts the event FIFO (`$XDG_RUNTIME_DIR/alttabber.fifo`) and
accepts `--ipc`, so shell binds can send the same events
(`S:Alt+Tab`, `P:Alt+Tab`, `C`, `X`, `L:Super+A`; `next`, `prev`, `commit`,
`cancel` and `launcher` are accepted as aliases). Window rules for
Alt-Tabber's own surfaces stay managed by Alt-Tabber.

When Alt-Tabber does install binds, `install_binds = true`, each rebuild
reconciles only binds whose description starts with `alttabber:`: stale owned
binds from a crashed process or an older chord are unbound and the desired
set is registered once. Quickshell-owned binds (no `alttabber:` description)
are never touched. Hyprland's runtime binds disappear on a compositor config
reload; Alt-Tabber listens for `configreloaded` and re-registers its own set.

### Automatic theme matching

Hyprland has no single full palette; themes come from the shell/wallpaper
generator. With the default `[theme] source = "auto"` (and no explicit
`palette_file`), Alt-Tabber resolves the overlay palette on every overlay show:

1. The newest valid file matching `palette_candidates` plus the built-in list:
   `~/.config/quickshell/colors.{json,toml}`, `~/.config/quickshell/*/colors.{json,toml}`,
   `~/.config/quickshell/*/*/colors.{json,toml}`, `~/.cache/wal/colors.json`,
   `~/.config/wallust/colors.json`, `~/.cache/wallust/colors.json`,
   `~/.config/matugen/colors.{json,toml}`, `~/.cache/matugen/colors.{json,toml}`.
   All candidates are glob-expanded; the newest mtime wins, malformed files are
   skipped with a stderr warning.
2. If no palette file is found, `hyprctl -j getoption general:col.active_border`
   supplies the accent (`rgba(...)`, packed `AARRGGBB`, or gradients; transparent
   borders are ignored) on top of the built-in dark surface. The lookup is
   cached for 2 seconds.
3. Built-in defaults.

```toml
[theme]
palette_file = ""          # explicit file still wins over auto discovery
source = "auto"            # "auto" | "hyprland" | "none"
palette_candidates = ["~/.config/my-shell/colors.json"]
material = "solid"         # macOS: "glass" (default) for native glass/vibrancy
```

Supported files: TOML/JSON with direct overlay keys, matugen/Material aliases
(snake_case or camelCase, top-level or nested under `colors`/`scheme`), and
pywal/wallust JSON (`special.background`/`foreground` plus `color0..15`).
Quickshell does not define a standard theme-file contract; point
`palette_candidates` at whatever your shell generates if it is not one of the
paths above.

## External script modes (NDJSON stdio, protocol v1)

Any executable can be a mode. Configure it in `config.toml`:

```toml
[modes.hello]
command = ["python3", "/absolute/path/to/examples/modes/hello.py"]
```

or invoke a command directly:

```sh
alt-tabber --mode "python3 /path/to/examples/modes/hello.py" --format jsonl
alt-tabber --list modes
```

Protocol is one JSON object per line, UTF-8. Diagnostics go to stderr, protocol
to stdout.


1. Launcher sends:
   `{"type":"init","protocol":1,"query":"","multi_select":false}`
2. Mode replies:
   `{"type":"items","items":[{"id":"a","label":"Alpha","detail":"first","icon":"..."}],"filter":"local"}`
   `filter` is `"local"` (launcher filters) or `"mode"` (mode owns filtering).
   Item `id` may be a string or integer; `label` is required.
3. For `"mode"` filtering, launcher sends
   `{"type":"query","query":"alp","seq":1}` and the mode replies with a fresh
   `items` message (echo `seq` to drop stale async replies).
4. On selection, if the mode is still running, launcher sends
   `{"type":"activate","action":"default","id":"a","selected":["a"]}`.
   Mode replies `{"type":"result","ok":true}` (or `ok:false, error:"..."`) and
   may exit. If the mode exits right after its initial `items` message it is a
   list-only provider: no `activate` is sent and the selected record is printed.
5. Cancel sends `{"type":"cancel"}`; errors are `{"type":"error","error":"..."}`.

`--multi-select` marks items with Shift+Enter; `selected` carries every marked
id in list order and `activate.id` is the first. `--format jsonl` prints one
`mode` record per selected item; text format prints labels separated by
`--sep` (default newline). A missing executable, invalid JSON, malformed items,
protocol error, or non-zero activation exits `2` with a diagnostic on stderr.

## Operational trust

- **Single instance / takeover.** Starting the resident app while another
  unmanaged daemon answers on the control socket sends `shutdown` and waits for
  its clean exit (which clears owned binds and rules) before starting. The new
  process then owns the socket. If the old instance does not exit within 3 s,
  startup aborts with exit `1` instead of creating duplicate binds/trays. When
  the live instance was started by systemd socket activation, a manual
  `alt-tabber --daemon` does not fight the socket unit: it prints an instruction
  to run `systemctl --user restart alttabber.service` and exits `0`.
- **systemd supervision and socket activation.** `examples/alttabber.service`
  runs `alt-tabber --daemon` with `Restart=on-failure`; the paired
  `examples/alttabber.socket` hands the listening socket to the daemon through
  `LISTEN_FDS` (fd 3, matched by `LISTEN_FDNAMES=alttabber.sock`). The daemon
  adopts it without unlinking the systemd-owned path. Install both:

  ```sh
  mkdir -p ~/.config/systemd/user
  cp examples/alttabber.service examples/alttabber.socket ~/.config/systemd/user/
  systemctl --user daemon-reload
  systemctl --user enable --now alttabber.socket alttabber.service
  ```

- **Config schema.** `config.toml` carries `schema_version = 1` (absent means
  1 for older files). Loading a newer/unsupported schema or malformed `[modes]`
  raises a clear error and exits `2`; `--list`/CLI invocations stay side-effect
  free. `save_config` preserves `schema_version` and `[modes.*]`.
- **Hyprland re-registration.** Owned binds are reconciled by description
  prefix on startup/reload and removed on stop; `configreloaded` re-applies
  both binds and rules. None of this touches Quickshell-owned binds.

## Performance budgets and packaging

`scripts/bench.py` enforces budgets (also run by `tests/test_perf_budgets.py`):

| Metric | Budget | Current (this machine) |
|---|---:|---:|
| Cold `--help` / `--list modes` | 800 ms | ~65 ms |
| Cold offscreen dmenu picker process | 1500 ms | ~155 ms |
| Engine list, 10k windows, no query | 60 ms | ~10 ms |
| Engine fuzzy query, 10k windows | 150 ms | ~60 ms |
| Picker local filter, 10k items | 100 ms | ~25 ms |

Run `python scripts/bench.py [--json]` after changes; it exits non-zero when a
budget is missed. The man page is `man/alt-tabber.1`; install it with
`install -Dm644 man/alt-tabber.1 ~/.local/share/man/man1/alt-tabber.1`.
Packaging artifacts in-tree are the wheel/sdist built by `uv build`, the
systemd units, the man page, and the example mode/theme files.

### Overlay palette from the shell

Set `[theme] palette_file` to a TOML or JSON file to match the shell's colors
across palette, switcher and dmenu picker:

```toml
background = "rgba(16, 28, 35, 242)"
panel = "rgba(26, 38, 48, 235)"
field_bg = "rgba(16, 28, 35, 230)"
field_border = "rgba(47, 63, 74, 255)"
hover = "rgba(47, 63, 74, 160)"
separator = "rgba(47, 63, 74, 160)"
text = "#e6dccb"
muted = "#8b99a5"
accent = "#6fd0b8"
accent_text = "#070b0f"
```

Material/matugen key names (`surface`, `surface_container`, `on_surface`,
`on_surface_variant`, `primary`, `on_primary`, ...) are accepted too. The file
is re-read when the palette/switcher opens, and on config reload. A missing or
malformed file logs a warning and falls back to the built-in dark defaults.
