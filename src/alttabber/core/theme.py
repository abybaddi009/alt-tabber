"""Shared UI theme tokens, derived from the system palette.

Any window that draws its own chrome (rather than relying on native Qt
widget styling) should pull its colors from :class:`Tokens` instead of
hardcoding hex values, so every window in the app tracks the same accent
color and (where applicable) the same light/dark appearance.

Overlay surfaces (launcher palette, switcher, dmenu picker) can import colors
from a shell-provided theme file (for example a Quickshell/matugen, pywal or
wallust palette), either explicitly via ``[theme] palette_file`` or through
automatic discovery. When no complete palette file exists under Hyprland, the
active border color is used as the accent on top of the built-in dark surface.

On macOS, overlays default to the native glass material (``[theme]
material = "glass"``): a translucent tint over AppKit's ``NSGlassEffectView``
(Liquid Glass, macOS 26+) or ``NSVisualEffectView`` fallback. The default
palette follows the system Light/Dark appearance, and
:func:`glass_overlay_palette` computes the lower-alpha tint from the resolved
palette.

The defaults below keep the original fixed dark "vibrant" surface.
"""

from __future__ import annotations

import glob
import json
import os
import re
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Iterable

from PySide6.QtGui import QPainter, QPalette
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QStyle, QStyleOption


# Shared overlay geometry: one outer sheet, with selections nested inside it.
OVERLAY_RADIUS = 22
SELECTION_RADIUS = 10


class Tokens:
    def __init__(self) -> None:
        pal = QApplication.palette()
        self.dark = pal.color(QPalette.Window).lightness() < 128
        self.accent = pal.color(QPalette.Highlight).name()
        self.accent_text = pal.color(QPalette.HighlightedText).name()
        if self.dark:
            self.card_bg = "rgba(255,255,255,6%)"
            self.card_border = "rgba(255,255,255,10%)"
            self.separator = "rgba(255,255,255,9%)"
            self.sidebar_bg = "rgba(0,0,0,14%)"
            self.hover = "rgba(255,255,255,8%)"
            self.hover_border = "rgba(255,255,255,25%)"
            self.muted = "#98989d"
        else:
            self.card_bg = "#ffffff"
            self.card_border = "rgba(0,0,0,8%)"
            self.separator = "rgba(0,0,0,8%)"
            self.sidebar_bg = "rgba(0,0,0,4%)"
            self.hover = "rgba(0,0,0,5%)"
            self.hover_border = "rgba(0,0,0,20%)"
            self.muted = "#6e6e73"


@dataclass(frozen=True)
class OverlayPalette:
    """Colors for frameless overlay surfaces (palette, picker).

    ``accent``/``accent_text`` default to None, meaning "use the system Qt
    highlight colors from :class:`Tokens`". A palette file may set them to
    match the desktop shell instead.
    """

    background: str = "rgba(24,24,27,242)"
    panel: str = "rgba(24,24,27,235)"
    field_bg: str = "rgba(255,255,255,10%)"
    field_border: str = "rgba(255,255,255,15%)"
    hover: str = "rgba(255,255,255,12%)"
    separator: str = "rgba(255,255,255,10%)"
    text: str = "#e5e7eb"
    muted: str = "#9ca3af"
    accent: str | None = None
    accent_text: str | None = None


# Default light-appearance surface used on macOS when the system is in Light
# mode. Dark mode keeps ``OverlayPalette()`` (the built-in dark surface).
LIGHT_OVERLAY_PALETTE = OverlayPalette(
    background="rgba(246,246,248,242)",
    panel="rgba(255,255,255,235)",
    field_bg="#ffffff",
    field_border="rgba(0,0,0,15%)",
    hover="rgba(0,0,0,7%)",
    separator="rgba(0,0,0,9%)",
    text="#1d1d1f",
    muted="#6e6e73",
)


