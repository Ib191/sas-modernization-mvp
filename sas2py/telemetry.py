"""Run telemetry — timing + token/cost capture across the pipeline (local JSON).

The six stages historically ran as independent CLI commands with no shared identity,
no timing (beyond the orchestrator's per-program ``duration_s``), and no token
capture — even though every :class:`~sas2py.llm.client.LLMResponse` already carries
``input_tokens``/``output_tokens``. This module adds a lightweight, **local**
telemetry layer that records, for one *run*:

    run  →  stage  →  step (program)  →  LLM call (purpose)

with wall-clock durations and token/cost rollups, persisted as
``workspace/runs/<run_id>/run.json``. No cloud, no extra services.

Capture model
-------------
- :class:`Telemetry` owns the :class:`RunRecord` and exposes :meth:`Telemetry.stage`
  / :meth:`Telemetry.step` context managers that time and status their block, and
  :meth:`Telemetry.record_llm_call` that attaches a call to the active step/stage and
  prices it via :class:`~sas2py.config.Pricing`.
- :class:`RecordingClient` wraps any :class:`~sas2py.llm.client.CompletionClient`
  (the real Azure client or a test fake) and is the **only** token-capture hook —
  ``llm/client.py`` is untouched. Stages tag the active *purpose*
  (``translate`` / ``debug`` / ``validate_enrich``) via :meth:`Telemetry.set_purpose`.

The record is flushed after every stage, so a crash still leaves partial telemetry.
"""

from __future__ import annotations

import json
import logging
import os
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from typing import TYPE_CHECKING, Iterator

if TYPE_CHECKING:  # pragma: no cover - typing only
    from sas2py.config import Pricing
    from sas2py.llm.client import CompletionClient, LLMResponse

logger = logging.getLogger(__name__)

# Run lifecycle status.
RUN_COMPLETE = "complete"
RUN_PARTIAL = "partial"
RUN_FAILED = "failed"
RUN_RUNNING = "running"

# Block status (stages / steps).
ST_OK = "ok"
ST_FAILED = "failed"
ST_SKIPPED = "skipped"
ST_RUNNING = "running"

# Canonical LLM-call purposes (for token attribution).
PURPOSE_TRANSLATE = "translate"
PURPOSE_DEBUG = "debug"
PURPOSE_VALIDATE_ENRICH = "validate_enrich"
PURPOSE_OTHER = "other"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------------------
# Records (serialize verbatim to run.json; rollups are injected by to_dict)
# ---------------------------------------------------------------------------


@dataclass
class CallRecord:
    """One LLM completion call (token usage + latency + cost)."""

    purpose: str
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int
    duration_s: float
    cost: float


@dataclass
class StepRecord:
    """One program (per-file) within a stage."""

    name: str
    status: str = ST_RUNNING
    duration_s: float = 0.0
    calls: list[CallRecord] = field(default_factory=list)


@dataclass
class StageRecord:
    """One pipeline stage (inventory / graph / translate / run / validate)."""

    name: str
    status: str = ST_RUNNING
    started_at: str = ""
    ended_at: str | None = None
    duration_s: float = 0.0
    steps: list[StepRecord] = field(default_factory=list)
    calls: list[CallRecord] = field(default_factory=list)  # stage-level (no program)
    error: str | None = None


@dataclass
class RunRecord:
    """The full telemetry record for one pipeline run."""

    run_id: str
    codebase: str
    codebase_path: str
    expected_dir: str
    run_dir: str
    started_at: str
    status: str = RUN_RUNNING
    ended_at: str | None = None
    stages: list[StageRecord] = field(default_factory=list)
    # Per-dataset validation snapshot (set by the validator/pipeline) for the
    # cross-run feedback-effectiveness view; shape: {dataset_id: {...}}.
    validation: dict[str, object] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Token/cost rollups
# ---------------------------------------------------------------------------


def _sum_calls(calls: list[CallRecord]) -> dict[str, float]:
    return {
        "input_tokens": sum(c.input_tokens or 0 for c in calls),
        "output_tokens": sum(c.output_tokens or 0 for c in calls),
        "total_tokens": sum(c.total_tokens for c in calls),
        "cost": round(sum(c.cost for c in calls), 6),
        "calls": len(calls),
    }


def _step_calls(step: StepRecord) -> list[CallRecord]:
    return step.calls


def _stage_calls(stage: StageRecord) -> list[CallRecord]:
    out = list(stage.calls)
    for st in stage.steps:
        out.extend(st.calls)
    return out


def _run_calls(record: RunRecord) -> list[CallRecord]:
    out: list[CallRecord] = []
    for sg in record.stages:
        out.extend(_stage_calls(sg))
    return out


def purpose_breakdown(record: RunRecord) -> dict[str, dict[str, float]]:
    """Token/cost rollup grouped by call purpose across the whole run."""
    buckets: dict[str, list[CallRecord]] = {}
    for c in _run_calls(record):
        buckets.setdefault(c.purpose, []).append(c)
    return {p: _sum_calls(cs) for p, cs in buckets.items()}


