"""Unit tests for the heuristic SAS parser (tokenizer + block/macro extraction).

Small, clearly-synthetic snippets — never the user's real codebase. Cover the
parsing rules called out in CLAUDE.md §5: step termination with/without ``run;``,
comment/string edge cases, libref→WORK defaulting, macro scoping, and external
file references.
"""

from __future__ import annotations

from sas2py.parsing.blocks import collect_librefs_filerefs, extract_blocks
from sas2py.parsing.macros import extract_macro_calls, extract_macros
from sas2py.parsing.tokenizer import (
    LineMap,
    mask_comments_and_strings,
    split_statements,
)


def parse(text: str):
    """Run the full per-file heuristic pipeline on a snippet."""
    masked = mask_comments_and_strings(text)
    line_map = LineMap(text)
    statements = split_statements(masked, text, line_map)
    librefs, filerefs = collect_librefs_filerefs(statements)
    macros, regions = extract_macros(masked, text, line_map, "PROGRAM:t")
    procs = extract_blocks(
        statements, text, line_map, "t", "PROGRAM:t", regions, filerefs
    )
    calls = extract_macro_calls(statements, line_map, regions)
    return procs, macros, calls


def _reads(proc):
    return [r.dataset_id for r in proc.reads]


def _writes(proc):
    return [w.dataset_id for w in proc.writes]


# --- comment / string edge cases --------------------------------------------


def test_semicolon_inside_string_does_not_split():
    procs, _, _ = parse('data a;\n  x = "hi; there";\n  set b;\nrun;')
    assert len(procs) == 1
    assert _writes(procs[0]) == ["work.a"]
    assert _reads(procs[0]) == ["work.b"]


def test_semicolon_inside_block_comment_is_inert():
    procs, _, _ = parse("data a;\n  /* drop ; this */\n  set b;\nrun;")
    assert len(procs) == 1
    assert _reads(procs[0]) == ["work.b"]


def test_star_statement_comment_is_skipped():
    procs, _, _ = parse("* a leading comment ;\ndata a;\n  set b;\nrun;")
    assert len(procs) == 1
    assert procs[0].proc_kind == "data"


# --- step termination --------------------------------------------------------


def test_step_termination_with_run():
    procs, _, _ = parse("data a;\n  set b;\nrun;")
    assert len(procs) == 1
    assert procs[0].source.span[0] == 1


def test_step_termination_without_run_starts_new_step():
    procs, _, _ = parse("data a;\n  set x;\ndata b;\n  set y;\nrun;")
    assert [p.id for p in procs] == ["t::b1", "t::b2"]
    assert _reads(procs[0]) == ["work.x"]
    assert _reads(procs[1]) == ["work.y"]


# --- libref defaulting -------------------------------------------------------


def test_unqualified_names_default_to_work():
    procs, _, _ = parse("data out;\n  set raw;\nrun;")
    assert _writes(procs[0]) == ["work.out"]
    assert _reads(procs[0]) == ["work.raw"]


def test_qualified_libref_is_preserved():
    procs, _, _ = parse("proc sort data=sdtm.dm_raw out=work.sorted;\n  by id;\nrun;")
    assert _reads(procs[0]) == ["sdtm.dm_raw"]
    assert _writes(procs[0]) == ["work.sorted"]


# --- macro scoping -----------------------------------------------------------


def test_macro_definition_with_inner_step():
    text = (
        "%macro build(lib);\n"
        "  data &lib..out;\n"
        "    set &lib..in;\n"
        "  run;\n"
        "%mend build;\n"
    )
    procs, macros, _ = parse(text)
    # The inner DATA step belongs to the macro, not the top-level PROC list.
    assert procs == []
    assert len(macros) == 1
    assert macros[0].id == "macro::build"
    assert [p.name for p in macros[0].params] == ["lib"]
    # A macro that generates whole steps is flagged, not silently mis-parsed.
    assert "dynamic_codegen" in macros[0].flags


def test_macro_call_recorded_at_top_level():
    text = "data dm;\n  age = %derive_age(b, r);\nrun;"
    _, _, calls = parse(text)
    assert [c.name for c in calls] == ["derive_age"]
    assert calls[0].line == 2


def test_macro_keywords_are_not_calls():
    text = "%let x = 1;\ndata a;\n  set b;\nrun;"
    _, _, calls = parse(text)
    assert calls == []


# --- external file references ------------------------------------------------


def test_infile_external_reference():
    procs, _, _ = parse('data raw;\n  infile "input/people.dat";\n  input n $ a;\nrun;')
    assert "file:input/people.dat" in _reads(procs[0])
    assert _writes(procs[0]) == ["work.raw"]


def test_proc_import_external_reference():
    text = 'proc import datafile="x/y.csv" out=work.z dbms=csv replace;\nrun;'
    procs, _, _ = parse(text)
    assert _reads(procs[0]) == ["file:x/y.csv"]
    assert _writes(procs[0]) == ["work.z"]


def test_filename_then_infile_resolves_path():
    text = (
        'filename src "feeds/orders.txt";\n'
        "data orders;\n"
        "  infile src;\n"
        "  input id;\n"
        "run;"
    )
    procs, _, _ = parse(text)
    assert "file:feeds/orders.txt" in _reads(procs[0])


# --- proc sql ----------------------------------------------------------------


def test_proc_sql_from_and_create_table():
    text = (
        "proc sql;\n"
        "  create table work.joined as\n"
        "  select a.id from lib.a as a, lib.b as b;\n"
        "quit;"
    )
    procs, _, _ = parse(text)
    assert _writes(procs[0]) == ["work.joined"]
    assert set(_reads(procs[0])) == {"lib.a", "lib.b"}
