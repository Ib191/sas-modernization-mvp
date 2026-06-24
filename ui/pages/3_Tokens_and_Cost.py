"""Page 3 — Tokens & cost: where tokens are spent, per stage/program/purpose."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # ui/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # repo root

import altair as alt  # noqa: E402
import streamlit as st  # noqa: E402

import data  # noqa: E402
import ui_kit  # noqa: E402

st.set_page_config(page_title="Tokens & cost", page_icon="🪙", layout="wide")
st.title("🪙 Tokens & cost")

runs = data.load_runs()
if not runs:
    st.info("No runs yet — launch one from the main page.")
    st.stop()

# --- high-level KPIs (all runs) --------------------------------------------
kpi = data.cost_kpis(runs)
cards = st.columns(4)
ui_kit.card(cards[0], "Runs", kpi["total_runs"], "total", ui_kit.BLUE)
ui_kit.card(cards[1], "Total tokens", f"{kpi['total_tokens']:,}", "all runs", ui_kit.TEAL)
ui_kit.card(cards[2], "Total cost", f"${kpi['total_cost']:.4f}", "all runs", ui_kit.GREEN)
ui_kit.card(cards[3], "LLM calls", f"{kpi['total_calls']:,}", "all runs", ui_kit.TEAL)

st.subheader("All runs — cost")
st.dataframe(ui_kit.style_status(data.df_runs_cost(runs)), width="stretch", hide_index=True)
if kpi["total_cost"] == 0:
    st.caption("Cost is 0 until you set per-model prices under `pricing:` in config.yaml.")

st.divider()

labels = {data.run_label(r): r for r in runs}
choice = st.selectbox("Run", list(labels))
run = labels[choice]
totals = run.get("totals", {}) if isinstance(run.get("totals"), dict) else {}

st.caption("Model(s) used: " + (", ".join(f"`{m}`" for m in data.models_used(run)) or "—"))
c1, c2, c3, c4 = st.columns(4)
c1.metric("Input tokens", f"{totals.get('input_tokens', 0):,}")
c2.metric("Output tokens", f"{totals.get('output_tokens', 0):,}")
c3.metric("Total tokens", f"{totals.get('total_tokens', 0):,}")
c4.metric("Cost ($)", f"{totals.get('cost', 0):.4f}")

# --- by purpose -------------------------------------------------------------
st.subheader("By call purpose")
purpose_df = data.df_purpose(run)
if not purpose_df.empty:
    chart = (
        alt.Chart(purpose_df)
        .mark_bar()
        .encode(
            x=alt.X("total_tokens:Q", title="tokens"),
            y=alt.Y("purpose:N", sort="-x", title=None),
            color=alt.Color("purpose:N", legend=None),
            tooltip=["purpose", "input_tokens", "output_tokens", "total_tokens", "cost", "calls"],
        )
    )
    st.altair_chart(chart, width="stretch")
else:
    st.caption("No LLM calls recorded for this run.")

# --- by stage / program -----------------------------------------------------
col_a, col_b = st.columns(2)
with col_a:
    st.subheader("By stage")
    stage_df = data.df_tokens_by_stage(run)
    if not stage_df.empty:
        st.altair_chart(
            alt.Chart(stage_df).mark_bar().encode(
                x=alt.X("total_tokens:Q", title="tokens"),
                y=alt.Y("stage:N", sort="-x", title=None),
                tooltip=["stage", "input_tokens", "output_tokens", "total_tokens", "cost"],
            ),
            width="stretch",
        )
    else:
        st.caption("No token-bearing stages.")
with col_b:
    st.subheader("By program")
    prog_df = data.df_tokens_by_program(run)
    if not prog_df.empty:
        st.altair_chart(
            alt.Chart(prog_df).mark_bar().encode(
                x=alt.X("total_tokens:Q", title="tokens"),
                y=alt.Y("program:N", sort="-x", title=None),
                tooltip=["program", "stage", "total_tokens", "cost"],
            ),
            width="stretch",
        )
    else:
        st.caption("No per-program token spend.")

# --- compare runs -----------------------------------------------------------
st.subheader("Token & cost trend (same codebase)")
codebase = run.get("codebase")
peers = sorted([r for r in runs if r.get("codebase") == codebase],
               key=lambda r: str(r.get("started_at", "")))
if len(peers) > 1:
    import pandas as pd

    trend = pd.DataFrame([
        {"run_id": r.get("run_id"),
         "total_tokens": (r.get("totals", {}) or {}).get("total_tokens", 0),
         "cost": (r.get("totals", {}) or {}).get("cost", 0)}
        for r in peers
    ])
    st.altair_chart(
        alt.Chart(trend).mark_line(point=True).encode(
            x=alt.X("run_id:N", title="run (chronological)"),
            y=alt.Y("total_tokens:Q", title="total tokens"),
            tooltip=["run_id", "total_tokens", "cost"],
        ),
        width="stretch",
    )
else:
    st.caption("Need at least two runs on this codebase to show a trend.")

# --- side-by-side run comparison -------------------------------------------
st.divider()
st.subheader("Compare two runs side by side")
labels_all = {data.run_label(r): r for r in runs}
keys = list(labels_all)
cc1, cc2 = st.columns(2)
a_key = cc1.selectbox("Run A", keys, key="tok_a")
b_key = cc2.selectbox("Run B", keys, index=min(1, len(keys) - 1), key="tok_b")
run_a, run_b = labels_all[a_key], labels_all[b_key]


def _render_run(col, r):
    t = data.run_totals(r)
    col.markdown(f"**`{r.get('run_id')}`** · {r.get('status')}")
    col.caption("Model(s): " + (", ".join(data.models_used(r)) or "—"))
    col.metric("Total tokens", f"{t.get('total_tokens', 0):,}")
    col.metric("Cost ($)", f"{t.get('cost', 0):.4f}")
    stage_df = data.df_tokens_by_stage(r)
    if not stage_df.empty:
        col.dataframe(stage_df, width="stretch", hide_index=True)


col_a, col_b = st.columns(2)
_render_run(col_a, run_a)
_render_run(col_b, run_b)

ta, tb = data.run_totals(run_a), data.run_totals(run_b)
d_tokens = tb.get("total_tokens", 0) - ta.get("total_tokens", 0)
d_cost = tb.get("cost", 0) - ta.get("cost", 0)
m1, m2 = st.columns(2)
m1.metric("Δ total tokens (B − A)", f"{d_tokens:+,}")
m2.metric("Δ cost (B − A)", f"${d_cost:+.4f}")
