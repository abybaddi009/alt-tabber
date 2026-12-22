"""Background window-preview capture shared by the palette and switcher.

The preview pipeline has three parts:

* :class:`PreviewCache` stores decoded thumbnails in memory on the GUI
  thread.  It is shared by every view, bounded by a byte budget, and drops
  closed windows on demand.  Nothing is ever written to disk.
* :class:`PreviewLoader` runs captures off the GUI thread with a bounded
  number of workers (two: selected / most-recent windows first).  Every
  capture has a timeout, stuck capture threads are bounded, and per-window
  versions make stale results harmless.
* :class:`PreviewService` ties the two together: it de-duplicates work,
  throttles background captures (focus changes), logs timings without
  window titles, and exposes both foreground (view refresh) and background
  requests.  Backends may return either encoded image bytes (Hyprland) or
  a ready ``QImage`` (macOS ScreenCaptureKit, skipping the PNG round trip).
"""

from __future__ import annotations

import heapq
import logging
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable, Iterable

from PySide6.QtCore import QObject, Signal
from PySide6.QtGui import QImage, QPixmap

from ..backends.base import WindowProvider

logger = logging.getLogger(__name__)

# Default in-memory preview budget (thumbnails are ~0.5 MB each at 480 px).
DEFAULT_CACHE_BYTES = 64 * 1024 * 1024
# Minimum interval between focus-triggered captures of the same window.
FOCUS_CAPTURE_INTERVAL_S = 0.8


# ---------------------------------------------------------------------------
# In-memory cache (GUI thread only)
# ---------------------------------------------------------------------------


class PreviewCache(QObject):
    """LRU in-memory cache of window thumbnails, keyed by window id.

    ``QPixmap`` may only be created or used on the GUI thread, so this
    object is deliberately GUI-thread-only.  Views read it synchronously on
    open (so cached thumbnails are present in the very first frame) and
    connect to :attr:`changed` for in-place refreshes.
    """

    changed = Signal(int)  # window_id whose cached pixmap was updated

    def __init__(
        self, max_bytes: int = DEFAULT_CACHE_BYTES, parent: QObject | None = None
    ) -> None:
        super().__init__(parent)
        self._max_bytes = max(1, int(max_bytes))
        self._items: OrderedDict[int, QPixmap] = OrderedDict()
        self._cost: dict[int, int] = {}
        self._total_bytes = 0

    @staticmethod
    def _pixmap_cost(pixmap: QPixmap) -> int:
        # Conservative 32-bit RGBA estimate; device pixel ratio does not
        # change the backing store size (width/height already include it).
        return max(1, pixmap.width() * pixmap.height() * 4)

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def memory_bytes(self) -> int:
        return self._total_bytes

    def __len__(self) -> int:
        return len(self._items)

    def __contains__(self, window_id: int) -> bool:
        return window_id in self._items

    def get(self, window_id: int) -> QPixmap | None:
        pixmap = self._items.get(window_id)
        if pixmap is not None:
            self._items.move_to_end(window_id)
        return pixmap

    def put(self, window_id: int, pixmap: QPixmap | None) -> bool:
        if pixmap is None or pixmap.isNull():
            return False
        cost = self._pixmap_cost(pixmap)
        # An image larger than the whole budget cannot be cached without
        # immediately exceeding the limit; keep any older image untouched.
        if cost > self._max_bytes:
            return False
        if window_id in self._items:
            self._total_bytes -= self._cost.pop(window_id)
            del self._items[window_id]
        self._items[window_id] = pixmap
        self._cost[window_id] = cost
        self._total_bytes += cost
        while self._total_bytes > self._max_bytes and self._items:
            old_id, _ = self._items.popitem(last=False)
            self._total_bytes -= self._cost.pop(old_id, 0)
        if window_id not in self._items:
            return False
        self.changed.emit(window_id)
        return True

    def discard(self, window_id: int) -> bool:
        pixmap = self._items.pop(window_id, None)
        if pixmap is None:
            return False
        self._total_bytes -= self._cost.pop(window_id, 0)
        return True

    def retain(self, live_window_ids: Iterable[int]) -> list[int]:
        """Drop cached thumbnails for windows that no longer exist."""
        live = set(live_window_ids)
        removed = [wid for wid in self._items if wid not in live]
        for wid in removed:
            self.discard(wid)
        return removed

    def clear(self) -> None:
        self._items.clear()
        self._cost.clear()
        self._total_bytes = 0

    def snapshot(self) -> dict[int, QPixmap]:
        """Return a shallow mapping copy for widgets that take a dict."""
        return dict(self._items)


