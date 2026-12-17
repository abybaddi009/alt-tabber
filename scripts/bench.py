#!/usr/bin/env python3
"""Measure Alt-Tabber performance budgets and fail if any target is missed.

Run from the repo root::

    python scripts/bench.py [--json]

Budgets are intentionally generous enough for CI while still catching
regressions in the headless path and list/search latency.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

# name -> budget in milliseconds (lower is better)
BUDGETS: dict[str, float] = {
    "cli_help_cold_ms": 800.0,
    "cli_list_modes_cold_ms": 800.0,
    "picker_cold_ms": 1500.0,
    "engine_list_10k_unfiltered_ms": 60.0,
    "engine_query_10k_ms": 150.0,
    "filter_items_10k_ms": 100.0,
}


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(SRC) + (os.pathsep + existing if existing else "")
    return env


def _measure_cold(command: list[str], runs: int = 3) -> float:
    env = _subprocess_env()
    timings: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        proc = subprocess.run(
            command,
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            timeout=30,
        )
        timings.append((time.perf_counter() - started) * 1000.0)
        if proc.returncode != 0:
            raise RuntimeError(
                f"command failed ({proc.returncode}): {' '.join(command)}\n"
                f"{proc.stderr.decode('utf-8', 'replace')}"
            )
    return min(timings)


def _measure(fn, runs: int = 5) -> float:
    timings: list[float] = []
    for _ in range(runs):
        started = time.perf_counter()
        fn()
        timings.append((time.perf_counter() - started) * 1000.0)
    return statistics.median(timings)


def measure() -> dict[str, float]:
    from alttabber.backends.base import AppInfo, WindowInfo
    from alttabber.core.dmenu import filter_items
    from alttabber.core.engine import list_candidates

    class WindowProvider:
        def __init__(self) -> None:
            self.windows = [
                WindowInfo(
                    app_name=f"App{i % 50}",
                    window_title=f"Document {i} project notes",
                    window_id=i,
                    bundle_id=f"app{i % 50}",
                )
                for i in range(10_000)
            ]

        def list_windows(self):
            return self.windows

        def frontmost_window_id(self):
            return 0

    class AppProvider:
        def list_apps(self):
            return [AppInfo(name=f"Application {i}", bundle_id=f"a{i}") for i in range(500)]

    windows = WindowProvider()
    apps = AppProvider()

    results: dict[str, float] = {}
    results["cli_help_cold_ms"] = _measure_cold(
        [sys.executable, "-m", "alttabber", "--help"]
    )
    results["cli_list_modes_cold_ms"] = _measure_cold(
        [sys.executable, "-m", "alttabber", "--list", "modes"]
    )
    picker_code = (
        "from PySide6.QtWidgets import QApplication; app = QApplication([]); "
        "from alttabber.core.config import Config; "
        "from alttabber.core.dmenu import PickerWindow; "
        "PickerWindow(Config(), ['alpha', 'beta'])"
    )
    results["picker_cold_ms"] = _measure_cold(
        [sys.executable, "-c", picker_code]
    )
    results["engine_list_10k_unfiltered_ms"] = _measure(
        lambda: list_candidates(
            "windows", "", windows, apps, limit=50
        )
    )
    results["engine_query_10k_ms"] = _measure(
        lambda: list_candidates(
            "windows", "doc proj", windows, apps, limit=50
        )
    )
    labels = [w.window_title or w.app_name for w in windows.windows]
    results["filter_items_10k_ms"] = _measure(
        lambda: filter_items(labels, "doc proj")
    )
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    args = parser.parse_args(argv)
    results = measure()
    failures: list[str] = []
    for name, budget in BUDGETS.items():
        actual = results[name]
        if actual > budget:
            failures.append(f"{name}: {actual:.1f}ms > {budget:.0f}ms budget")
    if args.json:
        print(
            json.dumps(
                {
                    "results_ms": results,
                    "budgets_ms": BUDGETS,
                    "ok": not failures,
                    "failures": failures,
                },
                indent=2,
            )
        )
    else:
        for name, budget in BUDGETS.items():
            actual = results[name]
            status = "ok" if actual <= budget else "FAIL"
            print(f"{name:34s} {actual:8.1f} ms  budget {budget:7.0f} ms  {status}")
        for failure in failures:
            print(f"FAIL: {failure}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
