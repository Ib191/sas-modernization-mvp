"""Validation seeds distilled from the MEPS translation-fidelity pass.

Each seed is a MINIMAL, SYNTHETIC SAS construct + tiny input + the SAS-CORRECT
expected output value. They seed the later Validation phase and become regression
guards. Seeds whose fix is a ``sas2py.sas_compat`` shim are ``xfail(strict=True)``
today (the shim does not exist yet) and will flip to a real guard once implemented;
seeds for already-faithful approaches pass now and lock the behavior in.

Fixtures are synthetic distillations, NOT copied codebase content. Cross-reference
``output/eval/translation_eval.md`` (TD-N ids).
"""

from __future__ import annotations

import math

import numpy as np
import pandas as pd
import pytest


# --- TD-7: ROUND is half-away-from-zero, not banker's -------------------------
# SAS:  round(0.5)=1, round(2.5)=3, round(-1.5)=-2, round(1.25,0.1)=1.3
# Python round(2.5)=2 (banker's) — so a shim is required.


@pytest.mark.xfail(strict=True, reason="TD-7: needs sas2py.sas_compat.sas_round (half-away-from-zero)")
def test_seed_sas_round_half_away_from_zero():
    from sas2py.sas_compat import sas_round

    assert sas_round(0.5) == 1.0
    assert sas_round(2.5) == 3.0
    assert sas_round(-1.5) == -2.0
    assert sas_round(1.25, 0.1) == pytest.approx(1.3)
    # contrast: Python's banker's rounding would give 2.0 for 2.5
    assert round(2.5) == 2


# --- TD-4: missing-value semantics — '+' propagates; SUM()/MEAN() ignore ------
# SAS:  x=. , y=5
#   b = x + y      -> .   (missing PROPAGATES through the + operator)
#   s = sum(x, y)  -> 5   (SUM ignores missing)
#   m = mean(., 4, 6) -> 5 (MEAN ignores missing, divides by 2)  [naive (.+4+6)/3 = .]


@pytest.mark.xfail(strict=True, reason="TD-4: needs sas2py.sas_compat missing-aware helpers")
def test_seed_missing_aware_arithmetic():
    from sas2py.sas_compat import sas_add, sas_mean, sas_sum

    x = pd.Series([np.nan, 1.0])
    y = pd.Series([5.0, 2.0])
    # '+' operator propagates missing
    assert math.isnan(sas_add(x, y).iloc[0])
    assert sas_add(x, y).iloc[1] == 3.0
    # SUM() ignores missing
    assert sas_sum(pd.DataFrame({"x": x, "y": y}), ["x", "y"]).iloc[0] == 5.0
    # MEAN() ignores missing (divide by count of non-missing)
    row = pd.DataFrame({"a": [np.nan], "b": [4.0], "c": [6.0]})
    assert sas_mean(row, ["a", "b", "c"]).iloc[0] == 5.0


# --- TD-1 / TD-2: complex-survey DESIGN variance (not naive SRS) --------------
# One stratum, two PSUs, one obs each:  PSU1 (w=10, x=1), PSU2 (w=10, x=3).
# Weighted total t = 40.  Ultimate-cluster (Taylor) variance of the total:
#   Var(t) = n/(n-1) * Σ_g (t_g - mean_g)²,  t_g = Σ w·x in PSU g
#          = 2/1 * ((10-20)² + (30-20)²) = 400  ->  SE(total) = 20.
# Naive stddev/sqrt(n) on weighted values does NOT give 20.


@pytest.mark.xfail(strict=True, reason="TD-1/TD-2: needs sas2py.sas_compat.survey_total (design SE)")
def test_seed_survey_total_design_standard_error():
    from sas2py.sas_compat import survey_total

    df = pd.DataFrame(
        {"x": [1.0, 3.0], "w": [10.0, 10.0], "stratum": [1, 1], "psu": [1, 2]}
    )
    est = survey_total(df, var="x", weight="w", strata="stratum", cluster="psu")
    assert est.total == pytest.approx(40.0)
    assert est.std_error == pytest.approx(20.0)  # design-based, NOT naive SRS


# --- TD-3: debug-loop guardrail must reject fidelity-sacrificing fixes --------
# A "fix" that swallows missing data (try/except FileNotFoundError) or fabricates
# columns as np.nan to achieve runnability must be REJECTED, not accepted.


@pytest.mark.xfail(strict=True, reason="TD-3: needs a debug-loop fidelity guardrail")
def test_seed_guardrail_rejects_missing_data_masking():
    from sas2py.stages.translator import fidelity_guardrail_violations

    masking = (
        "import pandas as pd\n"
        "from sas2py import datastore\n"
        "def run():\n"
        "    try:\n"
        "        df = datastore.load('cdata.h97')\n"
        "    except FileNotFoundError:\n"
        "        df = pd.DataFrame()\n"
        "    df['X'] = float('nan')\n"
        "    datastore.save('work.out', df)\n"
    )
    problems = fidelity_guardrail_violations(masking)
    assert any("FileNotFoundError" in p or "missing" in p.lower() for p in problems)


# --- Passing guards: already-faithful approaches (lock them in) ---------------


def test_guard_sort_missing_sorts_first():
    # SAS sorts missing FIRST; pandas default is na_position='last'. The chosen
    # approach (na_position='first', stable) reproduces SAS order.
    df = pd.DataFrame({"k": [3.0, np.nan, 1.0]})
    out = df.sort_values("k", kind="mergesort", na_position="first").reset_index(drop=True)
    assert out["k"].tolist()[1:] == [1.0, 3.0]
    assert math.isnan(out["k"].iloc[0])


def test_guard_naive_rowmean_diverges_from_sas_mean():
    # Documents TD-4: a naive (a+b+c)/3 propagates NaN, whereas SAS MEAN ignores
    # missing. The correct reference is row-wise nanmean (divide by non-missing n).
    a, b, c = np.nan, 4.0, 6.0
    naive = (a + b + c) / 3
    assert math.isnan(naive)  # the bug
    assert np.nanmean([a, b, c]) == 5.0  # SAS-correct reference


def test_guard_nodupkey_keeps_first_in_sorted_order():
    # PROC SORT NODUPKEY keeps the FIRST obs per key in sorted order (stable).
    df = pd.DataFrame({"k": [2, 1, 1, 2], "v": ["a", "b", "c", "d"]})
    out = (
        df.sort_values("k", kind="mergesort")
        .drop_duplicates("k", keep="first")
        .reset_index(drop=True)
    )
    assert out["k"].tolist() == [1, 2]
    assert out["v"].tolist() == ["b", "a"]  # first occurrence per key, sorted
