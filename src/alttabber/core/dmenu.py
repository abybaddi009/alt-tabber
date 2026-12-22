"""Lightweight picker overlay for ``alttabber --dmenu`` and scripts.

Deliberately separate from :class:`~alttabber.core.palette.PaletteWindow`:
input is a plain list of lines, there are no window previews or app
providers, and the result is the selected line(s) rather than an activation.
"""

from __future__ import annotations

import sys

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QFrame,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .config import Config
from .matcher import score_text
from .screens import target_screen
from .theme import (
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

_MATCH_FLOOR = 30.0


def filter_items(items: list[str], query: str) -> list[int]:
    """Return original indices matching ``query`` (fuzzy, order preserved)."""
    q = (query or "").strip().lower()
    if not q:
        return list(range(len(items)))
    scored: list[tuple[float, int]] = []
    for index, item in enumerate(items):
        score = score_text(q, [item.lower()])
        if score >= _MATCH_FLOOR:
            scored.append((score, index))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [index for _score, index in scored]


class PickerWindow(QWidget):
    accepted = Signal(list)  # selected values (strings)
    cancelled = Signal()

    def __init__(
        self,
        config: Config,
        items: list[str],
        *,
        multi_select: bool = False,
        query: str = "",
    ) -> None:
        super().__init__()
        self.config = config
        self._items = list(items)
        self._visible: list[int] = []
        self._marked: set[int] = set()
        self._multi_select = multi_select
        self._scale = ui_scale(config.ui_size)
        self._glass_requested = False
        self._tokens = Tokens()
        self._resolve_overlay_palette()

        self.setWindowFlags(
            Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint | Qt.Tool
        )
        self.setWindowTitle("Alt-Tabber")
        self.setAttribute(Qt.WA_DeleteOnClose, False)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_StyledBackground, True)

        self._field = QLineEdit()
        self._field.setPlaceholderText("Filter…")
        self._field.setClearButtonEnabled(True)
        self._field.textChanged.connect(self._on_text_changed)
        self._field.installEventFilter(self)

        self._list = QListWidget()
        self._list.setObjectName("pickerList")
        self._list.setFocusPolicy(Qt.NoFocus)
        self._list.setUniformItemSizes(True)
        self._list.itemDoubleClicked.connect(self._on_item_double_clicked)

        self._hint = QLabel()
        self._hint.setObjectName("pickerHint")
        self._hint.setText("Shift+Enter marks · Enter accepts")
        self._hint.setVisible(multi_select)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        layout.addWidget(self._field)
        divider = QFrame()
        divider.setObjectName("pickerDivider")
        divider.setFixedHeight(1)
        layout.addWidget(divider)
        layout.addWidget(self._list, stretch=1)
        layout.addWidget(self._hint)

        self._apply_style()
        self._field.setText(query)
        self._refresh(query)
        self.hide()

    def _apply_style(self) -> None:
        ov = self._overlay
        accent = ov.accent or self._tokens.accent
        accent_text = ov.accent_text or self._tokens.accent_text
        scale = self._scale
        field_font_px = max(11, round(20 * scale))
        list_font_px = max(10, round(13 * scale))
        item_pad_v = max(4, round(6 * scale))
        item_pad_h = max(6, round(8 * scale))
        self.setStyleSheet(
            f"PickerWindow{{background:{ov.background};border-radius:{OVERLAY_RADIUS}px;}}"
            f"#pickerDivider{{background:{ov.separator};border:none;}}"
            f"QLineEdit{{background:transparent;border:none;padding:10px 14px;font-size:{field_font_px}px;"
            f"color:{ov.text};selection-background-color:{accent};}}"
            f"#pickerList{{background:transparent;border:none;"
            f"outline:0;color:{ov.text};font-size:{list_font_px}px;padding:6px;}}"
            f"QListWidget::item{{padding:{item_pad_v}px {item_pad_h}px;"
            f"border-radius:{SELECTION_RADIUS}px;}}"
            f"QListWidget::item:selected{{background:{accent};color:{accent_text};}}"
            f"QListWidget::item:hover:!selected{{background:{ov.hover};}}"
            + scrollbar_style(ov)
            + f"#pickerHint{{color:{ov.muted};font-size:{max(10, round(11 * scale))}px;}}"
        )
        icon_px = max(16, round(20 * scale))
        self._list.setIconSize(QSize(icon_px, icon_px))

    # ---- filtering / selection ----

    def _on_text_changed(self, text: str) -> None:
        self._refresh(text)

    def _refresh(self, text: str) -> None:
        self._visible = filter_items(self._items, text)
        self._list.clear()
        for index in self._visible:
            label = self._items[index]
            if self._multi_select and index in self._marked:
                label = f"✓ {label}"
            item = QListWidgetItem(label)
            item.setData(Qt.UserRole, index)
            self._list.addItem(item)
        if self._visible:
            self._list.setCurrentRow(0)

    def _current_index(self) -> int | None:
        row = self._list.currentRow()
        if 0 <= row < len(self._visible):
            return self._visible[row]
        return None

    def _toggle_current(self) -> None:
        if not self._multi_select:
            return
        index = self._current_index()
        if index is None:
            return
        if index in self._marked:
            self._marked.remove(index)
        else:
            self._marked.add(index)
        row = self._list.currentRow()
        self._refresh(self._field.text())
        if self._list.count():
            self._list.setCurrentRow(min(row, self._list.count() - 1))

    def _accept(self) -> None:
        if self._multi_select and self._marked:
            chosen = sorted(self._marked)
        else:
            current = self._current_index()
            if current is None:
                return
            chosen = [current]
        values = [self._items[i] for i in chosen]
        self.hide()
        self.accepted.emit(values)

    def _cancel(self) -> None:
        self.hide()
        self.cancelled.emit()

    def _on_item_double_clicked(self, item: QListWidgetItem) -> None:
        index = item.data(Qt.UserRole)
        if index in self._visible:
            self._list.setCurrentRow(self._visible.index(index))
        self._accept()

    # ---- events ----

    def eventFilter(self, obj, event):
        if obj is self._field and event.type() == QEvent.KeyPress:
            key = event.key()
            if key == Qt.Key_Escape:
                self._cancel()
                return True
            if key in (Qt.Key_Return, Qt.Key_Enter):
                if event.modifiers() & Qt.ShiftModifier and self._multi_select:
                    self._toggle_current()
                else:
                    self._accept()
                return True
            if key in (Qt.Key_Up, Qt.Key_Down):
                self._move_selection(key == Qt.Key_Down)
                return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event) -> None:
        key = event.key()
        if key == Qt.Key_Escape:
            self._cancel()
            return
        if key in (Qt.Key_Return, Qt.Key_Enter):
            if event.modifiers() & Qt.ShiftModifier and self._multi_select:
                self._toggle_current()
            else:
                self._accept()
            return
        if key in (Qt.Key_Up, Qt.Key_Down):
            self._move_selection(key == Qt.Key_Down)
            return
        super().keyPressEvent(event)

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt override
        paint_styled_background(self)

    def hideEvent(self, event) -> None:  # noqa: N802 - Qt override
        if sys.platform == "darwin":
            from ..platform.macos.glass import apply_glass

            apply_glass(self, enabled=False)
        super().hideEvent(event)

    def _move_selection(self, down: bool) -> None:
        n = self._list.count()
        if n == 0:
            return
        row = self._list.currentRow()
        if down:
            row = row + 1 if row < n - 1 else 0
        else:
            row = row - 1 if row > 0 else n - 1
        self._list.setCurrentRow(row)

    # ---- show ----

    def _update_geometry(self) -> None:
        rows = max(1, min(len(self._visible), 10))
        height = 92 + rows * max(28, round(34 * self._scale))
        if self._multi_select:
            height += 24
        width = 640
        screen = target_screen(self.config.screen_preference, None, None)
        if screen is not None:
            sg = screen.availableGeometry()
            width = min(width, sg.width() - 48)
            height = min(height, sg.height() - 48)
            self.setFixedSize(width, height)
            self.move(
                sg.center().x() - width // 2,
                sg.center().y() - height // 2,
            )
        else:
            self.setFixedSize(width, height)

    def _resolve_overlay_palette(self) -> None:
        base = overlay_palette_from_config(self.config)
        self._glass_requested = glass_enabled_for(self.config)
        self._overlay = (
            glass_overlay_palette(base) if self._glass_requested else base
        )

    def show_picker(self) -> None:
        self._resolve_overlay_palette()
        self._apply_style()
        fullscreen = False
        if sys.platform == "darwin":
            from ..platform.macos.overlay import prepare_for_fullscreen

            fullscreen = prepare_for_fullscreen(self)
        self._update_geometry()
        self.show()
        self.raise_()
        self.activateWindow()
        self._field.setFocus()
        if sys.platform == "darwin":
            from ..platform.macos.glass import apply_glass

            active = apply_glass(self, enabled=self._glass_requested, radius=OVERLAY_RADIUS)
            if self._glass_requested and not active:
                self._glass_requested = False
                self._overlay = overlay_palette_from_config(self.config)
                self._apply_style()
        if fullscreen:
            from ..platform.macos.overlay import raise_to_overlay_level

            raise_to_overlay_level(self)
        if sys.platform.startswith("linux"):
            from ..platform.hyprland.overlay import ensure_focused

            QTimer.singleShot(
                25,
                lambda: ensure_focused(self.windowTitle()) if self.isVisible() else False,
            )
