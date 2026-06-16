"""Stage 2 — Graph: build the dataset-level dependency DAG (CLAUDE.md §3.2).

Turns the lineage inventory into a **dataset-level** dependency DAG — explicitly
*not* file-level: two files can be at the same "depth" yet one depends on the
other's WORK dataset. Edges are labeled with the dataset (or macro variable) that
creates the dependency.

Consumes / produces
--------------------
- **Consumes:** ``output/inventory.json`` (an :class:`~sas2py.models.Inventory`).
- **Produces:** ``output/graph.json`` (a :class:`~sas2py.models.DependencyGraph`)
  and ``output/graph.mmd`` (Mermaid rendering for humans).

Pipeline placement
-------------------
Second stage; its topological order drives the orchestrator (§3.4).

SAS-specific concerns (CLAUDE.md §5)
------------------------------------
- **Dataset identity over time.** SAS reuses dataset names across steps (a step
  reads ``x`` and rewrites ``x``). Edges must connect the *producing* block to the
  *consuming* block via that dataset version, and successive versions must be
  distinct so the result stays acyclic. A genuine cycle is reported, not hidden
  (see :meth:`~sas2py.models.DependencyGraph.topo_order`).
- **Macro-var edges.** ``CALL SYMPUT`` → ``&var`` creates a real ordering
  dependency across steps (compile/run-time bridge, CLAUDE.md §5) and is modelled
  as a ``MACROVAR`` edge.
- **WORK vs libname.** Edge labels carry the qualified ``libname.name`` so WORK
  reuse is disambiguated from permanent-library datasets (CLAUDE.md §4).
"""

from __future__ import annotations

from pathlib import Path

from sas2py.models import DependencyGraph, Inventory


def build_graph(inventory: Inventory) -> DependencyGraph:
    """Construct the dataset-level dependency DAG from the inventory.

    Parameters
    ----------
    inventory
        The lineage inventory from Stage 1.

    Returns
    -------
    DependencyGraph
        Nodes (executable units) connected by dataset/macro-var edges.

    Raises
    ------
    ValueError
        If a true dependency cycle is detected that cannot be resolved by
        dataset-version disambiguation (surfaced, never silently broken).
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    Builds dependencies at *dataset* granularity, not file order (CLAUDE.md §3.2),
    and adds ``MACROVAR`` edges for ``CALL SYMPUT``/``&var`` bridges (CLAUDE.md §5).

    OPEN QUESTION: node granularity (per-block vs per-file) — see
    :class:`~sas2py.models.GraphNode`. The graph is buildable either way; the
    orchestrator's execution unit (§3.4) and the one-``.py``-per-``.sas`` mirror
    (§1) inform the choice.
    """
    raise NotImplementedError("# TODO(phase 1): nodes from blocks, edges from refs")


def write_graph(graph: DependencyGraph, output_dir: Path) -> tuple[Path, Path]:
    """Serialize the DAG to ``graph.json`` and render ``graph.mmd``.

    Parameters
    ----------
    graph
        The dependency graph to persist.
    output_dir
        ``paths.output`` directory.

    Returns
    -------
    tuple[Path, Path]
        ``(graph_json_path, graph_mmd_path)``.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 1): JSON dump + to_mermaid() write")


def load_graph(path: Path) -> DependencyGraph:
    """Load a previously written ``graph.json`` into a :class:`DependencyGraph`.

    Parameters
    ----------
    path
        Path to ``graph.json``.

    Returns
    -------
    DependencyGraph
        The deserialized graph (the orchestrator's input).

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 1): JSON -> DependencyGraph")
