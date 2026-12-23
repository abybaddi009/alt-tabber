"""macOS activation restores windows an app has ordered out.

Teams keeps its chat window alive off-screen while running in the background:
CGWindowList still reports it, AXWindows exposes no windows, and plain
NSRunningApplication activation only moves the menu bar/Dock focus. The
provider must fall back to an open/reopen event (the Dock-click path) instead
of reporting a successful switch that leaves the window invisible.
"""

from __future__ import annotations

import sys
import types

from alttabber.backends.base import WindowInfo
from alttabber.platform.macos import windows as macos_windows
from alttabber.platform.macos.windows import MacWindowProvider


def _provider_with_window(
    window_id: int = 42,
    pid: int = 1234,
    bundle_id: str = "com.microsoft.teams2",
) -> tuple[MacWindowProvider, WindowInfo]:
    provider = MacWindowProvider()
    window = WindowInfo(
        app_name="Microsoft Teams",
        window_title="Chat | Standup",
        window_id=window_id,
        bundle_id=bundle_id,
        pid=pid,
    )
    provider.list_windows = lambda: [window]  # type: ignore[method-assign]
    return provider, window


def _fake_cocoa(app):
    running = types.SimpleNamespace(
        runningApplicationWithProcessIdentifier_=staticmethod(lambda pid: app)
    )
    return running, object()


def test_stale_cached_ax_ref_falls_through_to_reopen(monkeypatch) -> None:
    provider, window = _provider_with_window()
    provider._ax_refs[window.window_id] = object()
    calls: list[dict] = []

    monkeypatch.setattr(provider, "_ax_raise_ref", lambda ref: False)

    def fake_raise(**kwargs):
        calls.append(kwargs)
        return True

    monkeypatch.setattr(provider, "_raise", fake_raise)

    assert provider.activate_window(window.window_id) is True
    assert calls == [
        {
            "pid": window.pid,
            "cg_window_id": window.window_id,
            "title": window.window_title,
            "bundle_id": window.bundle_id,
        }
    ]
    assert window.window_id not in provider._ax_refs


def test_raise_reopens_app_when_ax_window_is_unavailable(monkeypatch) -> None:
    provider = MacWindowProvider()
    fake_app = object()
    running, workspace = _fake_cocoa(fake_app)
    monkeypatch.setattr(
        macos_windows, "_import_cocoa", lambda: (running, workspace)
    )
    activated = []
    monkeypatch.setattr(provider, "_activate_app", activated.append)
    monkeypatch.setattr(provider, "_ax_raise_window", lambda *args: False)
    reopened = []
    monkeypatch.setattr(
        provider,
        "_reopen_app",
        lambda bundle_id, pid=None: reopened.append((bundle_id, pid)) or True,
    )

    assert provider._raise(
        pid=1234,
        cg_window_id=42,
        title="Chat | Standup",
        bundle_id="com.microsoft.teams2",
    )
    assert activated == [fake_app]
    assert reopened == [("com.microsoft.teams2", 1234)]


def test_ax_raise_ref_reports_failed_raise(monkeypatch) -> None:
    provider = MacWindowProvider()
    services = types.ModuleType("ApplicationServices")
    services.kAXRaiseAction = "AXRaise"
    services.kAXFocusedAttribute = "AXFocused"
    services.AXUIElementPerformAction = lambda ref, action: -25202
    services.AXUIElementSetAttributeValue = lambda ref, attr, value: 0
    services.AXUIElementGetPid = lambda ref, out: (0, 1234)
    monkeypatch.setitem(sys.modules, "ApplicationServices", services)
    running, workspace = _fake_cocoa(None)
    monkeypatch.setattr(
        macos_windows, "_import_cocoa", lambda: (running, workspace)
    )

    assert provider._ax_raise_ref(object()) is False


def test_reopen_app_opens_running_app_bundle_url(monkeypatch) -> None:
    provider = MacWindowProvider()
    bundle_url = object()
    calls = {}

    class FakeConfig:
        def __init__(self) -> None:
            self.values: dict[str, bool] = {}

        def setActivates_(self, value: bool) -> None:
            self.values["activates"] = value

        def setCreatesNewApplicationInstance_(self, value: bool) -> None:
            self.values["creates_new"] = value

        def setAddsToRecentItems_(self, value: bool) -> None:
            self.values["adds_to_recent"] = value

    config = FakeConfig()

    class FakeOpenConfiguration:
        @staticmethod
        def configuration() -> FakeConfig:
            return config

    class FakeApp:
        @staticmethod
        def bundleURL():
            return bundle_url

    class FakeRunningApplication:
        @staticmethod
        def runningApplicationWithProcessIdentifier_(pid: int):
            assert pid == 1234
            return FakeApp()

    class FakeWorkspace:
        @staticmethod
        def sharedWorkspace():
            return FakeWorkspace()

        def URLForApplicationWithBundleIdentifier_(self, bundle_id: str):
            raise AssertionError("running app bundleURL should be preferred")

        def openApplicationAtURL_configuration_completionHandler_(
            self, url, cfg, handler
        ):
            calls["url"] = url
            calls["config"] = cfg
            calls["handler"] = handler

    appkit = types.ModuleType("AppKit")
    appkit.NSRunningApplication = FakeRunningApplication
    appkit.NSWorkspace = FakeWorkspace
    appkit.NSWorkspaceOpenConfiguration = FakeOpenConfiguration
    monkeypatch.setitem(sys.modules, "AppKit", appkit)

    assert provider._reopen_app("com.microsoft.teams2", 1234) is True
    assert calls["url"] is bundle_url
    assert calls["config"] is config
    assert config.values == {
        "activates": True,
        "creates_new": False,
        "adds_to_recent": False,
    }


def test_cg_supplement_skips_windows_not_on_any_space(monkeypatch) -> None:
    provider = MacWindowProvider()

    def info(window_id: int, title: str) -> dict:
        return {
            "kCGWindowNumber": window_id,
            "kCGWindowOwnerPID": 38666,
            "kCGWindowName": title,
            "kCGWindowLayer": 0,
            "kCGWindowAlpha": 1.0,
            "kCGWindowBounds": {"X": 0, "Y": 0, "Width": 800, "Height": 600},
        }

    quartz = types.ModuleType("Quartz")
    quartz.kCGWindowListOptionAll = 1
    quartz.kCGNullWindowID = 0
    quartz.CGWindowListCopyWindowInfo = lambda options, window: [
        info(91883, "Microsoft Teams"),
        info(81361, "Chat | Standup"),
    ]
    monkeypatch.setitem(sys.modules, "Quartz", quartz)
    monkeypatch.setattr(
        macos_windows, "_window_on_any_space", lambda wid: wid == 81361
    )

    extra = provider._cg_supplement(
        [], {38666: ("Microsoft Teams", "com.microsoft.teams2")}
    )

    assert [w.window_id for w in extra] == [81361]
