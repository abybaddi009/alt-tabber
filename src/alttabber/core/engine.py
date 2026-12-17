"""Headless selection engine: providers, mode listings, activation, records.

Shared by the resident app, the one-shot CLI (``--list`` / ``--show``), the
``--dmenu`` picker and the Quickshell control socket. This module imports no
Qt so ``alttabber --list`` stays fast and usable without a display.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .config import Config
from .matcher import Result, score_text

if TYPE_CHECKING:  # pragma: no cover
    from ..backends.base import AppInfo, AppProvider, WindowInfo, WindowProvider

MODES = ("all", "apps", "windows")
_MATCH_FLOOR = 30.0


class ProviderUnavailable(RuntimeError):
    """No usable window/app provider for this session."""


@dataclass
class Candidate:
    kind: str  # "window" | "app" | "dmenu"
    id: int | str
    label: str
    detail: str = ""
    icon: str | None = None
    window_id: int | None = None
    bundle_id: str | None = None
    bundle_path: str | None = None
    app_name: str | None = None
    value: str | None = None  # raw dmenu line

    def record(self) -> dict:
        """Machine-readable selection record (JSON-serializable)."""
        rec: dict = {"kind": self.kind, "id": self.id, "label": self.label}
        if self.detail:
            rec["detail"] = self.detail
        if self.icon:
            rec["icon"] = self.icon
        if self.kind == "window":
            rec["window_id"] = self.window_id
            if self.app_name:
                rec["app"] = self.app_name
            if self.bundle_id:
                rec["app_id"] = self.bundle_id
        elif self.kind == "app":
            if self.bundle_id:
                rec["app_id"] = self.bundle_id
            if self.bundle_path:
                rec["path"] = self.bundle_path
        elif self.kind == "dmenu" and self.value is not None:
            rec["value"] = self.value
        return rec


def build_providers(config: Config) -> tuple["WindowProvider", "AppProvider"]:
    """Construct platform providers or raise :class:`ProviderUnavailable`."""
    if sys.platform == "darwin":
        from ..platform.macos.apps import MacAppProvider
        from ..platform.macos.windows import MacWindowProvider

        window = MacWindowProvider()
        window.set_excluded_titles(config.excluded_window_titles)
        return window, MacAppProvider()
    if sys.platform.startswith("linux"):
        from ..platform.hyprland import available

        if not available():
            raise ProviderUnavailable(
                "Alt-Tabber on Linux requires Hyprland "
                "(HYPRLAND_INSTANCE_SIGNATURE and hyprctl)."
            )
        from ..platform.hyprland.apps import LinuxAppProvider
        from ..platform.hyprland.windows import HyprlandWindowProvider

        app = LinuxAppProvider()
        window = HyprlandWindowProvider(name_for_class=app.name_for_bundle_id)
        window.set_excluded_titles(config.excluded_window_titles)
        return window, app
    raise ProviderUnavailable(f"no platform backends for {sys.platform!r} yet.")


def app_key(app: "AppInfo") -> str:
    return app.bundle_id or app.name


def order_windows_by_mru(
    windows: list["WindowInfo"],
    wmru,
    frontmost_id: int | None = None,
) -> list["WindowInfo"]:
    """Order windows by persisted MRU, with the focused window first."""
    if not windows:
        return windows
    by_id = {w.window_id: w for w in windows}
    ids = [w.window_id for w in windows]
    if wmru is not None:
        ids = wmru.order(ids)
    if frontmost_id is not None and frontmost_id in by_id:
        ids = [frontmost_id] + [wid for wid in ids if wid != frontmost_id]
    return [by_id[wid] for wid in ids if wid in by_id]


def order_apps_by_mru(apps: list["AppInfo"], mru) -> list["AppInfo"]:
    if not apps:
        return apps
    if mru is None:
        return sorted(apps, key=lambda a: a.name.casefold())
    keys = [app_key(a) for a in apps]
    ordered = mru.order(keys)
    by_key = {app_key(a): a for a in apps}
    return [by_key[k] for k in ordered if k in by_key]


def candidate_from_window(w: "WindowInfo") -> Candidate:
    label = w.window_title or w.app_name
    detail = w.app_name + (" (minimized)" if w.is_minimized else "")
    return Candidate(
        kind="window",
        id=w.window_id,
        label=label,
        detail=detail,
        window_id=w.window_id,
        bundle_id=w.bundle_id,
        app_name=w.app_name,
    )


def candidate_from_app(a: "AppInfo") -> Candidate:
    return Candidate(
        kind="app",
        id=a.bundle_id or a.name,
        label=a.name,
        detail="Application",
        icon=a.icon_path,
        bundle_id=a.bundle_id,
        bundle_path=a.bundle_path,
        app_name=a.name,
    )


def list_candidates(
    mode: str,
    query: str,
    window_provider: "WindowProvider",
    app_provider: "AppProvider",
    mru=None,
    wmru=None,
    limit: int | None = None,
) -> list[Candidate]:
    """List windows or installed apps, optionally fuzzy-filtered."""
    q = (query or "").strip().lower()
    candidates: list[Candidate] = []

    if mode == "windows":
        windows = window_provider.list_windows()
        frontmost = None
        try:
            frontmost = window_provider.frontmost_window_id()
        except Exception:
            frontmost = None
        ordered = order_windows_by_mru(windows, wmru, frontmost)
        scored: list[tuple[float, Candidate]] = []
        for w in ordered:
            fields = [w.app_name.lower()]
            if w.window_title and w.window_title != w.app_name:
                fields.append(w.window_title.lower())
            score = score_text(q, fields) if q else 0.0
            if q and score < _MATCH_FLOOR:
                continue
            scored.append((score, candidate_from_window(w)))
        if q:
            scored.sort(key=lambda pair: pair[0], reverse=True)
        candidates = [c for _score, c in scored]
    elif mode == "apps":
        apps = app_provider.list_apps()
        ordered = order_apps_by_mru(apps, mru)
        scored = []
        for a in ordered:
            score = score_text(q, [a.name.lower()]) if q else 0.0
            if q and score < _MATCH_FLOOR:
                continue
            scored.append((score, candidate_from_app(a)))
        if q:
            scored.sort(key=lambda pair: pair[0], reverse=True)
        candidates = [c for _score, c in scored]
    else:
        raise ValueError(f"unknown mode: {mode!r}")

    if limit is not None:
        candidates = candidates[:limit]
    return candidates


def candidate_from_result(r: Result) -> Candidate:
    """Convert a palette :class:`Result` back into an actionable candidate."""
    if r.is_window:
        return Candidate(
            kind="window",
            id=r.window_id if r.window_id is not None else 0,
            label=r.name,
            detail=r.subtitle,
            icon=r.icon_path,
            window_id=r.window_id,
            bundle_id=r.bundle_id,
            app_name=r.app_name,
        )
    return Candidate(
        kind="app",
        id=r.bundle_id or r.name,
        label=r.name,
        detail=r.subtitle,
        icon=r.icon_path,
        bundle_id=r.bundle_id,
        bundle_path=r.bundle_path,
        app_name=r.app_name,
    )


def record_from_result(r: Result) -> dict:
    """Selection record for a palette :class:`Result`."""
    if r.is_window:
        rec: dict = {
            "kind": "window",
            "id": r.window_id,
            "label": r.name,
            "window_id": r.window_id,
        }
        if r.subtitle:
            rec["detail"] = r.subtitle
        if r.app_name:
            rec["app"] = r.app_name
        if r.bundle_id:
            rec["app_id"] = r.bundle_id
        return rec
    rec = {
        "kind": "app",
        "id": r.bundle_id or r.name,
        "label": r.name,
    }
    if r.subtitle:
        rec["detail"] = r.subtitle
    if r.bundle_id:
        rec["app_id"] = r.bundle_id
    if r.bundle_path:
        rec["path"] = r.bundle_path
    if r.icon_path:
        rec["icon"] = r.icon_path
    return rec


def activate(
    candidate: Candidate,
    window_provider: "WindowProvider",
    app_provider: "AppProvider",
    mru=None,
    wmru=None,
) -> bool:
    """Perform a candidate's action and update MRU trackers."""
    if candidate.kind == "window" and candidate.window_id is not None:
        ok = window_provider.activate_window(candidate.window_id)
        if ok:
            if wmru is not None:
                wmru.touch(candidate.window_id)
            if mru is not None:
                mru.touch(candidate.bundle_id or candidate.app_name or "")
        return bool(ok)
    if candidate.kind == "app":
        if candidate.bundle_path:
            ok = bool(app_provider.launch(candidate.bundle_path))
        elif candidate.bundle_id:
            ok = bool(window_provider.activate_app(candidate.bundle_id))
            if ok and mru is not None:
                mru.touch(candidate.bundle_id)
        else:
            ok = False
        return ok
    return False
