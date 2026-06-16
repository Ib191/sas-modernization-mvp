"""Unit tests for the dependency-graph stage (Stage 2).

Builds small, clearly-synthetic ``inventory.json``-shaped documents (never the
user's real codebase) and exercises edge construction, derived ``depends_on``,
dataset lineage, ambiguous-writer / undefined-macro flagging, external-input and
terminal-output handling, cycle detection, and referential validity.
"""

from __future__ import annotations

from typing import Any

from sas2py.stages.graph import (
    build_graph,
    graph_to_dict,
    index_inventory,
    render_context_slice,
    render_overview_mermaid,
)


# --- inventory fixture builders ---------------------------------------------


def _program(pid: str, calls: list[dict[str, Any]] | None = None, rel: str = "p.sas") -> dict:
    return {
        "id": pid,
        "kind": "program",
        "source": {"relative_path": rel, "span": [1, 10], "line_count": 10},
        "calls": calls or [],
        "flags": [],
    }


def _proc(
    pid: str,
    program: str,
    reads: list[str] | None = None,
    writes: list[str] | None = None,
    *,
    proc_kind: str = "data",
    proc_name: str | None = None,
    span: tuple[int, int] = (1, 3),
) -> dict:
    return {
        "id": pid,
        "kind": "proc",
        "program": program,
        "attrs": {"proc_kind": proc_kind, "proc_name": proc_name},
        "source": {"relative_path": "p.sas", "span": list(span), "line_count": span[1] - span[0] + 1, "text": f"/* {pid} */"},
        "reads": [{"dataset_id": d, "columns": None} for d in (reads or [])],
        "writes": [{"dataset_id": d, "columns": None} for d in (writes or [])],
        "flags": [],
    }


def _dataset(did: str, role: str = "unknown") -> dict:
    if did.startswith("file:"):
        ref_type, libref, name = "external_file", None, None
    else:
        ref_type = "sas_dataset"
        libref, name = did.split(".", 1)
    return {
        "id": did,
        "kind": "dataset",
        "attrs": {"ref_type": ref_type, "role": role, "libref": libref, "name": name, "physical_path": None},
        "columns": {"status": "unknown"},
        "column_ids": [],
        "flags": [],
    }


def _macro(mid: str, program: str) -> dict:
    return {
        "id": mid,
        "kind": "macro",
        "program": program,
        "attrs": {"params": [], "reads_globals": [], "writes_globals": []},
        "source": {"relative_path": "m.sas", "span": [1, 2], "line_count": 2, "text": f"%macro {mid};"},
        "flags": [],
    }


def _inv(nodes: list[dict]) -> dict:
    return {"schema_version": "1.0", "nodes": nodes}


def _build(nodes: list[dict]):
    return build_graph(index_inventory(_inv(nodes)))


def _edges(graph, kind: str) -> list[tuple[str, str]]:
    return [(e.source, e.target) for e in graph.edges if e.kind == kind]


# --- clean two-program chain -------------------------------------------------


def test_clean_chain_depends_on_and_order():
    nodes = [
        _program("PROGRAM:dm"),
        _program("PROGRAM:adsl"),
        _proc("dm::b1", "PROGRAM:dm", writes=["sdtm.dm"]),
        _proc("adsl::b1", "PROGRAM:adsl", reads=["sdtm.dm"]),
        _dataset("sdtm.dm"),
    ]
    g = _build(nodes)
    # consumer -> producer
    assert _edges(g, "depends_on") == [("PROGRAM:adsl", "PROGRAM:dm")]
    assert g.edges[-1].attrs["via_datasets"] == ["sdtm.dm"]
    # producers before consumers
    assert g.program_execution_order == ["PROGRAM:dm", "PROGRAM:adsl"]
    assert g.stats.is_dag is True
    assert g.stats.cycles == 0
    lin = g.dataset_lineage["sdtm.dm"]
    assert lin.produced_by == ["dm::b1"]
    assert lin.consumed_by == ["adsl::b1"]
    assert lin.ambiguous_writer is False


def test_reads_and_writes_edges_point_at_proc_and_dataset():
    nodes = [
        _program("PROGRAM:dm"),
        _proc("dm::b1", "PROGRAM:dm", reads=["sdtm.dm_raw"], writes=["sdtm.dm"]),
        _dataset("sdtm.dm_raw"),
        _dataset("sdtm.dm"),
    ]
    g = _build(nodes)
    assert ("dm::b1", "sdtm.dm_raw") in _edges(g, "reads")
    assert ("dm::b1", "sdtm.dm") in _edges(g, "writes")


# --- fan-in: multiple writers -> ambiguous_writer ----------------------------


