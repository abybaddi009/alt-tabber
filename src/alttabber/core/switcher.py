"""Alt+Tab style app switcher and per-app window switcher.

*SwitcherOverlay* is a frameless, horizontal icon strip shown instantly on
the switcher hotkey. *SwitcherController* implements ``SwitcherHandler`` and
drives the overlay + activation, reusing MRU ordering for apps and AX
window enumeration for per-app windows.
"""

from __future__ import annotations

import sys

from dataclasses import dataclass

from PySide6.QtCore import QObject, QPoint, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QCursor, QFont, QFontMetrics, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QGraphicsDropShadowEffect,
    QFrame,
    QHBoxLayout,
    QLabel,
    QStackedLayout,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ..backends.base import AppProvider, WindowInfo, WindowProvider
from .activation import activate_window_reliably
from .config import Config
from .mru import MRUTracker, WindowMRUTracker
from .paths import close_icon_path
from .previews import PreviewService
from .screens import target_screen
from .theme import (
    OverlayPalette,
    Tokens,
    OVERLAY_RADIUS,
    SELECTION_RADIUS,
    glass_enabled_for,
    glass_overlay_palette,
    paint_styled_background,
    overlay_palette_from_config,
    ui_scale,
)


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass
class _AppEntry:
    key: str  # bundle_id or app_name
    name: str
    icon_path: str | None
    bundle_id: str | None
    # A representative window (e.g. the first one seen) used for the
    # preview thumbnail -- app entries aren't tied to one specific window.
    window_id: int | None = None
    # How many windows the app has open; shown as a badge on the tile.
    window_count: int = 0


@dataclass
class _WindowEntry:
    window_id: int
    title: str
    app_name: str
    icon_path: str | None
    bundle_id: str | None


# ---------------------------------------------------------------------------
# Overlay widget
# ---------------------------------------------------------------------------


_icon_pixmap_cache: dict[tuple[str, int], QPixmap] = {}


def _scaled_for_screen(pix: QPixmap, width: int, height: int) -> QPixmap:
    """Aspect-fit ``pix`` to a logical size at full Retina/HiDPI resolution."""
    app = QApplication.instance()
    dpr = app.devicePixelRatio() if app is not None else 1.0
    out = pix.scaled(
        round(width * dpr),
        round(height * dpr),
        Qt.KeepAspectRatio,
        Qt.SmoothTransformation,
    )
    out.setDevicePixelRatio(dpr)
    return out


def _cached_scaled_icon(icon_path: str | None, size: int) -> QPixmap:
    """Return ``icon_path`` decoded and scaled to ``size``, cached by path+size.

    Tile construction reloads and rescales the same handful of app icons on
    every keystroke (results list + overview grid rebuild); caching avoids
    repeating the disk read and ``SmoothTransformation`` scale for icons
    that never change.
    """
    if not icon_path:
        return QPixmap()
    key = (icon_path, size)
    pix = _icon_pixmap_cache.get(key)
    if pix is None:
        raw = QPixmap(icon_path)
        pix = (
            _scaled_for_screen(raw, size, size)
            if not raw.isNull()
            else raw
        )
        _icon_pixmap_cache[key] = pix
    return pix



_close_icon_cache: dict[int, QIcon | None] = {}
_close_icon_path: str | None = None


def _close_icon(size: int) -> QIcon | None:
    """Return the bundled close-button icon scaled to ``size``, cached.

    Resolves ``assets/close.png`` once (lazily) and caches the decoded
    QIcon by size so the 512px source is only decoded/scaled once per size
    tier even when dozens of tiles are built in a single overview rebuild.
    Returns None if the asset is unavailable so callers can fall back.
    """
    global _close_icon_path
    if _close_icon_path is None:
        p = close_icon_path()
        _close_icon_path = str(p) if p is not None else ""
    if not _close_icon_path:
        return None
    icon = _close_icon_cache.get(size)
    if icon is None:
        pix = _cached_scaled_icon(_close_icon_path, size)
        if pix.isNull():
            icon = None
        else:
            icon = QIcon(pix)
        _close_icon_cache[size] = icon
    return icon


def _parse_qcolor(value: str, fallback: QColor) -> QColor:
    """Parse the CSS colors used in theme files (hex or rgba()) for painting."""
    color = QColor(value)
    if color.isValid():
        return color
    if value.startswith("rgba(") and value.endswith(")"):
        parts = [p.strip() for p in value[5:-1].split(",")]
        if len(parts) == 4:
            try:
                r, g, b = (int(float(p)) for p in parts[:3])
                alpha = parts[3]
                a = round(float(alpha[:-1]) * 2.55) if alpha.endswith("%") else int(float(alpha))
                return QColor(r, g, b, max(0, min(255, a)))
            except ValueError:
                pass
    return fallback


# Corner radius of window thumbnails, in tiles and the large preview.
_PREVIEW_RADIUS = 8


def _rounded_pixmap(pix: QPixmap) -> QPixmap:
    """Return ``pix`` clipped to rounded corners."""
    if pix.isNull():
        return pix
    out = QPixmap(pix.size())
    out.setDevicePixelRatio(pix.devicePixelRatio())
    out.fill(Qt.transparent)
    path = QPainterPath()
    path.addRoundedRect(QRectF(QPointF(0, 0), out.deviceIndependentSize()), _PREVIEW_RADIUS, _PREVIEW_RADIUS)
    painter = QPainter(out)
    painter.setRenderHint(QPainter.Antialiasing)
    painter.setClipPath(path)
    painter.drawPixmap(0, 0, pix)
    painter.end()
    return out


def _palette_accent(overlay: OverlayPalette) -> str:
    if overlay.accent:
        return overlay.accent
    return Tokens().accent


def _palette_accent_text(overlay: OverlayPalette) -> str:
    if overlay.accent_text:
        return overlay.accent_text
    return Tokens().accent_text


