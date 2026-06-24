"""Offline tests for Stage 5 (validator) — no LLM (llm=None → rule-based lessons).

Builds a synthetic ``run_manifest.json`` + persisted parquet outputs and a folder of
reference CSV/Excel files, then runs the validator end-to-end and asserts: pass/fail
classification, aesthetic-only passes, the consolidated + per-dataset report
artifacts, unmatched handling, and that the feedback loop wrote lessons.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from sas2py.config import Config
from sas2py.models import DiffKind
from sas2py.stages.validator import run_validation


def _setup(root: Path) -> tuple[Path, Path, Path]:
    out = root / "output"
    outs = root / "outputs"
    exp = root / "expected"
    for d in (out, outs, exp):
        d.mkdir(parents=True)

    good = pd.DataFrame({"id": [1, 2, 3], "rev": [10.0, 20.0, 30.0]})
    good.to_parquet(outs / "work.good.parquet", index=False)
    bad = pd.DataFrame({"id": [1, 2, 3], "rev": [10.0, 20.0, 99.0]})
    bad.to_parquet(outs / "work.bad.parquet", index=False)
    shuffled = good.iloc[[2, 0, 1]].reset_index(drop=True)
    shuffled.to_parquet(outs / "work.ord.parquet", index=False)
    orphan = good.copy()
    orphan.to_parquet(outs / "work.orphan.parquet", index=False)

    manifest = {
        "work.good": {"file": str(outs / "work.good.parquet"), "produced_by": "PROGRAM:p1"},
        "work.bad": {"file": str(outs / "work.bad.parquet"), "produced_by": "PROGRAM:p2"},
        "work.ord": {"file": str(outs / "work.ord.parquet"), "produced_by": "PROGRAM:p3"},
        "work.orphan": {"file": str(outs / "work.orphan.parquet"), "produced_by": "PROGRAM:p4"},
    }
    (out / "run_manifest.json").write_text(json.dumps(manifest))
    (out / "translation_report.json").write_text(
        json.dumps({"files": [
            {"program_id": "PROGRAM:p1", "relative_path": "p1.sas", "py_relpath": "p1.py"},
        ]})
    )

    # references: csv for good/bad/ord (ord ordered differently) + one with no actual
    good.to_csv(exp / "work.good.csv", index=False)
    good.to_csv(exp / "work.bad.csv", index=False)  # bad's reference is the correct data
    good.to_excel(exp / "work.ord.xlsx", index=False)  # Excel path, ordered 1,2,3
    good.to_csv(exp / "work.no_actual.csv", index=False)  # expected with no produced output
    return out, outs, exp


def test_run_validation_classifies_and_reports(tmp_path: Path):
    out, outs, exp = _setup(tmp_path)
    summary = run_validation(
        tmp_path, out, expected_dir=exp, outputs_dir=outs, config=Config(), llm=None
    )

    by_id = {r.metrics["dataset_id"]: r for r in summary.reports}
    assert by_id["work.good"].passed and by_id["work.good"].diffs == []
    assert by_id["work.ord"].passed  # aesthetic ROW_ORDER only
    assert any(d.kind is DiffKind.ROW_ORDER for d in by_id["work.ord"].diffs)
    assert not by_id["work.bad"].passed
    assert any(d.kind is DiffKind.VALUE for d in by_id["work.bad"].diffs)

    counts = summary.counts()
    # 3 matched datasets: good + ord pass, bad fails (orphan/no_actual are unmatched).
    assert counts["passed"] == 2 and counts["failed"] == 1
    # work.orphan produced but no reference; work.no_actual referenced but not produced
    assert "work.orphan" in summary.unmatched_actual
    assert "work.no_actual.csv" in summary.unmatched_expected


def test_validation_writes_artifacts(tmp_path: Path):
    out, outs, exp = _setup(tmp_path)
    run_validation(tmp_path, out, expected_dir=exp, outputs_dir=outs, config=Config(), llm=None)

    assert (out / "validation_report.json").is_file()
    md = (out / "validation_report.md").read_text()
    assert "Validation report" in md and "FAIL" in md
    # per-dataset reports
    assert (out / "validation" / "work.bad.json").is_file()
    doc = json.loads((out / "validation" / "work.bad.json").read_text())
    assert doc["passed"] is False and doc["produced_by"] == "PROGRAM:p2"

    # feedback loop ran and produced lessons attributed to the failing/aesthetic programs
    assert (out / "lessons_learned.md").is_file()
    lessons = json.loads((out / "lessons.json").read_text())
    assert "PROGRAM:p2" in lessons["programs"]  # value-diff program
    assert "PROGRAM:p3" in lessons["programs"]  # row-order program


def test_missing_manifest_raises(tmp_path: Path):
    out = tmp_path / "output"
    out.mkdir()
    (tmp_path / "expected").mkdir()
    try:
        run_validation(
            tmp_path, out, expected_dir=tmp_path / "expected",
            outputs_dir=tmp_path / "outputs", config=Config(), llm=None,
        )
    except FileNotFoundError as exc:
        assert "run_manifest.json" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("expected FileNotFoundError for missing manifest")
