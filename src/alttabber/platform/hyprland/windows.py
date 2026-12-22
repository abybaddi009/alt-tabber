"""Hyprland WindowProvider: window enumeration and activation via hyprctl."""

from __future__ import annotations

import hashlib
import os
import subprocess
import sys
import threading
import time
from typing import Callable

from ...backends.base import WindowInfo, WindowProvider
from .backend import (
    HyprlandError,
    dispatch_close,
    dispatch_focus,
    hyprctl_json,
    hyprland_debug,
)

# Bursts of calls (one switcher trigger performs several) share one hyprctl
# round trip; windows rarely open or close inside this window.
_WINDOWS_CACHE_TTL_S = 0.15

_PREVIEW_LONG_EDGE_PX = 480
_PREVIEW_TIMEOUT_S = 2.0
# grim -T crashes occasionally when several toplevel exports race each
# other; serialize captures and retry a crashed export.
_PREVIEW_ATTEMPTS = 3
_PREVIEW_LOCK = threading.Lock()
_grim_missing_toplevel_warned = False
_LOCK_STATE: dict = {"checked_at": 0.0, "locked": False}


def _screen_locked() -> bool:
    """Best-effort screen-lock probe via loginctl, cached for one second."""
    now = time.monotonic()
    if now - _LOCK_STATE["checked_at"] < 1.0:
        return bool(_LOCK_STATE["locked"])
    locked = False
    try:
        session = os.environ.get("XDG_SESSION_ID") or "self"
        proc = subprocess.run(
            ["loginctl", "show-session", session, "-p", "LockedHint", "--value"],
            capture_output=True,
            text=True,
            timeout=0.25,
        )
        if proc.returncode == 0:
            locked = proc.stdout.strip().lower() in ("yes", "true", "1")
    except Exception:
        locked = False
    _LOCK_STATE["checked_at"] = now
    _LOCK_STATE["locked"] = locked
    return locked


