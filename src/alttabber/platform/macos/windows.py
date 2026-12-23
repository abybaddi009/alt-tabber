"""macOS WindowProvider: list open windows via CGWindowList and activate them.

Activation uses a combination of NSRunningApplication (bring the owning app
forward) and AXUIElement (raise a specific window when possible).
"""

from __future__ import annotations

import threading
import time

from ...backends.base import WindowInfo, WindowProvider

# ScreenCaptureKit thumbnail capture tunables.
_SCK_CAPTURE_TIMEOUT_S = 0.3  # hard per-window cap on a synchronous capture
_SCK_CONTENT_TIMEOUT_S = 1.0  # cap on the shareable-content lookup
_SCK_CACHE_TTL_S = 1.0  # how long SCWindow objects are reused
_PREVIEW_LONG_EDGE_PX = 480
_SCK_SUSPEND_S = 5.0  # back-off when capture as a whole is failing
_SCK_FAILURE_THRESHOLD = 3  # consecutive failures before suspending SCK
_SCK_STATE: dict = {
    "suspend_until": 0.0,
    "last_error": None,
    "checked": None,
    "consecutive_failures": 0,
}
_SCK_STATE_LOCK = threading.Lock()


def _sck_suspended() -> bool:
    with _SCK_STATE_LOCK:
        return time.monotonic() < _SCK_STATE["suspend_until"]


def _sck_record_success() -> None:
    with _SCK_STATE_LOCK:
        _SCK_STATE["consecutive_failures"] = 0


def _sck_record_failure(reason: str | None) -> None:
    """Count one failed capture; suspend SCK only when failures pile up.

    A single slow window must not blank every other window for five seconds
    -- only repeated failures (capture as a whole broken) trip the breaker.
    """
    with _SCK_STATE_LOCK:
        _SCK_STATE["last_error"] = reason
        _SCK_STATE["consecutive_failures"] += 1
        if _SCK_STATE["consecutive_failures"] >= _SCK_FAILURE_THRESHOLD:
            _SCK_STATE["suspend_until"] = time.monotonic() + _SCK_SUSPEND_S


def _describe_error(err) -> str | None:
    if err is None:
        return None
    try:
        return f"{err.domain()} code={err.code()}: {err.localizedDescription()}"
    except Exception:
        return repr(err)


def _sck_available() -> bool:
    """True when ScreenCaptureKit screenshots can be used (macOS 14+)."""
    if _SCK_STATE["checked"] is None:
        ok = False
        try:
            import platform

            if int(platform.mac_ver()[0].split(".")[0] or 0) >= 14:
                import ScreenCaptureKit as SCK  # type: ignore

                ok = hasattr(SCK, "SCScreenshotManager")
        except Exception:
            ok = False
        _SCK_STATE["checked"] = ok
    return bool(_SCK_STATE["checked"])


# Private CGWindowID <-> AXUIElement bridge. AX only exposes windows by
# title/children order, which is ambiguous when two windows of the same app
# share a title (or both have none) -- _AXUIElementGetWindow gives us the
# real kCGWindowNumber for a given AXUIElement so activation can match on
# identity instead of guessing from title text.
_AX_GET_WINDOW = None
_AX_GET_WINDOW_LOAD_FAILED = False

# Private SkyLight bridge: reports which Spaces (desktops) a window belongs to.
# Used to reject hidden placeholder windows that were never ordered into any
# Space -- Teams keeps one titled "Microsoft Teams" alive off-screen, and
# CGWindowListOptionAll reports it alongside the real window.
_SLS_COPY_SPACES = None
_SLS_DEFAULT_CONNECTION = None
_SLS_CF_NUMBER_CREATE = None
_SLS_CF_ARRAY_CREATE = None
_SLS_CF_ARRAY_GET_COUNT = None
_SLS_CF_RELEASE = None
_SLS_CF_TYPE_ARRAY_CALLBACKS = None
_SLS_LOAD_FAILED = False


def _ax_get_window_fn():
    global _AX_GET_WINDOW, _AX_GET_WINDOW_LOAD_FAILED
    if _AX_GET_WINDOW is not None or _AX_GET_WINDOW_LOAD_FAILED:
        return _AX_GET_WINDOW
    try:
        import ctypes

        lib = ctypes.CDLL(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices"
        )
        fn = lib._AXUIElementGetWindow
        fn.restype = ctypes.c_int32
        fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        _AX_GET_WINDOW = fn
    except Exception:
        _AX_GET_WINDOW_LOAD_FAILED = True
    return _AX_GET_WINDOW


