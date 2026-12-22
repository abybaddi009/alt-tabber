"""Configuration loader: defaults merged with user config.toml override.

Shortcut bindings live here from day one so that platform hotkey providers can
read them uniformly.
"""

from __future__ import annotations

import shlex
import sys
from dataclasses import dataclass, field
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - py<3.11 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from .paths import config_file

SCHEMA_VERSION = 1


class ConfigError(ValueError):
    """Configuration file is unreadable, invalid, or from a newer schema."""


@dataclass
class ModeDef:
    """External script mode: an executable speaking the NDJSON mode protocol."""

    name: str
    command: list[str]


@dataclass
class HotkeyBindings:
    # Chord strings use a portable notation: modifiers joined by '+'.
    # Modifiers: Super, Ctrl, Alt (Option), Shift, Cmd (macOS command).
    # On macOS Alt == Option; the literal key follows the modifier list.
    launcher: str = "Super+A"
    app_switcher: str = "Alt+Tab"
    window_switcher: str = "Alt+`"


@dataclass
class PaletteConfig:
    # "modal": centered panel; "dock": panel attached to one screen edge.
    design: str = "modal"
    # Modal styles: "thumbnails" (results list + preview grid), "icons"
    # (icon grid), "small" (compact rows).
    style: str = "thumbnails"
    # Modal panel size tier.
    panel_size: str = "standard"
    # Modal vertical position: "center" or "upper" (upper third).
    position: str = "center"
    # Dock edge: "top", "bottom", "left" or "right".
    dock_side: str = "right"
    # Dock icon/text size tier.
    icon_size: str = "medium"
    # Maximum results shown in the launcher palette.
    max_results: int = 12
    # Open windows are ranked above unopened apps regardless of score.
    windows_first: bool = True
    # Restore the last search text (selected, so typing replaces it) until
    # the app quits. Never written to disk.
    remember_search: bool = False


PALETTE_DESIGNS = ("modal", "dock")
PALETTE_STYLES = ("thumbnails", "icons", "small")
PALETTE_PANEL_SIZES = ("compact", "standard", "large")
PALETTE_POSITIONS = ("center", "upper")
PALETTE_DOCK_SIDES = ("top", "bottom", "left", "right")
PALETTE_ICON_SIZES = ("small", "medium", "large")


SWITCHER_THEMES = ("default", "window_previews")


@dataclass
class SwitcherConfig:
    # Alt+Tab lists every window of every app as its own flat entry (with
    # real titles) instead of grouping by app. When False (default), Alt+Tab
    # shows one entry per app and Alt+` drills into that app's windows.
    expand_windows: bool = False
    # Show a live thumbnail of the currently-selected window/app while
    # cycling in the Alt+Tab / Alt+` overlay.
    show_previews: bool = True
    # Visual theme for the switcher overlay. "default": icon tiles plus one
    # large preview of the current selection. "window_previews": every
    # visible window is its own tile showing its own screenshot with the
    # title below (implies showing every window, not grouped by app).
    theme: str = "default"


SCREEN_PREFERENCES = ("active", "pointer")

# UI size tiers: scale tile/icon/text size in the launcher palette and
# switcher overlay. See src/alttabber/core/theme.py:UI_SIZE_SCALES.
UI_SIZES = ("small", "medium", "large")


THEME_MATERIALS = ("solid", "glass")
THEME_SOURCES = ("auto", "hyprland", "none")
THEME_APPEARANCES = ("system", "light", "dark")


