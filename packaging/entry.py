"""PyInstaller entry point: run the package as a module, not as a bare script."""

from __future__ import annotations

from alttabber.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
