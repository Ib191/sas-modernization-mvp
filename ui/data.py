"""Data access for the Streamlit telemetry UI (read-only, plus a run launcher).

All views read the local telemetry store (``workspace/runs/<run_id>/run.json`` and
the per-run artifacts). The only non-read operation is :func:`launch_pipeline`, which
spawns ``sas2py pipeline`` as a background subprocess and returns the new run id for
the UI to poll. No cloud, no DB — just the JSON the pipeline already writes.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

# Make the sas2py package importable regardless of how Streamlit launches us.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pandas as pd  # noqa: E402

from sas2py.config import load_config  # noqa: E402
from sas2py.telemetry import (  # noqa: E402
    default_runs_root,
    list_runs,
    load_run,
    new_run_id,
)


def repo_root() -> Path:
    return _REPO_ROOT


def runs_root() -> Path:
    return default_runs_root(_REPO_ROOT)


def config():
    return load_config(_REPO_ROOT / "config" / "config.yaml")


# ---------------------------------------------------------------------------
# Run listing / selection
# ---------------------------------------------------------------------------


def load_runs() -> list[dict]:
    """All runs, newest first."""
    return list_runs(runs_root())


def codebases(runs: list[dict]) -> list[str]:
    return sorted({str(r.get("codebase", "?")) for r in runs})


def run_label(run: dict) -> str:
    started = str(run.get("started_at", ""))
    status = str(run.get("status", "?"))
    totals = run.get("totals", {}) if isinstance(run.get("totals"), dict) else {}
    dur = totals.get("duration_s", 0)
    return f"{run.get('run_id', '?')} · {run.get('codebase','?')} · {status} · {dur}s · {started}"


def runs_table(runs: list[dict]) -> pd.DataFrame:
    rows = []
    for r in runs:
        t = r.get("totals", {}) if isinstance(r.get("totals"), dict) else {}
        v = r.get("validation", {}) if isinstance(r.get("validation"), dict) else {}
        counts = v.get("counts", {}) if isinstance(v, dict) else {}
        rows.append({
            "run_id": r.get("run_id"),
            "codebase": r.get("codebase"),
            "status": r.get("status"),
            "started_at": r.get("started_at"),
            "duration_s": t.get("duration_s", 0),
            "total_tokens": t.get("total_tokens", 0),
            "cost": t.get("cost", 0),
            "val_passed": counts.get("passed"),
            "val_failed": counts.get("failed"),
        })
    return pd.DataFrame(rows)


def get_run(run_id: str) -> dict | None:
    return load_run(runs_root() / run_id)


# ---------------------------------------------------------------------------
# Launch (the only write path)
# ---------------------------------------------------------------------------


def launch_pipeline(codebase_folder: str, expected_dir: str) -> str:
    """Spawn ``sas2py pipeline`` in the background; return the new run id."""
    rid = new_run_id()
    root = runs_root()
    log_dir = root / rid / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = open(log_dir / "pipeline.log", "w", encoding="utf-8")  # noqa: SIM115
    subprocess.Popen(
        [
            sys.executable, "-m", "sas2py.stages.pipeline",
            "--codebase-folder", str(codebase_folder),
            "--expected-dir", str(expected_dir),
            "--run-id", rid,
            "--runs-root", str(root),
        ],
        cwd=str(_REPO_ROOT),
        stdout=log_file,
        stderr=subprocess.STDOUT,
    )
    return rid


def tail_log(run_id: str, max_chars: int = 6000) -> str:
    path = runs_root() / run_id / "logs" / "pipeline.log"
    if not path.is_file():
        return ""
    text = path.read_text(encoding="utf-8", errors="replace")
    return text[-max_chars:]


# ---------------------------------------------------------------------------
# Timing frames
# ---------------------------------------------------------------------------


def df_stage_timings(run: dict) -> pd.DataFrame:
    rows = [
        {"stage": s.get("name"), "duration_s": s.get("duration_s", 0), "status": s.get("status")}
        for s in run.get("stages", [])
    ]
    return pd.DataFrame(rows)


def df_step_timings(run: dict, stage_name: str) -> pd.DataFrame:
    for s in run.get("stages", []):
        if s.get("name") == stage_name:
            rows = [
                {"program": st.get("name"), "duration_s": st.get("duration_s", 0),
                 "status": st.get("status")}
                for st in s.get("steps", [])
            ]
            return pd.DataFrame(rows).sort_values("duration_s", ascending=False)
    return pd.DataFrame(columns=["program", "duration_s", "status"])


def stages_with_steps(run: dict) -> list[str]:
    return [s.get("name") for s in run.get("stages", []) if s.get("steps")]


def df_stage_timings_multi(runs: list[dict]) -> pd.DataFrame:
    rows = []
    for r in runs:
        for s in r.get("stages", []):
            rows.append({"run_id": r.get("run_id"), "stage": s.get("name"),
                         "duration_s": s.get("duration_s", 0)})
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Token / cost frames
# ---------------------------------------------------------------------------


def df_tokens_by_stage(run: dict) -> pd.DataFrame:
    rows = []
    for s in run.get("stages", []):
        tok = s.get("tokens", {}) if isinstance(s.get("tokens"), dict) else {}
        if tok.get("total_tokens", 0):
            rows.append({"stage": s.get("name"),
                         "input_tokens": tok.get("input_tokens", 0),
                         "output_tokens": tok.get("output_tokens", 0),
                         "total_tokens": tok.get("total_tokens", 0),
                         "cost": tok.get("cost", 0)})
    return pd.DataFrame(rows)


def df_tokens_by_program(run: dict) -> pd.DataFrame:
    rows = []
    for s in run.get("stages", []):
        for st in s.get("steps", []):
            tok = st.get("tokens", {}) if isinstance(st.get("tokens"), dict) else {}
            if tok.get("total_tokens", 0):
                rows.append({"program": st.get("name"), "stage": s.get("name"),
                             "total_tokens": tok.get("total_tokens", 0),
                             "cost": tok.get("cost", 0)})
    return pd.DataFrame(rows).sort_values("total_tokens", ascending=False) if rows else pd.DataFrame(
        columns=["program", "stage", "total_tokens", "cost"]
    )


def models_used(run: dict) -> list[str]:
    """Distinct model id(s) across all LLM calls in a run."""
    models: set[str] = set()
    for s in run.get("stages", []):
        for c in s.get("calls", []):
            if c.get("model"):
                models.add(str(c["model"]))
        for st in s.get("steps", []):
            for c in st.get("calls", []):
                if c.get("model"):
                    models.add(str(c["model"]))
    return sorted(models)


def df_runs_cost(runs: list[dict]) -> pd.DataFrame:
    """One row per run: model(s) + token/cost totals (newest first)."""
    rows = []
    for r in runs:
        t = r.get("totals", {}) if isinstance(r.get("totals"), dict) else {}
        rows.append({
            "run_id": r.get("run_id"),
            "codebase": r.get("codebase"),
            "status": r.get("status"),
            "models": ", ".join(models_used(r)) or "—",
            "input_tokens": t.get("input_tokens", 0),
            "output_tokens": t.get("output_tokens", 0),
            "total_tokens": t.get("total_tokens", 0),
            "cost": t.get("cost", 0),
            "started_at": r.get("started_at"),
        })
    return pd.DataFrame(rows)


def df_runs_timing(runs: list[dict]) -> pd.DataFrame:
    """One row per run: total duration + a column per stage (newest first)."""
    rows = []
    for r in runs:
        t = r.get("totals", {}) if isinstance(r.get("totals"), dict) else {}
        row = {
            "run_id": r.get("run_id"),
            "codebase": r.get("codebase"),
            "status": r.get("status"),
            "total_s": t.get("duration_s", 0),
            "started_at": r.get("started_at"),
        }
        for s in r.get("stages", []):
            row[str(s.get("name"))] = s.get("duration_s", 0)
        rows.append(row)
    return pd.DataFrame(rows)


def timing_kpis(runs: list[dict]) -> dict:
    """High-level timing KPIs across all runs."""
    durations = [(r, float((r.get("totals", {}) or {}).get("duration_s", 0))) for r in runs]
    cumulative = round(sum(d for _, d in durations), 3)
    slowest = max(durations, key=lambda x: x[1]) if durations else (None, 0)
    return {
        "total_runs": len(runs),
        "cumulative_s": cumulative,
        "avg_run_s": round(cumulative / len(runs), 3) if runs else 0,
        "slowest_run": (slowest[0] or {}).get("run_id") if slowest[0] else None,
        "slowest_run_s": slowest[1],
    }


def cost_kpis(runs: list[dict]) -> dict:
    """High-level token/cost KPIs across all runs."""
    def _t(r, k):
        return float((r.get("totals", {}) or {}).get(k, 0))

    return {
        "total_runs": len(runs),
        "total_tokens": int(sum(_t(r, "total_tokens") for r in runs)),
        "total_cost": round(sum(_t(r, "cost") for r in runs), 4),
        "total_calls": int(sum(_t(r, "calls") for r in runs)),
    }


def run_totals(run: dict) -> dict:
    return run.get("totals", {}) if isinstance(run.get("totals"), dict) else {}


def df_purpose(run: dict) -> pd.DataFrame:
    pb = run.get("purpose_breakdown", {}) if isinstance(run.get("purpose_breakdown"), dict) else {}
    rows = [{"purpose": p, "total_tokens": v.get("total_tokens", 0),
             "input_tokens": v.get("input_tokens", 0), "output_tokens": v.get("output_tokens", 0),
             "cost": v.get("cost", 0), "calls": v.get("calls", 0)}
            for p, v in pb.items()]
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def load_validation_report(run: dict) -> dict | None:
    import json

    path = Path(str(run.get("run_dir", ""))) / "output" / "validation_report.json"
    if not path.is_file():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


def validation_kpis(report: dict) -> dict:
    """High-level validation KPIs for a run (for the colored overview)."""
    reports = report.get("reports", [])
    total = len(reports)
    passed = sum(1 for r in reports if r.get("passed") and not r.get("runtime_error"))
    errored = sum(1 for r in reports if r.get("runtime_error"))
    failed = total - passed - errored
    analytic = sum(int(r.get("metrics", {}).get("analytic_diffs", 0)) for r in reports)
    aesthetic = sum(int(r.get("metrics", {}).get("aesthetic_diffs", 0)) for r in reports)
    unmatched = len(report.get("unmatched_actual", [])) + len(report.get("unmatched_expected", []))
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "errored": errored,
        "analytic": analytic,
        "aesthetic": aesthetic,
        "unmatched": unmatched,
        "pass_rate": round(passed / total * 100, 1) if total else 0.0,
    }


def df_validation_datasets(report: dict) -> pd.DataFrame:
    rows = []
    for r in report.get("reports", []):
        m = r.get("metrics", {})
        rows.append({
            "dataset": r.get("dataset_id"),
            "produced_by": r.get("produced_by"),
            "result": "error" if r.get("runtime_error") else ("pass" if r.get("passed") else "FAIL"),
            "analytic": m.get("analytic_diffs", 0),
            "aesthetic": m.get("aesthetic_diffs", 0),
            "rows_actual": m.get("rows_actual"),
            "rows_expected": m.get("rows_expected"),
        })
    return pd.DataFrame(rows)


def dataset_report(report: dict, dataset_id: str) -> dict | None:
    for r in report.get("reports", []):
        if r.get("dataset_id") == dataset_id:
            return r
    return None


def side_by_side(run: dict, dataset_id: str):
    """Return ``(actual_df, expected_df, reconcile_result)`` for one dataset.

    Loads the run's persisted candidate output and reference file, then re-runs the
    reconciliation so the UI can show both frames and the precise diffs.
    """
    import json

    from sas2py.reconcile import reconcile
    from sas2py.stages import validator as V

    run_dir = Path(str(run.get("run_dir", "")))
    manifest = json.loads((run_dir / "output" / "run_manifest.json").read_text(encoding="utf-8"))
    meta = manifest.get(dataset_id)
    if not meta:
        return None, None, None
    actual = V._read_store_file(Path(str(meta["file"])))
    exp_index = V._index_expected(run_dir / "expected")
    exp_path = exp_index.get(V._safe_key(dataset_id))
    if exp_path is None:
        return actual, None, None
    expected = V._read_expected(exp_path)
    result = reconcile(actual, expected, config().tolerances)
    return actual, expected, result


def value_diff_columns(result) -> set[str]:
    """Columns carrying an analytic VALUE/DTYPE diff (for highlighting)."""
    cols: set[str] = set()
    if result is None:
        return cols
    for d in result.diffs:
        if d.column and d.severity == "analytic":
            cols.add(d.column)
    return cols


def df_feedback_trend(runs_for_codebase: list[dict]) -> pd.DataFrame:
    """Total analytic diffs per run (chronological) — feedback should trend down."""
    rows = []
    for r in sorted(runs_for_codebase, key=lambda d: str(d.get("started_at", ""))):
        v = r.get("validation", {}) if isinstance(r.get("validation"), dict) else {}
        datasets = v.get("datasets", {}) if isinstance(v, dict) else {}
        total = sum(int(d.get("analytic_diffs", 0)) for d in datasets.values())
        failed = sum(1 for d in datasets.values() if not d.get("passed"))
        rows.append({"run_id": r.get("run_id"), "started_at": r.get("started_at"),
                     "total_analytic_diffs": total, "datasets_failing": failed,
                     "status": r.get("status")})
    return pd.DataFrame(rows)


def df_dataset_deltas(run_a: dict, run_b: dict) -> pd.DataFrame:
    """Per-dataset analytic-diff comparison between two runs (B − A)."""
    def _ds(run):
        v = run.get("validation", {}) if isinstance(run.get("validation"), dict) else {}
        return v.get("datasets", {}) if isinstance(v, dict) else {}

    a, b = _ds(run_a), _ds(run_b)
    rows = []
    for ds in sorted(set(a) | set(b)):
        an = int(a.get(ds, {}).get("analytic_diffs", 0)) if ds in a else None
        bn = int(b.get(ds, {}).get("analytic_diffs", 0)) if ds in b else None
        delta = (bn - an) if (an is not None and bn is not None) else None
        rows.append({"dataset": ds, "run_A_analytic": an, "run_B_analytic": bn, "delta": delta})
    return pd.DataFrame(rows)