def _with_count_badge(
    pix: QPixmap,
    count: int,
    scale: float = 1.0,
    overlay: OverlayPalette | None = None,
) -> QPixmap:
    """Return a copy of ``pix`` with a window-count badge in the top-right."""
    if pix.isNull():
        return pix
    out = QPixmap(pix)
    text = str(count) if count < 100 else "99+"
    font = QFont()
    font.setPixelSize(max(8, round(11 * scale)))
    font.setBold(True)
    fm = QFontMetrics(font)
    h = max(14, round(18 * scale))
    w = max(h, fm.horizontalAdvance(text) + round(10 * scale))
    rect = QRect(round(out.deviceIndependentSize().width()) - w - 3, 3, w, h)
    accent = _palette_accent(overlay) if overlay is not None else ""
    badge_bg = (
        _parse_qcolor(accent, QColor(59, 130, 246))
        if accent
        else QColor(59, 130, 246)
    )
    accent_text = (
        _palette_accent_text(overlay) if overlay is not None else "#ffffff"
    )
    badge_fg = _parse_qcolor(accent_text, QColor("#ffffff"))
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    p.setPen(Qt.NoPen)
    p.setBrush(badge_bg)
    p.drawRoundedRect(rect, h / 2, h / 2)
    p.setPen(badge_fg)
    p.setFont(font)
    p.drawText(rect, Qt.AlignCenter, text)
    p.end()
    return out



