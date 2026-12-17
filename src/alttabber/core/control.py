"""Synchronous client for the resident app's request/response socket.

Protocol: one JSON object per connection, newline-terminated in both
directions. Requests are handled by :class:`alttabber.core.control_server.
ControlServer` inside the resident app. ``request`` returns ``None`` only
when no daemon is listening; once the request has been sent, failures return
an ``{"ok": False, "error": ...}`` response so callers never fall back to a
one-shot overlay while a daemon may already be showing one.
"""

from __future__ import annotations

import json
import socket

from .paths import control_socket_path

__all__ = ["control_socket_path", "request"]


def request(
    payload: dict,
    *,
    connect_timeout: float = 0.25,
    wait_timeout: float | None = 5.0,
) -> dict | None:
    """Send one request to a running daemon; None means nothing is listening."""
    path = control_socket_path()
    if not path.exists():
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(connect_timeout)
    try:
        sock.connect(str(path))
    except OSError:
        sock.close()
        return None
    try:
        sock.settimeout(wait_timeout)
        sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        try:
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        data = b""
        while b"\n" not in data:
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
        line = data.split(b"\n", 1)[0]
        if not line:
            return {"ok": False, "error": "daemon closed the connection"}
        try:
            response = json.loads(line.decode("utf-8", "replace"))
        except ValueError:
            return {"ok": False, "error": "daemon returned invalid JSON"}
        if not isinstance(response, dict):
            return {"ok": False, "error": "daemon returned a non-object"}
        return response
    except (OSError, TimeoutError):
        return {"ok": False, "error": "daemon connection lost"}
    finally:
        sock.close()