# ---------------------------------------------------------------------------
# Serialization (UI-ready: durations + token/cost rollups embedded)
# ---------------------------------------------------------------------------


def record_from_dict(doc: dict[str, object]) -> RunRecord:
    """Rebuild a :class:`RunRecord` from a ``run.json`` dict (drops computed keys)."""

    def _calls(items: object) -> list[CallRecord]:
        return [CallRecord(**c) for c in items] if isinstance(items, list) else []

    stages: list[StageRecord] = []
    for sg in doc.get("stages", []) if isinstance(doc.get("stages"), list) else []:
        steps = [
            StepRecord(
                name=str(s.get("name", "")),
                status=str(s.get("status", ST_RUNNING)),
                duration_s=float(s.get("duration_s", 0.0)),
                calls=_calls(s.get("calls")),
            )
            for s in sg.get("steps", [])
        ]
        stages.append(
            StageRecord(
                name=str(sg.get("name", "")),
                status=str(sg.get("status", ST_RUNNING)),
                started_at=str(sg.get("started_at", "")),
                ended_at=sg.get("ended_at"),
                duration_s=float(sg.get("duration_s", 0.0)),
                steps=steps,
                calls=_calls(sg.get("calls")),
                error=sg.get("error"),
            )
        )
    return RunRecord(
        run_id=str(doc.get("run_id", "")),
        codebase=str(doc.get("codebase", "")),
        codebase_path=str(doc.get("codebase_path", "")),
        expected_dir=str(doc.get("expected_dir", "")),
        run_dir=str(doc.get("run_dir", "")),
        started_at=str(doc.get("started_at", "")),
        status=str(doc.get("status", RUN_RUNNING)),
        ended_at=doc.get("ended_at"),
        stages=stages,
        validation=doc.get("validation", {}) if isinstance(doc.get("validation"), dict) else {},
        notes=list(doc.get("notes", [])) if isinstance(doc.get("notes"), list) else [],
    )


def record_to_dict(record: RunRecord) -> dict[str, object]:
    """Serialize a :class:`RunRecord` with rollups embedded for the UI."""
    doc = asdict(record)
    stage_docs = doc["stages"]
    for sg_doc, sg in zip(stage_docs, record.stages):
        for step_doc, step in zip(sg_doc["steps"], sg.steps):
            step_doc["tokens"] = _sum_calls(_step_calls(step))
        sg_doc["tokens"] = _sum_calls(_stage_calls(sg))
    doc["totals"] = {
        "duration_s": round(sum(sg.duration_s for sg in record.stages), 3),
        **_sum_calls(_run_calls(record)),
    }
    doc["purpose_breakdown"] = purpose_breakdown(record)
    return doc


# ---------------------------------------------------------------------------
# The recorder
# ---------------------------------------------------------------------------


