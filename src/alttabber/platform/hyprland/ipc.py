"""Low-latency event channel between Hyprland keybinds and the app.

Hyprland binds run ``printf 'next\\n' > …/alttabber.fifo``. A FIFO keeps
per-keypress latency to one shell builtin: spawning a Python ``--ipc`` client
per Tab press would add ~60 ms and could reorder rapid presses. The app reads
the FIFO through a QSocketNotifier; the CLI path (``alttabber --ipc …``) is a
fallback for users who prefer to bind it themselves.
"""

from __future__ import annotations

import os
import stat
from pathlib import Path

from PySide6.QtCore import QObject, QSocketNotifier, Signal

DEFAULT_EVENTS = ("next", "prev", "commit", "cancel", "launcher", "S:", "P:", "C", "X", "L:")


def fifo_path() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if runtime:
        return Path(runtime) / "alttabber.fifo"
    return Path("/tmp") / f"alttabber-{os.getuid()}.fifo"


def send_event(event: str, path: Path | None = None) -> bool:
    """Write one event to a running instance; False if nothing is listening."""
    target = path or fifo_path()
    try:
        fd = os.open(target, os.O_WRONLY | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        os.write(fd, (event.strip() + "\n").encode("utf-8"))
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


class EventServer(QObject):
    """Own the FIFO and emit complete lines received on it."""

    event_received = Signal(str)

    def __init__(self, path: Path | None = None) -> None:
        super().__init__()
        self._path = path or fifo_path()
        self._fd: int | None = None
        self._notifier: QSocketNotifier | None = None
        self._buffer = b""

    @property
    def path(self) -> Path:
        return self._path

    def start(self) -> bool:
        """Create the FIFO and start reading events.

        Returns False if another Alt-Tabber instance already owns the FIFO,
        so a stray second launch cannot silently steal the keybinds.
        """
        if self._fd is not None:
            return True
        self._path.parent.mkdir(parents=True, exist_ok=True)
        if self._path.exists():
            # A stale bind (app killed without cleanup) can have turned the
            # missing FIFO path into a regular file. Only a FIFO with a live
            # reader means a second instance.
            try:
                is_fifo = stat.S_ISFIFO(self._path.stat().st_mode)
            except OSError:
                is_fifo = False
            if is_fifo:
                try:
                    probe = os.open(self._path, os.O_WRONLY | os.O_NONBLOCK)
                except OSError:
                    pass
                else:
                    os.close(probe)
                    return False
            try:
                self._path.unlink()
            except OSError:
                return False
        try:
            os.mkfifo(self._path, 0o600)
        except FileExistsError:
            pass
        except OSError:
            return False
        try:
            # O_RDWR keeps a writer reference open, so reads return EAGAIN
            # instead of EOF when no bind is currently writing.
            self._fd = os.open(self._path, os.O_RDWR | os.O_NONBLOCK)
        except OSError:
            return False
        self._notifier = QSocketNotifier(self._fd, QSocketNotifier.Read, self)
        self._notifier.activated.connect(self._on_readable)
        return True

    def _on_readable(self, *_args) -> None:
        fd = self._fd
        if fd is None:
            return
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                self.stop()
                return
            if not chunk:
                break
            self._buffer += chunk
            while b"\n" in self._buffer:
                line, self._buffer = self._buffer.split(b"\n", 1)
                event = line.decode("utf-8", "ignore").strip()
                if event:
                    self.event_received.emit(event)

    def stop(self) -> None:
        if self._notifier is not None:
            self._notifier.setEnabled(False)
            self._notifier.deleteLater()
            self._notifier = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            finally:
                self._fd = None
        try:
            self._path.unlink()
        except OSError:
            pass
        self._buffer = b""