@dataclass
class ThemeConfig:
    # Optional TOML/JSON overlay palette file (e.g. generated from the
    # desktop shell's theme). Empty keeps the built-in dark overlay colors.
    palette_file: str = ""
    # "solid": opaque overlay chrome everywhere. "glass": native macOS glass
    # (NSGlassEffectView Liquid Glass on macOS 26+, NSVisualEffectView
    # fallback) behind an appearance-adaptive translucent tint; falls back
    # to solid on other platforms, unsupported systems, or Reduce
    # Transparency. Defaults to glass on macOS, solid elsewhere.
    material: str = field(
        default_factory=lambda: "glass" if sys.platform == "darwin" else "solid"
    )
    # "light"/"dark" force that appearance for the app's own windows and the
    # built-in overlay colors; "system" follows macOS (dark overlays on other
    # platforms). Palette files keep their own colors.
    appearance: str = "system"
    # Automatic palette matching: "auto" discovers the newest valid shell/
    # wallpaper palette file (Quickshell, matugen, wallust, pywal) and then
    # falls back to Hyprland's active border accent; "hyprland" uses only the
    # border accent; "none" disables automatic matching (palette_file still
    # wins when set).
    source: str = "auto"
    # Extra palette file paths or globs searched before the built-in
    # candidate list. Empty uses only the built-in candidates.
    palette_candidates: list[str] = field(default_factory=list)


@dataclass
class HyprlandConfig:
    # When False, Alt-Tabber still serves the event FIFO and --ipc but does
    # not install its own Hyprland Lua keybinds, so a shell (Quickshell) can
    # own bind declarations. Window rules for Alt-Tabber's own surfaces are
    # still managed by Alt-Tabber.
    install_binds: bool = True


@dataclass
class Config:
    hotkeys: HotkeyBindings = field(default_factory=HotkeyBindings)
    palette: PaletteConfig = field(default_factory=PaletteConfig)
    switcher: SwitcherConfig = field(default_factory=SwitcherConfig)
    theme: ThemeConfig = field(default_factory=ThemeConfig)
    hyprland: HyprlandConfig = field(default_factory=HyprlandConfig)
    # Whether the resident app creates a tray icon. Disable when a desktop
    # shell (Quickshell) already provides the system tray.
    show_tray: bool = True
    # If True, alttabber quits when the tray is removed rather than staying resident.
    quit_on_tray_close: bool = False
    # If True, poll the frontmost window/app periodically and update MRU
    # ordering so the switcher/palette reflect external focus changes
    # (mouse clicks, native Cmd-Tab, Dock clicks). Paused while an overlay
    # is visible. Disable to reduce background AX polling.
    monitor_focus: bool = True
    # Which screen the launcher palette and switcher overlay open on: "active"
    # (the screen the window last occupied, falling back to the primary
    # screen) or "pointer" (the screen currently under the mouse cursor).
    screen_preference: str = "active"
    # UI size tier: scales tile/icon/text size in the palette overview grid
    # and the Alt-Tab switcher. One of UI_SIZES.
    ui_size: str = "small"
    # Window-title substrings to hide from the switcher, palette, and overview.
    # Case-insensitive: a window is hidden if its title contains any entry.
    # Useful for the internal helper "windows" some toolkits register (e.g.
    # Eclipse/SWT's "PartRenderingEngine's limbo" shell that backs DBeaver).
    # Empty by default -- users add their own entries via Settings.
    excluded_window_titles: list[str] = field(default_factory=list)
    # Version of the on-disk config schema. Written by save_config; a newer
    # major version is refused rather than partially interpreted.
    schema_version: int = SCHEMA_VERSION
    # External script modes, keyed by mode name (``alt-tabber --mode NAME``).
    modes: dict[str, ModeDef] = field(default_factory=dict)


def _parse_mode_command(name: str, raw: object) -> list[str]:
    if isinstance(raw, str):
        try:
            command = shlex.split(raw)
        except ValueError as exc:
            raise ConfigError(f"modes.{name}.command: {exc}") from exc
    elif isinstance(raw, list) and all(isinstance(part, str) for part in raw):
        command = list(raw)
    else:
        raise ConfigError(
            f"modes.{name}.command must be a string or an array of strings"
        )
    if not command:
        raise ConfigError(f"modes.{name}.command must not be empty")
    return command


def load_config(path: Path | None = None) -> Config:
    """Load configuration: start from defaults, overlay user config.toml."""
    cfg = Config()
    path = path or config_file()
    if not path.exists():
        return cfg
    try:
        with path.open("rb") as fh:
            data = tomllib.load(fh)
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"could not read {path}: {exc}") from exc
    return _merge(cfg, data)


