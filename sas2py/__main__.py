"""Unified dispatcher so ``python -m sas2py <stage> ...`` works (CLAUDE.md §8).

Delegates to :func:`sas2py.cli.main`, which routes to the per-stage commands.
"""

from __future__ import annotations

from sas2py.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
