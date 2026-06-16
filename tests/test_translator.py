"""Offline tests for the translator stage (Stage 3) — NEVER call Azure.

A fake LLM client returns canned Python keyed by the SAS in the prompt. A tiny
synthetic SAS codebase (3 chained scripts + one CSV input) exercises:

- a clean chain that translates, runs, and is marked ``translated_ok`` end-to-end;
- a script whose canned translation deliberately errors — exhausting the attempt
  budget, yielding ``flow_failed``, halting verification but still translating the
  remaining programs, and leaving a complete mirror.

The config loader, ``.env`` reader, datastore round-trip, and the urllib transport
(monkeypatched) are covered too. No output data is ever validated here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from sas2py.config import Config, load_config, load_secrets, parse_simple_yaml
from sas2py.datastore import DataStore
from sas2py.llm.client import LLMClient, LLMResponse
from sas2py.stages import graph as graph_stage
from sas2py.stages import inventory as inventory_stage
from sas2py.stages.translator import (
    STATUS_FLOW_FAILED,
    STATUS_OK,
    STATUS_TRANSLATE_ERROR,
    STATUS_UNVERIFIED,
    _extract_code,
    _validate_module,
    run_translation,
)

# --- canned translations -----------------------------------------------------

_LOAD = """\
```python
import pandas as pd
from sas2py import datastore

def run():
    df = datastore.load("file:input/people.csv")
    datastore.save("work.people", df)

if __name__ == "__main__":
    run()
```
"""

_DERIVE_GOOD = """\
import pandas as pd
from sas2py import datastore

def run():
    df = datastore.load("work.people").copy()
    df["adult"] = df["age"] >= 18
    datastore.save("work.derived", df)

if __name__ == "__main__":
    run()
"""

_DERIVE_BAD = """\
import pandas as pd
from sas2py import datastore

def run():
    df = datastore.load("work.people")
    raise ValueError("intentional boom for tests")

if __name__ == "__main__":
    run()
"""

_FINAL = """\
import pandas as pd
from sas2py import datastore

def run():
    df = datastore.load("work.derived")
    datastore.save("work.final", df)

if __name__ == "__main__":
    run()