class HyprlandWindowProvider(WindowProvider):
    def __init__(
        self,
        name_for_class: Callable[[str], str | None] | None = None,
    ) -> None:
        self._name_for_class = name_for_class
        self._excluded_titles: list[str] = []
        self._cache: list[WindowInfo] | None = None
        self._cache_at = 0.0
        # Last-seen clients keyed by int window id, used by capture_preview
        # (PreviewLoader runs off the GUI thread and passes only the id).
        self._clients: dict[int, dict] = {}
        self._own_pid = os.getpid()
        # Hyprland addresses are 64-bit; Qt signals and QVariant keys in the
        # core are 32-bit ints, so expose a stable synthetic id per process
        # and map it back for dispatchers.
        self._id_by_address: dict[int, int] = {}
        self._address_by_id: dict[int, int] = {}

    def set_excluded_titles(self, titles: list[str]) -> None:
        """Replace the window-title exclusion patterns (case-insensitive)."""
        self._excluded_titles = [t.strip().lower() for t in titles if t.strip()]
        self._cache = None

    def _window_id(self, address: str) -> int:
        raw = int(address, 16)
        wid = self._id_by_address.get(raw)
        if wid is None:
            # Derive the synthetic id from the client address so it stays
            # stable across Alt-Tabber processes: the persisted window MRU
            # and one-shot CLI invocations must agree on which window an id
            # refers to. Keep it in the positive signed 32-bit range for Qt
            # Signal(int); nudge on the (astronomically unlikely) collision.
            digest = hashlib.blake2b(
                f"0x{raw:x}".encode("ascii"), digest_size=4
            ).digest()
            wid = int.from_bytes(digest, "big") & 0x7FFFFFFF
            if wid == 0:
                wid = 1
            while wid in self._address_by_id and self._address_by_id[wid] != raw:
                wid = (wid + 1) & 0x7FFFFFFF
                if wid == 0:
                    wid = 1
            self._id_by_address[raw] = wid
            self._address_by_id[wid] = raw
        return wid

    def _address(self, window_id: int) -> str | None:
        raw = self._address_by_id.get(window_id)
        return None if raw is None else f"0x{raw:x}"

    def _apply_exclusions(self, windows: list[WindowInfo]) -> list[WindowInfo]:
        if not self._excluded_titles:
            return windows
        out = []
        for w in windows:
            title = (w.window_title or "").lower()
            if any(pat in title for pat in self._excluded_titles):
                continue
            out.append(w)
        return out

    # ---- enumeration ----

    def _raw_clients(self) -> list[dict]:
        try:
            data = hyprctl_json("clients")
        except HyprlandError as exc:
            hyprland_debug(f"clients: {exc}")
            return []
        return data if isinstance(data, list) else []

    def list_windows(self) -> list[WindowInfo]:
        """Open windows from every workspace, in hyprctl's stack order.

        Alt-Tabber's own windows (the palette/switcher overlays and the
        settings dialog) are filtered by pid so the switcher never offers to
        switch to itself.
        """
        now = time.monotonic()
        if self._cache is not None and (now - self._cache_at) < _WINDOWS_CACHE_TTL_S:
            return self._cache

        windows: list[WindowInfo] = []
        clients = self._raw_clients()
        seen: set[int] = set()
        for client in clients:
            try:
                if int(client.get("pid", -1)) == self._own_pid:
                    continue
                if not client.get("mapped", True):
                    continue
                address = str(client.get("address") or "")
                if not address:
                    continue
                wid = self._window_id(address)
                if wid in seen:
                    continue
                seen.add(wid)
                klass = str(client.get("class") or client.get("initialClass") or "")
                if not klass:
                    continue
                display = (
                    self._name_for_class(klass) if self._name_for_class else None
                ) or klass
                windows.append(
                    WindowInfo(
                        app_name=display,
                        window_title=str(client.get("title") or ""),
                        window_id=wid,
                        bundle_id=klass,
                        pid=int(client.get("pid") or 0) or None,
                        is_minimized=bool(client.get("hidden", False)),
                    )
                )
            except (TypeError, ValueError):
                continue
        self._clients = {}
        for client in clients:
            address = str(client.get("address") or "")
            if address:
                self._clients[self._window_id(address)] = client
        windows = self._apply_exclusions(windows)
        self._cache = windows
        self._cache_at = now
        return windows

    def list_app_windows(self, bundle_id: str) -> list[WindowInfo]:
        """Windows of one class (case-insensitive match, as Hyprland ids are)."""
        wanted = (bundle_id or "").lower()
        out = []
        for w in self.list_windows():
            if (w.bundle_id or "").lower() == wanted:
                out.append(w)
        return out

    # ---- focus ----

    def _active_client(self) -> dict:
        try:
            data = hyprctl_json("activewindow")
        except HyprlandError:
            return {}
        return data if isinstance(data, dict) else {}

    def frontmost_bundle_id(self) -> str | None:
        client = self._active_client()
        klass = client.get("class") or client.get("initialClass")
        return str(klass) if klass else None

    def frontmost_window_id(self) -> int | None:
        client = self._active_client()
        address = str(client.get("address") or "")
        return self._window_id(address) if address else None

    def frontmost_window_center(self) -> tuple[float, float] | None:
        """Center of the focused window, in global layout coordinates.

        Hyprland reports client geometry in the same layout coordinate space
        Qt maps ``QScreen`` geometries onto, so this feeds ``screenAt()``
        directly.
        """
        client = self._active_client()
        try:
            at = client.get("at")
            size = client.get("size")
            if not at or not size:
                return None
            return (float(at[0]) + float(size[0]) / 2.0,
                    float(at[1]) + float(size[1]) / 2.0)
        except (TypeError, ValueError, IndexError):
            return None

    # ---- activation ----

    def activate_window(self, window_id: int) -> bool:
        address = self._address(window_id)
        if address is None:
            return False
        ok = dispatch_focus(f"address:{address}")
        if not ok:
            hyprland_debug(f"focuswindow {address} failed")
        return ok

    def activate_app(self, bundle_id: str) -> bool:
        """Focus the most-recent window of ``bundle_id`` (a Hyprland class)."""
        wanted = (bundle_id or "").lower()
        matches = [
            w
            for w in self.list_windows()
            if (w.bundle_id or "").lower() == wanted
        ]
        if not matches:
            hyprland_debug(f"activate_app {bundle_id!r}: no window")
            return False
        # hyprctl's client order is stack order; the first match is the
        # most recently used window of that class.
        return self.activate_window(matches[0].window_id)

    def close_window(self, window_id: int) -> bool:
        address = self._address(window_id)
        if address is None:
            return False
        return dispatch_close(f"address:{address}")

    # ---- previews ----

    def previews_permitted(self) -> bool:
        """Do not capture while the session screen is locked."""
        return not _screen_locked()

    def capture_preview(self, window_id: int) -> bytes | None:
        """Capture this window's own surface and encode a thumbnail PNG.

        Uses grim's foreign-toplevel capture (``-T <stableId>``), so the
        result is the window's buffer even when it is occluded, on another
        workspace, or on a hidden special (scratchpad) workspace. A region
        grab cannot do that: it would return whatever happens to be on the
        output at the window's coordinates.
        """
        client = self._clients.get(window_id)
        if client is None:
            # Populate the cache on first use (e.g. a preview request that
            # raced a fresh trigger's enumeration).
            self._cache = None
            self.list_windows()
            client = self._clients.get(window_id)
        if client is None:
            return None
        stable_id = str(client.get("stableId") or "").strip()
        if not stable_id:
            return None

        data: bytes | None = None
        with _PREVIEW_LOCK:
            for _attempt in range(_PREVIEW_ATTEMPTS):
                try:
                    proc = subprocess.run(
                        ["grim", "-T", stable_id, "-t", "png", "-"],
                        capture_output=True,
                        timeout=_PREVIEW_TIMEOUT_S,
                    )
                except (OSError, subprocess.TimeoutExpired):
                    break
                if proc.returncode == 0 and proc.stdout:
                    data = proc.stdout
                    break
                _warn_if_grim_lacks_toplevel(proc.stderr)
                time.sleep(0.03)
        if data is None:
            return None
        return _encode_thumbnail(data)


