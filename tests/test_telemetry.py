"""Offline tests for the telemetry layer (sas2py.telemetry) — no LLM, no Azure.

Covers: RecordingClient token/cost capture per purpose, nested stage/step timing,
run.json round-trip via record_from_dict, and the store listing helpers.
"""

from __future__ import annotations

from pathlib import Path

from sas2py.config import ModelPrice, Pricing
from sas2py.llm.client import LLMResponse
from sas2py.telemetry import (
    PURPOSE_DEBUG,
    PURPOSE_TRANSLATE,
    RUN_COMPLETE,
    RecordingClient,
    Telemetry,
    list_runs,
    load_run,
    record_from_dict,
    record_to_dict,
)


class _FakeLLM:
    def __init__(self, model: str = "m1", inp: int = 100, out: int = 40) -> None:
        self.model, self.inp, self.out = model, inp, out

    def complete(self, prompt, *, system=None, max_tokens=None, temperature=None):
        return LLMResponse(text="x", model=self.model, input_tokens=self.inp, output_tokens=self.out)


def _pricing() -> Pricing:
    return Pricing(models={"m1": ModelPrice(input_per_1k=1.0, output_per_1k=2.0)})


def _telemetry(tmp_path: Path) -> Telemetry:
    return Telemetry.start(
        tmp_path / "runs", codebase="cb", codebase_path=Path("cb"),
        expected_dir=Path("exp"), pricing=_pricing(),
    )


def test_recording_client_captures_tokens_and_cost(tmp_path: Path):
    tel = _telemetry(tmp_path)
    rc = RecordingClient(_FakeLLM(), tel)
    with tel.stage("translate"):
        with tel.step("PROGRAM:a"):
            tel.set_purpose(PURPOSE_TRANSLATE)
            rc.complete("p")
            tel.set_purpose(PURPOSE_DEBUG)
            rc.complete("p")
    tel.finish(RUN_COMPLETE)

    doc = record_to_dict(tel.record)
    # 2 calls, each 100/1000*1 + 40/1000*2 = 0.18 → 0.36 total
    assert doc["totals"]["total_tokens"] == 280
    assert abs(float(doc["totals"]["cost"]) - 0.36) < 1e-9
    assert doc["totals"]["calls"] == 2
    pb = doc["purpose_breakdown"]
    assert pb[PURPOSE_TRANSLATE]["calls"] == 1 and pb[PURPOSE_DEBUG]["calls"] == 1


def test_stage_step_nesting_and_rollups(tmp_path: Path):
    tel = _telemetry(tmp_path)
    rc = RecordingClient(_FakeLLM(), tel)
    with tel.stage("translate"):
        with tel.step("PROGRAM:a"):
            tel.set_purpose(PURPOSE_TRANSLATE)
            rc.complete("p")
        with tel.step("PROGRAM:b"):
            tel.set_purpose(PURPOSE_TRANSLATE)
            rc.complete("p")
    with tel.stage("validate"):
        tel.set_purpose("validate_enrich")
        rc.complete("p")  # stage-level call (no active step)
    tel.finish(RUN_COMPLETE)

    doc = record_to_dict(tel.record)
    translate = next(s for s in doc["stages"] if s["name"] == "translate")
    assert translate["tokens"]["total_tokens"] == 280  # two steps × 140
    assert translate["steps"][0]["tokens"]["total_tokens"] == 140
    validate = next(s for s in doc["stages"] if s["name"] == "validate")
    assert validate["tokens"]["calls"] == 1  # stage-level call counted


def test_run_json_round_trips(tmp_path: Path):
    tel = _telemetry(tmp_path)
    rc = RecordingClient(_FakeLLM(), tel)
    with tel.stage("translate"):
        with tel.step("PROGRAM:a"):
            tel.set_purpose(PURPOSE_TRANSLATE)
            rc.complete("p")
    tel.finish(RUN_COMPLETE)

    doc = load_run(tel.run_dir)
    assert doc is not None and doc["status"] == RUN_COMPLETE
    rebuilt = record_from_dict(doc)
    assert rebuilt.run_id == tel.record.run_id
    assert rebuilt.stages[0].steps[0].calls[0].total_tokens == 140
    # re-serializing the rebuilt record reproduces the same rollups
    assert record_to_dict(rebuilt)["totals"]["total_tokens"] == 140


def test_list_runs_orders_newest_first(tmp_path: Path):
    runs_root = tmp_path / "runs"
    a = Telemetry.start(runs_root, codebase="cb", codebase_path=Path("cb"),
                        expected_dir=Path("e"), pricing=_pricing(), run_id="20200101T000000Z-aaaaaa")
    a.finish(RUN_COMPLETE)
    b = Telemetry.start(runs_root, codebase="cb", codebase_path=Path("cb"),
                        expected_dir=Path("e"), pricing=_pricing(), run_id="20210101T000000Z-bbbbbb")
    b.finish(RUN_COMPLETE)
    runs = list_runs(runs_root)
    assert [r["run_id"] for r in runs] == [
        "20210101T000000Z-bbbbbb", "20200101T000000Z-aaaaaa",
    ]


def test_open_existing_run_appends(tmp_path: Path):
    tel = _telemetry(tmp_path)
    with tel.stage("inventory"):
        pass
    tel.flush()

    reopened = Telemetry.open(tmp_path / "runs", tel.record.run_id, _pricing())
    with reopened.stage("graph"):
        pass
    reopened.finish(RUN_COMPLETE)

    doc = load_run(reopened.run_dir)
    assert [s["name"] for s in doc["stages"]] == ["inventory", "graph"]


def test_cost_zero_when_unpriced(tmp_path: Path):
    tel = Telemetry.start(tmp_path / "runs", codebase="cb", codebase_path=Path("cb"),
                          expected_dir=Path("e"), pricing=Pricing())  # no prices
    rc = RecordingClient(_FakeLLM(), tel)
    with tel.stage("translate"):
        tel.set_purpose(PURPOSE_TRANSLATE)
        rc.complete("p")
    tel.finish(RUN_COMPLETE)
    assert record_to_dict(tel.record)["totals"]["cost"] == 0.0
