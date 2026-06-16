# sas2py — SAS-to-Python (pandas) Transpiler

Ingests an **arbitrary** SAS codebase (a folder of `.sas` scripts) and emits a 1:1
mirror in **Python (pandas-centric)** such that, given the same input data, the
generated Python produces **data-equivalent** output to the original SAS.

> **Read [`CLAUDE.md`](./CLAUDE.md) first.** It is the durable source of truth for
> the architecture, the translation contract (§5), and conventions. This README is
> a short orientation; `CLAUDE.md` governs.

## Success criterion

"Runs without error" is **not** success. **Success is reconciliation**: each
translated step's output must match the reference SAS output within defined
tolerances (same rows, same columns, compatible dtypes, equal values within float
tolerance, order-insensitive). See `CLAUDE.md` §2.

## The six-stage pipeline (`CLAUDE.md` §3)

1. **Inventory** — parse `sas_src/`, build a *lineage* inventory of blocks and the
   datasets / macro vars each consumes and produces → `output/inventory.json`.
2. **Graph** — build a **dataset-level** dependency DAG → `output/graph.json` +
   `output/graph.mmd`.
3. **Translator** — LLM-assisted SAS → pandas, one `.py` per `.sas`, honoring the
   §5 translation contract; original SAS preserved as a header comment.
4. **Orchestrator** — DAG executor over `graph.json`: topological order, partial
   runs, independent-branch parallelism.
5. **Validator** — run each built step and reconcile its output against the
   reference SAS output (`expected/`).
6. **Debugger** — iterate on files that fail to run **or fail to reconcile**, with
   a per-file attempt limit.

## Shared-state model (`CLAUDE.md` §4)

SAS global state (WORK library, libnames, macro vars) is emulated explicitly:
intermediate datasets are materialized to **parquet** in `workspace/work/`. Each
translated script reads its inputs from and writes its outputs to this store,
making every file independently runnable, debuggable, and reconcilable.

## Repository layout (`CLAUDE.md` §8)

```
sas2py/        the transpiler engine (installable package)
  parsing/     tokenizer, block extraction, macro strategy
  stages/      inventory, graph, translator, orchestrator, validator, debugger
  llm/         LLM client wrapper + SAS→pandas prompt/idiom guide
config/        config.yaml (non-secret: model, tolerances, attempt limits, paths)
workspace/     runtime I/O for a given codebase (gitignored)
  sas_src/ input/ expected/ built/ work/ output/
```

## Status

**Phase 0 — scaffold / spec only.** Every module is stubbed with type-hinted
signatures and NumPy-style docstrings; bodies `raise NotImplementedError`. The
only concrete code is the `models.py` data contracts (`CLAUDE.md` §7). No stage
logic is implemented yet (`CLAUDE.md` §10).

## Quickstart (once implemented)

```bash
conda activate sas
pip install -e ".[dev]"
cp .env.example .env          # then add your ANTHROPIC_API_KEY
# Place your SAS under workspace/sas_src/, inputs under workspace/input/,
# and reference outputs under workspace/expected/.
sas2py inventory              # stage 1
sas2py graph                  # stage 2
sas2py translate              # stage 3
sas2py run                    # stage 4 (orchestrate)
sas2py validate               # stage 5
sas2py debug                  # stage 6
# or: sas2py all
```

## Conventions (`CLAUDE.md` §9)

Python 3.11+, pandas target, parquet intermediates, type hints everywhere,
NumPy-style docstrings, dataclasses for artifacts, secrets in `.env` only. Each
`built/` file keeps its original SAS as a header comment block (audit/traceability
— financial-sector work).
