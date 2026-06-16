"""Offline tests for the orchestrator (Stage 4).

Synthetic mini-codebases with hand-written "translated" .py modules exercise the
DAG executor: dependency-ordered runs over a PERMANENT handoff, per-program WORK
isolation, and every SKIP reason (not_translated, missing_input, blocked_upstream,
cyclic_dependency) + runtime failure propagation. Real inventory/graph artifacts
are produced by the actual Stage 1/2 code; the translation_report is synthesized to
control per-program status. No LLM, no reconciliation.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from sas2py.datastore import DataStore
from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage
from sas2py.stages.orchestrator import run_orchestration

_PY_HEAD = "import pandas as pd\nfrom sas2py import datastore\n\n\ndef run():\n"
_PY_TAIL = '\n\nif __name__ == "__main__":\n    run()\n'


def _py(body: str) -> str:
    return _PY_HEAD + body + _PY_TAIL


def _build(root: Path, files: dict[str, dict[str, str]], *, seed: bool = False):
    """Create a mini codebase, run real inventory+graph, write built .py + report."""
    cb = root / "mini"
    cb.mkdir(parents=True, exist_ok=True)
    if seed:
        (cb / "input").mkdir(exist_ok=True)
        (cb / "input" / "seed.csv").write_text("id,v\n1,10\n2,20\n")
    for stem, spec in files.items():
        (cb / f"{stem}.sas").write_text(spec["sas"])

    out = root / "out"
    inventory_stage.run_inventory(cb, out)
    graph_stage.run_graph(out)

    built = root / "built"
    (built / "mini").mkdir(parents=True, exist_ok=True)
    report_files = []
    for stem, spec in files.items():
        (built / "mini" / f"{stem}.py").write_text(spec["py"])
        report_files.append(
            {
                "program_id": f"PROGRAM:{stem}",
                "relative_path": f"{stem}.sas",
                "py_relpath": f"{stem}.py",
                "status": spec.get("status", "translated_ok"),
                "attempts": 1,
                "ran": True,
                "last_error": None,
                "note": None,
            }
        )
    (out / "translation_report.json").write_text(
        json.dumps(
            {
                "codebase": "mini",
                "built_dir": str(built / "mini"),
                "generated_at": "t",
                "ran_loop": True,
                "halted_at": None,
                "status_counts": {},
                "files": report_files,
            }
        )
    )
    return cb, out, built


def _run(root: Path, files, *, seed=False, **kw):
    cb, out, built = _build(root, files, seed=seed)
    report = run_orchestration(
        cb, out, built,
        work_dir=root / "work", outputs_dir=root / "outs", clean=True, **kw,
    )
    status = {r.program_id: r for r in report.runs}
    return report, status, out


# --- 1. clean chain via a PERMANENT dataset ----------------------------------


def test_clean_chain_runs_in_order_and_persists_outputs(tmp_path: Path):
    files = {
        "a": {
            "sas": 'proc import datafile="input/seed.csv" out=lib.base dbms=csv replace;\nrun;\n',
            "py": _py('    datastore.save("lib.base", datastore.load("file:input/seed.csv"))'),
        },
        "b": {
            "sas": "data lib.result;\n  set lib.base;\nrun;\n",
            "py": _py('    datastore.save("lib.result", datastore.load("lib.base"))'),
        },
    }
    report, status, out = _run(tmp_path, files, seed=True)
    assert status["PROGRAM:a"].status == "ran_ok"
    assert status["PROGRAM:b"].status == "ran_ok"
    # b ran after a (a produced lib.base which b consumed)
    assert "lib.base" in status["PROGRAM:a"].datasets_produced
    assert "lib.result" in status["PROGRAM:b"].datasets_produced
    # candidate outputs persisted + manifest
    manifest = json.loads((out / "run_manifest.json").read_text())
    assert "lib.result" in manifest and "lib.base" in manifest
    assert manifest["lib.result"]["rows"] == 2 and manifest["lib.result"]["cols"] == 2
    assert (tmp_path / "outs" / "lib.result.parquet").exists()


# --- 2. WORK isolation -------------------------------------------------------


def test_work_datasets_are_isolated_per_program(tmp_path: Path):
    files = {
        "w1": {
            "sas": "data work.tmp;\n  v=1;\nrun;\ndata lib.w1;\n  set work.tmp;\nrun;\n",
            "py": _py(
                '    datastore.save("work.tmp", pd.DataFrame({"v": [1]}))\n'
                '    datastore.save("lib.w1", datastore.load("work.tmp"))'
            ),
        },
        "w2": {
            "sas": "data work.tmp;\n  v=2;\nrun;\ndata lib.w2;\n  set work.tmp;\nrun;\n",
            "py": _py(
                '    datastore.save("work.tmp", pd.DataFrame({"v": [2]}))\n'
                '    datastore.save("lib.w2", datastore.load("work.tmp"))'
            ),
        },
    }
    report, status, out = _run(tmp_path, files)
    assert status["PROGRAM:w1"].status == "ran_ok"
    assert status["PROGRAM:w2"].status == "ran_ok"

    # The two same-named WORK.tmp datasets did NOT collide — each scope kept its own.
    s1 = DataStore(tmp_path / "work", isolated=True, scope="PROGRAM:w1")
    s2 = DataStore(tmp_path / "work", isolated=True, scope="PROGRAM:w2")
    assert int(s1.load("work.tmp")["v"].iloc[0]) == 1
    assert int(s2.load("work.tmp")["v"].iloc[0]) == 2
    # and the permanent outputs reflect each program's own WORK value
    shared = DataStore(tmp_path / "work", isolated=True)
    assert int(shared.load("lib.w1")["v"].iloc[0]) == 1
    assert int(shared.load("lib.w2")["v"].iloc[0]) == 2


# --- 3. not_translated -> downstream blocked_upstream ------------------------


def test_not_translated_blocks_downstream(tmp_path: Path):
    files = {
        "a": {
            "sas": 'proc import datafile="input/seed.csv" out=lib.base dbms=csv replace;\nrun;\n',
            "py": _py('    datastore.save("lib.base", datastore.load("file:input/seed.csv"))'),
            "status": "flow_failed",  # not translated_ok
        },
        "b": {
            "sas": "data lib.result;\n  set lib.base;\nrun;\n",
            "py": _py('    datastore.save("lib.result", datastore.load("lib.base"))'),
        },
    }
    report, status, out = _run(tmp_path, files, seed=True)
    assert status["PROGRAM:a"].status == "skipped"
    assert status["PROGRAM:a"].reason == "not_translated"
    assert status["PROGRAM:b"].status == "skipped"
    assert status["PROGRAM:b"].reason == "blocked_upstream"
    assert status["PROGRAM:b"].blocking == [{"dataset": "lib.base", "producer": "PROGRAM:a"}]


# --- 4. missing external input -> missing_input skip -------------------------


def test_missing_external_input_is_skipped(tmp_path: Path):
    files = {
        "a": {
            "sas": 'proc import datafile="input/missing.csv" out=lib.base dbms=csv replace;\nrun;\n',
            "py": _py('    datastore.save("lib.base", datastore.load("file:input/missing.csv"))'),
        },
        "b": {
            "sas": "data lib.result;\n  set lib.base;\nrun;\n",
            "py": _py('    datastore.save("lib.result", datastore.load("lib.base"))'),
        },
    }
    report, status, out = _run(tmp_path, files)  # no seed -> input/missing.csv absent
    assert status["PROGRAM:a"].status == "skipped"
    assert status["PROGRAM:a"].reason == "missing_input"
    assert status["PROGRAM:a"].missing == ["file:input/missing.csv"]
    assert status["PROGRAM:b"].reason == "blocked_upstream"


# --- 5. runtime failure -> failed + downstream blocked -----------------------


def test_runtime_failure_marks_failed_and_blocks_downstream(tmp_path: Path):
    files = {
        "a": {
            "sas": "data lib.base;\n  x=1;\nrun;\n",
            "py": _py('    raise ValueError("intentional runtime boom")'),
        },
        "b": {
            "sas": "data lib.result;\n  set lib.base;\nrun;\n",
            "py": _py('    datastore.save("lib.result", datastore.load("lib.base"))'),
        },
    }
    report, status, out = _run(tmp_path, files)
    assert status["PROGRAM:a"].status == "failed"
    assert "intentional runtime boom" in (status["PROGRAM:a"].error or "")
    assert status["PROGRAM:b"].status == "skipped"
    assert status["PROGRAM:b"].reason == "blocked_upstream"


# --- 6. cyclic dependency -> cyclic_dependency skip --------------------------


def test_cyclic_scc_is_skipped(tmp_path: Path):
    files = {
        "a": {
            "sas": "data lib.p;\n  set lib.q;\nrun;\n",
            "py": _py("    pass"),
        },
        "b": {
            "sas": "data lib.q;\n  set lib.p;\nrun;\n",
            "py": _py("    pass"),
        },
    }
    report, status, out = _run(tmp_path, files)
    # a<->b form a real cycle via permanent datasets -> both skipped, neither run
    assert status["PROGRAM:a"].reason == "cyclic_dependency"
    assert status["PROGRAM:b"].reason == "cyclic_dependency"
    assert all(r.status == "skipped" for r in report.runs)


# --- report shape ------------------------------------------------------------


def test_run_report_md_and_json_written(tmp_path: Path):
    files = {
        "a": {
            "sas": 'proc import datafile="input/seed.csv" out=lib.base dbms=csv replace;\nrun;\n',
            "py": _py('    datastore.save("lib.base", datastore.load("file:input/seed.csv"))'),
        },
    }
    report, status, out = _run(tmp_path, files, seed=True)
    assert (out / "run_report.json").is_file()
    assert (out / "run_report.md").is_file()
    md = (out / "run_report.md").read_text()
    assert "Orchestrator run report" in md
    assert "Candidate outputs" in md
