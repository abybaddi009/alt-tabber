"""Shared preview cache, background capture, concurrency, and freshness."""

from __future__ import annotations

import logging
import threading
import time
from types import SimpleNamespace

from PySide6.QtGui import QColor, QImage, QPixmap

from alttabber.backends.base import AppInfo, AppProvider, WindowInfo, WindowProvider
from alttabber.core.config import Config
from alttabber.core.mru import MRUTracker, WindowMRUTracker
from alttabber.core.palette import PaletteWindow
from alttabber.core.previews import PreviewCache, PreviewLoader, PreviewService
from alttabber.core.switcher import SwitcherController


def _qimage(color: str) -> QImage:
    image = QImage(8, 8, QImage.Format_RGB32)
    image.fill(QColor(color))
    return image


def _pixmap(color: str, size: tuple[int, int] = (10, 10)) -> QPixmap:
    image = QImage(size[0], size[1], QImage.Format_RGB32)
    image.fill(QColor(color))
    return QPixmap.fromImage(image)


def _color_of(pixmap: QPixmap | None) -> int | None:
    if pixmap is None or pixmap.isNull():
        return None
    return pixmap.toImage().pixelColor(0, 0).rgb()


def _pump_until(qapp, cond, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    qapp.processEvents()
    return cond()


def _wait_event(qapp, event: threading.Event, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        qapp.processEvents()
        if event.is_set():
            return True
        time.sleep(0.005)
    return event.is_set()


class _Provider(WindowProvider):
    def __init__(
        self,
        windows: list[WindowInfo] | None = None,
        result=None,
        delay: float = 0.0,
    ) -> None:
        self.windows = list(windows or [])
        self.result = result
        self.delay = delay
        self.calls: list[int] = []
        self.list_calls = 0
        self.active = 0
        self.max_active = 0
        self._lock = threading.Lock()

    def list_windows(self) -> list[WindowInfo]:
        with self._lock:
            self.list_calls += 1
        return list(self.windows)

    def activate_window(self, window_id: int) -> bool:
        return True

    def activate_app(self, bundle_id: str) -> bool:
        return True

    def capture_preview(self, window_id: int):
        with self._lock:
            self.calls.append(window_id)
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                time.sleep(self.delay)
            result = self.result
            return result(window_id) if callable(result) else result
        finally:
            with self._lock:
                self.active -= 1


class _Apps(AppProvider):
    def list_apps(self) -> list[AppInfo]:
        return []

    def launch(self, bundle_path: str) -> bool:
        return True

    def icon_for_bundle_id(self, bundle_id: str) -> str | None:
        return None


def _windows(n: int = 4) -> list[WindowInfo]:
    return [
        WindowInfo(
            app_name=f"App{i}",
            window_title=f"Win{i}",
            window_id=i,
            bundle_id=f"b{i}",
        )
        for i in range(1, n + 1)
    ]


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def test_cache_enforces_memory_limit_and_lru_order(qapp):
    cache = PreviewCache(max_bytes=800)  # room for exactly two 10x10 pixmaps
    p1, p2, p3, p4 = (
        _pixmap("red"),
        _pixmap("green"),
        _pixmap("blue"),
        _pixmap("yellow"),
    )
    assert cache.put(1, p1)
    assert cache.put(2, p2)
    assert cache.put(3, p3)
    assert cache.memory_bytes <= cache.max_bytes
    assert set(cache.snapshot()) == {2, 3}, "oldest entry not evicted"

    cache.get(2)  # touch: 3 is now least recently used
    assert cache.put(4, p4)
    assert set(cache.snapshot()) == {2, 4}
    assert cache.get(2) is p2

    oversized = _pixmap("white", (100, 100))
    assert not cache.put(2, oversized)
    assert cache.get(2) is p2, "oversized image must not evict the old one"
    assert cache.memory_bytes <= cache.max_bytes


def test_cache_retain_drops_closed_windows(qapp):
    cache = PreviewCache()
    cache.put(1, _pixmap("red"))
    cache.put(2, _pixmap("blue"))
    removed = cache.retain([2])
    assert removed == [1]
    assert 1 not in cache
    assert 2 in cache


# ---------------------------------------------------------------------------
# Failure handling, removal, throttling, outdated results
# ---------------------------------------------------------------------------


def test_failed_capture_keeps_old_image(qapp):
    service = PreviewService()
    old = _pixmap("red")
    service.cache.put(1, old)
    provider = _Provider(result=None)
    failed: list[int] = []
    service.capture_failed.connect(failed.append)

    assert service.request_foreground(provider, [1])
    assert _pump_until(qapp, lambda: 1 in failed)
    assert service.cache.get(1) is old


def test_sync_windows_drops_closed_from_shared_cache(qapp):
    service = PreviewService()
    service.cache.put(1, _pixmap("red"))
    service.cache.put(2, _pixmap("blue"))
    service.sync_windows([2])
    assert service.cache.get(1) is None
    assert service.cache.get(2) is not None


def test_focus_background_capture_is_throttled_per_window(qapp):
    clock = [100.0]
    service = PreviewService(clock=lambda: clock[0], background_interval=0.8)
    provider = _Provider(result=_qimage("red"))

    assert service.request_background(provider, 1)
    assert not service.request_background(provider, 1), "not throttled"
    assert service.request_background(provider, 2), "other window throttled"

    clock[0] += 0.79
    assert not service.request_background(provider, 1)
    clock[0] += 0.01
    assert service.request_background(provider, 1)
    assert _pump_until(
        qapp,
        lambda: service.cache.get(1) is not None
        and service.cache.get(2) is not None,
    )


def test_disabled_or_unpermitted_previews_do_nothing(qapp):
    provider = _Provider(result=_qimage("red"))
    disabled = PreviewService(enabled=lambda: False)
    assert not disabled.request_foreground(provider, [1])
    assert not disabled.request_background(provider, 1)
    disabled.capture_at_launch(provider)
    time.sleep(0.03)
    assert provider.calls == []
    assert provider.list_calls == 0

    permitted = {"ok": False}
    service = PreviewService(permitted=lambda: permitted["ok"])
    assert not service.request_foreground(provider, [1])
    assert not service.request_background(provider, 1)


def test_outdated_capture_result_is_ignored(qapp):
    old_image = _qimage("red")
    new_image = _qimage("blue")

    class _RaceProvider(_Provider):
        def __init__(self) -> None:
            super().__init__()
            self.first_started = threading.Event()
            self.release_first = threading.Event()

        def capture_preview(self, window_id: int):
            with self._lock:
                self.calls.append(window_id)
                call = len(self.calls)
            if call == 1:
                self.first_started.set()
                self.release_first.wait(2.0)
                return old_image
            return new_image

    provider = _RaceProvider()
    service = PreviewService()
    assert service.request_foreground(provider, [1])
    assert _wait_event(qapp, provider.first_started)
    # A newer request for the same window supersedes the in-flight one.
    assert service.request_foreground(provider, [1])
    assert _pump_until(
        qapp,
        lambda: _color_of(service.cache.get(1)) == QColor("blue").rgb(),
    )
    provider.release_first.set()
    time.sleep(0.05)
    qapp.processEvents()
    assert _color_of(service.cache.get(1)) == QColor("blue").rgb()


# ---------------------------------------------------------------------------
# Loader concurrency and stuck-capture limit
# ---------------------------------------------------------------------------


def test_loader_runs_at_most_two_captures_at_once(qapp):
    provider = _Provider(result=_qimage("red"), delay=0.15)
    loader = PreviewLoader(max_workers=2, capture_timeout=1.0)
    got: list[int] = []
    loader.preview_ready.connect(lambda gen, wid, image: got.append(wid))

    loader.enqueue(provider, [1, 2, 3, 4])
    assert _pump_until(qapp, lambda: len(got) == 4, timeout=3.0)
    assert set(got) == {1, 2, 3, 4}
    assert provider.max_active == 2
    assert loader.max_workers == 2


def test_loader_limits_stuck_captures(qapp):
    started = threading.Event()
    release = threading.Event()

    class _StuckProvider(_Provider):
        def capture_preview(self, window_id: int):
            with self._lock:
                self.calls.append(window_id)
            started.set()
            release.wait(2.0)
            return None

    provider = _StuckProvider()
    loader = PreviewLoader(
        max_workers=1, capture_timeout=0.05, max_stuck=1
    )
    got: list[int] = []
    loader.preview_ready.connect(lambda gen, wid, image: got.append(wid))

    try:
        loader.enqueue(provider, [1, 2])
        assert _wait_event(qapp, started)
        assert _pump_until(qapp, lambda: len(got) == 2, timeout=2.0)
        assert provider.calls == [1], "stuck capture limit did not stop new work"
    finally:
        release.set()


# ---------------------------------------------------------------------------
# Views: shared cache, first-frame cache, in-place refresh
# ---------------------------------------------------------------------------


def test_palette_and_switcher_share_cached_thumbnail(qapp):
    service = PreviewService()
    cached = _pixmap("red")
    service.cache.put(7, cached)
    provider = _Provider(
        windows=[WindowInfo("App", "Win", 7, bundle_id="b")],
        result=_qimage("blue"),
    )

    palette = PaletteWindow(Config(), preview_service=service)
    try:
        palette.set_providers(provider, _Apps())
        palette._mode = "all"
        palette._refresh("")
        assert palette._overview._previews.get(7) is cached

        config = SimpleNamespace(
            ui_size="medium",
            screen_preference="active",
            switcher=SimpleNamespace(
                show_previews=True, theme="window_previews", expand_windows=True
            ),
        )
        switcher = SwitcherController(
            provider,
            _Apps(),
            MRUTracker(),
            mode="apps",
            config=config,
            window_mru=WindowMRUTracker(),
            preview_service=service,
        )
        try:
            switcher.on_trigger()
            assert switcher._preview_cache is palette._preview_cache
            assert switcher.overlay._tile_previews.get(7) is cached
        finally:
            switcher.on_cancel()
    finally:
        palette.deleteLater()


def test_switcher_reopen_paints_cache_then_refreshes_in_place(qapp):
    provider = _Provider(windows=_windows(4), result=_qimage("red"))
    service = PreviewService()
    config = SimpleNamespace(
        ui_size="medium",
        screen_preference="active",
        switcher=SimpleNamespace(
            show_previews=True, theme="window_previews", expand_windows=True
        ),
    )
    ctl = SwitcherController(
        provider,
        _Apps(),
        MRUTracker(),
        mode="apps",
        config=config,
        window_mru=WindowMRUTracker(),
        preview_service=service,
    )
    ids = [1, 2, 3, 4]
    try:
        ctl.on_trigger()
        assert _pump_until(
            qapp, lambda: all(service.cache.get(i) is not None for i in ids)
        )
        assert _pump_until(
            qapp, lambda: all(i in ctl.overlay._tile_previews for i in ids)
        )
        old_preview = service.cache.get(1)
        ctl.on_cancel()

        provider.delay = 0.2
        provider.result = _qimage("blue")
        t0 = time.monotonic()
        ctl.on_trigger()
        assert time.monotonic() - t0 < 0.15, "reopen waited for captures"
        qapp.processEvents()

        assert ctl.overlay._tile_previews.get(1) is old_preview
        selected_index = ctl.overlay._index
        tiles_before = [
            ctl.overlay._container.tile(i)
            for i in range(ctl.overlay._container.count())
        ]
        geometry_before = ctl.overlay.geometry()

        assert _pump_until(
            qapp,
            lambda: all(
                _color_of(service.cache.get(i)) == QColor("blue").rgb()
                for i in ids
            ),
            timeout=3.0,
        )
        assert _pump_until(
            qapp,
            lambda: all(
                ctl.overlay._tile_previews.get(i) is service.cache.get(i)
                for i in ids
            ),
        )
        tiles_after = [
            ctl.overlay._container.tile(i)
            for i in range(ctl.overlay._container.count())
        ]
        assert tiles_after == tiles_before, "refresh rebuilt tiles (flicker)"
        assert ctl.overlay.geometry() == geometry_before
        assert ctl.overlay._index == selected_index
    finally:
        ctl.on_cancel()


def test_debug_timing_logs_have_no_window_titles(qapp, caplog):
    caplog.set_level(logging.DEBUG)
    provider = _Provider(
        windows=[
            WindowInfo("App", "SECRET WINDOW TITLE", 5, bundle_id="b")
        ],
        result=_qimage("red"),
    )
    service = PreviewService()
    assert service.request_foreground(provider, [5])
    assert _pump_until(qapp, lambda: service.cache.get(5) is not None)

    text = "\n".join(record.getMessage() for record in caplog.records)
    assert "first_thumbnail_ms" in text
    assert "all_thumbnails_ms" in text
    assert "duration_ms" in text
    assert "SECRET" not in text
