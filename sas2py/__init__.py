"""sas2py — a SAS-to-Python (pandas) transpiler with reconciliation-driven validation.

Ingests an arbitrary SAS codebase and emits a 1:1 Python mirror whose output is
*data-equivalent* to the original SAS given the same inputs. See ``CLAUDE.md`` for
the full architecture (six stages, §3), the translation contract (§5), and
conventions (§9).

This package is the transpiler *engine*. The six stages live in
:mod:`sas2py.stages`; the cross-stage data contracts in :mod:`sas2py.models`; the
parquet-backed WORK/libname emulation in :mod:`sas2py.datastore`; and the
reconciliation comparator in :mod:`sas2py.reconcile`.

Status: Phase 0 scaffold — interfaces and docstrings only, no stage logic
(``CLAUDE.md`` §10).
"""

from __future__ import annotations

__version__ = "0.0.0"

__all__ = ["__version__"]
