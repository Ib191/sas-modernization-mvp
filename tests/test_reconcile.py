"""Offline tests for the reconciliation engine (sas2py.reconcile) — no LLM, no I/O.

Exercises the aesthetic-vs-analytic classification central to Stage 5: row order,
column order and dtype representation are aesthetic (pass + recorded); missing/extra
rows, out-of-tolerance values and incompatible dtypes are analytic (fail). Also
covers the SAS-aware policies — loose float tolerance, trailing-blank/case handling,
missing values, and the 1960-epoch date path surfacing as a VALUE diff.
"""

from __future__ import annotations

import pandas as pd

from sas2py.config import Tolerances
from sas2py.models import SEVERITY_AESTHETIC, SEVERITY_ANALYTIC, DiffKind
from sas2py.reconcile import reconcile, values_equal

TOL = Tolerances()  # loose defaults: rtol 1e-6, atol 1e-9


def _base() -> pd.DataFrame:
    return pd.DataFrame({"id": [1, 2, 3], "name": ["a", "b", "c"], "rev": [1.0, 2.0, 3.0]})


def _kinds(result):
    return [(d.kind, d.severity) for d in result.diffs]


def test_identical_frames_pass_with_no_diffs():
    r = reconcile(_base(), _base(), TOL)
    assert r.passed
    assert r.diffs == []


def test_row_order_is_aesthetic_pass():
    actual = _base().iloc[[2, 0, 1]].reset_index(drop=True)
    r = reconcile(actual, _base(), TOL)
    assert r.passed
    assert _kinds(r) == [(DiffKind.ROW_ORDER, SEVERITY_AESTHETIC)]


def test_column_order_is_aesthetic_pass():
    actual = _base()[["rev", "id", "name"]]
    r = reconcile(actual, _base(), TOL)
    assert r.passed
    assert (DiffKind.COLUMN_ORDER, SEVERITY_AESTHETIC) in _kinds(r)


def test_dtype_representation_is_aesthetic_pass():
    actual = _base()
    actual["id"] = actual["id"].astype("float64")  # int64 -> float64, same SAS NUM
    r = reconcile(actual, _base(), TOL)
    assert r.passed
    assert any(k is DiffKind.DTYPE and s == SEVERITY_AESTHETIC for k, s in _kinds(r))


def test_value_within_tolerance_passes():
    actual = _base()
    actual["rev"] = [1.0 + 5e-9, 2.0, 3.0]
    r = reconcile(actual, _base(), TOL)
    assert r.passed
    assert r.diffs == []


def test_value_beyond_tolerance_is_analytic_fail():
    actual = _base()
    actual["rev"] = [1.5, 2.0, 3.0]
    r = reconcile(actual, _base(), TOL)
    assert not r.passed
    value_diffs = [d for d in r.diffs if d.kind is DiffKind.VALUE]
    assert value_diffs and value_diffs[0].column == "rev"
    assert value_diffs[0].severity == SEVERITY_ANALYTIC
    # a pure value change must NOT be reported as missing+extra rows
    assert not any(d.kind in (DiffKind.MISSING_ROWS, DiffKind.EXTRA_ROWS) for d in r.diffs)


def test_dropped_row_is_analytic_fail():
    actual = _base().iloc[[0, 1]].reset_index(drop=True)
    r = reconcile(actual, _base(), TOL)
    assert not r.passed
    kinds = {d.kind for d in r.diffs}
    assert DiffKind.ROW_COUNT in kinds
    assert DiffKind.MISSING_ROWS in kinds


def test_extra_row_is_analytic_fail():
    actual = pd.concat(
        [_base(), pd.DataFrame({"id": [4], "name": ["d"], "rev": [4.0]})],
        ignore_index=True,
    )
    r = reconcile(actual, _base(), TOL)
    assert not r.passed
    assert any(d.kind is DiffKind.EXTRA_ROWS for d in r.diffs)


def test_trailing_blank_and_case_only_passes():
    expected = _base()
    actual = expected.copy()
    actual["name"] = ["a   ", "B", "c\t"]  # trailing blanks + a case change
    tol = Tolerances(case_sensitive_char=False)
    r = reconcile(actual, expected, tol)
    assert r.passed


def test_missing_column_is_analytic_fail():
    actual = _base().drop(columns=["rev"])
    r = reconcile(actual, _base(), TOL)
    assert not r.passed
    col_diffs = [d for d in r.diffs if d.kind is DiffKind.COLUMN_SET]
    assert col_diffs and "rev" in col_diffs[0].detail["missing_in_actual"]


def test_incompatible_dtype_is_analytic_fail():
    expected = _base()
    actual = expected.copy()
    actual["rev"] = ["x", "y", "z"]  # CHAR where expected is NUM
    r = reconcile(actual, expected, TOL)
    assert not r.passed
    dtype_diffs = [d for d in r.diffs if d.kind is DiffKind.DTYPE]
    assert dtype_diffs and dtype_diffs[0].severity == SEVERITY_ANALYTIC


def test_date_value_diff_is_analytic_value_with_datetime_family():
    expected = pd.DataFrame({"d": pd.to_datetime(["2020-01-01", "2020-01-02"])})
    actual = pd.DataFrame({"d": pd.to_datetime(["2020-01-01", "1999-12-31"])})
    r = reconcile(actual, expected, TOL)
    assert not r.passed
    vdiff = [d for d in r.diffs if d.kind is DiffKind.VALUE][0]
    assert vdiff.detail.get("sas_family") == "DATETIME"


def test_missing_values_match_under_policy():
    expected = pd.DataFrame({"x": [1.0, None, 3.0]})
    actual = pd.DataFrame({"x": [1.0, None, 3.0]})
    assert reconcile(actual, expected, TOL).passed
    # with treat_missing_as_equal off, two missings are not equal
    strict = Tolerances(treat_missing_as_equal=False)
    assert not reconcile(actual, expected, strict).passed


def test_values_equal_primitive():
    assert values_equal(1.0, 1.0 + 1e-12, True, TOL)
    assert not values_equal(1.0, 1.5, True, TOL)
    assert values_equal("a  ", "a", False, TOL)  # trailing blanks stripped
    assert values_equal(float("nan"), None, True, TOL)  # both missing
