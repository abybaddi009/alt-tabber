"""QLocalServer side of the resident app's request/response control socket.

One request line per connection: ``{"cmd": ...}\\n``; the handler calls the
supplied ``respond`` callback once, which writes one JSON line and closes the
connection. Handlers may defer ``respond`` (e.g. until the user picks a
result from an overlay).
"""

from __future__ import annotations

import json
import os
import socket
import stat
from typing import Callable

from PySide6.QtCore import QObject, QSocketNotifier
from PySide6.QtNetwork import QLocalServer, QLocalSocket

from .paths import control_socket_path

Handler = Callable[[dict, Callable[[dict], None]], None]


class ControlServer(QObject):
    def __init__(self, handler: Handler, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._handler = handler
        self._server = QLocalServer(self)
        self._server.newConnection.connect(self._on_new_connection)
        self._buffers: dict[QLocalSocket, bytes] = {}
        self._responded: set[QLocalSocket] = set()
        self._sockets: set[QLocalSocket] = set()
        self._adopted = False
        self._adopted_fd: int | None = None
        self._notifier: QSocketNotifier | None = None

    @property
    def path(self):
        return control_socket_path()

    @property
    def adopted(self) -> bool:
        """True when the socket descriptor came from systemd socket activation."""
        return self._adopted

    def start(self) -> tuple[bool, str]:
        """Bind the socket (or adopt systemd's); returns (ok, error_message)."""
        fd = _systemd_listen_fd()
        if fd is not None:
            # Do not hand the fd to QLocalServer: it remembers the path from
            # the descriptor and unlinks it on close, which would remove the
            # path owned by systemd's .socket unit. Accept with a notifier.
            try:
                probe = socket.socket(fileno=os.dup(fd))
                try:
                    accepting = bool(
                        probe.getsockopt(socket.SOL_SOCKET, socket.SO_ACCEPTCONN)
                    )
                finally:
                    probe.close()
                if not accepting:
                    return False, f"fd {fd} is not a listening socket"
                self._notifier = QSocketNotifier(
                    fd, QSocketNotifier.Type.Read, self
                )
                self._notifier.activated.connect(self._accept_adopted)
            except OSError as exc:
                return False, f"cannot adopt systemd socket fd {fd}: {exc}"
            self._adopted_fd = fd
            self._adopted = True
            _clear_systemd_listen_env()
            return True, ""
        path = self.path
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            if _socket_is_live(path):
                return False, f"another instance is already listening on {path}"
            try:
                path.unlink()
            except OSError as exc:
                return False, f"cannot remove stale socket {path}: {exc}"
        if not self._server.listen(str(path)):
            return False, self._server.errorString()
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        return True, ""

    def stop(self) -> None:
        for sock in list(self._sockets):
            self._cleanup(sock)
        self._buffers.clear()
        self._responded.clear()
        self._sockets.clear()
        if self._adopted:
            # The socket file belongs to systemd and is removed by the unit;
            # only drop our copy of the descriptor and notifier.
            notifier = self._notifier
            self._notifier = None
            if notifier is not None:
                try:
                    notifier.setEnabled(False)
                    notifier.deleteLater()
                except Exception:
                    pass
            fd = self._adopted_fd
            self._adopted_fd = None
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            self._adopted = False
            return
        try:
            self._server.newConnection.disconnect()
        except Exception:
            pass
        try:
            self._server.close()
        except Exception:
            pass
        path = self.path
        try:
            if path.exists() and stat.S_ISSOCK(path.stat().st_mode):
                path.unlink()
        except OSError:
            pass

    def _register_socket(self, sock: QLocalSocket) -> None:
        self._sockets.add(sock)
        self._buffers[sock] = b""
        sock.readyRead.connect(lambda s=sock: self._on_ready_read(s))
        sock.disconnected.connect(lambda s=sock: self._cleanup(s))

    def _on_new_connection(self) -> None:
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if sock is None:
                continue
            self._register_socket(sock)

    def _accept_adopted(self, *_args) -> None:
        fd = self._adopted_fd
        if fd is None:
            return
        try:
            listener = socket.socket(fileno=os.dup(fd))
        except OSError:
            return
        listener.setblocking(False)
        try:
            while True:
                try:
                    conn, _addr = listener.accept()
                except BlockingIOError:
                    break
                except OSError:
                    break
                sock = QLocalSocket(self)
                if not sock.setSocketDescriptor(
                    conn.detach(), QLocalSocket.LocalSocketState.ConnectedState
                ):
                    conn.close()
                    continue
                self._register_socket(sock)
        finally:
            listener.close()

    def _on_ready_read(self, sock: QLocalSocket) -> None:
        if sock not in self._buffers:
            return
        self._buffers[sock] += bytes(sock.readAll())
        if b"\n" not in self._buffers[sock]:
            return
        line = self._buffers[sock].split(b"\n", 1)[0]
        self._buffers.pop(sock, None)
        try:
            payload = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            self._send(sock, {"ok": False, "error": "invalid JSON request"})
            return
        if not isinstance(payload, dict):
            self._send(sock, {"ok": False, "error": "request must be an object"})
            return
        try:
            self._handler(payload, lambda response, s=sock: self._send(s, response))
        except Exception as exc:  # handler bugs must not kill the daemon
            self._send(sock, {"ok": False, "error": f"handler error: {exc}"})

    def _send(self, sock: QLocalSocket, response: dict) -> None:
        if sock in self._responded:
            return
        if sock not in self._buffers and sock.state() == QLocalSocket.UnconnectedState:
            return
        self._responded.add(sock)
        try:
            sock.write(json.dumps(response).encode("utf-8") + b"\n")
            sock.flush()
            sock.disconnectFromServer()
        except Exception:
            self._cleanup(sock)

    def _cleanup(self, sock: QLocalSocket) -> None:
        self._buffers.pop(sock, None)
        self._responded.discard(sock)
        self._sockets.discard(sock)
        try:
            sock.readyRead.disconnect()
            sock.disconnected.disconnect()
        except Exception:
            pass
        try:
            sock.abort()
        except Exception:
            pass
        sock.deleteLater()


def _clear_systemd_listen_env() -> None:
    for key in ("LISTEN_PID", "LISTEN_FDS", "LISTEN_FDNAMES"):
        os.environ.pop(key, None)


def _systemd_listen_fd() -> int | None:
    """Return fd 3 when systemd handed us a single matching listen socket."""
    try:
        pid = int(os.environ.get("LISTEN_PID", "0"))
        count = int(os.environ.get("LISTEN_FDS", "0"))
    except ValueError:
        return None
    if pid != os.getpid() or count < 1:
        return None
    names = [n for n in os.environ.get("LISTEN_FDNAMES", "").split(":") if n]
    if names:
        for index, name in enumerate(names):
            if "alttabber" in name.lower():
                return 3 + index
        return None
    if count != 1:
        return None
    return 3


def _socket_is_live(path) -> bool:
    import socket

    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.2)
    try:
        probe.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        probe.close()