def _merge(cfg: Config, data: dict) -> Config:
    version = data.get("schema_version", SCHEMA_VERSION)
    if isinstance(version, bool) or not isinstance(version, int):
        raise ConfigError("schema_version must be an integer")
    if version != SCHEMA_VERSION:
        if version > SCHEMA_VERSION:
            raise ConfigError(
                f"config schema_version {version} is newer than supported "
                f"({SCHEMA_VERSION}); upgrade Alt-Tabber"
            )
        raise ConfigError(
            f"unsupported config schema_version {version} "
            f"(supported: {SCHEMA_VERSION})"
        )
    cfg.schema_version = version

    hk = data.get("hotkeys")
    if isinstance(hk, dict):
        if "launcher" in hk:
            cfg.hotkeys.launcher = str(hk["launcher"])
        if "app_switcher" in hk:
            cfg.hotkeys.app_switcher = str(hk["app_switcher"])
        if "window_switcher" in hk:
            cfg.hotkeys.window_switcher = str(hk["window_switcher"])

    pal = data.get("palette")
    if isinstance(pal, dict):
        if "design" in pal and str(pal["design"]) in PALETTE_DESIGNS:
            cfg.palette.design = str(pal["design"])
        if "style" in pal and str(pal["style"]) in PALETTE_STYLES:
            cfg.palette.style = str(pal["style"])
        elif "overview_enabled" in pal:
            # Legacy switch: thumbnails off becomes the Small style.
            if not bool(pal["overview_enabled"]):
                cfg.palette.style = "small"
        if "panel_size" in pal and str(pal["panel_size"]) in PALETTE_PANEL_SIZES:
            cfg.palette.panel_size = str(pal["panel_size"])
        if "position" in pal and str(pal["position"]) in PALETTE_POSITIONS:
            cfg.palette.position = str(pal["position"])
        if "dock_side" in pal and str(pal["dock_side"]) in PALETTE_DOCK_SIDES:
            cfg.palette.dock_side = str(pal["dock_side"])
        if "icon_size" in pal and str(pal["icon_size"]) in PALETTE_ICON_SIZES:
            cfg.palette.icon_size = str(pal["icon_size"])
        if "max_results" in pal:
            cfg.palette.max_results = int(pal["max_results"])
        if "windows_first" in pal:
            cfg.palette.windows_first = bool(pal["windows_first"])
        if "remember_search" in pal:
            cfg.palette.remember_search = bool(pal["remember_search"])
        # Legacy "overview_columns" is intentionally ignored.

    sw = data.get("switcher")
    if isinstance(sw, dict):
        if "expand_windows" in sw:
            cfg.switcher.expand_windows = bool(sw["expand_windows"])
        if "show_previews" in sw:
            cfg.switcher.show_previews = bool(sw["show_previews"])
        if "theme" in sw and str(sw["theme"]) in SWITCHER_THEMES:
            cfg.switcher.theme = str(sw["theme"])

    if "quit_on_tray_close" in data:
        cfg.quit_on_tray_close = bool(data["quit_on_tray_close"])
    if "show_tray" in data:
        cfg.show_tray = bool(data["show_tray"])

    theme = data.get("theme")
    if isinstance(theme, dict):
        if "palette_file" in theme:
            cfg.theme.palette_file = str(theme["palette_file"])
        if "material" in theme and str(theme["material"]) in THEME_MATERIALS:
            cfg.theme.material = str(theme["material"])
        if (
            "appearance" in theme
            and str(theme["appearance"]) in THEME_APPEARANCES
        ):
            cfg.theme.appearance = str(theme["appearance"])
        if "source" in theme and str(theme["source"]) in THEME_SOURCES:
            cfg.theme.source = str(theme["source"])
        candidates = theme.get("palette_candidates")
        if isinstance(candidates, list):
            cfg.theme.palette_candidates = [
                str(path).strip()
                for path in candidates
                if isinstance(path, str) and path.strip()
            ]
    hypr = data.get("hyprland")
    if isinstance(hypr, dict) and "install_binds" in hypr:
        cfg.hyprland.install_binds = bool(hypr["install_binds"])
    if "monitor_focus" in data:
        cfg.monitor_focus = bool(data["monitor_focus"])

    if "screen_preference" in data and str(data["screen_preference"]) in SCREEN_PREFERENCES:
        cfg.screen_preference = str(data["screen_preference"])
    if "ui_size" in data and str(data["ui_size"]) in UI_SIZES:
        cfg.ui_size = str(data["ui_size"])
    if isinstance(data.get("excluded_window_titles"), list):
        cfg.excluded_window_titles = [
            str(t) for t in data["excluded_window_titles"] if str(t).strip()
        ]

    modes = data.get("modes")
    if modes is not None and not isinstance(modes, dict):
        raise ConfigError("modes must be a table")
    if isinstance(modes, dict):
        for name, spec in modes.items():
            if not isinstance(name, str) or not name.strip():
                raise ConfigError("mode names must be non-empty strings")
            raw_command = spec.get("command") if isinstance(spec, dict) else spec
            cfg.modes[name] = ModeDef(
                name=name,
                command=_parse_mode_command(name, raw_command),
            )
    return cfg


