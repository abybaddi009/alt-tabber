#!/usr/bin/env python3
"""Minimal Alt-Tabber script mode (NDJSON protocol v1).

Configure in ~/.config/alttabber/config.toml:

    [modes.hello]
    command = ["python3", "/absolute/path/to/examples/modes/hello.py"]

Then run:

    alt-tabber --mode hello --format jsonl

Writes protocol lines to stdout and diagnostics to stderr. Stays alive so it
can answer ``query`` events and own the selected ``activate`` action.
"""

from __future__ import annotations

import json
import sys

ITEMS = [
    {"id": "alpha", "label": "Alpha", "detail": "first sample"},
    {"id": "beta", "label": "Beta", "detail": "second sample"},
    {"id": "gamma", "label": "Gamma", "detail": "third sample"},
]


def send(message: dict) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def matching(query: str) -> list[dict]:
    wanted = (query or "").lower()
    return [item for item in ITEMS if wanted in item["label"].lower()]


for line in sys.stdin:
    try:
        message = json.loads(line)
    except ValueError:
        send({"type": "error", "error": "invalid JSON"})
        break
    kind = message.get("type")
    if kind == "init":
        send({"type": "items", "filter": "mode", "items": matching(message.get("query", ""))})
    elif kind == "query":
        send(
            {
                "type": "items",
                "filter": "mode",
                "seq": message.get("seq"),
                "items": matching(message.get("query", "")),
            }
        )
    elif kind == "activate":
        print(f"hello: activated {message.get('selected')}", file=sys.stderr)
        send({"type": "result", "ok": True})
    elif kind == "cancel":
        break
