"""Language-neutral script modes over NDJSON stdio.

Protocol v1 (one JSON object per line, UTF-8):

launcher -> mode
  {"type":"init","protocol":1,"query":"...","multi_select":false}
  {"type":"query","query":"...","seq":1}          (filter:"mode" only)
  {"type":"activate","action":"default","id":"...","selected":["..."]}
  {"type":"cancel"}

mode -> launcher
  {"type":"items","items":[{"id":"...","label":"...","detail":"...",
                            "icon":"..."}],"filter":"local"|"mode","seq":1}
  {"type":"result","ok":true} / {"type":"result","ok":false,"error":"..."}
  {"type":"error","error":"..."}

Modes must write protocol lines to stdout and diagnostics to stderr. A mode
that stays alive receives ``query`` and ``activate`` messages and owns the
selected action. A static mode may send one ``items`` message and exit; the
launcher filters locally, emits the selection record to the caller, and does
not expect an ``activate`` reply.
"""

from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QProcess, QTimer, Qt, Signal
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QListWidgetItem

from .config import Config, ModeDef
from .dmenu import PickerWindow, filter_items

PROTOCOL_VERSION = 1
_FILTER_MODES = ("local", "mode")


class ModeError(RuntimeError):
    """A script mode is missing, misconfigured, or violated the protocol."""


@dataclass(frozen=True)
class ModeItem:
    id: str
    label: str
    detail: str = ""
    icon: str | None = None


def resolve_mode(config: Config, spec: str) -> ModeDef:
    """Resolve a configured mode name or a direct command string."""
    name = (spec or "").strip()
    if not name:
        raise ModeError("--mode needs a configured mode name or a command")
    if name in config.modes:
        return config.modes[name]
    try:
        command = shlex.split(name)
    except ValueError as exc:
        raise ModeError(f"invalid mode command: {exc}") from exc
    if not command:
        raise ModeError("--mode needs a configured mode name or a command")
    return ModeDef(name=_default_mode_name(command), command=command)


def _default_mode_name(command: list[str]) -> str:
    exe = Path(command[0]).name or command[0]
    if exe.startswith("python") and not exe.startswith("python-config"):
        for arg in command[1:]:
            if arg.startswith("-"):
                continue
            return Path(arg).name or exe
    return exe


def mode_record(mode_name: str, item: ModeItem) -> dict:
    rec: dict = {
        "kind": "mode",
        "mode": mode_name,
        "id": item.id,
        "label": item.label,
    }
    if item.detail:
        rec["detail"] = item.detail
    if item.icon:
        rec["icon"] = item.icon
    return rec


class ModePickerWindow(PickerWindow):
    """Picker with labels/details/icons and dynamic remote filtering."""

    chosen = Signal(list)  # list[ModeItem]
    query_changed = Signal(str)

    def __init__(
        self,
        config: Config,
        *,
        multi_select: bool = False,
        query: str = "",
    ) -> None:
        self._mode_entries: list[ModeItem] = []
        self._remote_filter = False
        super().__init__(config, [], multi_select=multi_select, query=query)
        self._field.setPlaceholderText("Filter script mode…")
        self.set_status("Loading mode…")

    def set_status(self, text: str) -> None:
        self._hint.setText(text)
        self._hint.setVisible(bool(text))

    def set_entries(self, entries: list[ModeItem]) -> None:
        self._mode_entries = list(entries)
        self._items = [self._display(entry) for entry in entries]
        self._marked.clear()
        self._refresh(self._field.text())
        self._update_geometry()
        if self._multi_select:
            self.set_status("Shift+Enter marks · Enter accepts")
        else:
            self.set_status("")

    def set_filter_mode(self, filter_mode: str) -> None:
        remote = filter_mode == "mode"
        if remote == self._remote_filter:
            return
        self._remote_filter = remote
        self._refresh(self._field.text())

    @staticmethod
    def _display(entry: ModeItem) -> str:
        if entry.detail:
            return f"{entry.label}  ·  {entry.detail}"
        return entry.label

    def _rebuild_rows(self, indices) -> None:
        self._visible = list(indices)
        self._list.clear()
        for index in self._visible:
            label = self._items[index]
            if self._multi_select and index in self._marked:
                label = f"✓ {label}"
            row = QListWidgetItem(label)
            row.setData(Qt.UserRole, index)
            icon = (
                self._mode_entries[index].icon
                if 0 <= index < len(self._mode_entries)
                else None
            )
            if icon:
                row.setIcon(
                    QIcon(icon) if os.path.exists(icon) else QIcon.fromTheme(icon)
                )
            self._list.addItem(row)
        if self._visible:
            self._list.setCurrentRow(0)

    def _refresh(self, text: str) -> None:
        if getattr(self, "_remote_filter", False):
            self._rebuild_rows(range(len(self._items)))
        else:
            self._rebuild_rows(filter_items(self._items, text))

    def _on_text_changed(self, text: str) -> None:
        if self._remote_filter:
            self.query_changed.emit(text)
        else:
            self._refresh(text)

    def _accept(self) -> None:
        if self._multi_select and self._marked:
            chosen = sorted(self._marked)
        else:
            current = self._current_index()
            if current is None:
                return
            chosen = [current]
        selected = [
            self._mode_entries[i]
            for i in chosen
            if 0 <= i < len(self._mode_entries)
        ]
        self.hide()
        self.chosen.emit(selected)


