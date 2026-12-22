"""Layout widgets for the launcher palette.

Search/matching lives in :mod:`alttabber.core.palette`; this module owns only
the presentation of a list of :class:`~alttabber.core.matcher.Result` objects
(lists, icon grids, thumbnail grids, and the dock's row/strip layouts) so new
result types can be rendered without touching the search engine.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from PySide6.QtCore import QPoint, QSize, Qt, Signal
from PySide6.QtGui import QFont, QFontMetrics, QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from .matcher import Result
from .switcher import (
    _FlowContainer,
    _ItemWidget,
    _WindowEntry,
    _cached_scaled_icon,
    _close_icon,
)
from .theme import (
    OverlayPalette,
    SELECTION_RADIUS,
    Tokens,
    _spec_is_dark,
    _with_alpha,
    scrollbar_style,
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _accent(overlay: OverlayPalette) -> str:
    return overlay.accent or Tokens().accent


def _accent_text(overlay: OverlayPalette) -> str:
    return overlay.accent_text or Tokens().accent_text


def _dock_selection(overlay: OverlayPalette) -> str:
    """Neutral, dock-style selection slab (light ink in dark themes)."""
    light_surface = _spec_is_dark(overlay.text)
    return _with_alpha(overlay.text, 0.09 if light_surface else 0.16)


def _transparent_scroll(scroll: QScrollArea, overlay: OverlayPalette) -> None:
    """Make a scroll area a transparent window onto the single glass sheet."""
    scroll.setFrameShape(QFrame.NoFrame)
    scroll.setStyleSheet(
        "QScrollArea{background:transparent;border:none;}"
        "QScrollArea > QWidget > QWidget{background:transparent;}"
        + scrollbar_style(overlay)
    )
    scroll.viewport().setAutoFillBackground(False)


class ElidedLabel(QLabel):
    """A QLabel that elides its text to the available width."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.setMinimumWidth(1)

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        fm = QFontMetrics(self.font())
        return QSize(0, fm.height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(1, QFontMetrics(self.font()).height())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        text = self.fontMetrics().elidedText(
            self.text(), Qt.ElideRight, max(0, self.width())
        )
        painter.drawText(self.rect(), int(self.alignment()), text)
        painter.end()


class _SubtitleLabel(ElidedLabel):
    """Elided label with a fixed width that the layout must reserve."""

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self._fixed_width = 0
        self.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Preferred)

    def setFixedWidth(self, width: int) -> None:  # noqa: N802 - Qt override
        self._fixed_width = max(0, int(width))
        super().setFixedWidth(self._fixed_width)
        self.updateGeometry()

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(self._fixed_width, QFontMetrics(self.font()).height())

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return self.sizeHint()


class _CloseButton(QToolButton):
    """Square close button whose size hints honor ``setFixedSize``."""

    def __init__(self, parent: QWidget, diameter: int) -> None:
        super().__init__(parent)
        self._diameter = diameter

    def sizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(self._diameter, self._diameter)

    def minimumSizeHint(self) -> QSize:  # noqa: N802 - Qt override
        return QSize(self._diameter, self._diameter)