# Accepted palette-file keys, including common Material/matugen names (both
# snake_case and camelCase) so a shell-generated palette can be used without
# hand-editing.
_PALETTE_ALIASES: dict[str, tuple[str, ...]] = {
    "background": ("background", "base", "bg"),
    "panel": ("panel", "surface", "surface_container", "card", "surfaceContainer"),
    "field_bg": (
        "field_bg",
        "field",
        "surface_container_high",
        "surfaceContainerHigh",
    ),
    "field_border": ("field_border", "border", "outline"),
    "hover": (
        "hover",
        "surface_container_highest",
        "surfaceContainerHighest",
    ),
    "separator": ("separator", "outline_variant", "outlineVariant"),
    "text": ("text", "foreground", "on_surface", "fg", "onSurface"),
    "muted": (
        "muted",
        "on_surface_variant",
        "subtext",
        "onSurfaceVariant",
    ),
    "accent": ("accent", "primary"),
    "accent_text": ("accent_text", "on_primary", "onPrimary"),
}

_PALETTE_FIELDS = frozenset(_PALETTE_ALIASES)

# Palette files written by common Wayland wallpaper/theme generators. The
# most recently modified existing file wins, so switching wallpaper updates
# the overlay without editing config. Users can add paths/globs in
# ``[theme] palette_candidates``.
DEFAULT_PALETTE_CANDIDATES: tuple[str, ...] = (
    "~/.config/quickshell/colors.json",
    "~/.config/quickshell/colors.toml",
    "~/.config/quickshell/*/colors.json",
    "~/.config/quickshell/*/colors.toml",
    "~/.config/quickshell/*/*/colors.json",
    "~/.config/quickshell/*/*/colors.toml",
    "~/.cache/wal/colors.json",
    "~/.config/wallust/colors.json",
    "~/.cache/wallust/colors.json",
    "~/.config/matugen/colors.json",
    "~/.config/matugen/colors.toml",
    "~/.cache/matugen/colors.json",
    "~/.cache/matugen/colors.toml",
)

_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_COLOR_SPEC_RE = re.compile(
    r"rgba?\([^)]*\)|0x[0-9a-fA-F]+|#[0-9a-fA-F]{3,8}|\b[0-9a-fA-F]{6,8}\b"
)


def _clamp_byte(value: float | int) -> int:
    return max(0, min(255, int(round(value))))


def _parse_color_spec(spec: str) -> tuple[int, int, int, int] | None:
    """Parse a CSS/Hyprland color string into ``(r, g, b, a)``.

    Supports ``#RRGGBB``/``#RRGGBBAA``, CSS ``rgb()``/``rgba()`` decimals,
    Hyprland's packed ``rgba(RRGGBBAA)``/``rgb(RRGGBB)``, and Hyprland's bare
    ``AARRGGBB``/``0xAARRGGBB`` form. Returns ``None`` for unknown syntax.
    """
    s = (spec or "").strip()
    if not s:
        return None
    lower = s.lower()
    if lower.startswith(("rgb(", "rgba(")):
        start = s.find("(")
        end = s.find(")", start + 1)
        if start < 0 or end < 0:
            return None
        inner = s[start + 1 : end].strip()
        if "," in inner:
            parts = [p.strip() for p in inner.split(",")]
            if len(parts) not in (3, 4):
                return None
            try:
                r = _clamp_byte(float(parts[0]))
                g = _clamp_byte(float(parts[1]))
                b = _clamp_byte(float(parts[2]))
            except ValueError:
                return None
            a = 255
            if len(parts) == 4:
                token = parts[3]
                try:
                    if token.endswith("%"):
                        a = _clamp_byte(float(token[:-1]) * 2.55)
                    else:
                        val = float(token)
                        a = _clamp_byte(val * 255 if 0.0 <= val <= 1.0 else val)
                except ValueError:
                    return None
            return r, g, b, a
        # Hyprland legacy packed form: rgb(33ccff) / rgba(33ccffee).
        compact = inner.replace("#", "").strip()
        if not _HEX_RE.fullmatch(compact) or len(compact) not in (6, 8):
            return None
        if len(compact) == 6:
            return (
                int(compact[0:2], 16),
                int(compact[2:4], 16),
                int(compact[4:6], 16),
                255,
            )
        return (
            int(compact[0:2], 16),
            int(compact[2:4], 16),
            int(compact[4:6], 16),
            int(compact[6:8], 16),
        )
    if lower.startswith("0x"):
        s = s[2:]
    elif s.startswith("#"):
        s = s[1:]
        if len(s) in (3, 4):
            s = "".join(ch * 2 for ch in s)
        if not _HEX_RE.fullmatch(s):
            return None
        if len(s) == 6:
            return (
                int(s[0:2], 16),
                int(s[2:4], 16),
                int(s[4:6], 16),
                255,
            )
        if len(s) == 8:
            # CSS #RRGGBBAA: alpha last.
            return (
                int(s[0:2], 16),
                int(s[2:4], 16),
                int(s[4:6], 16),
                int(s[6:8], 16),
            )
        return None
    if not _HEX_RE.fullmatch(s):
        return None
    if len(s) == 6:
        return (
            int(s[0:2], 16),
            int(s[2:4], 16),
            int(s[4:6], 16),
            255,
        )
    if len(s) == 8:
        # Hyprland packed AARRGGBB: alpha first.
        return (
            int(s[2:4], 16),
            int(s[4:6], 16),
            int(s[6:8], 16),
            int(s[0:2], 16),
        )
    if len(s) <= 2:
        try:
            value = int(s, 16)
        except ValueError:
            return None
        if value == 0:
            return (0, 0, 0, 0)
        if len(s) == 1:
            value *= 17
        return (value, value, value, 255)
    return None