def _warn_if_grim_lacks_toplevel(stderr: bytes) -> None:
    """One clear warning when grim predates ``-T`` (previews stay disabled)."""
    global _grim_missing_toplevel_warned
    if _grim_missing_toplevel_warned:
        return
    text = stderr.decode("utf-8", "ignore").lower()
    if "invalid option" not in text and "unknown option" not in text:
        return
    _grim_missing_toplevel_warned = True
    print(
        "alttabber: grim lacks per-window (-T) capture; window previews "
        "are disabled. Install a grim build with foreign-toplevel capture.",
        file=sys.stderr,
        flush=True,
    )


def _encode_thumbnail(data: bytes) -> bytes | None:
    from PySide6.QtCore import QBuffer, Qt
    from PySide6.QtGui import QImage

    image = QImage()
    if not image.loadFromData(data):
        return None
    longest = max(image.width(), image.height())
    if longest > _PREVIEW_LONG_EDGE_PX:
        image = image.scaled(
            _PREVIEW_LONG_EDGE_PX,
            _PREVIEW_LONG_EDGE_PX,
            Qt.KeepAspectRatio,
            Qt.SmoothTransformation,
        )
    buffer = QBuffer()
    buffer.open(QBuffer.WriteOnly)
    if not image.save(buffer, "PNG"):
        return None
    result = bytes(buffer.data())
    buffer.close()
    return result