class _ItemWidget(QFrame):
    """A single tile; highlights when selected.

    Renders either a small app icon (default theme) or, when a window
    screenshot is supplied, a larger preview thumbnail. Preview tiles show
    a small app icon before a middle-elided title; ``badge_count`` (used
    for non-expanded app entries) overlays a window-count badge on the
    image's top-right corner.

    Emits :pyattr:`clicked` on a left-button press so the launcher palette
    can use the same tiles as the switcher overlay for its overview grid.
    Emits :pyattr:`hovered` on mouse enter so the switcher overlay can
    move its selection to whichever tile the pointer is over.
    Emits :pyattr:`close_clicked` when a window tile's top-right close
    button (``closable=True``) is pressed, so the host can close the
    backing window without activating it.
    """

    clicked = Signal()
    hovered = Signal()
    close_clicked = Signal()

    def __init__(
        self,
        icon_path: str | None,
        label: str,
        preview: QPixmap | None = None,
        badge_count: int | None = None,
        preview_size: tuple[int, int] = (176, 110),
        scale: float = 1.0,
        closable: bool = False,
        overlay: OverlayPalette | None = None,
    ) -> None:
        super().__init__()
        self._selected = False
        self._overlay = overlay or OverlayPalette()
        self.setObjectName("switcherItem")
        has_preview = preview is not None and not preview.isNull()
        self._has_preview = has_preview
        self._preview_size = preview_size
        self._badge_count = badge_count
        self._scale = scale
        self._pointer_inside = False
        self._close_btn: QToolButton | None = None

        app_icon_px = max(24, round(64 * scale))
        inline_icon_px = max(12, round(16 * scale))
        text_width = max(72, round(96 * scale))
        font_pt = max(8, round(11 * scale))
        w_overhead = round(20 * scale)
        h_overhead = round(42 * scale)

        self._image_lbl = image_lbl = QLabel()
        image_lbl.setAlignment(Qt.AlignCenter)
        if has_preview:
            image_lbl.setFixedSize(*preview_size)
            pix = _scaled_for_screen(preview, *preview_size)
            pix = _rounded_pixmap(pix)
            if badge_count:
                pix = _with_count_badge(pix, badge_count, scale, self._overlay)
            image_lbl.setPixmap(pix)
            shadow = QGraphicsDropShadowEffect(image_lbl)
            shadow.setBlurRadius(10)
            shadow.setOffset(0, 2)
            shadow.setColor(QColor(0, 0, 0, 90))
            image_lbl.setGraphicsEffect(shadow)
        else:
            pix = _cached_scaled_icon(icon_path, app_icon_px)
            if not pix.isNull():
                if badge_count:
                    pix = _with_count_badge(pix, badge_count, scale, self._overlay)
                image_lbl.setPixmap(pix)
            else:
                image_lbl.setFixedSize(app_icon_px, app_icon_px)
                image_lbl.setText("▢")

        f = QFont()
        f.setPointSize(font_pt)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(6, 6, 6, 6)
        lay.setSpacing(4)
        lay.addWidget(image_lbl)

        if has_preview:
            # [16px app icon] [middle-elided title], centered as one unit.
            title_row = QHBoxLayout()
            title_row.setContentsMargins(0, 0, 0, 0)
            title_row.setSpacing(4)
            title_row.addStretch(1)

            text_avail = preview_size[0]
            icon_pix = _cached_scaled_icon(icon_path, inline_icon_px)
            if not icon_pix.isNull():
                icon_lbl = QLabel()
                icon_lbl.setPixmap(icon_pix)
                title_row.addWidget(icon_lbl)
                text_avail -= inline_icon_px + 4

            text_lbl = QLabel(QFontMetrics(f).elidedText(label, Qt.ElideMiddle, text_avail))
            text_lbl.setFont(f)
            title_row.addWidget(text_lbl)
            title_row.addStretch(1)
            lay.addLayout(title_row)
            self.setToolTip(label)
        else:
            text_lbl = QLabel(label)
            text_lbl.setWordWrap(True)
            text_lbl.setAlignment(Qt.AlignCenter)
            text_lbl.setFont(f)
            text_lbl.setMaximumWidth(text_width)
            lay.addWidget(text_lbl)

        if has_preview:
            self.setFixedSize(preview_size[0] + w_overhead, preview_size[1] + h_overhead)
        else:
            self.setFixedSize(max(72, round(108 * scale)), max(72, round(110 * scale)))
        self._text_lbl = text_lbl
        self._update_style()
        self._closable = closable
        if closable:
            self._build_close_button(scale)

    def set_preview_pixmap(self, preview: QPixmap) -> bool:
        """Swap this tile's thumbnail in place (same size, same selection)."""
        if not self._has_preview or preview is None or preview.isNull():
            return False
        pix = _scaled_for_screen(preview, *self._preview_size)
        pix = _rounded_pixmap(pix)
        if self._badge_count:
            pix = _with_count_badge(
                pix, self._badge_count, self._scale, self._overlay
            )
        self._image_lbl.setPixmap(pix)
        self.update()
        return True

    def _build_close_button(self, scale: float) -> None:
        """Create the top-right close affordance.

        A small button parented to the tile (not to the layout, so it
        floats over the image's top-right corner rather than taking a
        layout cell). Positioned in :meth:`resizeEvent` against the image
        label's live geometry so it tracks the image regardless of whether
        the tile renders a preview thumbnail or a bare icon. Shown only while
        the tile is selected or under the pointer, to keep the strip quiet.

        Uses the bundled ``assets/close.png`` icon (scaled to the button
        and cached by size so the 512px source is only decoded once per
        size tier); the icon is centered by Qt so no glyph-metric fudging
        is needed.
        """
        btn = QToolButton(self)
        diameter = max(16, round(18 * scale))
        btn.setFixedSize(diameter, diameter)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setAutoRaise(True)
        btn.setFocusPolicy(Qt.NoFocus)
        icon = _close_icon(diameter)
        if icon is not None:
            btn.setIcon(icon)
            btn.setIconSize(QSize(diameter, diameter))
        else:
            # Asset missing (e.g. frozen build without bundled data): fall
            # back to the text glyph so the button is never blank.
            btn.setText("×")
        btn.setStyleSheet(
            "QToolButton{border:none;}"
            "QToolButton:hover{background:rgba(248,113,113,200);"
            "border-radius:%dpx;}" % (diameter // 2)
        )
        btn.clicked.connect(self.close_clicked.emit)
        self._close_btn = btn
        self._update_close_visibility()
        self._position_close_button()

    def _position_close_button(self) -> None:
        if self._close_btn is None or self._image_lbl is None:
            return
        btn = self._close_btn
        r = self._image_lbl.geometry()
        if r.isNull():
            return
        btn.move(r.right() - btn.width() - 1, r.top() + 2)
        btn.raise_()

    def set_selected(self, on: bool) -> None:
        if self._selected == on:
            return
        self._selected = on
        self._update_style()

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        self._overlay = overlay
        self._update_style()

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().resizeEvent(event)
        self._position_close_button()

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt override
        if event.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mousePressEvent(event)

    def enterEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = True
        self._update_close_visibility()
        self.hovered.emit()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._pointer_inside = False
        self._update_close_visibility()
        super().leaveEvent(event)

    def _update_style(self) -> None:
        ov = self._overlay
        # Only the selected tile gets a fill; the rest sit on the glass.
        fill = ov.hover if self._selected else "transparent"
        color = ov.text if self._selected else ov.muted
        self.setStyleSheet(
            f"_ItemWidget{{background:{fill};border-radius:{SELECTION_RADIUS}px;}}"
            f"QLabel{{background:transparent;color:{color};}}"
        )
        self._update_close_visibility()
        self.update()

    def _update_close_visibility(self) -> None:
        if self._close_btn is not None:
            self._close_btn.setVisible(self._selected or self._pointer_inside)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        super().paintEvent(event)
        if not (self._selected and self._has_preview):
            return
        # Accent outline hugging the (aspect-fit, centered) thumbnail.
        rect = QRect(QPoint(0, 0), self._image_lbl.pixmap().deviceIndependentSize().toSize())
        rect.moveCenter(self._image_lbl.geometry().center())
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        # The system accent, not the text-selection color Tokens uses: that one
        # is too close to the glass for a thin line in dark mode.
        system = QApplication.palette().color(QPalette.Accent)
        accent = _parse_qcolor(self._overlay.accent or "", system)
        painter.setPen(QPen(accent, 2))
        painter.setBrush(Qt.NoBrush)
        radius = _PREVIEW_RADIUS + 2
        painter.drawRoundedRect(rect.adjusted(-2, -2, 2, 2), radius, radius)
        painter.end()


class _FlowContainer(QFrame):
    """A frame that lays its child tiles out in wrapped, center-aligned rows.

    Unlike ``QHBoxLayout``, tiles flow left-to-right and wrap onto a new
    row once they would exceed ``max_content_width`` (typically the host
    screen's available width). Each row is centered horizontally within
    the container so the strip stays visually balanced regardless of how
    many windows are open.
    """

    def __init__(self) -> None:
        super().__init__()
        self._tiles: list[_ItemWidget] = []
        self._max_content_width: int = 10_000
        self._h_spacing: int = 8
        self._v_spacing: int = 8
        self._margins = (12, 12, 12, 12)

    def set_tiles(self, tiles: list[_ItemWidget]) -> None:
        """Replace the tile set, reusing any widgets present in both lists.

        Callers (the overview grid) may pass back tiles they kept from the
        previous call rather than rebuilding every entry from scratch; only
        tiles that actually dropped out get torn down here.
        """
        new_ids = {id(t) for t in tiles}
        for t in self._tiles:
            if id(t) not in new_ids:
                t.setParent(None)
                t.deleteLater()
        self._tiles = list(tiles)
        for t in self._tiles:
            if t.parent() is not self:
                t.setParent(self)
            t.show()
        self._relayout()

    def clear(self) -> None:
        self.set_tiles([])

    def set_overlay_palette(self, overlay: OverlayPalette) -> None:
        for tile in self._tiles:
            tile.set_overlay_palette(overlay)

    def tile(self, index: int) -> _ItemWidget | None:
        if 0 <= index < len(self._tiles):
            return self._tiles[index]
        return None

    def count(self) -> int:
        return len(self._tiles)

    def set_max_content_width(self, width: int) -> None:
        self._max_content_width = max(1, width)
        self._relayout()

    def set_margins(self, left: int, top: int, right: int, bottom: int) -> None:
        self._margins = (left, top, right, bottom)
        self._relayout()

    def set_spacing(self, horizontal: int, vertical: int) -> None:
        self._h_spacing = horizontal
        self._v_spacing = vertical
        self._relayout()

    def _relayout(self) -> None:
        ml, mt, mr, mb = self._margins
        if not self._tiles:
            self.setFixedSize(ml + mr, mt + mb)
            return
        avail = max(1, self._max_content_width - ml - mr)
        # Group tiles into rows that fit within ``avail``.
        rows: list[list[_ItemWidget]] = []
        cur: list[_ItemWidget] = []
        cur_w = 0
        for t in self._tiles:
            tw = t.width()
            if cur and cur_w + self._h_spacing + tw > avail:
                rows.append(cur)
                cur = []
                cur_w = 0
            if cur:
                cur_w += self._h_spacing
            cur.append(t)
            cur_w += tw
        if cur:
            rows.append(cur)
        # Width of each row (sum of tile widths + spacing between them).
        row_widths = [
            sum(t.width() for t in row) + self._h_spacing * (len(row) - 1)
            for row in rows
        ]
        content_w = max(row_widths)
        # Position each row, centered horizontally within ``content_w``.
        y = mt
        for row, rw in zip(rows, row_widths):
            x = ml + (content_w - rw) // 2
            for t in row:
                t.setGeometry(x, y, t.width(), t.height())
                x += t.width() + self._h_spacing
            y += max(t.height() for t in row) + self._v_spacing
        y -= self._v_spacing  # undo the trailing gap added after last row
        self.setFixedSize(content_w + ml + mr, y + mb)


class SwitcherOverlay(QWidget):
    activate_app = Signal(str)  # bundle_id (or app key when no bundle id)
    activate_window = Signal(int)  # window_id
    close_window = Signal(int)  # window_id
    selection_changed = Signal()  # emitted when the highlighted tile changes

    def __init__(self) -> None:
        super().__init__()
        self._entries: list = []  # _AppEntry | _WindowEntry
        self._mode = "apps"  # "apps" | "windows"
        self._index = 0
        self._previews_enabled = False
        self._theme = "default"
        self._screen_preference = "active"
        self._window_provider: WindowProvider | None = None
        self._tile_previews: dict[int, QPixmap] = {}
        self._max_content_width: int = 10_000
        self._scale: float = 1.0
        # Cursor position captured when tiles were (re)laid out under it.
        # Qt delivers ``enterEvent`` to whichever tile renders beneath a
        # stationary cursor (on show, and again whenever previews arrive and
        # the tiles are rebuilt); those must not steal the keyboard
        # selection. Hover only counts once the cursor has moved away from
        # this point. ``None`` means hover is armed.
        self._hover_origin: QPoint | None = None
        # While disarmed, poll the cursor so that even a small move *within*
        # the tile already under the pointer (which produces no new
        # enterEvent) selects it. Polling rather than MouseMove events
        # because this non-activating tool window may not receive them.
        self._hover_poll = QTimer(self)
        self._hover_poll.setInterval(30)
        self._hover_poll.timeout.connect(self._poll_cursor)

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        # A Wayland toplevel needs keyboard focus for Escape/Enter/tile keys
        # (and Hyprland's window rules match this title); macOS keeps the
        # non-activating tool-window behavior instead.
        self.setWindowTitle("Alt-Tabber Switcher")
        self.setAttribute(Qt.WA_ShowWithoutActivating, sys.platform == "darwin")
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        # Needed so the root stylesheet can paint the unified glass surface
        # when glass is active (plain QWidgets don't paint background QSS).
        self.setAttribute(Qt.WA_StyledBackground, True)

        self._overlay_palette = OverlayPalette()
        self._solid_overlay_palette = self._overlay_palette
        self._glass_enabled = False
        self._preview_label = QLabel()
        self._preview_label.setFixedSize(480, 270)
        self._preview_label.setAlignment(Qt.AlignCenter)
        self._preview_label.hide()

        self._container = _FlowContainer()
        self._container.setObjectName("switcherBox")
        self._apply_overlay_palette()
        self._container.set_margins(12, 12, 12, 12)
        self._container.set_spacing(8, 8)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 10, 10)
        outer.setSpacing(8)
        outer.addWidget(self._preview_label, alignment=Qt.AlignHCenter)
        outer.addWidget(self._container, alignment=Qt.AlignHCenter)
        self._outer_layout = outer

        self.hide()

    # ---- population ----

    def _apply_overlay_palette(self) -> None:
        # Qt caches a widget's first stylesheet rules until it is polished, so
        # without this the switch from solid to glass never reaches the root.
        self.ensurePolished()
        ov = (
            self._overlay_palette
            if self._glass_enabled
            else self._solid_overlay_palette
        )
        # One continuous sheet behind the preview and tile strip, for glass and
        # solid alike; inner widgets stay transparent so nothing looks nested.
        self.setStyleSheet(
            f"SwitcherOverlay{{background:{ov.background};"
            f"border-radius:{OVERLAY_RADIUS}px;}}"
        )
        self._preview_label.setStyleSheet(
            f"background:transparent;color:{ov.muted};"
        )
        self._container.setStyleSheet("#switcherBox{background:transparent;}")

    def set_overlay_palette(
        self, overlay: OverlayPalette, *, solid: OverlayPalette | None = None
    ) -> None:
        self._overlay_palette = overlay
        self._solid_overlay_palette = solid if solid is not None else overlay
        self._apply_overlay_palette()
        self._container.set_overlay_palette(overlay)

    def set_glass_enabled(self, enabled: bool) -> None:
        self._glass_enabled = bool(enabled)
        self._container.set_overlay_palette(
            self._overlay_palette
            if self._glass_enabled
            else self._solid_overlay_palette
        )
        self._apply_overlay_palette()

    def set_theme(self, theme: str) -> None:
        self._theme = theme

    def set_screen_preference(
        self, preference: str, window_provider: WindowProvider | None = None
    ) -> None:
        self._screen_preference = preference
        self._window_provider = window_provider

    def set_size_scale(self, scale: float) -> None:
        """Apply a UI size scale (tile icons/text, preview label, spacing).

        Stores the scale so subsequent ``_rebuild()`` passes thread it into
        every :class:`_ItemWidget`, and resizes the live preview label plus
        container margins/spacing. Rebuilds tiles immediately if entries
        already exist so the change is visible without a re-trigger.
        """
        if scale == self._scale:
            return
        self._scale = scale
        self._preview_label.setFixedSize(
            max(200, round(480 * scale)), max(112, round(270 * scale))
        )
        m = max(6, round(12 * scale))
        s = max(4, round(8 * scale))
        self._container.set_margins(m, m, m, m)
        self._container.set_spacing(s, s)
        if self._entries:
            self._rebuild()

    def set_apps(
        self,
        entries: list[_AppEntry],
        select_index: int = 0,
        tile_previews: dict[int, QPixmap] | None = None,
    ) -> None:
        self._mode = "apps"
        self._entries = entries
        self._tile_previews = tile_previews if tile_previews is not None else {}
        self._rebuild()
        self._select(min(select_index, max(0, len(entries) - 1)))

    def set_windows(
        self,
        entries: list[_WindowEntry],
        select_index: int = 0,
        tile_previews: dict[int, QPixmap] | None = None,
    ) -> None:
        self._mode = "windows"
        self._entries = entries
        self._tile_previews = tile_previews if tile_previews is not None else {}
        self._rebuild()
        self._select(min(select_index, max(0, len(entries) - 1)))

    def _rebuild(self) -> None:
        tiles: list[_ItemWidget] = []
        scaled_preview_size = (
            max(72, round(176 * self._scale)),
            max(45, round(110 * self._scale)),
        )
        for e in self._entries:
            preview = None
            if self._theme == "window_previews":
                wid = getattr(e, "window_id", None)
                if wid is not None:
                    preview = self._tile_previews.get(wid)
            if isinstance(e, _AppEntry):
                tile = _ItemWidget(
                    e.icon_path,
                    e.name,
                    preview=preview,
                    badge_count=e.window_count or None,
                    preview_size=scaled_preview_size,
                    scale=self._scale,
                    overlay=self._overlay_palette,
                )
            else:
                tile = _ItemWidget(
                    e.icon_path,
                    e.title or e.app_name,
                    preview=preview,
                    preview_size=scaled_preview_size,
                    scale=self._scale,
                    closable=True,
                    overlay=self._overlay_palette,
                )
            index = len(tiles)
            tile.clicked.connect(lambda _=False, i=index: self._on_tile_clicked(i))
            tile.hovered.connect(lambda i=index: self._on_tile_hovered(i))
            if isinstance(e, _WindowEntry):
                tile.close_clicked.connect(lambda i=index: self._on_tile_close(i))
            tiles.append(tile)
        # Rebuilt tiles get a fresh enterEvent under a stationary cursor;
        # ignore it so arriving previews can't yank the selection.
        self._disarm_hover()
        self._container.set_tiles(tiles)
        # Re-apply the screen-derived width constraint now that the tiles
        # changed; without it the flow container would fall back to its
        # default (very wide) bound and lay out a single row.
        self._container.set_max_content_width(self._max_content_width)
        # Previews make tiles much larger than the initial icon placeholders.
        # Re-run layout and keep the strip centered on the same screen anchor
        # once the new size is known, instead of growing only to the right.
        if self.isVisible():
            self._recenter_overlay()

    def update_tile_previews(self, tile_previews: dict[int, QPixmap]) -> None:
        """Refresh tile previews without disturbing selection or layout.

        Thumbnails that replace an already-visible preview are swapped in
        place.  A tile appearing for the first time still needs its larger
        preview layout, so that path rebuilds tiles and restores selection.
        """
        self._tile_previews = tile_previews
        if not self._entries:
            return
        can_update_in_place = self._theme == "window_previews"
        if can_update_in_place:
            if self._container.count() != len(self._entries):
                can_update_in_place = False
            else:
                for i, e in enumerate(self._entries):
                    wid = getattr(e, "window_id", None)
                    pix = tile_previews.get(wid) if wid is not None else None
                    if pix is None or pix.isNull():
                        continue
                    tile = self._container.tile(i)
                    if tile is None or not getattr(tile, "_has_preview", False):
                        can_update_in_place = False
                        break
        if not can_update_in_place:
            self._rebuild()
            self._select(min(self._index, len(self._entries) - 1))
            return
        for i, e in enumerate(self._entries):
            wid = getattr(e, "window_id", None)
            if wid is None:
                continue
            pix = tile_previews.get(wid)
            if pix is None or pix.isNull():
                continue
            tile = self._container.tile(i)
            if tile is not None:
                tile.set_preview_pixmap(pix)

    def _select(self, index: int) -> None:
        self._index = index
        for i in range(self._container.count()):
            w = self._container.tile(i)
            if isinstance(w, _ItemWidget):
                w.set_selected(i == index)

    def _disarm_hover(self) -> None:
        self._hover_origin = QCursor.pos()
        self._hover_poll.start()

    def _poll_cursor(self) -> None:
        if self._hover_origin is None or not self.isVisible():
            self._hover_poll.stop()
            return
        pos = QCursor.pos()
        if pos == self._hover_origin:
            return
        # First real move: arm hover and select whatever is under it now.
        self._hover_origin = None
        self._hover_poll.stop()
        index = self._tile_index_at(pos)
        if index is not None:
            self._on_tile_hovered(index)

    def _tile_index_at(self, global_pos: QPoint) -> int | None:
        for i in range(self._container.count()):
            w = self._container.tile(i)
            if (
                w is not None
                and w.isVisible()
                and w.rect().contains(w.mapFromGlobal(global_pos))
            ):
                return i
        return None

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        paint_styled_background(self)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._hover_poll.stop()
        if sys.platform == "darwin":
            from ..platform.macos.glass import apply_glass

            apply_glass(self, enabled=False)
        super().hideEvent(event)

    def _on_tile_hovered(self, index: int) -> None:
        """Move the selection to the tile under the pointer (mouse hover)."""
        if self._hover_origin is not None:
            if QCursor.pos() == self._hover_origin:
                return  # tile merely rendered under a stationary cursor
            self._hover_origin = None
        if 0 <= index < len(self._entries) and index != self._index:
            self._select(index)
            self.selection_changed.emit()

    def _on_tile_clicked(self, index: int) -> None:
        """Activate the clicked tile directly."""
        if 0 <= index < len(self._entries):
            self._select(index)
            self.commit()

    def _on_tile_close(self, index: int) -> None:
        """Close the window behind the clicked close button.

        Emits :pyattr:`close_window` so the controller can ask the backend
        to close it, then optimistically drops the entry and rebuilds so
        the tile vanishes immediately rather than lingering until the next
        switcher trigger. Hides the overlay when the last window is closed.
        """
        if not (0 <= index < len(self._entries)):
            return
        e = self._entries[index]
        wid = getattr(e, "window_id", None)
        if wid is None:
            return
        self.close_window.emit(wid)
        del self._entries[index]
        if not self._entries:
            self.hide()
            return
        self._rebuild()
        self._select(min(self._index, len(self._entries) - 1))
        self.selection_changed.emit()

    def current_entry(self):
        if not self._entries:
            return None
        return self._entries[self._index]

    # ---- preview ----

    def set_previews_enabled(self, enabled: bool) -> None:
        self._previews_enabled = enabled
        if not enabled:
            self._preview_label.hide()
            self._preview_label.clear()

    def set_preview_loading(self, icon_path: str | None = None) -> None:
        """Show the app icon while a never-captured selection loads."""
        if not self._previews_enabled:
            return
        pix = None
        if icon_path:
            pix = _cached_scaled_icon(icon_path, max(48, round(96 * self._scale)))
        if pix is not None and not pix.isNull():
            self._preview_label.setPixmap(pix)
            self._preview_label.setText("")
        else:
            self._preview_label.setPixmap(QPixmap())
            self._preview_label.setText("")
        self._preview_label.show()

    def set_preview(
        self, pixmap: QPixmap | None, icon_path: str | None = None
    ) -> None:
        if not self._previews_enabled:
            return
        if pixmap is None or pixmap.isNull():
            pix = None
            if icon_path:
                pix = _cached_scaled_icon(
                    icon_path, max(48, round(96 * self._scale))
                )
            if pix is not None and not pix.isNull():
                self._preview_label.setPixmap(pix)
                self._preview_label.setText("")
            else:
                self._preview_label.setPixmap(QPixmap())
                self._preview_label.setText("No preview")
        else:
            size = self._preview_label.size()
            scaled = _scaled_for_screen(pixmap, size.width(), size.height())
            self._preview_label.setText("")
            self._preview_label.setPixmap(_rounded_pixmap(scaled))
        self._preview_label.show()

    # ---- navigation ----

    def cycle(self, reverse: bool = False) -> None:
        n = len(self._entries)
        if n == 0:
            return
        if reverse:
            self._index = (self._index - 1) % n
        else:
            self._index = (self._index + 1) % n
        self._select(self._index)

    def commit(self) -> None:
        if not self._entries:
            self.hide()
            return
        e = self._entries[self._index]
        if self._mode == "apps" and isinstance(e, _AppEntry):
            # Raise the app's representative window via AX when we have
            # one -- activate_app() only calls NSRunningApplication's
            # activateWithOptions_, which brings the process forward but
            # does not un-minimize/raise a specific (possibly hidden)
            # window the way activate_window()'s AX raise action does.
            if e.window_id is not None:
                self.activate_window.emit(e.window_id)
            else:
                self.activate_app.emit(e.bundle_id or e.key)
        elif isinstance(e, _WindowEntry):
            self.activate_window.emit(e.window_id)
        self.hide()

    # ---- show / hide ----

    def _recenter_overlay(self) -> None:
        current = self.screen() if hasattr(self, "screen") else None
        screen = target_screen(self._screen_preference, current, self._window_provider)
        if screen is not None:
            sg = screen.availableGeometry()
            # Leave a comfortable gutter on either side of the strip so the
            # rounded container never kisses the screen edges, and constrain
            # the flow layout so tiles wrap into rows before overflowing.
            gutter = 64
            self._max_content_width = max(200, sg.width() - gutter * 2)
            self._container.set_max_content_width(self._max_content_width)
            self.adjustSize()
            x = sg.center().x() - self.width() // 2
            # 40% down from *this screen's own* top edge, not 40% of the
            # absolute Y coordinate -- ``sg.center().y()`` already includes
            # the screen's own offset (nonzero for any monitor that isn't
            # positioned at the virtual desktop's top edge), so scaling that
            # absolute value directly could place the strip above the
            # screen's actual top edge on such monitors. Qt then rejects the
            # resulting geometry as being outside any known screen and
            # silently falls back to the primary display.
            y = sg.y() + int(sg.height() * 0.4) - self.height() // 2
            self.move(x, y)
        else:
            self.adjustSize()

    def show_overlay(self) -> None:
        # Collection behavior must be set before positioning/showing:
        # flipping CanJoinAllSpaces on an already-positioned NSWindow makes
        # AppKit snap it onto the current main screen, discarding the frame.
        # The window *level* is applied after show() instead (Qt resets the
        # level during show) -- see raise_to_overlay_level().
        fullscreen = False
        if sys.platform == "darwin":
            from ..platform.macos.overlay import prepare_for_fullscreen

            fullscreen = prepare_for_fullscreen(self)
        self._recenter_overlay()
        # Disarm hover: the tile that renders under the cursor must not take
        # the selection until the user actually moves the mouse.
        self._disarm_hover()
        self.show()
        self.raise_()
        if sys.platform != "darwin":
            # The compositor ignores move(), but an xdg-activation request
            # gives the overlay focus for Escape/tile keys and keeps it above
            # tiled windows.
            self.activateWindow()
            if sys.platform.startswith("linux"):
                # Activation can race the first map; dispatch focus so
                # Escape and the next chord lands on the overlay.
                from ..platform.hyprland.overlay import ensure_focused

                QTimer.singleShot(
                    10,
                    lambda: ensure_focused(self.windowTitle())
                    if self.isVisible()
                    else False,
                )
        self._apply_glass_surface()
        # After show(): Qt has (re)set the window level from the window
        # flags, so re-assert the above-fullscreen level now, or the overlay
        # stays below the fullscreen app's Space and never appears over it.
        if fullscreen:
            from ..platform.macos.overlay import raise_to_overlay_level

            # When escalated (fullscreen app or secure input), really take
            # activation the way the palette does. Without the Qt-level
            # activateWindow() the previous app stays active, and the window
            # activated on commit then lands *behind* it.
            self.activateWindow()
            raise_to_overlay_level(self)

    def _apply_glass_surface(self) -> None:
        if sys.platform != "darwin":
            return
        from ..platform.macos.glass import apply_glass

        active = apply_glass(self, enabled=self._glass_enabled, radius=OVERLAY_RADIUS)
        if self._glass_enabled and not active:
            self.set_overlay_palette(self._solid_overlay_palette)
            self.set_glass_enabled(False)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
            return
        super().keyPressEvent(event)