"""


class FakeLLM:
    """A canned LLM keyed by the SAS content present in the prompt."""

    def __init__(self, *, derive_bad: bool = False) -> None:
        self.derive_bad = derive_bad
        self.calls = 0

    def complete(self, prompt: str, *, system=None, max_tokens=None, temperature=None) -> LLMResponse:
        self.calls += 1
        if "people.csv" in prompt:
            code = _LOAD
        elif "adult" in prompt:
            code = _DERIVE_BAD if self.derive_bad else _DERIVE_GOOD
        else:
            code = _FINAL
        return LLMResponse(text=code, model="fake")


# --- fixture codebase --------------------------------------------------------


def _make_codebase(root: Path) -> Path:
    cb = root / "mini"
    (cb / "input").mkdir(parents=True)
    (cb / "a_load.sas").write_text(
        'proc import datafile="input/people.csv" out=people dbms=csv replace;\nrun;\n'
    )
    (cb / "b_derive.sas").write_text(
        "data derived;\n  set people;\n  adult = age >= 18;\nrun;\n"
    )
    (cb / "c_final.sas").write_text("data final;\n  set derived;\nrun;\n")
    (cb / "input" / "people.csv").write_text("id,name,age\n1,Alice,30\n2,Bob,15\n")
    return cb


def _prepare(root: Path) -> tuple[Path, Path]:
    """Build the codebase and run the real inventory + graph stages."""
    cb = _make_codebase(root)
    out = root / "out"
    inventory_stage.run_inventory(cb, out)
    graph_stage.run_graph(out)
    return cb, out


# --- clean chain -------------------------------------------------------------


def test_clean_chain_translates_and_runs(tmp_path: Path):
    cb, out = _prepare(tmp_path)
    built = tmp_path / "built"
    work = tmp_path / "work"
    result = run_translation(
        cb, out, built, FakeLLM(), Config(), max_attempts=3, work_dir=work
    )

    statuses = {o.relative_path: o.status for o in result.outcomes}
    assert statuses == {
        "a_load.sas": STATUS_OK,
        "b_derive.sas": STATUS_OK,
        "c_final.sas": STATUS_OK,
    }
    assert result.halted_at is None
    # the chain actually produced WORK state (we do NOT validate its contents)
    assert (work / "work.final.parquet").exists() or (work / "work.final.pkl").exists()


def test_mirror_is_complete_and_structured(tmp_path: Path):
    cb, out = _prepare(tmp_path)
    built = tmp_path / "built"
    run_translation(cb, out, built, FakeLLM(), Config(), max_attempts=3, work_dir=tmp_path / "w")

    mirror = built / "mini"
    # every .sas became a .py of the same stem
    for stem in ("a_load", "b_derive", "c_final"):
        assert (mirror / f"{stem}.py").is_file()
    # non-.sas copied verbatim
    assert (mirror / "input" / "people.csv").is_file()
    # no stray .sas in the mirror
    assert list(mirror.rglob("*.sas")) == []
    # generated module carries a SLIM provenance header (no verbatim SAS) + run()
    a_src = (mirror / "a_load.py").read_text()
    assert "AUTO-GENERATED by sas2py" in a_src
    assert "Source        : a_load.sas" in a_src
    assert "Source sha256 :" in a_src
    assert "def run():" in a_src
    # the original SAS is NOT embedded anymore
    assert "ORIGINAL SAS" not in a_src
    assert "proc import" not in a_src


# --- failure / halt semantics ------------------------------------------------


def test_flow_failed_halts_verification_but_keeps_translating(tmp_path: Path):
    cb, out = _prepare(tmp_path)
    built = tmp_path / "built"
    result = run_translation(
        cb, out, built, FakeLLM(derive_bad=True), Config(),
        max_attempts=2, work_dir=tmp_path / "w",
    )

    by_path = {o.relative_path: o for o in result.outcomes}
    assert by_path["a_load.sas"].status == STATUS_OK
    assert by_path["b_derive.sas"].status == STATUS_FLOW_FAILED
    assert by_path["b_derive.sas"].attempts == 2  # exhausted the budget
    assert "intentional boom" in (by_path["b_derive.sas"].last_error or "")
    # downstream is translated to disk but NOT run
    assert by_path["c_final.sas"].status == STATUS_UNVERIFIED
    assert by_path["c_final.sas"].ran is False
    assert result.halted_at == "PROGRAM:b_derive"

    # mirror still complete despite the halt
    mirror = built / "mini"
    for stem in ("a_load", "b_derive", "c_final"):
        assert (mirror / f"{stem}.py").is_file()

    # report written, with a flow_failed example
    report = json.loads((out / "translation_report.json").read_text())
    assert report["halted_at"] == "PROGRAM:b_derive"
    assert report["status_counts"][STATUS_FLOW_FAILED] == 1
    assert "## Failures" in (out / "translation_report.md").read_text()


def test_no_run_produces_mirror_without_verifying(tmp_path: Path):
    cb, out = _prepare(tmp_path)
    built = tmp_path / "built"
    work = tmp_path / "w"
    result = run_translation(
        cb, out, built, FakeLLM(), Config(), run_loop=False, work_dir=work
    )
    assert all(o.status == STATUS_UNVERIFIED and not o.ran for o in result.outcomes)
    # mirror exists, but nothing was executed → no WORK artifacts
    assert (built / "mini" / "a_load.py").is_file()
    assert not work.exists() or not any(work.iterdir())


def test_translate_error_when_llm_returns_empty(tmp_path: Path):
    cb, out = _prepare(tmp_path)
    built = tmp_path / "built"

    class EmptyLLM:
        def complete(self, prompt, *, system=None, max_tokens=None, temperature=None):
            return LLMResponse(text="", model="fake")

    result = run_translation(
        cb, out, built, EmptyLLM(), Config(), max_attempts=2, work_dir=tmp_path / "w"
    )
    first = result.outcomes[0]
    assert first.status == STATUS_TRANSLATE_ERROR
    # a stub .py is still written so the mirror is complete
    assert (built / "mini" / "a_load.py").is_file()


# --- supporting units --------------------------------------------------------


# --- static validation: classic-library allowlist + syntax (CLAUDE.md §9) ----

_BAD_IMPORT = """\
import requests
import pandas as pd
from sas2py import datastore

def run():
    datastore.save("work.out", pd.DataFrame({"a": [1]}))

if __name__ == "__main__":
    run()
"""

_GOOD_SOLO = """\
import pandas as pd
from sas2py import datastore

