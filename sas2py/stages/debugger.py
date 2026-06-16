"""Stage 6 — Debugger: fix steps that fail to run or fail to reconcile (CLAUDE.md §3.6).

Iterates, in processing-flow order, over files that fail to **run** *or* fail to
**reconcile**, with a per-file attempt limit. It is driven by **reconciliation
failures**, not merely runtime exceptions — a step that runs cleanly but does not
reconcile is a debugging target. Unresolved issues are reported clearly; a
non-reconciling file is **never** silently marked done (CLAUDE.md §2, §3.6, §11).

Consumes / produces
--------------------
- **Consumes:** :class:`~sas2py.models.ValidationReport`s (the failures),
  :class:`~sas2py.models.TranslationUnit`s, the structured diffs from
  :mod:`sas2py.reconcile`, the :class:`~sas2py.datastore.DataStore`, and an
  :class:`~sas2py.llm.client.LLMClient`.
- **Produces:** revised ``built/`` modules, updated ``TranslationUnit``s
  (``attempts``, ``notes``), and a :class:`DebugOutcome` per file.

Pipeline placement
-------------------
Sixth/last stage. Re-runs the orchestrator (§3.4) + validator (§3.5) on the unit
under repair to check whether an attempt reconciled.

SAS-specific concerns (CLAUDE.md §5)
------------------------------------
The diff ``kind`` points at the likely §5 cause and should steer the fix prompt:
e.g. a ``VALUE`` diff on a date column → epoch (1960) mismatch; a row-count diff in
a DATA step → dropped BY-group / ``FIRST.``/``LAST.`` or implicit ``OUTPUT`` error;
small last-digit numeric diffs → ROUND (half-away-from-zero) vs banker's rounding;
CHAR mismatches → trailing-blank/case handling. Never silently accept a lossy fix
(CLAUDE.md §11).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from sas2py.config import Config
from sas2py.datastore import DataStore
from sas2py.llm.client import LLMClient
from sas2py.models import TranslationUnit, ValidationReport


@dataclass
class DebugOutcome:
    """Result of attempting to repair one failing unit.

    Attributes
    ----------
    unit
        The (possibly revised) translation unit.
    resolved
        ``True`` only if a re-run reconciled within the attempt limit.
    attempts_used
        Number of debug iterations spent.
    final_report
        The last :class:`~sas2py.models.ValidationReport` produced.
    unresolved_reason
        Human-readable explanation when ``resolved`` is ``False`` (the §3.6
        "clearly report unresolved issues" requirement).
    history
        Per-attempt notes (what was changed and why), for audit.
    """

    unit: TranslationUnit
    resolved: bool
    attempts_used: int = 0
    final_report: ValidationReport | None = None
    unresolved_reason: str | None = None
    history: list[str] = field(default_factory=list)


def debug_unit(
    unit: TranslationUnit,
    report: ValidationReport,
    store: DataStore,
    llm: LLMClient,
    config: Config,
) -> DebugOutcome:
    """Iteratively repair a single failing unit until it reconciles or the limit hits.

    Each iteration: analyze the failure (runtime error or reconciliation diffs),
    prompt the LLM for a targeted fix informed by the §5 contract, rewrite the
    ``built/`` module, then re-run and re-validate.

    Parameters
    ----------
    unit
        The failing translation unit.
    report
        The validation report describing the failure (runtime vs reconciliation,
        with structured diffs).
    store
        Parquet store for re-running and re-reconciling.
    llm
        LLM client wrapper.
    config
        Resolved configuration (``attempts.per_file_limit``).

    Returns
    -------
    DebugOutcome
        Whether it was resolved, attempts used, and — if not — a clear reason.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.

    Notes
    -----
    Honors the per-file attempt limit and **never** marks a non-reconciling unit
    as done (CLAUDE.md §3.6, §11). Uses the diff ``kind`` to target the likely §5
    cause (epoch, missing values, FIRST./LAST., ROUND, CHAR padding).
    """
    raise NotImplementedError("# TODO(phase 5): diagnose -> fix -> re-run -> re-validate")


def debug_failures(
    failures: list[tuple[TranslationUnit, ValidationReport]],
    store: DataStore,
    llm: LLMClient,
    config: Config,
) -> list[DebugOutcome]:
    """Debug all failing units in processing-flow (topological) order.

    Processing earlier-in-flow failures first avoids wasting attempts on downstream
    units whose inputs are themselves wrong (CLAUDE.md §3.6).

    Parameters
    ----------
    failures
        Failing ``(unit, report)`` pairs.
    store
        Parquet store.
    llm
        LLM client wrapper.
    config
        Resolved configuration.

    Returns
    -------
    list[DebugOutcome]
        One outcome per failing unit, in the order processed.

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 5): order by flow, debug each, summarize")
