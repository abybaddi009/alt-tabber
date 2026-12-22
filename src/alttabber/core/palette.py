"""Launcher palette: frameless, centered overview window.

Three-section layout inspired by KDE's Present Windows overview:

::

    ┌──────────────────────────────────────────────────────┐
    │  🔍  Search windows and applications…                 │  ← search field
    ├──────────────────────────────────────────────────────┤
    │  ▸ Safari — GitHub                                    │
    │  ▸ Notes — Meeting                                    │  ← results list
    │  ▸ Xcode                                              │   (compact, fuzzy)
    ├──────────────────────────────────────────────────────┤
    │  ┌────────┐ ┌────────┐ ┌────────┐ ┌────────┐ ┌────┐  │
    │  │ thumb  │ │ thumb  │ │ thumb  │ │ thumb  │ │ ..  │  │  ← overview
    │  │ title  │ │ title  │ │ title  │ │ title  │ │     │  │   grid fills
    │  └────────┘ └────────┘ └────────┘ └────────┘ └────┘  │   all remaining
    │  ┌────────┐ ┌────────┐                               │   space; tiles
    │  │ thumb  │ │ thumb  │                               │   shrink to fit
    │  │ title  │ │ title  │                               │   (no scrolling)
    │  └────────┘ └────────┘                               │
    └──────────────────────────────────────────────────────┘

The window is a compact panel centered on the screen. Typing filters both the result list
and the thumbnail grid. Thumbnails shrink so all open windows are visible
at once — no scrolling needed. Enter activates the selected list result;
clicking a thumbnail activates that window directly.
"""

from __future__ import annotations

import math
import sys

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QFontMetrics, QIcon, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from ..backends.base import AppProvider, WindowProvider
from .config import Config
from .matcher import Result, match
from .mru import MRUTracker, WindowMRUTracker
from .previews import PreviewService
from .screens import target_screen
from .sources import load_sources
from .switcher import (
    _cached_scaled_icon,
    _FlowContainer,
    _ItemWidget,
    _WindowEntry,
)
from .theme import (
    OverlayPalette,
    Tokens,
    OVERLAY_RADIUS,
    SELECTION_RADIUS,
    glass_enabled_for,
    scrollbar_style,
    glass_overlay_palette,
    paint_styled_background,
    overlay_palette_from_config,
    ui_scale,
)


# ---------------------------------------------------------------------------
# Overview grid
# ---------------------------------------------------------------------------


# Palette window size at the "small" UI size; larger tiers scale it up.
_PALETTE_W = 900
_PALETTE_H = 560

# Default (maximum) tile dimensions. Tiles shrink below these to fit.
_MAX_PREVIEW_W = 220
_MAX_PREVIEW_H = 138
# Tile chrome: margins + title row height.
_TILE_MARGIN = 20  # left+right margins (6+6) + padding
_TILE_TITLE_H = 32  # title row + spacing
_TILE_W_OVERHEAD = 20
_TILE_H_OVERHEAD = 42
_TILE_GAP = 16
# Margins the overview's own container adds around the tile grid; kept in
# sync with the ``set_margins()`` call in ``_OverviewGrid.__init__`` so the
# available-space math below matches what actually gets laid out.
_CONTAINER_MARGIN = 14


# When the preferred UI size can't fit every tile, chrome and gaps shrink in
# steps down to this scale before previews go below their readable minimum.
_MIN_TILE_SCALE = 0.7


def _fit_tiles(
    n_entries: int, avail_w: int, avail_h: int, scale: float, min_pw: int
) -> tuple[int, int] | None:
    """Largest ``(preview_w, preview_h)`` that fits every tile, or ``None``.

    Uses the same rounding as ``_ItemWidget`` and the grid's spacing, so a
    size returned here fits when laid out for real.
    """
    aspect = _MAX_PREVIEW_W / _MAX_PREVIEW_H
    w_overhead = round(_TILE_W_OVERHEAD * scale)
    h_overhead = round(_TILE_H_OVERHEAD * scale)
    gap = int(_TILE_GAP * scale)
    best: tuple[int, int] | None = None
    for cols in range(1, n_entries + 1):
        rows = math.ceil(n_entries / cols)
        pw = (avail_w - gap * (cols - 1)) // cols - w_overhead
        ph = (avail_h - gap * (rows - 1)) // rows - h_overhead
        if pw <= 0 or ph <= 0:
            continue
        # Shrink the looser side to keep the preview aspect ratio.
        pw = min(pw, int(ph * aspect), int(_MAX_PREVIEW_W * scale))
        ph = min(ph, int(pw / aspect), int(_MAX_PREVIEW_H * scale))
        if pw >= min_pw and ph > 0 and (best is None or pw > best[0]):
            best = (pw, ph)
    return best


