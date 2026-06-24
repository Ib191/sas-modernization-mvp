"""Offline tests for the full-pipeline runner (sas2py.stages.pipeline) — no Azure.

A fake LLM + synthetic mini-codebase exercise: an end-to-end `complete` run with all
stages timed and tokens captured; the per-run isolated directory; the validation
snapshot; the cross-run **lessons feedback handoff**; and the `partial` status when
translation halts.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from sas2py.config import ModelPrice, Pricing, load_config
from sas2py.llm.client import LLMResponse
from sas2py.runner import repo_root
from sas2py.stages.pipeline import run_pipeline
from sas2py.telemetry import RUN_COMPLETE, RUN_PARTIAL, list_runs, record_to_dict

_GOOD_PY = (
    "import pandas as pd\n"
    "from sas2py import datastore\n\n"
    "def run():\n"
    "    df = datastore.load('file:input/people.csv')\n"
    "    datastore.save('lib.summary', df)\n\n"
    "if __name__ == '__main__':\n    run()\n"
)
_BAD_PY = (
    "import pandas as pd\n"
    "from sas2py import datastore\n\n"
    "def run():\n"
    "    raise ValueError('boom')\n\n"
    "if __name__ == '__main__':\n    run()\n"
)


class _FakeLLM:
    def __init__(self, code: str = _GOOD_PY) -> None:
        self.code = code

    def complete(self, prompt, *, system=None, max_tokens=None, temperature=None):
        return LLMResponse(text=self.code, model="jlhoest-gpt-5.4",
                           input_tokens=120, output_tokens=60)


def _codebase(root: Path) -> tuple[Path, Path]:
    cb = root / "mini"
    (cb / "input").mkdir(parents=True)
    (cb / "one.sas").write_text("data lib.summary;\n  set people;\nrun;\n")
    (cb / "input" / "people.csv").write_text("id,name\n1,A\n2,B\n")
    exp = root / "expected"
    exp.mkdir()
    pd.DataFrame({"id": [1, 2], "name": ["A", "B"]}).to_csv(exp / "lib.summary.csv", index=False)
    return cb, exp


def _config() -> object:
    config = load_config(repo_root() / "config" / "config.yaml")
    config.pricing = Pricing(models={"jlhoest-gpt-5.4": ModelPrice(input_per_1k=1.0, output_per_1k=2.0)})
    return config


def test_full_pipeline_records_complete_run(tmp_path: Path):
    cb, exp = _codebase(tmp_path)
    tel = run_pipeline(cb, exp, config=_config(), llm=_FakeLLM(), runs_root=tmp_path / "runs")
    doc = record_to_dict(tel.record)

    assert doc["status"] == RUN_COMPLETE
    assert [s["name"] for s in doc["stages"]] == [
        "inventory", "graph", "translate", "run", "validate",
    ]
    assert all(s["status"] == "ok" for s in doc["stages"])
    # tokens captured + costed (translate call: 120/1000*1 + 60/1000*2 = 0.24)
    assert doc["totals"]["total_tokens"] >= 180
    assert doc["totals"]["cost"] > 0
    # per-run isolated directory is self-contained
    for sub in ("output", "outputs", "built", "work", "expected", "run.json"):
        assert (tel.run_dir / sub).exists()
    # validation snapshot present (reconciled the produced output vs reference CSV)
    assert doc["validation"]["counts"]["passed"] == 1


def test_lessons_feedback_handoff_across_runs(tmp_path: Path):
    cb, exp = _codebase(tmp_path)
    runs_root = tmp_path / "runs"
    run1 = run_pipeline(cb, exp, config=_config(), llm=_FakeLLM(), runs_root=runs_root)
    # run 1 wrote lessons.json into its output dir
    assert (run1.run_dir / "output" / "lessons.json").is_file()

    run2 = run_pipeline(cb, exp, config=_config(), llm=_FakeLLM(), runs_root=runs_root)
    # run 2 seeded its lessons from run 1 (explicit, measurable handoff)
    assert any(n.startswith(f"seeded_lessons_from:{run1.record.run_id}")
               for n in run2.record.notes)
    assert (run2.run_dir / "output" / "lessons.json").is_file()
    assert len(list_runs(runs_root)) == 2


def test_translation_halt_marks_run_partial(tmp_path: Path):
    cb, exp = _codebase(tmp_path)
    # _BAD_PY always raises → translate exhausts attempts and halts.
    tel = run_pipeline(cb, exp, config=_config(), llm=_FakeLLM(_BAD_PY),
                       runs_root=tmp_path / "runs", max_attempts=1)
    assert tel.record.status == RUN_PARTIAL
    # the run still recorded all stages it reached
    assert {s.name for s in tel.record.stages} >= {"inventory", "graph", "translate"}