# ---------------------------------------------------------------------------
# Concurrent capture loader
# ---------------------------------------------------------------------------


def _decode_preview(raw: object) -> QImage | None:
    """Normalise a backend result (``QImage`` or encoded bytes) to a QImage.

    Runs on the capture worker thread; ``QImage`` is safe there (unlike
    ``QPixmap``).  This is where Hyprland's PNG bytes (and any legacy
    byte-returning provider) are decoded so the GUI thread does no image
    decoding at all.
    """
    if raw is None:
        return None
    if isinstance(raw, QImage):
        return None if raw.isNull() else raw
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = bytes(raw)
        if not data:
            return None
        image = QImage()
        if not image.loadFromData(data) or image.isNull():
            return None
        return image
    # A QPixmap from a provider would be GUI-thread-only; ignore it rather
    # than touching it here.
    return None


class PreviewLoader(QObject):
    """Captures window previews off the GUI thread with bounded parallelism.

    ``start`` is the cancellable one-session API (used by tests and simple
    callers): each call supersedes the previous generation.  ``enqueue``
    adds work without cancelling other work and supersedes only older tasks
    for the same window; results are emitted as ``(generation, window_id,
    QImage | None)``.  Outdated generations or per-window versions are
    dropped before emission.
    """

    preview_ready = Signal(int, int, object)

    def __init__(
        self,
        max_workers: int = 2,
        capture_timeout: float = 5.0,
        max_stuck: int | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._max_workers = max(1, int(max_workers))
        self._capture_timeout = float(capture_timeout)
        self._max_stuck = (
            self._max_workers if max_stuck is None else max(0, int(max_stuck))
        )
        self._cond = threading.Condition()
        self._heap: list[tuple[int, int, int, WindowProvider, int, int]] = []
        self._seq = 0
        self._generation = 0
        self._versions: dict[int, int] = {}
        self._workers_started = 0
        self._stuck = 0

    @property
    def generation(self) -> int:
        return self._generation

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def _submit_locked(
        self, provider: WindowProvider, window_id: int, generation: int, priority: int
    ) -> None:
        self._seq += 1
        version = self._versions.get(window_id, 0) + 1
        self._versions[window_id] = version
        # A newer request for a still-queued window replaces the queued one;
        # an already-running older capture will be discarded on completion.
        if self._heap:
            self._heap = [t for t in self._heap if t[2] != window_id]
            heapq.heapify(self._heap)
        heapq.heappush(
            self._heap,
            (priority, self._seq, window_id, provider, version, generation),
        )

    def _ensure_workers_locked(self) -> None:
        while self._workers_started < self._max_workers:
            self._workers_started += 1
            threading.Thread(
                target=self._worker_loop,
                name="alttabber-preview",
                daemon=True,
            ).start()

    def start(self, provider: WindowProvider, window_ids: list[int]) -> int:
        with self._cond:
            self._generation += 1
            gen = self._generation
            self._heap.clear()
            for wid in window_ids:
                self._submit_locked(provider, int(wid), gen, priority=0)
            if window_ids:
                self._ensure_workers_locked()
            self._cond.notify_all()
        return gen

    def enqueue(
        self,
        provider: WindowProvider,
        window_ids: Iterable[int],
        *,
        priority: int = 0,
    ) -> int:
        """Queue captures without cancelling other queued/in-flight work.

        Lower ``priority`` values run first; FIFO within a priority.  A
        newer request for the same window supersedes older queued/running
        captures for it.
        """
        ids = [int(wid) for wid in window_ids]
        with self._cond:
            gen = self._generation
            for wid in ids:
                self._submit_locked(provider, wid, gen, priority)
            if ids:
                self._ensure_workers_locked()
            self._cond.notify_all()
        return gen

    def cancel(self) -> None:
        with self._cond:
            self._generation += 1
            self._heap.clear()
            self._cond.notify_all()

    def invalidate(self, window_id: int) -> None:
        """Discard queued and in-flight results for one window."""
        with self._cond:
            self._versions[window_id] = self._versions.get(window_id, 0) + 1
            if self._heap:
                self._heap = [t for t in self._heap if t[2] != window_id]
                heapq.heapify(self._heap)
            self._cond.notify_all()

    def _task_valid_locked(
        self, task: tuple[int, int, int, WindowProvider, int, int]
    ) -> bool:
        _, _, window_id, _, version, generation = task
        return (
            generation == self._generation
            and self._versions.get(window_id) == version
        )

    def _next_valid_locked(self):
        while self._heap:
            task = heapq.heappop(self._heap)
            if self._task_valid_locked(task):
                return task
        return None

    def _worker_loop(self) -> None:
        while True:
            with self._cond:
                task = None
                while task is None:
                    task = self._next_valid_locked()
                    if task is None:
                        self._cond.wait()
            self._run_task(task)

    def _run_task(self, task) -> None:
        _, _, window_id, provider, _, generation = task
        with self._cond:
            if not self._task_valid_locked(task):
                return
            skip = self._stuck >= self._max_stuck
        if skip:
            # Too many abandoned capture threads: skip rather than pile
            # up unbounded workers behind a hung capture backend.
            self.preview_ready.emit(generation, window_id, None)
            return
        started = time.monotonic()
        state: dict = {"done": False, "timed_out": False, "result": None}
        done = threading.Event()

        def capture() -> None:
            try:
                raw = provider.capture_preview(window_id)
                result = _decode_preview(raw)
            except Exception:
                result = None
            with self._cond:
                state["result"] = result
                state["done"] = True
                if state["timed_out"]:
                    self._stuck = max(0, self._stuck - 1)
                    self._cond.notify_all()
            done.set()

        threading.Thread(
            target=capture,
            name=f"alttabber-capture-{window_id}",
            daemon=True,
        ).start()
        finished = done.wait(self._capture_timeout)
        if not finished:
            with self._cond:
                if state["done"]:
                    finished = True
                else:
                    state["timed_out"] = True
                    self._stuck += 1
                    self._cond.notify_all()
        elapsed_ms = (time.monotonic() - started) * 1000.0
        result = state["result"] if finished else None
        logger.debug(
            "preview capture window_id=%d duration_ms=%.1f ok=%s",
            window_id,
            elapsed_ms,
            result is not None,
        )
        with self._cond:
            valid = self._task_valid_locked(task)
        if valid:
            self.preview_ready.emit(generation, window_id, result)


# ---------------------------------------------------------------------------
# Shared service: cache + loader + throttling + background capture
# ---------------------------------------------------------------------------


@dataclass
class _Batch:
    started_at: float
    total: int
    pending: set[int] = field(default_factory=set)
    captured: int = 0
    first_logged: bool = False


class PreviewService(QObject):
    """Shared preview cache/scheduler used by the palette and switchers.

    Foreground requests refresh what a view is about to show; background
    requests are throttled per window and only run when previews are
    enabled and the platform permits capture (no permission prompt is ever
    triggered).
    """

    capture_failed = Signal(int)
    _launch_ids_ready = Signal(object, object)

    def __init__(
        self,
        *,
        enabled: Callable[[], bool] | None = None,
        permitted: Callable[[], bool] | None = None,
        cache: PreviewCache | None = None,
        loader: PreviewLoader | None = None,
        clock: Callable[[], float] = time.monotonic,
        background_interval: float = FOCUS_CAPTURE_INTERVAL_S,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.cache = cache or PreviewCache(parent=self)
        self._enabled = enabled or (lambda: True)
        self._permitted = permitted or (lambda: True)
        self._clock = clock
        self._background_interval = float(background_interval)
        self._loader = loader or PreviewLoader(parent=self)
        self._loader.preview_ready.connect(self._on_preview_ready)
        self._launch_ids_ready.connect(self._on_launch_ids_ready)
        self._last_request_at: dict[int, float] = {}
        self._batch: _Batch | None = None

    # ---- policy ----

    def is_allowed(self) -> bool:
        try:
            if not self._enabled():
                return False
            return bool(self._permitted())
        except Exception:
            return False

    # ---- foreground / background requests ----

    def request_foreground(
        self,
        provider: WindowProvider,
        window_ids: Iterable[int],
        *,
        selected_id: int | None = None,
    ) -> bool:
        """Refresh previews for a view open, selected / most recent first."""
        if not self.is_allowed():
            return False
        ids: list[int] = []
        seen: set[int] = set()

        def add(wid) -> None:
            if wid is None:
                return
            try:
                value = int(wid)
            except (TypeError, ValueError):
                return
            if value <= 0 or value in seen:
                return
            seen.add(value)
            ids.append(value)

        add(selected_id)
        for wid in window_ids:
            add(wid)
        if not ids:
            return False
        now = self._clock()
        for wid in ids:
            self._last_request_at[wid] = now
        self._batch = _Batch(started_at=now, total=len(ids), pending=set(ids))
        self._loader.enqueue(provider, ids, priority=0)
        return True

    def request_background(self, provider: WindowProvider, window_id: int) -> bool:
        """Capture one window after a focus change, throttled per window."""
        try:
            wid = int(window_id)
        except (TypeError, ValueError):
            return False
        if wid <= 0 or not self.is_allowed():
            return False
        now = self._clock()
        last = self._last_request_at.get(wid)
        if last is not None and (now - last) < self._background_interval:
            return False
        self._last_request_at[wid] = now
        self._loader.enqueue(provider, [wid], priority=2)
        return True

    def capture_at_launch(
        self,
        provider: WindowProvider,
        *,
        order: Callable[[list[int]], list[int]] | None = None,
    ) -> None:
        """Warm the cache for all open windows in the background at launch."""
        if not self.is_allowed():
            return

        def worker() -> None:
            if not self.is_allowed():
                return
            try:
                windows = provider.list_windows()
            except Exception:
                return
            ids = [
                int(w.window_id)
                for w in windows
                if not w.is_minimized and w.window_id > 0
            ]
            if order is not None:
                try:
                    ids = [int(x) for x in order(ids)]
                except Exception:
                    pass
            if ids:
                self._launch_ids_ready.emit(provider, ids)

        threading.Thread(
            target=worker, name="alttabber-preview-launch", daemon=True
        ).start()

    def _on_launch_ids_ready(self, provider, ids: list[int]) -> None:
        if not self.is_allowed():
            return
        now = self._clock()
        for wid in ids:
            self._last_request_at[wid] = now
        self._loader.enqueue(provider, ids, priority=2)

    # ---- cache maintenance ----

    def sync_windows(self, window_ids: Iterable[int]) -> list[int]:
        """Drop cached previews for windows no longer in the live set."""
        live = {int(wid) for wid in window_ids}
        removed = self.cache.retain(live)
        for wid in removed:
            self._loader.invalidate(wid)
            self._last_request_at.pop(wid, None)
        return removed

    def discard_window(self, window_id: int) -> None:
        wid = int(window_id)
        self.cache.discard(wid)
        self._loader.invalidate(wid)
        self._last_request_at.pop(wid, None)

    def cancel(self) -> None:
        self._loader.cancel()

    # ---- results ----

    def _on_preview_ready(self, gen: int, window_id: int, image) -> None:
        # Loader state is inspected on the GUI thread; the signal is queued
        # from the capture worker.  ``image`` is a QImage or None.
        pixmap = None
        if isinstance(image, QImage) and not image.isNull():
            pixmap = QPixmap.fromImage(image)
        if pixmap is not None and not pixmap.isNull():
            self.cache.put(window_id, pixmap)
            self._settle_batch(window_id, captured=True)
            return
        self._settle_batch(window_id, captured=False)
        self.capture_failed.emit(window_id)

    def _settle_batch(self, window_id: int, *, captured: bool) -> None:
        batch = self._batch
        if batch is None or window_id not in batch.pending:
            return
        batch.pending.discard(window_id)
        if captured:
            batch.captured += 1
        now = self._clock()
        if captured and not batch.first_logged:
            batch.first_logged = True
            logger.debug(
                "preview first_thumbnail_ms=%.1f windows=%d",
                (now - batch.started_at) * 1000.0,
                batch.total,
            )
        if not batch.pending:
            logger.debug(
                "preview all_thumbnails_ms=%.1f captured=%d/%d",
                (now - batch.started_at) * 1000.0,
                batch.captured,
                batch.total,
            )