class Telemetry:
    """Records timing + token/cost for one run and persists it to ``run.json``.

    Parameters
    ----------
    record
        The run record being populated.
    run_dir
        ``workspace/runs/<run_id>/`` — where ``run.json`` is written.
    pricing
        Token pricing used to cost each call.
    """

    def __init__(self, record: RunRecord, run_dir: Path, pricing: "Pricing") -> None:
        self.record = record
        self.run_dir = Path(run_dir)
        self.pricing = pricing
        self.current_purpose: str = PURPOSE_OTHER
        self._active_stage: StageRecord | None = None
        self._active_step: StepRecord | None = None

    # -- factory + store ----------------------------------------------------

    @classmethod
    def start(
        cls,
        runs_root: Path,
        *,
        codebase: str,
        codebase_path: Path,
        expected_dir: Path,
        pricing: "Pricing",
        run_id: str | None = None,
    ) -> "Telemetry":
        """Create a new run directory + record and return a recorder for it."""
        rid = run_id or new_run_id()
        run_dir = Path(runs_root) / rid
        run_dir.mkdir(parents=True, exist_ok=True)
        record = RunRecord(
            run_id=rid,
            codebase=codebase,
            codebase_path=str(codebase_path),
            expected_dir=str(expected_dir),
            run_dir=str(run_dir),
            started_at=_now(),
        )
        tel = cls(record, run_dir, pricing)
        tel.flush()
        return tel

    @classmethod
    def open(cls, runs_root: Path, run_id: str, pricing: "Pricing") -> "Telemetry":
        """Open an existing run for appending (e.g. a manual ``--run-id`` stage).

        Loads ``run.json`` if present; otherwise creates a minimal record so a
        stand-alone stage can still record into ``runs_root/<run_id>/``.
        """
        run_dir = Path(runs_root) / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        doc = load_run(run_dir)
        if doc is not None:
            return cls(record_from_dict(doc), run_dir, pricing)
        record = RunRecord(
            run_id=run_id, codebase="", codebase_path="", expected_dir="",
            run_dir=str(run_dir), started_at=_now(),
        )
        return cls(record, run_dir, pricing)

    def flush(self) -> Path:
        """Write ``run.json`` atomically (rollups embedded)."""
        path = self.run_dir / "run.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(record_to_dict(self.record), indent=2, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, path)
        return path

    def finish(self, status: str) -> None:
        """Mark the run done with a final status and flush."""
        self.record.status = status
        self.record.ended_at = _now()
        self.flush()

    # -- context managers ---------------------------------------------------

    @contextmanager
    def stage(self, name: str) -> Iterator[StageRecord]:
        """Time + status a stage; the caller may override ``status`` on the record."""
        sr = StageRecord(name=name, status=ST_RUNNING, started_at=_now())
        self.record.stages.append(sr)
        prev, self._active_stage = self._active_stage, sr
        t0 = perf_counter()
        try:
            yield sr
            if sr.status == ST_RUNNING:
                sr.status = ST_OK
        except Exception as exc:  # noqa: BLE001 - record then re-raise
            sr.status = ST_FAILED
            sr.error = str(exc)[:2000]
            raise
        finally:
            sr.duration_s = round(perf_counter() - t0, 3)
            sr.ended_at = _now()
            self._active_stage = prev
            self.flush()

    @contextmanager
    def step(self, name: str) -> Iterator[StepRecord]:
        """Time + status one program (per-file) step within the active stage."""
        st = StepRecord(name=name, status=ST_RUNNING)
        if self._active_stage is not None:
            self._active_stage.steps.append(st)
        prev, self._active_step = self._active_step, st
        t0 = perf_counter()
        try:
            yield st
            if st.status == ST_RUNNING:
                st.status = ST_OK
        except Exception:
            st.status = ST_FAILED
            raise
        finally:
            st.duration_s = round(perf_counter() - t0, 3)
            self._active_step = prev

    # -- token capture ------------------------------------------------------

    def set_purpose(self, purpose: str) -> None:
        """Set the purpose tag applied to subsequent LLM calls."""
        self.current_purpose = purpose

    def record_llm_call(
        self, purpose: str, response: "LLMResponse", duration_s: float
    ) -> None:
        """Attach a priced :class:`CallRecord` to the active step (else stage)."""
        in_tok = response.input_tokens
        out_tok = response.output_tokens
        call = CallRecord(
            purpose=purpose,
            model=response.model,
            input_tokens=in_tok,
            output_tokens=out_tok,
            total_tokens=(in_tok or 0) + (out_tok or 0),
            duration_s=round(duration_s, 3),
            cost=self.pricing.cost(response.model, in_tok, out_tok),
        )
        if self._active_step is not None:
            self._active_step.calls.append(call)
        elif self._active_stage is not None:
            self._active_stage.calls.append(call)
        else:  # no active context — keep it rather than drop it
            self.record.notes.append(f"orphan_call:{purpose}:{call.total_tokens}")


# ---------------------------------------------------------------------------
# Recording client (the only token-capture hook)
# ---------------------------------------------------------------------------


class RecordingClient:
    """Wrap a :class:`CompletionClient`, recording each call into a :class:`Telemetry`.

    Implements the same ``complete`` surface, so it is a drop-in for the translator
    and validator. The call's *purpose* is read from the telemetry recorder at call
    time (set by the active stage via :meth:`Telemetry.set_purpose`).
    """

    def __init__(self, inner: "CompletionClient", telemetry: Telemetry) -> None:
        self._inner = inner
        self._telemetry = telemetry

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> "LLMResponse":
        t0 = perf_counter()
        resp = self._inner.complete(
            prompt, system=system, max_tokens=max_tokens, temperature=temperature
        )
        self._telemetry.record_llm_call(
            self._telemetry.current_purpose, resp, perf_counter() - t0
        )
        return resp


# ---------------------------------------------------------------------------
# Store helpers (read side, used by the CLI + Streamlit UI)
# ---------------------------------------------------------------------------


def new_run_id() -> str:
    """A sortable, unique run id: ``YYYYMMDDThhmmssZ-<6hex>``."""
    import secrets

    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def default_runs_root(repo_root: Path) -> Path:
    """The canonical telemetry store location (gitignored ``workspace/runs``)."""
    return repo_root / "workspace" / "runs"


def load_run(run_dir: Path) -> dict[str, object] | None:
    """Load one run's ``run.json`` (already rollup-enriched) as a dict."""
    path = Path(run_dir) / "run.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:  # pragma: no cover - defensive
        logger.warning("could not read %s: %s", path, exc)
        return None


def list_runs(runs_root: Path) -> list[dict[str, object]]:
    """All runs under ``runs_root``, newest first (scans ``*/run.json``)."""
    root = Path(runs_root)
    if not root.is_dir():
        return []
    runs: list[dict[str, object]] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        doc = load_run(child)
        if doc is not None:
            runs.append(doc)
    # started_at primary (wall-clock), run_id as a deterministic tiebreaker (it
    # embeds the timestamp + a unique suffix, so same-second runs still order).
    runs.sort(key=lambda d: (str(d.get("started_at", "")), str(d.get("run_id", ""))), reverse=True)
    return runs
