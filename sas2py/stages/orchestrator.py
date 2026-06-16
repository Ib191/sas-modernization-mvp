"""Stage 4 — Orchestrator: the canonical DAG executor over ``graph.json`` (§3.4).

Runs the translated pipeline in dependency order and **persists the output
datasets it produces** — the candidate outputs the Validation phase reconciles
against the SAS ground truth. It supersedes the translator's temporary in-order
run-driver: the translator now only translates + statically verifies; the
orchestrator is the pipeline executor.

WORK isolation (CLAUDE.md §4)
-----------------------------
SAS ``WORK`` is per-session, so WORK / temporary datasets are scoped **per
program** (each program gets its own WORK namespace via the scope-aware
:class:`~sas2py.datastore.DataStore`). Permanent-library datasets and ``file:``
inputs are **shared** across programs — that is the only channel of true
cross-program lineage. Same-named WORK datasets in independent programs therefore
neither collide nor leak.

Execution model
---------------
Topological order from ``graph.json``; sequential and deterministic by default.
For each program the orchestrator decides RUN vs SKIP:

- ``not_translated``    — translation status != ``translated_ok``;
- ``missing_input``     — a required EXTERNAL input is absent (environmental, kept
  distinct from a defect);
- ``blocked_upstream``  — a required SHARED input was not produced because its
  producer was skipped/failed (records the dependency);
- ``cyclic_dependency`` — the program is in a cyclic SCC (skip the SCC + downstream);
- else RUN in an isolated subprocess; a runtime failure is recorded as ``failed``
  and its block propagates to downstream consumers.

No reconciliation, no LLM calls, no auto-fix — failures are reported
(reconciliation-driven debugging is Stage 6).
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sas2py.datastore import DataStore, is_work_id, safe_filename
from sas2py.runner import repo_root, run_script

logger = logging.getLogger(__name__)

# Per-program status / reason vocabulary.
STATUS_RAN_OK = "ran_ok"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"
REASON_NOT_TRANSLATED = "not_translated"
REASON_MISSING_INPUT = "missing_input"
REASON_BLOCKED = "blocked_upstream"
REASON_CYCLIC = "cyclic_dependency"
REASON_RESUMED = "resumed"
REASON_OUT_OF_SCOPE = "out_of_run_scope"


@dataclass
class ProgramRun:
    """Outcome of one program in the orchestrated run."""

    program_id: str
    relative_path: str
    status: str
    reason: str | None = None
    duration_s: float = 0.0
    datasets_produced: list[str] = field(default_factory=list)
    blocking: list[dict[str, str]] = field(default_factory=list)  # [{dataset, producer}]
    missing: list[str] = field(default_factory=list)
    error: str | None = None


@dataclass
class OrchestratorReport:
    """Aggregate result of an orchestrated run."""

    codebase: str
    generated_at: str
    jobs: int
    order: list[str] = field(default_factory=list)
    runs: list[ProgramRun] = field(default_factory=list)
    candidate_outputs: dict[str, dict[str, Any]] = field(default_factory=dict)

    def by_status(self) -> dict[str, int]:
        counts: dict[str, int] = defaultdict(int)
        for r in self.runs:
            key = r.status if r.status != STATUS_SKIPPED else f"skipped:{r.reason}"
            counts[key] += 1
        return dict(counts)


# ---------------------------------------------------------------------------
# Artifact loading + indexing
# ---------------------------------------------------------------------------


@dataclass
class _Plan:
    """Everything derived from the Stage 1/2/3 artifacts needed to orchestrate."""

    order: list[str]
    cyclic: set[str]
    program_rel: dict[str, str]
    py_relpath: dict[str, str]
    trans_status: dict[str, str]
    reads: dict[str, set[str]]
    writes: dict[str, set[str]]
    writer_programs: dict[str, set[str]]
    ds_role: dict[str, str]
    shared_producers: dict[str, set[str]]


def _load_plan(output_dir: Path) -> _Plan:
    inv = _load_json(output_dir / "inventory.json")
    graph = _load_json(output_dir / "graph.json")
    report = _load_json(output_dir / "translation_report.json")

    program_rel: dict[str, str] = {}
    reads: dict[str, set[str]] = defaultdict(set)
    writes: dict[str, set[str]] = defaultdict(set)
    ds_role: dict[str, str] = {}
    for node in inv.get("nodes", []):
        kind = node.get("kind")
        if kind == "program":
            program_rel[node["id"]] = node["source"]["relative_path"]
        elif kind == "proc":
            for r in node.get("reads", []):
                reads[node["program"]].add(r["dataset_id"])
            for w in node.get("writes", []):
                writes[node["program"]].add(w["dataset_id"])
        elif kind == "dataset":
            ds_role[node["id"]] = node["attrs"]["role"]

    order = list(graph.get("program_execution_order", []))
    cyclic: set[str] = set()
    for cyc in graph.get("cycles", []):
        cyclic.update(cyc.get("programs", []))
    writer_programs = {
        ds: set(lin.get("writer_programs", []))
        for ds, lin in graph.get("dataset_lineage", {}).items()
    }

    trans_status = {f["program_id"]: f["status"] for f in report.get("files", [])}
    py_relpath = {f["program_id"]: f["py_relpath"] for f in report.get("files", [])}

    shared_producers: dict[str, set[str]] = {}
    for pid in order:
        deps: set[str] = set()
        for d in reads.get(pid, set()):
            if is_work_id(d):
                continue
            deps.update(p for p in writer_programs.get(d, set()) if p != pid)
        shared_producers[pid] = deps

    return _Plan(
        order=order,
        cyclic=cyclic,
        program_rel=program_rel,
        py_relpath=py_relpath,
        trans_status=trans_status,
        reads=dict(reads),
        writes=dict(writes),
        writer_programs=writer_programs,
        ds_role=ds_role,
        shared_producers=shared_producers,
    )


def _load_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found — run the prior stages first.")
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Run scope (--from / --only)
# ---------------------------------------------------------------------------


def _run_scope(
    plan: _Plan, from_program: str | None, only: list[str] | None
) -> set[str]:
    """The set of programs to actually execute, honoring --from / --only."""
    if only:
        want = set(only)
        frontier = list(only)
        while frontier:  # include required upstream (transitive shared producers)
            p = frontier.pop()
            for up in plan.shared_producers.get(p, set()):
                if up not in want:
                    want.add(up)
                    frontier.append(up)
        return want
    if from_program and from_program in plan.order:
        i = plan.order.index(from_program)
        return set(plan.order[i:])
    return set(plan.order)


# ---------------------------------------------------------------------------
# Core execution
# ---------------------------------------------------------------------------


def run_orchestration(
    codebase_folder: Path,
    output_dir: Path,
    built_dir: Path,
    *,
    work_dir: Path | None = None,
    outputs_dir: Path | None = None,
    jobs: int = 1,
    resume: bool = False,
    from_program: str | None = None,
    only: list[str] | None = None,
    clean: bool = False,
    timeout: float = 300.0,
) -> OrchestratorReport:
    """Execute the translated pipeline in dependency order, persisting outputs.

    Returns
    -------
    OrchestratorReport
        Per-program statuses + the candidate outputs exported for validation. Also
        written to ``<output_dir>/run_report.{json,md}`` and
        ``<output_dir>/run_manifest.json``; candidate outputs to ``outputs_dir``.
    """
    plan = _load_plan(output_dir)
    basename = codebase_folder.name
    built_basename = built_dir / basename
    work = work_dir or (repo_root() / "workspace" / "work")
    outs = outputs_dir or (repo_root() / "workspace" / "outputs")

    if clean:
        for d in (work, outs):
            if d.exists():
                shutil.rmtree(d)
    work.mkdir(parents=True, exist_ok=True)
    outs.mkdir(parents=True, exist_ok=True)

    if jobs > 1:
        # OPEN QUESTION: independent-branch parallelism. The spec marks --jobs
        # optional / off by default; v1 executes sequentially for determinism.
        # Parallelizing ready branches (a Kahn level over shared producers, run via
        # a process pool) is the next step — kept out of v1 to avoid nondeterminism
        # in the candidate outputs the Validation phase consumes.
        logger.warning("--jobs %d requested; v1 runs sequentially (see OPEN QUESTION).", jobs)

    store = DataStore(work, input_root=codebase_folder, isolated=True)
    run_set = _run_scope(plan, from_program, only)

    shared_ds = {
        d
        for pid in plan.order
        for d in (plan.reads.get(pid, set()) | plan.writes.get(pid, set()))
        if not is_work_id(d)
    }
    shared_available = {d for d in shared_ds if store.can_resolve(d)}
    produced_shared: dict[str, str] = {}

    report = OrchestratorReport(
        codebase=basename,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        jobs=jobs,
        order=plan.order,
    )

    for pid in plan.order:
        run = _execute_program(
            pid, plan, run_set, store, shared_available, produced_shared,
            codebase_folder, built_basename, resume, timeout,
        )
        report.runs.append(run)

    report.candidate_outputs = _export_outputs(store, produced_shared, plan.ds_role, outs)
    _write_reports(report, output_dir)
    return report


def _execute_program(
    pid: str,
    plan: _Plan,
    run_set: set[str],
    store: DataStore,
    shared_available: set[str],
    produced_shared: dict[str, str],
    codebase_folder: Path,
    built_basename: Path,
    resume: bool,
    timeout: float,
) -> ProgramRun:
    """Decide RUN vs SKIP for one program, execute if RUN, and record the outcome."""
    rel = plan.program_rel.get(pid, "?")
    run = ProgramRun(pid, rel, status=STATUS_SKIPPED)

    # Out of run scope (--from / --only): don't run, but surface existing shared
    # outputs so downstream is not falsely blocked.
    if pid not in run_set:
        for d in plan.writes.get(pid, set()):
            if not is_work_id(d) and store.can_resolve(d):
                shared_available.add(d)
        run.reason = REASON_OUT_OF_SCOPE
        return run

    if plan.trans_status.get(pid) != "translated_ok":
        run.reason = REASON_NOT_TRANSLATED
        return run
    if pid in plan.cyclic:
        run.reason = REASON_CYCLIC
        return run

    # Required SHARED inputs (WORK is per-program, never a cross-program dependency).
    required = {d for d in plan.reads.get(pid, set()) if not is_work_id(d)}
    required -= {d for d in plan.writes.get(pid, set()) if not is_work_id(d)}
    for d in sorted(required):
        if d in shared_available:
            continue
        producers = plan.writer_programs.get(d, set()) - {pid}
        if producers:
            run.blocking.append({"dataset": d, "producer": sorted(producers)[0]})
        else:
            run.missing.append(d)
    if run.blocking:
        run.reason = REASON_BLOCKED
        return run
    if run.missing:
        run.reason = REASON_MISSING_INPUT
        return run

    shared_writes = sorted(d for d in plan.writes.get(pid, set()) if not is_work_id(d))

    # --resume: skip work whose outputs already exist.
    if resume and shared_writes and all(store.can_resolve(d) for d in shared_writes):
        run.status = STATUS_RAN_OK
        run.reason = REASON_RESUMED
        for d in shared_writes:
            shared_available.add(d)
            produced_shared.setdefault(d, pid)
            run.datasets_produced.append(d)
        return run

    # RUN in an isolated subprocess scoped to this program.
    py_path = built_basename / plan.py_relpath.get(pid, str(Path(rel).with_suffix(".py")))
    if not py_path.is_file():
        run.reason = REASON_NOT_TRANSLATED
        run.error = f"built module not found: {py_path}"
        return run

    t0 = time.perf_counter()
    result = run_script(
        py_path, work_dir=store.work_root, input_root=codebase_folder,
        isolated=True, scope=pid, timeout=timeout,
    )
    run.duration_s = round(time.perf_counter() - t0, 3)
    if result.ok:
        run.status = STATUS_RAN_OK
        for d in shared_writes:
            if store.exists(d):
                shared_available.add(d)
                produced_shared[d] = pid
                run.datasets_produced.append(d)
    else:
        run.status = STATUS_FAILED
        run.error = result.error_text[-2000:]
    return run


# ---------------------------------------------------------------------------
# Candidate-output export (the deliverable for Validation)
# ---------------------------------------------------------------------------


def _export_outputs(
    store: DataStore, produced_shared: dict[str, str], ds_role: dict[str, str], outs: Path
) -> dict[str, dict[str, Any]]:
    """Persist produced shared/output-role datasets to ``outs`` + a manifest entry."""
    import pandas as pd

    manifest: dict[str, dict[str, Any]] = {}
    for dataset_id, producer in produced_shared.items():
        try:
            frame = store.load(dataset_id)
        except FileNotFoundError:
            continue
        path = outs / f"{safe_filename(dataset_id)}.parquet"
        try:
            frame.to_parquet(path, index=False)
        except Exception:  # noqa: BLE001 - parquet engine may be unavailable
            path = path.with_suffix(".pkl")
            frame.to_pickle(path)
        manifest[dataset_id] = {
            "file": str(path),
            "rows": int(len(frame)),
            "cols": int(frame.shape[1]),
            "role": ds_role.get(dataset_id, "unknown"),
            "produced_by": producer,
        }
    return manifest


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def _write_reports(report: OrchestratorReport, output_dir: Path) -> None:
    output_dir.mkdir(parents=True, exist_ok=True)
    doc = {
        "codebase": report.codebase,
        "generated_at": report.generated_at,
        "jobs": report.jobs,
        "summary": {
            "counts": report.by_status(),
            "candidate_outputs": sorted(report.candidate_outputs),
            "incomplete_flows": [
                {"program": r.program_id, "status": r.status, "reason": r.reason}
                for r in report.runs
                if r.status != STATUS_RAN_OK
            ],
        },
        "order": report.order,
        "programs": [
            {
                "program_id": r.program_id,
                "relative_path": r.relative_path,
                "status": r.status,
                "reason": r.reason,
                "duration_s": r.duration_s,
                "datasets_produced": r.datasets_produced,
                "blocking": r.blocking,
                "missing": r.missing,
                "error": r.error,
            }
            for r in report.runs
        ],
        "candidate_outputs": report.candidate_outputs,
    }
    (output_dir / "run_report.json").write_text(
        json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (output_dir / "run_manifest.json").write_text(
        json.dumps(report.candidate_outputs, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (output_dir / "run_report.md").write_text(_render_md(report), encoding="utf-8")


def _render_md(report: OrchestratorReport) -> str:
    counts = report.by_status()
    lines = [f"# Orchestrator run report — `{report.codebase}`", ""]
    summary = " · ".join(f"{k}: {v}" for k, v in sorted(counts.items())) or "no programs"
    lines.append(f"_Generated {report.generated_at} · jobs={report.jobs} · {summary}_")
    lines.append("")
    lines.append("| status | program | source | dur(s) | produced / reason |")
    lines.append("|---|---|---|---|---|")
    for r in report.runs:
        if r.status == STATUS_RAN_OK:
            detail = ", ".join(r.datasets_produced) or (r.reason or "—")
        elif r.status == STATUS_FAILED:
            detail = "runtime error"
        elif r.reason == REASON_BLOCKED:
            detail = "needs " + ", ".join(f"{b['dataset']}←{b['producer']}" for b in r.blocking)
        elif r.reason == REASON_MISSING_INPUT:
            detail = "missing " + ", ".join(r.missing)
        else:
            detail = r.reason or "—"
        label = r.status if r.status != STATUS_SKIPPED else f"skipped:{r.reason}"
        lines.append(
            f"| {label} | `{r.program_id}` | `{r.relative_path}` | {r.duration_s} | {detail} |"
        )
    lines.append("")

    lines.append("## Candidate outputs (for Validation)")
    lines.append("")
    if report.candidate_outputs:
        lines.append("| dataset | role | rows | cols | file |")
        lines.append("|---|---|---|---|---|")
        for ds, meta in report.candidate_outputs.items():
            lines.append(
                f"| `{ds}` | {meta['role']} | {meta['rows']} | {meta['cols']} | `{meta['file']}` |"
            )
    else:
        lines.append("_None produced._")
    lines.append("")

    failed = [r for r in report.runs if r.status == STATUS_FAILED]
    if failed:
        lines.append("## Failures")
        lines.append("")
        for r in failed:
            lines.append(f"### `{r.program_id}` — `{r.relative_path}`")
            lines.append("```")
            lines.append((r.error or "").strip()[:1500] or "(no error captured)")
            lines.append("```")
            lines.append("")
    lines.append(
        "_Orchestrator = the canonical pipeline executor (supersedes the translator's "
        "in-order driver). WORK is per-program isolated; permanents/files are shared. "
        "No reconciliation here — that is the Validation phase._"
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the orchestrator stage's argument parser (shared with the dispatcher)."""
    parser = argparse.ArgumentParser(
        prog="sas2py run",
        description="Stage 4 — execute the translated pipeline in dependency order.",
    )
    parser.add_argument("--codebase-folder", required=True, type=Path)
    parser.add_argument("--output-dir", type=Path, default=Path("output"))
    parser.add_argument("--built-dir", type=Path, default=Path("built"))
    parser.add_argument("--jobs", type=int, default=1)
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--from", dest="from_program", type=str, default=None)
    parser.add_argument("--only", nargs="+", type=str, default=None)
    parser.add_argument("--clean", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -m sas2py.stages.orchestrator``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    if not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", args.codebase_folder)
        return 2
    try:
        report = run_orchestration(
            args.codebase_folder, args.output_dir, args.built_dir,
            jobs=args.jobs, resume=args.resume, from_program=args.from_program,
            only=args.only, clean=args.clean,
        )
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    print(
        f"run: {dict(sorted(report.by_status().items()))} · "
        f"{len(report.candidate_outputs)} candidate outputs → "
        f"{args.output_dir}/run_report.md"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
