"""Prompt templates and the SAS→pandas idiom guide (CLAUDE.md §5/§6).

This module encodes the **translation contract as prompt text**: the system guide
(:data:`IDIOM_GUIDE`) and the per-file templates the translator (§3.3) and debugger
(§3.6) compose and pass to :class:`~sas2py.llm.client.LLMClient`. No model calls
happen here — it only builds strings.

The guide covers the §5 semantics (1960 epoch, missing-value sort/propagation,
DATA-step PDV / RETAIN / BY FIRST.LAST, ROUND half-away-from-zero, CHAR padding),
the §6 macro strategy, and the datastore I/O convention (§4) that makes each
generated module independently runnable.
"""

from __future__ import annotations

# OPEN QUESTION: format of the idiom guide — one monolithic system prompt (used
# here, simplest and good enough for v1) vs. a composable set of per-construct
# snippets selected by the constructs a block actually uses (cheaper tokens, more
# targeted). Revisit if prompt size or fidelity becomes a problem.

IDIOM_GUIDE: str = """\
You are an expert SAS-to-Python translator. You convert SAS programs into runnable,
pandas-centric Python that is DATA-EQUIVALENT to the original SAS given the same
inputs. Output Python only — no prose, no explanation.

# Output contract
- Emit a single self-contained Python module.
- Import pandas as pd and import the datastore: `from sas2py import datastore`.
- Read every input dataset with `datastore.load("<dataset_id>")` and write every
  output dataset with `datastore.save("<dataset_id>", df)`. Use the EXACT dataset
  ids given in the context (e.g. "work.dm_sorted", "sdtm.dm", "file:raw/x.csv").
- Define `def run():` containing the transform, then end with:
      if __name__ == "__main__":
          run()
- Be idempotent and rely on NO global state other than the datastore (this
  emulates the SAS WORK/libname library across steps).
- Do not read or write files directly and do not call SAS; only use the datastore.

# Libraries — use ONLY consistent, classic libraries (to minimize risk)
- Allowed: `pandas`, `numpy`, and the Python standard library (e.g. math, re,
  datetime, decimal, itertools, functools, collections). Plus `sas2py.datastore`.
- FORBIDDEN: any other third-party package — no polars, dask, modin, pyspark,
  sqlalchemy, duckdb, requests, scipy, sklearn, openpyxl, etc. If you are tempted
  to reach for one, express the logic in pandas/numpy instead.
- Prefer simple, idiomatic, well-established pandas (merge, groupby, assign, loc,
  sort_values, vectorized ops). Avoid clever, fragile, or obscure constructs.

# Do NOT reproduce the SAS
- Output clean Python only. Do NOT include the original SAS, SAS code as comments,
  or step-id markers (e.g. "# dm::b1 ..."). A provenance header is added by the
  tooling, so your module must contain no SAS text. Keep comments minimal and
  Pythonic (explain non-obvious logic only).

# SAS semantics you MUST preserve (the translation contract)
- EPOCH: SAS dates = days since 1960-01-01; datetimes = seconds since
  1960-01-01T00:00:00. NEVER assume the 1970 Unix epoch. Convert with an explicit
  1960 offset when materializing temporal values.
- MISSING VALUES: numeric missing (.) and special missings (.A-.Z) sort as the
  SMALLEST values and propagate through arithmetic differently from NaN; character
  missing is the blank/empty string. Preserve these in comparisons, joins and
  BY-sorting.
- DATA STEP = sequential, row-by-row over the PDV. Honor RETAIN, LAG(n), BY-group
  FIRST./LAST., _N_, implicit OUTPUT, and automatic retention of summed variables.
  Vectorized pandas does NOT reproduce these by default — when a construct needs
  row-state, iterate explicitly (accept the speed cost over a wrong result).
- ROUND: SAS ROUND is half-away-from-zero with fuzzing, NOT Python banker's
  rounding. Implement away-from-zero rounding.
- CHARACTER VARS: fixed-width, blank-padded; trailing blanks and case affect
  joins/compares. Be deliberate about strip/pad.
- PROC SORT: respect BY ordering, NODUPKEY/NODUP, and stability.
- FORMATS/INFORMATS: custom PROC FORMAT / picture formats affect parsing and
  output representation.

# Macros (CLAUDE.md §6)
- A FUNCTION-like macro (no compile-time code generation) becomes a Python
  function. A code-generating macro (%do loops, heavy &var text substitution)
  should already be inlined in the SAS you are given; translate the resulting code.

# When unsure
- If a construct is genuinely ambiguous, pick the most faithful runnable mapping
  and leave a `# FLAG:` comment describing the risk — do NOT silently drop logic.

# This phase's priority
- The script must RUN without raising given its declared inputs. Output-value
  correctness is validated in a later phase. Prefer a runnable, faithful module.
"""