def run():
    datastore.save("work.out", pd.DataFrame({"a": [1, 2]}))

if __name__ == "__main__":
    run()
"""


class ImportFake:
    """Returns a forbidden-import module first, then (optionally) a clean one."""

    def __init__(self, *, persistent_bad: bool = False) -> None:
        self.persistent_bad = persistent_bad
        self.calls = 0

    def complete(self, prompt, *, system=None, max_tokens=None, temperature=None) -> LLMResponse:
        self.calls += 1
        bad = self.persistent_bad or self.calls == 1
        return LLMResponse(text=_BAD_IMPORT if bad else _GOOD_SOLO, model="fake")


def _prepare_solo(root: Path) -> tuple[Path, Path]:
    cb = root / "solo"
    cb.mkdir(parents=True)
    (cb / "solo.sas").write_text("data out;\n  set src;\nrun;\n")
    out = root / "out"
    inventory_stage.run_inventory(cb, out)
    graph_stage.run_graph(out)
    return cb, out


def test_validate_module_unit():
    assert _validate_module("import pandas as pd\nfrom sas2py import datastore\nx = 1\n") == []
    assert _validate_module("import numpy as np\nfrom datetime import datetime\n") == []
    assert any("Disallowed import" in p for p in _validate_module("import requests\n"))
    assert any("Disallowed import" in p for p in _validate_module("from sklearn import x\n"))
    assert any("SyntaxError" in p for p in _validate_module("def f(:\n    pass\n"))


def test_disallowed_import_is_repaired_via_loop(tmp_path: Path):
    cb, out = _prepare_solo(tmp_path)
    built = tmp_path / "built"
    result = run_translation(cb, out, built, ImportFake(), Config(), max_attempts=3, work_dir=tmp_path / "w")
    o = result.outcomes[0]
    assert o.status == STATUS_OK
    assert o.attempts == 2  # attempt 1 rejected statically, attempt 2 clean
    src = (built / "solo" / "solo.py").read_text()
    assert "import requests" not in src  # forbidden import never reaches a kept module


def test_persistent_disallowed_import_flow_failed_without_running(tmp_path: Path):
    cb, out = _prepare_solo(tmp_path)
    built = tmp_path / "built"
    result = run_translation(
        cb, out, built, ImportFake(persistent_bad=True), Config(), max_attempts=2, work_dir=tmp_path / "w"
    )
    o = result.outcomes[0]
    assert o.status == STATUS_FLOW_FAILED
    assert "Disallowed import" in (o.last_error or "")


def test_extract_code_strips_fences():
    fenced = "```python\nx = 1\n```"
    assert _extract_code(fenced) == "x = 1"
    assert _extract_code("y = 2\n") == "y = 2"


def test_config_loader_reads_active_provider():
    # config.yaml selects one provider via `llm.provider` and configures both.
    repo = Path(__file__).resolve().parent.parent
    cfg = load_config(repo / "config" / "config.yaml")
    assert cfg.llm.provider == "azure_openai_responses"
    assert cfg.llm.deployment == "jlhoest-gpt-5.4"
    assert cfg.llm.base_url.startswith("https://")
    assert cfg.llm.auth_header == "api-key"
    assert cfg.llm.max_tokens == 8000
    assert cfg.llm.temperature == 0.0


def test_config_provider_switch_selects_block(tmp_path: Path):
    cfg_text = (
        "llm:\n"
        "  provider: azure_anthropic\n"
        "  temperature: 0.0\n"
        "  providers:\n"
        "    azure_openai_responses:\n"
        "      base_url: https://x/openai/responses\n"
        "      deployment: gpt5\n"
        "      auth_header: api-key\n"
        "    azure_anthropic:\n"
        "      base_url: https://y/anthropic/v1/messages\n"
        "      deployment: opus\n"
        "      auth_header: x-api-key\n"
    )
    p = tmp_path / "config.yaml"
    p.write_text(cfg_text)
    cfg = load_config(p)
    assert cfg.llm.provider == "azure_anthropic"
    assert cfg.llm.deployment == "opus"
    assert cfg.llm.base_url == "https://y/anthropic/v1/messages"
    assert cfg.llm.auth_header == "x-api-key"


def test_parse_simple_yaml_nested_and_types():
    data = parse_simple_yaml("a:\n  b: 1\n  c: 2.5e-3\n  d: true\n  e: \"hi\"\n")
    assert data == {"a": {"b": 1, "c": 0.0025, "d": True, "e": "hi"}}


def test_config_guard_rejects_secret_keys(tmp_path: Path):
    bad = tmp_path / "config.yaml"
    bad.write_text("llm:\n  api_key: leaked\n")
    with pytest.raises(ValueError, match="secret-like key"):
        load_config(bad)


def test_load_secrets_from_env_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_AZURE_API_KEY", raising=False)
    env = tmp_path / ".env"
    env.write_text("ANTHROPIC_AZURE_API_KEY=abc123\n")
    secrets = load_secrets(env)
    assert secrets.azure_api_key == "abc123"
    assert secrets.llm_api_key == "abc123"


def test_client_requires_key(monkeypatch):
    from sas2py.config import Secrets

    with pytest.raises(Exception):
        LLMClient(Config(), Secrets(azure_api_key=None, anthropic_api_key=None))


def test_client_transport_is_mockable(monkeypatch):
    """complete() builds the request and parses a /messages response, no network."""
    from sas2py.config import Secrets

    captured: dict[str, object] = {}

    class FakeHTTPResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(
                {
                    "content": [{"type": "text", "text": "hello"}],
                    "model": "fake-model",
                    "usage": {"input_tokens": 3, "output_tokens": 1},
                    "stop_reason": "end_turn",
                }
            ).encode()

    def fake_urlopen(req, timeout=0):
        captured["headers"] = req.headers
        captured["data"] = json.loads(req.data.decode())
        return FakeHTTPResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    cfg = Config()
    cfg.llm.base_url = "https://example/messages"
    cfg.llm.model = "fake-model"
    client = LLMClient(cfg, Secrets(azure_api_key="k"))
    resp = client.complete("hi", system="guide")

    assert resp.text == "hello"
    assert resp.input_tokens == 3
    # auth header carries the key; system + message wired into the body
    assert captured["headers"]["Api-key"] == "k"
    assert captured["data"]["system"] == "guide"
    assert captured["data"]["messages"][0]["content"] == "hi"


def test_client_responses_transport_is_mockable(monkeypatch):
    """The Responses provider builds instructions/input and parses output_text."""
    from sas2py.config import Secrets

    captured: dict[str, object] = {}

    class FakeHTTPResponse:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return json.dumps(
                {
                    "model": "gpt5",
                    "status": "completed",
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "import pandas"}]}
                    ],
                    "usage": {"input_tokens": 4, "output_tokens": 2},
                }
            ).encode()

    def fake_urlopen(req, timeout=0):
        captured["headers"] = req.headers
        captured["data"] = json.loads(req.data.decode())
        return FakeHTTPResponse()

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    cfg = Config()
    cfg.llm.provider = "azure_openai_responses"
    cfg.llm.base_url = "https://example/openai/responses"
    cfg.llm.model = "gpt5"
    cfg.llm.auth_header = "api-key"
    client = LLMClient(cfg, Secrets(azure_api_key="k"))
    resp = client.complete("translate this", system="guide", max_tokens=1234)

    assert resp.text == "import pandas"
    assert resp.stop_reason == "completed"
    # Responses API shape: instructions + input + max_output_tokens, api-key header
    assert captured["headers"]["Api-key"] == "k"
    assert "anthropic-version" not in {k.lower() for k in captured["headers"]}
    assert captured["data"]["instructions"] == "guide"
    assert captured["data"]["input"] == "translate this"
    assert captured["data"]["max_output_tokens"] == 1234
    assert "messages" not in captured["data"]


def test_datastore_roundtrip_and_file_ingest(tmp_path: Path):
    work = tmp_path / "work"
    cb = tmp_path / "cb"
    (cb / "input").mkdir(parents=True)
    (cb / "input" / "p.csv").write_text("id,age\n1,30\n2,15\n")
    store = DataStore(work, input_root=cb)

    # file: id read from physical + cached
    df = store.load("file:input/p.csv")
    assert list(df.columns) == ["id", "age"]
    assert store.exists("file:input/p.csv")

    # sas dataset round-trip
    store.save("work.x", pd.DataFrame({"a": [1, 2]}))
    back = store.load("work.x")
    assert list(back["a"]) == [1, 2]

    # missing intermediate raises clearly
    with pytest.raises(FileNotFoundError):
        store.load("work.missing")
