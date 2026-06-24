# sas2py — SAS-to-Python (pandas) Transpiler

Ingests an **arbitrary** SAS codebase (a folder of `.sas` scripts) and emits a 1:1
mirror in **Python (pandas-centric)** such that, given the same input data, the
generated Python produces **data-equivalent** output to the original SAS.

> **Read [`CLAUDE.md`](./CLAUDE.md) first.** It is the durable source of truth for
> the architecture, the translation contract (§5), and conventions. This README is
> the operational guide: how to install and run the pipeline.

## Success criterion

"Runs without error" is **not** success. **Success is reconciliation**: each
translated step's output must match the reference SAS output within defined
tolerances (same rows, same columns, compatible dtypes, equal values within float
tolerance, order-insensitive). See `CLAUDE.md` §2. (Reconciliation is Stage 5,
still to come — see the status table below.)

## The six-stage pipeline

| # | Stage | Command | Status |
|---|-------|---------|--------|
| 1 | **Inventory** — parse `.sas` into a lineage inventory of programs / steps / macros / datasets / columns | `sas2py inventory` | ✅ implemented |
| 2 | **Graph** — derive the dataset-lineage DAG, program execution order, and per-program context slices | `sas2py graph` | ✅ implemented |
| 3 | **Translator** — LLM-assisted SAS → runnable pandas, one `.py` per `.sas`; verifies & auto-fixes each file | `sas2py translate` | ✅ implemented |
| 4 | **Orchestrator** — DAG executor over `graph.json`; runs the pipeline in dependency order with per-program WORK isolation and **persists candidate outputs** | `sas2py run` | ✅ implemented |
| 5 | **Validator** — reconcile each candidate output against the reference SAS output (aesthetic vs analytic) and emit `lessons_learned.md` | `sas2py validate` | ✅ implemented |
| 6 | **Debugger** — iterate on files that fail to run **or fail to reconcile** | `sas2py debug` | 🚧 stub |

Stage 6 is registered on the CLI but currently prints "not implemented" and exits
non-zero. The **Stage 4 orchestrator is now the canonical pipeline executor**: the
Stage 3 translator's per-file run/debug loop is retained only for *translation
verification + LLM repair*, not for running the pipeline.

### One command + a control UI

`sas2py pipeline` runs **all stages end-to-end under one run id**, into an isolated
`workspace/runs/<run_id>/`, recording **timing + token/cost telemetry** at
run → stage → program → LLM-call granularity, and **seeds each run's lessons from the
previous run of the same codebase** (so the feedback loop is measurable):

```bash
python -m sas2py pipeline --codebase-folder examples/retail --expected-dir workspace/expected
```