def save_config(cfg: Config, path: Path | None = None) -> None:
    """Write ``cfg`` to ``config.toml`` (creating the directory)."""
    path = path or config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        "# Alt-Tabber configuration. Edit and use Reload config from the tray.",
        "",
        f"schema_version = {int(cfg.schema_version)}",
        f"quit_on_tray_close = {'true' if cfg.quit_on_tray_close else 'false'}",
        f"show_tray = {'true' if cfg.show_tray else 'false'}",
        f"monitor_focus = {'true' if cfg.monitor_focus else 'false'}",
        f'screen_preference = {_toml_str(cfg.screen_preference)}',
        f'ui_size = {_toml_str(cfg.ui_size)}',
        "excluded_window_titles = ["
        + ", ".join(_toml_str(t) for t in cfg.excluded_window_titles)
        + "]",
        "",
        "[hotkeys]",
        f'launcher = {_toml_str(cfg.hotkeys.launcher)}',
        f'app_switcher = {_toml_str(cfg.hotkeys.app_switcher)}',
        f'window_switcher = {_toml_str(cfg.hotkeys.window_switcher)}',
        "",
        "[palette]",
        f'design = {_toml_str(cfg.palette.design)}',
        f'style = {_toml_str(cfg.palette.style)}',
        f'panel_size = {_toml_str(cfg.palette.panel_size)}',
        f'position = {_toml_str(cfg.palette.position)}',
        f'dock_side = {_toml_str(cfg.palette.dock_side)}',
        f'icon_size = {_toml_str(cfg.palette.icon_size)}',
        f"max_results = {int(cfg.palette.max_results)}",
        f"windows_first = {'true' if cfg.palette.windows_first else 'false'}",
        f"remember_search = {'true' if cfg.palette.remember_search else 'false'}",
        "",
        "[switcher]",
        f"expand_windows = {'true' if cfg.switcher.expand_windows else 'false'}",
        f"show_previews = {'true' if cfg.switcher.show_previews else 'false'}",
        f'theme = {_toml_str(cfg.switcher.theme)}',
        "",
        "[theme]",
        f'palette_file = {_toml_str(cfg.theme.palette_file)}',
        f'material = {_toml_str(cfg.theme.material)}',
        f'appearance = {_toml_str(cfg.theme.appearance)}',
        f'source = {_toml_str(cfg.theme.source)}',
        "palette_candidates = ["
        + ", ".join(_toml_str(p) for p in cfg.theme.palette_candidates)
        + "]",
        "",
        "[hyprland]",
        f"install_binds = {'true' if cfg.hyprland.install_binds else 'false'}",
        "",
    ]
    if cfg.modes:
        for name, mode in cfg.modes.items():
            lines.extend(
                [
                    f"[modes.{_toml_str(name)}]",
                    "command = ["
                    + ", ".join(_toml_str(part) for part in mode.command)
                    + "]",
                    "",
                ]
            )
    path.write_text("\n".join(lines))


def _toml_str(s: str) -> str:
    """Quote a string for TOML (basic strings, escaping backslashes)."""
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'
