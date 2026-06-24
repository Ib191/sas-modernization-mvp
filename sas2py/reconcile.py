"""Dataset equivalence comparison — the reconciliation engine (CLAUDE.md §2).

Implements the project's **non-negotiable success criterion**: a translated step
is correct only if its output is *data-equivalent* to the reference SAS output —
same row set, same column set, compatible dtypes, equal values within float
tolerance, **order-insensitive**. "Runs without error" is not success.

Aesthetic vs analytic
---------------------
Not every difference is a failure. A difference is **aesthetic** when the data is
equivalent but merely *presented* differently — rows in a different order, columns
in a different order, or a same-SAS-family dtype representation change (``int64`` vs
``float64`` for the same numbers). Aesthetic diffs keep the dataset *passing* but
are still recorded, so the lessons-learned feedback loop can steer the next run to
an exact match. Every other diff (missing/extra rows, missing/extra columns,
incompatible dtype, out-of-tolerance value) is **analytic** and fails the dataset.

Pipeline placement
-------------------
Called by the **validator** (§3.5) once per step, and indirectly by the
**debugger** (§3.6), which is driven by reconciliation failures (not merely
runtime exceptions). Pure comparison logic; performs no I/O (the validator hands
it already-loaded frames from :mod:`sas2py.datastore`).

SAS-specific concerns this comparison MUST encode (CLAUDE.md §5)
----------------------------------------------------------------
- **Missing values.** SAS numeric missing (``.`` and special missings ``.A``–
  ``.Z``) sort as the *smallest* value; a NaN in actual reconciles with a SAS
  missing in expected only under the configured policy
  (``Tolerances.treat_missing_as_equal``). Character missing is the blank string.
  Canonical ordering uses ``na_position="first"`` to honor the smallest-value sort.
- **Float comparison.** Compare within ``float_rtol``/``float_atol``; never exact
  ``==`` on numerics. Accounts for SAS ROUND being half-away-from-zero with fuzzing,
  which can legitimately differ from naive Python rounding at the last digit.
- **Character width / case.** CHAR values are fixed-width, blank-padded; compared
  with trailing blanks stripped per ``strip_trailing_blanks`` and case sensitivity
  per ``case_sensitive_char``.
- **Order-insensitivity.** Row order is not significant — comparison is on the
  multiset of rows after a canonical, missing-aware ordering.
- **Dtype compatibility.** SAS has only NUM/CHAR; multiple pandas dtypes may map to
  the same SAS type. "Compatible" (not identical) dtypes pass.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from sas2py.models import (
    SEVERITY_AESTHETIC,
    SEVERITY_ANALYTIC,
    DiffKind,
    ReconciliationDiff,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    import numpy as np
    import pandas as pd

    from sas2py.config import Tolerances

# Maximum number of example rows/values attached to any single diff (keeps reports
# bounded and human-triageable).
_MAX_EXAMPLES: int = 5


@dataclass
class ReconciliationResult:
    """Outcome of comparing one actual dataset against its reference.

    A lightweight internal result (the validator wraps it into the §7
    :class:`~sas2py.models.ValidationReport`).

    Attributes
    ----------
    passed
        ``True`` only if no diff is *analytic* (aesthetic diffs still pass —
        CLAUDE.md §2).
    metrics
        Summary numbers: row counts (actual/expected), column counts, aesthetic vs
        analytic diff counts, max absolute/relative numeric error observed.
    diffs
        Structured differences (both aesthetic and analytic); empty when the frames
        are byte-for-byte equivalent.
    """

    passed: bool
    metrics: dict[str, object] = field(default_factory=dict)
    diffs: list[ReconciliationDiff] = field(default_factory=list)


# ---------------------------------------------------------------------------
# SAS-family classification (NUM / CHAR / DATETIME)
# ---------------------------------------------------------------------------


def _compare_mode(series: "pd.Series") -> str:
    """Value-comparison mode for a column: ``"num"``, ``"datetime"`` or ``"char"``.

    Decided from the *expected* (ground-truth) column so a numeric reference still
    compares numerically even when the actual side is, e.g., numeric-as-string.
    """
    import pandas as pd
    from pandas.api import types as pdt

    if pdt.is_bool_dtype(series) or pdt.is_numeric_dtype(series):
        return "num"
    if pdt.is_datetime64_any_dtype(series):
        return "datetime"
    return "char"


def _sas_family(series: "pd.Series") -> str:
    """Map a column to its SAS type family for compatibility checks."""
    mode = _compare_mode(series)
    if mode == "num":
        return "NUM"
    if mode == "datetime":
        return "DATETIME"
    return "CHAR"


# ---------------------------------------------------------------------------
# Cell-level equality (the lowest-level primitive — everything bottoms out here)
# ---------------------------------------------------------------------------


def values_equal(
    actual_value: object,
    expected_value: object,
    sas_type_is_num: bool,
    tolerances: "Tolerances",
) -> bool:
    """Compare a single cell under SAS-aware equality (CLAUDE.md §5).

    Parameters
    ----------
    actual_value, expected_value
        The two cell values.
    sas_type_is_num
        ``True`` for a SAS NUM column (numeric tolerance comparison), ``False`` for
        CHAR (trailing-blank / case policy comparison).
    tolerances
        Tolerance and CHAR/missing policy.

    Returns
    -------
    bool
        Whether the two values are equivalent.
    """
    import math

    import pandas as pd

    a_missing = _is_missing(actual_value)
    e_missing = _is_missing(expected_value)
    if a_missing or e_missing:
        if a_missing and e_missing:
            return bool(tolerances.treat_missing_as_equal)
        return False

    if sas_type_is_num:
        try:
            a = float(actual_value)  # type: ignore[arg-type]
            e = float(expected_value)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return str(actual_value) == str(expected_value)
        if math.isnan(a) or math.isnan(e):
            return a_missing == e_missing
        return abs(a - e) <= (tolerances.float_atol + tolerances.float_rtol * abs(e))

    return _norm_char(actual_value, tolerances) == _norm_char(expected_value, tolerances)


def _is_missing(value: object) -> bool:
    """Whether a scalar is a SAS/pandas missing value (NaN/NaT/None/blank string)."""
    import pandas as pd

    try:
        if value is None or (isinstance(value, float) and value != value):
            return True
        result = pd.isna(value)
    except (TypeError, ValueError):  # pragma: no cover - non-scalar guard
        return False
    if isinstance(result, bool):
        if result:
            return True
    if isinstance(value, str) and value.strip() == "":
        return True
    return False


def _norm_char(value: object, tolerances: "Tolerances") -> str:
    """Normalize a CHAR value per the trailing-blank / case policy."""
    s = "" if value is None else str(value)
    if tolerances.strip_trailing_blanks:
        s = s.rstrip()
    if not tolerances.case_sensitive_char:
        s = s.casefold()
    return s


# ---------------------------------------------------------------------------
# Column-set / dtype comparisons
# ---------------------------------------------------------------------------


def compare_column_sets(
    actual: "pd.DataFrame", expected: "pd.DataFrame"
) -> list[ReconciliationDiff]:
    """Check both frames carry the same set (and note differing order) of columns.

    A differing *membership* is analytic ``COLUMN_SET``; the same membership in a
    different *order* is aesthetic ``COLUMN_ORDER``.
    """
    a_cols = list(actual.columns)
    e_cols = list(expected.columns)
    missing = [c for c in e_cols if c not in set(a_cols)]
    extra = [c for c in a_cols if c not in set(e_cols)]
    if missing or extra:
        return [
            ReconciliationDiff(
                kind=DiffKind.COLUMN_SET,
                severity=SEVERITY_ANALYTIC,
                detail={"missing_in_actual": missing, "extra_in_actual": extra},
            )
        ]
    if a_cols != e_cols:
        return [
            ReconciliationDiff(
                kind=DiffKind.COLUMN_ORDER,
                severity=SEVERITY_AESTHETIC,
                detail={"actual_order": a_cols, "expected_order": e_cols},
            )
        ]
    return []


def compare_dtypes(
    actual: "pd.DataFrame", expected: "pd.DataFrame"
) -> list[ReconciliationDiff]:
    """Check dtype *compatibility* (not identity) per the SAS NUM/CHAR mapping.

    Same SAS family with a different pandas dtype (e.g. ``int64`` vs ``float64``) is
    an aesthetic representation diff; a family mismatch (NUM vs CHAR vs DATETIME) is
    analytic.
    """
    diffs: list[ReconciliationDiff] = []
    for col in expected.columns:
        if col not in actual.columns:
            continue
        fam_a = _sas_family(actual[col])
        fam_e = _sas_family(expected[col])
        if fam_a != fam_e:
            diffs.append(
                ReconciliationDiff(
                    kind=DiffKind.DTYPE,
                    column=col,
                    severity=SEVERITY_ANALYTIC,
                    detail={
                        "actual_dtype": str(actual[col].dtype),
                        "expected_dtype": str(expected[col].dtype),
                        "actual_sas": fam_a,
                        "expected_sas": fam_e,
                    },
                )
            )
        elif str(actual[col].dtype) != str(expected[col].dtype):
            diffs.append(
                ReconciliationDiff(
                    kind=DiffKind.DTYPE,
                    column=col,
                    severity=SEVERITY_AESTHETIC,
                    detail={
                        "actual_dtype": str(actual[col].dtype),
                        "expected_dtype": str(expected[col].dtype),
                        "sas_family": fam_e,
                    },
                )
            )
    return diffs


# ---------------------------------------------------------------------------
# Row / value comparison (order-insensitive)
# ---------------------------------------------------------------------------


def compare_rows(
    actual: "pd.DataFrame",
    expected: "pd.DataFrame",
    tolerances: "Tolerances",
    *,
    key_columns: list[str] | None = None,
) -> list[ReconciliationDiff]:
    """Compare the row sets and per-cell values, order-insensitively.

    Restricts to the shared columns, normalizes CHAR per policy, then:

    1. if the frames are already cell-equal *in order* → no diff;
    2. else if equal after a missing-aware canonical sort → aesthetic ``ROW_ORDER``;
    3. else report real divergence: ``ROW_COUNT`` + ``MISSING_ROWS``/``EXTRA_ROWS``
       when membership differs, and per-column ``VALUE`` diffs when same-size rows
       diverge in place.
    """
    import pandas as pd

    shared = [c for c in expected.columns if c in set(actual.columns)]
    if not shared:
        return []

    a = actual[shared].reset_index(drop=True)
    e = expected[shared].reset_index(drop=True)
    modes = {c: _compare_mode(e[c]) for c in shared}

    a_norm = _normalize_frame(a, modes, tolerances)
    e_norm = _normalize_frame(e, modes, tolerances)

    # 1. ordered equality.
    if len(a) == len(e) and _frames_equal(a_norm, e_norm, modes, tolerances):
        return []

    # 2. order-only difference.
    a_sorted, a_perm = _canonical_sort(a_norm)
    e_sorted, e_perm = _canonical_sort(e_norm)
    if len(a) == len(e) and _frames_equal(a_sorted, e_sorted, modes, tolerances):
        return [
            ReconciliationDiff(
                kind=DiffKind.ROW_ORDER,
                severity=SEVERITY_AESTHETIC,
                detail={"rows": int(len(a))},
            )
        ]

    # 3. real divergence. With equal row counts we report in-place VALUE diffs
    # (rows pair positionally after the canonical sort); with differing counts we
    # report row membership (MISSING_ROWS / EXTRA_ROWS), where positional value
    # pairing would be meaningless.
    diffs: list[ReconciliationDiff] = []
    if len(a) == len(e):
        diffs.extend(
            _value_diffs(a_sorted, e_sorted, a_perm, e_perm, a, e, modes, tolerances)
        )
    else:
        diffs.append(
            ReconciliationDiff(
                kind=DiffKind.ROW_COUNT,
                severity=SEVERITY_ANALYTIC,
                detail={"actual": int(len(a)), "expected": int(len(e))},
            )
        )
        diffs.extend(_membership_diffs(a_norm, e_norm, a, e, modes, tolerances))
    return diffs


def _normalize_frame(
    df: "pd.DataFrame", modes: dict[str, str], tolerances: "Tolerances"
) -> "pd.DataFrame":
    """Return a copy with CHAR columns normalized for comparison/ordering."""
    out = df.copy()
    for col, mode in modes.items():
        if mode == "char":
            series = out[col]
            mask = series.notna()
            normed = series.astype("object")
            normed[mask] = [
                _norm_char(v, tolerances) for v in series[mask].tolist()
            ]
            out[col] = normed
    return out


def _canonical_sort(df: "pd.DataFrame") -> tuple["pd.DataFrame", list[int]]:
    """Missing-aware stable sort (NaN first = SAS smallest); return frame + perm."""
    if df.empty or df.shape[1] == 0:
        return df, list(range(len(df)))
    order = df.sort_values(
        by=list(df.columns), na_position="first", kind="mergesort"
    ).index.tolist()
    return df.loc[order].reset_index(drop=True), order


def _frames_equal(
    a: "pd.DataFrame",
    e: "pd.DataFrame",
    modes: dict[str, str],
    tolerances: "Tolerances",
) -> bool:
    """Whether two same-length normalized frames are cell-equal under tolerance."""
    if len(a) != len(e):
        return False
    for col in modes:
        if not _column_equal_mask(a[col], e[col], modes[col], tolerances).all():
            return False
    return True


def _column_equal_mask(
    a_col: "pd.Series",
    e_col: "pd.Series",
    mode: str,
    tolerances: "Tolerances",
) -> "np.ndarray":
    """Vectorized per-cell equality mask for one aligned column."""
    import numpy as np
    import pandas as pd

    a_miss = a_col.isna().to_numpy()
    e_miss = e_col.isna().to_numpy()
    one_miss = a_miss ^ e_miss
    both_miss = a_miss & e_miss

    if mode == "num":
        a = pd.to_numeric(a_col, errors="coerce").to_numpy(dtype="float64")
        e = pd.to_numeric(e_col, errors="coerce").to_numpy(dtype="float64")
        with np.errstate(invalid="ignore"):
            eq = np.isclose(
                a, e, rtol=tolerances.float_rtol, atol=tolerances.float_atol,
                equal_nan=False,
            )
    elif mode == "datetime":
        a = pd.to_datetime(a_col, errors="coerce").to_numpy()
        e = pd.to_datetime(e_col, errors="coerce").to_numpy()
        eq = a == e
    else:
        eq = a_col.to_numpy().astype("object") == e_col.to_numpy().astype("object")

    eq = eq & ~one_miss
    if tolerances.treat_missing_as_equal:
        eq = eq | both_miss
    else:
        eq = eq & ~both_miss
    return eq


def _membership_diffs(
    a_norm: "pd.DataFrame",
    e_norm: "pd.DataFrame",
    a_raw: "pd.DataFrame",
    e_raw: "pd.DataFrame",
    modes: dict[str, str],
    tolerances: "Tolerances",
) -> list[ReconciliationDiff]:
    """Multiset row diff via canonical string keys (MISSING_ROWS / EXTRA_ROWS)."""
    from collections import Counter

    a_keys = _row_keys(a_norm, modes)
    e_keys = _row_keys(e_norm, modes)
    a_count = Counter(a_keys)
    e_count = Counter(e_keys)

    diffs: list[ReconciliationDiff] = []

    missing = e_count - a_count  # in expected, not actual
    if missing:
        rows = [
            _row_example(e_raw, e_keys.index(k))
            for k in list(missing.elements())[:_MAX_EXAMPLES]
        ]
        diffs.append(
            ReconciliationDiff(
                kind=DiffKind.MISSING_ROWS,
                severity=SEVERITY_ANALYTIC,
                detail={"count": int(sum(missing.values()))},
                examples=rows,
            )
        )
    extra = a_count - e_count  # in actual, not expected
    if extra:
        rows = [
            _row_example(a_raw, a_keys.index(k))
            for k in list(extra.elements())[:_MAX_EXAMPLES]
        ]
        diffs.append(
            ReconciliationDiff(
                kind=DiffKind.EXTRA_ROWS,
                severity=SEVERITY_ANALYTIC,
                detail={"count": int(sum(extra.values()))},
                examples=rows,
            )
        )
    return diffs


def _value_diffs(
    a_sorted: "pd.DataFrame",
    e_sorted: "pd.DataFrame",
    a_perm: list[int],
    e_perm: list[int],
    a_raw: "pd.DataFrame",
    e_raw: "pd.DataFrame",
    modes: dict[str, str],
    tolerances: "Tolerances",
) -> list[ReconciliationDiff]:
    """Per-column VALUE diffs between positionally paired, canonically-sorted rows."""
    diffs: list[ReconciliationDiff] = []
    for col, mode in modes.items():
        mask = _column_equal_mask(a_sorted[col], e_sorted[col], mode, tolerances)
        bad = [i for i, ok in enumerate(mask.tolist()) if not ok]
        if not bad:
            continue
        examples = []
        for i in bad[:_MAX_EXAMPLES]:
            examples.append(
                {
                    "actual": _scalar(a_raw.iloc[a_perm[i]][col]),
                    "expected": _scalar(e_raw.iloc[e_perm[i]][col]),
                }
            )
        diffs.append(
            ReconciliationDiff(
                kind=DiffKind.VALUE,
                column=col,
                severity=SEVERITY_ANALYTIC,
                detail={"mismatches": int(len(bad)), "sas_family": _MODE_TO_SAS[mode]},
                examples=examples,
            )
        )
    return diffs


_MODE_TO_SAS = {"num": "NUM", "datetime": "DATETIME", "char": "CHAR"}


def _row_keys(df: "pd.DataFrame", modes: dict[str, str]) -> list[str]:
    """Hashable canonical key per row (numerics quantized for stable set-diff)."""
    import pandas as pd

    cols: list[list[str]] = []
    for col, mode in modes.items():
        series = df[col]
        if mode == "num":
            num = pd.to_numeric(series, errors="coerce")
            tokens = ["·" if pd.isna(v) else format(round(float(v), 9), ".9g") for v in num]
        else:
            tokens = ["·" if pd.isna(v) else str(v) for v in series.tolist()]
        cols.append(tokens)
    return ["\x1f".join(row) for row in zip(*cols)] if cols else [""] * len(df)


def _row_example(df: "pd.DataFrame", pos: int) -> dict[str, object]:
    return {c: _scalar(df.iloc[pos][c]) for c in df.columns}


def _scalar(value: object) -> object:
    """JSON-safe scalar for examples (numpy/pandas → native)."""
    import pandas as pd

    if _is_missing(value):
        return None
    if hasattr(value, "item"):
        try:
            return value.item()  # type: ignore[union-attr]
        except (ValueError, AttributeError):  # pragma: no cover
            pass
    if isinstance(value, (int, float, str, bool)):
        return value
    return str(value)


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def reconcile(
    actual: "pd.DataFrame",
    expected: "pd.DataFrame",
    tolerances: "Tolerances",
    *,
    key_columns: list[str] | None = None,
) -> ReconciliationResult:
    """Compare an actual output dataset against the reference SAS output.

    Applies every equivalence dimension of CLAUDE.md §2 and returns a structured
    result. Comparison is **order-insensitive**: both frames are canonicalized
    (missing-aware sort) before matching, optionally keyed by ``key_columns``.

    Parameters
    ----------
    actual
        Output produced by the translated Python step (from the WORK store).
    expected
        Reference SAS output (the reconciliation truth).
    tolerances
        Numeric tolerances and CHAR/missing comparison policy.
    key_columns
        Reserved for keyed row pairing; ``None`` uses order-insensitive multiset
        matching (the v1 default).

    Returns
    -------
    ReconciliationResult
        ``passed`` (no analytic diff) plus metrics and structured diffs.
    """
    diffs: list[ReconciliationDiff] = []
    diffs.extend(compare_column_sets(actual, expected))
    diffs.extend(compare_dtypes(actual, expected))
    diffs.extend(compare_rows(actual, expected, tolerances, key_columns=key_columns))

    analytic = sum(1 for d in diffs if d.severity == SEVERITY_ANALYTIC)
    aesthetic = sum(1 for d in diffs if d.severity == SEVERITY_AESTHETIC)
    metrics: dict[str, object] = {
        "rows_actual": int(len(actual)),
        "rows_expected": int(len(expected)),
        "cols_actual": int(actual.shape[1]),
        "cols_expected": int(expected.shape[1]),
        "analytic_diffs": analytic,
        "aesthetic_diffs": aesthetic,
    }
    return ReconciliationResult(passed=analytic == 0, metrics=metrics, diffs=diffs)
