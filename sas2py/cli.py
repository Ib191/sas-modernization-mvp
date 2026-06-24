"""Command-line entry point that wires the six pipeline stages (CLAUDE.md §3, §8).

Exposes one subcommand per stage. Today only ``inventory`` (Stage 1) is
implemented; the remaining subcommands are registered but report that their stage
is not yet built, so the unified ``python -m sas2py <stage> ...`` contract is
stable as stages come online.

    inventory → graph → translate → run → validate → debug
"""

from __future__ import annotations

import argparse
import logging
from collections.abc import Sequence
from contextlib import nullcontext as _nullctx
from pathlib import Path

from sas2py.config import load_config
from sas2py.llm.client import LLMError
from sas2py.runner import repo_root
from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage
from sas2py.stages import orchestrator as orchestrator_stage
from sas2py.stages import pipeline as pipeline_stage
from sas2py.stages import translator as translator_stage
from sas2py.stages import validator as validator_stage

logger = logging.getLogger(__name__)

_NOT_IMPLEMENTED = ("debug",)


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level parser with one subcommand per stage."""
    parser = argparse.ArgumentParser(
        prog="sas2py",
        description="SAS-to-Python transpiler (CLAUDE.md §3 six-stage pipeline).",
    )
    sub = parser.add_subparsers(dest="stage", required=True)

    inv = sub.add_parser("inventory", help="Stage 1 — parse codebase into inventory.")
    inv.add_argument("--codebase-folder", required=True, type=Path)
    inv.add_argument("--output-dir", type=Path, default=Path("output"))
    inv.set_defaults(func=cmd_inventory)

    gr = sub.add_parser("graph", help="Stage 2 — build the dependency graph.")
    gr.add_argument("--codebase-folder", required=True, type=Path)
    gr.add_argument("--output-dir", type=Path, default=Path("output"))
    gr.add_argument("--program", type=str, default=None)
    gr.set_defaults(func=cmd_graph)

    tr = sub.add_parser("translate", help="Stage 3 — translate SAS to runnable Python.")
    tr.add_argument("--codebase-folder", type=Path, default=None)
    tr.add_argument("--output-dir", type=Path, default=Path("output"))
    tr.add_argument("--built-dir", type=Path, default=Path("built"))
    tr.add_argument("--max-attempts", type=int, default=5)
    tr.add_argument("--no-run", action="store_true")
    tr.add_argument("--smoke-test", action="store_true")
    tr.add_argument("--run-id", type=str, default=None, help="Record telemetry into this run.")
    tr.set_defaults(func=cmd_translate)

    pl = sub.add_parser("pipeline", help="Run all stages end-to-end under one run id (telemetry).")
    pl.add_argument("--codebase-folder", required=True, type=Path)
    pl.add_argument("--expected-dir", type=Path, default=Path("workspace/expected"))
    pl.add_argument("--runs-root", type=Path, default=None)
    pl.add_argument("--run-id", type=str, default=None)
    pl.add_argument("--max-attempts", type=int, default=5)
    pl.set_defaults(func=cmd_pipeline)

    rn = sub.add_parser("run", help="Stage 4 — orchestrate the translated pipeline.")
    rn.add_argument("--codebase-folder", required=True, type=Path)
    rn.add_argument("--output-dir", type=Path, default=Path("output"))
    rn.add_argument("--built-dir", type=Path, default=Path("built"))
    rn.add_argument("--jobs", type=int, default=1)
    rn.add_argument("--resume", action="store_true")
    rn.add_argument("--from", dest="from_program", type=str, default=None)
    rn.add_argument("--only", nargs="+", type=str, default=None)
    rn.add_argument("--clean", action="store_true")
    rn.add_argument("--run-id", type=str, default=None, help="Record telemetry into this run.")
    rn.set_defaults(func=cmd_run)

    va = sub.add_parser("validate", help="Stage 5 — reconcile outputs against reference SAS.")
    va.add_argument("--codebase-folder", required=True, type=Path)
    va.add_argument("--output-dir", type=Path, default=Path("output"))
    va.add_argument("--expected-dir", type=Path, default=Path("workspace/expected"))
    va.add_argument("--outputs-dir", type=Path, default=Path("workspace/outputs"))
    va.add_argument("--no-llm", action="store_true",
                    help="Rule-based lessons only; skip LLM enrichment.")
    va.add_argument("--run-id", type=str, default=None, help="Record telemetry into this run.")
    va.set_defaults(func=cmd_validate)

    for name in _NOT_IMPLEMENTED:
        p = sub.add_parser(name, help=f"Stage not yet implemented ({name}).")
        p.add_argument("--codebase-folder", type=Path, default=None)
        p.add_argument("--output-dir", type=Path, default=Path("output"))
        p.set_defaults(func=_make_not_implemented(name))

    return parser


def cmd_inventory(args: argparse.Namespace) -> int:
    """Run Stage 1 (inventory) — see :mod:`sas2py.stages.inventory`."""
    folder: Path = args.codebase_folder
    if not folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", folder)
        return 2
    inv = inventory_stage.run_inventory(folder, args.output_dir)
    print(
        f"inventory: {inv.stats.programs} programs, {inv.stats.procs} procs, "
        f"{inv.stats.macros} macros, {inv.stats.datasets} datasets, "
        f"{inv.stats.columns} columns, {inv.stats.flagged} flagged → "
        f"{args.output_dir}/inventory.json"
    )
    return 0


def cmd_graph(args: argparse.Namespace) -> int:
    """Run Stage 2 (graph) — see :mod:`sas2py.stages.graph`."""
    try:
        graph = graph_stage.run_graph(args.output_dir, program=args.program)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    except KeyError as exc:
        logger.error("%s", exc)
        return 2
    print(
        f"graph: {graph.stats.programs} programs, "
        f"{graph.stats.edges['depends_on']} depends_on edges, "
        f"is_dag={graph.stats.is_dag}, cycles={graph.stats.cycles} → "
        f"{args.output_dir}/graph.json"
    )
    return 0


def _open_telemetry(run_id: str | None, config):
    """Open a telemetry recorder for ``run_id`` (per-stage ``--run-id``), or ``None``."""
    if not run_id:
        return None
    from sas2py.telemetry import Telemetry, default_runs_root

    return Telemetry.open(default_runs_root(repo_root()), run_id, config.pricing)


def cmd_pipeline(args: argparse.Namespace) -> int:
    """Run all stages end-to-end under one run id — see :mod:`sas2py.stages.pipeline`."""
    return pipeline_stage.main([
        "--codebase-folder", str(args.codebase_folder),
        "--expected-dir", str(args.expected_dir),
        "--max-attempts", str(args.max_attempts),
        *(["--run-id", args.run_id] if args.run_id else []),
        *(["--runs-root", str(args.runs_root)] if args.runs_root else []),
    ])


def cmd_translate(args: argparse.Namespace) -> int:
    """Run Stage 3 (translator) — delegates to :func:`sas2py.stages.translator.main`."""
    if args.run_id and not args.smoke_test:
        return _translate_with_telemetry(args)
    argv = [
        "--output-dir", str(args.output_dir),
        "--built-dir", str(args.built_dir),
        "--max-attempts", str(args.max_attempts),
    ]
    if args.codebase_folder is not None:
        argv += ["--codebase-folder", str(args.codebase_folder)]
    if args.no_run:
        argv.append("--no-run")
    if args.smoke_test:
        argv.append("--smoke-test")
    return translator_stage.main(argv)


def _translate_with_telemetry(args: argparse.Namespace) -> int:
    """Translate while recording timing+tokens into an existing run (``--run-id``)."""
    from sas2py.telemetry import RecordingClient

    if args.codebase_folder is None or not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is required: %s", args.codebase_folder)
        return 2
    config = load_config(repo_root() / "config" / "config.yaml")
    try:
        client = translator_stage._build_real_client(config)
    except LLMError as exc:
        logger.error("%s", exc)
        return 2
    tel = _open_telemetry(args.run_id, config)
    recording = RecordingClient(client, tel)
    with tel.stage("translate"):
        result = translator_stage.run_translation(
            args.codebase_folder, args.output_dir, args.built_dir, recording, config,
            max_attempts=args.max_attempts, run_loop=not args.no_run, telemetry=tel,
        )
    tel.flush()
    print(f"translate: recorded into run {args.run_id} (halted_at={result.halted_at})")
    return 1 if result.halted_at else 0


def cmd_run(args: argparse.Namespace) -> int:
    """Run Stage 4 (orchestrator) — see :mod:`sas2py.stages.orchestrator`."""
    if not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", args.codebase_folder)
        return 2
    config = load_config(repo_root() / "config" / "config.yaml")
    tel = _open_telemetry(args.run_id, config)
    try:
        with (tel.stage("run") if tel else _nullctx()) as run_stage:
            report = orchestrator_stage.run_orchestration(
                args.codebase_folder, args.output_dir, args.built_dir,
                jobs=args.jobs, resume=args.resume, from_program=args.from_program,
                only=args.only, clean=args.clean,
            )
            if tel and run_stage is not None:
                _record_run_steps(run_stage, report)
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    if tel:
        tel.flush()
    print(
        f"run: {dict(sorted(report.by_status().items()))} · "
        f"{len(report.candidate_outputs)} candidate outputs → "
        f"{args.output_dir}/run_report.md"
    )
    return 0


def _record_run_steps(run_stage, report) -> None:
    """Append per-program steps (from the orchestrator report) to the run stage."""
    from sas2py.telemetry import ST_FAILED, ST_OK, ST_SKIPPED, StepRecord

    status_map = {
        orchestrator_stage.STATUS_RAN_OK: ST_OK,
        orchestrator_stage.STATUS_FAILED: ST_FAILED,
        orchestrator_stage.STATUS_SKIPPED: ST_SKIPPED,
    }
    for pr in report.runs:
        run_stage.steps.append(
            StepRecord(name=pr.program_id,
                       status=status_map.get(pr.status, pr.status),
                       duration_s=pr.duration_s)
        )


def cmd_validate(args: argparse.Namespace) -> int:
    """Run Stage 5 (validator) — see :mod:`sas2py.stages.validator`."""
    if not args.codebase_folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", args.codebase_folder)
        return 2
    config = load_config(repo_root() / "config" / "config.yaml")
    tel = _open_telemetry(args.run_id, config)

    llm = None
    if not args.no_llm:
        try:
            llm = translator_stage._build_real_client(config)
        except LLMError as exc:
            logger.warning("no LLM available (%s); lessons will be rule-based only.", exc)
    if tel is not None and llm is not None:
        from sas2py.telemetry import RecordingClient

        llm = RecordingClient(llm, tel)

    try:
        with (tel.stage("validate") if tel else _nullctx()):
            summary = validator_stage.run_validation(
                args.codebase_folder, args.output_dir,
                expected_dir=args.expected_dir, outputs_dir=args.outputs_dir,
                config=config, llm=llm, telemetry=tel,
            )
    except FileNotFoundError as exc:
        logger.error("%s", exc)
        return 2
    if tel:
        tel.flush()

    counts = summary.counts()
    print(
        f"validate: {counts} → {args.output_dir}/validation_report.md · "
        f"lessons → {args.output_dir}/lessons_learned.md"
    )
    return 1 if counts["failed"] or counts["errored"] else 0


def _make_not_implemented(stage: str):
    def _cmd(args: argparse.Namespace) -> int:
        logger.error("Stage '%s' is not implemented yet (scaffold).", stage)
        return 1

    return _cmd


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point (the ``sas2py`` console script)."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
