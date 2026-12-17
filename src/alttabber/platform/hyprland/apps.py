"""Linux AppProvider: enumerate and launch XDG .desktop entries.

On Hyprland an "app" is identified by its window class (``class`` in
``hyprctl clients``), which usually equals the .desktop file id or the
entry's ``StartupWMClass``. This provider indexes both so icons and display
names resolve for running windows.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
from pathlib import Path

from ...backends.base import AppInfo, AppProvider

_APP_SUFFIX = ".desktop"
_FIELD_CODES = set("fFuUidDnNvcmk")


def _data_home() -> Path:
    env = os.environ.get("XDG_DATA_HOME")
    return Path(env) if env else Path.home() / ".local" / "share"


def _data_dirs() -> list[Path]:
    env = os.environ.get("XDG_DATA_DIRS")
    raw = env.split(":") if env else ["/usr/local/share", "/usr/share"]
    return [Path(p) for p in raw if p]


def _application_dirs() -> list[Path]:
    """Applications directories, user dir first (spec precedence order)."""
    dirs = [_data_home() / "applications"]
    dirs.extend(d / "applications" for d in _data_dirs())
    return dirs


def _current_desktops() -> set[str]:
    env = os.environ.get("XDG_CURRENT_DESKTOP", "")
    out = {part.strip().lower() for part in env.split(":") if part.strip()}
    out.add("hyprland")
    return out


def _unescape(value: str) -> str:
    """Decode the desktop-entry escapes (``\\s``, ``\\n``, ``\\\\``, …)."""
    out: list[str] = []
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and i + 1 < len(value):
            nxt = value[i + 1]
            out.append({"s": " ", "n": "\n", "t": "\t", "r": "\r"}.get(nxt, nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse_desktop_entry(path: Path) -> dict[str, str]:
    """Return the ``[Desktop Entry]`` group of a .desktop file as a mapping."""
    data: dict[str, str] = {}
    in_group = False
    try:
        text = path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return data
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            in_group = line == "[Desktop Entry]"
            continue
        if not in_group or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if "[" in key:  # localized key, e.g. Name[de]
            continue
        data[key] = _unescape(value.strip())
    return data


def expand_exec(exec_value: str, entry: dict[str, str], path: Path) -> list[str]:
    """Expand Exec field codes and split into an argv list."""
    tokens: list[str] = []
    # Split first so a quoted argument's spaces survive field-code handling.
    try:
        raw_tokens = shlex.split(exec_value)
    except ValueError:
        raw_tokens = exec_value.split()
    icon = entry.get("Icon", "")
    name = entry.get("Name", "")
    for token in raw_tokens:
        if token == "%%":
            tokens.append("%")
            continue
        if len(token) == 2 and token[0] == "%" and token[1] in _FIELD_CODES:
            code = token[1]
            if code == "i":
                if icon:
                    tokens.extend(["--icon", icon])
            elif code == "c":
                tokens.append(name)
            elif code == "k":
                tokens.append(str(path))
            # %f/%F/%u/%U/%d/%D/%n/%N/%v/%m expand to nothing here.
            continue
        if "%" in token:
            token = token.replace("%%", "%")
        tokens.append(token)
    return tokens


def _usable(entry: dict[str, str], desktops: set[str]) -> bool:
    if entry.get("Type", "Application") != "Application":
        return False
    if entry.get("Hidden", "").lower() == "true":
        return False
    if entry.get("NoDisplay", "").lower() == "true":
        return False
    only = entry.get("OnlyShowIn")
    if only and not ({p.strip().lower() for p in only.split(";") if p.strip()} & desktops):
        return False
    not_show = entry.get("NotShowIn")
    if not_show and ({p.strip().lower() for p in not_show.split(";") if p.strip()} & desktops):
        return False
    try_exec = entry.get("TryExec")
    if try_exec and not shutil.which(try_exec):
        return False
    if not expand_exec(entry.get("Exec", ""), entry, Path("/dev/null")):
        return False
    return True


class LinuxAppProvider(AppProvider):
    def __init__(self) -> None:
        self._apps_cache: list[AppInfo] | None = None
        self._by_key: dict[str, AppInfo] = {}
        self._icon_cache: dict[str, str | None] = {}
        self._desktops = _current_desktops()

    # ---- enumeration ----

    def list_apps(self) -> list[AppInfo]:
        if self._apps_cache is None:
            self._apps_cache = self._scan_apps()
            index: dict[str, AppInfo] = {}
            for app in self._apps_cache:
                for key in self._keys_for(app):
                    index.setdefault(key, app)
            self._by_key = index
        return self._apps_cache

    def _keys_for(self, app: AppInfo) -> list[str]:
        keys = [app.bundle_id, Path(app.bundle_path).stem]
        try:
            entry = parse_desktop_entry(Path(app.bundle_path))
        except Exception:
            entry = {}
        startup = entry.get("StartupWMClass", "")
        if startup:
            keys.append(startup)
        exec_value = entry.get("Exec", "")
        try:
            argv = expand_exec(exec_value, entry, Path(app.bundle_path))
        except Exception:
            argv = []
        if argv:
            keys.append(Path(argv[0]).name)
        return [k.lower() for k in keys if k]

    def _scan_apps(self) -> list[AppInfo]:
        seen_ids: set[str] = set()
        apps: list[AppInfo] = []
        for base in _application_dirs():
            if not base.is_dir():
                continue
            try:
                entries = sorted(base.rglob(f"*{_APP_SUFFIX}"))
            except OSError:
                continue
            for path in entries:
                if not path.is_file():
                    continue
                try:
                    rel = path.relative_to(base).as_posix()
                except ValueError:
                    rel = path.name
                file_id = rel.replace("/", "-")
                if file_id in seen_ids:
                    continue
                seen_ids.add(file_id)
                entry = parse_desktop_entry(path)
                if not _usable(entry, self._desktops):
                    continue
                name = entry.get("Name") or path.stem
                bundle_id = path.stem
                if bundle_id == "alttabber":
                    # Our own launcher entry: don't offer to start a second
                    # resident instance from the palette.
                    continue
                icon = self._resolve_icon(entry.get("Icon", ""))
                apps.append(
                    AppInfo(
                        name=name,
                        bundle_path=str(path),
                        bundle_id=bundle_id,
                        icon_path=icon,
                    )
                )
        apps.sort(key=lambda a: a.name.casefold())
        return apps

    # ---- lookups used by the window provider ----

    def icon_for_bundle_id(self, bundle_id: str) -> str | None:
        if not bundle_id:
            return None
        self.list_apps()
        app = self._by_key.get(bundle_id.lower())
        return app.icon_path if app else None

    def name_for_bundle_id(self, bundle_id: str) -> str | None:
        if not bundle_id:
            return None
        self.list_apps()
        app = self._by_key.get(bundle_id.lower())
        return app.name if app else None

    # ---- launching ----

    def launch(self, bundle_path: str) -> bool:
        path = Path(bundle_path)
        entry = parse_desktop_entry(path)
        argv = expand_exec(entry.get("Exec", ""), entry, path)
        if not argv:
            return False
        if entry.get("Terminal", "").lower() == "true":
            terminal = os.environ.get("TERMINAL", "")
            if not terminal:
                return False
            argv = [terminal, "-e", *argv]
        try:
            subprocess.Popen(
                argv,
                cwd=str(Path.home()),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return True
        except OSError:
            return False

    # ---- icons ----

    def _resolve_icon(self, icon: str) -> str | None:
        if not icon:
            return None
        if icon in self._icon_cache:
            return self._icon_cache[icon]
        resolved = self._find_icon(icon)
        self._icon_cache[icon] = resolved
        return resolved

    def _find_icon(self, icon: str) -> str | None:
        path = Path(icon)
        if path.is_absolute():
            return str(path) if path.is_file() else None
        bases = [
            _data_home() / "icons",
            Path.home() / ".icons",
        ]
        bases.extend(d / "icons" for d in _data_dirs())
        pixmaps = [_data_home() / "pixmaps"] + [d / "pixmaps" for d in _data_dirs()]
        sizes = ("128x128", "96x96", "64x64", "48x48", "256x256", "512x512", "scalable")
        for base in bases:
            if not base.is_dir():
                continue
            try:
                themes = [d for d in base.iterdir() if d.is_dir()]
            except OSError:
                continue
            # hicolor is the spec fallback; keep it first, then scan themes.
            themes.sort(key=lambda p: (p.name != "hicolor", p.name.casefold()))
            for theme in themes:
                for rel in ("apps",):
                    for size in sizes:
                        for ext in ("png", "svg", "xpm"):
                            candidate = theme / size / rel / f"{icon}.{ext}"
                            if candidate.is_file():
                                return str(candidate)
                        candidate = theme / size / f"{icon}.{ext}"
                        if candidate.is_file():
                            return str(candidate)
                for ext in ("png", "svg", "xpm"):
                    candidate = theme / "apps" / f"{icon}.{ext}"
                    if candidate.is_file():
                        return str(candidate)
        for base in pixmaps:
            for ext in ("png", "svg", "xpm"):
                candidate = base / f"{icon}.{ext}"
                if candidate.is_file():
                    return str(candidate)
        return None
