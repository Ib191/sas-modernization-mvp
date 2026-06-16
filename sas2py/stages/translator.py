"""Stage 3 — Translator: SAS → runnable pandas Python, LLM-assisted (CLAUDE.md §3.3).

Translates each ``.sas`` file into a runnable pandas ``.py`` that reads its inputs
from and writes its outputs to the parquet WORK/libname store (§4), mirroring the
source tree 1:1 (``built/`` mirrors ``sas_src/``). The original SAS is preserved as
a header comment block in each output file (audit/traceability — CLAUDE.md §9).

Consumes / produces
--------------------
- **Consumes:** the :class:`~sas2py.models.Inventory`, the
  :class:`~sas2py.models.DependencyGraph`, the SAS source text, the macro
  strategies (§6), and an :class:`~sas2py.llm.client.LLMClient`.
- **Produces:** ``built/**/*.py`` files and :class:`~sas2py.models.TranslationUnit`
  records (status/sha) folded into the :class:`~sas2py.models.Manifest`.

Pipeline placement
-------------------
Third stage. The generated code is executed by the orchestrator (§3.4) and judged
by the validator (§3.5).

SAS semantics the generated code MUST honor (CLAUDE.md §5 — the translation contract)
-------------------------------------------------------------------------------------
This is the single largest source of silent non-equivalence. The translator's
prompt and post-processing must enforce, per §5:

- **Epoch** — SAS dates = days since 1960-01-01; datetimes = seconds since then.
  Never assume 1970.
- **Missing values** — numeric ``.``/special missings sort smallest and propagate
  through arithmetic differently from NaN; character missing is blank.
- **DATA step = sequential row-by-row over the PDV** — honor ``RETAIN``,
  ``LAG(n)``, BY-group ``FIRST.``/``LAST.``, ``_N_``, implicit ``OUTPUT``, and
  automatic retention of summed variables. Vectorized pandas does not reproduce
  these by default; iterate when fidelity demands it (accept the speed cost).
- **ROUND** — half-away-from-zero with fuzzing, not banker's rounding.
- **Character vars** — fixed-width, blank-padded; trailing blanks & case affect
  joins/compares.
- **PROC SORT** — BY ordering, ``NODUPKEY``/``NODUP``, stability.
- **Formats/informats** — incl. custom ``PROC FORMAT``/picture formats.
- **Macro layer** — handled by the §6 pass before this stage; FUNCTION-strategy
  macros become Python functions, EXPAND macros are already inlined.

Ambiguous constructs are **flagged**, never silently mapped to a lossy form
(CLAUDE.md §11) — recorded in :attr:`~sas2py.models.TranslationUnit.notes`.
"""

from __future__ import annotations

from pathlib import Path

from sas2py.config import Config
from sas2py.llm.client import LLMClient
from sas2py.models import DependencyGraph, Inventory, TranslationUnit


def translate_file(
    sas_file: Path,
    inventory: Inventory,
    graph: DependencyGraph,
    llm: LLMClient,
    config: Config,
) -> TranslationUnit:
    """Translate one ``.sas`` file to a runnable pandas ``.py`` under ``built/``.

    Parameters
    ----------
    sas_file
        Source file path (relative to ``sas_src/``).
    inventory
        Lineage inventory providing the file's blocks, dataset schemas, and macro
        context.
    graph
        Dependency graph, used to know each step's input/output datasets in the
        WORK store (§4) so the generated I/O reads/writes the right parquet files.
    llm
        LLM client wrapper (key from ``.env``).
    config
        Resolved configuration (model, target library, paths).

    Returns
    -------
    TranslationUnit
        Record of the translation (paths, status, ``source_sha``, notes/flags).

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    The generated module must (a) embed the original SAS as a header comment
    (CLAUDE.md §9), (b) read inputs/write outputs via :mod:`sas2py.datastore`
    (§4), and (c) honor every applicable §5 semantic. Flag — do not guess —
    ambiguous constructs (CLAUDE.md §11).
    """
    raise NotImplementedError("# TODO(phase 2): build prompt, call LLM, emit module")


def translate_all(
    inventory: Inventory,
    graph: DependencyGraph,
    llm: LLMClient,
    config: Config,
    *,
    only: list[Path] | None = None,
    force: bool = False,
) -> list[TranslationUnit]:
    """Translate all (or selected) source files, cache-aware.

    Skips files whose ``source_sha`` is unchanged and already validated/locked in
    the manifest, unless ``force`` is set (CLAUDE.md §9: deterministic, cache-aware
    re-runs; §7: lock-once-validated).

    Parameters
    ----------
    inventory
        Lineage inventory.
    graph
        Dependency graph.
    llm
        LLM client wrapper.
    config
        Resolved configuration.
    only
        Optional subset of source files to translate; ``None`` means all.
    force
        Re-translate even cached/locked units.

    Returns
    -------
    list[TranslationUnit]
        One unit per processed file.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 2): iterate files, honor cache/lock")


def render_module(
    sas_file: Path,
    original_sas: str,
    body: str,
) -> str:
    """Assemble the final ``.py`` text: SAS header comment + generated body.

    Parameters
    ----------
    sas_file
        Source path (for the header).
    original_sas
        Verbatim original SAS, embedded as a header comment block for audit
        (CLAUDE.md §9).
    body
        The generated pandas code body.

    Returns
    -------
    str
        Complete module source ready to write under ``built/``.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 2): header comment + body assembly")