def test_multiple_writers_of_permanent_dataset_flag_ambiguous():
    # A PERMANENT (libref) dataset written by two programs is genuinely ambiguous:
    # lineage is non-deterministic, so it is flagged AND still bridges programs.
    nodes = [
        _program("PROGRAM:a"),
        _program("PROGRAM:b"),
        _program("PROGRAM:c"),
        _proc("a::b1", "PROGRAM:a", writes=["lib.shared"]),
        _proc("b::b1", "PROGRAM:b", writes=["lib.shared"]),
        _proc("c::b1", "PROGRAM:c", reads=["lib.shared"]),
        _dataset("lib.shared"),
    ]
    g = _build(nodes)
    assert g.dataset_lineage["lib.shared"].ambiguous_writer is True
    assert g.dataset_lineage["lib.shared"].work_aliasing is False
    amb = [f for f in g.flags if f.kind == "ambiguous_writer"]
    assert len(amb) == 1
    assert amb[0].detail == {"dataset": "lib.shared", "writers": ["PROGRAM:a", "PROGRAM:b"]}
    # the consumer depends on BOTH producers
    assert set(_edges(g, "depends_on")) == {("PROGRAM:c", "PROGRAM:a"), ("PROGRAM:c", "PROGRAM:b")}


def test_multiple_writers_of_work_dataset_are_aliasing_not_lineage():
    # The SAME WORK name written by independent programs is per-session aliasing,
    # NOT a shared producer (flow-scoped WORK, DEFECT-5): flagged work_aliasing and
    # producing NO cross-program depends_on.
    nodes = [
        _program("PROGRAM:a"),
        _program("PROGRAM:b"),
        _program("PROGRAM:c"),
        _proc("a::b1", "PROGRAM:a", writes=["work.tmp"]),
        _proc("b::b1", "PROGRAM:b", writes=["work.tmp"]),
        _proc("c::b1", "PROGRAM:c", reads=["work.tmp"]),
        _dataset("work.tmp"),
    ]
    g = _build(nodes)
    lin = g.dataset_lineage["work.tmp"]
    assert lin.work_aliasing is True
    assert lin.ambiguous_writer is False
    assert [f.kind for f in g.flags if f.kind == "work_aliasing"] == ["work_aliasing"]
    assert [f for f in g.flags if f.kind == "ambiguous_writer"] == []
    assert _edges(g, "depends_on") == []  # no fabricated cross-program lineage


def test_unique_producer_work_dataset_still_bridges_programs():
    # A WORK dataset with a SINGLE producer is a real handoff (e.g. a sequential
    # pipeline) and must still create a depends_on edge.
    nodes = [
        _program("PROGRAM:prep"),
        _program("PROGRAM:report"),
        _proc("prep::b1", "PROGRAM:prep", reads=["lib.src"], writes=["work.clean"]),
        _proc("report::b1", "PROGRAM:report", reads=["work.clean"], writes=["lib.out"]),
        _dataset("lib.src"),
        _dataset("work.clean"),
        _dataset("lib.out"),
    ]
    g = _build(nodes)
    assert g.dataset_lineage["work.clean"].work_aliasing is False
    assert _edges(g, "depends_on") == [("PROGRAM:report", "PROGRAM:prep")]


# --- undefined macro call ----------------------------------------------------


def test_undefined_macro_call_flagged_no_edge():
    nodes = [
        _program("PROGRAM:dm", calls=[{"name": "ghost", "macro_id": None, "line": 4}]),
        _proc("dm::b1", "PROGRAM:dm", writes=["work.x"]),
        _dataset("work.x"),
    ]
    g = _build(nodes)
    assert _edges(g, "calls") == []
    flg = [f for f in g.flags if f.kind == "undefined_macro_call"]
    assert flg and flg[0].detail == {"program": "PROGRAM:dm", "macro": "ghost"}


def test_defined_macro_call_makes_edge():
    nodes = [
        _program("PROGRAM:dm", calls=[{"name": "derive_age", "macro_id": "macro::derive_age", "line": 7}]),
        _macro("macro::derive_age", "PROGRAM:derive_age"),
        _program("PROGRAM:derive_age"),
    ]
    g = _build(nodes)
    calls = [e for e in g.edges if e.kind == "calls"]
    assert len(calls) == 1
    assert calls[0].source == "PROGRAM:dm"
    assert calls[0].target == "macro::derive_age"
    assert calls[0].attrs == {"line": 7}


# --- external input & terminal output: no depends_on edge --------------------


