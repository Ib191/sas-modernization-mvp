"""Full-pipeline runner — one command, one run id, full telemetry (CLAUDE.md §3).

Runs the six stages end to end under a single **run id**, into a **per-run isolated
directory** ``workspace/runs/<run_id>/`` (its own ``output/``, ``built/``,
``outputs/``, ``work/``, ``expected/`` copy), recording timing + token/cost telemetry
(:mod:`sas2py.telemetry`) at run → stage → program → LLM-call granularity.

Per-run isolation is what makes the Streamlit UI able to **compare runs** and render
historical **side-by-side** data: each run keeps its own artifacts instead of
overwriting a shared ``workspace/output``.

Feedback handoff
----------------
Before translating, the pipeline seeds the new run's ``output/lessons.json`` from the
**most recent prior run of the same codebase** (found via the telemetry store), so
the translator's existing lessons feed-in runs against the previous run's guidance —
making the feedback loop explicit and measurable across runs.

A "full run" is ``complete`` only when every stage ran and translation did not halt;
a stage that raises marks the run ``failed``; a halted/incomplete flow is ``partial``.
"""

from __future__ import annotations

import argparse
import logging
import shutil
from pathlib import Path

from sas2py.config import Config, load_config, load_secrets
from sas2py.llm.client import CompletionClient, LLMError
from sas2py.runner import repo_root
from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage
from sas2py.stages import orchestrator as orchestrator_stage
from sas2py.stages import translator as translator_stage
from sas2py.stages import validator as validator_stage
from sas2py.telemetry import (
    RUN_COMPLETE,
    RUN_FAILED,
    RUN_PARTIAL,
    ST_FAILED,
    ST_OK,
    ST_SKIPPED,
    RecordingClient,
    StepRecord,
    Telemetry,
    default_runs_root,
    new_run_id,
)
from sas2py.telemetry import list_runs as _list_runs

logger = logging.getLogger(__name__)

# Orchestrator per-program status → telemetry step status.
_RUN_STATUS_MAP = {
    orchestrator_stage.STATUS_RAN_OK: ST_OK,
    orchestrator_stage.STATUS_FAILED: ST_FAILED,
    orchestrator_stage.STATUS_SKIPPED: ST_SKIPPED,
}


def run_pipeline(
    codebase_folder: Path,
    expected_dir: Path,
    *,
    config: Config,
    llm: CompletionClient,
    run_id: str | None = None,
    runs_root: Path | None = None,
    max_attempts: int = 5,
    timeout: float = 300.0,
) -> Telemetry:
    """Execute all stages under one run id into a per-run dir; return the recorder.

    Parameters
    ----------
    codebase_folder
        The SAS codebase to transpile.
    expected_dir
        Folder of reference (ground-truth) CSV/Excel outputs to reconcile against.
        Copied into the run dir so the run is self-contained.
    config
        Resolved configuration (model/tolerances/pricing).
    llm
        An LLM client (real or fake) — wrapped in a
        :class:`~sas2py.telemetry.RecordingClient` so all calls are costed/timed.
    run_id
        Optional explicit run id; a fresh sortable id is generated otherwise.
    runs_root
        Telemetry store root; defaults to ``workspace/runs``.
    max_attempts
        Per-file translate run/debug budget.
    timeout
        Per-program subprocess timeout for the orchestrator.

    Returns
    -------
    Telemetry
        The recorder (its ``record`` holds the full run; ``run.json`` is on disk).
    """
    runs_root = runs_root or default_runs_root(repo_root())
    rid = run_id or new_run_id()
    codebase_folder = Path(codebase_folder)

    tel = Telemetry.start(
        runs_root,
        codebase=codebase_folder.name,
        codebase_path=codebase_folder,
        expected_dir=expected_dir,
        pricing=config.pricing,
        run_id=rid,
    )
    run_dir = tel.run_dir
    output_dir = run_dir / "output"
    built_dir = run_dir / "built"
    outputs_dir = run_dir / "outputs"
    work_dir = run_dir / "work"
    expected_copy = run_dir / "expected"
    for d in (output_dir, built_dir, outputs_dir, work_dir, expected_copy):
        d.mkdir(parents=True, exist_ok=True)

    # Self-contained run: snapshot the reference outputs into the run dir.
    _copy_expected(expected_dir, expected_copy)
    # Feedback handoff: seed this run with the previous run's lessons for this codebase.
    seeded = _seed_lessons(runs_root, codebase_folder.name, rid, output_dir)
    if seeded:
        tel.record.notes.append(f"seeded_lessons_from:{seeded}")

    recording = RecordingClient(llm, tel)
    halted = False
    try:
        with tel.stage("inventory"):
            inventory_stage.run_inventory(codebase_folder, output_dir)

        with tel.stage("graph"):
            graph_stage.run_graph(output_dir)

        with tel.stage("translate"):
            result = translator_stage.run_translation(
                codebase_folder, output_dir, built_dir, recording, config,
                max_attempts=max_attempts, work_dir=work_dir, telemetry=tel,
            )
            halted = result.halted_at is not None

        with tel.stage("run") as run_stage:
            report = orchestrator_stage.run_orchestration(
                codebase_folder, output_dir, built_dir,
                work_dir=work_dir, outputs_dir=outputs_dir, clean=True, timeout=timeout,
            )
            for pr in report.runs:
                run_stage.steps.append(
                    StepRecord(
                        name=pr.program_id,
                        status=_RUN_STATUS_MAP.get(pr.status, pr.status),
                        duration_s=pr.duration_s,
                    )
                )

        with tel.stage("validate"):
            validator_stage.run_validation(
                codebase_folder, output_dir,
                expected_dir=expected_copy, outputs_dir=outputs_dir,
                config=config, llm=recording, telemetry=tel,
            )
    except Exception as exc:  # noqa: BLE001 - record the failure on the run
        logger.error("pipeline failed: %s", exc)
        tel.record.notes.append(f"error:{exc}")
        tel.finish(RUN_FAILED)
        raise

    tel.finish(RUN_PARTIAL if halted else RUN_COMPLETE)
    return tel


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _copy_expected(src: Path, dst: Path) -> None:
    """Copy reference CSV/Excel (+ optional expected_map.json) into the run dir."""
    if not Path(src).is_dir():
        logger.warning("expected dir not found: %s (validation will be unmatched)", src)
        return
    for path in sorted(Path(src).iterdir()):
        if path.is_file() and (
            path.suffix.lower() in {".csv", ".tsv", ".txt", ".xlsx", ".xls", ".xlsm"}
            or path.name == "expected_map.json"
        ):
            shutil.copy2(path, dst / path.name)


