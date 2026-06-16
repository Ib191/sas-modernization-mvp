"""The six pipeline stages (CLAUDE.md §3), in strict order.

Each stage consumes the artifacts of the prior ones:

1. :mod:`sas2py.stages.inventory`     → ``output/inventory.json``
2. :mod:`sas2py.stages.graph`         → ``output/graph.json`` + ``output/graph.mmd``
3. :mod:`sas2py.stages.translator`    → ``built/**/*.py``
4. :mod:`sas2py.stages.orchestrator`  → runs built steps in topo order
5. :mod:`sas2py.stages.validator`     → ``output/validation/*`` (ValidationReports)
6. :mod:`sas2py.stages.debugger`      → fixes non-running / non-reconciling units

The CLI (:mod:`sas2py.cli`) wires these together. Success is **reconciliation**,
not merely a clean run (CLAUDE.md §2).
"""

from __future__ import annotations

__all__: list[str] = []
