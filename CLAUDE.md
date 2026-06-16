# CLAUDE.md — SAS-to-Python Transpiler

> Durable context for this repository. Read this fully before acting on any task.

## 1. What this project is

A pipeline that ingests an **arbitrary** SAS codebase (a folder of `.sas` scripts)
and emits a mirror of it in **Python (pandas-centric)** such that, given the same
input data, the generated Python produces **data-equivalent output** to the
original SAS.

The codebase is mirrored 1:1: `workspace/built/` reproduces the folder structure of
`workspace/sas_src/`, one `.py` per `.sas`.

## 2. The non-negotiable success criterion

**"Runs without error" is NOT success. Success is RECONCILIATION.**

Each translated step's output dataset must match the reference SAS output within
defined tolerances: same row set, same column set, compatible dtypes, equal values
(float comparison within tolerance), order-insensitive. Validation is a
**first-class stage**, and the debugger is driven by **reconciliation failures**,
not merely runtime exceptions. A DATA step that silently drops a BY-group runs
perfectly and is still wrong.

## 3. Architecture — six stages

Strict pipeline order; each stage consumes the artifacts of the prior ones.

1. **Inventory** — recursively parse `sas_src/`, identify elementary blocks
   (PROGRAM, DATA step, PROC, MACRO def, MACRO call, `%INCLUDE`, dataset refs).
   Crucially, this is a **lineage** inventory: each block records the datasets and
   macro variables it *consumes* and *produces*, with columns where statically
   inferable. → `output/inventory.json`
