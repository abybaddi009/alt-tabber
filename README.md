<p align="center">
  <img src="assets/logo.png" alt="Alt-Tabber logo" width="240">
</p>

<h1 align="center">Alt-Tabber</h1>

<p align="center">The window switcher macOS and Hyprland should have shipped with.</p>

---

<p align="center">
  <img src="assets/switcher-hero.png" alt="Alt-Tabber switcher in action">
</p>

macOS's built-in `Cmd+Tab` is a 20-year-old row of blurry icons. It can't show
minimized windows, can't preview what you're switching to, can't let you pick a
*specific* window of an app, and forgets what you used last the moment you log
out. **Alt-Tabber fixes all of it** — and hands you a fuzzy-search launcher in the same
app, with every shortcut rebindable.

* **Option+Tab app switcher** — hold Option, Tab to cycle, release to commit.
  Same gesture you already know, but with **MRU ordering that persists across
  restarts**, live window previews, and Shift+Tab to cycle backward.
* **Option+` per-app window switcher** — cycle just the windows of the app
  you're in and raise the exact one you want. Minimized windows are *not*
  silently hidden the way they are in the stock switcher.
* **Command+A launcher** — a keystroke opens a fuzzy palette of every open
  window *and* every installed app. Type a few letters, hit Enter, and the
  window is raised or the app launched. Open windows rank above apps you
  haven't started yet, and the palette shares the switcher's MRU recency —
  what you raised last ranks first in both.
* **Live previews** — watch a thumbnail of the window you're about to land on,
  or switch to the Window Previews theme where every window is its own
  screenshot tile.
* **Rebind everything** — the Settings window *captures* the actual key combo
  you press, so the binding always works first try. No typos, no guesswork.
  Changes apply instantly — no restart needed.
* **Stays out of your way** — lives quietly in the menu bar, feels instant, and
  **Launch at login** is a checkbox away.

Cross-platform by design: macOS and Linux/Hyprland today, Windows next.

## Get started

```sh
uv run alt-tabber
```

On first launch, grant **Accessibility** and **Screen Recording** permission
when macOS asks, then restart Alt-Tabber. Accessibility lets Alt-Tabber raise and switch
windows; Screen Recording lets it read window titles and show live previews.

### Linux (Hyprland)

Alt-Tabber runs natively on Hyprland 0.57+ (Wayland). The compositor owns
global hotkeys, so the app registers its binds as Hyprland Lua keybinds at
startup and removes them on quit. Window rules make the palette and switcher
float above your tiled windows; no `hyprland.conf` edits are needed.

Dependencies: Hyprland, Python 3.12+, and a `grim` build with foreign-toplevel
capture (`-T`, used to screenshot individual windows) for live previews.
Install and run:

```sh
uv sync
uv run alt-tabber
```

Defaults are Super+A (launcher), Alt+Tab (app switcher) and Alt+\` (window
switcher); rebind them in Settings and the new chords replace the old binds
immediately. Alt-Tabber owns the configured switcher chords while it runs and
releases them when it exits. It also installs
`~/.local/share/applications/alttabber.desktop` (the tray portal needs an
app id) and offers **Launch at login** via `~/.config/autostart`.
For supervision and restart-on-crash, install the user service and socket
units in `examples/` (`systemctl --user enable --now alttabber.socket
alttabber.service`). The socket unit hands `$XDG_RUNTIME_DIR/alttabber.sock` to
the daemon via systemd socket activation; starting a second resident instance
takes over the first cleanly instead of duplicating binds or tray icons.
Config files carry `schema_version = 1`; unknown newer versions are refused.

#### Quickshell and the one-shot CLI

On Hyprland, Quickshell is usually the shell (bar, tray, launcher, theme).
Alt-Tabber can run alongside it as the switcher engine instead of duplicating
the shell:

```sh
alt-tabber --list windows --format jsonl      # headless candidates (no Qt, no overlay)
alt-tabber --show windows --format jsonl      # show once; prints the selection
printf 'one\ntwo\n' | alt-tabber --dmenu     # dmenu-style picker; prints the chosen line
```

Exit codes are `0` selected, `1` cancelled, `2` usage/error. Stdout carries only
results; diagnostics go to stderr. One-shot invocations do not create the
tray, desktop entry, FIFO or hotkey binds. `--show` forwards to a live resident
instance over `$XDG_RUNTIME_DIR/alttabber.sock` when one is running (warm
overlay), and falls back to a one-shot overlay otherwise. `--dmenu` supports
`--multi-select` (Shift+Enter marks, Enter accepts), `--query`, `--sep` and
`--format jsonl`.

For a Quickshell-owned shell:

```toml
# ~/.config/alttabber/config.toml
show_tray = false
[hyprland]
install_binds = false   # declare binds in Quickshell; it sends events to the FIFO
[theme]
palette_file = "~/.config/alttabber/quickshell-palette.toml"
```

`palette_file` accepts TOML or JSON (`background`, `panel`, `text`, `muted`,
`accent`, `accent_text`, `field_bg`, `field_border`, `hover`, `separator`, plus
matugen names such as `surface`, `on_surface` and `primary`) and applies to the
palette, switcher, dmenu picker and script-mode picker.

Without an explicit file, `[theme] source = "auto"` (the default) matches the
desktop automatically: it picks the newest valid palette file from Quickshell,
matugen, wallust or pywal locations (plus any `palette_candidates` paths/globs),
and if none exist it uses Hyprland's active border color as the accent on the
built-in dark surface. `source = "hyprland"` restricts matching to the border
accent; `source = "none"` disables discovery. See `HYPRLAND.md` for the exact
search list and formats.

On macOS, overlays use the native glass material by default (**Glass overlay
surfaces** in Settings, `[theme] material = "glass"`): macOS 26+ renders with
`NSGlassEffectView` (Liquid Glass) and older versions fall back to
`NSVisualEffectView` vibrancy, with a translucent tint that follows the system
Light/Dark appearance. Set `[theme] material = "solid"` to disable glass. It
respects macOS Reduce Transparency and falls back to the solid palette when
glass is unavailable. See `examples/quickshell-palette.toml` and `HYPRLAND.md` for the
socket protocol and Quickshell bind snippet.

**Appearance** in Settings (`[theme] appearance = "system"`, `"light"` or
`"dark"`) follows the system or forces one look for the overlays and the
Settings window. Palette files keep their own colors.

#### Script modes

Any executable can provide candidates and handle the selected action over
newline-delimited JSON stdio. Configure a name or pass a command directly:

```toml
[modes.hello]
command = ["python3", "/path/to/examples/modes/hello.py"]
```

```sh
alt-tabber --mode hello --format jsonl
alt-tabber --mode "python3 /path/to/examples/modes/hello.py"
alt-tabber --list modes
```

Modes declare `"filter":"local"` (launcher filters) or `"filter":"mode"`
(launcher sends `query` events). On selection, a running mode receives an
`activate` message with the selected id(s) and replies `result`; a mode that
exits after printing items acts as a list-only provider. Multi-select uses
Shift+Enter. See `examples/modes/hello.py` and `HYPRLAND.md` for the full
protocol, lifecycle and exit codes.

Performance budgets are enforced with `python scripts/bench.py` (run by the
test suite), and the manual page is `man/alt-tabber.1`.

## Make it yours

Every shortcut, theme, and behavior lives in the Settings window — no config
files to hand-edit. Pick between the **Default** theme (icons plus a live
preview of your selection) and **Window Previews** (every window shown as its
own thumbnail), choose whether Alt+Tab lists apps or every individual window,
and re-record any hotkey by simply pressing the new combo.

### Palette settings

The **Palette** section in Settings controls the Command+A launcher. Changes
apply immediately.

| Setting | Choices (default bold) | Shown for |
|---|---|---|
| Design | **Modal**, Dock | Always |
| Style | **Thumbnails**, Icons, Small | Modal |
| Panel size | Compact, **Standard**, Large | Modal |
| Position | **Center**, Upper third | Modal |
| Side | Top, Bottom, Left, **Right** | Dock |
| Icon size | Small, **Medium**, Large | Dock |
| Maximum results | Number, **12** | Always |
| Result order | **Windows first**, Best match first | Always |
| Remember last search | On, **Off** | Always |

The default **Modal / Thumbnails** design is the centered panel with a result
list and thumbnail grid. **Icons** shows a grid of app icons with window
titles, and **Small** shows one compact row per result. Both list windows and
apps and do not capture previews. **Dock** attaches the panel to one screen
edge: Left/Right show a vertical list, while Top/Bottom show a horizontal row
with the selected item's full title beside the search box. The dock appears
only while the launcher is open and slides in from its edge (skipped when
Reduce Motion is on).

**Remember last search** restores the previous query selected so typing
replaces it. It lasts until Alt-Tabber quits and is never saved to disk.
An explicit initial query (for example `--query`) takes priority.

Older config files still load: the removed `palette.overview_enabled = false`
becomes `style = "small"`, and the removed `palette.overview_columns` value is
ignored. Palette keys live under `[palette]` in `config.toml`; see
`examples/config.toml`.

## Tests

The suite uses pytest (install the test extras once):

```sh
uv pip install -e ".[test]"
```

Run the tests (the offscreen Qt platform lets them run headless):

```sh
QT_QPA_PLATFORM=offscreen uv run pytest
```
