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
from pathlib import Path

from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage

logger = logging.getLogger(__name__)

_NOT_IMPLEMENTED = (
    "translate",
    "run",
    "validate",
    "debug",
)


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