def test_external_input_and_terminal_output_have_no_edges():
    nodes = [
        _program("PROGRAM:load"),
        _proc("load::b1", "PROGRAM:load", reads=["file:raw/in.csv"], writes=["work.final"]),
        _dataset("file:raw/in.csv"),
        _dataset("work.final"),
    ]
    g = _build(nodes)
    assert _edges(g, "depends_on") == []
    # read-but-never-written input
    assert g.dataset_lineage["file:raw/in.csv"].writer_programs == []
    # written-but-never-read terminal output
    assert g.dataset_lineage["work.final"].reader_programs == []


# --- cycle detection ---------------------------------------------------------


def test_cycle_is_reported_not_faked():
    # A writes p, reads q; B writes q, reads p  -> A<->B cyclic
    nodes = [
        _program("PROGRAM:a"),
        _program("PROGRAM:b"),
        _proc("a::b1", "PROGRAM:a", reads=["work.q"], writes=["work.p"]),
        _proc("b::b1", "PROGRAM:b", reads=["work.p"], writes=["work.q"]),
        _dataset("work.p"),
        _dataset("work.q"),
    ]
    g = _build(nodes)
    assert g.stats.is_dag is False
    assert g.stats.cycles == 1
    group = g.cycles[0]
    assert group.programs == ["PROGRAM:a", "PROGRAM:b"]
    assert {(e.source, e.target) for e in group.edges} == {
        ("PROGRAM:a", "PROGRAM:b"),
        ("PROGRAM:b", "PROGRAM:a"),
    }
    # condensation still yields an order containing both members (grouped)
    assert set(g.program_execution_order) == {"PROGRAM:a", "PROGRAM:b"}
    assert [f for f in g.flags if f.kind == "cycle"]


# --- referential validity ----------------------------------------------------


def test_every_edge_endpoint_is_in_node_index():
    nodes = [
        _program("PROGRAM:dm", calls=[{"name": "m", "macro_id": "macro::m", "line": 2}]),
        _program("PROGRAM:adsl"),
        _macro("macro::m", "PROGRAM:dm"),
        _proc("dm::b1", "PROGRAM:dm", reads=["sdtm.dm_raw"], writes=["sdtm.dm"]),
        _proc("adsl::b1", "PROGRAM:adsl", reads=["sdtm.dm"], writes=["work.adsl"]),
        _dataset("sdtm.dm_raw"),
        _dataset("sdtm.dm"),
        _dataset("work.adsl"),
    ]
    g = _build(nodes)
    ids = {n.id for n in g.node_index}
    for e in g.edges:
        assert e.source in ids, e
        assert e.target in ids, e
    # execution order references only known programs
    assert set(g.program_execution_order) <= ids


def test_graph_to_dict_is_strict_and_shaped():
    nodes = [
        _program("PROGRAM:dm"),
        _program("PROGRAM:adsl"),
        _proc("dm::b1", "PROGRAM:dm", writes=["sdtm.dm"]),
        _proc("adsl::b1", "PROGRAM:adsl", reads=["sdtm.dm"]),
        _dataset("sdtm.dm"),
    ]
    g = _build(nodes)
    d = graph_to_dict(g)
    assert set(d) >= {
        "schema_version", "source_inventory", "generated_at", "stats",
        "node_index", "edges", "program_execution_order", "cycles",
        "dataset_lineage", "flags",
    }
    assert d["stats"]["edges"] == {"reads": 1, "writes": 1, "calls": 0, "depends_on": 1}
    # reads/writes edges carry no attrs key; depends_on does
    reads = [e for e in d["edges"] if e["kind"] == "reads"][0]
    assert "attrs" not in reads
    dep = [e for e in d["edges"] if e["kind"] == "depends_on"][0]
    assert dep["attrs"]["via_datasets"] == ["sdtm.dm"]


# --- renderers don't crash on a representative graph -------------------------


def test_renderers_smoke():
    nodes = [
        _program("PROGRAM:dm"),
        _program("PROGRAM:adsl"),
        _proc("dm::b1", "PROGRAM:dm", reads=["sdtm.dm_raw"], writes=["sdtm.dm"]),
        _proc("adsl::b1", "PROGRAM:adsl", reads=["sdtm.dm"], writes=["work.adsl"]),
        _dataset("sdtm.dm_raw"),
        _dataset("sdtm.dm"),
        _dataset("work.adsl"),
    ]
    view = index_inventory(_inv(nodes))
    g = build_graph(view)
    mmd = render_overview_mermaid(g)
    assert mmd.startswith("flowchart LR")
    slice_md = render_context_slice(g, view, "PROGRAM:adsl")
    assert "# Lineage context — PROGRAM:adsl" in slice_md
    assert "Runs after: PROGRAM:dm" in slice_md
