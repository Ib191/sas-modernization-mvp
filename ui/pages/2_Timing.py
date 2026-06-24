"""Page 2 — Timing: per-run stage/step durations + cross-run comparison."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # ui/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # repo root

import altair as alt  # noqa: E402
import streamlit as st  # noqa: E402

import data  # noqa: E402
import ui_kit  # noqa: E402

st.set_page_config(page_title="Timing", page_icon="⏱️", layout="wide")
st.title("⏱️ Timing")

runs = data.load_runs()
if not runs:
    st.info("No runs yet — launch one from the main page.")
    st.stop()

# --- high-level KPIs (all runs) --------------------------------------------
kpi = data.timing_kpis(runs)
cards = st.columns(4)
ui_kit.card(cards[0], "Runs", kpi["total_runs"], "total", ui_kit.BLUE)
ui_kit.card(cards[1], "Cumulative time", f"{kpi['cumulative_s']:.1f}s", "all runs", ui_kit.TEAL)
ui_kit.card(cards[2], "Avg / run", f"{kpi['avg_run_s']:.1f}s", "mean wall-clock", ui_kit.TEAL)
ui_kit.card(cards[3], "Slowest run", f"{kpi['slowest_run_s']:.1f}s",
            (kpi["slowest_run"] or "—"), ui_kit.AMBER)

st.subheader("All runs — timing")
st.dataframe(ui_kit.style_status(data.df_runs_timing(runs)), width="stretch", hide_index=True)
st.caption("`total_s` is the run's end-to-end time; the trailing columns are per-stage seconds.")

st.divider()

labels = {data.run_label(r): r for r in runs}
choice = st.selectbox("Run", list(labels))
run = labels[choice]
st.metric("This run — total time", f"{data.run_totals(run).get('duration_s', 0):.1f}s")

st.subheader("Stage breakdown")
stage_df = data.df_stage_timings(run)
if not stage_df.empty:
    chart = (
        alt.Chart(stage_df)
        .mark_bar()
        .encode(
            x=alt.X("duration_s:Q", title="seconds"),
            y=alt.Y("stage:N", sort="-x", title=None),
            color=alt.Color("status:N"),
            tooltip=["stage", "duration_s", "status"],
        )
    )
    st.altair_chart(chart, width="stretch")
    slowest = stage_df.sort_values("duration_s", ascending=False).iloc[0]
    st.caption(f"Slowest stage: **{slowest['stage']}** at {slowest['duration_s']}s.")

# --- per-program drill-down -------------------------------------------------
st.subheader("Per-program drill-down")
stages = data.stages_with_steps(run)
if stages:
    stage_name = st.selectbox("Stage", stages)
    step_df = data.df_step_timings(run, stage_name)
    if not step_df.empty:
        chart = (
            alt.Chart(step_df)
            .mark_bar()
            .encode(
                x=alt.X("duration_s:Q", title="seconds"),
                y=alt.Y("program:N", sort="-x", title=None),
                color=alt.Color("status:N"),
                tooltip=["program", "duration_s", "status"],
            )
        )
        st.altair_chart(chart, width="stretch")
        slowest = step_df.iloc[0]
        st.caption(f"Slowest step: **{slowest['program']}** at {slowest['duration_s']}s.")
else:
    st.caption("No per-program steps recorded for this run.")

# --- compare runs -----------------------------------------------------------
st.subheader("Compare runs (same codebase)")
codebase = run.get("codebase")
peers = [r for r in runs if r.get("codebase") == codebase]
peer_labels = {data.run_label(r): r for r in peers}
picks = st.multiselect("Runs to compare", list(peer_labels),
                       default=list(peer_labels)[: min(3, len(peer_labels))])
if picks:
    multi = data.df_stage_timings_multi([peer_labels[p] for p in picks])
    chart = (
        alt.Chart(multi)
        .mark_bar()
        .encode(
            x=alt.X("stage:N", title=None),
            y=alt.Y("duration_s:Q", title="seconds"),
            color=alt.Color("run_id:N"),
            xOffset="run_id:N",
            tooltip=["run_id", "stage", "duration_s"],
        )
    )
    st.altair_chart(chart, width="stretch")
