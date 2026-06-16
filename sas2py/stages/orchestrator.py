"""Stage 4 — Orchestrator: a DAG executor over ``graph.json`` (CLAUDE.md §3.4).

Runs the built steps in **topological order** over the dependency graph — it is a
DAG executor, *not* an LLM-written linear script. It supports partial runs (a
subgraph), independent-branch parallelism, and per-node logging. Shared dataset
state flows through the parquet WORK/libname store (§4): each node reads its
inputs and writes its outputs there, which is what makes nodes independently
runnable.

Consumes / produces
--------------------
- **Consumes:** ``output/graph.json`` (:class:`~sas2py.models.DependencyGraph`),
  the ``built/`` modules, and the :class:`~sas2py.datastore.DataStore`.
- **Produces:** materialized WORK datasets (parquet) and a :class:`RunReport` with
  per-node status/timing/logs.

Pipeline placement
-------------------
Fourth stage; its outputs in the WORK store are what the validator (§3.5) compares
against ``expected/``.

SAS-specific concerns (CLAUDE.md §4, §5)
----------------------------------------
- **Execution order = data dependency**, taken from
  :meth:`~sas2py.models.DependencyGraph.topo_order` (dataset-level, not file
  order).
- **Shared state via the store.** A node must not assume an in-memory DataFrame
  from a previous node; it reads from parquet (§4). Macro-var bridges are honored
  as ordering edges (§5: CALL SYMPUT/&var).
- **Determinism.** Re-running a subgraph with unchanged inputs must reproduce the
  same WORK datasets (CLAUDE.md §9).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sas2py.config import Config
from sas2py.datastore import DataStore
from sas2py.models import DependencyGraph


@dataclass
class NodeRunResult:
    """Outcome of executing a single graph node.

    Attributes
    ----------
    node_id
        The executed node.
    ok
        Whether the node ran without raising.
    runtime_seconds
        Wall-clock execution time.
    error
        Captured exception text on failure; ``None`` on success.
    log_path
        Path to the per-node log (CLAUDE.md §3.4: per-node logging).
    """

    node_id: str
    ok: bool
    runtime_seconds: float = 0.0
    error: str | None = None
    log_path: str | None = None


@dataclass
class RunReport:
    """Aggregate result of an orchestrated run.

    Attributes
    ----------
    results
        Per-node results in execution order.
    order
        The topological order actually used.
    completed, failed, skipped
        Node-id buckets for a quick summary.
    """

    results: list[NodeRunResult] = field(default_factory=list)
    order: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    failed: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)


def run_graph(
    graph: DependencyGraph,
    store: DataStore,
    config: Config,
    *,
    targets: list[str] | None = None,
    parallel: bool | None = None,
) -> RunReport:
    """Execute built steps in topological order over the dependency graph.

    Parameters
    ----------
    graph
        The dependency DAG (from ``graph.json``).
    store
        Parquet WORK/libname store that nodes read inputs from / write outputs to
        (§4).
    config
        Resolved configuration (parallelism, fail-fast, paths).
    targets
        Optional node ids to build (with their transitive prerequisites) for a
        **partial run**; ``None`` runs the whole graph.
    parallel
        Override the configured parallelism toggle; ``None`` uses config.

    Returns
    -------
    RunReport
        Per-node results plus the execution order used.

    Raises
    ------
    ValueError
        If ``graph`` contains a cycle (propagated from ``topo_order``).
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    Independent branches may run concurrently up to ``orchestrator.max_parallelism``;
    on a node failure, behavior follows ``orchestrator.fail_fast`` (CLAUDE.md §3.4).
    """
    raise NotImplementedError("# TODO(phase 3): topo walk, exec nodes, log per node")


def run_node(node_id: str, store: DataStore, config: Config) -> NodeRunResult:
    """Execute a single built step (one graph node) against the WORK store.

    Parameters
    ----------
    node_id
        The node to execute.
    store
        Parquet WORK/libname store.
    config
        Resolved configuration (paths to ``built/``).

    Returns
    -------
    NodeRunResult
        Success/failure, timing, captured error, and log path.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    The node reads inputs and writes outputs exclusively through ``store`` so it is
    independently runnable and reconcilable (CLAUDE.md §4).
    """
    raise NotImplementedError("# TODO(phase 3): import/exec built module, capture log")
