"""Stage 2 — Graph: the dataset-lineage DAG + execution order (CLAUDE.md §3.2).

Consumes ``output/inventory.json`` (Stage 1) and derives the dependency graph
**without re-parsing any SAS**. Four edge kinds are kept:

- ``reads``       Proc → Dataset (or → Column where the inventory named columns).
- ``writes``      Proc → Dataset (or → Column).
- ``calls``       Program → Macro (attr ``line``).
- ``depends_on``  Program → Program, *derived*: consumer A depends on producer B
  iff A reads a dataset that B writes (attr ``via_datasets``).

The dataset-lineage spine (who produces/consumes each dataset) drives the derived
``depends_on`` edges and the **program execution order** (Kahn topological sort,
producers first). If the ``depends_on`` graph is not acyclic the cycle is *reported*
(Tarjan SCCs), never hidden: ``is_dag=false``, the cyclic groups are listed, and the
execution order is produced over the condensation with those groups flagged
(CLAUDE.md §3.2, §11).

Outputs (all under ``--output-dir``):

- ``graph.json``        — canonical; source of truth for the orchestrator (§3.4).
- ``graph.mmd``         — program-level collapsed overview (datasets hidden).
- ``context/<prog>.md`` — one lineage context slice per program; these are the
  self-contained shared-context handed to the LLM at translation time (§3.3).

CLI
---
``python -m sas2py.stages.graph --codebase-folder <path> [--output-dir <path>]
[--program <id>]`` — also reachable via ``python -m sas2py graph ...``.

SAS-specific concerns (CLAUDE.md §5)
------------------------------------
- **WORK vs libname.** Dataset ids carry the qualified ``libref.name`` so WORK
  reuse is disambiguated from permanent-library datasets when bridging programs.
- **Ambiguous producers.** SAS lets several steps/files write the same dataset
  name; when *more than one program* writes a dataset the lineage is
  non-deterministic and the dataset is flagged ``ambiguous_writer`` rather than a
  producer being silently chosen.
"""

from __future__ import annotations