# ---------------------------------------------------------------------------
# Controller (implements SwitcherHandler)
# ---------------------------------------------------------------------------


class SwitcherController(QObject):
    """Drives the overlay for both the app switcher and window switcher.

    ``mode`` selects whether the overlay shows running apps (Alt+Tab) or the
    windows of the active app (Alt+`).
    """

    triggered = Signal()

    def __init__(
        self,
        window_provider: WindowProvider,
        app_provider: AppProvider,
        mru: MRUTracker,
        mode: str = "apps",
        config: Config | None = None,
        window_mru: WindowMRUTracker | None = None,
        preview_service: PreviewService | None = None,
    ) -> None:
        super().__init__()
        self._wp = window_provider
        self._ap = app_provider
        self._mru = mru
        self._wmru = window_mru
        self._mode = mode
        self.config = config
        self.overlay = SwitcherOverlay()
        self.overlay.set_size_scale(
            ui_scale(config.ui_size) if config is not None else 1.0
        )
        self.overlay.activate_app.connect(self._on_activate_app)
        self.overlay.activate_window.connect(self._on_activate_window)
        self.overlay.close_window.connect(self._on_close_window)
        self.overlay.selection_changed.connect(self._update_preview)
        # Previews live in the shared in-memory cache and are captured off
        # the GUI thread.  Opening the overlay paints cached thumbnails on
        # the first frame, then refreshes them in place.
        self._previews = preview_service or PreviewService()
        self._preview_cache = self._previews.cache
        self._preview_cache.changed.connect(self._on_cached_preview)
        self._previews.capture_failed.connect(self._on_capture_failed)
        self._tile_previews: dict[int, QPixmap] = {}
        self._tile_flush_timer = QTimer(self)
        self._tile_flush_timer.setSingleShot(True)
        self._tile_flush_timer.setInterval(30)
        self._tile_flush_timer.timeout.connect(self._flush_tile_previews)
        self._requested_this_open: set[int] = set()

    # ---- build entries ----

    def _running_apps(self) -> list[_AppEntry]:
        windows = self._wp.list_windows()
        # Group by bundle_id (fallback app_name) to get distinct running apps.
        keys: dict[str, _AppEntry] = {}
        representative_minimized: dict[str, bool] = {}
        for w in windows:
            key = w.bundle_id or w.app_name
            if key not in keys:
                icon = None
                if w.bundle_id:
                    icon = self._ap.icon_for_bundle_id(w.bundle_id)
                keys[key] = _AppEntry(
                    key=key,
                    name=w.app_name,
                    icon_path=icon,
                    bundle_id=w.bundle_id,
                    window_id=w.window_id,
                    window_count=1,
                )
                representative_minimized[key] = w.is_minimized
            else:
                keys[key].window_count += 1
                if representative_minimized.get(key) and not w.is_minimized:
                    # Prefer a visible window as the representative over a
                    # minimized one, so committing this entry raises something
                    # already on-screen rather than an arbitrary hidden window.
                    keys[key].window_id = w.window_id
                    representative_minimized[key] = False
        all_keys = list(keys.values())
        ordered_keys = self._mru.order([e.key for e in all_keys])
        key_to_entry = {e.key: e for e in all_keys}
        return [key_to_entry[k] for k in ordered_keys if k in key_to_entry]

    def _flat_window_entries(self) -> list[_WindowEntry]:
        """Every window of every app as its own entry, ordered by per-window
        MRU so a single Alt+Tab targets the previously focused window
        regardless of which app owns it (KDE-style). Windows alttabber has never
        seen activated are appended after known ones in list_windows order."""
        windows = self._wp.list_windows()
        # Deduplicate by window_id (AX may report a window twice across
        # Spaces); keep the first occurrence.
        seen_ids: set[int] = set()
        uniq: list[WindowInfo] = []
        for w in windows:
            if w.window_id in seen_ids:
                continue
            seen_ids.add(w.window_id)
            uniq.append(w)

        if self._wmru is not None:
            ordered_ids = self._wmru.order([w.window_id for w in uniq])
            by_id = {w.window_id: w for w in uniq}
            ordered_windows = [by_id[wid] for wid in ordered_ids if wid in by_id]
        else:
            ordered_windows = uniq

        out: list[_WindowEntry] = []
        for w in ordered_windows:
            icon = self._ap.icon_for_bundle_id(w.bundle_id) if w.bundle_id else None
            out.append(
                _WindowEntry(
                    window_id=w.window_id,
                    title=w.window_title or w.app_name,
                    app_name=w.app_name,
                    icon_path=icon,
                    bundle_id=w.bundle_id,
                )
            )
        return out

    def _app_windows(self) -> list[_WindowEntry]:
        bid = self._wp.frontmost_bundle_id()
        if not bid:
            return []
        wins = self._wp.list_app_windows(bid)
        icon = self._ap.icon_for_bundle_id(bid)
        out: list[_WindowEntry] = []
        seen: set[int] = set()
        for w in wins:
            if w.window_id in seen:
                continue
            seen.add(w.window_id)
            title = w.window_title or w.app_name
            out.append(
                _WindowEntry(
                    window_id=w.window_id,
                    title=title,
                    app_name=w.app_name,
                    icon_path=icon,
                    bundle_id=bid,
                )
            )
        return out

    # ---- SwitcherHandler interface ----

    def on_trigger(self, reverse: bool = False) -> None:
        self.triggered.emit()
        try:
            self._previews.sync_windows(
                [w.window_id for w in self._wp.list_windows()]
            )
        except Exception:
            pass
        show_previews = bool(self.config.switcher.show_previews) if self.config else False
        theme = self.config.switcher.theme if self.config else "default"
        expand = bool(self.config.switcher.expand_windows) if self.config else False
        # Re-apply the UI size scale on every trigger so a live Settings
        # save (no app restart) takes effect on the next Alt+Tab.
        if self.config is not None:
            base_overlay = overlay_palette_from_config(self.config)
            use_glass = glass_enabled_for(self.config)
            self.overlay.set_overlay_palette(
                glass_overlay_palette(base_overlay) if use_glass else base_overlay,
                solid=base_overlay,
            )
            self.overlay.set_glass_enabled(use_glass)
            self.overlay.set_size_scale(ui_scale(self.config.ui_size))
        self.overlay.set_theme(theme)
        self.overlay.set_screen_preference(
            self.config.screen_preference if self.config else "active", self._wp
        )
        # The window_previews theme shows a screenshot per tile already, so
        # the single large "current selection" preview would be redundant.
        self.overlay.set_previews_enabled(show_previews and theme == "default")

        if self._mode == "apps":
            # Non-expanded window_previews shows one tile per app: the
            # representative window's screenshot with a window-count badge.
            if expand:
                entries = self._flat_window_entries()
                setter = self.overlay.set_windows
            else:
                entries = self._running_apps()
                setter = self.overlay.set_apps
        else:
            entries = self._app_windows()
            setter = self.overlay.set_windows

        # A single tap of the chord should switch one window/app, not just
        # re-show the current one. Start one step in the chosen direction:
        # forward lands on the previous app / next window, reverse (Shift
        # held, e.g. Alt+Shift+Tab) lands on the last entry. Without this,
        # the window switcher (mode="windows") started on index 0, the
        # current window, so a quick tap-and-release did nothing.
        #
        # In expanded mode, entries are ordered by per-window MRU (not
        # grouped by app), so index 1 is genuinely the previously-focused
        # window -- a single tap thus mirrors KDE's per-window Alt+Tab.
        if len(entries) > 1:
            select_index = (len(entries) - 1) if reverse else 1
        else:
            select_index = 0

        self._stop_previews()
        self._requested_this_open = set()
        self._tile_previews = self._preview_cache.snapshot()
        setter(entries, select_index=select_index, tile_previews=self._tile_previews)

        self._update_preview()
        self.overlay.show_overlay()
        if show_previews and theme == "window_previews":
            self._start_tile_previews(entries, select_index)

    def on_cycle(self, reverse: bool) -> None:
        self.overlay.cycle(reverse)
        self._update_preview()

    def on_commit(self) -> None:
        if not self.overlay.isVisible():
            # Escape (or a tile click) already dismissed the overlay without
            # going through the hotkey path; a later modifier release must
            # not activate the stale selection.
            self._stop_previews()
            return
        entry = self.overlay.current_entry()
        if isinstance(entry, _AppEntry):
            self._mru.touch(entry.bundle_id or entry.key)
            if self._wmru is not None and entry.window_id is not None:
                self._wmru.touch(entry.window_id)
        elif isinstance(entry, _WindowEntry):
            if entry.bundle_id:
                self._mru.touch(entry.bundle_id)
            if self._wmru is not None:
                self._wmru.touch(entry.window_id)
        self._stop_previews()
        self.overlay.commit()

    def on_cancel(self) -> None:
        self._stop_previews()
        self.overlay.hide()

    # ---- previews ----

    def _stop_previews(self) -> None:
        self._tile_flush_timer.stop()

    def _start_tile_previews(self, entries: list, select_index: int) -> None:
        """Capture tile previews in the background, selected tile first."""
        ids: list[int] = []
        order = entries[select_index:select_index + 1] + entries
        for e in order:
            wid = getattr(e, "window_id", None)
            if wid is None or wid <= 0 or wid in ids:
                continue
            ids.append(wid)
        selected = None
        if 0 <= select_index < len(entries):
            selected = getattr(entries[select_index], "window_id", None)
        for wid in ids:
            self._requested_this_open.add(wid)
        self._previews.request_foreground(self._wp, ids, selected_id=selected)

    def _flush_tile_previews(self) -> None:
        if self.overlay.isVisible():
            self._tile_previews = self._preview_cache.snapshot()
            self.overlay.update_tile_previews(self._tile_previews)

    def _on_cached_preview(self, window_id: int) -> None:
        if not self.overlay.isVisible():
            return
        theme = self.config.switcher.theme if self.config else "default"
        if theme == "window_previews":
            if not self._tile_flush_timer.isActive():
                self._tile_flush_timer.start()
            return
        entry = self.overlay.current_entry()
        if getattr(entry, "window_id", None) != window_id:
            return
        pix = self._preview_cache.get(window_id)
        if pix is not None:
            self.overlay.set_preview(
                pix, icon_path=getattr(entry, "icon_path", None)
            )

    def _on_capture_failed(self, window_id: int) -> None:
        # Keep the old thumbnail if we had one; only a never-captured
        # selection falls back to the app icon.
        if not self.overlay.isVisible():
            return
        theme = self.config.switcher.theme if self.config else "default"
        if theme != "default":
            return
        entry = self.overlay.current_entry()
        if getattr(entry, "window_id", None) != window_id:
            return
        if self._preview_cache.get(window_id) is not None:
            return
        self.overlay.set_preview(None, icon_path=getattr(entry, "icon_path", None))

    def _update_preview(self) -> None:
        if not (self.config and self.config.switcher.show_previews):
            return
        if self.config.switcher.theme != "default":
            return
        entry = self.overlay.current_entry()
        window_id = getattr(entry, "window_id", None)
        icon_path = getattr(entry, "icon_path", None)
        if window_id is None or window_id <= 0:
            self.overlay.set_preview(None, icon_path=icon_path)
            return
        cached = self._preview_cache.get(window_id)
        if cached is not None:
            self.overlay.set_preview(cached, icon_path=icon_path)
        else:
            self.overlay.set_preview_loading(icon_path)
        if window_id not in self._requested_this_open:
            self._requested_this_open.add(window_id)
            self._previews.request_foreground(self._wp, [window_id])

    # ---- activation ----

    def _on_activate_app(self, key_or_bid: str) -> None:
        # ``key`` may be a bundle id (preferred) or an app name fallback.
        # Heuristic: if it looks like a bundle id (contains '.'), activate
        # by bundle id; otherwise scan running windows for a matching app.
        # (MRU touch happens once in on_commit(), keyed off the entry.)
        if "." in key_or_bid:
            self._wp.activate_app(key_or_bid)
            return
        # Fallback: find a window whose app_name matches and raise its app.
        for w in self._wp.list_windows():
            if w.app_name == key_or_bid:
                if w.bundle_id:
                    self._wp.activate_app(w.bundle_id)
                else:
                    activate_window_reliably(self._wp, w.window_id)
                return

    def _on_activate_window(self, window_id: int) -> None:
        activate_window_reliably(self._wp, window_id)

    def _on_close_window(self, window_id: int) -> None:
        # The overlay optimistically drops the tile on its own; this just
        # asks the backend to actually close the window (AX press on the
        # close button). No MRU touch -- a closed window leaves no recency
        # to record, and the tracker filters stale ids against the live
        # window list on the next trigger.
        self._previews.discard_window(window_id)
        self._wp.close_window(window_id)