def _close_button(parent: QWidget, scale: float, diameter: int | None = None) -> QToolButton:
    diameter = diameter or max(14, round(16 * scale))
    btn = _CloseButton(parent, diameter)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setAutoRaise(True)
    btn.setFocusPolicy(Qt.NoFocus)
    icon = _close_icon(diameter)
    if icon is not None:
        btn.setIcon(icon)
        btn.setIconSize(QSize(diameter, diameter))
    else:
        btn.setText("×")
    btn.setStyleSheet(
        "QToolButton{border:none;padding:0;margin:0;border-radius:%dpx;}"
        "QToolButton:hover{background:rgba(248,113,113,200);}"
        % (diameter // 2)
    )
    btn.setFixedSize(diameter, diameter)
    return btn


# ---------------------------------------------------------------------------
# Overview grid (modal Thumbnails style)
# ---------------------------------------------------------------------------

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
    """Return ``(preview_w, preview_h, tile_scale)`` for the overview grid.

    ``tile_scale`` is ``scale`` unless there are too many windows for it, in
    which case it drops toward ``_MIN_TILE_SCALE``. If even the minimum tile
    size cannot fit every entry, that minimum size is returned and the grid
    scrolls instead of shrinking further or overflowing.
    """
    if n_entries <= 0 or avail_w <= 0 or avail_h <= 0:
        return int(_MAX_PREVIEW_W * scale), int(_MAX_PREVIEW_H * scale), scale
    tile_scale = scale
    while True:
        fit = _fit_tiles(
            n_entries, avail_w, avail_h, tile_scale, int(32 * tile_scale)
        )
        if fit is not None:
            return (*fit, tile_scale)
        if tile_scale <= _MIN_TILE_SCALE:
            break
        tile_scale = max(_MIN_TILE_SCALE, tile_scale - 0.1)
    aspect = _MAX_PREVIEW_W / _MAX_PREVIEW_H
    w_overhead = round(_TILE_W_OVERHEAD * tile_scale)
    min_pw = max(1, min(int(32 * tile_scale), max(1, avail_w - w_overhead)))
    min_ph = max(1, int(min_pw / aspect))
    return min_pw, min_ph, tile_scale


class _OverviewGrid(QWidget):
    """A wrapping grid of window thumbnail tiles that shrink to fit.

    Reuses :class:`_FlowContainer` and :class:`_ItemWidget` from the
    switcher so the tiles look identical to the ``window_previews`` theme.
    When even minimum-size tiles cannot all fit, the grid scrolls vertically
    rather than shrinking below its minimum or overflowing its host.
    """

    activate_window = Signal(int)  # window_id
    close_window = Signal(int)  # window_id
    window_hovered = Signal(int)  # window_id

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
        self._tile_cache: dict[int, _ItemWidget] = {}
        self._tile_size: tuple[int, int, float] | None = None
        self._placeholders: dict[str | None, QPixmap] = {}
        self._hover_armed = False
        self._container = _FlowContainer()
        self._container.setObjectName("overviewBox")
        self._container.setStyleSheet("#overviewBox{background:transparent;}")
        margin = int(_CONTAINER_MARGIN * scale)
        gap = int(_TILE_GAP * scale)
        self._container.set_margins(margin, margin, margin, margin)
        self._container.set_spacing(gap, gap)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(False)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        _transparent_scroll(self._scroll, self._overlay)
        self._scroll.setWidget(self._container)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._scroll)

        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._tile_cache = {}  # tiles bake in their colors
        self._overlay = overlay
        self._container.setStyleSheet("#overviewBox{background:transparent;}")
        _transparent_scroll(self._scroll, overlay)

    def set_scale(self, scale: float) -> None:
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
        self._relayout()

    def _relayout(self) -> None:
        if not self._entries:
            return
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
        self._rebuild_tiles(pw, ph, tile_scale, self.width())

    def set_entries(
        self,
        entries: list[_WindowEntry],
        previews: dict[int, QPixmap] | None = None,
    ) -> None:
        self._entries = list(entries)
        self._previews = previews if previews is not None else {}
        self._relayout()

    def set_previews(self, previews: dict[int, QPixmap]) -> None:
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
        selected: _ItemWidget | None = None
        for i in range(self._container.count()):
            tile = self._container.tile(i)
            if not isinstance(tile, _ItemWidget):
                continue
            e = getattr(tile, "_window_entry", None)
            wid = e.window_id if e is not None else None
            on = wid == window_id
            tile.set_selected(on)
            if on:
                selected = tile
        if selected is not None:
            self._scroll.ensureWidgetVisible(selected, 0, 20)

    def set_hover_armed(self, armed: bool) -> None:
        self._hover_armed = armed

    def _on_tile_hovered(self, window_id: int) -> None:
        if self._hover_armed:
            self.highlight_window(window_id)
            self.window_hovered.emit(window_id)

    def _placeholder(self, icon_path: str | None, pw: int, ph: int) -> QPixmap:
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
                tile.hovered.connect(
                    lambda wid=e.window_id: self._on_tile_hovered(wid)
                )
                tile.close_clicked.connect(
                    lambda wid=e.window_id: self._on_tile_close(wid)
                )
            tile._window_entry = e  # type: ignore[attr-defined]
            new_cache[e.window_id] = tile
            tiles.append(tile)
        self._tile_cache = new_cache
        self._container.set_max_content_width(max_width)
        self._container.set_tiles(tiles)

    def _on_tile_clicked(self, tile: _ItemWidget) -> None:
        e = getattr(tile, "_window_entry", None)
        if e is not None:
            self.activate_window.emit(e.window_id)

    def _on_tile_close(self, window_id: int) -> None:
        self.close_window.emit(window_id)


# ---------------------------------------------------------------------------
# Modal Thumbnails style (results list + overview grid)
# ---------------------------------------------------------------------------


