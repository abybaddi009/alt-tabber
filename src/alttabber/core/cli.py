"""One-shot composable CLI: ``--dmenu``, ``--show <mode>``, ``--list <mode>``.

Runs without the resident daemon (and without touching the tray, desktop
entry, hotkey FIFO, or compositor keybinds). ``--show`` forwards to a live
daemon over the control socket when one is present so the hot path stays
warm; otherwise it shows a one-shot overlay in-process.
"""

from __future__ import annotations

import argparse
import json
import shlex
import sys
from pathlib import Path

from .config import Config, ConfigError, load_config
from .engine import (
    MODES,
    ProviderUnavailable,
    activate,
    build_providers,
    candidate_from_result,
    list_candidates,
    record_from_result,
)
from .mru import MRUTracker, WindowMRUTracker

CLI_FLAGS = (
    "--dmenu",
    "--mode",
    "--show",
    "--list",
    "--daemon",
    "--query",
    "--format",
    "--multi-select",
    "--sep",
    "--config",
    "--no-daemon",
    "--help",
    "-h",
    "--version",
)

_USAGE_EPILOG = """\
examples:
  printf 'alpha\\nbeta\\n' | alt-tabber --dmenu
  alt-tabber --show windows --format jsonl
  alt-tabber --list apps --query firefox --format jsonl
  alt-tabber --show apps --no-daemon
alt-tabber --mode notes --query draft --format jsonl
"""


def is_cli_invocation(argv: list[str]) -> bool:
    if not argv:
        return False
    for token in argv:
        if token in CLI_FLAGS:
            return True
        if token.split("=", 1)[0] in (
            "--show",
            "--list",
            "--mode",
            "--format",
            "--query",
            "--sep",
            "--config",
        ):
            return True
    return False


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="alt-tabber",
        description="Alt-Tabber switcher and launcher. With no command, starts "
        "the resident daemon (tray, hotkeys, overlays).",
        epilog=_USAGE_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--dmenu",
        action="store_true",
        help="read candidates from stdin, show a picker, print the selection",
    )
    group.add_argument(
        "--show",
        choices=MODES,
        metavar="MODE",
        help="show a selection overlay once (apps, windows, all)",
    )
    group.add_argument(
        "--list",
        choices=("apps", "windows", "modes"),
        metavar="MODE",
        help="print candidates or configured modes headlessly (no Qt, no overlay)",
    )
    group.add_argument(
        "--mode",
        metavar="MODE",
        help="run an external script mode (configured name or command)",
    )
    group.add_argument(
        "--daemon",
        action="store_true",
        help="start the resident app (default when no command is given)",
    )
    parser.add_argument("--query", default="", help="initial filter query")
    parser.add_argument(
        "--format",
        choices=("text", "jsonl"),
        default="text",
        help="output format (default: text)",
    )
    parser.add_argument(
        "--multi-select",
        action="store_true",
        help="dmenu/mode: allow selecting multiple entries (Shift+Enter marks)",
    )
    parser.add_argument(
        "--sep",
        default="\\n",
        help="input/output separator for dmenu (supports \\\\0, \\\\n, \\\\t)",
    )
    parser.add_argument(
        "--config", metavar="PATH", help="use an alternate config.toml"
    )
    parser.add_argument(
        "--no-daemon",
        action="store_true",
        help="for --show: never forward to a running daemon",
    )
    parser.add_argument("--version", action="version", version=_version())
    return parser


def _version() -> str:
    try:
        from importlib.metadata import version

        return f"alttabber {version('alttabber')}"
    except Exception:
        return "alttabber"


def _load_config(args) -> Config:
    if args.config:
        return load_config(Path(args.config).expanduser())
    return load_config()


def _parse_sep(raw: str) -> str:
    escapes = {"\\0": "\0", "\\n": "\n", "\\t": "\t", "\\r": "\r"}
    sep = escapes.get(raw, raw)
    return sep


def _print_record(record: dict, fmt: str) -> None:
    if fmt == "jsonl":
        print(json.dumps(record, ensure_ascii=False))
    else:
        value = record.get("label")
        if value is None:
            value = record.get("value", "")
        print(value)


def _print_selection_record(record: dict, fmt: str) -> None:
    _print_record(record, fmt)


def _maybe_apply_rules() -> None:
    if not sys.platform.startswith("linux"):
        return
    from ..platform.hyprland import available

    if not available():
        return
    try:
        from ..platform.hyprland import rules

        rules.apply_rules()
    except Exception:
        pass


def _ensure_qapp(cfg: Config) -> "object":
    from PySide6.QtWidgets import QApplication

    app = QApplication.instance()
    if app is None:
        QApplication.setDesktopFileName("alttabber")
        app = QApplication([sys.argv[0]])
        app.setApplicationName("Alt-Tabber")
        app.setQuitOnLastWindowClosed(False)
    from .theme import apply_app_appearance

    apply_app_appearance(cfg)
    return app


