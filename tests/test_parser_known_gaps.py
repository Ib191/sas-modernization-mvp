"""Regression guards distilled from the MEPS hardening-analysis pass.

Each test encodes the CORRECT behavior for a defect found in the real MEPS
codebase and is currently marked ``xfail(strict=True)``: it documents a known
parser/graph gap, keeps the suite green today, and will turn RED (xpass under
strict xfail) the moment the defect is fixed — forcing the marker to be removed
and the test promoted to a permanent guard.

Fixtures are MINIMAL synthetic distillations, never copied codebase content. See
``output/eval/parser_graph_eval.md`` for the full failure-mode catalog; the
``DEFECT`` ids below cross-reference it.
"""

from __future__ import annotations

from sas2py.parsing.blocks import collect_librefs_filerefs, extract_blocks
from sas2py.parsing.macros import extract_macro_calls, extract_macros
from sas2py.parsing.tokenizer import LineMap, mask_comments_and_strings, split_statements
from sas2py.stages.graph import build_graph, index_inventory
from sas2py.stages.inventory import build_inventory, inventory_to_dict


def parse(text: str):
    """Run the per-file heuristic pipeline on a snippet (mirrors test_parsing)."""
    masked = mask_comments_and_strings(text)
    line_map = LineMap(text)
    statements = split_statements(masked, text, line_map)
    _, filerefs = collect_librefs_filerefs(statements)
    macros, regions = extract_macros(masked, text, line_map, "PROGRAM:t")
    procs = extract_blocks(statements, text, line_map, "t", "PROGRAM:t", regions, filerefs)
    calls = extract_macro_calls(statements, line_map, regions)
    return procs, macros, calls


def _writes(proc):
    return [w.dataset_id for w in proc.writes]


def _reads(proc):
    return [r.dataset_id for r in proc.reads]


# --- DEFECT 1: ODS OUTPUT creates datasets that are silently not captured -----


def test_ods_output_dataset_has_a_producer():  # DEFECT-1 FIXED
    text = (
        "ods output statistics=work.stats;\n"
        "proc surveymeans data=work.indata;\n"
        "  var x;\n"
        "run;\n"
        "proc print data=work.stats;\n"
        "run;\n"
    )
    procs, _, _ = parse(text)
    writes = {w for p in procs for w in _writes(p)}
    # `ods output statistics=work.stats` makes the surveymeans step PRODUCE work.stats.
    assert "work.stats" in writes


# --- DEFECT 2: implicit/explicit _LAST_ dataset not resolved ------------------


def test_proc_without_data_option_resolves_or_flags_last():  # DEFECT-2a FIXED
    text = "data a;\n  set raw;\nrun;\nproc sort;\n  by id;\nrun;\n"
    procs, _, _ = parse(text)
    sort = next(p for p in procs if p.proc_name == "sort")
    # An in-place `proc sort;` operates on _LAST_ (work.a); the dependency must be
    # resolved OR at least flagged — never silently empty.
    assert _reads(sort) or sort.flags


def test_explicit_last_is_not_a_phantom_dataset():  # DEFECT-2b FIXED
    text = "data a;\n  set raw;\nrun;\nproc print data=_last_;\nrun;\n"
    procs, _, _ = parse(text)
    pr = next(p for p in procs if p.proc_name == "print")
    assert "work._last_" not in _reads(pr)


# --- DEFECT 4: PROC XCOPY out=WORK misparses the WORK library as a dataset -----


def test_xcopy_out_work_is_a_library_not_a_dataset():  # DEFECT-4 FIXED
    text = "proc xcopy in=srclib out=work import;\nrun;\n"
    procs, _, _ = parse(text)
    writes = {w for p in procs for w in _writes(p)}
    assert "work.work" not in writes


# --- DEFECT 6: `&` as logical-AND in where=() misread as a macro variable ------


def test_logical_and_in_where_is_not_dynamic_codegen():  # DEFECT-6 FIXED
    text = "data out;\n  set raw(where=(a in (1, 2) & b = 3));\nrun;\n"
    procs, _, _ = parse(text)
    # The step is fully static (reads work.raw, writes work.out); the `&` is an
    # operator, not a macro trigger, so it must NOT be flagged dynamic_codegen.
    assert "dynamic_codegen" not in procs[0].flags
    assert _reads(procs[0]) == ["work.raw"]
    assert _writes(procs[0]) == ["work.out"]


# --- DEFECT 3: duplicate macro names across files collapse to one node ---------


def test_duplicate_macro_names_across_files_stay_distinct(tmp_path):  # DEFECT-3 FIXED
    cb = tmp_path / "cb"
    cb.mkdir()
    (cb / "f1.sas").write_text("%macro load(f);\n  data out1; set src1; run;\n%mend;\n%load(one);\n")
    (cb / "f2.sas").write_text("%macro load(f);\n  data out2; set src2; run;\n%mend;\n%load(two);\n")
    inv = build_inventory(cb)
    # Two files each define a DIFFERENT macro named `load`; they must not collapse
    # into a single global node (which mis-attributes f2's calls to f1).
    assert len(inv.macros) == 2


# --- DEFECT 5: WORK names shared across independent programs => false lineage ---


def test_independent_programs_do_not_share_work_datasets(tmp_path):  # DEFECT-5 FIXED
    cb = tmp_path / "cb"
    cb.mkdir()
    (cb / "a.sas").write_text("data tmp;\n  set src_a;\nrun;\nproc print data=tmp;\nrun;\n")
    (cb / "b.sas").write_text("data tmp;\n  set src_b;\nrun;\nproc print data=tmp;\nrun;\n")
    inv = build_inventory(cb)
    graph = build_graph(index_inventory(inventory_to_dict(inv)))
    dep = [(e.source, e.target) for e in graph.edges if e.kind == "depends_on"]
    # a.sas and b.sas are independent; both reuse the WORK name `tmp`. Per-session
    # WORK means this must NOT create cross-program depends_on (here it fabricates
    # A<->B edges and a false cycle). Resolution strategy deferred to example 2.
    assert dep == []
