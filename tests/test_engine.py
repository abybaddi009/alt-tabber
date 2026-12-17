"""Headless engine tests: mode listings, records, activation."""

from __future__ import annotations

from alttabber.backends.base import AppInfo, WindowInfo
from alttabber.core.engine import (
    Candidate,
    activate,
    candidate_from_result,
    list_candidates,
    record_from_result,
)
from alttabber.core.matcher import Result


class FakeWindows:
    def __init__(self, windows: list[WindowInfo], frontmost: int | None = None) -> None:
        self.windows = windows
        self.frontmost = frontmost
        self.activated: list[int] = []
        self.activated_apps: list[str] = []

    def list_windows(self):
        return list(self.windows)

    def frontmost_window_id(self):
        return self.frontmost

    def activate_window(self, window_id: int) -> bool:
        self.activated.append(window_id)
        return True

    def activate_app(self, bundle_id: str) -> bool:
        self.activated_apps.append(bundle_id)
        return True


class FakeApps:
    def __init__(self, apps: list[AppInfo]) -> None:
        self.apps = apps
        self.launched: list[str] = []

    def list_apps(self):
        return list(self.apps)

    def launch(self, bundle_path: str) -> bool:
        self.launched.append(bundle_path)
        return True


class FakeMRU:
    def __init__(self, order: list, touching: list | None = None) -> None:
        self._order = order
        self.touched = touching if touching is not None else []

    def order(self, keys):
        known = [k for k in self._order if k in keys]
        return known + [k for k in keys if k not in known]

    def touch(self, key):
        self.touched.append(key)


def _windows():
    return [
        WindowInfo(app_name="Firefox", window_title="Docs", window_id=10, bundle_id="firefox"),
        WindowInfo(app_name="Terminal", window_title="Shell", window_id=20, bundle_id="term"),
        WindowInfo(
            app_name="Firefox",
            window_title="Mail",
            window_id=30,
            bundle_id="firefox",
            is_minimized=True,
        ),
    ]


def test_windows_listing_orders_frontmost_then_mru_and_filters():
    wp = FakeWindows(_windows(), frontmost=20)
    wmru = FakeMRU([30, 10, 20])
    # frontmost wins over the persisted MRU list; then MRU order applies.
    results = list_candidates("windows", "", wp, FakeApps([]), wmru=wmru)
    assert [c.window_id for c in results] == [20, 30, 10]

    filtered = list_candidates("windows", "mail", wp, FakeApps([]), wmru=wmru)
    assert filtered[0].window_id == 30  # exact title hit ranks first
    assert list_candidates("windows", "zzzz", wp, FakeApps([]), wmru=wmru) == []
    assert filtered[0].record() == {
        "kind": "window",
        "id": 30,
        "label": "Mail",
        "detail": "Firefox (minimized)",
        "window_id": 30,
        "app": "Firefox",
        "app_id": "firefox",
    }


def test_apps_listing_uses_mru_and_json_record():
    apps = [
        AppInfo(name="Firefox", bundle_path="/x/firefox.desktop", bundle_id="firefox"),
        AppInfo(name="Terminal", bundle_path="/x/term.desktop", bundle_id="term"),
    ]
    mru = FakeMRU(["term"])
    results = list_candidates("apps", "", FakeWindows([]), FakeApps(apps), mru=mru)
    assert [c.bundle_id for c in results] == ["term", "firefox"]
    assert results[0].record() == {
        "kind": "app",
        "id": "term",
        "label": "Terminal",
        "detail": "Application",
        "app_id": "term",
        "path": "/x/term.desktop",
    }


def test_activate_updates_providers_and_mru_only_on_success():
    wp = FakeWindows(_windows())
    ap = FakeApps([AppInfo(name="Files", bundle_path="/x/files.desktop", bundle_id="files")])
    mru = FakeMRU([], touching=[])
    wmru = FakeMRU([], touching=[])

    window = Candidate(
        kind="window",
        id=10,
        label="Docs",
        window_id=10,
        bundle_id="firefox",
        app_name="Firefox",
    )
    assert activate(window, wp, ap, mru=mru, wmru=wmru)
    assert wp.activated == [10]
    assert wmru.touched == [10]
    assert mru.touched == ["firefox"]

    app = Candidate(kind="app", id="files", label="Files", bundle_path="/x/files.desktop")
    assert activate(app, wp, ap, mru=mru, wmru=wmru)
    assert ap.launched == ["/x/files.desktop"]
    assert wp.activated == [10]  # launch path does not call activate_window


def test_result_conversion_roundtrip_for_window_and_app():
    win = Result(
        name="Docs",
        subtitle="Firefox",
        icon_path=None,
        score=1.0,
        is_window=True,
        window_id=10,
        bundle_id="firefox",
        app_name="Firefox",
    )
    rec = record_from_result(win)
    assert rec == {
        "kind": "window",
        "id": 10,
        "label": "Docs",
        "window_id": 10,
        "detail": "Firefox",
        "app": "Firefox",
        "app_id": "firefox",
    }
    cand = candidate_from_result(win)
    assert cand.kind == "window" and cand.window_id == 10 and cand.bundle_id == "firefox"

    app = Result(
        name="Files",
        subtitle="Application",
        icon_path="/icons/files.svg",
        score=1.0,
        is_window=False,
        bundle_id="files",
        bundle_path="/x/files.desktop",
        app_name="Files",
    )
    rec = record_from_result(app)
    assert rec["kind"] == "app" and rec["id"] == "files"
    assert rec["path"] == "/x/files.desktop"
    assert rec["icon"] == "/icons/files.svg"
    assert rec["detail"] == "Application"
