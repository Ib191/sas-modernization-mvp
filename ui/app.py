"""sas2py control & observability — Streamlit app (run from the repo root).

    pip install -e .[ui]
    streamlit run ui/app.py

Page 1 (this file): the run history and the **launch** control. Pages 2–4 (timing,
tokens/cost, validation) live in ``ui/pages/`` and read the same local telemetry.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # ui/
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # repo root

import streamlit as st  # noqa: E402

import data  # noqa: E402
import ui_kit  # noqa: E402

st.set_page_config(page_title="sas2py control", page_icon="🧭", layout="wide")
st.title("🧭 sas2py — control & observability")

runs = data.load_runs()

# --- Launch a run -----------------------------------------------------------
st.header("Launch a run")
st.caption(
    "Runs all stages end-to-end under one run id into an isolated "
    "`workspace/runs/<run_id>/`, recording timing + tokens. Lessons from the "
    "previous run of the same codebase are fed back in automatically."
)
with st.form("launch"):
    col1, col2 = st.columns(2)
    codebase = col1.text_input("Codebase folder", value="examples/retail",
                               help="Folder of .sas scripts (relative to repo root or absolute).")
    expected = col2.text_input("Expected (ground-truth) folder", value="workspace/expected",
                               help="CSV/Excel reference outputs to reconcile against.")
    submitted = st.form_submit_button("🚀 Launch pipeline", type="primary")
if submitted:
    if not codebase.strip():
        st.error("Provide a codebase folder.")
    else:
        rid = data.launch_pipeline(codebase.strip(), expected.strip())
        st.session_state["watch_run"] = rid
        st.success(f"Launched run `{rid}`. Polling status below…")
        st.rerun()

# --- Live status of a just-launched run -------------------------------------
watch = st.session_state.get("watch_run")
if watch:
    run = data.get_run(watch)
    status = run.get("status") if run else "starting"
    st.subheader(f"Watching run `{watch}` — status: **{status}**")
    if run:
        stages = run.get("stages", [])
        done = [s.get("name") for s in stages]
        st.write("Stages so far: " + (", ".join(f"`{d}`" for d in done) or "_none yet_"))
    log = data.tail_log(watch)
    if log:
        with st.expander("Pipeline log (tail)", expanded=True):
            st.code(log)
    if status in (None, "running", "starting"):
        if st.button("🔄 Refresh status"):
            st.rerun()
    else:
        st.info(f"Run finished with status: {status}.")
        if st.button("Stop watching"):
            del st.session_state["watch_run"]
            st.rerun()

# --- Run history ------------------------------------------------------------
st.header("Run history")
if not runs:
    st.info("No runs yet. Launch one above, or run `python -m sas2py pipeline …` from the CLI.")
else:
    cbs = ["(all)"] + data.codebases(runs)
    pick = st.selectbox("Filter by codebase", cbs)
    shown = runs if pick == "(all)" else [r for r in runs if r.get("codebase") == pick]

    counts = ui_kit.run_status_counts(shown)
    total_cost = round(sum((r.get("totals", {}) or {}).get("cost", 0) for r in shown), 4)
    cards = st.columns(5)
    ui_kit.card(cards[0], "Runs", len(shown), pick, ui_kit.BLUE)
    ui_kit.card(cards[1], "Complete", counts["complete"], "all stages ok", ui_kit.GREEN)
    ui_kit.card(cards[2], "Partial", counts["partial"], "halted/incomplete", ui_kit.AMBER)
    ui_kit.card(cards[3], "Failed", counts["failed"], "a stage errored", ui_kit.RED)
    ui_kit.card(cards[4], "Total cost", f"${total_cost:.4f}", "all shown runs", ui_kit.TEAL)

    table = data.runs_table(shown)
    st.dataframe(ui_kit.style_status(table), width="stretch", hide_index=True)
    st.caption(
        f"{len(shown)} run(s). Open **Timing**, **Tokens & cost**, or **Validation** "
        "in the sidebar to drill in and compare."
    )