def _sls_space_fns():
    global _SLS_COPY_SPACES, _SLS_DEFAULT_CONNECTION
    global _SLS_CF_NUMBER_CREATE, _SLS_CF_ARRAY_CREATE
    global _SLS_CF_ARRAY_GET_COUNT, _SLS_CF_RELEASE
    global _SLS_CF_TYPE_ARRAY_CALLBACKS, _SLS_LOAD_FAILED
    if _SLS_LOAD_FAILED:
        return None
    if _SLS_COPY_SPACES is not None:
        return (
            _SLS_COPY_SPACES,
            _SLS_DEFAULT_CONNECTION,
            _SLS_CF_NUMBER_CREATE,
            _SLS_CF_ARRAY_CREATE,
            _SLS_CF_ARRAY_GET_COUNT,
            _SLS_CF_RELEASE,
            _SLS_CF_TYPE_ARRAY_CALLBACKS,
        )
    try:
        import ctypes

        sls = ctypes.CDLL(
            "/System/Library/PrivateFrameworks/SkyLight.framework/SkyLight"
        )
        cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        conn = sls._CGSDefaultConnection
        conn.restype = ctypes.c_uint32
        copy_spaces = sls.SLSCopySpacesForWindows
        copy_spaces.restype = ctypes.c_void_p
        copy_spaces.argtypes = [
            ctypes.c_uint64,
            ctypes.c_int,
            ctypes.c_void_p,
        ]
        number_create = cf.CFNumberCreate
        number_create.restype = ctypes.c_void_p
        number_create.argtypes = [
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        array_create = cf.CFArrayCreate
        array_create.restype = ctypes.c_void_p
        array_create.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        array_get_count = cf.CFArrayGetCount
        array_get_count.restype = ctypes.c_long
        array_get_count.argtypes = [ctypes.c_void_p]
        release = cf.CFRelease
        release.restype = None
        release.argtypes = [ctypes.c_void_p]
        callbacks = ctypes.addressof(
            ctypes.c_int.in_dll(cf, "kCFTypeArrayCallBacks")
        )
        _SLS_COPY_SPACES = copy_spaces
        _SLS_DEFAULT_CONNECTION = conn
        _SLS_CF_NUMBER_CREATE = number_create
        _SLS_CF_ARRAY_CREATE = array_create
        _SLS_CF_ARRAY_GET_COUNT = array_get_count
        _SLS_CF_RELEASE = release
        _SLS_CF_TYPE_ARRAY_CALLBACKS = callbacks
    except Exception:
        _SLS_LOAD_FAILED = True
        return None
    return _sls_space_fns()


def _window_on_any_space(window_id: int) -> bool | None:
    """True if ``window_id`` belongs to a Space, False if to none.

    Returns None when the private Space query is unavailable or fails, so
    callers keep the window rather than dropping a real one.
    """
    fns = _sls_space_fns()
    if fns is None:
        return None
    (
        copy_spaces,
        default_connection,
        number_create,
        array_create,
        array_get_count,
        release,
        callbacks,
    ) = fns
    try:
        import ctypes

        number_value = ctypes.c_int64(window_id)
        number = number_create(
            None,
            4,  # kCFNumberSInt64Type
            ctypes.byref(number_value),
        )
        if not number:
            return None
        try:
            values = (ctypes.c_void_p * 1)(number)
            array = array_create(
                None,
                values,
                1,
                ctypes.c_void_p(callbacks),
            )
            if not array:
                return None
            try:
                result = copy_spaces(default_connection(), 7, array)
                if not result:
                    return None
                try:
                    return array_get_count(result) > 0
                finally:
                    release(result)
            finally:
                release(array)
        finally:
            release(number)
    except Exception:
        return None


def _ax_attr(element, attribute):
    """AXUIElementCopyAttributeValue wrapper.

    This pyobjc binding surfaces the (AXError, value) out-param pair, so it
    must be called with a placeholder third argument -- calling it as if it
    returned the value directly raises TypeError, which prior code caught
    and silently treated as "no value", making every AX call here a no-op.
    """
    from ApplicationServices import AXUIElementCopyAttributeValue  # type: ignore

    err, value = AXUIElementCopyAttributeValue(element, attribute, None)
    if err != 0:
        return None
    return value


def _ax_set_focused(ref) -> None:
    """Explicitly set AXFocused=true on a window ref.

    kAXRaiseAction only reorders the window within its own app/process --
    it does not move the system's keyboard focus off the currently active
    display. With "Displays have separate Spaces" (the default), a window
    on another monitor stays inert to Cmd-Tab-style raise/activate calls
    alone; setting kAXFocusedAttribute directly asks the Accessibility
    runloop to give that specific window system-wide keyboard focus, which
    is what actually shifts focus (and the menu bar) onto its display.
    """
    try:
        from ApplicationServices import (  # type: ignore
            AXUIElementSetAttributeValue,
            kAXFocusedAttribute,
        )

        AXUIElementSetAttributeValue(ref, kAXFocusedAttribute, True)
    except Exception:
        pass


def _ax_cg_window_id(ax_ref) -> int | None:
    """Resolve an AXUIElement window ref to its real CGWindowID, if possible."""
    fn = _ax_get_window_fn()
    if fn is None:
        return None
    try:
        import ctypes
        import objc

        ptr = objc.pyobjc_id(ax_ref)
        wid = ctypes.c_uint32(0)
        err = fn(ctypes.c_void_p(ptr), ctypes.byref(wid))
        if err == 0:
            return int(wid.value)
    except Exception:
        pass
    return None


def _import_cocoa():
    from Cocoa import NSRunningApplication, NSWorkspace  # type: ignore
    return NSRunningApplication, NSWorkspace


def _cgimage_to_qimage(image) -> object | None:
    """Convert a CGImage to a QImage without an intermediate PNG encode.

    Draws into a BGRA premultiplied bitmap context (public CoreGraphics
    APIs) and copies the pixels into a QImage.  Safe on worker threads
    (QImage, unlike QPixmap, is reentrant).
    """
    try:
        from Quartz import (  # type: ignore
            CGBitmapContextCreate,
            CGColorSpaceCreateDeviceRGB,
            CGContextDrawImage,
            CGImageGetHeight,
            CGImageGetWidth,
            CGRectMake,
            kCGImageAlphaPremultipliedFirst,
            kCGBitmapByteOrder32Little,
        )
        from PySide6.QtGui import QImage

        width = int(CGImageGetWidth(image))
        height = int(CGImageGetHeight(image))
        if width < 1 or height < 1:
            return None
        buf = bytearray(width * height * 4)
        space = CGColorSpaceCreateDeviceRGB()
        ctx = CGBitmapContextCreate(
            buf,
            width,
            height,
            8,
            width * 4,
            space,
            kCGImageAlphaPremultipliedFirst | kCGBitmapByteOrder32Little,
        )
        if ctx is None:
            return None
        CGContextDrawImage(ctx, CGRectMake(0, 0, width, height), image)
        result = QImage(
            bytes(buf),
            width,
            height,
            width * 4,
            QImage.Format.Format_ARGB32_Premultiplied,
        ).copy()
        return None if result.isNull() else result
    except Exception:
        return None


class MacWindowProvider(WindowProvider):
    def __init__(self) -> None:
        # Strong-reference cache of AXUIElement window refs keyed by the
        # synthetic window_id we hand out in list_app_windows(). Keeps
        # the objc object alive so activate_window() can raise it later.
        self._ax_refs: dict[int, object] = {}
        self._ax_counter = 0
        self._windows_cache: list[WindowInfo] | None = None
        self._windows_cache_at: float = 0.0
        # Launch-time preview warmup enumerates windows on a worker thread;
        # serialize provider cache/AX-ref mutations so it cannot race GUI
        # enumeration or activation lookups.
        self._list_lock = threading.RLock()
        # Serialize the SCShareableContent lookup (shared by concurrent
        # capture workers) while leaving the actual screenshot captures
        # free to run two at a time.
        self._sck_lock = threading.Lock()
        # Lower-cased title substrings to hide (from Config.excluded_window_titles,
        # set by the app on load/reload). A window is dropped if its title
        # contains any of these -- see _apply_exclusions().
        self._excluded_titles: list[str] = []

    def set_excluded_titles(self, titles: list[str]) -> None:
        """Replace the window-title exclusion patterns (case-insensitive)."""
        self._excluded_titles = [t.strip().lower() for t in titles if t.strip()]
        # Drop the cache so the new patterns take effect on the next enumeration.
        self._windows_cache = None

    def _apply_exclusions(self, windows: list[WindowInfo]) -> list[WindowInfo]:
        """Drop windows whose title contains any configured exclusion pattern."""
        if not self._excluded_titles:
            return windows
        out = []
        for w in windows:
            title = (w.window_title or "").lower()
            if any(pat in title for pat in self._excluded_titles):
                continue
            out.append(w)
        return out

    # AX enumeration is a round trip per running app (~15 apps took ~0.75s
    # in testing), which is fine once but far too slow to redo on every
    # keystroke in the palette or every call within a single switcher
    # trigger. A short cache absorbs bursts of calls without meaningfully
    # risking staleness (windows rarely open/close within this window).
    _WINDOWS_CACHE_TTL = 0.25

    def list_windows(self) -> list[WindowInfo]:
        with self._list_lock:
            return self._list_windows()

    def _list_windows(self) -> list[WindowInfo]:
        """Enumerate windows of every regular (Dock-visible) running app via AX.

        CGWindowListCopyWindowInfo only reports windows the compositor is
        actively drawing, which silently excludes minimized windows. AX's
        per-app window list has no such restriction, so it's the primary
        source here; minimized windows come back with is_minimized=True.

        AX enumeration of a *background* app's windows is unreliable while
        any app is in native fullscreen -- most reliably it drops the
        fullscreen window itself once its owning app stops being frontmost,
        but it can also silently return an incomplete/empty list for other,
        unrelated background apps while some app elsewhere is fullscreen.
        ``_cg_supplement()`` fills in anything CGWindowList can see (the
        window server's own compositing list, which doesn't share this AX
        blind spot) that the AX pass above missed.
        """
        import time

        now = time.monotonic()
        if (
            self._windows_cache is not None
            and (now - self._windows_cache_at) < self._WINDOWS_CACHE_TTL
        ):
            return self._windows_cache
        try:
            from AppKit import NSApplicationActivationPolicyRegular  # type: ignore
        except ImportError:
            return []
        NSRunningApplication, NSWorkspace = _import_cocoa()
        out: list[WindowInfo] = []
        known_apps: dict[int, tuple[str, str | None]] = {}
        for app in NSWorkspace.sharedWorkspace().runningApplications():
            try:
                if app.activationPolicy() != NSApplicationActivationPolicyRegular:
                    continue
            except Exception:
                continue
            pid = int(app.processIdentifier())
            bundle_id = str(app.bundleIdentifier()) if app.bundleIdentifier() else None
            name = str(app.localizedName()) if app.localizedName() else (bundle_id or "App")
            known_apps[pid] = (name, bundle_id)
            out.extend(self._ax_windows(pid, app_name=name, bundle_id=bundle_id))
        out.extend(self._cg_supplement(out, known_apps))
        out = self._apply_exclusions(out)
        self._windows_cache = out
        self._windows_cache_at = now
        return out

    def _cg_supplement(
        self,
        existing: list[WindowInfo],
        known_apps: dict[int, tuple[str, str | None]],
    ) -> list[WindowInfo]:
        """Return windows CGWindowList sees that the AX pass missed.

        Only fills gaps -- ``existing`` (AX) stays the source of truth for
        anything it did find, since only it can supply an AX ref for raise
        and minimized-window info. Entries added here have no AX ref, so
        activation falls back to the pid/title-based raise path (and
        ultimately to whole-app activation) -- see ``activate_window()``.
        """
        try:
            from Quartz import (  # type: ignore
                CGWindowListCopyWindowInfo,
                kCGWindowListOptionAll,
                kCGNullWindowID,
            )
        except ImportError:
            return []
        # kCGWindowListOptionAll, *not* ...OnScreenOnly: while an app is in
        # native fullscreen, every other app's windows live on a different
        # Space, so the on-screen list reports only the fullscreen Space's
        # own windows and backfills nothing -- exactly the windows AX also
        # goes blind on. The All list is the only source that still sees
        # windows across Spaces in that state.
        info_list = CGWindowListCopyWindowInfo(kCGWindowListOptionAll, kCGNullWindowID)
        if not info_list:
            return []
        # Dedup against AX both by CGWindowID and by (pid, title): a
        # minimized window AX reported under a synthetic negative id (it
        # couldn't resolve a CGWindowID for it) would otherwise reappear
        # here under its real positive id as a bogus non-minimized duplicate.
        seen_ids = {w.window_id for w in existing}
        seen_pid_title = {(w.pid, (w.window_title or "").strip()) for w in existing}
        extra: list[WindowInfo] = []
        for info in info_list:
            if int(info.get("kCGWindowLayer", -1)) != 0:
                continue
            pid = int(info.get("kCGWindowOwnerPID", -1))
            app_info = known_apps.get(pid)
            if app_info is None:
                continue
            wid = int(info.get("kCGWindowNumber", -1))
            if wid <= 0 or wid in seen_ids:
                continue
            # The All list reports many layer-0 *backing surfaces* per real
            # window: title-less toolbar/tab strips (screen-width x ~30px),
            # tiny drag/icon surfaces (64x64, 1x1), zero-alpha overlays (e.g.
            # a fullscreen window's menu-bar strip), and empty placeholder
            # shells. A genuinely switchable window carries a non-empty
            # title, a real size, and non-zero alpha -- filter on all three.
            title = str(info.get("kCGWindowName") or "").strip()
            if not title:
                continue
            try:
                alpha = float(info.get("kCGWindowAlpha", 1.0))
            except (TypeError, ValueError):
                alpha = 1.0
            if alpha <= 0.0:
                continue
            bounds = info.get("kCGWindowBounds") or {}
            if int(bounds.get("Width", 0)) < 60 or int(bounds.get("Height", 0)) < 60:
                continue
            if (pid, title) in seen_pid_title:
                continue
            # Hidden placeholder/toolkit windows can pass all the filters
            # above (titled, real-sized, alpha 1) while never having been
            # placed in a Space; Teams keeps an 800x600 "Microsoft Teams"
            # shell like that. If the window server says it belongs to no
            # Space, it is not a switchable window to list.
            if (
                not info.get("kCGWindowIsOnscreen")
                and _window_on_any_space(wid) is False
            ):
                continue
            name, bundle_id = app_info
            extra.append(
                WindowInfo(
                    app_name=name,
                    window_title=title,
                    window_id=wid,
                    bundle_id=bundle_id,
                    pid=pid,
                    is_minimized=False,
                )
            )
            seen_ids.add(wid)
            seen_pid_title.add((pid, title))
        return extra

    def frontmost_bundle_id(self) -> str | None:
        try:
            from Cocoa import NSWorkspace  # type: ignore

            front = NSWorkspace.sharedWorkspace().frontmostApplication()
            bid = front.bundleIdentifier() if front else None
            return str(bid) if bid else None
        except Exception:
            return None

    def _frontmost_focused_ax_ref(self):
        """Return the AXUIElement for the frontmost app's focused window.

        Shared by :meth:`frontmost_window_center` (reads position/size
        from it) and :meth:`frontmost_window_id` (resolves it to a real
        CGWindowID via the private ``_AXUIElementGetWindow`` bridge).
        Returns ``(win_ref, app_name, pid)`` or ``None`` when the
        frontmost app or its focused window can't be resolved.
        """
        import os
        import sys

        debug = os.environ.get("ALTTABBER_DEBUG_SCREEN") == "1"

        def dbg(msg: str) -> None:
            if debug:
                print(f"[alttabber windows] {msg}", file=sys.stderr)

        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementCreateApplication,
                AXUIElementCopyAttributeValue,
                kAXFocusedWindowAttribute,
            )
            from Cocoa import NSWorkspace  # type: ignore
        except ImportError:
            dbg("frontmost focused window: Cocoa/ApplicationServices import failed")
            return None
        try:
            front = NSWorkspace.sharedWorkspace().frontmostApplication()
            if front is None:
                dbg("frontmost focused window: no frontmost application")
                return None
            name = str(front.localizedName()) if front.localizedName() else "?"
            pid = int(front.processIdentifier())
            app_el = AXUIElementCreateApplication(pid)
            err, win = AXUIElementCopyAttributeValue(
                app_el, kAXFocusedWindowAttribute, None
            )
            if err != 0 or win is None:
                dbg(f"frontmost focused window: {name} (pid {pid}) no focused window (err={err})")
                return None
            return win, name, pid
        except Exception as e:
            dbg(f"frontmost focused window: exception {e!r}")
            return None

    def frontmost_window_id(self) -> int | None:
        """Return the CGWindowID of the frontmost app's focused window.

        Resolves the focused window's AXUIElement to its real CGWindowID
        via ``_AXUIElementGetWindow`` (the same private bridge
        :meth:`activate_window` relies on), so the focus monitor can
        record external activations in :class:`WindowMRUTracker`.

        Returns None when the AX bridge can't load or the focused window
        can't be resolved -- the focus monitor then degrades to app-level
        MRU only.
        """
        resolved = self._frontmost_focused_ax_ref()
        if resolved is None:
            return None
        win, _name, _pid = resolved
        return _ax_cg_window_id(win)

    def frontmost_window_center(self) -> tuple[float, float] | None:
        """Center point, in global (Quartz/Qt) screen coordinates, of the
        frontmost app's focused window -- used to pick which monitor the
        launcher/switcher opens on in a multi-display setup.

        Deliberately does *not* derive this from ``CGWindowListCopyWindowInfo``
        bounds. That API has a long-standing bug where a window's bounds for
        a native-fullscreen window on a secondary display are frequently
        reported relative to the *primary* display's frame instead of the
        actual display it occupies -- so a numerically "valid" center point
        can still map to the wrong ``QScreen``.

        Also deliberately does *not* use ``NSScreen.mainScreen()`` (tried
        first): that's scoped to the *calling process's own* key window, not
        the system-wide frontmost app -- since this app is a background/
        accessory app with no key window of its own most of the time, it
        just reflected stale/irrelevant state instead of the other app's
        display.

        Instead this reads the frontmost app's ``kAXFocusedWindowAttribute``
        position/size directly via Accessibility (resolved by
        :meth:`_frontmost_focused_ax_ref`). AX position/size use the
        same top-left/Y-down global coordinate space as CGWindowList and Qt
        (no flip needed), but are queried live from the focused app itself
        rather than reconstructed from the window server's compositing list,
        so they aren't subject to the CGWindowList fullscreen-bounds bug.
        Querying only the frontmost (active) app also sidesteps the separate
        AX limitation where *background* apps' windows can fail to enumerate
        while some app is in fullscreen (see ``_cg_supplement()``) -- the
        frontmost app's own AX tree is the one case that's reliably present.
        """
        import os
        import sys

        debug = os.environ.get("ALTTABBER_DEBUG_SCREEN") == "1"

        def dbg(msg: str) -> None:
            if debug:
                print(f"[alttabber windows] {msg}", file=sys.stderr)

        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementCopyAttributeValue,
                AXValueGetValue,
                kAXPositionAttribute,
                kAXSizeAttribute,
                kAXValueCGPointType,
                kAXValueCGSizeType,
            )
        except ImportError:
            dbg("frontmost_window_center: ApplicationServices import failed")
            return None

        resolved = self._frontmost_focused_ax_ref()
        if resolved is None:
            return None
        win, name, pid = resolved
        try:
            err, pos_ref = AXUIElementCopyAttributeValue(win, kAXPositionAttribute, None)
            if err != 0 or pos_ref is None:
                dbg(f"frontmost_window_center: {name} (pid {pid}) no position (err={err})")
                return None
            err, size_ref = AXUIElementCopyAttributeValue(win, kAXSizeAttribute, None)
            if err != 0 or size_ref is None:
                dbg(f"frontmost_window_center: {name} (pid {pid}) no size (err={err})")
                return None
            # kAXPositionAttribute/kAXSizeAttribute come back as opaque
            # AXValueRef wrappers, not usable CGPoint/CGSize structs directly
            # -- AXValueGetValue unpacks the underlying value into ``out``.
            ok, point = AXValueGetValue(pos_ref, kAXValueCGPointType, None)
            if not ok or point is None:
                dbg(f"frontmost_window_center: {name} (pid {pid}) AXValueGetValue(point) failed")
                return None
            ok, size = AXValueGetValue(size_ref, kAXValueCGSizeType, None)
            if not ok or size is None:
                dbg(f"frontmost_window_center: {name} (pid {pid}) AXValueGetValue(size) failed")
                return None
            cx = float(point.x) + float(size.width) / 2
            cy = float(point.y) + float(size.height) / 2
            dbg(
                f"frontmost_window_center: {name} (pid {pid}) "
                f"pos=({point.x},{point.y}) size=({size.width},{size.height}) -> center=({cx},{cy})"
            )
            return (cx, cy)
        except Exception as e:
            dbg(f"frontmost_window_center: exception {e!r}")
            return None

    def list_app_windows(self, bundle_id: str) -> list[WindowInfo]:
        """Enumerate windows of one app via AXUIElement (kAXChildrenAttribute),
        supplemented by CGWindowList for anything AX missed.

        AX gives us window references that respond to kAXRaiseAction, which
        CGWindowList alone cannot target. But AX drops a background app's
        windows -- and any app's windows on other Spaces -- while something is
        in native fullscreen, so the per-app (Alt+`) switcher would otherwise
        show an incomplete list. ``_cg_supplement`` fills those in (without AX
        refs; they fall back to the pid/title raise path). Falls back to
        filtering ``list_windows`` when both are unavailable.
        """
        with self._list_lock:
            pid = self._pid_for_bundle(bundle_id)
            if pid is None:
                return [w for w in self.list_windows() if w.bundle_id == bundle_id]
            NSRunningApplication, _ = _import_cocoa()
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            name = str(app.localizedName()) if app and app.localizedName() else (bundle_id or "App")
            wins = self._ax_windows(pid, app_name=name, bundle_id=bundle_id)
            wins = wins + self._cg_supplement(wins, {pid: (name, bundle_id)})
            wins = self._apply_exclusions(wins)
            if not wins:
                return [w for w in self.list_windows() if w.bundle_id == bundle_id]
            return wins

    def _pid_for_bundle(self, bundle_id: str) -> int | None:
        try:
            NSRunningApplication, _ = _import_cocoa()
            apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(
                bundle_id
            )
            if apps and apps.count():
                return int(apps.objectAtIndex_(0).processIdentifier())
        except Exception:
            pass
        return None

    def _ax_windows(
        self,
        pid: int,
        app_name: str | None = None,
        bundle_id: str | None = None,
    ) -> list[WindowInfo]:
        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementCreateApplication,
                kAXChildrenAttribute,
                kAXTitleAttribute,
                kAXRoleAttribute,
                kAXMinimizedAttribute,
            )
        except ImportError:
            return []
        app_el = AXUIElementCreateApplication(pid)
        children = _ax_attr(app_el, kAXChildrenAttribute)
        if not children:
            return []
        if app_name is None or bundle_id is None:
            NSRunningApplication, _ = _import_cocoa()
            app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
            if app_name is None:
                app_name = str(app.localizedName()) if app and app.localizedName() else "App"
            if bundle_id is None:
                bundle_id = (
                    str(app.bundleIdentifier()) if app and app.bundleIdentifier() else None
                )
        out: list[WindowInfo] = []
        n = children.count() if hasattr(children, "count") else 0
        for i in range(n):
            win = children.objectAtIndex_(i)
            # AX exposes non-window children too (menu bar, function row on
            # Touch Bar Macs, etc.) -- only AXWindow entries are real windows.
            if _ax_attr(win, kAXRoleAttribute) != "AXWindow":
                continue
            t = _ax_attr(win, kAXTitleAttribute)
            title = str(t) if t else ""
            minimized = bool(_ax_attr(win, kAXMinimizedAttribute))
            # Prefer the real CGWindowID so ids stay stable/comparable with
            # list_windows(); minimized windows may not resolve one, so fall
            # back to a synthetic id (kept negative to avoid colliding with
            # real CGWindowIDs) while still caching the AX ref for activation.
            cg_id = _ax_cg_window_id(win)
            if cg_id is None:
                self._ax_counter += 1
                wid = -self._ax_counter
            else:
                wid = cg_id
            self._ax_refs[wid] = win
            out.append(
                WindowInfo(
                    app_name=app_name,
                    window_title=title,
                    window_id=wid,
                    bundle_id=bundle_id,
                    pid=pid,
                    is_minimized=minimized,
                )
            )
        return out

    def previews_permitted(self) -> bool:
        """Screen Recording granted and the screen is not locked (no prompt)."""
        try:
            from .accessibility import screen_is_locked, screen_recording_trusted

            return bool(screen_recording_trusted()) and not screen_is_locked()
        except Exception:
            return False

    def capture_preview(self, window_id: int):
        # Negative ids are synthetic (AX-only, no resolvable CGWindowID --
        # e.g. a minimized window); there's no compositor surface to grab.
        if window_id <= 0:
            return None
        # Callers may run this on a worker thread (the palette captures in
        # the background), which has no autorelease pool of its own: without
        # one, every autoreleased CGImage/NSBitmapImageRep/NSData leaks.
        try:
            from objc import autorelease_pool  # type: ignore
        except ImportError:
            return None
        with autorelease_pool():
            if _sck_available():
                # No CG fallback on SCK failure: CGWindowListCreateImage can
                # block ~30 s when capture is not permitted, which is worse
                # than no thumbnail. The legacy path is only for macOS < 14 /
                # no SCK.
                return self._capture_preview_sck(window_id)
            return self._capture_preview_cg(window_id)

    # -- ScreenCaptureKit path (macOS 14+) ---------------------------------

    def _sck_windows(self) -> dict | None:
        """SCWindow objects keyed by windowID, cached for _SCK_CACHE_TTL_S."""
        with self._sck_lock:
            now = time.monotonic()
            cache = getattr(self, "_sck_cache", None)
            if cache is not None and now - cache[0] < _SCK_CACHE_TTL_S:
                return cache[1]
            import ScreenCaptureKit as SCK  # type: ignore

            done = threading.Event()
            box: dict = {}

            def handler(content, error):
                box["content"] = content
                box["error"] = error
                done.set()

            SCK.SCShareableContent.getShareableContentExcludingDesktopWindows_onScreenWindowsOnly_completionHandler_(
                False, False, handler
            )
            if not done.wait(_SCK_CONTENT_TIMEOUT_S) or box.get("content") is None:
                with _SCK_STATE_LOCK:
                    _SCK_STATE["last_error"] = (
                        _describe_error(box.get("error")) or "content timeout"
                    )
                return None
            windows = {int(w.windowID()): w for w in box["content"].windows()}
            self._sck_cache = (now, windows)
            return windows

    def _capture_preview_sck(self, window_id: int):
        # Circuit breaker: only suspend SCK when capture as a whole is
        # failing (repeated failures), not after one slow window.
        if _sck_suspended():
            return None
        try:
            import ScreenCaptureKit as SCK  # type: ignore

            windows = self._sck_windows()
            if windows is None:
                _sck_record_failure("content lookup failed")
                return None
            scwin = windows.get(window_id)
            if scwin is None:
                return None
            frame = scwin.frame()
            w, h = float(frame.size.width), float(frame.size.height)
            if w < 1 or h < 1:
                return None
            scale = _PREVIEW_LONG_EDGE_PX / max(w, h)
            cfg = SCK.SCStreamConfiguration.alloc().init()
            cfg.setWidth_(max(1, int(round(w * scale))))
            cfg.setHeight_(max(1, int(round(h * scale))))
            cfg.setShowsCursor_(False)
            flt = SCK.SCContentFilter.alloc().initWithDesktopIndependentWindow_(scwin)

            done = threading.Event()
            box: dict = {}

            def handler(image, error):
                box["image"] = image
                box["error"] = error
                done.set()

            SCK.SCScreenshotManager.captureImageWithFilter_configuration_completionHandler_(
                flt, cfg, handler
            )
            if not done.wait(_SCK_CAPTURE_TIMEOUT_S):
                _sck_record_failure("capture timeout")
                return None
            image = box.get("image")
            if image is None:
                _sck_record_failure(_describe_error(box.get("error")))
                return None
            result = _cgimage_to_qimage(image)
            if result is None:
                _sck_record_failure("image conversion failed")
                return None
            _sck_record_success()
            return result
        except Exception as exc:
            _sck_record_failure(repr(exc))
            return None

    # -- Legacy CoreGraphics path (macOS < 14 or SCK unavailable) ----------

    def _capture_preview_cg(self, window_id: int):
        try:
            from Quartz import (  # type: ignore
                CGWindowListCreateImage,
                CGRectNull,
                kCGWindowListOptionIncludingWindow,
                kCGWindowImageBoundsIgnoreFraming,
                kCGWindowImageNominalResolution,
            )
        except ImportError:
            return None
        try:
            image = CGWindowListCreateImage(
                CGRectNull,
                kCGWindowListOptionIncludingWindow,
                window_id,
                kCGWindowImageBoundsIgnoreFraming | kCGWindowImageNominalResolution,
            )
            if image is None:
                return None
            return _cgimage_to_qimage(image)
        except Exception:
            return None

    def activate_window(self, window_id: int) -> bool:
        # AX-cached window ref (from list_app_windows) takes priority.
        ref = self._ax_refs.get(window_id)
        if ref is not None:
            if self._ax_raise_ref(ref):
                return True
            # A cached ref goes stale when the app orders its window out
            # while keeping the NSWindow alive (e.g. Teams in the background)
            # or replaces the window outright. Drop it and resolve/reopen the
            # window through the regular path below.
            self._ax_refs.pop(window_id, None)
        # Find the window info to get pid + title, then raise via AX and app.
        for w in self.list_windows():
            if w.window_id == window_id:
                return self._raise(
                    pid=w.pid,
                    cg_window_id=w.window_id,
                    title=w.window_title,
                    bundle_id=w.bundle_id,
                )
        return False

    def _ax_raise_ref(self, ref) -> bool:
        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementPerformAction,
                kAXRaiseAction,
            )

            # Activate the owning app *before* raising the specific window,
            # not after: NSApplicationActivateAllWindows asks the app to
            # bring its own windows forward using its internal notion of
            # "key window", which for multi-window apps (Electron apps like
            # VS Code in particular) can override a raise performed first --
            # silently re-focusing whatever window the app had last focused
            # instead of the one the user picked. Raising last makes the AX
            # action the final word on which window ends up frontmost.
            pid = None
            try:
                from ApplicationServices import (  # type: ignore
                    AXUIElementGetPid,
                )

                err, p = AXUIElementGetPid(ref, None)
                if err == 0 and p:
                    pid = int(p)
            except Exception:
                pass
            if pid is not None:
                NSRunningApplication, _ = _import_cocoa()
                app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                if app is not None:
                    self._activate_app(app)
            if AXUIElementPerformAction(ref, kAXRaiseAction) != 0:
                return False
            _ax_set_focused(ref)
            return True
        except Exception:
            return False

    def activate_app(self, bundle_id: str) -> bool:
        NSRunningApplication, _ = _import_cocoa()
        apps = NSRunningApplication.runningApplicationsWithBundleIdentifier_(bundle_id)
        if apps and apps.count():
            app = apps.objectAtIndex_(0)
            self._activate_app(app)
            return True
        # Not running: ask NSWorkspace to launch it.
        try:
            from Cocoa import NSWorkspace  # type: ignore

            ws = NSWorkspace.sharedWorkspace()
            url = ws.URLForApplicationWithBundleIdentifier_(bundle_id)
            if url is None:
                return False
            ws.launchApplicationAtURL_options_configuration_error_(url, 0, None, None)
            return True
        except Exception:
            return False

    def _raise(
        self, pid: int, cg_window_id: int, title: str, bundle_id: str | None
    ) -> bool:
        NSRunningApplication, _ = _import_cocoa()
        app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
        # Activate the app first, then raise the specific window last -- see
        # the comment in _ax_raise_ref for why the ordering matters.
        if app is not None:
            self._activate_app(app)
        raised = self._ax_raise_window(pid, cg_window_id, title)
        if not raised:
            # The window is not in the app's AX tree. This happens for a
            # window the app has ordered out while retaining it -- Teams keeps
            # its chat window alive off-screen while running in the background.
            # Plain app activation only moves the menu bar/Dock focus; an
            # open/reopen event makes the app show its retained window again,
            # the same path a Dock click takes.
            if bundle_id:
                if self._reopen_app(bundle_id, pid):
                    return True
                return self.activate_app(bundle_id)
            return False
        return raised

    def _reopen_app(self, bundle_id: str | None, pid: int | None = None) -> bool:
        """Send a running app an open/reopen event so it shows its window.

        NSRunningApplication.activateWithOptions_ brings the process forward
        (menu bar, Dock) but does not order in a window the app has taken
        off-screen itself. NSWorkspace's open/reopen event reaches
        applicationShouldHandleReopen, which is what a Dock click does.
        """
        try:
            from AppKit import (  # type: ignore
                NSRunningApplication,
                NSWorkspace,
                NSWorkspaceOpenConfiguration,
            )

            ws = NSWorkspace.sharedWorkspace()
            url = None
            if pid is not None:
                app = NSRunningApplication.runningApplicationWithProcessIdentifier_(pid)
                if app is not None:
                    url = app.bundleURL()
            if url is None and bundle_id:
                url = ws.URLForApplicationWithBundleIdentifier_(bundle_id)
            if url is None:
                return False
            config = NSWorkspaceOpenConfiguration.configuration()
            config.setActivates_(True)
            config.setCreatesNewApplicationInstance_(False)
            config.setAddsToRecentItems_(False)
            ws.openApplicationAtURL_configuration_completionHandler_(
                url, config, lambda _app, _error: None
            )
            return True
        except Exception:
            return False

    def _activate_app(self, app) -> None:
        try:
            from AppKit import (  # type: ignore
                NSApplicationActivateAllWindows,
                NSApplicationActivateIgnoringOtherApps,
            )
            app.activateWithOptions_(
                NSApplicationActivateAllWindows | NSApplicationActivateIgnoringOtherApps
            )
        except Exception:
            try:
                app.activateWithOptions_(1 << 1)  # IgnoringOtherApps fallback
            except Exception:
                pass

    def _ax_find_window_ref(
        self, pid: int, cg_window_id: int, title: str | None
    ):
        """Return the AXUIElement window ref matching ``cg_window_id`` (or
        ``title`` as a fallback) within ``pid``'s AX window list, or None.

        Shared by activation and close: both need to resolve a CGWindowID to
        an AXUIElement window ref so they can act on the right window when
        the id came from CGWindowList (no cached ref) rather than AX.
        """
        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementCreateApplication,
                kAXChildrenAttribute,
                kAXTitleAttribute,
            )
        except ImportError:
            return None
        app_el = AXUIElementCreateApplication(pid)
        children = _ax_attr(app_el, kAXChildrenAttribute)
        if not children:
            return None
        # children is an NSArray of AXUIElements (windows).
        n = children.count() if hasattr(children, "count") else 0
        # Prefer matching the real CGWindowID -- title text is ambiguous
        # when two windows of the same app share a title (or both lack one),
        # which otherwise always resolves to whichever window AX lists first.
        by_id = None
        title_fallback = None
        for i in range(n):
            win = children.objectAtIndex_(i)
            if _ax_cg_window_id(win) == cg_window_id:
                by_id = win
                break
            t = _ax_attr(win, kAXTitleAttribute)
            tstr = str(t) if t else ""
            if tstr and title and (tstr == title or title in tstr or tstr in title):
                if title_fallback is None:
                    title_fallback = win
            elif title_fallback is None and tstr:
                title_fallback = win
        best = by_id if by_id is not None else title_fallback
        return best

    def _ax_raise_window(self, pid: int, cg_window_id: int, title: str) -> bool:
        best = self._ax_find_window_ref(pid, cg_window_id, title)
        if best is None:
            return False
        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementPerformAction,
                kAXRaiseAction,
            )

            if AXUIElementPerformAction(best, kAXRaiseAction) != 0:
                return False
            _ax_set_focused(best)
            return True
        except Exception:
            return False

    def _ax_ref_for_window_id(self, window_id: int):
        """Resolve ``window_id`` to an AXUIElement window ref, caching it.

        Returns the cached ref from ``_ax_refs`` when one exists (the common
        case: the id was minted by ``_ax_windows``), otherwise resolves it
        via ``_ax_find_window_ref`` and caches the result so a later
        activate/close reuses it. Returns None when the window can't be
        found (e.g. a CGWindowList-only entry for an app whose AX tree is
        temporarily unreachable while something is fullscreen).
        """
        ref = self._ax_refs.get(window_id)
        if ref is not None:
            return ref
        pid = None
        title = None
        for w in self.list_windows():
            if w.window_id == window_id:
                pid = w.pid
                title = w.window_title
                break
        if pid is None:
            return None
        ref = self._ax_find_window_ref(pid, window_id, title)
        if ref is not None:
            self._ax_refs[window_id] = ref
        return ref

    def close_window(self, window_id: int) -> bool:
        """Close ``window_id`` via its AX close button (``kAXPressAction``).

        Resolves the window to an AXUIElement ref (cached or freshly
        resolved), fetches its ``kAXCloseButtonAttribute``, and presses it
        -- the same action a user performs clicking the traffic-light
        close button. Requires Accessibility permission (already needed for
        activation).
        """
        ref = self._ax_ref_for_window_id(window_id)
        if ref is None:
            return False
        try:
            from ApplicationServices import (  # type: ignore
                AXUIElementCopyAttributeValue,
                kAXCloseButtonAttribute,
                AXUIElementPerformAction,
                kAXPressAction,
            )

            err, btn = AXUIElementCopyAttributeValue(
                ref, kAXCloseButtonAttribute, None
            )
            if err != 0 or btn is None:
                return False
            AXUIElementPerformAction(btn, kAXPressAction)
            return True
        except Exception:
            return False