class ModeProcess(QObject):
    """Own one external mode subprocess and its NDJSON session."""

    items_updated = Signal(list, str)  # list[ModeItem], filter mode
    failed = Signal(str)
    activation_finished = Signal(bool, str)

    def __init__(
        self,
        name: str,
        command: list[str],
        *,
        initial_query: str = "",
        multi_select: bool = False,
        activation_timeout_ms: int = 10_000,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if not command:
            raise ModeError("mode command must not be empty")
        self.name = name
        self.command = list(command)
        self._initial_query = initial_query
        self._multi_select = multi_select
        self._activation_timeout_ms = activation_timeout_ms
        self._proc = QProcess(self)
        self._proc.setProcessChannelMode(
            QProcess.ProcessChannelMode.ForwardedErrorChannel
        )
        self._proc.started.connect(self._on_started)
        self._proc.readyReadStandardOutput.connect(self._on_ready_read)
        self._proc.finished.connect(self._on_finished)
        self._proc.errorOccurred.connect(self._on_error)
        self._out = b""
        self._items: list[ModeItem] = []
        self._filter_mode = "local"
        self._got_items = False
        self._static = False
        self._stopping = False
        self._failed = False
        self._activating = False
        self._activation_done = False
        self._activation_token = 0
        self._query_seq = 0
        self._latest_seq = 0

    @property
    def items(self) -> list[ModeItem]:
        return list(self._items)

    @property
    def filter_mode(self) -> str:
        return self._filter_mode

    @property
    def is_static(self) -> bool:
        return self._static

    @property
    def running(self) -> bool:
        return self._proc.state() == QProcess.ProcessState.Running

    def start(self) -> None:
        if self.running or self._stopping:
            return
        self._proc.setProgram(self.command[0])
        self._proc.setArguments(self.command[1:])
        self._proc.start()

    def _write(self, payload: dict) -> bool:
        if self._stopping or not self.running:
            return False
        self._proc.write(
            (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        )
        return True

    def _on_started(self) -> None:
        self._write(
            {
                "type": "init",
                "protocol": PROTOCOL_VERSION,
                "query": self._initial_query,
                "multi_select": self._multi_select,
            }
        )

    def send_query(self, text: str) -> None:
        if self._static or not self.running:
            return
        self._query_seq += 1
        self._latest_seq = self._query_seq
        self._write({"type": "query", "query": text, "seq": self._query_seq})

    def activate(self, selected: list[ModeItem]) -> None:
        if self._activating or self._activation_done:
            return
        if self._static or not self.running:
            self._activation_done = True
            self.activation_finished.emit(True, "")
            return
        self._activating = True
        self._activation_token += 1
        token = self._activation_token
        ids = [item.id for item in selected]
        payload = {
            "type": "activate",
            "action": "default",
            "id": ids[0] if ids else "",
            "selected": ids,
        }
        if not self._write(payload):
            self._activating = False
            self._activation_done = True
            self.activation_finished.emit(False, "mode process is not running")
            return
        QTimer.singleShot(
            self._activation_timeout_ms,
            lambda: self._on_activation_timeout(token),
        )

    def _on_activation_timeout(self, token: int) -> None:
        if token != self._activation_token or not self._activating:
            return
        self._activating = False
        self._activation_done = True
        self.activation_finished.emit(False, "mode activation timed out")
        self.stop()

    def cancel(self) -> None:
        if self._activating:
            self._activating = False
        if self.running:
            self._write({"type": "cancel"})
            self._proc.closeWriteChannel()

    def stop(self) -> None:
        if self._stopping:
            return
        self._stopping = True
        try:
            if self._proc.state() != QProcess.ProcessState.NotRunning:
                self._proc.terminate()
                if not self._proc.waitForFinished(150):
                    self._proc.kill()
                    self._proc.waitForFinished(150)
        except Exception:
            pass

    def _on_error(self, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._fail(
                f"could not start mode {self.name!r}: {self._proc.errorString()}"
            )

    def _on_ready_read(self) -> None:
        data = bytes(self._proc.readAllStandardOutput())
        if not data:
            return
        self._out += data
        while b"\n" in self._out:
            raw, self._out = self._out.split(b"\n", 1)
            line = raw.decode("utf-8", "replace").strip()
            if line:
                self._handle_line(line)

    def _handle_line(self, line: str) -> None:
        try:
            message = json.loads(line)
        except ValueError:
            self._fail("mode wrote invalid JSON to stdout")
            return
        if not isinstance(message, dict):
            self._fail("mode message must be a JSON object")
            return
        kind = message.get("type")
        if kind == "error":
            self._fail(str(message.get("error") or "mode error"))
        elif kind == "items":
            self._handle_items(message)
        elif kind == "result":
            self._handle_result(message)
        # Unknown message types are ignored for forward compatibility.

    def _handle_items(self, message: dict) -> None:
        if self._activating:
            return
        seq = message.get("seq")
        if seq is not None:
            if isinstance(seq, bool) or not isinstance(seq, int):
                self._fail("items seq must be an integer")
                return
            if seq < self._latest_seq:
                return
        raw_items = message.get("items")
        if not isinstance(raw_items, list):
            self._fail("items message is missing an items list")
            return
        filter_mode = message.get("filter") or "local"
        if filter_mode not in _FILTER_MODES:
            self._fail(f"unknown filter mode: {filter_mode!r}")
            return
        items: list[ModeItem] = []
        seen: set[str] = set()
        for raw in raw_items:
            if not isinstance(raw, dict):
                self._fail("each mode item must be a JSON object")
                return
            raw_id = raw.get("id")
            if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int)):
                self._fail("mode item id must be a string or integer")
                return
            item_id = str(raw_id)
            if item_id in seen:
                self._fail(f"duplicate mode item id: {item_id!r}")
                return
            seen.add(item_id)
            label = raw.get("label")
            if not isinstance(label, str) or not label.strip():
                self._fail("mode item label must be a non-empty string")
                return
            detail = raw.get("detail", "")
            icon = raw.get("icon")
            if detail is None:
                detail = ""
            if not isinstance(detail, str):
                self._fail("mode item detail must be a string")
                return
            if icon is not None and not isinstance(icon, str):
                self._fail("mode item icon must be a string")
                return
            items.append(
                ModeItem(
                    id=item_id,
                    label=label,
                    detail=detail,
                    icon=icon or None,
                )
            )
        self._items = items
        self._filter_mode = filter_mode
        self._got_items = True
        self.items_updated.emit(list(items), filter_mode)

    def _handle_result(self, message: dict) -> None:
        if not self._activating:
            return
        ok = message.get("ok", True)
        if not isinstance(ok, bool):
            self._fail("result ok must be a boolean")
            return
        error = str(message.get("error") or "")
        self._activating = False
        self._activation_done = True
        self.activation_finished.emit(
            ok, "" if ok else (error or "mode refused activation")
        )

    def _on_finished(self, exit_code: int, exit_status) -> None:
        if self._stopping:
            return
        leftover = self._out.decode("utf-8", "replace").strip()
        self._out = b""
        if leftover:
            self._handle_line(leftover)
        if self._failed:
            return
        if self._activating:
            self._activating = False
            self._activation_done = True
            if exit_status == QProcess.ExitStatus.NormalExit and exit_code == 0:
                self.activation_finished.emit(True, "")
            else:
                self.activation_finished.emit(
                    False, f"mode exited with code {exit_code}"
                )
            return
        if not self._got_items:
            self._fail(f"mode exited with code {exit_code} before returning items")
            return
        if not self._static:
            self._static = True
            if self._filter_mode == "mode":
                # Remote filtering requires a live process; fall back to
                # local filtering for the items we already have.
                self._filter_mode = "local"
                self.items_updated.emit(list(self._items), "local")

    def _fail(self, message: str) -> None:
        if self._failed:
            return
        self._failed = True
        if self._activating:
            self._activating = False
            self._activation_done = True
            self.activation_finished.emit(False, message)
        else:
            self.failed.emit(message)
        self.stop()
