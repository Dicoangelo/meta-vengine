"""Module entrypoint for `python3 -m mlock`."""

from __future__ import annotations

from mlock.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