import argparse
import heapq
import json
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from sas2py.models import (
    CycleEdge,
    CycleGroup,
    DatasetLineage,
    DependencyGraph,
    GraphEdge,
    GraphFlag,
    GraphNodeRef,
    GraphStats,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
_EDGE_ORDER: tuple[str, ...] = ("reads", "writes", "calls", "depends_on")
_OVERVIEW_SCALE_LIMIT = 150


# ===========================================================================
# Inventory view (indexed, read-only)
# ===========================================================================


@dataclass
class InventoryView:
    """An indexed, read-only view over a loaded ``inventory.json`` document.

    Attributes
    ----------
    source_inventory
        Relative path used to label the graph's provenance.
    programs, procs, macros, datasets, columns
        ``id -> node-dict`` maps, one per inventory ``kind``.
    procs_by_program
        ``program_id -> [proc-dict, ...]`` in inventory (source) order.
    columns_by_dataset
        ``dataset_id -> [column-dict, ...]`` in inventory order.
    """

    source_inventory: str
    programs: dict[str, dict[str, Any]] = field(default_factory=dict)
    procs: dict[str, dict[str, Any]] = field(default_factory=dict)
    macros: dict[str, dict[str, Any]] = field(default_factory=dict)
    datasets: dict[str, dict[str, Any]] = field(default_factory=dict)
    columns: dict[str, dict[str, Any]] = field(default_factory=dict)
    procs_by_program: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    columns_by_dataset: dict[str, list[dict[str, Any]]] = field(default_factory=dict)


def load_inventory(path: Path) -> dict[str, Any]:
    """Load ``inventory.json`` into a plain dict.

    Parameters
    ----------
    path
        Path to the Stage 1 ``inventory.json``.

    Returns
    -------
    dict
        The parsed document.

    Raises
    ------
    FileNotFoundError
        If ``path`` does not exist (the caller should advise running Stage 1).
    """
    if not path.is_file():
        raise FileNotFoundError(
            f"inventory.json not found at {path} — run `sas2py inventory` first."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def index_inventory(inv: dict[str, Any], source_inventory: str = "output/inventory.json") -> InventoryView:
    """Index a raw inventory document by node kind for O(1) lookups."""
    view = InventoryView(source_inventory=source_inventory)
    buckets = {
        "program": view.programs,
        "proc": view.procs,
        "macro": view.macros,
        "dataset": view.datasets,
        "column": view.columns,
    }
    for node in inv.get("nodes", []):
        bucket = buckets.get(node.get("kind"))
        if bucket is not None:
            bucket[node["id"]] = node
    for proc in view.procs.values():
        view.procs_by_program.setdefault(proc["program"], []).append(proc)
    for col in view.columns.values():
        view.columns_by_dataset.setdefault(col["attrs"]["dataset_id"], []).append(col)
    return view


# ===========================================================================
# Graph construction
# ===========================================================================


def _ref_targets(ref: dict[str, Any], column_ids: set[str]) -> list[str]:
    """Resolve a read/write ref to its edge target id(s).

    A column-scoped ref targets the named :class:`ColumnNode`\\ s *that exist in the
    inventory* (referential validity); any unknown column and the common
    whole-dataset case fall back to the dataset id.
    """
    # OPEN QUESTION: column-scoped reads/writes. The current inventory always
    # emits whole-dataset refs (columns=None), so this column-edge path is
    # exercised only if a future inventory names columns. When it does, an unknown
    # column falls back to a dataset edge rather than inventing a column node.
    cols = ref.get("columns")
    if cols:
        targets = [
            cid if (cid := f"{ref['dataset_id']}.{c}") in column_ids else ref["dataset_id"]
            for c in cols
        ]
        return list(dict.fromkeys(targets))  # dedup, order-preserving
    return [ref["dataset_id"]]


def build_graph(view: InventoryView) -> DependencyGraph:
    """Build the dependency graph from an indexed inventory (CLAUDE.md §3.2).

    Parameters
    ----------
    view
        Indexed inventory (see :func:`index_inventory`).

    Returns
    -------
    DependencyGraph
        Node index, all four edge kinds, dataset lineage, program execution order,
        cycles, and flags. The result is referentially valid: every edge endpoint
        appears in ``node_index`` and is an existing inventory node id.

    Notes
    -----
    ``depends_on`` is *derived* from the dataset lineage, not read from the
    inventory. Multiple-writer datasets still get edges but are flagged
    ``ambiguous_writer``; a read-but-never-written dataset is an external input
    (no edge) and a written-but-never-read dataset is a terminal output (no edge).
    """
    column_ids = set(view.columns)
    edges: list[GraphEdge] = []
    flags: list[GraphFlag] = []
    column_endpoints: set[str] = set()

    proc_program: dict[str, str] = {pid: p["program"] for pid, p in view.procs.items()}

    # --- reads / writes edges (Proc -> Dataset|Column) -----------------------
    writers_by_ds: dict[str, list[str]] = defaultdict(list)
    readers_by_ds: dict[str, list[str]] = defaultdict(list)
    for pid, proc in view.procs.items():
        for ref in proc.get("reads", []):
            readers_by_ds[ref["dataset_id"]].append(pid)
            for tgt in _ref_targets(ref, column_ids):
                if tgt in column_ids:
                    column_endpoints.add(tgt)
                edges.append(GraphEdge("reads", pid, tgt))
        for ref in proc.get("writes", []):
            writers_by_ds[ref["dataset_id"]].append(pid)
            for tgt in _ref_targets(ref, column_ids):
                if tgt in column_ids:
                    column_endpoints.add(tgt)
                edges.append(GraphEdge("writes", pid, tgt))

    # --- calls edges (Program -> Macro); undefined calls become flags --------
    for prog_id, prog in view.programs.items():
        for call in prog.get("calls", []):
            macro_id = call.get("macro_id")
            if macro_id and macro_id in view.macros:
                edges.append(
                    GraphEdge("calls", prog_id, macro_id, {"line": call.get("line")})
                )
            else:
                flags.append(
                    GraphFlag(
                        "undefined_macro_call",
                        {"program": prog_id, "macro": call.get("name")},
                    )
                )

    # --- dataset lineage + derived depends_on --------------------------------
    lineage: dict[str, DatasetLineage] = {}
    via: dict[tuple[str, str], set[str]] = defaultdict(set)  # (consumer, producer) -> datasets
    for ds_id in view.datasets:
        producers = writers_by_ds.get(ds_id, [])
        consumers = readers_by_ds.get(ds_id, [])
        writer_programs = sorted({proc_program[p] for p in producers})
        reader_programs = sorted({proc_program[p] for p in consumers})
        # OPEN QUESTION: ambiguity is defined at *program* granularity (>1 writer
        # program). A dataset rewritten by several procs of the SAME program is a
        # normal sequential rewrite, not cross-program ambiguity — so it is not
        # flagged. Revisit if proc-level ambiguity ever needs surfacing.
        multi_writer = len(writer_programs) > 1
        # Flow-scoped WORK (DEFECT-5): SAS WORK is per-session, so a WORK name
        # written by several *independent* programs is aliasing, not a shared
        # producer — it must NOT bridge programs. A WORK dataset with a single
        # producer (a real handoff, e.g. a sequential pipeline) and any permanent
        # libref / external file DO bridge programs.
        is_work = ds_id.startswith("work.")
        work_aliasing = is_work and multi_writer
        lineage[ds_id] = DatasetLineage(
            produced_by=_unique(producers),
            consumed_by=_unique(consumers),
            writer_programs=writer_programs,
            reader_programs=reader_programs,
            ambiguous_writer=multi_writer and not work_aliasing,
            work_aliasing=work_aliasing,
        )
        if work_aliasing:
            flags.append(
                GraphFlag("work_aliasing", {"dataset": ds_id, "writers": writer_programs})
            )
        elif multi_writer:
            flags.append(
                GraphFlag("ambiguous_writer", {"dataset": ds_id, "writers": writer_programs})
            )
        if work_aliasing:
            continue  # aliased WORK name: no cross-program lineage
        for a in reader_programs:
            for b in writer_programs:
                if a != b:
                    via[(a, b)].add(ds_id)

    for (a, b) in sorted(via):
        edges.append(
            GraphEdge("depends_on", a, b, {"via_datasets": sorted(via[(a, b)])})
        )

    # --- cycles (Tarjan) + execution order (Kahn over the condensation) ------
    program_ids = list(view.programs)
    dep_adj: dict[str, set[str]] = defaultdict(set)  # A depends on B  (A -> B)
    for (a, b) in via:
        dep_adj[a].add(b)

    sccs = _tarjan_scc(program_ids, dep_adj)
    cyclic_groups = [sorted(c) for c in sccs if len(c) > 1]
    is_dag = not cyclic_groups

    cycles: list[CycleGroup] = []
    cyclic_nodes: set[str] = set()
    for group in cyclic_groups:
        members = set(group)
        cyclic_nodes.update(members)
        cyc_edges = [
            CycleEdge(a, b, sorted(via[(a, b)]))
            for (a, b) in sorted(via)
            if a in members and b in members
        ]
        cycles.append(CycleGroup(programs=group, edges=cyc_edges))
        # OPEN QUESTION: cycles are reported authoritatively in ``cycles`` AND
        # mirrored as a ``cycle`` flag for a single uniform "anything needing human
        # attention" list. If that duplication is unwanted, drop the flag.
        flags.append(GraphFlag("cycle", {"programs": group}))

    execution_order = _condensation_order(program_ids, dep_adj, sccs)

    # --- node index (lightweight; columns only when an edge endpoint) --------
    node_index: list[GraphNodeRef] = []
    node_index.extend(GraphNodeRef(pid, "program") for pid in view.programs)
    node_index.extend(GraphNodeRef(pid, "proc") for pid in view.procs)
    node_index.extend(GraphNodeRef(mid, "macro") for mid in view.macros)
    node_index.extend(GraphNodeRef(did, "dataset") for did in view.datasets)
    node_index.extend(
        GraphNodeRef(cid, "column") for cid in view.columns if cid in column_endpoints
    )

    stats = GraphStats(
        programs=len(view.programs),
        edges={k: sum(1 for e in edges if e.kind == k) for k in _EDGE_ORDER},
        is_dag=is_dag,
        cycles=len(cycles),
    )

    return DependencyGraph(
        schema_version=SCHEMA_VERSION,
        source_inventory=view.source_inventory,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        stats=stats,
        node_index=node_index,
        edges=edges,
        program_execution_order=execution_order,
        cycles=cycles,
        dataset_lineage=lineage,
        flags=flags,
    )


def _unique(items: Iterable[str]) -> list[str]:
    """Order-preserving de-duplication."""
    return list(dict.fromkeys(items))


# ---------------------------------------------------------------------------
# Cycle detection + topological ordering
# ---------------------------------------------------------------------------


def _tarjan_scc(nodes: list[str], adj: dict[str, set[str]]) -> list[list[str]]:
    """Tarjan's strongly-connected-components, iterative (no recursion limit).

    Parameters
    ----------
    nodes
        All graph nodes (programs).
    adj
        Directed adjacency ``A -> {B, ...}`` (here: ``A depends_on B``).

    Returns
    -------
    list[list[str]]
        One list per SCC. Singletons are acyclic nodes; size > 1 (or a self-loop)
        denotes a cycle.
    """
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    counter = 0
    result: list[list[str]] = []

    for start in nodes:
        if start in index:
            continue
        work: list[tuple[str, Any]] = [(start, iter(sorted(adj.get(start, ()))))]
        index[start] = low[start] = counter
        counter += 1
        stack.append(start)
        on_stack.add(start)
        while work:
            node, it = work[-1]
            descended = False
            for nbr in it:
                if nbr not in index:
                    index[nbr] = low[nbr] = counter
                    counter += 1
                    stack.append(nbr)
                    on_stack.add(nbr)
                    work.append((nbr, iter(sorted(adj.get(nbr, ())))))
                    descended = True
                    break
                if nbr in on_stack:
                    low[node] = min(low[node], index[nbr])
            if descended:
                continue
            if low[node] == index[node]:  # SCC root
                comp: list[str] = []
                while True:
                    w = stack.pop()
                    on_stack.discard(w)
                    comp.append(w)
                    if w == node:
                        break
                result.append(comp)
            work.pop()
            if work:  # propagate low-link to parent
                parent = work[-1][0]
                low[parent] = min(low[parent], low[node])
    return result


def _condensation_order(
    nodes: list[str], dep_adj: dict[str, set[str]], sccs: list[list[str]]
) -> list[str]:
    """Kahn topological order over the SCC condensation, producers first.

    Each SCC is collapsed to one unit; within a unit, members are emitted sorted
    (a cyclic group stays contiguous). Ties between ready units break on the
    smallest member id for determinism.
    """
    comp_of: dict[str, int] = {}
    members: dict[int, list[str]] = {}
    for i, comp in enumerate(sccs):
        members[i] = sorted(comp)
        for p in comp:
            comp_of[p] = i

    # Execution edge: producer-comp -> consumer-comp (B before A for A depends_on B).
    comp_adj: dict[int, set[int]] = defaultdict(set)
    indeg: dict[int, int] = {i: 0 for i in members}
    for a, producers in dep_adj.items():
        for b in producers:
            ca, cb = comp_of[a], comp_of[b]
            if ca != cb and ca not in comp_adj[cb]:
                comp_adj[cb].add(ca)
                indeg[ca] += 1

    ready = [(members[i][0], i) for i in members if indeg[i] == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        _, c = heapq.heappop(ready)
        order.extend(members[c])
        for d in sorted(comp_adj[c]):
            indeg[d] -= 1
            if indeg[d] == 0:
                heapq.heappush(ready, (members[d][0], d))
    return order


# ===========================================================================
# JSON serialization (canonical graph.json)
# ===========================================================================


def graph_to_dict(graph: DependencyGraph) -> dict[str, Any]:
    """Serialize a :class:`DependencyGraph` to the canonical ``graph.json`` shape."""
    return {
        "schema_version": graph.schema_version,
        "source_inventory": graph.source_inventory,
        "generated_at": graph.generated_at,
        "stats": {
            "programs": graph.stats.programs,
            "edges": dict(graph.stats.edges),
            "is_dag": graph.stats.is_dag,
            "cycles": graph.stats.cycles,
        },
        "node_index": [{"id": n.id, "kind": n.kind} for n in graph.node_index],
        "edges": [_edge_dict(e) for e in graph.edges],
        "program_execution_order": list(graph.program_execution_order),
        "cycles": [
            {
                "programs": list(c.programs),
                "edges": [
                    {"source": e.source, "target": e.target, "via_datasets": list(e.via_datasets)}
                    for e in c.edges
                ],
            }
            for c in graph.cycles
        ],
        "dataset_lineage": {
            ds_id: {
                "produced_by": list(lin.produced_by),
                "consumed_by": list(lin.consumed_by),
                "writer_programs": list(lin.writer_programs),
                "reader_programs": list(lin.reader_programs),
                "ambiguous_writer": lin.ambiguous_writer,
                "work_aliasing": lin.work_aliasing,
            }
            for ds_id, lin in graph.dataset_lineage.items()
        },
        "flags": [{"kind": f.kind, **f.detail} for f in graph.flags],
    }


def _edge_dict(edge: GraphEdge) -> dict[str, Any]:
    d: dict[str, Any] = {"kind": edge.kind, "source": edge.source, "target": edge.target}
    if edge.attrs:
        d["attrs"] = edge.attrs
    return d


# ===========================================================================
# Mermaid rendering
# ===========================================================================


class _MermaidIds:
    """Assign Mermaid-safe ids (``n0``, ``n1``, …) to canonical node ids.

    Canonical ids contain ``: . /`` which are illegal as Mermaid node ids; the
    canonical id is preserved as the visible label.
    """

    def __init__(self) -> None:
        self._map: dict[str, str] = {}

    def get(self, canonical: str) -> str:
        if canonical not in self._map:
            self._map[canonical] = f"n{len(self._map)}"
        return self._map[canonical]


_CLASSDEFS = (
    "classDef program fill:#cce5ff,stroke:#0066cc,color:#000;",
    "classDef dataset fill:#d4edda,stroke:#28a745,color:#000;",
    "classDef macro fill:#fff3cd,stroke:#856404,color:#000;",
    "classDef cyclic fill:#f8d7da,stroke:#dc3545,color:#000,stroke-width:2px;",
)


def _node_decl(mid: str, label: str, kind: str, *, cyclic: bool = False) -> str:
    """A shaped, class-tagged Mermaid node declaration."""
    cls = "cyclic" if cyclic else kind
    if kind == "dataset":
        return f'{mid}[("{label}")]:::{cls}'
    if kind == "macro":
        return f'{mid}{{{{"%{label}"}}}}:::{cls}'
    return f'{mid}["{label}"]:::{cls}'


def render_overview_mermaid(graph: DependencyGraph) -> str:
    """Render the program-level collapsed overview (``graph.mmd``).

    Nodes are programs and macros (datasets hidden — shown as ``depends_on`` edge
    labels). Edges: ``depends_on`` solid producer→consumer labelled with the
    bridging dataset (or a count); ``calls`` dashed. Cyclic programs use the
    ``cyclic`` class. This is the execution-lineage view, not the full graph.
    """
    macro_ids = {n.id for n in graph.node_index if n.kind == "macro"}
    program_ids = {n.id for n in graph.node_index if n.kind == "program"}
    cyclic_nodes = {p for c in graph.cycles for p in c.programs}

    depends = [e for e in graph.edges if e.kind == "depends_on"]
    calls = [e for e in graph.edges if e.kind == "calls"]

    ids = _MermaidIds()
    lines: list[str] = []
    total = len(program_ids) + len(macro_ids) + len(depends) + len(calls)
    if total > _OVERVIEW_SCALE_LIMIT:
        lines.append(
            f"%% NOTE: {total} nodes+edges exceed ~{_OVERVIEW_SCALE_LIMIT}; this "
            "overview may not render. Use graph.json + per-program context slices."
        )
    lines.append("flowchart LR")

    for pid in sorted(program_ids):
        lines.append(
            f"    {_node_decl(ids.get(pid), pid, 'program', cyclic=pid in cyclic_nodes)}"
        )
    for mid in sorted(macro_ids):
        label = mid[len("macro::") :] if mid.startswith("macro::") else mid
        lines.append(f"    {_node_decl(ids.get(mid), label, 'macro')}")

    # OPEN QUESTION: overview arrow direction. graph.json edges are
    # consumer->producer (dependency direction); the overview instead draws
    # producer-->consumer (data-flow / execution direction) because it reads as a
    # left-to-right pipeline. The canonical direction stays in graph.json.
    for e in depends:
        vds = e.attrs.get("via_datasets", [])
        label = vds[0] if len(vds) == 1 else f"{len(vds)} datasets"
        lines.append(f'    {ids.get(e.target)} -->|{label}| {ids.get(e.source)}')
    for e in calls:
        lines.append(f"    {ids.get(e.source)} -.-> {ids.get(e.target)}")

    lines.append("")
    lines.extend(f"    {cd}" for cd in _CLASSDEFS)
    return "\n".join(lines) + "\n"


def render_program_subgraph(graph: DependencyGraph, view: InventoryView, program_id: str) -> str:
    """Render a detailed Mermaid subgraph for one program (``--program``).

    Shows the program's procs, the datasets it reads/writes, the immediate upstream
    producer programs and downstream consumer programs, and the macros it calls.
    """
    if program_id not in view.programs:
        raise KeyError(f"unknown program id: {program_id}")

    neigh = _program_neighborhood(graph, view, program_id)
    ids = _MermaidIds()
    cyclic_nodes = {p for c in graph.cycles for p in c.programs}
    lines = ["flowchart LR", f'    subgraph SG["{program_id}"]']
    for proc in view.procs_by_program.get(program_id, []):
        label = f"{proc['id']} ({proc['attrs']['proc_kind']}/{proc['attrs']['proc_name'] or '—'})"
        lines.append(f'        {ids.get(proc["id"])}["{label}"]:::program')
    lines.append("    end")

    for ds in sorted(neigh["reads"] | neigh["writes"]):
        lines.append(f"    {_node_decl(ids.get(ds), ds, 'dataset')}")
    for prog in sorted(neigh["upstream"] | neigh["downstream"]):
        lines.append(
            f"    {_node_decl(ids.get(prog), prog, 'program', cyclic=prog in cyclic_nodes)}"
        )
    for mac in sorted(neigh["macros"]):
        label = mac[len("macro::") :] if mac.startswith("macro::") else mac
        lines.append(f"    {_node_decl(ids.get(mac), label, 'macro')}")

    procs = view.procs_by_program.get(program_id, [])
    for ds in sorted(neigh["reads"]):
        for proc in procs:
            if any(r["dataset_id"] == ds for r in proc.get("reads", [])):
                lines.append(f"    {ids.get(ds)} --> {ids.get(proc['id'])}")
    for ds in sorted(neigh["writes"]):
        for proc in procs:
            if any(w["dataset_id"] == ds for w in proc.get("writes", [])):
                lines.append(f"    {ids.get(proc['id'])} --> {ids.get(ds)}")
    for up in sorted(neigh["upstream"]):
        lines.append(f"    {ids.get(up)} -.->|upstream| SG")
    for down in sorted(neigh["downstream"]):
        lines.append(f"    SG -.->|downstream| {ids.get(down)}")
    for mac in sorted(neigh["macros"]):
        lines.append(f"    SG -.-> {ids.get(mac)}")

    lines.append("")
    lines.extend(f"    {cd}" for cd in _CLASSDEFS)
    return "\n".join(lines) + "\n"


def _program_neighborhood(
    graph: DependencyGraph, view: InventoryView, program_id: str
) -> dict[str, set[str]]:
    """Collect a program's immediate graph neighborhood."""
    reads: set[str] = set()
    writes: set[str] = set()
    macros: set[str] = set()
    for proc in view.procs_by_program.get(program_id, []):
        reads.update(r["dataset_id"] for r in proc.get("reads", []))
        writes.update(w["dataset_id"] for w in proc.get("writes", []))
    for e in graph.edges:
        if e.kind == "calls" and e.source == program_id:
            macros.add(e.target)
    upstream = {e.target for e in graph.edges if e.kind == "depends_on" and e.source == program_id}
    downstream = {e.source for e in graph.edges if e.kind == "depends_on" and e.target == program_id}
    return {
        "reads": reads,
        "writes": writes,
        "macros": macros,
        "upstream": upstream,
        "downstream": downstream,
    }


# ===========================================================================
# Per-program lineage context slices (LLM shared context)
# ===========================================================================


def render_context_slice(graph: DependencyGraph, view: InventoryView, program_id: str) -> str:
    """Render the compact, ordered lineage context slice for one program.

    This is the self-contained context handed to the LLM at translation time
    (CLAUDE.md §3.3): execution position, ordered steps with raw SAS, upstream
    inputs with schemas, downstream consumers, called macros with source, and a
    scoped lineage diagram.
    """
    prog = view.programs[program_id]
    rel = prog["source"]["relative_path"]
    procs = view.procs_by_program.get(program_id, [])
    neigh = _program_neighborhood(graph, view, program_id)

    lines: list[str] = [f"# Lineage context — {program_id}  ({rel})", ""]

    # --- execution position ---
    upstream = sorted(neigh["upstream"])
    downstream = sorted(neigh["downstream"])
    lines.append("## Execution position")
    runs_after = ", ".join(upstream) if upstream else "none (entry)"
    feeds = ", ".join(downstream) if downstream else "none (terminal)"
    lines.append(f"Runs after: {runs_after}   Feeds: {feeds}")
    lines.append("")

    # --- steps in order ---
    calls_by_proc = _calls_by_proc(prog, procs)
    lines.append("## Steps (in order)")
    if procs:
        for proc in procs:
            reads = ", ".join(r["dataset_id"] for r in proc.get("reads", [])) or "—"
            writes = ", ".join(w["dataset_id"] for w in proc.get("writes", [])) or "—"
            kind = f"{proc['attrs']['proc_kind']}/{proc['attrs']['proc_name']}" if proc["attrs"]["proc_name"] else proc["attrs"]["proc_kind"]
            call_txt = "".join(f"   calls %{c}" for c in calls_by_proc.get(proc["id"], []))
            lines.append(f"- {proc['id']}  {kind}   reads {reads}   writes {writes}{call_txt}")
            text = (proc.get("source") or {}).get("text")
            if text:
                lines.append("```sas")
                lines.append(text.rstrip())
                lines.append("```")
    else:
        lines.append("_No top-level steps (e.g. a macro-only file)._")
    lines.append("")

    # --- inputs (upstream) ---
    read_dsids = _unique(
        ds for proc in procs for ds in (r["dataset_id"] for r in proc.get("reads", []))
    )
    lines.append("## Inputs (upstream)")
    if read_dsids:
        for ds_id in read_dsids:
            lines.append(_input_line(graph, view, ds_id))
    else:
        lines.append("_None._")
    lines.append("")

    # --- outputs (downstream consumers) ---
    write_dsids = _unique(
        ds for proc in procs for ds in (w["dataset_id"] for w in proc.get("writes", []))
    )
    lines.append("## Outputs (downstream consumers)")
    any_out = False
    for ds_id in write_dsids:
        lin = graph.dataset_lineage.get(ds_id)
        if lin is None:
            continue
        consumers = [
            (view.procs[p]["program"], p)
            for p in lin.consumed_by
            if view.procs[p]["program"] != program_id
        ]
        if not consumers:
            continue
        any_out = True
        grouped = ", ".join(f"{cp} ({pp})" for cp, pp in consumers)
        lines.append(f"- {ds_id}   consumed by {grouped}  -> preserve the columns it needs")
    if not any_out:
        lines.append("_None (terminal outputs)._")
    lines.append("")

    # --- macros called ---
    lines.append("## Macros called")
    if prog.get("calls"):
        for call in prog["calls"]:
            lines.extend(_macro_block(view, call))
    else:
        lines.append("_None._")
    lines.append("")

    # --- scoped lineage diagram ---
    lines.append("## Lineage (scoped)")
    lines.append("```mermaid")
    lines.append(_scoped_lineage_mermaid(view, program_id, read_dsids, write_dsids, neigh).rstrip())
    lines.append("```")
    return "\n".join(lines) + "\n"


def _calls_by_proc(prog: dict[str, Any], procs: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Associate each top-level macro call with the proc whose span contains it."""
    out: dict[str, list[str]] = defaultdict(list)
    for call in prog.get("calls", []):
        line = call.get("line")
        for proc in procs:
            span = proc.get("source", {}).get("span")
            if span and span[0] <= line <= span[1]:
                out[proc["id"]].append(call["name"])
                break
    return out


def _input_line(graph: DependencyGraph, view: InventoryView, ds_id: str) -> str:
    """Format one upstream input dataset with role, provenance, and schema."""
    ds = view.datasets.get(ds_id)
    if ds is None:  # defensive: should always exist (reference-driven)
        return f"- {ds_id}   [unknown]"
    attrs = ds["attrs"]
    role = attrs["role"]
    lin = graph.dataset_lineage.get(ds_id)
    if attrs.get("physical_path"):
        prov = f"file {attrs['physical_path']}"
    elif lin and lin.produced_by:
        prov = f"produced by {', '.join(lin.produced_by)}"
    else:
        prov = "external"
    head = f"- {ds_id}   [{role}, {prov}]"
    cols = view.columns_by_dataset.get(ds_id, [])
    if ds["columns"]["status"] == "known" and cols:
        return head + "\n  columns: " + _columns_text(cols)
    return head + "   schema unknown"


def _columns_text(cols: list[dict[str, Any]]) -> str:
    parts: list[str] = []
    for c in cols:
        a = c["attrs"]
        label = f', "{a["label"]}"' if a.get("label") else ""
        parts.append(f"{a['name']} ({a['dtype']}{label})")
    return ", ".join(parts)


def _macro_block(view: InventoryView, call: dict[str, Any]) -> list[str]:
    """Render a called macro's signature, globals, and raw source."""
    macro_id = call.get("macro_id")
    if not macro_id or macro_id not in view.macros:
        return [f"- %{call['name']}(…)   ⚑ undefined macro (not found in codebase)"]
    macro = view.macros[macro_id]
    attrs = macro["attrs"]
    params = ", ".join(
        p["name"] + (f"={p['default']}" if p.get("default") else "") for p in attrs["params"]
    )
    reads = attrs.get("reads_globals", [])
    reads_txt = "   reads " + ", ".join(f"&{g}" for g in reads) if reads else ""
    out = [f"- %{call['name']}({params}){reads_txt}"]
    text = (macro.get("source") or {}).get("text")
    if text:
        out.append("```sas")
        out.append(text.rstrip())
        out.append("```")
    return out


def _scoped_lineage_mermaid(
    view: InventoryView,
    program_id: str,
    read_dsids: list[str],
    write_dsids: list[str],
    neigh: dict[str, set[str]],
) -> str:
    """A small LR flow: upstream → inputs → this program → outputs → downstream."""
    ids = _MermaidIds()
    declared: set[str] = set()

    def declare(canonical: str, kind: str) -> str:
        mid = ids.get(canonical)
        if canonical not in declared:
            declared.add(canonical)
            lines.append(f"    {_node_decl(mid, canonical, kind)}")
        return mid

    lines = ["flowchart LR"]
    prog_mid = declare(program_id, "program")
    for ds in read_dsids:
        lines.append(f"    {declare(ds, 'dataset')} --> {prog_mid}")
    for ds in write_dsids:
        lines.append(f"    {prog_mid} --> {declare(ds, 'dataset')}")
    for up in sorted(neigh["upstream"]):
        lines.append(f"    {declare(up, 'program')} -.->|upstream| {prog_mid}")
    for down in sorted(neigh["downstream"]):
        lines.append(f"    {prog_mid} -.->|downstream| {declare(down, 'program')}")
    lines.append("")
    lines.extend(f"    {cd}" for cd in _CLASSDEFS)
    return "\n".join(lines) + "\n"


# ===========================================================================
# Writers + stage entry point
# ===========================================================================


def _safe_program(program_id: str) -> str:
    """Filesystem-safe slug for a program id (``PROGRAM:dm`` → ``PROGRAM_dm``)."""
    out = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in program_id)
    return out.strip("_") or "program"


def write_graph(
    graph: DependencyGraph,
    view: InventoryView,
    output_dir: Path,
    program: str | None = None,
) -> dict[str, Path]:
    """Write ``graph.json``, ``graph.mmd``, and ``context/*.md``.

    Parameters
    ----------
    graph
        The built graph.
    view
        Indexed inventory (needed for context slices and the optional subgraph).
    output_dir
        Destination directory (``--output-dir``).
    program
        If given, additionally write a detailed subgraph for that program id.

    Returns
    -------
    dict[str, Path]
        Written artifact paths keyed by name (``graph_json``, ``graph_mmd``,
        ``context_dir``, and ``subgraph`` when ``program`` is set).
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "graph.json"
    mmd_path = output_dir / "graph.mmd"
    json_path.write_text(
        json.dumps(graph_to_dict(graph), indent=2, ensure_ascii=False), encoding="utf-8"
    )
    mmd_path.write_text(render_overview_mermaid(graph), encoding="utf-8")

    context_dir = output_dir / "context"
    context_dir.mkdir(parents=True, exist_ok=True)
    for program_id in view.programs:
        slice_path = context_dir / f"{_safe_program(program_id)}.md"
        slice_path.write_text(render_context_slice(graph, view, program_id), encoding="utf-8")

    written = {"graph_json": json_path, "graph_mmd": mmd_path, "context_dir": context_dir}
    if program is not None:
        if program not in view.programs:
            raise KeyError(f"--program {program!r} is not a known program id")
        sub_path = output_dir / f"subgraph_{_safe_program(program)}.mmd"
        sub_path.write_text(render_program_subgraph(graph, view, program), encoding="utf-8")
        written["subgraph"] = sub_path
    return written


def run_graph(output_dir: Path, program: str | None = None) -> DependencyGraph:
    """Build the graph from ``<output_dir>/inventory.json`` and write all artifacts.

    The stage's public entry point. Reads the Stage 1 inventory (it does not
    re-parse SAS), builds the lineage DAG, and writes ``graph.json``,
    ``graph.mmd``, and the per-program context slices.
    """
    inv_path = output_dir / "inventory.json"
    inv = load_inventory(inv_path)
    rel_inv = f"{output_dir.name}/inventory.json"
    view = index_inventory(inv, source_inventory=rel_inv)
    logger.info("Building dependency graph from %s", inv_path)
    graph = build_graph(view)
    written = write_graph(graph, view, output_dir, program=program)
    logger.info(
        "Graph: %d programs, edges %s, is_dag=%s, cycles=%d → %s, %s, %s/",
        graph.stats.programs,
        graph.stats.edges,
        graph.stats.is_dag,
        graph.stats.cycles,
        written["graph_json"],
        written["graph_mmd"],
        written["context_dir"],
    )
    if "subgraph" in written:
        logger.info("Program subgraph → %s", written["subgraph"])
    return graph


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the graph stage's argument parser (shared with the dispatcher)."""
    parser = argparse.ArgumentParser(
        prog="sas2py graph",
        description="Stage 2 — build the dataset-lineage DAG from inventory.json.",
    )
    parser.add_argument(
        "--codebase-folder",
        required=True,
        type=Path,
        help="SAS source root (for CLI symmetry; the graph reads inventory.json).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Dir holding inventory.json and receiving graph.* (default: ./output).",
    )
    parser.add_argument(
        "--program",
        type=str,
        default=None,
        help="Also render a detailed Mermaid subgraph for this program id.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -m sas2py.stages.graph``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    try:
        graph = run_graph(args.output_dir, program=args.program)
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


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
