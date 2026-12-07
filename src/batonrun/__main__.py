"""Allow running via `python3 -m batonrun`."""
from __future__ import annotations

from batonrun.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