def _compute_tile_size(
    n_entries: int, avail_w: int, avail_h: int, scale: float = 1.0
) -> tuple[int, int, float]:
    """Return ``(preview_w, preview_h, tile_scale)`` so all tiles fit.

    ``tile_scale`` is ``scale`` unless there are too many windows for it, in
    which case it drops toward ``_MIN_TILE_SCALE``.
    """
    if n_entries <= 0 or avail_w <= 0 or avail_h <= 0:
        return int(_MAX_PREVIEW_W * scale), int(_MAX_PREVIEW_H * scale), scale
    tile_scale = scale
    while True:
        fit = _fit_tiles(n_entries, avail_w, avail_h, tile_scale, int(64 * tile_scale))
        if fit is not None:
            return (*fit, tile_scale)
        if tile_scale <= _MIN_TILE_SCALE:
            break
        tile_scale = max(_MIN_TILE_SCALE, tile_scale - 0.1)
    fit = _fit_tiles(n_entries, avail_w, avail_h, tile_scale, 1)
    return (*(fit or (48, 30)), tile_scale)


class _OverviewGrid(QWidget):
    """A wrapping grid of window thumbnail tiles that shrink to fit.

    Reuses :class:`_FlowContainer` and :class:`_ItemWidget` from the
    switcher so the tiles look identical to the ``window_previews``
    theme. Tiles are sized so all entries fit within the available area
    without scrolling.
    """

    activate_window = Signal(int)  # window_id
    close_window = Signal(int)  # window_id

    def __init__(
        self,
        scale: float = 1.0,
        overlay: OverlayPalette | None = None,
    ) -> None:
        super().__init__()
        self._overlay = overlay or OverlayPalette()
        self._entries: list[_WindowEntry] = []
        self._previews: dict[int, QPixmap] = {}
        self._scale = scale
        # window_id -> tile, kept across rebuilds so filtering as the user
        # types reuses existing tiles instead of destroying and
        # reconstructing every one (each construction re-scales pixmaps and
        # builds a widget tree, which was the actual per-keystroke cost).
        self._tile_cache: dict[int, _ItemWidget] = {}
        self._tile_size: tuple[int, int, float] | None = None
        self._placeholders: dict[str | None, QPixmap] = {}
        # Hover-driven highlighting is gated behind an explicit arm so a
        # tile that merely renders under an already-stationary cursor
        # doesn't light up on its own; only an actual mouse move after the
        # palette opens arms it (see PaletteWindow.eventFilter). Fixes the
        # spurious highlight on show plus the follow-on where moving the
        # mouse wouldn't re-highlight.
        self._hover_armed = False
        self._container = _FlowContainer()
        self._container.setObjectName("overviewBox")
        self._container.setStyleSheet(
            "#overviewBox{background:transparent;}"
        )
        margin = int(_CONTAINER_MARGIN * scale)
        gap = int(_TILE_GAP * scale)
        self._container.set_margins(margin, margin, margin, margin)
        self._container.set_spacing(gap, gap)

        # The grid is centered as a whole in the available area, the way
        # KDE's Present Windows centers thumbnails in open space rather
        # than pinning them to a corner.
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._container, stretch=1, alignment=Qt.AlignCenter)

        # Ignored, not Expanding: the grid is sized from this widget, so its
        # current size must not become a minimum that holds the widget open
        # (and pushes the results list) when tiles need to shrink.
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay != self._overlay:
            self._tile_cache = {}  # tiles bake in their colors
        self._overlay = overlay
        self._container.setStyleSheet(
            "#overviewBox{background:transparent;}"
        )

    def set_scale(self, scale: float) -> None:
        """Update the UI size scale and re-layout tiles.

        Used by :class:`PaletteWindow` to apply a live ``ui_size`` config
        change (Settings dialog save, no app restart) on the next show.
        """
        if scale == self._scale:
            return
        self._scale = scale
        margin = int(_CONTAINER_MARGIN * scale)
        gap = int(_TILE_GAP * scale)
        self._container.set_margins(margin, margin, margin, margin)
        self._container.set_spacing(gap, gap)
        self._relayout()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._relayout()

    def relayout(self) -> None:
        """Force a re-layout using the widget's current allocated size.

        Public so callers can request a fresh layout pass right after the
        host window is resized, since the very first ``resizeEvent`` can
        race with populating the grid on initial show.
        """
        self._relayout()

    def _relayout(self) -> None:
        if not self._entries:
            return
        # Compute the space actually available to the tile grid from this
        # widget's own allocated geometry -- *not* from ``self._container``,
        # whose size is a function of its own tiles (it self-sizes to its
        # content, then this call centers it). Reading the container's size
        # here would create a feedback loop where tiles are sized off of a
        # previous, usually much smaller, layout pass -- the root cause of
        # thumbnails rendering tiny and clustered instead of filling the
        # overview area.
        margin = int(_CONTAINER_MARGIN * self._scale)
        avail_w = self.width() - margin * 2
        avail_h = self.height() - margin * 2
        if avail_w <= 0 or avail_h <= 0:
            return
        pw, ph, tile_scale = _compute_tile_size(
            len(self._entries), avail_w, avail_h, self._scale
        )
        gap = int(_TILE_GAP * tile_scale)
        self._container.set_spacing(gap, gap)
        # The container subtracts its own margins from this width.
        self._rebuild_tiles(pw, ph, tile_scale, self.width())

    def set_entries(
        self,
        entries: list[_WindowEntry],
        previews: dict[int, QPixmap] | None = None,
    ) -> None:
        # ``is None``, not ``or``: an empty dict is falsy, and swapping the
        # caller's (still-filling) preview cache for a fresh {} would hide
        # previews that arrive after the grid was populated.
        self._entries = list(entries)
        self._previews = previews if previews is not None else {}
        self._relayout()

    def set_previews(self, previews: dict[int, QPixmap]) -> None:
        """Swap in an updated preview map and refresh affected tiles.

        Tiles whose pixmap didn't change are reused (see the signature
        check in ``_rebuild_tiles``), so only newly-arrived previews cost a
        tile rebuild.
        """
        self._previews = previews
        self._relayout()

    def clear(self) -> None:
        self._entries = []
        self._previews = {}
        self._tile_cache = {}
        self._tile_size = None
        self._container.clear()

    def is_empty(self) -> bool:
        return len(self._entries) == 0

    def highlight_window(self, window_id: int | None) -> None:
        """Highlight the thumbnail tile matching ``window_id``.

        Clears any previous highlight. Used by the palette window to
        mirror the results-list selection onto the overview grid as the
        user navigates with the arrow keys.
        """
        for i in range(self._container.count()):
            tile = self._container.tile(i)
            if not isinstance(tile, _ItemWidget):
                continue
            e = getattr(tile, "_window_entry", None)
            wid = e.window_id if e is not None else None
            tile.set_selected(wid == window_id)

    def set_hover_armed(self, armed: bool) -> None:
        """Enable/disable hover-driven highlighting.

        Disarmed on palette show so a tile rendering under a stationary
        cursor doesn't light up; armed on the first real mouse move so
        subsequent hovers highlight as expected. Keyboard-driven
        ``highlight_window`` calls are unaffected.
        """
        self._hover_armed = armed

    def _on_tile_hovered(self, window_id: int) -> None:
        if self._hover_armed:
            self.highlight_window(window_id)

    def _placeholder(self, icon_path: str | None, pw: int, ph: int) -> QPixmap:
        """App icon centered on a preview-sized transparent pixmap.

        Keeps every tile the same size whether or not its preview exists, so
        the grid fits and doesn't reflow while captures stream in.
        """
        pix = self._placeholders.get(icon_path)
        if pix is None:
            dpr = self.devicePixelRatioF()
            pix = QPixmap(round(pw * dpr), round(ph * dpr))
            pix.setDevicePixelRatio(dpr)
            pix.fill(Qt.transparent)
            icon = _cached_scaled_icon(
                icon_path, max(12, min(round(64 * self._scale), ph - 8))
            )
            if not icon.isNull():
                size = icon.deviceIndependentSize()
                painter = QPainter(pix)
                painter.drawPixmap(
                    round((pw - size.width()) / 2),
                    round((ph - size.height()) / 2),
                    icon,
                )
                painter.end()
            self._placeholders[icon_path] = pix
        return pix

    def _rebuild_tiles(
        self, pw: int, ph: int, tile_scale: float, max_width: int
    ) -> None:
        # A tile's dimensions are baked into its layout at construction time
        # (see ``_ItemWidget.__init__``), so a size change invalidates every
        # cached tile; otherwise entries unchanged since the last rebuild
        # (the common case: filtering as-you-type on a stable window list)
        # reuse their existing widget instead of being reconstructed.
        if (pw, ph, tile_scale) != self._tile_size:
            self._tile_cache = {}
            self._placeholders = {}
            self._tile_size = (pw, ph, tile_scale)
        old_cache = self._tile_cache
        new_cache: dict[int, _ItemWidget] = {}
        tiles: list[_ItemWidget] = []
        for e in self._entries:
            pix = self._previews.get(e.window_id)
            signature = (e.title, e.icon_path, id(pix))
            cached = old_cache.get(e.window_id)
            cached_sig = getattr(cached, "_signature", None)
            if cached is not None and cached_sig == signature:
                tile = cached
            elif (
                cached is not None
                and cached_sig is not None
                and cached_sig[0] == e.title
                and cached_sig[1] == e.icon_path
                and getattr(cached, "_has_preview", False)
                and pix is not None
                and not pix.isNull()
                and cached.set_preview_pixmap(pix)
            ):
                cached._signature = signature  # type: ignore[attr-defined]
                tile = cached
            else:
                tile = _ItemWidget(
                    e.icon_path,
                    e.title or e.app_name,
                    preview=pix
                    if pix is not None and not pix.isNull()
                    else self._placeholder(e.icon_path, pw, ph),
                    preview_size=(pw, ph),
                    scale=tile_scale,
                    closable=True,
                    overlay=self._overlay,
                )
                tile._signature = signature  # type: ignore[attr-defined]
                tile.clicked.connect(lambda t=tile: self._on_tile_clicked(t))
                tile.hovered.connect(lambda wid=e.window_id: self._on_tile_hovered(wid))
                tile.close_clicked.connect(lambda wid=e.window_id: self._on_tile_close(wid))
            tile._window_entry = e  # type: ignore[attr-defined]
            new_cache[e.window_id] = tile
            tiles.append(tile)
        self._tile_cache = new_cache
        # Wrap rows against the real available width, not the container's
        # own (self-sizing) current width -- see the note in ``_relayout``.
        self._container.set_max_content_width(max_width)
        self._container.set_tiles(tiles)

    def _on_tile_clicked(self, tile: _ItemWidget) -> None:
        e = getattr(tile, "_window_entry", None)
        if e is not None:
            self.activate_window.emit(e.window_id)


    def _on_tile_close(self, window_id: int) -> None:
        # The grid is a pure view: hand the close off to the palette
        # (which owns the backend + caches) and let it rebuild the grid.
        self.close_window.emit(window_id)