2. **Graph** — build a **dataset-level** dependency DAG (not file-level; two files
   can be the same "depth" yet one depends on the other's WORK dataset). Stored as
   JSON, rendered to Mermaid for humans. → `output/graph.json`, `output/graph.mmd`
3. **Translator** — given folder structure + inventory + graph, translate each
   `.sas` to a runnable pandas `.py`, LLM-assisted, respecting §5 and §6. The
   original SAS is preserved as a header comment block in each output file.
4. **Orchestrator** — a **DAG executor over `graph.json`** (not an LLM-written
   linear script): runs nodes in topological order, supports partial runs and
   independent-branch parallelism, with per-node logging.
5. **Validator** — runs each built step against input data and compares its output
   to the reference SAS output per §2. Emits per-step `ValidationReport`s.
6. **Debugger** — for files that fail to run **or fail to reconcile**, iterate in
   processing-flow order with a per-file attempt limit. Clearly report unresolved
   issues; never silently mark a non-reconciling file as done.

## 4. Shared-state / library model

SAS shares global state across steps and files: the WORK library, assigned
libnames, and macro variables persist. We emulate this **explicitly**: intermediate
datasets are materialized to **parquet** in `workspace/work/` (the WORK/libname
store). Each translated script **reads its inputs from** and **writes its outputs
to** this store. This is what makes every file independently runnable, debuggable,
and reconcilable, and makes the data contracts between steps explicit.

## 5. SAS semantics that MUST be respected (the translation contract)

The single largest source of silent non-equivalence. Every translation honors:

- **Epoch.** SAS dates = days since **1960-01-01**; datetimes = seconds since
  1960-01-01T00:00:00. **Never assume 1970.**
- **Missing values.** Numeric missing `.` (and special missings `.A`–`.Z`) sort as
  the **smallest** value and propagate through arithmetic differently from NaN;
  character missing is the blank/empty string. This affects comparisons, joins,
  and BY-sorting.
- **DATA step = sequential, row-by-row over the PDV.** Honor `RETAIN`, `LAG(n)`,
  BY-group `FIRST.`/`LAST.`, `_N_`, implicit `OUTPUT`, and automatic retention of
  summed variables. Vectorized pandas does **not** reproduce these by default —
  translate with explicit semantics, and iterate when fidelity demands it (accept
  the speed cost over a wrong result).
- **ROUND.** SAS uses round-half-away-from-zero with fuzzing — not Python's
  banker's rounding.
- **Character vars** are fixed-width and blank-padded; trailing blanks and case
  sensitivity affect joins/compares.
- **PROC SORT** — BY ordering, `NODUPKEY`/`NODUP`, stability.
- **Formats/informats** (incl. custom `PROC FORMAT`, picture formats) affect both
  parsing and output representation.
- **Macro layer is compile-time text substitution** — `%let`, `&var.` resolution,
  `%do` loops that *generate code*, `CALL SYMPUT`/`SYMGET` bridging compile-time
  and run-time.

## 6. Macro strategy

The codebase is arbitrary, so macros are first-class. A **macro-resolution pass
precedes translation**, and each macro is handled by one of two paths:

- **(a) Expand / inline** before translation — the default for code-generating
  macros, `%do` loops, and heavy `&var.` text substitution.
- **(b) Translate to a parameterized Python function** — for clean, function-like
  macros with no compile-time code generation.

Macro-heavy scripts are flagged for review.

## 7. Data contracts (artifacts — defined in `models.py`)

Define these as dataclasses (fields + types + docstrings):

- `SourceFile` — path, sha256 (for translation caching), kind.
- `Block` / `InventoryItem` — kind (PROGRAM | DATA_STEP | PROC | MACRO_DEF |
  MACRO_CALL | INCLUDE), source file, line span, name, consumed/produced refs.
- `Column` — name, sas_type (NUM | CHAR), length, format.
- `Dataset` — libname, name, `list[Column]` (where inferable), producer, consumers.
- `MacroDef` — name, params, body, strategy (EXPAND | FUNCTION), callers.
- `MacroVar` — name, value/source (LET | SYMPUT).
- `DependencyGraph` — nodes, edges (each edge labeled with the dataset/macrovar it
  flows), `topo_order()`, `to_mermaid()`.
- `TranslationUnit` — sas_file, py_file, status, source_sha.
- `ValidationReport` — unit, passed (bool), metrics, diffs.
- `Manifest` — units, statuses (translated | validated | failed), **lock-once-
  validated** flags, source hashes for cache-aware re-runs.

## 8. Repo layout

```
repo/
├── CLAUDE.md
├── README.md
├── pyproject.toml
├── .env.example                 # placeholder keys only; real .env is gitignored
├── config/
│   └── config.yaml              # NON-secret: model, target lib, tolerances, attempt limits, paths
├── sas2py/                      # the transpiler engine (installable package)
│   ├── __init__.py
│   ├── cli.py                   # entry point; wires the six stages
│   ├── config.py                # config + secret loading (.env)
│   ├── models.py                # data contracts (§7)
│   ├── datastore.py             # parquet-backed WORK/libname emulation (§4)
│   ├── reconcile.py             # dataset equivalence comparison (§2)
│   ├── parsing/
│   │   ├── __init__.py
│   │   ├── tokenizer.py
│   │   ├── blocks.py            # PROC / DATA / MACRO / %INCLUDE extraction
│   │   └── macros.py            # macro detection + expansion strategy (§6)
│   ├── stages/
│   │   ├── __init__.py
│   │   ├── inventory.py
│   │   ├── graph.py
│   │   ├── translator.py
│   │   ├── orchestrator.py
│   │   ├── validator.py
│   │   └── debugger.py
│   └── llm/
│       ├── __init__.py
│       ├── client.py            # LLM API wrapper (key from .env)
│       └── prompts.py           # SAS→pandas idiom guide lives here (filled in a later phase)
└── workspace/                   # runtime I/O for a given codebase (gitignored)
    ├── sas_src/                 # input SAS (read-only)
    ├── input/                   # input datasets the SAS consumes
    ├── expected/                # reference SAS output datasets = reconciliation truth
    ├── built/                   # translated Python, mirrors sas_src/
    ├── work/                    # parquet intermediates produced by the Python run
    └── output/                  # inventory.json, graph.(json|mmd), manifest.json, validation/
```

`built/` and `output/` may be promoted to top-level if a single-project layout is
preferred — keep them grouped under `workspace/` by default.

## 9. Tech stack & conventions

- **Python 3.11+.** **pandas** is the canonical target library. DuckDB is an
  optional, documented consideration for `PROC SQL`-heavy translation — not
  required for v1.
- **Parquet** for all intermediates.
- **Config** in `config/config.yaml` (model name, tolerances, attempt limits,
  paths). **Secrets in `.env`** (gitignored) — NEVER in `config/`, never committed.
- LLM access is wrapped in `llm/client.py`; prompt templates incl. the idiom guide
  live in `llm/prompts.py`.
- Type hints everywhere; **NumPy-style docstrings**; dataclasses for artifacts;
  pure functions where practical; structured logging; deterministic, cache-aware
  re-runs.
- Every `built/` file keeps a **slim provenance header** (source `.sas` path,
  program/step node ids, source **sha256**, generated-at) linking it to its
  original SAS for traceability/audit (financial-sector work). The verbatim SAS is
  **not** embedded — the `.sas` source remains the system of record — and the
  generated body must contain no SAS text or step-id markers.
- Generated modules use **only consistent, classic libraries**: `pandas`, `numpy`,
  and the Python standard library (plus `sas2py.datastore`). Other third-party
  packages are rejected by a translator-side import allowlist + pre-run syntax
  check, which feed the repair loop — minimizing runtime risk.

## 10. Development workflow

Phase-by-phase. **Specify first, implement later.**

- **Current phase — SCAFFOLD / SPEC ONLY.** Create the structure and stub every
  module: module docstrings, fully type-hinted signatures, detailed NumPy-style
  docstrings (including the SAS-specific concerns each unit must handle, with a
  pointer to §5), and `raise NotImplementedError` bodies tagged
  `# TODO(phase N): ...`. **No business logic.**
  - Exception: the §7 data-model dataclasses are defined concretely (fields +
    types) — they are the cross-stage contracts and count as specification.
  - Record genuine design forks as `# OPEN QUESTION: ...` comments — do not guess.

## 11. Guardrails

- Do not implement stage logic during the scaffold phase.
- Do not invent sample SAS files or fake data.
- Do not put secrets in `config/`; do not commit `.env`. `.env.example` carries
  placeholders only.
- When a SAS construct's translation is ambiguous, **flag it** — never silently
  pick a lossy mapping.

## 12. Python interpreter

- The python interpreter to use is the following one: conda activate sas