"""Stage 5 — Validator: run each built step and reconcile it (CLAUDE.md §3.5, §2).

Runs each built step against the input data and compares its output dataset to the
reference SAS output, per the success criterion (§2). Validation is a **first-class
stage**: a step that runs cleanly but drops a BY-group is *not* validated. Emits a
:class:`~sas2py.models.ValidationReport` per step.

Consumes / produces
--------------------
- **Consumes:** :class:`~sas2py.models.TranslationUnit`s, the
  :class:`~sas2py.datastore.DataStore` (actual outputs in WORK, reference outputs
  in ``expected/``), and :class:`~sas2py.config.Tolerances`.
- **Produces:** :class:`~sas2py.models.ValidationReport`s written under
  ``output/validation/``; updates the :class:`~sas2py.models.Manifest`
  (``VALIDATED``/``FAILED``, lock-once-validated).

Pipeline placement
-------------------
Fifth stage. Delegates the actual comparison to :mod:`sas2py.reconcile`; its
failures drive the debugger (§3.6).

SAS-specific concerns (CLAUDE.md §2, §5)
----------------------------------------
- Comparison is order-insensitive and missing-value-/float-tolerance-aware — all
  delegated to :func:`sas2py.reconcile.reconcile`.
- A clean run never sets ``passed=True`` by itself; only reconciliation does
  (CLAUDE.md §2).
- ``runtime_error`` distinguishes "failed to run" from "ran but did not reconcile"
  so the debugger can choose its tactic (CLAUDE.md §3.6).
"""

from __future__ import annotations

from pathlib import Path

from sas2py.config import Config
from sas2py.datastore import DataStore
from sas2py.models import TranslationUnit, ValidationReport


def validate_unit(
    unit: TranslationUnit,
    store: DataStore,
    config: Config,
) -> ValidationReport:
    """Validate one translated step by reconciling its output with the reference.

    Reads the step's actual output from the WORK store and the corresponding
    reference dataset from ``expected/``, then calls
    :func:`sas2py.reconcile.reconcile`.

    Parameters
    ----------
    unit
        The translation unit to validate.
    store
        Parquet store exposing both WORK (actual) and ``expected/`` (reference)
        datasets.
    config
        Resolved configuration providing the reconciliation
        :class:`~sas2py.config.Tolerances`.

    Returns
    -------
    ValidationReport
        ``passed`` plus metrics and structured diffs; ``runtime_error`` set when
        the step itself could not be produced.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    Must treat a clean run that does not reconcile as a **failure** (CLAUDE.md §2)
    and preserve missing-value/float/CHAR semantics via the reconcile layer
    (CLAUDE.md §5).
    """
    raise NotImplementedError("# TODO(phase 4): fetch actual+expected, reconcile")


def validate_all(
    units: list[TranslationUnit],
    store: DataStore,
    config: Config,
) -> list[ValidationReport]:
    """Validate a set of translated steps and collect their reports.

    Parameters
    ----------
    units
        Translation units to validate (typically those just orchestrated).
    store
        Parquet store (actual + reference datasets).
    config
        Resolved configuration.

    Returns
    -------
    list[ValidationReport]
        One report per unit.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): map validate_unit over units")


def write_reports(reports: list[ValidationReport], output_dir: Path) -> Path:
    """Persist validation reports under ``output/validation/``.

    Parameters
    ----------
    reports
        Reports to serialize.
    output_dir
        ``paths.output`` directory (a ``validation/`` subdir is used).

    Returns
    -------
    Path
        Directory the reports were written to.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): serialize reports to JSON")