class ThumbnailsView(QWidget):
    result_activated = Signal(object)
    window_activated = Signal(int)
    window_close_requested = Signal(int)
    selection_changed = Signal(int)

    def __init__(
        self,
        scale: float = 1.0,
        overlay: OverlayPalette | None = None,
    ) -> None:
        super().__init__()
        self._scale = scale
        self._overlay = overlay or OverlayPalette()
        self._results: list[Result] = []
        self._icon_cache: dict[str, QIcon] = {}
        self._hover_armed = False

        self._list = QListWidget()
        self._list.setObjectName("resultsBox")
        self._list.setFocusPolicy(Qt.NoFocus)
        self._list.setUniformItemSizes(True)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._list.setTextElideMode(Qt.ElideRight)
        self._list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Maximum)
        self._list.setMouseTracking(True)
        self._list.itemClicked.connect(self._on_item_clicked)
        self._list.itemEntered.connect(self._on_item_entered)
        self._list.currentRowChanged.connect(self._on_row_changed)

        self._overview = _OverviewGrid(scale=scale, overlay=self._overlay)
        self._overview.activate_window.connect(self.window_activated)
        self._overview.close_window.connect(self.window_close_requested)
        self._overview.window_hovered.connect(self._on_overview_hovered)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        lay.addWidget(self._list, alignment=Qt.AlignTop)
        lay.addWidget(self._overview, stretch=1)
        lay.addStretch(0)

        self._apply_style()

    # ---- style ----

    def _apply_style(self) -> None:
        ov = self._overlay
        scale = self._scale
        accent = _accent(ov)
        accent_text = _accent_text(ov)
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

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._overview.set_overlay_palette(overlay)
        self._apply_style()

    def set_scale(self, scale: float) -> None:
        if scale == self._scale:
            return
        self._scale = scale
        self._overview.set_scale(scale)
        self._apply_style()

    # ---- population ----

    def set_results(self, results: list[Result]) -> None:
        self._results = list(results)
        self._list.blockSignals(True)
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
        self._list.blockSignals(False)
        if self._results:
            self.ensure_current_visible()
        self._sync_overview_highlight()

    def set_window_entries(
        self,
        entries: list[_WindowEntry],
        previews: dict[int, QPixmap] | None = None,
    ) -> None:
        if not entries:
            self._overview.clear()
            self._overview.hide()
            return
        self._overview.show()
        self._overview.set_entries(entries, previews)
        self._sync_overview_highlight()

    def update_previews(self, previews: dict[int, QPixmap]) -> None:
        self._overview.set_previews(previews)
        self._sync_overview_highlight()

    def _icon_for_path(self, path: str) -> QIcon | None:
        icon = self._icon_cache.get(path)
        if icon is None:
            pix = QPixmap(path)
            if pix.isNull():
                return None
            icon = QIcon(pix)
            icon.addPixmap(pix, QIcon.Selected)
            self._icon_cache[path] = icon
        return icon

    # ---- selection / navigation ----

    def current_index(self) -> int:
        if not self._results:
            return -1
        return self._list.currentRow()

    def set_current_index(self, index: int, *, emit: bool = False) -> None:
        n = self._list.count()
        if n <= 0:
            return
        index = max(0, min(n - 1, index))
        self._list.setCurrentRow(index)
        self.ensure_current_visible()
        if emit:
            self.selection_changed.emit(index)

    def handles_key(self, key: int) -> bool:
        return key in (Qt.Key_Up, Qt.Key_Down)

    def move_selection(self, key: int) -> bool:
        if not self.handles_key(key):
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
        self.ensure_current_visible()
        return True

    def ensure_current_visible(self) -> None:
        item = self._list.currentItem()
        if item is not None:
            self._list.scrollToItem(item, QAbstractItemView.EnsureVisible)
        self._sync_overview_highlight()

    def set_hover_armed(self, armed: bool) -> None:
        self._hover_armed = armed
        self._overview.set_hover_armed(armed)

    def _sync_overview_highlight(self) -> None:
        row = self._list.currentRow()
        wid: int | None = None
        if 0 <= row < len(self._results):
            r = self._results[row]
            if r.is_window:
                wid = r.window_id
        self._overview.highlight_window(wid)

    def _on_row_changed(self, row: int) -> None:
        self._sync_overview_highlight()
        if 0 <= row < len(self._results):
            self.selection_changed.emit(row)

    def _on_item_clicked(self, item: QListWidgetItem) -> None:
        row = self._list.row(item)
        if 0 <= row < len(self._results):
            self.result_activated.emit(self._results[row])

    def _on_item_entered(self, item: QListWidgetItem) -> None:
        if not self._hover_armed:
            return
        row = self._list.row(item)
        if row != self._list.currentRow() and 0 <= row < len(self._results):
            self._list.setCurrentRow(row)

    def _on_overview_hovered(self, window_id: int) -> None:
        if not self._hover_armed:
            return
        for row, r in enumerate(self._results):
            if r.is_window and r.window_id == window_id:
                if row != self._list.currentRow():
                    self._list.setCurrentRow(row)
                break


# ---------------------------------------------------------------------------
# Icon tile and modal Icons style
# ---------------------------------------------------------------------------


class _IconTile(QFrame):
    clicked = Signal()
    hovered = Signal()
    close_clicked = Signal()

    def __init__(
        self,
        result: Result,
        scale: float,
        overlay: OverlayPalette,
        size: tuple[int, int],
    ) -> None:
        super().__init__()
        self._selected = False
        self._pointer_inside = False
        self._overlay = overlay
        self._closable = bool(result.is_window)
        self.setFixedSize(*size)

        icon_px = max(32, round(56 * scale))
        title_px = max(9, round(11 * scale))
        self._icon_lbl = QLabel()
        self._icon_lbl.setAlignment(Qt.AlignCenter)
        self._icon_lbl.setFixedHeight(icon_px)
        pix = _cached_scaled_icon(result.icon_path, icon_px)
        if not pix.isNull():
            self._icon_lbl.setPixmap(pix)
        else:
            self._icon_lbl.setText("▢")
        self._title_lbl = ElidedLabel(result.name)
        self._title_lbl.setAlignment(Qt.AlignCenter)
        self._title_lbl.setToolTip(result.name)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 8, 8, 8)
        lay.setSpacing(max(4, round(6 * scale)))
        lay.addWidget(self._icon_lbl, alignment=Qt.AlignCenter)
        lay.addWidget(self._title_lbl)

        self._close_btn: QToolButton | None = None
        if self._closable:
            self._close_btn = _close_button(self, scale)
            self._close_btn.clicked.connect(self.close_clicked.emit)

        self._title_px = title_px
        self._update_style()
        self._update_close_visibility()

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._update_style()

    def set_selected(self, on: bool) -> None:
        if self._selected == on:
            return
        self._selected = on
        self._update_style()
        self._update_close_visibility()

    def _update_style(self) -> None:
        ov = self._overlay
        fill = _accent(ov) if self._selected else "transparent"
        color = _accent_text(ov) if self._selected else ov.text
        self.setStyleSheet(
            f"_IconTile{{background:{fill};border-radius:{SELECTION_RADIUS}px;}}"
            f"QLabel{{background:transparent;color:{color};"
            f"font-size:{self._title_px}px;}}"
        )

    def _update_close_visibility(self) -> None:
        if self._close_btn is not None:
            self._close_btn.setVisible(self._selected or self._pointer_inside)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self._close_btn is not None:
            b = self._close_btn
            b.move(self.width() - b.width() - 3, 3)
            b.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = True
        self._apply_style()
        self._update_close_visibility()
        self.hovered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = False
        self._apply_style()
        self._update_close_visibility()
        super().leaveEvent(event)


