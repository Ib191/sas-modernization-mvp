"""Feedback loop — turn reconciliation diffs into lessons that steer the next run.

After Stage 5 (Validator) reconciles each candidate output against the SAS ground
truth, this module converts **every** difference — analytic *and* aesthetic — into a
concrete, SAS-aware **action point** and writes it back as:

- ``output/lessons_learned.md`` — the **global**, cross-cutting guidance (deduped
  action themes across all programs), appended to the translator's system idiom
  guide on the next run;
- ``output/lessons/<program>.md`` — **per-program** action points, appended to that
  program's context slice on the next run;
- ``output/lessons.json`` — the machine-readable form the translator consumes.

The generator is **rule-based and deterministic** (offline-testable, no LLM cost):
each diff kind maps to a §5-aware action point. When an LLM client is supplied,
:func:`enrich_with_llm` may sharpen the wording as a best-effort extra — it never
changes the deterministic backbone.

Because aesthetic diffs (row/column order, dtype representation) also produce
lessons, repeated runs converge toward an *exact* match — cosmetics included — not
merely an analytically-equivalent one (the user's stated goal).
"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING

from sas2py.models import SEVERITY_AESTHETIC, DiffKind, ReconciliationDiff, ValidationReport

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sas2py.config import Config
    from sas2py.llm.client import CompletionClient

logger = logging.getLogger(__name__)


@dataclass
class LessonItem:
    """One actionable lesson derived from a single reconciliation diff."""

    program_id: str
    dataset_id: str
    kind: str
    severity: str
    action: str
    column: str | None = None


@dataclass
class Lessons:
    """The full set of lessons from a validation pass (a feedback artifact)."""

    generated_at: str = ""
    items: list[LessonItem] = field(default_factory=list)
    # Optional LLM-sharpened global prose (best-effort; appended when present).
    llm_global: str | None = None

    def by_program(self) -> dict[str, list[LessonItem]]:
        out: dict[str, list[LessonItem]] = defaultdict(list)
        for it in self.items:
            out[it.program_id].append(it)
        return dict(out)


# ---------------------------------------------------------------------------
# Rule-based derivation (CLAUDE.md §5 — the diff kind points at the likely cause)
# ---------------------------------------------------------------------------


def derive_lessons(reports: list[ValidationReport]) -> Lessons:
    """Map every diff in every report to a concrete, SAS-aware action point."""
    lessons = Lessons(
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    for report in reports:
        program = str(report.metrics.get("produced_by") or "")
        dataset = str(report.metrics.get("dataset_id") or "")
        if report.runtime_error is not None:
            lessons.items.append(
                LessonItem(
                    program_id=program, dataset_id=dataset,
                    kind="LOAD_ERROR", severity="analytic",
                    action=(
                        f"Output `{dataset}` could not be loaded/compared "
                        f"({report.runtime_error}); ensure the program writes this "
                        "dataset via datastore.save with the exact dataset id."
                    ),
                )
            )
            continue
        for diff in report.diffs:
            lessons.items.append(
                LessonItem(
                    program_id=program, dataset_id=dataset,
                    kind=diff.kind.value, severity=diff.severity,
                    action=_action_for(diff, dataset), column=diff.column,
                )
            )
    return lessons


def _action_for(diff: ReconciliationDiff, dataset: str) -> str:
    """The §5-aware action point for one diff (the deterministic backbone)."""
    kind = diff.kind
    col = diff.column
    detail = diff.detail

    if kind is DiffKind.ROW_ORDER:
        return (
            f"`{dataset}`: rows match but their ORDER differs. Add a final "
            "`sort_values(...)` reproducing the SAS BY / PROC SORT order so the "
            "output row order matches the reference exactly."
        )
    if kind is DiffKind.COLUMN_ORDER:
        order = detail.get("expected_order")
        return (
            f"`{dataset}`: column VALUES match but their ORDER differs. Reorder the "
            f"output columns to {order} before saving."
        )
    if kind is DiffKind.DTYPE:
        if diff.severity == SEVERITY_AESTHETIC:
            return (
                f"`{dataset}`.`{col}`: values match but the dtype representation "
                f"differs (actual {detail.get('actual_dtype')} vs expected "
                f"{detail.get('expected_dtype')}). Cast `{col}` to match the "
                "reference dtype before saving."
            )
        return (
            f"`{dataset}`.`{col}`: incompatible type — actual SAS family "
            f"{detail.get('actual_sas')} vs expected {detail.get('expected_sas')}. "
            "Produce the column with the correct SAS NUM/CHAR/date semantics "
            "(check the source step's output type)."
        )
    if kind is DiffKind.COLUMN_SET:
        missing = detail.get("missing_in_actual") or []
        extra = detail.get("extra_in_actual") or []
        bits = []
        if missing:
            bits.append(f"add missing column(s) {missing}")
        if extra:
            bits.append(f"drop extra column(s) {extra}")
        return f"`{dataset}`: column set differs — " + "; ".join(bits) + "."
    if kind is DiffKind.ROW_COUNT:
        return (
            f"`{dataset}`: row count differs (actual {detail.get('actual')} vs "
            f"expected {detail.get('expected')}). In a DATA step check for a dropped "
            "BY-group, wrong FIRST./LAST. handling, a stray WHERE/IF filter, or "
            "missing implicit OUTPUT."
        )
    if kind is DiffKind.MISSING_ROWS:
        return (
            f"`{dataset}`: {detail.get('count')} expected row(s) are missing from "
            "the output — verify no filter/join is dropping them (SAS missing "
            "values sort smallest; a NULL-aware join may differ)."
        )
    if kind is DiffKind.EXTRA_ROWS:
        return (
            f"`{dataset}`: {detail.get('count')} extra row(s) not in the reference — "
            "check for a missing NODUPKEY/dedup, an over-broad join, or duplicated "
            "output."
        )
    if kind is DiffKind.VALUE:
        family = detail.get("sas_family")
        if family == "DATETIME":
            return (
                f"`{dataset}`.`{col}`: date/datetime VALUES differ — verify the SAS "
                "1960-01-01 epoch conversion (days for dates, seconds for "
                "datetimes); never assume the 1970 Unix epoch."
            )
        if family == "CHAR":
            return (
                f"`{dataset}`.`{col}`: text VALUES differ — check fixed-width "
                "trailing-blank padding, case, and any FORMAT/PUT applied in SAS."
            )
        return (
            f"`{dataset}`.`{col}`: numeric VALUES differ beyond tolerance "
            f"({detail.get('mismatches')} cell(s)). Check SAS ROUND "
            "(half-away-from-zero, not banker's rounding), arithmetic on missing "
            "values, and any intermediate formatting."
        )
    return f"`{dataset}`: {kind.value} difference on `{col}` — {detail}."


# ---------------------------------------------------------------------------
# Optional LLM enrichment (best-effort; never changes the deterministic backbone)
# ---------------------------------------------------------------------------


def enrich_with_llm(lessons: Lessons, llm: "CompletionClient", config: "Config") -> None:
    """Sharpen the GLOBAL lessons prose with a single LLM pass (best-effort)."""
    backbone = _render_global_body(lessons)
    prompt = (
        "Below are rule-based lessons learned from reconciling generated pandas "
        "output against reference SAS output. Rewrite them as a tight, deduplicated "
        "checklist of imperative action points a SAS-to-pandas translator should "
        "apply on the NEXT run to reach an exact match. Keep every concrete detail; "
        "do not invent new ones. Return Markdown bullet points only.\n\n"
        f"{backbone}"
    )
    resp = llm.complete(
        prompt,
        system="You refine SAS-to-Python reconciliation lessons into action points.",
        max_tokens=config.llm.max_tokens,
        temperature=config.llm.temperature,
    )
    text = (resp.text or "").strip()
    if text:
        lessons.llm_global = text


# ---------------------------------------------------------------------------
# Writers (markdown for humans + JSON for the translator)
# ---------------------------------------------------------------------------


def write_lessons(lessons: Lessons, output_dir: Path) -> dict[str, Path]:
    """Write ``lessons_learned.md`` (global), ``lessons/<program>.md`` + JSON."""
    output_dir.mkdir(parents=True, exist_ok=True)
    lessons_dir = output_dir / "lessons"
    lessons_dir.mkdir(parents=True, exist_ok=True)

    global_text = _render_global_md(lessons)
    (output_dir / "lessons_learned.md").write_text(global_text, encoding="utf-8")

    by_program = lessons.by_program()
    program_texts: dict[str, str] = {}
    for program_id, items in by_program.items():
        body = _render_program_md(program_id, items)
        program_texts[program_id] = body
        (lessons_dir / f"{_safe(program_id)}.md").write_text(body, encoding="utf-8")

    payload = {
        "generated_at": lessons.generated_at,
        "global": _render_global_body(lessons),
        "programs": {pid: _render_program_body(items)
                     for pid, items in by_program.items()},
    }
    json_path = output_dir / "lessons.json"
    json_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "global_md": output_dir / "lessons_learned.md",
        "json": json_path,
        "lessons_dir": lessons_dir,
    }


def _render_global_body(lessons: Lessons) -> str:
    """Deduplicated, cross-cutting action lines (the reusable body text)."""
    if not lessons.items:
        return "No reconciliation differences — outputs matched the reference."
    counts: Counter[str] = Counter(it.action for it in lessons.items)
    lines: list[str] = []
    for action, n in counts.most_common():
        suffix = f"  _(seen in {n} datasets)_" if n > 1 else ""
        lines.append(f"- {action}{suffix}")
    return "\n".join(lines)


def _render_global_md(lessons: Lessons) -> str:
    aesthetic = sum(1 for it in lessons.items if it.severity == SEVERITY_AESTHETIC)
    analytic = len(lessons.items) - aesthetic
    parts = [
        "# Lessons learned (feedback for the next translation run)",
        "",
        f"_Generated {lessons.generated_at} · {analytic} analytic · "
        f"{aesthetic} aesthetic action points._",
        "",
        "Apply these on the next `translate` run to converge the generated output "
        "toward the reference SAS output (analytic = correctness; aesthetic = exact "
        "presentation match).",
        "",
        "## Cross-cutting action points",
        "",
        _render_global_body(lessons),
        "",
    ]
    if lessons.llm_global:
        parts += ["## Refined checklist", "", lessons.llm_global, ""]
    return "\n".join(parts) + "\n"


def _render_program_body(items: list[LessonItem]) -> str:
    if not items:
        return ""
    lines: list[str] = []
    for it in _dedup(items):
        tag = "aesthetic" if it.severity == SEVERITY_AESTHETIC else "analytic"
        lines.append(f"- [{tag}] {it.action}")
    return "\n".join(lines)


def _render_program_md(program_id: str, items: list[LessonItem]) -> str:
    return (
        f"# Lessons for `{program_id}`\n\n"
        "Apply on the next translation of this program:\n\n"
        + _render_program_body(items)
        + "\n"
    )


def _dedup(items: list[LessonItem]) -> list[LessonItem]:
    seen: set[str] = set()
    out: list[LessonItem] = []
    for it in items:
        if it.action in seen:
            continue
        seen.add(it.action)
        out.append(it)
    return out


def _safe(program_id: str) -> str:
    out = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in program_id)
    return out.strip("_") or "program"