def _with_alpha(spec: str, alpha: float) -> str:
    """Return ``spec`` as ``rgba(r,g,b,a)`` with the given 0..1 alpha."""
    parsed = _parse_color_spec(spec)
    if parsed is None:
        return spec
    r, g, b, _old_alpha = parsed
    return f"rgba({r},{g},{b},{_clamp_byte(alpha * 255)})"


def _contrast_text(spec: str | None, fallback: str = "#ffffff") -> str:
    parsed = _parse_color_spec(spec or "")
    if parsed is None:
        return fallback
    r, g, b, _a = parsed
    luminance = (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0
    return "#000000" if luminance > 0.55 else "#ffffff"


def _spec_is_light(spec: str | None) -> bool:
    """Whether a color spec is light enough to need dark foreground chrome."""
    parsed = _parse_color_spec(spec or "")
    if parsed is None:
        return False
    r, g, b, _a = parsed
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0 > 0.55


def _spec_is_dark(spec: str | None) -> bool:
    """Whether a color spec parsed successfully and is dark (low luminance)."""
    parsed = _parse_color_spec(spec or "")
    if parsed is None:
        return False
    r, g, b, _a = parsed
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255.0 <= 0.55


def _system_prefers_light() -> bool:
    """True when macOS (or Qt) is in a light appearance."""
    app = QApplication.instance()
    if app is not None:
        try:
            scheme = app.styleHints().colorScheme()
        except Exception:
            scheme = None
        if scheme == Qt.ColorScheme.Light:
            return True
        if scheme == Qt.ColorScheme.Dark:
            return False
    if sys.platform == "darwin":
        try:
            import AppKit  # type: ignore

            ns_app = AppKit.NSApp
            if ns_app is not None:
                name = str(ns_app.effectiveAppearance().name())
                if "Dark" in name:
                    return False
                if "Aqua" in name or "Light" in name:
                    return True
        except Exception:
            pass
    return False


def apply_app_appearance(config) -> None:
    """Force Light/Dark app-wide per ``[theme] appearance``, or follow the system.

    On macOS Qt sets the application's native appearance too, so glass and the
    Settings window match the overlay colors.
    """
    app = QApplication.instance()
    if app is None:
        return
    scheme = {
        "light": Qt.ColorScheme.Light,
        "dark": Qt.ColorScheme.Dark,
    }.get(config.theme.appearance, Qt.ColorScheme.Unknown)
    app.styleHints().setColorScheme(scheme)


def default_overlay_palette(appearance: str = "system") -> OverlayPalette:
    """Built-in default palette for ``appearance``.

    "system" follows macOS Light/Dark; other platforms keep the historical
    dark overlay surface.
    """
    if appearance == "light" or (
        appearance != "dark"
        and sys.platform == "darwin"
        and _system_prefers_light()
    ):
        return LIGHT_OVERLAY_PALETTE
    return OverlayPalette()


def parse_hyprland_accent(value: str) -> str | None:
    """Extract an opaque ``#rrggbb`` accent from a Hyprland gradient string.

    Handles gradients (``rgba(...) rgba(...) 45deg``), packed legacy values,
    and ``general:col.active_border`` gradient output. Transparent stops are
    skipped; ``None`` means no usable color was present.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    for match in _COLOR_SPEC_RE.finditer(value):
        parsed = _parse_color_spec(match.group(0))
        if parsed is None:
            continue
        r, g, b, a = parsed
        if a == 0:
            continue
        return f"#{r:02x}{g:02x}{b:02x}"
    return None


def hyprland_accent_palette(
    accent: str | None, base: OverlayPalette | None = None
) -> OverlayPalette:
    """``base`` (default: the dark surface) with the Hyprland border accent."""
    base = base or OverlayPalette()
    if not accent:
        return base
    return replace(
        base,
        accent=accent,
        accent_text=_contrast_text(accent, fallback="#ffffff"),
    )


def _read_palette_data(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if path.suffix.lower() == ".json":
        data = json.loads(text)
    else:
        try:
            import tomllib
        except ModuleNotFoundError:  # pragma: no cover - py<3.11
            import tomli as tomllib  # type: ignore[no-redef]

        data = tomllib.loads(text)
    if not isinstance(data, dict):
        raise ValueError("palette file must contain a mapping")
    return data


def _values_from_mappings(mappings: list[dict[str, Any]]) -> dict[str, str]:
    values: dict[str, str] = {}
    for field, aliases in _PALETTE_ALIASES.items():
        for mapping in mappings:
            if not isinstance(mapping, dict):
                continue
            for key in aliases:
                raw = mapping.get(key)
                if isinstance(raw, str) and raw.strip():
                    values[field] = raw.strip()
                    break
            if field in values:
                break
    return values


def _is_pywal_like(data: dict[str, Any]) -> bool:
    for key in ("colors", "special"):
        table = data.get(key)
        if isinstance(table, dict) and any(
            isinstance(name, str) and re.fullmatch(r"color\d+", name)
            for name in table
        ):
            return True
    if isinstance(data.get("special"), dict) and (
        "background" in data["special"] or "foreground" in data["special"]
    ):
        return True
    return any(
        isinstance(name, str) and re.fullmatch(r"color\d+", name) for name in data
    )


def _values_pywal(data: dict[str, Any]) -> dict[str, str]:
    colors = data.get("colors") if isinstance(data.get("colors"), dict) else {}
    special = data.get("special") if isinstance(data.get("special"), dict) else {}

    def lookup(name: str) -> str | None:
        for table in (colors, special, data):
            if not isinstance(table, dict):
                continue
            value = table.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None

    background = lookup("background") or lookup("color0")
    foreground = lookup("foreground") or lookup("color7")
    accent = (
        lookup("color4")
        or lookup("color2")
        or lookup("color6")
        or lookup("color5")
        or lookup("color1")
    )
    muted = lookup("color8") or lookup("color7") or foreground
    values: dict[str, str] = {}
    if background:
        values["background"] = background
        values["panel"] = lookup("color0") or background
        values["field_bg"] = lookup("color0") or background
    if foreground:
        values["text"] = foreground
    if muted:
        values["muted"] = muted
    border = lookup("color8") or lookup("color7") or muted
    if border:
        values["field_border"] = _with_alpha(border, 0.38)
    hover = lookup("color8") or lookup("color7")
    if hover:
        values["hover"] = _with_alpha(hover, 0.20)
        values["separator"] = _with_alpha(hover, 0.22)
    if accent:
        values["accent"] = accent
        values["accent_text"] = _contrast_text(
            accent, fallback=background or "#ffffff"
        )
    return values


def _normalize_palette_data(data: dict[str, Any]) -> dict[str, str]:
    # Existing format: top-level keys or a nested [overlay]/"overlay" table.
    overlay = data.get("overlay")
    if isinstance(overlay, dict):
        return _values_from_mappings([overlay])
    if _is_pywal_like(data):
        return _values_pywal(data)
    mappings: list[dict[str, Any]] = [data]
    for key in ("colors", "scheme", "palette"):
        nested = data.get(key)
        if isinstance(nested, dict):
            mappings.append(nested)
    return _values_from_mappings(mappings)


def load_overlay_palette(path: str | Path) -> OverlayPalette:
    """Load an :class:`OverlayPalette` from a TOML or JSON theme file.

    Accepts direct overlay keys, matugen/Material names, and pywal/wallust
    generated JSON (including nested ``colors``/``special`` tables). Raises
    OSError/ValueError when the file is missing or malformed so the caller
    can warn and fall back to defaults.
    """
    data = _read_palette_data(Path(path).expanduser())
    values = _normalize_palette_data(data)
    return OverlayPalette(**{k: v for k, v in values.items() if k in _PALETTE_FIELDS})


@dataclass(frozen=True)
class PaletteResolution:
    """Resolved overlay palette plus where it came from (diagnostics/tests)."""

    palette: OverlayPalette
    source: str = "default"


def _expand_candidates(patterns: Iterable[str]) -> list[Path]:
    entries: list[tuple[float, int, Path]] = []
    seen: set[str] = set()
    order = 0
    for pattern in patterns:
        if not isinstance(pattern, str):
            continue
        raw = pattern.strip()
        if not raw:
            continue
        expanded = os.path.expanduser(os.path.expandvars(raw))
        if any(ch in expanded for ch in "*?["):
            matches = glob.glob(expanded, recursive=True)
        else:
            matches = [expanded]
        for match in matches:
            path = Path(match)
            try:
                if not path.is_file():
                    continue
                resolved = path.resolve()
                mtime = resolved.stat().st_mtime
            except OSError:
                continue
            key = str(resolved)
            if key in seen:
                continue
            seen.add(key)
            entries.append((-mtime, order, path))
            order += 1
    entries.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in entries]


def _hyprland_accent() -> str | None:
    if not sys.platform.startswith("linux"):
        return None
    try:
        from ..platform.hyprland.theme import accent_color

        return accent_color()
    except Exception:
        return None


def resolve_overlay_palette(config) -> PaletteResolution:
    """Resolve the overlay palette for ``config``.

    Order:
    1. Explicit ``[theme] palette_file`` (errors fall back to defaults).
    2. ``source = "auto"``: newest valid file from ``palette_candidates`` plus
       built-in Quickshell/matugen/wallust/pywal locations, then Hyprland's
       active border accent on the built-in dark surface.
    3. ``source = "hyprland"``: active border accent only.
    4. ``source = "none"`` or no match: built-in defaults.
    """
    theme_cfg = getattr(config, "theme", None)
    appearance = getattr(theme_cfg, "appearance", "system")
    palette_file = getattr(theme_cfg, "palette_file", "") or ""
    if palette_file:
        try:
            return PaletteResolution(
                load_overlay_palette(palette_file), f"file:{palette_file}"
            )
        except Exception as exc:
            print(
                f"alttabber: could not load theme palette {palette_file!r}: {exc}",
                file=sys.stderr,
            )
            return PaletteResolution(default_overlay_palette(appearance), "default")

    source = str(getattr(theme_cfg, "source", "auto") or "auto").lower()
    if source not in ("auto", "hyprland", "none"):
        source = "auto"
    if source == "none":
        return PaletteResolution(default_overlay_palette(appearance), "default")

    if source == "auto":
        custom = getattr(theme_cfg, "palette_candidates", None) or []
        patterns = [*list(custom), *DEFAULT_PALETTE_CANDIDATES]
        for path in _expand_candidates(patterns):
            try:
                return PaletteResolution(
                    load_overlay_palette(path), f"file:{path}"
                )
            except Exception as exc:
                print(
                    f"alttabber: could not load theme palette {str(path)!r}: {exc}",
                    file=sys.stderr,
                )

    accent = _hyprland_accent()
    if accent:
        return PaletteResolution(
            hyprland_accent_palette(accent, default_overlay_palette(appearance)),
            "hyprland",
        )
    return PaletteResolution(default_overlay_palette(appearance), "default")


def overlay_palette_from_config(config) -> OverlayPalette:
    """Resolve the overlay palette for ``config`` (defaults on any error)."""
    return resolve_overlay_palette(config).palette


# ---------------------------------------------------------------------------
# Glass material helper (macOS native blur is installed by platform/macos/glass)
# ---------------------------------------------------------------------------


def glass_overlay_palette(palette: OverlayPalette) -> OverlayPalette:
    """Adapt ``palette`` for text and fills sitting directly on native glass.

    Regular Liquid Glass already adapts per pixel to whatever is behind it, so
    ``background`` is only a hint of the palette's hue; a stronger tint would
    flatten the glass. Text gets maximum contrast because the glass can reach
    mid-gray over an opposite-colored window.
    """
    light = _spec_is_dark(palette.text)
    text = palette.text
    if not light and text == OverlayPalette().text:
        text = "#ffffff"
    return replace(
        palette,
        background=_with_alpha(palette.background, 0.08),
        panel=_with_alpha(palette.panel, 0.05),
        field_bg=_with_alpha(palette.field_bg, 0.10),
        field_border=_with_alpha(palette.field_border, 0.12 if light else 0.26),
        hover=_with_alpha(palette.hover, 0.10 if light else 0.12),
        separator=_with_alpha(palette.separator, 0.14 if light else 0.22),
        text=text,
        muted=_with_alpha(text, 0.85),
    )


def scrollbar_style(ov: OverlayPalette) -> str:
    """Stylesheet for a slim, trackless scroll bar that suits the glass."""
    return (
        "QScrollBar:vertical{background:transparent;border:none;width:6px;margin:0;}"
        f"QScrollBar::handle:vertical{{background:{ov.separator};"
        "border-radius:3px;min-height:24px;}"
        "QScrollBar::add-line:vertical,QScrollBar::sub-line:vertical{height:0;}"
        "QScrollBar::add-page:vertical,QScrollBar::sub-page:vertical{background:none;}"
        "QScrollBar:horizontal{background:transparent;border:none;height:6px;margin:0;}"
        f"QScrollBar::handle:horizontal{{background:{ov.separator};"
        "border-radius:3px;min-width:24px;}"
        "QScrollBar::add-line:horizontal,QScrollBar::sub-line:horizontal{width:0;}"
        "QScrollBar::add-page:horizontal,QScrollBar::sub-page:horizontal{background:none;}"
    )


def paint_styled_background(widget) -> None:
    """Paint ``widget``'s own stylesheet background; call from ``paintEvent``.

    Qt skips this for ``WA_TranslucentBackground`` windows even when
    ``WA_StyledBackground`` is set, which would drop the overlay's base tint.
    """
    option = QStyleOption()
    option.initFrom(widget)
    painter = QPainter(widget)
    widget.style().drawPrimitive(QStyle.PE_Widget, option, painter, widget)
    painter.end()


def glass_enabled_for(config) -> bool:
    """True when config requests glass and native macOS vibrancy is usable."""
    material = getattr(getattr(config, "theme", None), "material", "solid")
    if material != "glass" or sys.platform != "darwin":
        return False
    try:
        from ..platform.macos.glass import should_enable

        return bool(should_enable(material))
    except Exception:
        return False


# ---------------------------------------------------------------------------
# UI size tiers: multipliers applied to base tile/icon/text sizes in the
# launcher palette (src/alttabber/core/palette.py) and the switcher overlay
# (src/alttabber/core/switcher.py). "small" is the historical default sizing.
# Keep in sync with UI_SIZES in config.py.
UI_SIZE_SCALES = {
    "small": 1.0,
    "medium": 1.2,
    "large": 1.4,
}


def ui_scale(level: str) -> float:
    """Return the scale factor for a UI size tier (falls back to 1.0)."""
    return UI_SIZE_SCALES.get(level, 1.0)
