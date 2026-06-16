"""Cross-stage data contracts for the SAS-to-Python transpiler.

This module is the *spine* of the six-stage pipeline (CLAUDE.md §3): every stage
consumes and/or produces the dataclasses defined here, and the on-disk artifacts
(``inventory.json``, ``graph.json``, ``manifest.json``, validation reports) are
serializations of these types.

Status
------
- **Stage 1 (inventory) contracts are implemented and exercised** — the node
  dataclasses below serialize to the exact ``inventory.json`` shape and back the
  ``inventory.md`` view.
- The Stage 2–6 contracts (graph / translation / validation / manifest) remain
  thin specifications; their owning stages are still stubs.

SAS-specific concerns encoded here
----------------------------------
- ``DatasetNode`` carries an explicit ``libref`` so WORK/libname shared state is
  modelled, not assumed (CLAUDE.md §4); unqualified refs default to ``work``.
- ``ColumnNode.dtype`` uses a small, SAS-aware vocabulary so date/datetime columns
  (1960 epoch concerns, CLAUDE.md §5) are distinguishable downstream.
- Every node carries ``flags`` so an un-classifiable construct is surfaced, never
  silently mis-parsed (CLAUDE.md §11).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, ClassVar

# ===========================================================================
# Stage 1 — Inventory node contracts (CLAUDE.md §3.1)
# ===========================================================================
# The inventory is a flat list of mixed-kind nodes (filter by ``kind``). Each
# node dataclass below maps to one object in ``inventory.json``'s ``nodes`` array;
# serialization lives in ``stages/inventory.py`` so these stay pure data.

# Controlled vocabularies (kept as module constants rather than enums so the
# serialized JSON is plain strings and validation stays in one place).
FLAG_VOCABULARY: tuple[str, ...] = (
    "io_undetermined",
    "schema_unreadable",
    "undefined_macro",
    "dynamic_codegen",
    "encoding_fallback",
)
DTYPE_VOCABULARY: tuple[str, ...] = (
    "string",
    "integer",
    "float",
    "date",
    "datetime",
    "boolean",
)
ROLE_VOCABULARY: tuple[str, ...] = ("input", "output", "intermediate", "unknown")


@dataclass
class SourceSpan:
    """Location of a code-bearing node within its source file.

    Attributes
    ----------
    relative_path
        Path of the ``.sas`` file relative to the codebase root (POSIX slashes).
    span
        1-based inclusive ``(start_line, end_line)``.
    line_count
        ``end_line - start_line + 1``.
    text
        Raw original block text. Present for ``proc`` and ``macro`` nodes (the
        translator consumes it); ``None`` for ``program`` nodes (the whole file is
        their source).
    """

    relative_path: str
    span: tuple[int, int]
    line_count: int
    text: str | None = None


@dataclass
class MacroCall:
    """A macro invocation recorded on the calling program (CLAUDE.md §3.1 calls[]).

    Attributes
    ----------
    name
        Invoked macro name (without ``%``).
    macro_id
        ``macro::<name>`` if that macro is defined in the codebase, else ``None``
        (and the program is flagged ``undefined_macro``).
    line
        1-based line of the call site.
    """

    name: str
    macro_id: str | None
    line: int


@dataclass
class MacroParam:
    """A single macro parameter.

    Attributes
    ----------
    name
        Parameter name (without ``&``).
    default
        Default value text for keyword params; ``None`` for positional params.
    """

    name: str
    default: str | None = None


@dataclass
class DataRef:
    """A dataset reference consumed/produced by a step (CLAUDE.md §3.1 reads/writes).

    Attributes
    ----------
    dataset_id
        Id of the referenced :class:`DatasetNode` (``<libref>.<name>`` or
        ``file:<path>``).
    columns
        ``None`` for a whole-dataset reference (the common case); a list of column
        names for a column-scoped reference.
    """

    dataset_id: str
    columns: list[str] | None = None


@dataclass
class ProgramNode:
    """One parsed ``.sas`` file (CLAUDE.md §3.1, ``kind="program"``).

    Attributes
    ----------
    id
        ``PROGRAM:<stem>`` (disambiguated by path on stem collision).
    source
        File span (no ``text`` — the file itself is the source).
    calls
        Macro invocations made at the program's top level (outside any
        ``%macro``…``%mend``).
    flags
        Subset of :data:`FLAG_VOCABULARY` (e.g. ``undefined_macro``,
        ``encoding_fallback``).
    """

    kind: ClassVar[str] = "program"

    id: str
    source: SourceSpan
    calls: list[MacroCall] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


@dataclass
class ProcNode:
    """One DATA step or PROC block at a program's top level (``kind="proc"``).

    Attributes
    ----------
    id
        ``<program_key>::b<i>`` (1-based block index within the program).
    program
        Owning ``PROGRAM:<...>`` id.
    proc_kind
        ``"data"`` or ``"proc"``.
    proc_name
        Procedure name (``sort``/``sql``/``import``/…) for PROC blocks; ``None``
        for DATA steps.
    source
        Block span including raw ``text`` (consumed by the translator).
    reads, writes
        Dataset references the step consumes / produces (CLAUDE.md §3.1) — the raw
        material the graph stage turns into edges, and the basis of the dataset
        node set.
    flags
        e.g. ``dynamic_codegen`` when a dataset name is macro-generated and cannot
        be resolved statically.
    """

    kind: ClassVar[str] = "proc"

    id: str
    program: str
    proc_kind: str
    proc_name: str | None
    source: SourceSpan
    reads: list[DataRef] = field(default_factory=list)
    writes: list[DataRef] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


@dataclass
class MacroNode:
    """A ``%macro`` definition (CLAUDE.md §3.1/§6, ``kind="macro"``).

    Attributes
    ----------
    id
        ``macro::<name>``.
    program
        ``PROGRAM:<...>`` id of the defining file.
    params
        Ordered parameter list (positional then keyword).
    reads_globals, writes_globals
        Macro variables the body reads (``&var``) / writes (``%global``,
        ``call symput``) — the compile/run-time bridge of CLAUDE.md §5.
    source
        Definition span including raw ``text``.
    flags
        e.g. ``dynamic_codegen`` for code-generating macros (``%do`` loops,
        ``call execute``).
    """

    kind: ClassVar[str] = "macro"

    id: str
    program: str
    params: list[MacroParam] = field(default_factory=list)
    reads_globals: list[str] = field(default_factory=list)
    writes_globals: list[str] = field(default_factory=list)
    source: SourceSpan | None = None
    flags: list[str] = field(default_factory=list)


@dataclass
class DatasetNode:
    """A referenced SAS dataset or external file (``kind="dataset"``).

    The dataset node set is exactly the deduplicated set of references made across
    the whole codebase (CLAUDE.md §3.1, reference-driven detection).

    Attributes
    ----------
    id
        ``<libref>.<name>`` for SAS datasets (``work`` default) or ``file:<path>``
        for external files.
    ref_type
        ``"sas_dataset"`` or ``"external_file"``.
    role
        Aggregated across the codebase: ``input`` (only read), ``output`` (only
        written), ``intermediate`` (both), or ``unknown``.
    libref, name
        Explicit for SAS datasets; both ``None`` for external files.
    physical_path
        Located file path relative to the codebase root, else ``None``.
    columns_status
        ``"known"`` or ``"unknown"`` (serialized as ``columns.status``).
    column_ids
        Ids of the :class:`ColumnNode`\\ s for this dataset (empty when unknown).
    flags
        e.g. ``schema_unreadable`` when no physical schema could be read.
    """

    kind: ClassVar[str] = "dataset"

    id: str
    ref_type: str
    role: str
    libref: str | None
    name: str | None
    physical_path: str | None = None
    columns_status: str = "unknown"
    column_ids: list[str] = field(default_factory=list)
    flags: list[str] = field(default_factory=list)


@dataclass
class ColumnNode:
    """A column inferred from a dataset's physical file (``kind="column"``).

    Attributes
    ----------
    id
        ``<dataset_id>.<column>``.
    dataset_id
        Owning :class:`DatasetNode` id.
    name
        Column name as found in the physical file.
    dtype
        One of :data:`DTYPE_VOCABULARY`.
    nullable
        Whether the sampled values include a missing value.
    label
        Column label when available (e.g. from a ``.sas7bdat``); else ``None``.
    position
        0-based ordinal position in the file.
    flags
        Reserved; usually empty for columns.
    """

    kind: ClassVar[str] = "column"

    id: str
    dataset_id: str
    name: str
    dtype: str
    nullable: bool
    position: int
    label: str | None = None
    flags: list[str] = field(default_factory=list)


@dataclass
class InventoryStats:
    """Summary counts for ``inventory.json``'s ``stats`` block.

    ``flagged`` is the number of nodes carrying a non-empty ``flags`` list.
    """

    programs: int = 0
    procs: int = 0
    macros: int = 0
    datasets: int = 0
    columns: int = 0
    flagged: int = 0


@dataclass
class Inventory:
    """The full Stage 1 artifact (CLAUDE.md §3.1).

    Holds the node set as typed lists (for convenient per-program slicing and
    rendering) plus the metadata needed to emit the canonical ``inventory.json``.
    Serialization to/from the flat ``nodes`` array lives in
    :mod:`sas2py.stages.inventory`.

    Attributes
    ----------
    schema_version
        Schema version of the emitted JSON (``"1.0"``).
    codebase_folder
        Name of the parsed codebase root.
    generated_at
        ISO-8601 UTC timestamp.
    stats
        Summary counts.
    programs, procs, macros, datasets, columns
        The node set, grouped by kind.
    """

    schema_version: str = "1.0"
    codebase_folder: str = ""
    generated_at: str = ""
    stats: InventoryStats = field(default_factory=InventoryStats)
    programs: list[ProgramNode] = field(default_factory=list)
    procs: list[ProcNode] = field(default_factory=list)
    macros: list[MacroNode] = field(default_factory=list)
    datasets: list[DatasetNode] = field(default_factory=list)
    columns: list[ColumnNode] = field(default_factory=list)


# ===========================================================================
# Stage 2–6 contracts (still specifications; owning stages remain stubs)
# ===========================================================================


class EdgeKind(str, Enum):
    """What flows along a dependency edge (CLAUDE.md §3.2)."""

    DATASET = "DATASET"
    MACROVAR = "MACROVAR"


class DiffKind(str, Enum):
    """Dimension along which actual output diverges from expected (CLAUDE.md §2)."""

    ROW_COUNT = "ROW_COUNT"
    MISSING_ROWS = "MISSING_ROWS"
    EXTRA_ROWS = "EXTRA_ROWS"
    COLUMN_SET = "COLUMN_SET"
    DTYPE = "DTYPE"
    VALUE = "VALUE"


class TranslationStatus(str, Enum):
    """Lifecycle state of a translation unit / manifest entry (CLAUDE.md §7)."""

    PENDING = "PENDING"
    TRANSLATED = "TRANSLATED"
    VALIDATED = "VALIDATED"
    FAILED = "FAILED"


@dataclass(frozen=True)
class DatasetRef:
    """A fully qualified ``libname.name`` dataset reference (CLAUDE.md §4).

    Used by the datastore/reconcile layers; unqualified references resolve to
    ``WORK``.
    """

    libname: str
    name: str


@dataclass
class GraphNode:
    """A node in the dataset-level dependency DAG (CLAUDE.md §3.2)."""

    node_id: str
    label: str
    produces: list[DatasetRef] = field(default_factory=list)
    consumes: list[DatasetRef] = field(default_factory=list)
    relative_path: str | None = None
    block_id: str | None = None


@dataclass
class Edge:
    """A directed dependency edge labeled with the dataset/macrovar that flows."""

    src: str
    dst: str
    flow: str
    kind: EdgeKind


@dataclass
class DependencyGraph:
    """The dataset-level dependency DAG (CLAUDE.md §3.2, §7)."""

    nodes: list[GraphNode] = field(default_factory=list)
    edges: list[Edge] = field(default_factory=list)

    def topo_order(self) -> list[str]:
        """Return node ids in a valid topological execution order.

        Raises
        ------
        NotImplementedError
            Stage 2 is still a stub.
        """
        raise NotImplementedError("# TODO(phase 2): topological sort over edges")

    def to_mermaid(self) -> str:
        """Render the DAG as Mermaid for human review.

        Raises
        ------
        NotImplementedError
            Stage 2 is still a stub.
        """
        raise NotImplementedError("# TODO(phase 2): render nodes/edges to Mermaid")


@dataclass
class TranslationUnit:
    """A single ``.sas`` → ``.py`` translation (CLAUDE.md §3.3, §7)."""

    sas_file: str
    py_file: str
    status: TranslationStatus
    source_sha: str
    node_ids: list[str] = field(default_factory=list)
    attempts: int = 0
    notes: list[str] = field(default_factory=list)


@dataclass
class ReconciliationDiff:
    """A single structured difference between actual and expected output (§2)."""

    kind: DiffKind
    column: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    examples: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class ValidationReport:
    """Per-step reconciliation outcome (CLAUDE.md §2, §3.5, §7)."""

    unit: TranslationUnit
    passed: bool
    dataset: DatasetRef | None = None
    metrics: dict[str, Any] = field(default_factory=dict)
    diffs: list[ReconciliationDiff] = field(default_factory=list)
    runtime_error: str | None = None


@dataclass
class Manifest:
    """Build-wide ledger for cache-aware, lock-once-validated re-runs (§7)."""

    units: list[TranslationUnit] = field(default_factory=list)
    statuses: dict[str, TranslationStatus] = field(default_factory=dict)
    locked: dict[str, bool] = field(default_factory=dict)
    source_hashes: dict[str, str] = field(default_factory=dict)
    generated_at: str | None = None
