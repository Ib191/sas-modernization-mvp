"""Prompt templates and the SAS→pandas idiom guide (CLAUDE.md §5/§6).

This module is where the **translation contract is encoded as prompt text**. It
provides the system/instruction content and per-block templates that the
translator (§3.3) and debugger (§3.6) compose and pass to
:class:`~sas2py.llm.client.LLMClient`.

Pipeline placement
-------------------
Static knowledge consumed by the two LLM-backed stages. No model calls happen
here — this module only *builds strings*.

Status — DOCUMENTED PLACEHOLDER (filled in a later phase)
---------------------------------------------------------
Per CLAUDE.md §10, the full idiom guide is **not** written yet. :data:`IDIOM_GUIDE`
is an intentionally empty placeholder. When implemented (Phase 2), it must encode,
faithfully and with worked SAS→pandas examples, every item of the §5 translation
contract:

- **Epoch** — dates = days since 1960-01-01; datetimes = seconds since then; never
  assume 1970 (CLAUDE.md §5).
- **Missing values** — numeric ``.``/special missings sort smallest and propagate
  unlike NaN; character missing is blank (CLAUDE.md §5).
- **DATA step PDV semantics** — ``RETAIN``, ``LAG(n)``, BY-group ``FIRST.``/
  ``LAST.``, ``_N_``, implicit ``OUTPUT``, automatic retention of summed vars;
  iterate when vectorization breaks fidelity (CLAUDE.md §5).
- **ROUND** — half-away-from-zero with fuzzing, not banker's rounding (CLAUDE.md §5).
- **Character vars** — fixed-width, blank-padded; trailing blanks & case affect
  joins/compares (CLAUDE.md §5).
- **PROC SORT** — BY ordering, ``NODUPKEY``/``NODUP``, stability (CLAUDE.md §5).
- **Formats/informats** — incl. custom ``PROC FORMAT``/picture formats (CLAUDE.md §5).
- **Macro handling** — interplay with the §6 EXPAND/FUNCTION strategy.

It must also instruct the model to **flag ambiguous constructs** rather than pick a
lossy mapping (CLAUDE.md §11), and to read inputs / write outputs via the parquet
WORK store (§4) and preserve the original SAS as a header comment (§9).
"""

from __future__ import annotations

# OPEN QUESTION: format of the idiom guide — one monolithic system prompt vs. a
# composable set of per-construct snippets selected by the constructs a block
# actually uses (cheaper tokens, more targeted). Decide in Phase 2.

# Placeholder ONLY — do NOT author the full guide in Phase 0 (CLAUDE.md §10).
# This is the encoded §5 translation contract; see this module's docstring for the
# checklist it must cover.
IDIOM_GUIDE: str = ""  # TODO(phase 2): author the SAS→pandas idiom guide (§5/§6)


def build_translation_prompt(
    sas_block_text: str,
    *,
    context: str | None = None,
) -> str:
    """Compose the user prompt to translate a SAS block to pandas.

    Parameters
    ----------
    sas_block_text
        The SAS source to translate (a block or whole file).
    context
        Optional surrounding context (input/output dataset schemas from the
        inventory, WORK store I/O contract, macro context) to ground the model.

    Returns
    -------
    str
        The composed prompt. The §5 idiom guide is supplied separately as the
        ``system`` argument to :meth:`~sas2py.llm.client.LLMClient.complete`.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 2): compose translation prompt")


def build_debug_prompt(
    current_py: str,
    failure_summary: str,
    *,
    diffs: str | None = None,
) -> str:
    """Compose the user prompt to repair a failing translation (CLAUDE.md §3.6).

    Parameters
    ----------
    current_py
        The current (failing) generated Python module.
    failure_summary
        Runtime error text or reconciliation summary.
    diffs
        Optional rendered structured diffs pointing at the likely §5 cause (epoch,
        FIRST./LAST., ROUND, CHAR padding, …).

    Returns
    -------
    str
        The composed repair prompt.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 2): compose debug/repair prompt")