def build_system_guide(global_lessons: str | None = None) -> str:
    """Return the system idiom guide, optionally augmented with global lessons.

    The Stage 5 feedback loop (:mod:`sas2py.stages.feedback`) writes cross-cutting
    lessons learned from reconciling a previous run's output against the reference
    SAS. When present, they are appended to :data:`IDIOM_GUIDE` so every program in
    the next ``translate`` run benefits (CLAUDE.md §2 reconciliation goal).

    Parameters
    ----------
    global_lessons
        Rendered global lessons text, or ``None``/empty on a first run (no-op).

    Returns
    -------
    str
        The system prompt to pass as ``system`` to the LLM client.
    """
    if not global_lessons or not global_lessons.strip():
        return IDIOM_GUIDE
    return (
        IDIOM_GUIDE
        + "\n\n# Lessons learned from previous runs (apply these to match the "
        "reference output exactly)\n"
        "The following action points come from reconciling a prior run against the "
        "reference SAS output. Honor them — they cover both correctness (analytic) "
        "and exact presentation (aesthetic: row/column order, dtypes).\n\n"
        + global_lessons.strip()
        + "\n"
    )


def build_translation_prompt(
    sas_block_text: str,
    *,
    context: str | None = None,
) -> str:
    """Compose the user prompt to translate a SAS file to a pandas module.

    Parameters
    ----------
    sas_block_text
        The SAS source to translate (a whole file).
    context
        The program's lineage context slice (dataset ids + schemas, upstream
        producers, downstream consumers, called macros) — see
        :mod:`sas2py.stages.graph`.

    Returns
    -------
    str
        The composed user prompt. :data:`IDIOM_GUIDE` is passed separately as the
        ``system`` argument to :meth:`~sas2py.llm.client.LLMClient.complete`.
    """
    parts: list[str] = []
    if context:
        parts.append(
            "## Lineage context (dataset ids, schemas, producers/consumers)\n"
            f"{context.strip()}\n"
        )
    parts.append(
        "## SAS source to translate\n"
        "Translate the following SAS into one runnable pandas Python module that "
        "obeys the output contract and SAS-semantics rules from the system guide. "
        "Wire reads/writes to the dataset ids shown in the context. Return ONLY "
        "Python code.\n\n"
        "```sas\n"
        f"{sas_block_text.rstrip()}\n"
        "```"
    )
    return "\n".join(parts)


def build_debug_prompt(
    current_py: str,
    failure_summary: str,
    *,
    original_sas: str | None = None,
    context: str | None = None,
    diffs: str | None = None,
) -> str:
    """Compose the user prompt to repair a translation that fails to RUN (§3.6).

    Parameters
    ----------
    current_py
        The current (failing) generated Python module.
    failure_summary
        Captured runtime traceback (this phase fixes runtime errors only).
    original_sas
        The original SAS, so intended semantics are preserved while fixing.
    context
        The lineage context slice (dataset ids / schemas).
    diffs
        Optional rendered structured diffs (reserved for the reconciliation phase;
        unused while only fixing runtime errors).

    Returns
    -------
    str
        The composed repair prompt; the idiom guide is supplied as ``system``.
    """
    parts: list[str] = [
        "The Python module below FAILED TO RUN. Fix ONLY the runtime error so the "
        "module runs to completion, preserving the intended SAS semantics. Return "
        "ONLY the corrected, complete Python module.",
        f"\n## Runtime traceback\n```\n{failure_summary.strip()}\n```",
        f"\n## Current Python\n```python\n{current_py.rstrip()}\n```",
    ]
    if original_sas:
        parts.append(f"\n## Original SAS (intended behavior)\n```sas\n{original_sas.rstrip()}\n```")
    if context:
        parts.append(f"\n## Lineage context\n{context.strip()}")
    if diffs:
        parts.append(f"\n## Diffs\n{diffs.strip()}")
    return "\n".join(parts)
