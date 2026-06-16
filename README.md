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
| 3 | **Translator** — LLM-assisted SAS → runnable pandas, one `.py` per `.sas`; runs & auto-fixes each file | `sas2py translate` | ✅ implemented |
| 4 | **Orchestrator** — DAG executor over `graph.json` (topological order, parallel branches) | `sas2py run` | 🚧 stub |
| 5 | **Validator** — run each built step and reconcile its output against the reference SAS output | `sas2py validate` | 🚧 stub |
| 6 | **Debugger** — iterate on files that fail to run **or fail to reconcile** | `sas2py debug` | 🚧 stub |

Stages 4–6 are registered on the CLI but currently print "not implemented" and exit
non-zero. The Stage 3 translator ships a **temporary in-order run/debug driver**
that the Stage 4 orchestrator will later replace.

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

Stages 1–2 need no LLM. Stage 3 calls an **Azure-hosted Anthropic** `/messages`
endpoint. Non-secret settings live in [`config/config.yaml`](./config/config.yaml);
the **API key lives only in `.env`** (gitignored — never commit it):

```bash
cp .env.example .env
# then edit .env and set:
#   ANTHROPIC_AZURE_API_KEY=<your-key>
```

Confirm connectivity before translating (one minimal call; makes no changes):

```bash
python -m sas2py translate --smoke-test
# → smoke-test: OK · auth_header=x-api-key · model=claude-opus-4-7 · reply='OK'
```

The smoke test auto-discovers the working auth header (`api-key` vs `x-api-key`).
This deployment uses **`x-api-key`** and **rejects `temperature`**, so
`config.yaml` sets `auth_header: x-api-key` and `send_temperature: false`.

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

---

## 4. What each command produces

```
workspace/
├── output/
│   ├── inventory.json / inventory.md          # Stage 1: node inventory + human view
│   ├── graph.json / graph.mmd                 # Stage 2: lineage DAG + Mermaid overview
│   ├── context/<program>.md                   # Stage 2: per-program LLM context slices
│   └── translation_report.json / .md          # Stage 3: per-file run status
├── built/<codebase-name>/                     # Stage 3: the translated 1:1 mirror (deliverable)
│   └── …  one .py per .sas, non-.sas copied verbatim
└── work/                                       # the parquet WORK/libname store (intermediates)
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

# Stages 4–6 — registered but NOT yet implemented (print a message, exit non-zero)
python -m sas2py run       …   # Stage 4 — Orchestrator (DAG executor)
python -m sas2py validate  …   # Stage 5 — Validator (reconciliation)
python -m sas2py debug     …   # Stage 6 — Debugger (fix run/reconcile failures)
```

Each stage is also runnable directly as a module, e.g.
`python -m sas2py.stages.inventory …`, `python -m sas2py.stages.graph …`,
`python -m sas2py.stages.translator …`.

## 6. Run on your own codebase

```bash
python -m sas2py inventory --codebase-folder /path/to/your/sas --output-dir workspace/output
python -m sas2py graph     --codebase-folder /path/to/your/sas --output-dir workspace/output
python -m sas2py translate --codebase-folder /path/to/your/sas --output-dir workspace/output --built-dir workspace/built
```

Notes:
- Stages are ordered; run them in sequence (Stage 2 consumes Stage 1's
  `inventory.json`, Stage 3 consumes Stage 2's `graph.json` + context slices).
- External inputs referenced by the SAS (`infile`, `proc import datafile=…`) are
  resolved **relative to `--codebase-folder`**, so keep the data with the scripts
  (as in `examples/retail/raw/`) or pass absolute paths in the SAS.
- Keep `--output-dir` / `--built-dir` **outside** `--codebase-folder` (the mirror
  copies every non-`.sas` file verbatim).

## 7. Shared-state model (`CLAUDE.md` §4)

SAS global state (WORK library, libnames) is emulated explicitly: every
intermediate dataset is materialized under `workspace/work/` (parquet, with a
pickle fallback if `pyarrow` is unavailable). Each generated `.py` reads its inputs
via `datastore.load("<dataset_id>")` and writes outputs via
`datastore.save("<dataset_id>", df)`, so every file is independently runnable.

## 8. Tests

Offline; the LLM is faked, so tests **never call Azure**:

```bash
python -m pytest -q          # parsing, inventory, graph, translator, config, datastore
```

## 9. Conventions (`CLAUDE.md` §9)

Python 3.11+, pandas target, parquet intermediates, type hints everywhere,
NumPy-style docstrings, dataclasses for artifacts, **secrets in `.env` only**. Each
`built/` file keeps its original SAS as a header comment block (audit/traceability
— financial-sector work).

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
