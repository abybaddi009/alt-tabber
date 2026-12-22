"""Alt-Tabber application: resident Qt app wiring config, tray, and platform checks."""

from __future__ import annotations

import os
import sys
import time

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QPushButton, QVBoxLayout

from .config import Config, ConfigError, load_config
from .mru import MRUTracker, WindowMRUTracker
from .theme import apply_app_appearance
from .tray import TrayController


class PermissionDialog(QDialog):
    """First-run prompt guiding the user to grant a required permission."""

    def __init__(self, title: str, message: str, open_settings, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setModal(True)
        self._open_settings_cb = open_settings

        label = QLabel(message)
        label.setWordWrap(True)

        open_btn = QPushButton("Open System Settings…")
        open_btn.clicked.connect(self._open_settings)

        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)

        layout = QVBoxLayout(self)
        layout.addWidget(label)
        layout.addWidget(open_btn)
        layout.addWidget(close_btn)

    @Slot()
    def _open_settings(self) -> None:
        self._open_settings_cb()


class AltTabberApp(QObject):
    config_changed = Signal()

    def __init__(self, qt_app: QApplication) -> None:
        super().__init__()
        self.qt_app = qt_app
        self.config: Config = load_config()
        apply_app_appearance(self.config)
        self._tray: TrayController | None = None
        self._palette: PaletteWindow | None = None
        self._window_provider = None
        self._app_provider = None
        self._hotkey_provider = None
        self._mru: MRUTracker | None = None
        self._wmru: WindowMRUTracker | None = None
        self._app_switcher: SwitcherController | None = None
        self._window_switcher: SwitcherController | None = None
        self._focus_monitor = None
        self._previews = None
        self._providers_ready = False
        self._control = None
        self._control_pending = None

    def start(self) -> int:
        # Keep a hidden reference window so the app stays resident and can
        # present instant popups later (palette, switcher overlay).
        from PySide6.QtWidgets import QMainWindow
        from PySide6.QtGui import QIcon

        from .paths import logo_path

        logo = logo_path()
        if logo is not None:
            self.qt_app.setWindowIcon(QIcon(str(logo)))

        self._hidden = QMainWindow()
        self._hidden.hide()

        # Permission checks (macOS): Accessibility for hotkeys/activation,
        # Screen Recording for window titles.
        if sys.platform == "darwin":
            from ..platform.macos import accessibility

            if not accessibility.is_trusted():
                accessibility.prompt()
                PermissionDialog(
                    "Alt-Tabber needs Accessibility",
                    "Alt-Tabber requires Accessibility permission to read the window list,\n"
                    "activate windows, and listen for hotkeys.\n\n"
                    "Open System Settings → Privacy & Security → Accessibility,\n"
                    "enable Alt-Tabber (or your terminal), then restart Alt-Tabber.",
                    accessibility.open_system_settings,
                ).exec()

            if not accessibility.screen_recording_trusted():
                accessibility.prompt_screen_recording()
                PermissionDialog(
                    "Alt-Tabber needs Screen Recording",
                    "Alt-Tabber requires Screen Recording permission to read window\n"
                    "titles (macOS hides them from other apps otherwise).\n\n"
                    "Open System Settings → Privacy & Security → Screen Recording,\n"
                    "enable Alt-Tabber (or your terminal), then restart Alt-Tabber.",
                    accessibility.open_screen_recording_settings,
                ).exec()

        from .control_server import ControlServer

        # Single instance: a second resident launch cleanly shuts down the
        # previous daemon and takes over its socket, binds, and tray. When
        # systemd socket activation started us, systemd already enforces one
        # service instance.
        if not _systemd_activation_pending():
            takeover = self._takeover_existing()
            if takeover == "managed":
                print(
                    "alttabber: already running under systemd; use "
                    "'systemctl --user restart alttabber.service' to reload",
                    file=sys.stderr,
                )
                return 0
            if takeover == "failed":
                print(
                    "alttabber: another instance is still running; "
                    "could not take over",
                    file=sys.stderr,
                )
                return 1

        self._control = ControlServer(self._handle_control, parent=self)
        ok, error = self._control.start()
        if not ok:
            print(
                f"alttabber: control socket unavailable: {error}",
                file=sys.stderr,
            )
            self._control = None
            return 1

        # Build the pre-built palette window (hidden until the hotkey fires).
        self._build_palette()

        if self.config.show_tray:
            self._tray = TrayController(self.qt_app)
            self._tray.about_clicked.connect(self._on_about)
            self._tray.settings_clicked.connect(self._on_settings)
            self._tray.reload_clicked.connect(self._on_reload)
            self._tray.quit_clicked.connect(self.qt_app.quit)

            if not QSystemTrayIcon_isAvailable():
                print(
                    "Warning: no system tray available; Alt-Tabber will run headless.",
                    file=sys.stderr,
                )

        import signal

        for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            try:
                signal.signal(sig, lambda *_: self.qt_app.quit())
            except (ValueError, OSError):
                pass

        self.qt_app.aboutToQuit.connect(self._shutdown)
        return self.qt_app.exec()

    def _takeover_existing(self) -> str:
        """Handle an already-running resident instance.

        Returns ``"none"`` when no daemon is listening, ``"taken"`` when the
        previous unmanaged daemon shut down cleanly, ``"managed"`` when the
        live instance was started by systemd (use ``systemctl --user restart``
        instead of fighting the socket unit), or ``"failed"`` if it did not
        exit in time.
        """
        from . import control

        response = control.request({"cmd": "ping"}, wait_timeout=0.5)
        if response is None:
            return "none"
        if response.get("adopted"):
            return "managed"
        control.request({"cmd": "shutdown"}, wait_timeout=1.0)
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if control.request({"cmd": "ping"}, wait_timeout=0.2) is None:
                return "taken"
            time.sleep(0.05)
        return "failed"

    @Slot()
    def _shutdown(self) -> None:
        """Remove compositor-side bindings and rules before the app exits."""
        if self._focus_monitor is not None:
            try:
                self._focus_monitor.stop()
            except Exception:
                pass
            self._focus_monitor = None
        if self._previews is not None:
            try:
                self._previews.cancel()
            except Exception:
                pass
        if self._hotkey_provider is not None:
            try:
                self._hotkey_provider.stop()
            except Exception:
                pass
        if self._control is not None:
            try:
                self._control.stop()
            except Exception:
                pass
            self._control = None
        if sys.platform.startswith("linux"):
            try:
                from ..platform.hyprland import rules

                rules.clear_rules()
            except Exception:
                pass

    def _build_palette(self) -> None:
        from .palette import PaletteWindow
        from .previews import PreviewService

        from .engine import ProviderUnavailable, build_providers

        self._previews = PreviewService(
            enabled=self._previews_enabled,
            permitted=self._previews_permitted,
        )
        self._palette = PaletteWindow(self.config, preview_service=self._previews)
        self._palette.selection_made.connect(self._on_palette_selection)
        self._palette.dismissed.connect(self._on_palette_dismissed)

        try:
            self._window_provider, self._app_provider = build_providers(self.config)
        except ProviderUnavailable as exc:
            print(f"Warning: {exc}", file=sys.stderr)
            return

        if sys.platform == "darwin":
            from ..platform.macos.hotkeys import MacHotkeyProvider

            self._hotkey_provider = MacHotkeyProvider()
        elif sys.platform.startswith("linux"):
            from ..platform.hyprland import rules
            from ..platform.hyprland.hotkeys import HyprlandHotkeyProvider

            self._hotkey_provider = HyprlandHotkeyProvider(
                install_binds=self.config.hyprland.install_binds
            )
            rules.apply_rules()
        else:
            return

        self._providers_ready = True
        self._palette.set_providers(self._window_provider, self._app_provider)
        # Palette -> backend activation.
        self._palette.activate_window.connect(self._on_activate_window)
        self._palette.launch_app.connect(self._on_launch_app)
        self._palette.activate_app.connect(self._on_activate_app)

        # MRU tracking shared by palette + switchers. The per-window MRU
        # orders the expanded Alt+Tab by actual window focus recency.
        self._mru = MRUTracker()
        self._wmru = WindowMRUTracker()

        # Share the trackers with the palette so its window/app ordering
        # mirrors the switcher's MRU recency.
        self._palette.set_mru(self._mru, self._wmru)

        # Alt+Tab app switcher overlay.
        from .switcher import SwitcherController

        self._app_switcher = SwitcherController(
            self._window_provider, self._app_provider, self._mru,
            mode="apps", config=self.config, window_mru=self._wmru,
            preview_service=self._previews,
        )
        self._app_switcher.triggered.connect(self._palette.hide_palette)
        self._hotkey_provider.register_switcher(
            self.config.hotkeys.app_switcher, self._app_switcher
        )

        # Alt+` per-app window switcher overlay (reuses the same UI filtered
        # to the frontmost app's windows via AXUIElement).
        self._window_switcher = SwitcherController(
            self._window_provider, self._app_provider, self._mru,
            mode="windows", config=self.config, window_mru=self._wmru,
            preview_service=self._previews,
        )
        self._window_switcher.triggered.connect(self._palette.hide_palette)
        self._hotkey_provider.register_switcher(
            self.config.hotkeys.window_switcher, self._window_switcher
        )

        # Register the launcher hotkey. Hiding any open switcher overlay
        # when the palette opens avoids two overlays being visible at once.
        self._hotkey_provider.register(
            self.config.hotkeys.launcher, self._show_palette
        )
        try:
            self._hotkey_provider.start()
        except Exception as exc:  # e.g. a second instance owns the FIFO
            print(f"alttabber: could not start hotkeys: {exc}", file=sys.stderr)
            if self._tray is not None:
                self._tray.show_message("Alt-Tabber", f"Hotkeys unavailable: {exc}")
        self._ensure_focus_monitor()
        if self._previews_enabled():
            self._previews.capture_at_launch(
                self._window_provider, order=self._wmru.order
            )

    def _previews_enabled(self) -> bool:
        palette = getattr(self, "_palette", None)
        wants_palette = bool(
            palette is not None
            and hasattr(palette, "_wants_previews")
            and palette._wants_previews()
        )
        return wants_palette or bool(self.config.switcher.show_previews)

    @Slot()
    def _show_palette(self) -> None:
        if self._palette is None:
            return
        if self._palette.isVisible():
            self._palette.hide_palette()
            return
        self._hide_switcher_overlays()
        self._palette.show_palette()

    def _hide_switcher_overlays(self) -> None:
        if self._app_switcher is not None:
            self._app_switcher.overlay.hide()
        if self._window_switcher is not None:
            self._window_switcher.overlay.hide()

    # ---- control socket (Quickshell and CLI clients) ----

    def _handle_control(self, request: dict, respond) -> None:
        import os

        cmd = request.get("cmd")
        if cmd == "ping":
            control = getattr(self, "_control", None)
            respond(
                {
                    "ok": True,
                    "pid": os.getpid(),
                    "adopted": bool(getattr(control, "adopted", False)),
                }
            )
            return
        if cmd == "shutdown":
            # Reply first, then let the event loop quit cleanly so bind/rule
            # cleanup and socket unlink run. The next launch can take over.
            respond({"ok": True})
            from PySide6.QtCore import QTimer

            QTimer.singleShot(0, self.qt_app.quit)
            return
        if cmd != "show":
            respond({"ok": False, "error": f"unknown command: {cmd!r}"})
            return
        if not self._providers_ready or self._palette is None:
            respond({"ok": False, "error": "window/app providers unavailable"})
            return
        if self._control_pending is not None:
            respond({"ok": False, "error": "busy"})
            return
        mode = str(request.get("mode") or "all")
        if mode not in ("all", "apps", "windows"):
            respond({"ok": False, "error": f"unknown mode: {mode!r}"})
            return
        query = str(request.get("query") or "")
        self._control_pending = respond
        self._hide_switcher_overlays()
        self._palette.show_palette(initial_query=query, mode=mode)

    def _on_palette_selection(self, result) -> None:
        if self._control_pending is None:
            return
        from .engine import record_from_result

        respond = self._control_pending
        self._control_pending = None
        respond({"ok": True, "selection": record_from_result(result)})

    def _on_palette_dismissed(self) -> None:
        if self._control_pending is None:
            return
        respond = self._control_pending
        self._control_pending = None
        respond({"ok": False, "cancelled": True})

    def _overlays_visible(self) -> bool:
        """True while the palette or a switcher overlay is showing.

        The focus monitor skips polling while this is True so it doesn't
        record the palette's own activation (``show_palette`` calls
        ``activateWindow`` on itself) or a switcher overlay's transient
        raise as a focus change.
        """
        return (
            (self._palette is not None and self._palette.isVisible())
            or (
                self._app_switcher is not None
                and self._app_switcher.overlay.isVisible()
            )
            or (
                self._window_switcher is not None
                and self._window_switcher.overlay.isVisible()
            )
        )

    def _ensure_focus_monitor(self) -> None:
        """Start or stop the focus monitor to match ``config.monitor_focus``.

        Called once at the end of :meth:`_build_palette` and again on
        reload so a Settings toggle takes effect without a restart. The
        monitor polls the frontmost window/app and touches the shared MRU
        trackers so ordering reflects external activations (mouse clicks,
        native Cmd-Tab, Dock clicks) that bypass our activation slots.
        """
        if self._window_provider is None or self._mru is None or self._wmru is None:
            return
        if self.config.monitor_focus and self._focus_monitor is None:
            from .focus import FocusMonitor

            self._focus_monitor = FocusMonitor(
                self._window_provider,
                self._mru,
                self._wmru,
                should_skip=self._overlays_visible,
                on_window_focus=self._on_window_focus,
            )
            self._focus_monitor.start()
        elif not self.config.monitor_focus and self._focus_monitor is not None:
            self._focus_monitor.stop()
            self._focus_monitor = None

    def _previews_permitted(self) -> bool:
        if self._window_provider is None:
            return False
        try:
            return bool(self._window_provider.previews_permitted())
        except Exception:
            return False

    def _on_window_focus(self, window_id: int) -> None:
        if self._previews is not None and self._window_provider is not None:
            self._previews.request_background(self._window_provider, window_id)

    @Slot(int)
    def _on_activate_window(self, window_id: int) -> None:
        if self._window_provider is not None:
            from .activation import activate_window_reliably

            activate_window_reliably(self._window_provider, window_id)
            if self._wmru is not None:
                self._wmru.touch(window_id)
            if self._mru is not None:
                for w in self._window_provider.list_windows():
                    if w.window_id == window_id:
                        self._mru.touch(w.bundle_id or w.app_name)
                        break

    @Slot(str)
    def _on_launch_app(self, bundle_path: str) -> None:
        if self._app_provider is not None:
            self._app_provider.launch(bundle_path)

    @Slot(str)
    def _on_activate_app(self, bundle_id: str) -> None:
        if self._window_provider is not None:
            self._window_provider.activate_app(bundle_id)
        if self._mru is not None:
            self._mru.touch(bundle_id)

    @Slot()
    def _on_settings(self) -> None:
        from .settings import SettingsDialog

        dlg = SettingsDialog(self.config, parent=self._hidden)
        dlg.reloaded.connect(self._on_reload)
        dlg.exec()

    @Slot()
    def _on_about(self) -> None:
        from .settings import SettingsDialog

        dlg = SettingsDialog(self.config, parent=self._hidden)
        # Open on the About section.
        about_index = 3
        if hasattr(dlg, "_sidebar"):
            dlg._sidebar.setCurrentRow(about_index)
        dlg.exec()

    @Slot()
    def _on_reload(self) -> None:
        old_launch = self.config.hotkeys.launcher
        old_switch = self.config.hotkeys.app_switcher
        old_win = self.config.hotkeys.window_switcher
        try:
            self.config = load_config()
        except ConfigError as exc:
            print(f"alttabber: could not reload config: {exc}", file=sys.stderr)
            if self._tray is not None:
                self._tray.show_message(
                    "Alt-Tabber", f"Config reload failed: {exc}"
                )
            return
        apply_app_appearance(self.config)
        if self._hotkey_provider is not None and self._palette is not None:
            if self.config.hotkeys.launcher != old_launch:
                try:
                    self._hotkey_provider.unregister(old_launch)
                except Exception:
                    pass
                self._hotkey_provider.register(
                    self.config.hotkeys.launcher, self._show_palette
                )
            if self.config.hotkeys.app_switcher != old_switch and self._app_switcher is not None:
                try:
                    self._hotkey_provider.unregister(old_switch)
                except Exception:
                    pass
                self._hotkey_provider.register_switcher(
                    self.config.hotkeys.app_switcher, self._app_switcher
                )
            if self.config.hotkeys.window_switcher != old_win and self._window_switcher is not None:
                try:
                    self._hotkey_provider.unregister(old_win)
                except Exception:
                    pass
                self._hotkey_provider.register_switcher(
                    self.config.hotkeys.window_switcher, self._window_switcher
                )
        self._palette.config = self.config if self._palette else None
        if self._app_switcher is not None:
            self._app_switcher.config = self.config
        if self._window_switcher is not None:
            self._window_switcher.config = self.config
        if self._window_provider is not None and hasattr(
            self._window_provider, "set_excluded_titles"
        ):
            self._window_provider.set_excluded_titles(self.config.excluded_window_titles)
        self.config_changed.emit()
        self._ensure_focus_monitor()
        if self._tray is not None:
            self._tray.show_message("Alt-Tabber", "Configuration reloaded.")


def _systemd_activation_pending() -> bool:
    """True when systemd passed us its listening socket via LISTEN_FDS."""
    try:
        return (
            int(os.environ.get("LISTEN_PID", "0")) == os.getpid()
            and int(os.environ.get("LISTEN_FDS", "0")) > 0
        )
    except ValueError:
        return False


def QSystemTrayIcon_isAvailable() -> bool:
    from PySide6.QtWidgets import QSystemTrayIcon

    return QSystemTrayIcon.isSystemTrayAvailable()
