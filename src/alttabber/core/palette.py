"""Launcher palette: search, matching, and view coordination.

The palette supports a centered modal design (Thumbnails, Icons and Small
styles) and a dock design attached to any screen edge. Matching, ordering,
theming and activation are shared; layout widgets live in
:mod:`alttabber.core.palette_views`.
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QSize,
    Qt,
    QTimer,
    Signal,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ..backends.base import AppProvider, WindowProvider
from .config import Config
from .matcher import Result, match
from .mru import MRUTracker, WindowMRUTracker
from .palette_views import (
    DockHorizontalView,
    IconsView,
    RowListView,
    SmallView,
    ThumbnailsView,
    _OverviewGrid,
    _compute_tile_size,
    _fit_tiles,
    dock_metrics,
    ElidedLabel,
)
from .previews import PreviewService
from .screens import target_screen
from .sources import load_sources
from .switcher import _WindowEntry
from .theme import (
    OverlayPalette,
    Tokens,
    OVERLAY_RADIUS,
    glass_enabled_for,
    glass_overlay_palette,
    paint_styled_background,
    overlay_palette_from_config,
    ui_scale,
)

# Re-exported layout helpers kept importable from this module for callers
# (and tests) that historically imported them from here.
__all__ = [
    "PaletteWindow",
    "_OverviewGrid",
    "_compute_tile_size",
    "_fit_tiles",
]

# Palette window size at the "small" UI size and "standard" panel size.
_PALETTE_W = 900
_PALETTE_H = 560
_PANEL_SIZE_SCALES = {
    "compact": 0.85,
    "standard": 1.0,
    "large": 1.16,
}

_TITLE_MODAL = "Alt-Tabber Palette"
_TITLE_MODAL_UPPER = "Alt-Tabber Palette Upper"
_TITLE_DOCK_PREFIX = "Alt-Tabber Dock "

# Dock panels keep the reference's rounded inner silhouette, with square
# corners on the screen-side edge so the panel sits flush against the edge.
DOCK_RADIUS = 22

_ALL_CORNERS = ("top-left", "top-right", "bottom-right", "bottom-left")
_DOCK_SCREEN_CORNERS = {
    "left": frozenset(("top-left", "bottom-left")),
    "right": frozenset(("top-right", "bottom-right")),
    "top": frozenset(("top-left", "top-right")),
    "bottom": frozenset(("bottom-left", "bottom-right")),
}


def reduce_motion() -> bool:
    """True when the platform asks for reduced motion (macOS Reduce Motion)."""
    if sys.platform == "darwin":
        try:
            from ..platform.macos.overlay import reduce_motion as _mac_reduce

            if _mac_reduce():
                return True
        except Exception:
            pass
    return os.environ.get("ALTTABBER_REDUCE_MOTION") == "1"


class PaletteWindow(QWidget):
    activate_window = Signal(int)  # window_id
    launch_app = Signal(str)        # bundle_path
    activate_app = Signal(str)     # bundle_id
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
        self._preview_flush_timer = QTimer(self)
        self._preview_flush_timer.setSingleShot(True)
        self._preview_flush_timer.setInterval(30)
        self._preview_flush_timer.timeout.connect(self._flush_previews)
        self._all_windows: list = []
        self._scale: float = ui_scale(config.ui_size)
        self._pending_query: str = ""
        self._remembered_query: str = ""
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setSingleShot(True)
        self._refresh_timer.setInterval(30)
        self._refresh_timer.timeout.connect(lambda: self._refresh(self._pending_query))

        self._views: dict[str, QWidget] = {}
        self._active_kind = "thumbnails"
        self._active_view: QWidget | None = None
        self._anim: QPropertyAnimation | None = None
        self._dock_start = QPoint()
        self._dock_target = QPoint()
        self._dock_sg = None
        self._was_active = False
        self._style_state: tuple | None = None
        self._app_filter_installed = False

        self.setWindowFlags(
            Qt.FramelessWindowHint
            | Qt.WindowStaysOnTopHint
            | Qt.Tool
        )
        self.setWindowTitle(_TITLE_MODAL)
        self.setAttribute(Qt.WA_ShowWithoutActivating, False)
        self.setAttribute(Qt.WA_DeleteOnClose, False)

        self._tokens = Tokens()

        # --- Search field (shared by every design and style) ---
        self._field = QLineEdit()
        self._field.setPlaceholderText("Search windows and applications…")
        self._field.setClearButtonEnabled(True)
        self._field.textChanged.connect(self._schedule_refresh)
        self._field.returnPressed.connect(self._activate_selected)
        self._field.textChanged.connect(self._reset_selection)

        # Full title beside the search box in the top/bottom dock.
        self._dock_title = ElidedLabel("")
        self._dock_title.setAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        self._dock_title.hide()

        self._search_row = QWidget()
        search_lay = QHBoxLayout(self._search_row)
        search_lay.setContentsMargins(0, 0, 0, 0)
        search_lay.setSpacing(10)
        search_lay.addWidget(self._field, stretch=1)
        search_lay.addWidget(self._dock_title, stretch=1)
        self._search_layout = search_lay

        self._divider = QFrame()
        self._divider.setFixedHeight(1)

        # --- Modal Thumbnails page (always built; default look) ---
        self._thumbs = ThumbnailsView(scale=self._scale, overlay=self._overlay)
        self._list = self._thumbs._list
        self._overview = self._thumbs._overview
        self._thumbs.result_activated.connect(self._on_result_activated)
        self._thumbs.window_activated.connect(self._on_overview_activate)
        self._thumbs.window_close_requested.connect(self._on_close_window)
        self._thumbs.selection_changed.connect(self._on_view_selection_changed)
        self._views["thumbnails"] = self._thumbs
        self._active_view = self._thumbs

        self._stack = QStackedWidget()
        self._stack.setStyleSheet("QStackedWidget{background:transparent;}")
        self._stack.setAutoFillBackground(False)
        self._stack.addWidget(self._thumbs)
        self._stack.setCurrentWidget(self._thumbs)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self._search_row)
        layout.addWidget(self._divider)
        layout.addWidget(self._stack, stretch=1)
        self._root_layout = layout

        self._field.installEventFilter(self)

        self.setStyleSheet(self._panel_stylesheet())
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_StyledBackground, True)

        self._apply_size_scale()
        self.hide()

    # ---- config helpers ----

    def _palette_cfg(self):
        return getattr(self.config, "palette", None)

    def _design(self) -> str:
        value = getattr(self._palette_cfg(), "design", "modal")
        return value if value in ("modal", "dock") else "modal"

    def _style(self) -> str:
        value = getattr(self._palette_cfg(), "style", "thumbnails")
        return value if value in ("thumbnails", "icons", "small") else "thumbnails"

    def _panel_size(self) -> str:
        value = getattr(self._palette_cfg(), "panel_size", "standard")
        return value if value in _PANEL_SIZE_SCALES else "standard"

    def _position(self) -> str:
        value = getattr(self._palette_cfg(), "position", "center")
        return value if value in ("center", "upper") else "center"

    def _dock_side(self) -> str:
        value = getattr(self._palette_cfg(), "dock_side", "right")
        return value if value in ("top", "bottom", "left", "right") else "right"

    def _icon_size(self) -> str:
        value = getattr(self._palette_cfg(), "icon_size", "medium")
        return value if value in ("small", "medium", "large") else "medium"

    def _remember_search(self) -> bool:
        return bool(getattr(self._palette_cfg(), "remember_search", False))

    def _max_results(self) -> int:
        value = getattr(self._palette_cfg(), "max_results", 12)
        try:
            return max(1, int(value))
        except (TypeError, ValueError):
            return 12

    def _windows_first(self) -> bool:
        return bool(getattr(self._palette_cfg(), "windows_first", True))

    # ---- view management ----

    def _ensure_view(self, kind: str) -> QWidget:
        view = self._views.get(kind)
        if view is not None:
            return view
        if kind == "icons":
            view = IconsView(scale=self._scale, overlay=self._overlay)
        elif kind == "small":
            view = SmallView(scale=self._scale, overlay=self._overlay)
        elif kind == "dock_vertical":
            metrics = dock_metrics(self._icon_size(), self._scale)
            view = RowListView(
                metrics.row_metrics(),
                overlay=self._overlay,
                object_name="dockVerticalBox",
                dock=True,
            )
        elif kind == "dock_horizontal":
            metrics = dock_metrics(self._icon_size(), self._scale)
            view = DockHorizontalView(
                metrics, scale=self._scale, overlay=self._overlay
            )
        else:  # pragma: no cover - defensive
            return self._thumbs
        view.result_activated.connect(self._on_result_activated)
        view.close_requested.connect(self._on_close_result)
        view.selection_changed.connect(self._on_view_selection_changed)
        self._stack.addWidget(view)
        self._views[kind] = view
        return view

    def _corner_radius(self) -> int:
        return DOCK_RADIUS if self._design() == "dock" else OVERLAY_RADIUS

    def _rounded_corners(self) -> tuple[str, ...]:
        """Corners that stay rounded; dock corners on the screen edge are square."""
        if self._design() != "dock":
            return _ALL_CORNERS
        square = _DOCK_SCREEN_CORNERS.get(self._dock_side(), frozenset())
        return tuple(corner for corner in _ALL_CORNERS if corner not in square)

    def _corner_radii(self) -> dict[str, int]:
        rounded = set(self._rounded_corners())
        radius = self._corner_radius()
        return {
            corner: radius if corner in rounded else 0
            for corner in _ALL_CORNERS
        }

    def _panel_stylesheet(self) -> str:
        ov = self._overlay
        radii = self._corner_radii()
        corners = "".join(
            f"border-{corner}-radius:{radii[corner]}px;"
            for corner in _ALL_CORNERS
        )
        return (
            f"PaletteWindow{{background:{ov.background};"
            f"border:none;{corners}}}"
        )

    def _apply_view_layout(self) -> None:
        design = self._design()
        if design == "dock":
            side = self._dock_side()
            kind = (
                "dock_horizontal"
                if side in ("top", "bottom")
                else "dock_vertical"
            )
            view = self._ensure_view(kind)
            self._active_kind = kind
            self._active_view = view
            self._stack.setCurrentWidget(view)
            self._dock_title.setVisible(side in ("top", "bottom"))
            self._divider.hide()
            self.setWindowTitle(
                _TITLE_DOCK_PREFIX + side.capitalize()
            )
        else:
            style = self._style()
            kind = style
            view = (
                self._thumbs
                if style == "thumbnails"
                else self._ensure_view(style)
            )
            self._active_kind = kind
            self._active_view = view
            self._stack.setCurrentWidget(view)
            self._dock_title.hide()
            self._divider.show()
            self.setWindowTitle(
                _TITLE_MODAL_UPPER
                if self._position() == "upper"
                else _TITLE_MODAL
            )

    def _apply_layout_spacing(self) -> None:
        scale = self._scale
        if self._design() == "dock":
            metrics = dock_metrics(self._icon_size(), scale)
            m = metrics.margin
            self._root_layout.setContentsMargins(m, m, m, m)
            self._root_layout.setSpacing(metrics.spacing)
            self._search_layout.setSpacing(metrics.spacing)
            self._search_row.setFixedHeight(metrics.search_h)
            self._field.setFixedHeight(metrics.search_h)
            if self._dock_side() in ("top", "bottom"):
                # Give the selected title all remaining header width.
                self._field.setFixedWidth(metrics.vertical_width)
            else:
                self._field.setMinimumWidth(0)
                self._field.setMaximumWidth(16777215)
            ov = self._overlay
            self._dock_title.setStyleSheet(
                f"color:{ov.text};font-size:{max(10, round(metrics.title_px * 1.1))}px;"
                "background:transparent;"
            )
        else:
            self._root_layout.setContentsMargins(16, 16, 16, 16)
            self._root_layout.setSpacing(10)
            self._search_layout.setSpacing(10)
            self._search_row.setMinimumHeight(0)
            self._search_row.setMaximumHeight(16777215)
            self._field.setMinimumHeight(0)
            self._field.setMaximumHeight(16777215)
            self._field.setMinimumWidth(0)
            self._field.setMaximumWidth(16777215)

    def _apply_size_scale(self) -> None:
        scale = ui_scale(self.config.ui_size)
        self._scale = scale
        tokens = self._tokens = Tokens()
        ov = self._overlay
        accent = ov.accent or tokens.accent
        state = (
            ov,
            scale,
            self._design(),
            self._dock_side(),
            self._icon_size(),
        )
        if state == self._style_state:
            return
        self._style_state = state

        self.setStyleSheet(self._panel_stylesheet())
        self._thumbs.set_overlay_palette(ov)
        self._thumbs.set_scale(scale)
        if "icons" in self._views:
            self._views["icons"].set_overlay_palette(ov)
            self._views["icons"].set_scale(scale)
        if "small" in self._views:
            self._views["small"].set_overlay_palette(ov)
            self._views["small"].set_scale(scale)
        if "dock_vertical" in self._views:
            metrics = dock_metrics(self._icon_size(), scale)
            self._views["dock_vertical"].set_overlay_palette(ov)
            self._views["dock_vertical"].set_row_metrics(metrics.row_metrics())
        if "dock_horizontal" in self._views:
            metrics = dock_metrics(self._icon_size(), scale)
            self._views["dock_horizontal"].set_overlay_palette(ov)
            self._views["dock_horizontal"].set_dock_metrics(metrics, scale)

        self._apply_layout_spacing()

        if self._design() == "dock":
            metrics = dock_metrics(self._icon_size(), scale)
            field_font_px = max(11, round(metrics.title_px * 1.05))
            field_pad_v = max(
                2,
                (metrics.search_h - 2 - round(field_font_px * 1.35)) // 2,
            )
            field_pad_h = max(8, round(11 * scale))
            field_radius = max(10, metrics.search_h // 2)
            self._field.setStyleSheet(
                f"QLineEdit{{background:{ov.field_bg};"
                f"border:1px solid {ov.field_border};"
                f"border-radius:{field_radius}px;"
                f"padding:{field_pad_v}px {field_pad_h}px;"
                f"font-size:{field_font_px}px;color:{ov.text};"
                f"selection-background-color:{accent};}}"
            )
        else:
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

    def set_providers(
        self,
        window_provider: WindowProvider,
        app_provider: AppProvider,
    ) -> None:
        self._window_provider = window_provider
        self._app_provider = app_provider

    def set_mru(self, mru: MRUTracker, window_mru: WindowMRUTracker) -> None:
        self._mru = mru
        self._wmru = window_mru

    # ---- show / hide ----

    def show_palette(self, initial_query: str = "", mode: str = "all") -> None:
        fullscreen = False
        if sys.platform == "darwin":
            from ..platform.macos.overlay import prepare_for_fullscreen

            fullscreen = prepare_for_fullscreen(self)
        self._mode = mode if mode in ("all", "apps", "windows") else "all"
        self._resolve_overlay_palette()
        self._apply_view_layout()
        self._apply_size_scale()
        self._field.blockSignals(True)
        if initial_query:
            query = initial_query
            restored = False
        elif self._remember_search() and self._remembered_query:
            query = self._remembered_query
            restored = True
        else:
            query = ""
            restored = False
        self._field.setText(query)
        self._field.blockSignals(False)
        self._reset_selection(query)
        self._refresh_timer.stop()
        self._refresh(query)
        self._update_dock_title()
        current = self.screen() if hasattr(self, "screen") else None
        screen = target_screen(
            self.config.screen_preference, current, self._window_provider
        )
        animate_dock = False
        if screen is not None:
            sg = screen.availableGeometry()
            if self._design() == "dock":
                animate_dock = self._place_dock(sg)
            else:
                self._place_modal(sg)
        else:
            scale = self._scale
            if self._design() == "dock":
                metrics = dock_metrics(self._icon_size(), scale)
                if self._dock_side() in ("left", "right"):
                    self.setFixedSize(
                        metrics.vertical_width,
                        max(metrics.horizontal_height, 480),
                    )
                else:
                    self.setFixedSize(metrics.vertical_width, metrics.horizontal_height)
            else:
                panel = _PANEL_SIZE_SCALES.get(self._panel_size(), 1.0)
                self.setFixedSize(
                    round(_PALETTE_W * scale * panel),
                    round(_PALETTE_H * scale * panel),
                )
        self._relayout_active_view()
        if self._active_view is not None and hasattr(
            self._active_view, "set_hover_armed"
        ):
            self._active_view.set_hover_armed(False)
        self._install_app_filter()
        self.show()
        self.raise_()
        self.activateWindow()
        self._field.setFocus()
        if restored:
            self._field.selectAll()
            # A window activation event can briefly clear a QLineEdit's
            # selection in the next event-loop turn; restore it unless the
            # user already started replacing the text.
            QTimer.singleShot(
                0,
                lambda: self._field.selectAll()
                if self.isVisible() and self._field.text() == query
                else None,
            )
        self._apply_glass_surface()
        if sys.platform.startswith("linux"):
            from ..platform.hyprland.overlay import ensure_focused

            QTimer.singleShot(
                25,
                lambda: ensure_focused(self.windowTitle())
                if self.isVisible()
                else False,
            )
        if fullscreen:
            from ..platform.macos.overlay import raise_to_overlay_level

            raise_to_overlay_level(self)
        if animate_dock:
            self._start_dock_animation()
        self._was_active = self.isActiveWindow()
        self._start_preview_capture()

    def _place_modal(self, sg) -> None:
        scale = self._scale
        panel = _PANEL_SIZE_SCALES.get(self._panel_size(), 1.0)
        gutter = 48
        w = min(round(_PALETTE_W * scale * panel), sg.width() - gutter * 2)
        h = min(round(_PALETTE_H * scale * panel), sg.height() - gutter * 2)
        w = max(1, w)
        h = max(1, h)
        self.setFixedSize(w, h)
        x = sg.center().x() - w // 2
        if self._position() == "upper":
            y = sg.top() + max(0, sg.height() // 3 - h // 2)
            y = max(sg.top(), min(sg.top() + sg.height() - h, y))
        else:
            y = sg.center().y() - h // 2
        self.move(x, y)

    def _dock_size(self, sg, metrics) -> tuple[int, int]:
        """Content-sized dock panel capped to the screen with a free margin."""
        side = self._dock_side()
        results = len(self._results)
        # Keep both free ends of the panel off the screen edge so the rounded
        # silhouette stays visible even with many results. The dock is never
        # stretched to the full screen length; overflow scrolls instead.
        if side in ("left", "right"):
            w = min(metrics.vertical_width, max(1, sg.width()))
            rows = max(1, results)
            content_h = (
                metrics.margin * 2
                + metrics.search_h
                + metrics.spacing
                + rows * metrics.row_h
            )
            inset = max(metrics.margin, round(sg.height() * 0.08))
            max_h = max(
                metrics.margin * 2 + metrics.search_h + metrics.spacing + metrics.row_h,
                sg.height() - inset * 2,
            )
            h = min(content_h, max_h)
        else:
            h = min(metrics.horizontal_height, max(1, sg.height()))
            tiles_w = 0
            if results:
                tiles_w = (
                    4
                    + results * metrics.tile_w
                    + (results - 1) * metrics.spacing
                )
            min_w = metrics.vertical_width
            title_w = 0
            title = self._dock_title.text()
            if title:
                title_w = (
                    self._dock_title.fontMetrics().horizontalAdvance(title) + 8
                )
            header_w = min_w + (
                metrics.spacing + title_w if title else 0
            )
            content_w = max(
                min_w,
                metrics.margin * 2 + tiles_w,
                metrics.margin * 2 + header_w,
            )
            inset = max(metrics.margin, round(sg.width() * 0.08))
            max_w = max(min_w, sg.width() - inset * 2)
            w = min(content_w, max_w, max(1, sg.width()))
        return max(1, int(w)), max(1, int(h))

    def _place_dock(self, sg, *, animate: bool | None = None) -> bool:
        metrics = dock_metrics(self._icon_size(), self._scale)
        side = self._dock_side()
        self._dock_sg = sg
        w, h = self._dock_size(sg, metrics)
        if side in ("left", "right"):
            x = sg.x() if side == "left" else sg.x() + sg.width() - w
            y = sg.y() + (sg.height() - h) // 2
            start = QPoint(
                sg.x() - w if side == "left" else sg.x() + sg.width(), y
            )
        else:
            x = sg.x() + (sg.width() - w) // 2
            y = sg.y() if side == "top" else sg.y() + sg.height() - h
            start = QPoint(
                x, sg.y() - h if side == "top" else sg.y() + sg.height()
            )
        self.setFixedSize(w, h)
        target = QPoint(int(x), int(y))
        self._dock_start = start
        self._dock_target = target
        if animate is None:
            animate = self._should_animate_dock()
        self.move(start if animate else target)
        return animate

    def _should_animate_dock(self) -> bool:
        if self._design() != "dock":
            return False
        if reduce_motion():
            return False
        return True

    def _start_dock_animation(self) -> None:
        if self._anim is not None:
            self._anim.stop()
        anim = QPropertyAnimation(self, b"pos", self)
        anim.setDuration(140)
        anim.setStartValue(self._dock_start)
        anim.setEndValue(self._dock_target)
        anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim = anim
        anim.start()

    def _relayout_active_view(self) -> None:
        view = self._active_view
        if view is None:
            return
        if hasattr(view, "relayout"):
            view.relayout()
        if view is self._thumbs:
            self._overview.relayout()

    def _resolve_overlay_palette(self) -> None:
        base = overlay_palette_from_config(self.config)
        self._glass_requested = glass_enabled_for(self.config)
        self._overlay = (
            glass_overlay_palette(base) if self._glass_requested else base
        )

    def _install_app_filter(self) -> None:
        if self._app_filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._app_filter_installed = True

    def _remove_app_filter(self) -> None:
        if not self._app_filter_installed:
            return
        app = QApplication.instance()
        if app is not None:
            app.removeEventFilter(self)
        self._app_filter_installed = False

    def _apply_glass_surface(self) -> None:
        if sys.platform != "darwin":
            return
        from ..platform.macos.glass import apply_glass

        active = apply_glass(
            self,
            enabled=self._glass_requested,
            radius=self._corner_radius(),
            rounded_corners=self._rounded_corners(),
            flush_sides=(self._dock_side(),) if self._design() == "dock" else (),
            shadow=False,
        )
        if self._glass_requested and not active:
            self._glass_requested = False
            self._overlay = overlay_palette_from_config(self.config)
            self._apply_size_scale()

    def hide_palette(self) -> None:
        self._remove_app_filter()
        self._refresh_timer.stop()
        self._preview_flush_timer.stop()
        if self._anim is not None:
            self._anim.stop()
            self._anim = None
        self._was_active = False
        self.hide()
        self.dismissed.emit()

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        paint_styled_background(self)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        self._remove_app_filter()
        if sys.platform == "darwin":
            from ..platform.macos.glass import apply_glass

            apply_glass(self, enabled=False)
        super().hideEvent(event)

    # ---- events ----

    def _handle_navigation_key(self, key: int) -> bool:
        view = self._active_view
        if view is None:
            return False
        if hasattr(view, "handles_key") and view.handles_key(key):
            view.move_selection(key)
            return True
        return False

    def eventFilter(self, obj, event):
        if obj is self._field and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self.hide_palette()
                return True
            if self._handle_navigation_key(key):
                return True
        # Arm hover-selection on the first real mouse move over the palette.
        if (
            event.type() == QEvent.MouseMove
            and self.isVisible()
        ):
            gpos = event.globalPosition().toPoint()
            if self.rect().contains(self.mapFromGlobal(gpos)):
                if self._active_view is not None and hasattr(
                    self._active_view, "set_hover_armed"
                ):
                    self._active_view.set_hover_armed(True)
        # Click outside dismisses the palette (dock and modal alike).
        if event.type() == QEvent.MouseButtonPress and self.isVisible():
            try:
                gpos = event.globalPosition().toPoint()
            except Exception:
                gpos = None
            if gpos is not None and not self.frameGeometry().contains(gpos):
                self.hide_palette()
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
        if event.type() == QEvent.ActivationChange and self.isVisible():
            if self.isActiveWindow():
                self._was_active = True
                if self.focusWidget() is None:
                    self._field.setFocus()
            elif self._was_active:
                self.hide_palette()

    def _reset_selection(self, _text: str) -> None:
        view = self._active_view
        if view is not None and self._results and hasattr(view, "set_current_index"):
            view.set_current_index(0, emit=False)

    def _sync_overview_highlight(self) -> None:
        self._thumbs._sync_overview_highlight()

    # ---- preview capture ----

    def _wants_previews(self) -> bool:
        return self._design() == "modal" and self._style() == "thumbnails"

    def _start_preview_capture(self) -> None:
        if self._window_provider is None:
            return
        if not self._wants_previews() or self._mode == "apps":
            return
        ids = [
            w.window_id
            for w in self._all_windows
            if not w.is_minimized and w.window_id > 0
        ]
        if not ids:
            return
        selected_id = None
        row = self._active_view.current_index() if self._active_view else -1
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
        if not self._wants_previews():
            return
        if not self._preview_flush_timer.isActive():
            self._preview_flush_timer.start()

    def _flush_previews(self) -> None:
        if self.isVisible() and self._wants_previews():
            self._thumbs.update_previews(self._preview_cache.snapshot())
            self._sync_overview_highlight()

    def _order_windows_mru(self, windows: list) -> list:
        if self._wmru is None or not windows:
            return windows
        ordered_ids = self._wmru.order([w.window_id for w in windows])
        by_id = {w.window_id: w for w in windows}
        return [by_id[wid] for wid in ordered_ids if wid in by_id]

    def _order_apps_mru(self, apps: list) -> list:
        if self._mru is None or not apps:
            return apps
        keys = [a.bundle_id or a.name for a in apps]
        ordered_keys = self._mru.order(keys)
        by_key = {a.bundle_id or a.name: a for a in apps}
        return [by_key[k] for k in ordered_keys if k in by_key]

    # ---- refresh ----

    def _schedule_refresh(self, text: str) -> None:
        self._pending_query = text
        # Only retain the query while the setting is on; turning it off
        # must not keep accumulating a search to restore later.
        self._remembered_query = text if self._remember_search() else ""
        self._refresh_timer.start()

    def _refresh(self, text: str) -> None:
        if self._window_provider is None or self._app_provider is None:
            return
        try:
            windows = self._window_provider.list_windows()
            apps = self._app_provider.list_apps()
        except Exception:
            return
        windows = self._order_windows_mru(windows)
        apps = self._order_apps_mru(apps)
        self._all_windows = windows
        self._previews.sync_windows([w.window_id for w in windows])
        palette_cfg = self._palette_cfg()
        # Provide a palette config view even for lightweight test doubles.
        if not hasattr(palette_cfg, "windows_first"):
            pass
        results = match(
            text,
            windows,
            apps,
            palette_cfg
            if palette_cfg is not None
            and hasattr(palette_cfg, "max_results")
            else _MatchCfg(self._max_results(), self._windows_first()),
        )
        for src in self._sources:
            try:
                results.extend(src.search(text))
            except Exception:
                continue
        if self._mode == "windows":
            results = [r for r in results if r.is_window]
        elif self._mode == "apps":
            results = [r for r in results if not r.is_window]
        results = results[: self._max_results()]
        if self._app_provider is not None:
            icon_for = getattr(self._app_provider, "icon_for_bundle_id", None)
            icon_cache: dict[str, str | None] = {}
            for r in results:
                if (
                    icon_for is not None
                    and r.is_window
                    and not r.icon_path
                    and r.bundle_id
                ):
                    if r.bundle_id not in icon_cache:
                        icon_cache[r.bundle_id] = (
                            icon_for(r.bundle_id)
                        )
                    r.icon_path = icon_cache[r.bundle_id]
        self._results = results
        self._render_results(text)

    def _render_results(self, text: str) -> None:
        view = self._active_view
        if view is self._thumbs:
            self._thumbs.set_results(self._results)
            self._update_overview(text)
        elif view is not None:
            view.set_results(self._results)
            self._update_dock_title()
            if (
                self._design() == "dock"
                and self.isVisible()
                and self._dock_sg is not None
            ):
                self._place_dock(self._dock_sg, animate=False)

    def _populate_list(self) -> None:
        self._render_results(self._field.text())

    def _update_overview(self, text: str) -> None:
        if self._mode == "apps":
            self._thumbs.set_window_entries([])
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
            icon_for = (
                getattr(self._app_provider, "icon_for_bundle_id", None)
                if self._app_provider is not None
                else None
            )
            if w.bundle_id and icon_for is not None:
                icon = icon_for(w.bundle_id)
            entries.append(
                _WindowEntry(
                    window_id=w.window_id,
                    title=label,
                    app_name=w.app_name,
                    icon_path=icon,
                    bundle_id=w.bundle_id,
                )
            )
        self._thumbs.set_window_entries(
            entries, self._preview_cache.snapshot()
        )

    def _update_dock_title(self) -> None:
        view = self._active_view
        text = ""
        if view is not None:
            idx = view.current_index()
            if 0 <= idx < len(self._results):
                text = self._results[idx].name
        self._dock_title.setText(text)
        self._dock_title.setToolTip(text)

    def _on_view_selection_changed(self, _index: int) -> None:
        self._update_dock_title()

    def _activate_selected(self) -> None:
        view = self._active_view
        if view is None:
            return
        row = view.current_index()
        if row < 0 or row >= len(self._results):
            return
        self._activate_result(self._results[row])

    def _activate_result(self, r: Result) -> None:
        if r.is_window and r.window_id is not None:
            self.activate_window.emit(r.window_id)
        elif r.bundle_id and not r.bundle_path:
            self.activate_app.emit(r.bundle_id)
        elif r.bundle_path:
            self.launch_app.emit(r.bundle_path)
        self.selection_made.emit(r)
        self.hide_palette()

    def _on_result_activated(self, result) -> None:
        if isinstance(result, Result):
            self._activate_result(result)

    def _on_overview_activate(self, window_id: int) -> None:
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

    def _on_close_result(self, result) -> None:
        if isinstance(result, Result) and result.is_window and result.window_id is not None:
            self._on_close_window(result.window_id)

    def _on_close_window(self, window_id: int) -> None:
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
        self._render_results(self._field.text())


class _MatchCfg:
    """Minimal matcher config for lightweight test doubles without a palette."""

    def __init__(self, max_results: int, windows_first: bool) -> None:
        self.max_results = max_results
        self.windows_first = windows_first