class IconsView(QWidget):
    result_activated = Signal(object)
    close_requested = Signal(object)
    selection_changed = Signal(int)

    def __init__(
        self,
        scale: float = 1.0,
        overlay: OverlayPalette | None = None,
    ) -> None:
        super().__init__()
        self._scale = scale
        self._overlay = overlay or OverlayPalette()
        self._results: list[Result] = []
        self._tiles: list[_IconTile] = []
        self._current = -1
        self._hover_armed = False

        self._container = _FlowContainer()
        self._container.setObjectName("iconsBox")
        self._container.setStyleSheet("#iconsBox{background:transparent;}")
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(False)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        _transparent_scroll(self._scroll, self._overlay)
        self._scroll.setWidget(self._container)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._scroll)
        self._apply_container_metrics()

    def _tile_size(self) -> tuple[int, int]:
        scale = self._scale
        icon_px = max(32, round(56 * scale))
        title_px = max(9, round(11 * scale))
        tile_w = max(96, round(124 * scale))
        tile_h = icon_px + title_px * 2 + round(28 * scale)
        return tile_w, tile_h

    def _apply_container_metrics(self) -> None:
        margin = max(4, round(8 * self._scale))
        gap = max(8, round(12 * self._scale))
        self._container.set_margins(margin, margin, margin, margin)
        self._container.set_spacing(gap, gap)

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        _transparent_scroll(self._scroll, overlay)
        for tile in self._tiles:
            tile.set_overlay_palette(overlay)

    def set_scale(self, scale: float) -> None:
        if scale == self._scale:
            return
        self._scale = scale
        self._apply_container_metrics()
        self._rebuild()

    def set_results(self, results: list[Result]) -> None:
        self._results = list(results)
        self._current = -1
        self._rebuild()
        if self._results:
            self.set_current_index(0, emit=False)

    def _clear_tiles(self) -> None:
        for tile in self._tiles:
            tile.setParent(None)
            tile.deleteLater()
        self._tiles = []
        self._container.set_tiles([])

    def _rebuild(self) -> None:
        self._clear_tiles()
        size = self._tile_size()
        for index, r in enumerate(self._results):
            tile = _IconTile(r, self._scale, self._overlay, size)
            tile.clicked.connect(
                lambda r=r: self.result_activated.emit(r)
            )
            tile.hovered.connect(
                lambda i=index: self._on_tile_hovered(i)
            )
            tile.close_clicked.connect(
                lambda r=r: self.close_requested.emit(r)
            )
            self._tiles.append(tile)
        self._container.set_tiles(self._tiles)
        self._relayout()
        self._update_selection()

    def _relayout(self) -> None:
        width = self._scroll.viewport().width()
        if width <= 0:
            width = max(1, self.width() - 4)
        self._container.set_max_content_width(width)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._relayout()

    def relayout(self) -> None:
        self._relayout()

    def _on_tile_hovered(self, index: int) -> None:
        if self._hover_armed and index != self._current:
            self.set_current_index(index, emit=True)

    def _update_selection(self) -> None:
        for i, tile in enumerate(self._tiles):
            tile.set_selected(i == self._current)

    def current_index(self) -> int:
        return self._current

    def set_current_index(self, index: int, *, emit: bool = False) -> None:
        if not self._tiles:
            self._current = -1
            return
        index = max(0, min(len(self._tiles) - 1, index))
        changed = index != self._current
        self._current = index
        self._update_selection()
        self.ensure_current_visible()
        if emit and changed:
            self.selection_changed.emit(index)

    def ensure_current_visible(self) -> None:
        if 0 <= self._current < len(self._tiles):
            tile = self._tiles[self._current]
            self._scroll.ensureWidgetVisible(tile, 0, max(8, round(12 * self._scale)))

    def _rows(self) -> list[list[int]]:
        """Group tile indices into visual rows (top to bottom, left to right)."""
        self._relayout()
        rows: list[tuple[int, list[tuple[int, int]]]] = []
        tol = max(2, self._tiles[0].height() // 2 if self._tiles else 2)
        for i, tile in enumerate(self._tiles):
            g = tile.geometry()
            if rows and abs(rows[-1][0] - g.y()) <= tol:
                rows[-1][1].append((g.x(), i))
            else:
                rows.append((g.y(), [(g.x(), i)]))
        return [
            [i for _x, i in sorted(items, key=lambda pair: pair[0])]
            for _y, items in rows
        ]

    def handles_key(self, key: int) -> bool:
        return key in (
            Qt.Key_Up,
            Qt.Key_Down,
            Qt.Key_Left,
            Qt.Key_Right,
        )

    def move_selection(self, key: int) -> bool:
        if not self.handles_key(key):
            return False
        if not self._tiles:
            return True
        if self._current < 0:
            self.set_current_index(0)
            return True
        rows = self._rows()
        row_idx = 0
        col_idx = 0
        for r, row in enumerate(rows):
            if self._current in row:
                row_idx = r
                col_idx = row.index(self._current)
                break
        if key == Qt.Key_Left and col_idx > 0:
            col_idx -= 1
        elif key == Qt.Key_Right and col_idx < len(rows[row_idx]) - 1:
            col_idx += 1
        elif key == Qt.Key_Up and row_idx > 0:
            row_idx -= 1
            col_idx = min(col_idx, len(rows[row_idx]) - 1)
        elif key == Qt.Key_Down and row_idx < len(rows) - 1:
            row_idx += 1
            col_idx = min(col_idx, len(rows[row_idx]) - 1)
        self.set_current_index(rows[row_idx][col_idx], emit=True)
        return True

    def set_hover_armed(self, armed: bool) -> None:
        self._hover_armed = armed

    def update_previews(self, previews: dict[int, QPixmap]) -> None:
        return


# ---------------------------------------------------------------------------
# Compact row list (modal Small style + vertical dock)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RowMetrics:
    icon_px: int
    title_px: int
    subtitle_px: int
    row_h: int
    pad_h: int
    gap: int


@dataclass(frozen=True)
class DockMetrics:
    icon_px: int
    title_px: int
    subtitle_px: int
    row_h: int
    tile_w: int
    tile_h: int
    vertical_width: int
    search_h: int
    margin: int
    spacing: int
    horizontal_height: int

    def row_metrics(self) -> RowMetrics:
        return RowMetrics(
            icon_px=self.icon_px,
            title_px=self.title_px,
            subtitle_px=self.subtitle_px,
            row_h=self.row_h,
            pad_h=self.margin,
            gap=max(8, self.spacing),
        )


_DOCK_TIERS = {
    "small": {
        "icon": 24,
        "title": 12,
        "subtitle": 9,
        "row_h": 38,
        "tile_w": 64,
        "tile_h": 62,
        "vertical_width": 260,
        "search_h": 30,
        "margin": 7,
        "spacing": 6,
    },
    "medium": {
        "icon": 32,
        "title": 14,
        "subtitle": 11,
        "row_h": 46,
        "tile_w": 70,
        "tile_h": 72,
        "vertical_width": 300,
        "search_h": 34,
        "margin": 8,
        "spacing": 7,
    },
    "large": {
        "icon": 42,
        "title": 17,
        "subtitle": 13,
        "row_h": 60,
        "tile_w": 88,
        "tile_h": 84,
        "vertical_width": 380,
        "search_h": 42,
        "margin": 10,
        "spacing": 9,
    },
}


def dock_metrics(icon_size: str, scale: float) -> DockMetrics:
    base = _DOCK_TIERS.get(icon_size, _DOCK_TIERS["medium"])
    margin = max(6, round(base["margin"] * scale))
    spacing = max(5, round(base["spacing"] * scale))
    search_h = max(30, round(base["search_h"] * scale))
    icon_px = max(14, round(base["icon"] * scale))
    title_px = max(10, round(base["title"] * scale))
    subtitle_px = max(9, round(base["subtitle"] * scale))
    row_h = max(icon_px + 14, round(base["row_h"] * scale))
    tile_w = max(icon_px + 34, round(base["tile_w"] * scale))
    tile_h = max(
        icon_px + title_px + 24,
        round(base["tile_h"] * scale),
    )
    vertical_width = max(180, round(base["vertical_width"] * scale))
    # Root margins + search row + gap + horizontal tile row + room for the
    # 4px inner padding and the horizontal scrollbar.
    h_scroll = max(10, round(12 * scale))
    horizontal_height = margin * 2 + search_h + spacing + tile_h + h_scroll
    return DockMetrics(
        icon_px=icon_px,
        title_px=title_px,
        subtitle_px=subtitle_px,
        row_h=row_h,
        tile_w=tile_w,
        tile_h=tile_h,
        vertical_width=vertical_width,
        search_h=search_h,
        margin=margin,
        spacing=spacing,
        horizontal_height=horizontal_height,
    )


def small_row_metrics(scale: float) -> RowMetrics:
    icon_px = max(14, round(18 * scale))
    title_px = max(11, round(13 * scale))
    subtitle_px = max(10, round(11 * scale))
    return RowMetrics(
        icon_px=icon_px,
        title_px=title_px,
        subtitle_px=subtitle_px,
        row_h=max(30, round(38 * scale)),
        pad_h=max(6, round(10 * scale)),
        gap=max(6, round(8 * scale)),
    )


class _ResultRow(QFrame):
    clicked = Signal()
    hovered = Signal()
    close_clicked = Signal()

    def __init__(
        self,
        result: Result,
        metrics: RowMetrics,
        overlay: OverlayPalette,
        *,
        dock: bool = False,
    ) -> None:
        super().__init__()
        self._result = result
        self._metrics = metrics
        self._overlay = overlay
        self._dock = dock
        self._selected = False
        self._pointer_inside = False
        self.setFixedHeight(metrics.row_h)

        self._icon_lbl = QLabel()
        self._icon_lbl.setFixedSize(metrics.icon_px, metrics.icon_px)
        self._icon_lbl.setAlignment(Qt.AlignCenter)
        pix = _cached_scaled_icon(result.icon_path, metrics.icon_px)
        if not pix.isNull():
            self._icon_lbl.setPixmap(pix)
        else:
            self._icon_lbl.setText("▢")
        self._icon_lbl.setStyleSheet("background:transparent;")

        self._title_lbl = ElidedLabel(result.name)
        self._title_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._title_lbl.setToolTip(result.name)

        self._subtitle_lbl = _SubtitleLabel(result.subtitle)
        self._subtitle_lbl.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._subtitle_lbl.setToolTip(result.subtitle)

        self._close_btn: QToolButton | None = None
        if dock:
            # Dock rows stack title + app name, like a dock/Spotlight result.
            self._subtitle_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
            self._text_col = QWidget()
            self._text_col.setStyleSheet("background:transparent;")
            text_lay = QVBoxLayout(self._text_col)
            text_lay.setContentsMargins(0, 0, 0, 0)
            text_lay.setSpacing(max(1, round(2 * self._scale_for(metrics))))
            text_lay.addWidget(self._title_lbl)
            text_lay.addWidget(self._subtitle_lbl)

            lay = QHBoxLayout(self)
            right_pad = metrics.pad_h
            if result.is_window:
                close_d = max(18, round(metrics.icon_px * 0.5))
                right_pad += close_d + metrics.gap
            lay.setContentsMargins(metrics.pad_h, 0, right_pad, 0)
            lay.setSpacing(metrics.gap)
            lay.addWidget(self._icon_lbl)
            lay.addWidget(self._text_col, stretch=1, alignment=Qt.AlignVCenter)
        else:
            self._subtitle_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            max_sub_w = max(70, round(140 * self._scale_for(metrics)))
            self._subtitle_lbl.setMaximumWidth(max_sub_w)
            self._subtitle_lbl.setFixedWidth(
                min(
                    max_sub_w,
                    max(
                        40,
                        QFontMetrics(self._subtitle_lbl.font()).horizontalAdvance(
                            result.subtitle or ""
                        )
                        + 6,
                    ),
                )
            )

            lay = QHBoxLayout(self)
            lay.setContentsMargins(metrics.pad_h, 0, metrics.pad_h, 0)
            lay.setSpacing(metrics.gap)
            lay.addWidget(self._icon_lbl)
            lay.addWidget(self._title_lbl, stretch=1)
            lay.addWidget(self._subtitle_lbl)

        if result.is_window:
            diameter = (
                max(18, round(metrics.icon_px * 0.5))
                if dock
                else max(14, round(metrics.row_h * 0.4))
            )
            self._close_btn = _close_button(
                self, self._scale_for(metrics), diameter=diameter
            )
            self._close_btn.clicked.connect(self.close_clicked.emit)
            if not dock:
                lay.addWidget(self._close_btn)

        self._apply_style()
        self._update_close_visibility()

    @staticmethod
    def _scale_for(metrics: RowMetrics) -> float:
        return max(0.75, metrics.title_px / 13.0)

    def set_selected(self, on: bool) -> None:
        if self._selected == on:
            return
        self._selected = on
        self._apply_style()
        self._update_close_visibility()

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._apply_style()

    def _update_close_visibility(self) -> None:
        if self._close_btn is not None:
            if self._dock:
                self._close_btn.setVisible(self._selected or self._pointer_inside)
            else:
                self._close_btn.setVisible(True)

    def _apply_style(self) -> None:
        ov = self._overlay
        m = self._metrics
        if self._dock:
            if self._selected:
                bg = _dock_selection(ov)
            elif self._pointer_inside:
                bg = ov.hover
            else:
                bg = "transparent"
            title = ov.text
            sub = ov.muted
            self.setStyleSheet(
                f"_ResultRow{{background:{bg};border-radius:14px;}}"
                f"QLabel{{background:transparent;}}"
            )
            self._title_lbl.setStyleSheet(
                f"color:{title};font-size:{m.title_px}px;font-weight:600;"
                "background:transparent;"
            )
            self._subtitle_lbl.setStyleSheet(
                f"color:{sub};font-size:{m.subtitle_px}px;background:transparent;"
            )
            return
        if self._selected:
            bg = _accent(ov)
            title = _accent_text(ov)
            sub = _accent_text(ov)
        else:
            bg = "transparent"
            title = ov.text
            sub = ov.muted
        self.setStyleSheet(
            f"_ResultRow{{background:{bg};border-radius:{SELECTION_RADIUS}px;}}"
            f"QLabel{{background:transparent;}}"
        )
        self._title_lbl.setStyleSheet(
            f"color:{title};font-size:{m.title_px}px;background:transparent;"
        )
        self._subtitle_lbl.setStyleSheet(
            f"color:{sub};font-size:{m.subtitle_px}px;background:transparent;"
        )

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self._dock and self._close_btn is not None:
            b = self._close_btn
            b.move(
                self.width() - self._metrics.pad_h - b.width(),
                (self.height() - b.height()) // 2,
            )
            b.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = True
        if self._dock:
            self._apply_style()
            self._update_close_visibility()
        self.hovered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = False
        if self._dock:
            self._apply_style()
            self._update_close_visibility()
        super().leaveEvent(event)


class RowListView(QWidget):
    """Vertical list of compact result rows (Small style / left-right dock)."""

    result_activated = Signal(object)
    close_requested = Signal(object)
    selection_changed = Signal(int)

    def __init__(
        self,
        metrics: RowMetrics,
        overlay: OverlayPalette | None = None,
        object_name: str = "rowList",
        *,
        dock: bool = False,
    ) -> None:
        super().__init__()
        self._metrics = metrics
        self._overlay = overlay or OverlayPalette()
        self._dock = dock
        self._results: list[Result] = []
        self._rows: list[_ResultRow] = []
        self._current = -1
        self._hover_armed = False
        self._syncing = False
        self._finalizing = False

        self._list = QListWidget()
        self._list.setObjectName(object_name)
        self._list.setFocusPolicy(Qt.NoFocus)
        self._list.setUniformItemSizes(True)
        self._list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._list.setFrameShape(QFrame.NoFrame)
        self._list.setMouseTracking(True)
        self._list.currentRowChanged.connect(self._on_row_changed)
        self._list.setStyleSheet(
            f"#{object_name}{{background:transparent;border:none;outline:0;}}"
            f"QListWidget::item{{background:transparent;border:none;}}"
            + scrollbar_style(self._overlay)
        )

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._list)

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._apply_list_style()
        for row in self._rows:
            row.set_overlay_palette(overlay)

    def _apply_list_style(self) -> None:
        name = self._list.objectName()
        self._list.setStyleSheet(
            f"#{name}{{background:transparent;border:none;outline:0;}}"
            f"QListWidget::item{{background:transparent;border:none;}}"
            + scrollbar_style(self._overlay)
        )

    def set_scale(self, scale: float) -> None:
        self.set_row_metrics(small_row_metrics(scale))

    def set_row_metrics(self, metrics: RowMetrics) -> None:
        if metrics == self._metrics:
            return
        self._metrics = metrics
        if self._results:
            self._rebuild()

    def set_results(self, results: list[Result]) -> None:
        self._results = list(results)
        self._current = -1
        self._rebuild()
        if self._results:
            self.set_current_index(0, emit=False)

    def _rebuild(self) -> None:
        self._finalizing = True
        self._list.blockSignals(True)
        self._list.clear()
        self._rows = []
        self._list.blockSignals(False)
        self._finalizing = False
        for index, r in enumerate(self._results):
            item = QListWidgetItem()
            item.setSizeHint(
                QSize(max(1, self._list.viewport().width()), self._metrics.row_h)
            )
            self._list.addItem(item)
            row = _ResultRow(
                r, self._metrics, self._overlay, dock=self._dock
            )
            row.clicked.connect(
                lambda i=index, r=r: self._on_row_clicked(i, r)
            )
            row.hovered.connect(lambda i=index: self._on_row_hovered(i))
            row.close_clicked.connect(
                lambda r=r: self.close_requested.emit(r)
            )
            self._list.setItemWidget(item, row)
            self._rows.append(row)
        self._sync_row_widths()
        self._update_selection()

    def _sync_row_widths(self) -> None:
        width = max(1, self._list.viewport().width())
        self._list.blockSignals(True)
        for index in range(self._list.count()):
            item = self._list.item(index)
            if item is None:
                continue
            if item.sizeHint().width() != width:
                item.setSizeHint(QSize(width, self._metrics.row_h))
            row = self._list.itemWidget(item)
            if row is not None and row.width() != width:
                row.resize(width, self._metrics.row_h)
        self._list.blockSignals(False)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._sync_row_widths()

    def showEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().showEvent(event)
        self._sync_row_widths()

    def _on_row_clicked(self, index: int, result: Result) -> None:
        self.set_current_index(index, emit=False)
        self.result_activated.emit(result)

    def _on_row_hovered(self, index: int) -> None:
        if self._hover_armed and index != self._current:
            self.set_current_index(index, emit=True)

    def current_index(self) -> int:
        return self._current

    def set_current_index(self, index: int, *, emit: bool = False) -> None:
        if not self._rows:
            self._current = -1
            return
        index = max(0, min(len(self._rows) - 1, index))
        changed = index != self._current
        self._current = index
        self._syncing = True
        self._list.setCurrentRow(index)
        self._syncing = False
        self._update_selection()
        self.ensure_current_visible()
        if emit and changed:
            self.selection_changed.emit(index)

    def _on_row_changed(self, row: int) -> None:
        if self._syncing or self._finalizing:
            return
        if 0 <= row < len(self._rows):
            self._current = row
            self._update_selection()
            self.ensure_current_visible()
            self.selection_changed.emit(row)

    def _update_selection(self) -> None:
        for i, row in enumerate(self._rows):
            row.set_selected(i == self._current)

    def ensure_current_visible(self) -> None:
        if 0 <= self._current < self._list.count():
            item = self._list.item(self._current)
            if item is not None:
                self._list.scrollToItem(item, QAbstractItemView.EnsureVisible)

    def handles_key(self, key: int) -> bool:
        return key in (Qt.Key_Up, Qt.Key_Down)

    def move_selection(self, key: int) -> bool:
        if not self.handles_key(key):
            return False
        n = len(self._rows)
        if n == 0:
            return True
        cur = self._current if 0 <= self._current < n else 0
        if key == Qt.Key_Up:
            cur = cur - 1 if cur > 0 else n - 1
        else:
            cur = cur + 1 if cur < n - 1 else 0
        self.set_current_index(cur, emit=True)
        return True

    def set_hover_armed(self, armed: bool) -> None:
        self._hover_armed = armed

    def update_previews(self, previews: dict[int, QPixmap]) -> None:
        return