# ---------------------------------------------------------------------------
# --list (headless)
# ---------------------------------------------------------------------------


def run_list(args) -> int:
    cfg = _load_config(args)
    if args.list == "modes":
        for name, spec in cfg.modes.items():
            if args.format == "jsonl":
                print(
                    json.dumps(
                        {
                            "kind": "mode_def",
                            "name": name,
                            "command": list(spec.command),
                        },
                        ensure_ascii=False,
                    )
                )
            else:
                print(f"{name}\t{shlex.join(spec.command)}")
        return 0
    try:
        window_provider, app_provider = build_providers(cfg)
    except ProviderUnavailable as exc:
        print(f"alttabber: {exc}", file=sys.stderr)
        return 2
    mru = MRUTracker()
    wmru = WindowMRUTracker()
    try:
        candidates = list_candidates(
            args.list,
            args.query,
            window_provider,
            app_provider,
            mru=mru,
            wmru=wmru,
        )
    except Exception as exc:
        print(f"alttabber: could not list {args.list}: {exc}", file=sys.stderr)
        return 2
    for candidate in candidates:
        _print_candidate(candidate, args.format)
    return 0


def _print_candidate(candidate, fmt: str) -> None:
    if fmt == "jsonl":
        print(json.dumps(candidate.record(), ensure_ascii=False))
    else:
        print(candidate.label)


# ---------------------------------------------------------------------------
# --dmenu
# ---------------------------------------------------------------------------


def _read_dmenu_items(sep: str) -> list[str]:
    raw = sys.stdin.read()
    if not raw:
        return []
    parts = raw.split(sep)
    if parts and parts[-1] == "":
        parts.pop()
    items: list[str] = []
    for part in parts:
        if sep == "\n":
            part = part.rstrip("\r")
        if part == "":
            continue
        items.append(part)
    return items


