"""Shared visual components for the Streamlit UI (colored KPI cards + status colors).

Kept tiny and dependency-free so every page renders a consistent look: colored KPI
cards, a run-status color scale (complete/partial/failed), and a helper to tint a
``status`` column in a dataframe.
"""

from __future__ import annotations

import pandas as pd

# Consistent palette (dark cards, light text).
GREEN = "#166534"
AMBER = "#92400e"
RED = "#7f1d1d"
GRAY = "#374151"
BLUE = "#1e3a5f"
TEAL = "#155e63"

_STATUS_BG = {
    "complete": GREEN,
    "partial": AMBER,
    "failed": RED,
    "running": BLUE,
    "ok": GREEN,
    "ran_ok": GREEN,
    "skipped": GRAY,
}


def status_bg(status: object) -> str:
    """Background color for a run/stage status."""
    return _STATUS_BG.get(str(status).lower(), GRAY)


def rate_bg(rate: float) -> str:
    """Green/amber/red by a 0–100 'goodness' rate (e.g. pass rate)."""
    return GREEN if rate >= 90 else (AMBER if rate >= 50 else RED)


def card(col, label: str, value: object, sub: str = "", bg: str = BLUE) -> None:
    """Render a colored KPI card into a Streamlit column/container."""
    col.markdown(
        f"""
        <div style="background:{bg};padding:14px 12px;border-radius:14px;text-align:center;
                    box-shadow:0 1px 3px rgba(0,0,0,.35);margin-bottom:6px;">
          <div style="font-size:12px;letter-spacing:.04em;text-transform:uppercase;
                      color:rgba(255,255,255,.78);">{label}</div>
          <div style="font-size:30px;font-weight:800;color:#fff;line-height:1.25;">{value}</div>
          <div style="font-size:12px;color:rgba(255,255,255,.72);">{sub}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )


def style_status(df: pd.DataFrame, column: str = "status"):
    """Return a pandas Styler tinting ``column`` by run status (or the df if absent)."""
    if column not in df.columns:
        return df

    def _c(val: object) -> str:
        return f"background-color:{status_bg(val)};color:white;font-weight:600"

    return df.style.map(_c, subset=[column])


def run_status_counts(runs: list[dict]) -> dict:
    """Count runs by lifecycle status."""
    out = {"complete": 0, "partial": 0, "failed": 0, "other": 0}
    for r in runs:
        s = str(r.get("status", "")).lower()
        out[s if s in out else "other"] += 1
    return out