class SmallView(RowListView):
    def __init__(
        self,
        scale: float = 1.0,
        overlay: OverlayPalette | None = None,
    ) -> None:
        self._scale = scale
        super().__init__(
            small_row_metrics(scale),
            overlay=overlay,
            object_name="smallResultsBox",
        )

    def set_scale(self, scale: float) -> None:
        self._scale = scale
        self.set_row_metrics(small_row_metrics(scale))


# ---------------------------------------------------------------------------
# Horizontal dock strip (top / bottom)
# ---------------------------------------------------------------------------


class _DockTile(QFrame):
    clicked = Signal()
    hovered = Signal()
    close_clicked = Signal()

    def __init__(
        self,
        result: Result,
        metrics: DockMetrics,
        scale: float,
        overlay: OverlayPalette,
    ) -> None:
        super().__init__()
        self._result = result
        self._overlay = overlay
        self._scale = scale
        self._selected = False
        self._pointer_inside = False
        self.setFixedSize(metrics.tile_w, metrics.tile_h)

        self._icon_lbl = QLabel()
        self._icon_lbl.setAlignment(Qt.AlignCenter)
        self._icon_lbl.setFixedSize(metrics.icon_px, metrics.icon_px)
        pix = _cached_scaled_icon(result.icon_path, metrics.icon_px)
        if not pix.isNull():
            self._icon_lbl.setPixmap(pix)
        else:
            self._icon_lbl.setText("▢")
        self._icon_lbl.setStyleSheet("background:transparent;")

        self._title_lbl = ElidedLabel(result.name)
        self._title_lbl.setAlignment(Qt.AlignHCenter | Qt.AlignVCenter)
        self._title_lbl.setToolTip(result.name)

        lay = QVBoxLayout(self)
        pad = max(5, round(8 * scale))
        lay.setContentsMargins(pad, pad, pad, pad)
        lay.setSpacing(max(3, round(5 * scale)))
        lay.addWidget(self._icon_lbl, alignment=Qt.AlignCenter)
        lay.addWidget(self._title_lbl)

        self._close_btn: QToolButton | None = None
        if result.is_window:
            self._close_btn = _close_button(self, scale)
            self._close_btn.clicked.connect(self.close_clicked.emit)

        self._metrics = metrics
        self._apply_style()
        self._update_close_visibility()

    def set_selected(self, on: bool) -> None:
        if self._selected == on:
            return
        self._selected = on
        self._apply_style()
        self._update_close_visibility()

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._apply_style()

    def _apply_style(self) -> None:
        ov = self._overlay
        if self._selected:
            fill = _dock_selection(ov)
        elif self._pointer_inside:
            fill = ov.hover
        else:
            fill = "transparent"
        color = ov.text
        self.setStyleSheet(
            f"_DockTile{{background:{fill};border-radius:14px;}}"
            f"QLabel{{background:transparent;color:{color};"
            f"font-size:{self._metrics.title_px}px;font-weight:600;}}"
        )

    def _update_close_visibility(self) -> None:
        if self._close_btn is not None:
            self._close_btn.setVisible(self._selected or self._pointer_inside)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        if self._close_btn is not None:
            b = self._close_btn
            b.move(self.width() - b.width() - 4, 4)
            b.raise_()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = True
        self._apply_style()
        self._update_close_visibility()
        self.hovered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = False
        self._apply_style()
        self._update_close_visibility()
        super().leaveEvent(event)