def run_dmenu(args) -> int:
    sep = _parse_sep(args.sep)
    if not sep:
        print("alttabber: --sep must not be empty", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        print("alttabber: --dmenu expects candidates on stdin", file=sys.stderr)
        return 2
    items = _read_dmenu_items(sep)
    if not items:
        return 1
    cfg = _load_config(args)
    chosen = _run_picker(cfg, items, args)
    if chosen is None:
        return 1
    if args.format == "jsonl":
        for value in chosen:
            print(
                json.dumps({"kind": "dmenu", "value": value}, ensure_ascii=False)
            )
    else:
        sys.stdout.write(sep.join(chosen) + sep)
        sys.stdout.flush()
    return 0


def _run_picker(cfg: Config, items: list[str], args) -> list[str] | None:
    _ensure_qapp(cfg)
    from PySide6.QtCore import QTimer
    from .dmenu import PickerWindow

    _maybe_apply_rules()
    picker = PickerWindow(
        cfg,
        items,
        multi_select=bool(args.multi_select),
        query=args.query or "",
    )
    result: list[list[str] | None] = [None]

    def on_accepted(values) -> None:
        result[0] = list(values)
        QTimer.singleShot(0, app.quit)

    picker.accepted.connect(on_accepted)
    picker.cancelled.connect(lambda: QTimer.singleShot(0, app.quit))
    app = _qapp_ref()
    picker.show_picker()
    app.exec()
    picker.hide()
    return result[0]


def _qapp_ref():
    from PySide6.QtWidgets import QApplication

    return QApplication.instance()


# ---------------------------------------------------------------------------
# --show
# ---------------------------------------------------------------------------


def run_show(args) -> int:
    if not args.no_daemon and not args.config:
        from . import control

        response = control.request(
            {
                "cmd": "show",
                "mode": args.show,
                "query": args.query or "",
            },
            wait_timeout=None,
        )
        if response is not None:
            return _handle_control_response(response, args.format)
    cfg = _load_config(args)
    return _run_show_once(cfg, args.show, args.query or "", args.format)


def _handle_control_response(response: dict, fmt: str) -> int:
    if response.get("ok") and isinstance(response.get("selection"), dict):
        _print_selection_record(response["selection"], fmt)
        return 0
    if response.get("cancelled"):
        return 1
    error = response.get("error") or "daemon request failed"
    print(f"alttabber: {error}", file=sys.stderr)
    return 2


def _run_show_once(cfg: Config, mode: str, query: str, fmt: str) -> int:
    try:
        window_provider, app_provider = build_providers(cfg)
    except ProviderUnavailable as exc:
        print(f"alttabber: {exc}", file=sys.stderr)
        return 2

    _ensure_qapp(cfg)
    from PySide6.QtCore import QTimer
    from .palette import PaletteWindow

    _maybe_apply_rules()
    app = _qapp_ref()
    mru = MRUTracker()
    wmru = WindowMRUTracker()
    palette = PaletteWindow(cfg)
    palette.set_providers(window_provider, app_provider)
    palette.set_mru(mru, wmru)

    outcome: dict = {}

    def on_selected(result) -> None:
        if outcome:
            return
        candidate = candidate_from_result(result)
        ok = activate(candidate, window_provider, app_provider, mru=mru, wmru=wmru)
        outcome["record"] = record_from_result(result)
        outcome["activated"] = ok
        if (
            sys.platform == "darwin"
            and candidate.kind == "window"
            and candidate.window_id is not None
        ):
            # macOS can drop an activation that races the overlay teardown;
            # keep the event loop alive for the retry the resident path uses.
            from .activation import activate_window_reliably

            activate_window_reliably(window_provider, candidate.window_id)
            QTimer.singleShot(450, app.quit)
        else:
            QTimer.singleShot(0, app.quit)

    def on_dismissed() -> None:
        if outcome:
            return
        outcome["cancelled"] = True
        QTimer.singleShot(0, app.quit)

    palette.selection_made.connect(on_selected)
    palette.dismissed.connect(on_dismissed)
    palette.show_palette(initial_query=query, mode=mode)
    app.exec()
    palette.hide_palette()

    if "record" in outcome:
        _print_selection_record(outcome["record"], fmt)
        return 0
    return 1


# ---------------------------------------------------------------------------
# --mode (external script modes, NDJSON stdio)
# ---------------------------------------------------------------------------


def run_mode(args) -> int:
    cfg = _load_config(args)
    from .modes import ModeError, ModePickerWindow, ModeProcess, mode_record, resolve_mode

    try:
        spec = resolve_mode(cfg, args.mode)
    except ModeError as exc:
        print(f"alttabber: {exc}", file=sys.stderr)
        return 2
    sep = _parse_sep(args.sep)
    if not sep:
        print("alttabber: --sep must not be empty", file=sys.stderr)
        return 2
    _ensure_qapp(cfg)
    from PySide6.QtCore import QTimer

    _maybe_apply_rules()
    app = _qapp_ref()
    picker = ModePickerWindow(
        cfg,
        multi_select=bool(args.multi_select),
        query=args.query or "",
    )
    runner = ModeProcess(
        spec.name,
        spec.command,
        initial_query=args.query or "",
        multi_select=bool(args.multi_select),
    )
    outcome: dict = {}

    def on_items(items, filter_mode) -> None:
        if outcome:
            return
        picker.set_filter_mode(filter_mode)
        picker.set_entries(items)

    def on_failed(message: str) -> None:
        if outcome:
            return
        outcome["error"] = message
        picker.hide()
        QTimer.singleShot(0, app.quit)

    def on_chosen(selected) -> None:
        if outcome:
            return
        outcome["selected"] = list(selected)
        runner.activate(list(selected))

    def on_activation_finished(ok: bool, error: str) -> None:
        if "error" in outcome or outcome.get("cancelled"):
            return
        if outcome.get("activation_done"):
            return
        outcome["activation_done"] = True
        if not ok:
            outcome["error"] = error or "mode activation failed"
        QTimer.singleShot(0, app.quit)

    def on_cancel() -> None:
        if outcome:
            return
        outcome["cancelled"] = True
        runner.cancel()
        QTimer.singleShot(0, app.quit)

    picker.chosen.connect(on_chosen)
    picker.cancelled.connect(on_cancel)
    picker.query_changed.connect(runner.send_query)
    runner.items_updated.connect(on_items)
    runner.failed.connect(on_failed)
    runner.activation_finished.connect(on_activation_finished)

    runner.start()
    picker.show_picker()
    app.exec()
    picker.hide()
    runner.stop()

    if outcome.get("cancelled"):
        return 1
    if "error" in outcome:
        print(f"alttabber: {outcome['error']}", file=sys.stderr)
        return 2
    selected = outcome.get("selected") or []
    if not selected:
        return 1
    if args.format == "jsonl":
        for item in selected:
            print(
                json.dumps(mode_record(spec.name, item), ensure_ascii=False)
            )
    else:
        labels = [item.label for item in selected]
        sys.stdout.write(sep.join(labels) + sep)
        sys.stdout.flush()
    return 0


# ---------------------------------------------------------------------------
# entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.dmenu:
            return run_dmenu(args)
        if args.mode:
            return run_mode(args)
        if args.list:
            return run_list(args)
        if args.show:
            return run_show(args)
    except ConfigError as exc:
        print(f"alttabber: {exc}", file=sys.stderr)
        return 2
    if args.daemon:
        # __main__ never routes --daemon here; treat as usage mistake.
        parser.error("--daemon starts the resident app; run without a command")
    parser.print_help(sys.stderr)
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
