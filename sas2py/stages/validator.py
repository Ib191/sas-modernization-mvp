"""Stage 5 — Validator: run each built step and reconcile it (CLAUDE.md §3.5, §2).

Compares each **candidate output dataset** the orchestrator persisted
(``workspace/outputs/`` + ``run_manifest.json``) against the **reference SAS
output** the user drops in an ``expected/`` folder, per the success criterion (§2).
Validation is a **first-class stage**: a step that runs cleanly but drops a
BY-group is *not* validated.

Aesthetic vs analytic
---------------------
Reconciliation (delegated to :mod:`sas2py.reconcile`) classifies each difference as
*aesthetic* (row/column order, dtype representation — the data is equivalent) or
*analytic* (missing/extra rows, missing columns, out-of-tolerance values). A
dataset **passes** when it has no analytic diff. *Every* diff (aesthetic included)
is forwarded to the lessons-learned feedback loop (:mod:`sas2py.stages.feedback`) so
the next run converges toward an exact match.

Consumes / produces
--------------------
- **Consumes:** ``output/run_manifest.json`` (the actual datasets), the
  ``expected/`` folder (CSV/Excel reference files, mapped by filename or an optional
  ``expected_map.json``), ``output/translation_report.json`` (for source/py paths),
  and :class:`~sas2py.config.Tolerances`.
- **Produces:** per-dataset :class:`~sas2py.models.ValidationReport`s under
  ``output/validation/``, a consolidated ``output/validation_report.{json,md}``,
  and (via the feedback stage) ``output/lessons_learned.md`` + per-program lessons.

SAS-specific concerns (CLAUDE.md §2, §5)
----------------------------------------
- Comparison is order-insensitive and missing-value-/float-tolerance-/CHAR-aware —
  all delegated to :func:`sas2py.reconcile.reconcile`.
- A clean run never passes by itself; only reconciliation passes (CLAUDE.md §2).
- ``runtime_error`` distinguishes "could not load an output" from "ran but did not
  reconcile" so the debugger (§3.6) can choose its tactic.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sas2py.config import Config
from sas2py.models import (
    SEVERITY_ANALYTIC,
    DatasetRef,
    TranslationStatus,
    TranslationUnit,
    ValidationReport,
)
from sas2py.reconcile import reconcile

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

    from sas2py.llm.client import CompletionClient
    from sas2py.telemetry import Telemetry

logger = logging.getLogger(__name__)

_EXPECTED_EXTS = {".csv", ".tsv", ".txt", ".xlsx", ".xls", ".xlsm"}


@dataclass
class ValidationSummary:
    """Aggregate result of a validation pass (also serialized to disk)."""

    codebase: str
    generated_at: str
    reports: list[ValidationReport] = field(default_factory=list)
    unmatched_actual: list[str] = field(default_factory=list)  # produced, no expected
    unmatched_expected: list[str] = field(default_factory=list)  # expected, no actual

    def counts(self) -> dict[str, int]:
        passed = sum(1 for r in self.reports if r.passed and r.runtime_error is None)
        failed = sum(1 for r in self.reports if not r.passed and r.runtime_error is None)
        errored = sum(1 for r in self.reports if r.runtime_error is not None)
        return {
            "passed": passed,
            "failed": failed,
            "errored": errored,
            "unmatched_actual": len(self.unmatched_actual),
            "unmatched_expected": len(self.unmatched_expected),
        }


# ---------------------------------------------------------------------------
# Public entry point (the CLI command target)
# ---------------------------------------------------------------------------


def run_validation(
    codebase_folder: Path,
    output_dir: Path,
    *,
    expected_dir: Path,
    outputs_dir: Path,
    config: Config,
    llm: "CompletionClient | None" = None,
    telemetry: "Telemetry | None" = None,
) -> ValidationSummary:
    """Reconcile every candidate output against its reference and write reports.

    Parameters
    ----------
    codebase_folder
        The SAS source root (its ``name`` labels the summary).
    output_dir
        Holds Stage 1–4 artifacts; receives the validation + lessons artifacts.
    expected_dir
        Folder the user drops reference CSV/Excel files into (filename stem =
        ``safe_filename(dataset_id)``, or an explicit ``expected_map.json``).
    outputs_dir
        Where the orchestrator persisted candidate outputs (unused directly — paths
        come from ``run_manifest.json`` — but kept for parity / fallback).
    config
        Resolved configuration providing the reconciliation tolerances.
    llm
        Optional LLM client; when given (and a key is configured), the lessons
        stage enriches the rule-based action points.

    Returns
    -------
    ValidationSummary
        Per-dataset reports + unmatched lists. Reports are written under
        ``output/validation/`` and consolidated into
        ``output/validation_report.{json,md}``; lessons are written by the feedback
        stage.
    """
    # Local import avoids a cycle (feedback imports nothing heavy, but keep it lazy).
    from sas2py.stages import feedback

    manifest = _load_manifest(output_dir)
    prog_paths = _load_program_paths(output_dir)
    expected_index = _index_expected(expected_dir)

    summary = ValidationSummary(
        codebase=codebase_folder.name,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    matched_expected: set[str] = set()
    for dataset_id, meta in sorted(manifest.items()):
        key = _safe_key(dataset_id)
        exp_path = expected_index.get(key)
        if exp_path is None:
            summary.unmatched_actual.append(dataset_id)
            continue
        matched_expected.add(key)
        report = validate_unit(dataset_id, meta, exp_path, prog_paths, config)
        summary.reports.append(report)

    for key, path in sorted(expected_index.items()):
        if key not in matched_expected:
            summary.unmatched_expected.append(path.name)

    write_reports(summary, output_dir)
    if telemetry is not None:
        telemetry.record.validation = _validation_snapshot(summary)

    # Feedback loop: derive lessons from ALL diffs (aesthetic + analytic) and write
    # the global + per-program guidance the next translate run consumes.
    lessons = feedback.derive_lessons(summary.reports)
    if llm is not None and lessons.items:
        if telemetry is not None:
            from sas2py.telemetry import PURPOSE_VALIDATE_ENRICH

            telemetry.set_purpose(PURPOSE_VALIDATE_ENRICH)
        try:
            feedback.enrich_with_llm(lessons, llm, config)
        except Exception as exc:  # noqa: BLE001 - enrichment is best-effort
            logger.warning("lessons LLM enrichment skipped: %s", exc)
    feedback.write_lessons(lessons, output_dir)

    return summary


def _validation_snapshot(summary: ValidationSummary) -> dict[str, object]:
    """Per-dataset pass/fail + diff counts for the telemetry record (cross-run view)."""
    datasets: dict[str, object] = {}
    for r in summary.reports:
        ds = str(r.metrics.get("dataset_id", "?"))
        datasets[ds] = {
            "passed": r.passed,
            "produced_by": r.metrics.get("produced_by"),
            "analytic_diffs": int(r.metrics.get("analytic_diffs", 0)),
            "aesthetic_diffs": int(r.metrics.get("aesthetic_diffs", 0)),
            "runtime_error": r.runtime_error,
        }
    return {
        "counts": summary.counts(),
        "datasets": datasets,
        "unmatched_actual": summary.unmatched_actual,
        "unmatched_expected": summary.unmatched_expected,
    }


def validate_all(
    datasets: list[tuple[str, dict[str, Any]]],
    expected_index: dict[str, Path],
    prog_paths: dict[str, dict[str, str]],
    config: Config,
) -> list[ValidationReport]:
    """Validate a set of (dataset_id, manifest-meta) pairs; collect their reports.

    A thin mapper over :func:`validate_unit` for callers that already hold the
    resolved indexes (e.g. the debugger re-validating a subset).
    """
    reports: list[ValidationReport] = []
    for dataset_id, meta in datasets:
        exp = expected_index.get(_safe_key(dataset_id))
        if exp is None:
            continue
        reports.append(validate_unit(dataset_id, meta, exp, prog_paths, config))
    return reports


def validate_unit(
    dataset_id: str,
    meta: dict[str, Any],
    expected_path: Path,
    prog_paths: dict[str, dict[str, str]],
    config: Config,
) -> ValidationReport:
    """Validate one dataset by reconciling its output with the reference.

    Loads the actual output (from the manifest path) and the reference file, then
    calls :func:`sas2py.reconcile.reconcile`. A load failure on either side yields a
    report with ``runtime_error`` set (distinct from a reconciliation failure).
    """
    producer = str(meta.get("produced_by", ""))
    paths = prog_paths.get(producer, {})
    unit = TranslationUnit(
        sas_file=paths.get("relative_path", ""),
        py_file=paths.get("py_relpath", ""),
        status=TranslationStatus.PENDING,
        source_sha="",
        node_ids=[producer] if producer else [],
    )
    dataset_ref = _dataset_ref(dataset_id)

    try:
        actual = _read_store_file(Path(str(meta["file"])))
        expected = _read_expected(expected_path)
    except Exception as exc:  # noqa: BLE001 - surface any load failure clearly
        unit.status = TranslationStatus.FAILED
        return ValidationReport(
            unit=unit, passed=False, dataset=dataset_ref,
            metrics={"dataset_id": dataset_id, "produced_by": producer},
            runtime_error=f"failed to load datasets: {exc}",
        )

    result = reconcile(actual, expected, config.tolerances)
    unit.status = TranslationStatus.VALIDATED if result.passed else TranslationStatus.FAILED
    metrics = dict(result.metrics)
    metrics.update({"dataset_id": dataset_id, "produced_by": producer,
                    "expected_file": expected_path.name})
    return ValidationReport(
        unit=unit, passed=result.passed, dataset=dataset_ref,
        metrics=metrics, diffs=result.diffs,
    )


# ---------------------------------------------------------------------------
# Artifact loading
# ---------------------------------------------------------------------------


def _load_manifest(output_dir: Path) -> dict[str, dict[str, Any]]:
    path = output_dir / "run_manifest.json"
    if not path.is_file():
        raise FileNotFoundError(
            f"{path} not found — run `sas2py run` (Stage 4) first to produce outputs."
        )
    return json.loads(path.read_text(encoding="utf-8"))


def _load_program_paths(output_dir: Path) -> dict[str, dict[str, str]]:
    """``program_id -> {relative_path, py_relpath}`` from the translation report."""
    path = output_dir / "translation_report.json"
    if not path.is_file():
        return {}
    doc = json.loads(path.read_text(encoding="utf-8"))
    return {
        f["program_id"]: {
            "relative_path": f.get("relative_path", ""),
            "py_relpath": f.get("py_relpath", ""),
        }
        for f in doc.get("files", [])
    }


def _index_expected(expected_dir: Path) -> dict[str, Path]:
    """Map a normalized key → reference file path.

    An explicit ``expected_map.json`` (``dataset_id -> filename``) takes precedence;
    otherwise files are matched by their stem against ``safe_filename(dataset_id)``.
    """
    index: dict[str, Path] = {}
    if not expected_dir.is_dir():
        logger.warning("expected dir does not exist: %s", expected_dir)
        return index

    map_path = expected_dir / "expected_map.json"
    if map_path.is_file():
        mapping = json.loads(map_path.read_text(encoding="utf-8"))
        for dataset_id, filename in mapping.items():
            candidate = expected_dir / filename
            if candidate.is_file():
                index[_safe_key(dataset_id)] = candidate
            else:
                logger.warning("expected_map.json points at missing file: %s", candidate)

    for path in sorted(expected_dir.iterdir()):
        if path.suffix.lower() not in _EXPECTED_EXTS or not path.is_file():
            continue
        key = _safe_key(path.stem)
        index.setdefault(key, path)
    return index


def _read_expected(path: Path) -> "pd.DataFrame":
    """Read a reference CSV/TSV or Excel file into a DataFrame."""
    import pandas as pd

    ext = path.suffix.lower()
    if ext in {".csv", ".txt"}:
        return pd.read_csv(path)
    if ext == ".tsv":
        return pd.read_csv(path, sep="\t")
    if ext in {".xlsx", ".xls", ".xlsm"}:
        return pd.read_excel(path)  # requires openpyxl (engine-side dep, allowed here)
    raise ValueError(f"unsupported expected-file type: {path.name}")


def _read_store_file(path: Path) -> "pd.DataFrame":
    """Read a persisted candidate output (parquet or pickle)."""
    import pandas as pd

    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    return pd.read_pickle(path)


def _safe_key(text: str) -> str:
    """Normalized matching key (mirror of ``datastore.safe_filename``, lowercased)."""
    from sas2py.datastore import safe_filename

    return safe_filename(text).lower()


def _dataset_ref(dataset_id: str) -> DatasetRef:
    if dataset_id.startswith("file:"):
        return DatasetRef(libname="file", name=dataset_id[len("file:"):])
    if "." in dataset_id:
        lib, name = dataset_id.split(".", 1)
        return DatasetRef(libname=lib, name=name)
    return DatasetRef(libname="work", name=dataset_id)


# ---------------------------------------------------------------------------
# Reports
# ---------------------------------------------------------------------------


def write_reports(summary: ValidationSummary, output_dir: Path) -> tuple[Path, Path]:
    """Persist per-dataset reports + the consolidated ``validation_report.{json,md}``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    val_dir = output_dir / "validation"
    val_dir.mkdir(parents=True, exist_ok=True)

    for report in summary.reports:
        ds_id = str(report.metrics.get("dataset_id", "dataset"))
        (val_dir / f"{_safe_key(ds_id)}.json").write_text(
            json.dumps(_report_dict(report), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    doc = {
        "codebase": summary.codebase,
        "generated_at": summary.generated_at,
        "summary": summary.counts(),
        "unmatched_actual": summary.unmatched_actual,
        "unmatched_expected": summary.unmatched_expected,
        "reports": [_report_dict(r) for r in summary.reports],
    }
    json_path = output_dir / "validation_report.json"
    md_path = output_dir / "validation_report.md"
    json_path.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(_render_md(summary), encoding="utf-8")
    return json_path, md_path


def _report_dict(report: ValidationReport) -> dict[str, Any]:
    return {
        "dataset_id": report.metrics.get("dataset_id"),
        "produced_by": report.metrics.get("produced_by"),
        "passed": report.passed,
        "runtime_error": report.runtime_error,
        "dataset": (
            {"libname": report.dataset.libname, "name": report.dataset.name}
            if report.dataset else None
        ),
        "metrics": report.metrics,
        "diffs": [
            {
                "kind": d.kind.value,
                "severity": d.severity,
                "column": d.column,
                "detail": d.detail,
                "examples": d.examples,
            }
            for d in report.diffs
        ],
    }


def _render_md(summary: ValidationSummary) -> str:
    counts = summary.counts()
    lines = [f"# Validation report — `{summary.codebase}`", ""]
    head = " · ".join(f"{k}: {v}" for k, v in counts.items())
    lines.append(f"_Generated {summary.generated_at} · {head}_")
    lines.append("")
    lines.append("| result | dataset | produced by | aesthetic | analytic | note |")
    lines.append("|---|---|---|---|---|---|")
    for r in summary.reports:
        ds = r.metrics.get("dataset_id", "?")
        prod = r.metrics.get("produced_by", "?")
        aesthetic = r.metrics.get("aesthetic_diffs", 0)
        analytic = r.metrics.get("analytic_diffs", 0)
        if r.runtime_error is not None:
            result, note = "error", r.runtime_error[:80]
        elif r.passed:
            result = "pass"
            note = "exact" if not r.diffs else "aesthetic only"
        else:
            result, note = "FAIL", _top_diff(r)
        lines.append(
            f"| {result} | `{ds}` | `{prod}` | {aesthetic} | {analytic} | {note} |"
        )
    lines.append("")

    failed = [r for r in summary.reports if not r.passed and r.runtime_error is None]
    if failed:
        lines.append("## Analytic failures (detail)")
        lines.append("")
        for r in failed:
            lines.append(f"### `{r.metrics.get('dataset_id')}`")
            for d in r.diffs:
                if d.severity != SEVERITY_ANALYTIC:
                    continue
                col = f" `{d.column}`" if d.column else ""
                lines.append(f"- **{d.kind.value}**{col} — {json.dumps(d.detail, default=str)}")
                for ex in d.examples[:3]:
                    lines.append(f"  - e.g. {json.dumps(ex, default=str)}")
            lines.append("")

    if summary.unmatched_actual:
        lines.append("## Produced outputs with no reference file")
        lines.append("")
        for ds in summary.unmatched_actual:
            lines.append(f"- `{ds}`")
        lines.append("")
    if summary.unmatched_expected:
        lines.append("## Reference files with no produced output")
        lines.append("")
        for name in summary.unmatched_expected:
            lines.append(f"- `{name}`")
        lines.append("")

    lines.append(
        "_Aesthetic diffs (row/column order, dtype representation) pass but are "
        "recorded and fed to `lessons_learned.md`. Analytic diffs fail. "
        "Comparison is order-insensitive and tolerance-aware (CLAUDE.md §2)._"
    )
    return "\n".join(lines) + "\n"


def _top_diff(report: ValidationReport) -> str:
    for d in report.diffs:
        if d.severity == SEVERITY_ANALYTIC:
            col = f" {d.column}" if d.column else ""
            return f"{d.kind.value}{col}"
    return "—"