# ---------------------------------------------------------------------------
# Palette window
# ---------------------------------------------------------------------------


class PaletteWindow(QWidget):
    activate_window = Signal(int)  # window_id
    launch_app = Signal(str)        # bundle_path
    activate_app = Signal(str)     # bundle_id
    # A result was chosen (before the window hides), or the palette was
    # dismissed without choosing. Used by one-shot CLI and control clients.
    selection_made = Signal(object)  # Result
    dismissed = Signal()

    def __init__(
        self, config: Config, preview_service: PreviewService | None = None
    ) -> None:
        super().__init__()
        self.config = config
        self._glass_requested = glass_enabled_for(config)
        base_overlay = overlay_palette_from_config(config)
        self._overlay = (
            glass_overlay_palette(base_overlay)
            if self._glass_requested
            else base_overlay
        )
        self._mode = "all"
        self._results: list[Result] = []
        self._window_provider: WindowProvider | None = None
        self._app_provider: AppProvider | None = None
        self._mru: MRUTracker | None = None
        self._wmru: WindowMRUTracker | None = None
        self._sources: list = load_sources()
        self._previews = preview_service or PreviewService()
        self._preview_cache = self._previews.cache
        self._preview_cache.changed.connect(self._on_cached_preview)
        # Previews arrive one window at a time; coalesce them so a burst of
        # arrivals costs one grid relayout rather than one per window.
        self._preview_flush_timer = QTimer(self)
        self._preview_flush_timer.setSingleShot(True)
        self._preview_flush_timer.setInterval(30)
        self._preview_flush_timer.timeout.connect(self._flush_previews)
        self._all_windows: list = []  # WindowInfo list for overview filtering
        self._scale: float = ui_scale(config.ui_size)
        self._icon_cache: dict[str, QIcon] = {}
        self._pending_query: str = ""
        # Filtering rebuilds the results list and overview grid, so a fast
        # typist firing textChanged on every keystroke was doing that work
        # once per character. Coalesce bursts into one refresh a beat later.
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(30)
        self._refresh_timer.timeout.connect(lambda: self._refresh(self._pending_query))

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setWindowTitle("Alt-Tabber")
        self.setAttribute(Qt.WA_ShowWithoutActivating, False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)

        tokens = Tokens()
        self._tokens = tokens

        # --- Search field ---
        self._field = QLineEdit()
        self._field.setPlaceholderText("Search windows and applications…")
        self._field.setClearButtonEnabled(True)
        self._field.textChanged.connect(self._schedule_refresh)
        self._field.returnPressed.connect(self._activate_selected)
        self._field.textChanged.connect(self._reset_selection)

        # --- Results list ---
        # QListWidget is a QFrame subclass, so (unlike a plain QWidget) it
        # can paint its own stylesheet background; it stays transparent so
        # rows sit directly on the window's single sheet.
        self._list = QListWidget()
        self._list.setObjectName("resultsBox")
        self._list.setFocusPolicy(Qt.NoFocus)
        self._list.setUniformItemSizes(True)
        # Long window titles must elide to the palette width instead of
        # stretching the list's scrollable content and adding a horizontal
        # scrollbar. With horizontal scrolling off, the default item
        # delegate elides text at the viewport edge.
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._list.setTextElideMode(Qt.ElideRight)
        # Pin the list to the top of the body so it stays right below the
        # search field regardless of whether the overview grid is visible.
        # QListWidget's default vertical policy is Expanding; when the
        # overview is hidden that makes the layout allocate the full body
        # height to the list, and Qt then centers the (capped-at-160) widget
        # within that cell -- causing the results to float mid-screen.
        # Maximum tells the layout not to grow the list, so leftover space
        # falls to the bottom instead.
        self._list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)

        # --- Overview grid ---
        self._overview = _OverviewGrid(scale=self._scale, overlay=self._overlay)
        self._overview.activate_window.connect(self._on_overview_activate)
        self._overview.close_window.connect(self._on_close_window)

        # --- Layout ---
        self._body = QWidget()
        body_lay = QVBoxLayout(self._body)
        body_lay.setContentsMargins(0, 0, 0, 0)
        body_lay.setSpacing(10)
        body_lay.addWidget(self._list, alignment=Qt.AlignTop)
        body_lay.addWidget(self._overview, stretch=1)
        # No stretch factor: only fills in when the overview is hidden, so the
        # overview otherwise gets all the space below the list.
        body_lay.addStretch(0)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self._field)
        self._divider = QFrame()
        self._divider.setFixedHeight(1)
        layout.addWidget(self._divider)
        layout.addWidget(self._body, stretch=1)

        self._field.installEventFilter(self)
        # Catch mouse moves anywhere over the palette (even over child
        # tiles) so the first real move arms overview hover-highlighting;
        # enterEvents delivered to tiles that simply render under an
        # already-stationary cursor are otherwise treated as hover.
        QApplication.instance().installEventFilter(self)

        self.setStyleSheet(
            f"PaletteWindow{{background:{self._overlay.background};border-radius:{OVERLAY_RADIUS}px;}}"
        )
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # Plain QWidgets don't paint a stylesheet ``background`` on their own
        # -- only QFrame-derived widgets (or anything with this attribute)
        # do. Without it, the rounded dark backdrop above never rendered,
        # leaving the transparent list/search rows with nothing opaque
        # behind them so whatever was on screen showed straight through.
        self.setAttribute(Qt.WA_StyledBackground, True)

        # Apply the initial UI size scale (fonts, icon size, list height,
        # overview grid scale). Re-applied at the top of show_palette() so
        # a Settings-dialog save (live reload, no restart) takes effect the
        # next time the palette opens.
        self._apply_size_scale()

        self.hide()

    def _apply_size_scale(self) -> None:
        """Re-read ``self.config.ui_size`` and apply the scale to fonts,
        list icon size, list height, and the overview grid.

        Called once from ``__init__`` and again from ``show_palette()`` so
        a live config reload picks up the new size tier without rebuilding
        the widget tree.
        """
        scale = ui_scale(self.config.ui_size)
        self._scale = scale
        # Fresh each time: the highlight color changes with Light/Dark.
        tokens = self._tokens = Tokens()
        ov = self._overlay
        accent = ov.accent or tokens.accent
        accent_text = ov.accent_text or tokens.accent_text
        self._overview.set_overlay_palette(ov)
        self.setStyleSheet(
            f"PaletteWindow{{background:{ov.background};border-radius:{OVERLAY_RADIUS}px;}}"
        )

        field_font_px = max(11, round(20 * scale))
        field_pad_v = max(6, round(10 * scale))
        field_pad_h = max(10, round(14 * scale))
        self._field.setStyleSheet(
            f"QLineEdit{{background:transparent;border:none;"
            f"padding:{field_pad_v}px {field_pad_h}px;"
            f"font-size:{field_font_px}px;color:{ov.text};"
            f"selection-background-color:{accent};}}"
        )

        self._divider.setStyleSheet(f"background:{ov.separator};border:none;")

        list_font_px = max(10, round(13 * scale))
        item_pad_v = max(4, round(6 * scale))
        item_pad_h = max(6, round(8 * scale))
        self._list.setStyleSheet(
            f"#resultsBox{{background:transparent;border:none;"
            f"outline:0;color:{ov.text};font-size:{list_font_px}px;padding:6px;}}"
            f"QListWidget::item{{padding:{item_pad_v}px {item_pad_h}px;"
            f"border-radius:{SELECTION_RADIUS}px;}}"
            f"QListWidget::item:selected{{background:{accent};color:{accent_text};}}"
            f"QListWidget::item:hover:!selected{{background:{ov.hover};}}"
            + scrollbar_style(ov)
        )
        icon_px = max(16, round(20 * scale))
        self._list.setIconSize(QSize(icon_px, icon_px))
        self._list.setMaximumHeight(max(80, round(160 * scale)))

        self._overview.set_scale(scale)

    def set_providers(
        self,
        window_provider: WindowProvider,
        app_provider: AppProvider,
    ) -> None:
        self._window_provider = window_provider
        self._app_provider = app_provider

    def set_mru(
        self, mru: MRUTracker, window_mru: WindowMRUTracker
    ) -> None:
        """Share the app + per-window MRU trackers with the switcher.

        Ordering palette windows/apps by the same recency the switcher uses
        keeps the two views consistent: a window raised via the switcher
        surfaces at the top of the palette's results and overview, and vice
        versa.
        """
        self._mru = mru
        self._wmru = window_mru

    # ---- show / hide ----

    def show_palette(self, initial_query: str = "", mode: str = "all") -> None:
        # Collection behavior must be set before positioning/showing:
        # flipping CanJoinAllSpaces on an already-positioned NSWindow makes
        # AppKit snap it onto the current main screen, discarding the frame.
        # The window *level* is applied after show() instead (Qt resets the
        # level during show) -- see raise_to_overlay_level().
        fullscreen = False
        if sys.platform == "darwin":
            from ..platform.macos.overlay import prepare_for_fullscreen

            fullscreen = prepare_for_fullscreen(self)
        self._mode = mode if mode in ("all", "apps", "windows") else "all"
        # Re-read the overlay palette so a live theme/config reload and
        # wallpaper palette updates apply the next time the palette opens.
        self._resolve_overlay_palette()
        # Pick up a live ui_size change from Settings (no app restart) so
        # the new scale applies the next time the palette opens.
        self._apply_size_scale()
        self._field.blockSignals(True)
        self._field.setText(initial_query)
        self._field.blockSignals(False)
        self._reset_selection(initial_query)
        self._refresh_timer.stop()
        self._refresh(initial_query)
        current = self.screen() if hasattr(self, "screen") else None
        screen = target_screen(
            self.config.screen_preference, current, self._window_provider
        )
        if screen is not None:
            sg = screen.availableGeometry()
            # A compact centered panel, capped to small screens with a gutter.
            gutter = 48
            w = min(round(_PALETTE_W * self._scale), sg.width() - gutter * 2)
            h = min(round(_PALETTE_H * self._scale), sg.height() - gutter * 2)
            self.setFixedSize(w, h)
            x = sg.center().x() - w // 2
            y = sg.center().y() - h // 2
            self.move(x, y)
        else:
            self.setFixedSize(
                round(_PALETTE_W * self._scale), round(_PALETTE_H * self._scale)
            )
        # setFixedSize() above changes the overview grid's allocated size,
        # but _refresh() already ran (and laid out tiles) against whatever
        # size the window had before this resize -- force one more pass now
        # that the real geometry is known.
        self._overview.relayout()
        # Disarm hover so a tile rendering under the cursor on open isn't
        # spuriously highlighted; armed again on the first real mouse move.
        self._overview.set_hover_armed(False)
        self.show()
        self.raise_()
        self.activateWindow()
        self._field.setFocus()
        self._apply_glass_surface()
        if sys.platform.startswith("linux"):
            # xdg-activation can lose the race with the first map; make the
            # compositor focus the palette explicitly or the arrow keys keep
            # going to the window underneath.
            from ..platform.hyprland.overlay import ensure_focused

            QTimer.singleShot(
                25,
                lambda: ensure_focused(self.windowTitle()) if self.isVisible() else False,
            )
        # After show(): Qt has (re)set the window level from the window
        # flags, so re-assert the above-fullscreen level now, or the palette
        # stays below the fullscreen app's Space and never appears over it.
        if fullscreen:
            from ..platform.macos.overlay import raise_to_overlay_level

            raise_to_overlay_level(self)
        self._start_preview_capture()

    def _resolve_overlay_palette(self) -> None:
        base = overlay_palette_from_config(self.config)
        self._glass_requested = glass_enabled_for(self.config)
        self._overlay = (
            glass_overlay_palette(base) if self._glass_requested else base
        )

    def _apply_glass_surface(self) -> None:
        if sys.platform != "darwin":
            return
        from ..platform.macos.glass import apply_glass

        active = apply_glass(
            self,
            enabled=self._glass_requested,
            radius=OVERLAY_RADIUS,
            shadow=False,
        )
        if self._glass_requested and not active:
            # Native vibrancy failed despite preflight; fall back to solid
            # chrome rather than leaving an unblurred translucent tint.
            self._glass_requested = False
            self._overlay = overlay_palette_from_config(self.config)
            self._apply_size_scale()

    def hide_palette(self) -> None:
        self._refresh_timer.stop()
        self._preview_flush_timer.stop()
        self.hide()
        self.dismissed.emit()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        paint_styled_background(self)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        if sys.platform == "darwin":
            from ..platform.macos.glass import apply_glass

            apply_glass(self, enabled=False)
        super().hideEvent(event)

    # ---- events ----

    def _handle_navigation_key(self, key: int) -> bool:
        """Move the results/overview selection for Up/Down.

        Shared by the search-field filter and the window-level handler so the
        keys still work if the field momentarily does not own Qt focus.
        """
        if key not in (Qt.Key_Up, Qt.Key_Down):
            return False
        n = self._list.count()
        if n == 0:
            return True
        row = self._list.currentRow()
        if key == Qt.Key_Up:
            row = row - 1 if row > 0 else n - 1
        else:
            row = row + 1 if row < n - 1 else 0
        self._list.setCurrentRow(row)
        self._sync_overview_highlight()
        return True

    def eventFilter(self, obj, event):
        if obj is self._field and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self.hide_palette()
                return True
            if self._handle_navigation_key(key):
                return True
        # Arm overview hover-highlighting on the first real mouse move over
        # the palette window. ``enterEvent`` fires for a tile that merely
        # renders under an already-stationary cursor on show; gating on an
        # actual move means no spurious highlight on open and correct
        # re-highlight once the user starts moving the mouse.
        if (
            event.type() == QEvent.MouseMove
            and self.isVisible()
            and not self._overview._hover_armed
        ):
            gpos = event.globalPosition().toPoint()
            if self.rect().contains(self.mapFromGlobal(gpos)):
                self._overview.set_hover_armed(True)
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide_palette()
            return
        if self._handle_navigation_key(event.key()):
            return
        super().keyPressEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        # The compositor may grant focus without restoring the child focus
        # widget; typing must always land in the search field.
        if (
            event.type() == QEvent.ActivationChange
            and self.isActiveWindow()
            and self.focusWidget() is None
        ):
            self._field.setFocus()

    def _reset_selection(self, _text: str) -> None:
        if self._list.count() > 0:
            self._list.setCurrentRow(0)

    def _sync_overview_highlight(self) -> None:
        """Mirror the results-list selection onto the overview grid.

        Highlights the thumbnail tile for the selected window result (if
        any) and clears the highlight otherwise.
        """
        row = self._list.currentRow()
        wid: int | None = None
        if 0 <= row < len(self._results):
            r = self._results[row]
            if r.is_window:
                wid = r.window_id
        self._overview.highlight_window(wid)

    # ---- preview capture ----

    def _start_preview_capture(self) -> None:
        """Kick off background capture of every open window's preview.

        Uses the window list ``_refresh`` already fetched (MRU-ordered, so
        the most relevant tiles fill in first) instead of enumerating
        windows a second time. Cached thumbnails are already on screen;
        this refreshes them in the background.
        """
        if self._window_provider is None:
            return
        if not self.config.palette.overview_enabled or self._mode == "apps":
            return
        ids = [
            w.window_id
            for w in self._all_windows
            if not w.is_minimized and w.window_id > 0
        ]
        selected_id = None
        row = self._list.currentRow()
        if 0 <= row < len(self._results):
            r = self._results[row]
            if r.is_window and r.window_id is not None:
                selected_id = r.window_id
        self._previews.request_foreground(
            self._window_provider, ids, selected_id=selected_id
        )

    def _on_cached_preview(self, window_id: int) -> None:
        if not self.isVisible():
            return
        if not self.config.palette.overview_enabled:
            return
        if not self._preview_flush_timer.isActive():
            self._preview_flush_timer.start()

    def _flush_previews(self) -> None:
        if self.isVisible() and self.config.palette.overview_enabled:
            self._overview.set_previews(self._preview_cache.snapshot())
            self._sync_overview_highlight()

    def _order_windows_mru(self, windows: list) -> list:
        """Return ``windows`` ordered by per-window MRU (most recent first).

        Mirrors :meth:`SwitcherController._flat_window_entries` so the
        palette's overview and results share the switcher's recency order.
        Windows the tracker has never seen keep their original (provider)
        order, appended after known ones.
        """
        if self._wmru is None or not windows:
            return windows
        ordered_ids = self._wmru.order([w.window_id for w in windows])
        by_id = {w.window_id: w for w in windows}
        return [by_id[wid] for wid in ordered_ids if wid in by_id]

    def _order_apps_mru(self, apps: list) -> list:
        """Return ``apps`` ordered by app MRU (most recent first).

        Keys on ``bundle_id`` (falling back to ``name``), the same key the
        switcher and the palette's own activation slot use, so an app
        raised via either surface ranks first in both.
        """
        if self._mru is None or not apps:
            return apps
        keys = [a.bundle_id or a.name for a in apps]
        ordered_keys = self._mru.order(keys)
        by_key = {a.bundle_id or a.name: a for a in apps}
        return [by_key[k] for k in ordered_keys if k in by_key]

    # ---- refresh ----

    def _schedule_refresh(self, text: str) -> None:
        self._pending_query = text
        self._refresh_timer.start()

    def _icon_for_path(self, path: str) -> QIcon | None:
        icon = self._icon_cache.get(path)
        if icon is None:
            pix = QPixmap(path)
            if pix.isNull():
                return None
            icon = QIcon(pix)
            # Without this Qt dims the icon on the selected row.
            icon.addPixmap(pix, QIcon.Selected)
            self._icon_cache[path] = icon
        return icon

    def _refresh(self, text: str) -> None:
        if self._window_provider is None or self._app_provider is None:
            return
        try:
            windows = self._window_provider.list_windows()
            apps = self._app_provider.list_apps()
        except Exception:
            return
        # Order windows and apps by the same recency the switcher uses so
        # the palette's results and overview mirror Alt+Tab ordering: the
        # most recently focused window/app ranks first. match()'s stable
        # sort preserves this MRU order among equal-scoring (or scoreless,
        # no-query) results, and _all_windows feeds the overview grid
        # which has no further ordering of its own.
        windows = self._order_windows_mru(windows)
        apps = self._order_apps_mru(apps)
        self._all_windows = windows
        self._previews.sync_windows([w.window_id for w in windows])
        self._results = match(text, windows, apps, self.config.palette)
        for src in self._sources:
            try:
                self._results.extend(src.search(text))
            except Exception:
                continue
        if self._mode == "windows":
            self._results = [r for r in self._results if r.is_window]
        elif self._mode == "apps":
            self._results = [r for r in self._results if not r.is_window]
        self._results = self._results[: self.config.palette.max_results]
        # --- Results list ---
        self._populate_list()

        # --- Overview grid ---
        self._update_overview(text)
        self._sync_overview_highlight()

    def _populate_list(self) -> None:
        """Rebuild the results list widget from ``self._results``.

        Factored out of :meth:`_refresh` so an optimistic close can rebuild
        the list without re-fetching the full window/app set (and tripping
        the provider's short list_windows cache, which would otherwise
        resurrect the just-closed window for a fraction of a second).
        """
        self._list.clear()
        for r in self._results:
            item = QListWidgetItem(r.name)
            item.setToolTip(r.subtitle)
            if r.icon_path:
                icon = self._icon_for_path(r.icon_path)
                if icon is not None:
                    item.setIcon(icon)
            item.setData(Qt.UserRole, r.name)
            self._list.addItem(item)
        if self._results:
            self._list.setCurrentRow(0)

    def _update_overview(self, text: str) -> None:
        if not self.config.palette.overview_enabled or self._mode == "apps":
            self._overview.hide()
            return
        q = text.strip().lower()
        entries: list[_WindowEntry] = []
        for w in self._all_windows:
            if w.is_minimized:
                continue
            label = w.window_title or w.app_name
            hay = f"{w.app_name} {w.window_title}".strip().lower()
            if q and q not in hay:
                continue
            icon = None
            if w.bundle_id and self._app_provider is not None:
                icon = self._app_provider.icon_for_bundle_id(w.bundle_id)
            entries.append(
                _WindowEntry(
                    window_id=w.window_id,
                    title=label,
                    app_name=w.app_name,
                    icon_path=icon,
                    bundle_id=w.bundle_id,
                )
            )
        if not entries:
            self._overview.hide()
            return
        self._overview.show()
        self._overview.set_entries(entries, self._preview_cache.snapshot())

    def _activate_selected(self) -> None:
        row = self._list.currentRow()
        if row < 0 or row >= len(self._results):
            return
        r = self._results[row]
        if r.is_window and r.window_id is not None:
            self.activate_window.emit(r.window_id)
        elif r.bundle_id and not r.bundle_path:
            self.activate_app.emit(r.bundle_id)
        elif r.bundle_path:
            self.launch_app.emit(r.bundle_path)
        self.selection_made.emit(r)
        self.hide_palette()

    def _on_overview_activate(self, window_id: int) -> None:
        """A tile was clicked: activate it and report the selection."""
        result = None
        for r in self._results:
            if r.is_window and r.window_id == window_id:
                result = r
                break
        if result is None:
            for w in self._all_windows:
                if w.window_id == window_id:
                    result = Result(
                        name=w.window_title or w.app_name,
                        subtitle=w.app_name,
                        icon_path=None,
                        score=0.0,
                        is_window=True,
                        window_id=w.window_id,
                        bundle_id=w.bundle_id,
                        app_name=w.app_name,
                    )
                    break
        self.activate_window.emit(window_id)
        if result is not None:
            self.selection_made.emit(result)
        self.hide_palette()


    def _on_close_window(self, window_id: int) -> None:
        """Close a window from an overview tile's close button.

        Asks the backend to close the window, then optimistically drops it
        from the in-memory window list, the preview cache, and the result
        set, and rebuilds both panes from that (without re-fetching, which
        would trip the provider's short list_windows cache and resurrect
        the just-closed window for a fraction of a second). A subsequent
        keystroke-driven ``_refresh`` re-fetches once the window is gone.
        """
        if self._window_provider is not None:
            self._window_provider.close_window(window_id)
        self._all_windows = [
            w for w in self._all_windows if w.window_id != window_id
        ]
        self._previews.discard_window(window_id)
        self._results = [
            r
            for r in self._results
            if not (r.is_window and r.window_id == window_id)
        ]
        self._populate_list()
        self._update_overview(self._field.text())
        self._sync_overview_highlight()