class DockHorizontalView(QWidget):
    result_activated = Signal(object)
    close_requested = Signal(object)
    selection_changed = Signal(int)

    def __init__(
        self,
        metrics: DockMetrics,
        scale: float = 1.0,
        overlay: OverlayPalette | None = None,
    ) -> None:
        super().__init__()
        self._metrics = metrics
        self._scale = scale
        self._overlay = overlay or OverlayPalette()
        self._results: list[Result] = []
        self._tiles: list[_DockTile] = []
        self._current = -1
        self._hover_armed = False

        self._inner = QWidget()
        self._inner.setObjectName("dockStrip")
        self._inner.setStyleSheet("#dockStrip{background:transparent;}")
        self._strip = QHBoxLayout(self._inner)
        self._strip.setContentsMargins(2, 2, 2, 2)
        self._strip.setSpacing(metrics.spacing)
        self._strip.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)

        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(False)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self._scroll.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        _transparent_scroll(self._scroll, self._overlay)
        self._scroll.setWidget(self._inner)
        self._inner.setFixedHeight(metrics.tile_h + 4)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.addWidget(self._scroll)

    def _apply_scroll_style(self) -> None:
        _transparent_scroll(self._scroll, self._overlay)

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        if overlay == self._overlay:
            return
        self._overlay = overlay
        self._apply_scroll_style()
        for tile in self._tiles:
            tile.set_overlay_palette(overlay)

    def set_scale(self, scale: float) -> None:
        self._scale = scale

    def set_dock_metrics(self, metrics: DockMetrics, scale: float) -> None:
        if metrics == self._metrics and scale == self._scale:
            return
        self._metrics = metrics
        self._scale = scale
        self._apply_scroll_style()
        if self._results:
            self._rebuild()

    def set_results(self, results: list[Result]) -> None:
        self._results = list(results)
        self._current = -1
        self._rebuild()
        if self._results:
            self.set_current_index(0, emit=False)

    def _clear_tiles(self) -> None:
        while self._strip.count():
            item = self._strip.takeAt(0)
            w = item.widget()
            if w is not None:
                w.setParent(None)
                w.deleteLater()
        self._tiles = []

    def _rebuild(self) -> None:
        self._clear_tiles()
        self._inner.setFixedHeight(self._metrics.tile_h + 4)
        self._strip.setSpacing(self._metrics.spacing)
        for index, r in enumerate(self._results):
            tile = _DockTile(r, self._metrics, self._scale, self._overlay)
            tile.clicked.connect(lambda r=r: self.result_activated.emit(r))
            tile.hovered.connect(lambda i=index: self._on_tile_hovered(i))
            tile.close_clicked.connect(
                lambda r=r: self.close_requested.emit(r)
            )
            self._strip.addWidget(tile)
            self._tiles.append(tile)
        n = len(self._tiles)
        if n:
            width = (
                4
                + n * self._metrics.tile_w
                + max(0, n - 1) * self._metrics.spacing
            )
        else:
            width = 1
        self._inner.setFixedWidth(max(1, width))
        self._update_selection()

    def _on_tile_hovered(self, index: int) -> None:
        if self._hover_armed and index != self._current:
            self.set_current_index(index, emit=True)

    def current_index(self) -> int:
        return self._current

    def set_current_index(self, index: int, *, emit: bool = False) -> None:
        if not self._tiles:
            self._current = -1
            return
        index = max(0, min(len(self._tiles) - 1, index))
        changed = index != self._current
        self._current = index
        self._update_selection()
        self.ensure_current_visible()
        if emit and changed:
            self.selection_changed.emit(index)

    def _update_selection(self) -> None:
        for i, tile in enumerate(self._tiles):
            tile.set_selected(i == self._current)

    def ensure_current_visible(self) -> None:
        if 0 <= self._current < len(self._tiles):
            tile = self._tiles[self._current]
            self._scroll.ensureWidgetVisible(
                tile, max(12, self._metrics.tile_w // 2), 0
            )

    def handles_key(self, key: int) -> bool:
        return key in (Qt.Key_Left, Qt.Key_Right)

    def move_selection(self, key: int) -> bool:
        if not self.handles_key(key):
            return False
        n = len(self._tiles)
        if n == 0:
            return True
        cur = self._current if 0 <= self._current < n else 0
        if key == Qt.Key_Left:
            cur = cur - 1 if cur > 0 else n - 1
        else:
            cur = cur + 1 if cur < n - 1 else 0
        self.set_current_index(cur, emit=True)
        return True

    def set_hover_armed(self, armed: bool) -> None:
        self._hover_armed = armed

    def update_previews(self, previews: dict[int, QPixmap]) -> None:
        return