A **Streamlit control center** launches runs and explores them (timing, tokens/cost,
validation with live side-by-side + feedback trend) — see
[§ Control center (telemetry + UI)](#control-center-telemetry--ui). All telemetry is
local JSON under `workspace/runs/` (gitignored); no cloud.

---

## 1. Setup

The project targets **Python 3.11+** and is developed against the conda env `sas`.

```bash
conda activate sas

# Runtime needs only pandas + pyarrow (parquet engine for the WORK store).
# The LLM client uses the standard library (urllib); config/.env are parsed
# without pyyaml/python-dotenv, so no extra packages are required to run.
pip install pandas pyarrow

# Optional: install the package so the `sas2py` console script is on PATH.
pip install -e .
```

All commands below work either as `python -m sas2py <stage> …` (no install needed,
run from the repo root) or as `sas2py <stage> …` (after `pip install -e .`).

## 2. Configure the LLM (Stage 3 only)

Stages 1–2 and Stage 4 need no LLM — only the **translator** (Stage 3) calls it.
Non-secret settings live in [`config/config.yaml`](./config/config.yaml); the
**API key lives only in `.env`** (gitignored — never commit it):

```bash
cp .env.example .env
# then edit .env and set:
#   ANTHROPIC_AZURE_API_KEY=<your-key>
```

Two Azure-hosted providers are configured; pick one with `llm.provider` in
`config.yaml` (one or the other):

- `azure_openai_responses` — **GPT-5** via the Azure OpenAI Responses API (active default);
- `azure_anthropic` — **Claude Opus** via the Azure Anthropic Messages API.

Confirm connectivity before translating (one minimal call; makes no changes):

```bash
python -m sas2py translate --smoke-test
# → smoke-test: OK · auth_header=api-key · model=… · reply='OK'
```

The smoke test auto-discovers the working auth header (`api-key` vs `x-api-key`).
GPT-5/Opus reasoning deployments reject `temperature`, so the provider blocks set
`send_temperature: false`.

---

## 3. Run the bundled example

A small, self-contained example lives in [`examples/retail/`](./examples/retail):
two chained SAS programs plus a CSV input.

```
examples/retail/
├── raw/sales.csv            # input data (referenced by the SAS)
├── 01_load.sas              # proc import + compute revenue  → work.sales_clean
└── 02_store_summary.sas     # BY-group FIRST./LAST. + RETAIN  → work.store_summary
```

Run the three implemented stages. Artifacts go under `workspace/` (gitignored):

```bash
# Stage 1 — inventory  → workspace/output/inventory.json + inventory.md
python -m sas2py inventory \
    --codebase-folder examples/retail \
    --output-dir workspace/output

# Stage 2 — graph      → workspace/output/graph.json + graph.mmd + context/*.md
python -m sas2py graph \
    --codebase-folder examples/retail \
    --output-dir workspace/output

# Stage 3 — translate  → workspace/built/retail/*.py + workspace/output/translation_report.md
python -m sas2py translate \
    --codebase-folder examples/retail \
    --output-dir workspace/output \
    --built-dir workspace/built \
    --max-attempts 5
```

Expected Stage 3 result (both programs translate, run, and pass execution):

```
translate: {'translated_ok': 2} → workspace/built/retail
```

`workspace/output/graph.json` lists the execution order
(`PROGRAM:01_load` → `PROGRAM:02_store_summary`), and the translator runs the
generated `.py` files in that order against the shared `workspace/work/` store. The
generated `02_store_summary.py` honors the SAS DATA-step PDV semantics (explicit
row iteration for `FIRST.`/`LAST.` + `RETAIN`), per `CLAUDE.md` §5.

> **Note:** Stage 3 confirms each file **runs without error** — it does *not* yet
> check that the output *values* are correct. Value-level reconciliation is Stage 5
> (Validator), against reference outputs in `workspace/expected/`.

### Mirror-only (no LLM run/debug loop)

`--no-run` produces the translated mirror without executing anything (files are
marked `unverified`):

```bash
python -m sas2py translate --codebase-folder examples/retail \
    --output-dir workspace/output --built-dir workspace/built --no-run
```

### Inspect one program's lineage (Stage 2 detail view)

```bash
python -m sas2py graph --codebase-folder examples/retail \
    --output-dir workspace/output --program PROGRAM:02_store_summary
# also writes workspace/output/subgraph_PROGRAM_02_store_summary.mmd
```

### Stage 4 — run the pipeline and persist outputs

The **orchestrator** executes everything that was translated (`status ==
translated_ok`), in dependency order, and **persists the output datasets** — the
candidate outputs the Validator will reconcile:

```bash
python -m sas2py run \
    --codebase-folder examples/retail \
    --output-dir workspace/output \
    --built-dir workspace/built \
    --clean
# → run: {'ran_ok': N, ...} · K candidate outputs → workspace/output/run_report.md
```

It produces:

- `workspace/outputs/<dataset>.parquet` — the candidate output datasets;
- `workspace/output/run_manifest.json` — `dataset_id → {file, rows, cols, role, produced_by}`;
- `workspace/output/run_report.{json,md}` — per-program status with reason.

Per-program status is one of `ran_ok`, `failed`, or `skipped:<reason>` where reason
is `not_translated`, `missing_input` (an external input file is absent —
environmental, kept distinct from a defect), `blocked_upstream` (a required shared
dataset's producer was skipped/failed), or `cyclic_dependency`.

**WORK isolation (key model).** SAS `WORK` is per-session, so the orchestrator
scopes every `WORK`/temporary dataset **per program** — two independent programs
that both create `work.tmp` never collide. Cross-program lineage flows **only**
through **permanent libraries** (e.g. `lib.x`, `sdtm.dm`) and external files. (The
`retail` example hands off via a `WORK` dataset, so under isolation its two programs
are independent — to chain programs through the orchestrator, write the handoff to a
permanent libref.)

### Stage 5 — validate against the SAS ground truth (and learn)

Drop the **reference outputs the original SAS produced** into `workspace/expected/`
as **CSV or Excel** files, one per dataset — named by dataset id (e.g.
`lib.summary.csv`, `work.store_summary.xlsx`), or pointed at by an optional
`expected_map.json` (`{"<dataset_id>": "<filename>"}`). Then reconcile:

```bash
python -m sas2py validate \
    --codebase-folder examples/retail \
    --output-dir workspace/output \
    --expected-dir workspace/expected \
    --no-llm                              # rule-based lessons only; omit to LLM-enrich
# → validate: {'passed': N, 'failed': M, ...} → workspace/output/validation_report.md
```

Reconciliation is **order-insensitive and tolerance-aware** (loose by default,
`config.yaml` → `tolerances`). Every difference is classed as:

- **aesthetic** — row order, column order, dtype representation. The data is
  equivalent, so the dataset **passes**, but the diff is still recorded; or
- **analytic** — missing/extra rows, missing columns, out-of-tolerance values,
  incompatible dtype. The dataset **fails**.

It produces:

- `workspace/output/validation_report.{json,md}` — per-dataset pass/fail + diffs;
- `workspace/output/validation/<dataset>.json` — one structured report per dataset;
- `workspace/output/lessons_learned.md` + `lessons/<program>.md` + `lessons.json` —
  the **feedback loop**: every diff (aesthetic *and* analytic) becomes a concrete,
  SAS-aware action point. On the next `translate` run these are injected back —
  global lessons into the system idiom guide, per-program lessons into each
  program's context — so successive runs converge toward an **exact** match,
  cosmetics included.

---

## 4. What each command produces

```
workspace/
├── output/
│   ├── inventory.json / inventory.md          # Stage 1: node inventory + human view
│   ├── graph.json / graph.mmd                 # Stage 2: lineage DAG + Mermaid overview
│   ├── context/<program>.md                   # Stage 2: per-program LLM context slices
│   ├── translation_report.json / .md          # Stage 3: per-file translation status
│   ├── run_report.json / .md                  # Stage 4: per-program run status
│   ├── run_manifest.json                       # Stage 4: candidate-output index
│   ├── validation_report.json / .md            # Stage 5: per-dataset reconciliation result
│   ├── validation/<dataset>.json               # Stage 5: structured per-dataset reports
│   ├── lessons_learned.md / lessons.json       # Stage 5: feedback fed back into translate
│   └── lessons/<program>.md                    # Stage 5: per-program action points
├── expected/<dataset>.{csv,xlsx}              # Stage 5 INPUT: reference SAS outputs (ground truth)
├── built/<codebase-name>/                     # Stage 3: the translated 1:1 mirror (deliverable)
│   └── …  one .py per .sas, non-.sas copied verbatim
├── outputs/<dataset>.parquet                   # Stage 4: persisted candidate outputs (for Validation)
├── work/                                       # the datastore (parquet intermediates)
│   ├── _shared/                                #   permanent-libref + file: datasets (shared)
│   └── _work/<program>/                        #   per-program WORK (isolated) — orchestrator runs
└── runs/<run_id>/                              # `sas2py pipeline`: one self-contained run
    ├── run.json                                #   telemetry (timing + tokens + cost + validation)
    ├── output/ outputs/ built/ work/ expected/ #   per-run artifacts (isolated, comparable)
    └── logs/pipeline.log                        #   captured stage logs
```

The mirror is namespaced as `built/<codebase-name>/` so `built/` can later hold
several codebases side by side.

## 5. Full command reference

```bash
# Stage 1 — Inventory
python -m sas2py inventory --codebase-folder <path> [--output-dir ./output]

# Stage 2 — Graph
python -m sas2py graph     --codebase-folder <path> [--output-dir ./output] [--program <id>]

# Stage 3 — Translate
python -m sas2py translate --codebase-folder <path> [--output-dir ./output]
                           [--built-dir ./built] [--max-attempts 5] [--no-run] [--smoke-test]

# Stage 4 — Run (orchestrate)
python -m sas2py run       --codebase-folder <path> [--output-dir ./output] [--built-dir ./built]
                           [--jobs 1] [--resume] [--from <program>] [--only <program …>] [--clean]

# Stage 5 — Validate (reconcile + lessons-learned feedback)
python -m sas2py validate  --codebase-folder <path> [--output-dir ./output]
                           [--expected-dir workspace/expected] [--outputs-dir workspace/outputs] [--no-llm]

# Pipeline — all stages under one run id, with telemetry (timing + tokens + cost)
python -m sas2py pipeline   --codebase-folder <path> [--expected-dir workspace/expected]
                           [--run-id <id>] [--runs-root workspace/runs] [--max-attempts 5]

# Stage 6 — registered but NOT yet implemented (prints a message, exits non-zero)
python -m sas2py debug     …   # Stage 6 — Debugger (fix run/reconcile failures)
```

`--resume` skips programs whose outputs already exist; `--from <program>` runs from
a program onward; `--only <program …>` runs a subset plus its required upstream;
`--clean` wipes `work/` and `outputs/` first. `--jobs >1` is accepted but v1 runs
sequentially (deterministic). `translate` / `run` / `validate` also accept
`--run-id <id>` to record their telemetry into an existing run.

Each stage is also runnable directly as a module, e.g.
`python -m sas2py.stages.inventory …`, `python -m sas2py.stages.graph …`,
`python -m sas2py.stages.translator …`.

## Control center (telemetry + UI)

`sas2py pipeline` runs all stages under one **run id** into a self-contained
`workspace/runs/<run_id>/`, recording **timing + token/cost** at
run → stage → program → LLM-call granularity (`run.json`). Per-run isolation makes
runs **comparable** and enables historical **side-by-side** data; each run is also
seeded with the **previous run's `lessons.json`** for the same codebase, so the
feedback loop is explicit and measurable. Set per-model prices under `pricing:` in
`config.yaml` to turn token counts into a `$` estimate (defaults to `0`).

A **Streamlit** app provides the control surface:

```bash
pip install -e .[ui]            # adds streamlit (Altair ships with it)
streamlit run ui/app.py
```

Four pages, all reading the local JSON store (no cloud):

1. **Runs & Launch** — run history; **launch** a run (pick codebase + expected folder)
   as a background pipeline with live status.
2. **Timing** — per-run stage breakdown, per-program drill-down (slowest highlighted),
   cross-run comparison.
3. **Tokens & cost** — totals + breakdown by stage / program / **call purpose**
   (translate vs debug vs validate-enrich), cross-run trend.
4. **Validation** — per-dataset pass/fail + structured diffs, **live side-by-side**
   (actual vs ground truth, mismatched columns highlighted), and a
   **feedback-effectiveness** view (analytic-diff trend + per-dataset delta across runs).

## 6. Run on your own codebase

```bash
python -m sas2py inventory --codebase-folder /path/to/your/sas --output-dir workspace/output
python -m sas2py graph     --codebase-folder /path/to/your/sas --output-dir workspace/output
python -m sas2py translate --codebase-folder /path/to/your/sas --output-dir workspace/output --built-dir workspace/built
python -m sas2py run       --codebase-folder /path/to/your/sas --output-dir workspace/output --built-dir workspace/built --clean
```

Notes:
- Stages are ordered; run them in sequence (Stage 2 consumes Stage 1's
  `inventory.json`; Stage 3 consumes Stage 2's `graph.json` + context slices;
  Stage 4 consumes all three + the built modules).
- External inputs referenced by the SAS (`infile`, `proc import datafile=…`) are
  resolved **relative to `--codebase-folder`**, so keep the data with the scripts
  (as in `examples/retail/raw/`) or pass absolute paths in the SAS.
- Keep `--output-dir` / `--built-dir` **outside** `--codebase-folder` (the mirror
  copies every non-`.sas` file verbatim).

## 7. Shared-state model (`CLAUDE.md` §4)

SAS global state is emulated explicitly through the parquet datastore: each
generated `.py` reads inputs via `datastore.load("<dataset_id>")` and writes via
`datastore.save("<dataset_id>", df)`, so every file is independently runnable
(parquet, with a pickle fallback if `pyarrow` is unavailable).

The datastore is **scope-aware**. Under the **orchestrator** (isolated mode) a
`WORK`/temporary dataset is scoped per program (`work/_work/<program>/`) while
permanent librefs and `file:` inputs are shared (`work/_shared/`) — this is the
WORK-isolation model above. The translator's per-file verification uses the default
**flat** mode (one root), since it runs each file independently.

## 8. Tests

Offline; the LLM is faked and the orchestrator runs synthetic mini-codebases, so
tests **never call Azure**:

```bash
python -m pytest -q   # parsing, inventory, graph, translator, orchestrator, config, datastore
```

## 9. Conventions (`CLAUDE.md` §9)

Python 3.11+, pandas target, parquet intermediates, type hints everywhere,
NumPy-style docstrings, dataclasses for artifacts, **secrets in `.env` only**. Each
`built/` file carries a **slim provenance header** (source `.sas` path, node ids,
source **sha256**, generated-at) — the verbatim SAS is not embedded; the `.sas`
remains the system of record. Generated modules use **only classic libraries**
(`pandas`, `numpy`, stdlib, `sas2py.datastore`), enforced by a translator-side
import allowlist + syntax check.

## Repository layout (`CLAUDE.md` §8)

```
sas2py/        the transpiler engine (installable package)
  parsing/     tokenizer, block extraction, macro strategy
  stages/      inventory, graph, translator, orchestrator, validator, debugger
  llm/         LLM client (Azure) + SAS→pandas prompt/idiom guide
  datastore.py parquet-backed WORK/libname store · runner.py single-script harness
config/        config.yaml (non-secret: model, tolerances, attempt limits, paths)
examples/      runnable example codebases (e.g. retail/)
workspace/     runtime I/O for a given codebase (gitignored)
  sas_src/ input/ expected/ built/ work/ output/
```
