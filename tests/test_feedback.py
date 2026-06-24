"""Offline tests for the lessons-learned feedback loop (sas2py.stages.feedback)
and its consumption by the translator — NEVER call Azure.

Two halves:
1. ``derive_lessons`` turns reconciliation diffs into SAS-aware action points with
   the right global / per-program split and severity labels.
2. The translator **consumes** a prior run's ``lessons.json``: the global lesson is
   appended to the system idiom guide, and a program's lesson is appended to its
   context slice. A fake LLM captures the prompts to prove it.
"""

from __future__ import annotations

import json
from pathlib import Path

from sas2py.config import Config
from sas2py.llm.client import LLMResponse
from sas2py.models import (
    SEVERITY_AESTHETIC,
    SEVERITY_ANALYTIC,
    DatasetRef,
    DiffKind,
    ReconciliationDiff,
    TranslationStatus,
    TranslationUnit,
    ValidationReport,
)
from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage
from sas2py.stages.feedback import derive_lessons, write_lessons
from sas2py.stages.translator import run_translation


def _report(dataset_id, program, diffs, *, runtime_error=None) -> ValidationReport:
    unit = TranslationUnit(
        sas_file="", py_file="", status=TranslationStatus.FAILED, source_sha=""
    )
    return ValidationReport(
        unit=unit,
        passed=runtime_error is None and not any(d.severity == SEVERITY_ANALYTIC for d in diffs),
        dataset=DatasetRef("work", dataset_id.split(".")[-1]),
        metrics={"dataset_id": dataset_id, "produced_by": program},
        diffs=diffs,
        runtime_error=runtime_error,
    )


# --- derivation --------------------------------------------------------------


def test_derive_lessons_maps_kinds_to_actions():
    reports = [
        _report("work.a", "PROGRAM:a", [
            ReconciliationDiff(kind=DiffKind.ROW_ORDER, severity=SEVERITY_AESTHETIC),
        ]),
        _report("work.b", "PROGRAM:b", [
            ReconciliationDiff(
                kind=DiffKind.VALUE, column="d", severity=SEVERITY_ANALYTIC,
                detail={"sas_family": "DATETIME", "mismatches": 2},
            ),
        ]),
    ]
    lessons = derive_lessons(reports)
    by_prog = lessons.by_program()
    assert set(by_prog) == {"PROGRAM:a", "PROGRAM:b"}
    # row-order lesson mentions sorting; date value lesson mentions the 1960 epoch
    assert any("sort_values" in it.action for it in by_prog["PROGRAM:a"])
    assert any("1960" in it.action for it in by_prog["PROGRAM:b"])


def test_derive_lessons_handles_runtime_error():
    lessons = derive_lessons([_report("work.x", "PROGRAM:x", [], runtime_error="boom")])
    assert any(it.kind == "LOAD_ERROR" for it in lessons.items)


def test_write_lessons_emits_global_per_program_and_json(tmp_path: Path):
    reports = [
        _report("work.a", "PROGRAM:a", [
            ReconciliationDiff(kind=DiffKind.ROW_ORDER, severity=SEVERITY_AESTHETIC),
        ]),
    ]
    paths = write_lessons(derive_lessons(reports), tmp_path)
    assert paths["global_md"].is_file()
    assert (tmp_path / "lessons" / "PROGRAM_a.md").is_file()
    payload = json.loads((tmp_path / "lessons.json").read_text())
    assert "global" in payload and "PROGRAM:a" in payload["programs"]


# --- translator consumption --------------------------------------------------


class _CapturingLLM:
    """A canned LLM that records every (prompt, system) pair it is asked."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def complete(self, prompt, *, system=None, max_tokens=None, temperature=None):
        self.calls.append((prompt, system or ""))
        code = (
            "import pandas as pd\n"
            "from sas2py import datastore\n\n"
            "def run():\n"
            "    datastore.save('work.out', pd.DataFrame({'x': [1]}))\n\n"
            "if __name__ == '__main__':\n"
            "    run()\n"
        )
        return LLMResponse(text=code, model="fake")


def _mini_codebase(root: Path) -> tuple[Path, Path]:
    cb = root / "mini"
    cb.mkdir(parents=True)
    (cb / "one.sas").write_text("data out;\n  x = 1;\nrun;\n")
    out = root / "out"
    inventory_stage.run_inventory(cb, out)
    graph_stage.run_graph(out)
    return cb, out


def test_translator_consumes_global_and_per_program_lessons(tmp_path: Path):
    cb, out = _mini_codebase(tmp_path)
    program_id = "PROGRAM:one"

    # Seed a prior run's lessons.json (what the validator/feedback stage would write).
    (out / "lessons.json").write_text(json.dumps({
        "generated_at": "now",
        "global": "- GLOBAL_LESSON_MARKER: always sort output deterministically.",
        "programs": {program_id: "- [analytic] PER_PROGRAM_MARKER: cast x to int."},
    }))

    llm = _CapturingLLM()
    run_translation(
        cb, out, tmp_path / "built", llm, Config(),
        max_attempts=1, run_loop=False, work_dir=tmp_path / "work",
    )

    assert llm.calls, "translator never called the LLM"
    prompt, system = llm.calls[0]
    # global lesson rode in on the system idiom guide
    assert "GLOBAL_LESSON_MARKER" in system
    assert "Lessons learned from previous runs" in system
    # per-program lesson rode in on the context embedded in the user prompt
    assert "PER_PROGRAM_MARKER" in prompt


def test_translator_without_lessons_is_unchanged(tmp_path: Path):
    cb, out = _mini_codebase(tmp_path)
    llm = _CapturingLLM()
    run_translation(
        cb, out, tmp_path / "built", llm, Config(),
        max_attempts=1, run_loop=False, work_dir=tmp_path / "work",
    )
    _, system = llm.calls[0]
    assert "Lessons learned from previous runs" not in system
