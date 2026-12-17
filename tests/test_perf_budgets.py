"""Enforce the performance budgets measured by scripts/bench.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_performance_budgets() -> None:
    proc = subprocess.run(
        [sys.executable, "scripts/bench.py", "--json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout
    data = json.loads(proc.stdout)
    assert data["ok"] is True
    budgets = data["budgets_ms"]
    results = data["results_ms"]
    assert set(results) == set(budgets)
    for name, budget in budgets.items():
        assert results[name] <= budget, f"{name}: {results[name]} > {budget}"
    # The remaining budgets are time/CPU, not memory; sanity-check units.
    assert all(value >= 0 for value in results.values())