def _seed_lessons(runs_root: Path, codebase: str, current_id: str, output_dir: Path) -> str | None:
    """Copy the most recent prior run's ``lessons.json`` into this run's output dir."""
    for prior in _list_runs(runs_root):  # newest first
        if prior.get("run_id") == current_id or prior.get("codebase") != codebase:
            continue
        src = Path(str(prior.get("run_dir", ""))) / "output" / "lessons.json"
        if src.is_file():
            shutil.copy2(src, output_dir / "lessons.json")
            return str(prior.get("run_id"))
    return None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _config_path() -> Path:
    return repo_root() / "config" / "config.yaml"


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the pipeline stage's argument parser (shared with the dispatcher)."""
    parser = argparse.ArgumentParser(
        prog="sas2py pipeline",
        description="Run all stages end-to-end under one run id, with telemetry.",
    )
    parser.add_argument("--codebase-folder", required=True, type=Path)
    parser.add_argument("--expected-dir", type=Path, default=Path("workspace/expected"))
    parser.add_argument("--runs-root", type=Path, default=None)
    parser.add_argument("--run-id", type=str, default=None)
    parser.add_argument("--max-attempts", type=int, default=5)
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -m sas2py.stages.pipeline``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    if not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", args.codebase_folder)
        return 2

    config = load_config(_config_path())
    try:
        secrets = load_secrets(repo_root() / ".env")
        from sas2py.llm.client import LLMClient

        llm: CompletionClient = LLMClient(config, secrets)
    except LLMError as exc:
        logger.error("cannot build LLM client (required for translation): %s", exc)
        return 2

    try:
        tel = run_pipeline(
            args.codebase_folder, args.expected_dir,
            config=config, llm=llm, run_id=args.run_id, runs_root=args.runs_root,
            max_attempts=args.max_attempts,
        )
    except Exception as exc:  # noqa: BLE001 - already recorded; report on CLI
        logger.error("pipeline error: %s", exc)
        return 1

    rec = tel.record
    val = rec.validation.get("counts", {}) if isinstance(rec.validation, dict) else {}
    print(
        f"pipeline: run {rec.run_id} status={rec.status} "
        f"validation={val} -> {tel.run_dir / 'run.json'}"
    )
    return 0 if rec.status == RUN_COMPLETE else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
