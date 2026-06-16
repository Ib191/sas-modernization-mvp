"""Integration tests for Stage 1 inventory build + serialization.

Builds a tiny, clearly-synthetic SAS codebase in a temp dir (plus one readable CSV
fixture to exercise column inference) and asserts the resulting node set, role
classification, cross-reference integrity, and JSON shape.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from sas2py.stages.inventory import (
    build_inventory,
    inventory_to_dict,
    render_markdown,
    write_inventory,
    _infer_delimited_dtype,
)

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture()
def codebase(tmp_path: Path) -> Path:
    """A small multi-program SAS codebase with one locatable CSV."""
    (tmp_path / "macros").mkdir()
    (tmp_path / "sdtm").mkdir()
    (tmp_path / "load").mkdir()
    (tmp_path / "raw").mkdir()

    (tmp_path / "macros" / "derive_age.sas").write_text(
        "%macro derive_age(birth, ref);\n"
        "  intck('year', &birth, &ref)\n"
        "%mend derive_age;\n",
        encoding="utf-8",
    )
    (tmp_path / "sdtm" / "dm.sas").write_text(
        'libname sdtm "data/sdtm";\n'
        "proc sort data=sdtm.dm_raw out=work.dm_sorted;\n"
        "  by usubjid;\n"
        "run;\n"
        "\n"
        "data sdtm.dm;\n"
        "  set work.dm_sorted;\n"
        "  age = %derive_age(brthdtc, dmdtc);\n"
        '  label age = "Age at Visit";\n'
        "run;\n",
        encoding="utf-8",
    )
    (tmp_path / "load" / "import.sas").write_text(
        'proc import datafile="raw/customers.csv" out=work.customers dbms=csv replace;\n'
        "run;\n"
        "\n"
        "data work.report;\n"
        "  set work.customers;\n"
        "run;\n",
        encoding="utf-8",
    )
    shutil.copy(FIXTURES / "customers.csv", tmp_path / "raw" / "customers.csv")
    return tmp_path


def _node_index(inv) -> dict[str, dict]:
    return {n["id"]: n for n in inventory_to_dict(inv)["nodes"]}


# --- node set + roles --------------------------------------------------------


def test_program_and_macro_nodes(codebase: Path):
    inv = build_inventory(codebase)
    prog_ids = {p.id for p in inv.programs}
    assert prog_ids == {"PROGRAM:derive_age", "PROGRAM:dm", "PROGRAM:import"}
    assert {m.id for m in inv.macros} == {"macro::derive_age"}


def test_macro_call_resolves_to_defined_macro(codebase: Path):
    inv = build_inventory(codebase)
    dm = next(p for p in inv.programs if p.id == "PROGRAM:dm")
    assert [c.name for c in dm.calls] == ["derive_age"]
    assert dm.calls[0].macro_id == "macro::derive_age"
    assert "undefined_macro" not in dm.flags


def test_role_classification(codebase: Path):
    inv = build_inventory(codebase)
    roles = {d.id: d.role for d in inv.datasets}
    assert roles["sdtm.dm_raw"] == "input"  # only read
    assert roles["sdtm.dm"] == "output"  # only written
    assert roles["work.dm_sorted"] == "intermediate"  # written then read
    assert roles["work.customers"] == "intermediate"
    assert roles["work.report"] == "output"


def test_external_file_dataset_located_and_columns_inferred(codebase: Path):
    inv = build_inventory(codebase)
    csv_ds = next(d for d in inv.datasets if d.id == "file:raw/customers.csv")
    assert csv_ds.ref_type == "external_file"
    assert csv_ds.role == "input"
    assert csv_ds.physical_path == "raw/customers.csv"
    assert csv_ds.columns_status == "known"

    cols = {c.name: c for c in inv.columns if c.dataset_id == csv_ds.id}
    assert set(cols) == {"id", "name", "signup_date", "amount", "active"}
    assert cols["id"].dtype == "integer"
    assert cols["name"].dtype == "string"
    assert cols["signup_date"].dtype == "date"
    assert cols["amount"].dtype == "float"
    assert cols["active"].dtype == "boolean"
    assert cols["amount"].nullable is True  # row 3 is blank
    assert cols["id"].position == 0


def test_unlocatable_dataset_flagged_schema_unreadable(codebase: Path):
    inv = build_inventory(codebase)
    sorted_ds = next(d for d in inv.datasets if d.id == "work.dm_sorted")
    assert sorted_ds.columns_status == "unknown"
    assert sorted_ds.column_ids == []
    assert "schema_unreadable" in sorted_ds.flags


# --- JSON shape + cross-reference integrity ----------------------------------


def test_json_shape_and_stats(codebase: Path):
    inv = build_inventory(codebase)
    doc = inventory_to_dict(inv)
    assert doc["schema_version"] == "1.0"
    assert doc["codebase_folder"] == codebase.name
    stats = doc["stats"]
    assert stats["programs"] == 3
    assert stats["macros"] == 1
    assert stats["datasets"] == len(inv.datasets)
    # flagged count is consistent with the node flags.
    assert stats["flagged"] == sum(1 for n in doc["nodes"] if n["flags"])


def test_cross_reference_integrity(codebase: Path):
    inv = build_inventory(codebase)
    doc = inventory_to_dict(inv)
    ids = {n["id"] for n in doc["nodes"]}
    for n in doc["nodes"]:
        if n["kind"] == "proc":
            for ref in (*n["reads"], *n["writes"]):
                assert ref["dataset_id"] in ids
        elif n["kind"] == "program":
            for call in n["calls"]:
                assert call["macro_id"] is None or call["macro_id"] in ids
        elif n["kind"] == "column":
            assert n["attrs"]["dataset_id"] in ids
        elif n["kind"] == "dataset":
            for cid in n["column_ids"]:
                assert cid in ids


def test_proc_node_carries_source_text_program_does_not(codebase: Path):
    inv = build_inventory(codebase)
    nodes = _node_index(inv)
    a_proc = next(n for n in nodes.values() if n["kind"] == "proc")
    assert a_proc["source"]["text"]  # procs carry raw block text
    a_program = next(n for n in nodes.values() if n["kind"] == "program")
    assert "text" not in a_program["source"]  # programs do not


def test_writes_strict_json_and_markdown(codebase: Path, tmp_path: Path):
    inv = build_inventory(codebase)
    out = tmp_path / "out"
    json_path, md_path = write_inventory(inv, out)
    # Strict JSON round-trips.
    reloaded = json.loads(json_path.read_text(encoding="utf-8"))
    assert reloaded["nodes"]
    # Markdown mentions each program and is non-empty.
    md = md_path.read_text(encoding="utf-8")
    for prog in inv.programs:
        assert prog.id in md
    assert render_markdown(inv) == md


# --- encoding fallback -------------------------------------------------------


def test_encoding_fallback_flagged(tmp_path: Path):
    # cp1252 byte 0x92 (right single quote) is invalid utf-8 → fallback expected.
    (tmp_path / "p.sas").write_bytes(b"data a;\n  x = 'Caf\x92';\n  set b;\nrun;\n")
    inv = build_inventory(tmp_path)
    prog = inv.programs[0]
    assert "encoding_fallback" in prog.flags


# --- dtype inference unit ----------------------------------------------------


def test_delimited_dtype_inference():
    assert _infer_delimited_dtype(["1", "2", "3"]) == "integer"
    assert _infer_delimited_dtype(["1.5", "2", "3"]) == "float"
    assert _infer_delimited_dtype(["true", "false"]) == "boolean"
    assert _infer_delimited_dtype(["2023-01-01", "2023-02-02"]) == "date"
    assert _infer_delimited_dtype(["2023-01-01 10:00:00"]) == "datetime"
    assert _infer_delimited_dtype(["abc", "1"]) == "string"
    assert _infer_delimited_dtype(["", ""]) == "string"
