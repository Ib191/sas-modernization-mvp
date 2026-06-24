"""Page 4 — Validation: diffs vs ground truth, live side-by-side, feedback trend."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # ui/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # repo root

import altair as alt  # noqa: E402
import pandas as pd  # noqa: E402
import streamlit as st  # noqa: E402

import data  # noqa: E402
import ui_kit  # noqa: E402

st.set_page_config(page_title="Validation", page_icon="✅", layout="wide")
st.title("✅ Validation")

runs = data.load_runs()
if not runs:
    st.info("No runs yet — launch one from the main page.")
    st.stop()

labels = {data.run_label(r): r for r in runs}
choice = st.selectbox("Run", list(labels))
run = labels[choice]

report = data.load_validation_report(run)
if not report:
    st.warning("This run has no validation_report.json (did the validate stage run?).")
    st.stop()


# --- high-level KPI overview (colored) -------------------------------------
k = data.validation_kpis(report)
rate = k["pass_rate"]

if k["total"] == 0:
    st.info("No datasets were reconciled (no matching reference files).")
elif k["failed"] == 0 and k["errored"] == 0:
    st.success(f"✅ All {k['total']} dataset(s) reconciled — data-equivalent to the SAS ground truth.")
else:
    st.error(f"❌ {k['failed']} of {k['total']} dataset(s) failed reconciliation.")

st.subheader("Validation overview")
cols = st.columns(6)
ui_kit.card(cols[0], "Pass rate", f"{rate:.0f}%", f"{k['passed']}/{k['total']} datasets", ui_kit.rate_bg(rate))
ui_kit.card(cols[1], "Passed", k["passed"], "data-equivalent", ui_kit.GREEN)
ui_kit.card(cols[2], "Failed", k["failed"], "analytic diffs", ui_kit.RED)
ui_kit.card(cols[3], "Errored", k["errored"], "could not load", ui_kit.GRAY)
ui_kit.card(cols[4], "Analytic diffs", k["analytic"], "must fix", "#9a3412")
ui_kit.card(cols[5], "Aesthetic diffs", k["aesthetic"], "cosmetic only", ui_kit.BLUE)
if k["unmatched"]:
    st.caption(f"⚠️ {k['unmatched']} dataset(s) unmatched (produced w/o reference, or vice-versa).")

ds_df = data.df_validation_datasets(report)
if ds_df.empty:
    st.caption("No datasets were reconciled (no matching reference files).")
    st.stop()

# --- dataset table (full width) --------------------------------------------
st.markdown("**Datasets**")


def _color_result(val: str) -> str:
    bg = {"pass": "#14532d", "FAIL": "#7f1d1d", "error": "#374151"}.get(str(val), "")
    return f"background-color:{bg};color:white;font-weight:600" if bg else ""


styled = ds_df.style.map(_color_result, subset=["result"])
st.dataframe(styled, width="stretch", hide_index=True)

# --- per-dataset detail -----------------------------------------------------
st.subheader("Dataset detail")
dataset_id = st.selectbox("Dataset", list(ds_df["dataset"]))
rep = data.dataset_report(report, dataset_id)
if rep:
    if rep.get("runtime_error"):
        st.error(f"Could not load/compare: {rep['runtime_error']}")
    elif rep.get("passed"):
        st.success("PASS — data-equivalent (any diffs are aesthetic).")
    else:
        st.error("FAIL — analytic differences below.")

    diffs = rep.get("diffs", [])
    if diffs:
        st.markdown("**Structured diffs**")
        st.dataframe(
            pd.DataFrame([
                {"kind": d.get("kind"), "severity": d.get("severity"),
                 "column": d.get("column"), "detail": str(d.get("detail")),
                 "examples": str(d.get("examples"))[:300]}
                for d in diffs
            ]),
            width="stretch", hide_index=True,
        )

# --- live side-by-side ------------------------------------------------------
st.markdown("**Live side-by-side (actual vs ground truth)**")
try:
    actual, expected, result = data.side_by_side(run, dataset_id)
except Exception as exc:  # noqa: BLE001 - artifacts may be missing for old runs
    actual = expected = result = None
    st.caption(f"Could not load datasets for side-by-side: {exc}")

if actual is not None and expected is not None:
    highlight = data.value_diff_columns(result)

    def _style(df: pd.DataFrame):
        if not highlight:
            return df
        cols = [c for c in df.columns if c in highlight]
        return df.style.set_properties(subset=cols, **{"background-color": "#5a1e1e"})

    c1, c2 = st.columns(2)
    c1.markdown("Actual (generated)")
    c1.dataframe(_style(actual), width="stretch", height=320)
    c2.markdown("Expected (SAS ground truth)")
    c2.dataframe(_style(expected), width="stretch", height=320)
    if highlight:
        st.caption("Highlighted columns carry an analytic difference.")
    st.caption(
        f"shapes — actual {actual.shape} vs expected {expected.shape}"
        + (f" · {result.metrics}" if result else "")
    )
elif actual is not None:
    st.caption("No matching reference file for a side-by-side comparison.")

# --- feedback effectiveness -------------------------------------------------
st.subheader("Feedback effectiveness (same codebase)")
codebase = run.get("codebase")
peers = [r for r in runs if r.get("codebase") == codebase]
trend = data.df_feedback_trend(peers)
if len(trend) > 1:
    base = alt.Chart(trend).encode(x=alt.X("run_id:N", title="run (chronological)"))
    line = base.mark_line(point=True, color="#e45756").encode(
        y=alt.Y("total_analytic_diffs:Q", title="total analytic diffs"),
        tooltip=["run_id", "total_analytic_diffs", "datasets_failing", "status"],
    )
    st.altair_chart(line, width="stretch")
    st.caption("If the feedback loop is working, total analytic diffs trend **down** across runs.")

    st.markdown("**Compare two runs (per-dataset delta)**")
    peer_labels = {data.run_label(r): r for r in peers}
    cc1, cc2 = st.columns(2)
    a_label = cc1.selectbox("Run A (earlier)", list(peer_labels), key="cmp_a")
    b_label = cc2.selectbox("Run B (later)", list(peer_labels),
                            index=min(1, len(peer_labels) - 1), key="cmp_b")
    deltas = data.df_dataset_deltas(peer_labels[a_label], peer_labels[b_label])
    st.dataframe(deltas, width="stretch", hide_index=True)
    st.caption("Negative `delta` = fewer analytic diffs in run B (improvement).")
else:
    st.caption("Need at least two runs on this codebase to assess the feedback loop.")
