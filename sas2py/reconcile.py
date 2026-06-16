"""Dataset equivalence comparison — the reconciliation engine (CLAUDE.md §2).

Implements the project's **non-negotiable success criterion**: a translated step
is correct only if its output is *data-equivalent* to the reference SAS output —
same row set, same column set, compatible dtypes, equal values within float
tolerance, **order-insensitive**. "Runs without error" is not success.

Pipeline placement
-------------------
Called by the **validator** (§3.5) once per step, and indirectly by the
**debugger** (§3.6), which is driven by reconciliation failures (not merely
runtime exceptions). Pure comparison logic; performs no I/O (the validator hands
it already-loaded frames from :mod:`sas2py.datastore`).

SAS-specific concerns this comparison MUST encode (CLAUDE.md §5)
----------------------------------------------------------------
- **Missing values.** SAS numeric missing (``.`` and special missings ``.A``–
  ``.Z``) sort as the *smallest* value and are distinct from one another; a NaN
  in actual must reconcile with a SAS missing in expected only under the
  configured policy (``Tolerances.treat_missing_as_equal``). Character missing is
  the blank string.
- **Float comparison.** Compare within ``float_rtol``/``float_atol``; never use
  exact ``==`` on numerics. Account for SAS ROUND being half-away-from-zero with
  fuzzing, which can legitimately differ from naive Python rounding at the last
  digit (CLAUDE.md §5: ROUND).
- **Character width / case.** CHAR values are fixed-width, blank-padded; compare
  with trailing blanks stripped per ``strip_trailing_blanks`` and case sensitivity
  per ``case_sensitive_char`` (CLAUDE.md §5: char vars).
- **Order-insensitivity.** Row order is not significant (PROC SORT differences,
  BY-group emission order) — comparison is on the *set/multiset* of rows, so a
  canonical, missing-aware ordering must be applied before matching.
- **Dtype compatibility.** SAS has only NUM/CHAR; multiple pandas dtypes may map
  to the same SAS type. "Compatible" (not identical) dtypes pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sas2py.models import ReconciliationDiff

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

    from sas2py.config import Tolerances


@dataclass
class ReconciliationResult:
    """Outcome of comparing one actual dataset against its reference.

    A lightweight internal result (the validator wraps it into the §7
    :class:`~sas2py.models.ValidationReport`). Concrete fields, no logic.

    Attributes
    ----------
    passed
        ``True`` only if every equivalence dimension holds within tolerance
        (CLAUDE.md §2).
    metrics
        Summary numbers: row counts (actual/expected), matched/mismatched cells,
        max absolute and relative error observed, etc.
    diffs
        Structured differences explaining *why* it failed; empty when ``passed``.
    """

    passed: bool
    metrics: dict[str, object] = field(default_factory=dict)
    diffs: list[ReconciliationDiff] = field(default_factory=list)


def reconcile(
    actual: "pd.DataFrame",
    expected: "pd.DataFrame",
    tolerances: "Tolerances",
    *,
    key_columns: list[str] | None = None,
) -> ReconciliationResult:
    """Compare an actual output dataset against the reference SAS output.

    Applies all equivalence dimensions of CLAUDE.md §2 and returns a structured
    result. Comparison is **order-insensitive**: both frames are canonicalized
    (missing-aware sort) before matching, optionally keyed by ``key_columns`` for
    a stable, meaningful row pairing.

    Parameters
    ----------
    actual
        Output produced by the translated Python step (from the WORK store).
    expected
        Reference SAS output (from ``expected/``) — the reconciliation truth.
    tolerances
        Numeric tolerances and CHAR/missing comparison policy (see
        :class:`~sas2py.config.Tolerances`).
    key_columns
        Optional business-key columns used to pair rows; when ``None``, rows are
        matched as an order-insensitive multiset.

    Returns
    -------
    ReconciliationResult
        ``passed`` plus metrics and structured diffs.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    Must honor missing-value sort/equality, float tolerance, CHAR width/case, and
    dtype *compatibility* (not identity) — CLAUDE.md §5. The individual checks are
    factored into the helpers below so the debugger can report a specific failing
    dimension.
    """
    raise NotImplementedError("# TODO(phase 4): orchestrate the dimension checks")


def compare_column_sets(
    actual: "pd.DataFrame", expected: "pd.DataFrame"
) -> list[ReconciliationDiff]:
    """Check that both frames carry the same set of columns.

    Parameters
    ----------
    actual, expected
        Frames to compare (names only; values handled elsewhere).

    Returns
    -------
    list[ReconciliationDiff]
        ``COLUMN_SET`` diffs for missing/extra columns; empty if identical.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): symmetric column-name diff")


def compare_dtypes(
    actual: "pd.DataFrame", expected: "pd.DataFrame"
) -> list[ReconciliationDiff]:
    """Check dtype *compatibility* (not identity) per SAS NUM/CHAR mapping.

    Parameters
    ----------
    actual, expected
        Frames whose shared columns' dtypes are compared.

    Returns
    -------
    list[ReconciliationDiff]
        ``DTYPE`` diffs where an actual dtype is not compatible with the SAS type
        implied by the expected column (CLAUDE.md §5).

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): NUM/CHAR compatibility matrix")


def compare_rows(
    actual: "pd.DataFrame",
    expected: "pd.DataFrame",
    tolerances: "Tolerances",
    *,
    key_columns: list[str] | None = None,
) -> list[ReconciliationDiff]:
    """Compare the row sets and per-cell values, order-insensitively.

    Canonicalizes both frames with a missing-aware ordering, pairs rows (by
    ``key_columns`` when given, else as a multiset), then compares values with
    numeric tolerance and CHAR width/case policy.

    Parameters
    ----------
    actual, expected
        Frames to compare.
    tolerances
        Numeric tolerance and CHAR/missing policy.
    key_columns
        Optional keys for row pairing.

    Returns
    -------
    list[ReconciliationDiff]
        ``MISSING_ROWS`` / ``EXTRA_ROWS`` / ``ROW_COUNT`` / ``VALUE`` diffs with
        bounded examples.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): canonicalize, pair, compare values")


def values_equal(
    actual_value: object,
    expected_value: object,
    sas_type_is_num: bool,
    tolerances: "Tolerances",
) -> bool:
    """Compare a single cell under SAS-aware equality.

    The lowest-level primitive: numeric tolerance, missing-value policy, and CHAR
    trailing-blank/case rules all bottom out here (CLAUDE.md §5).

    Parameters
    ----------
    actual_value, expected_value
        The two cell values.
    sas_type_is_num
        ``True`` if the column is SAS NUM (tolerance comparison), ``False`` for
        CHAR (string policy comparison).
    tolerances
        Tolerance and CHAR/missing policy.

    Returns
    -------
    bool
        Whether the two values are equivalent.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 4): tolerance + missing + char policy")
