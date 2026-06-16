"""Block extraction + dataset-reference detection (CLAUDE.md §3.1).

Segments a statement stream into top-level DATA steps and PROC blocks (skipping
anything inside a ``%macro``…``%mend`` region) and, for each, infers the datasets
and external files it reads and writes. These ``reads``/``writes`` are both the raw
material the graph stage turns into edges *and* the source of the dataset node set
(reference-driven detection, CLAUDE.md §3.1).

SAS parsing rules honored (CLAUDE.md §5)
----------------------------------------
- **Step boundaries:** a step ends at ``run;``/``quit;`` OR at the start of the
  next DATA/PROC step when ``run;`` is missing.
- **Libref defaulting:** an unqualified dataset name resolves to ``work``.
- **Reference sources:** ``SET``/``MERGE``/``UPDATE``/``MODIFY``, ``DATA <out>``,
  ``OUTPUT <ds>``, ``data=``/``out=`` options, PROC SQL ``from``/``create table``,
  ``INFILE``/``FILE``, and ``PROC IMPORT``/``EXPORT`` file refs.
- **Dynamic names:** a dataset name built from a macro variable (``&x``) cannot be
  resolved statically — the step is flagged ``dynamic_codegen`` and the unresolved
  token is dropped rather than recorded as a bogus dataset (CLAUDE.md §11).
"""

from __future__ import annotations

import re

from sas2py.models import DataRef, ProcNode, SourceSpan
from sas2py.parsing.tokenizer import LineMap, Statement

# ``_NULL_`` (no output) and ``_DATA_`` (auto-named) are not real datasets and are
# dropped; ``_LAST_`` IS meaningful (the most recently created dataset) and is kept
# as a sentinel to be resolved against the program's running last output (§5).
_SPECIAL_DATASETS: frozenset[str] = frozenset({"_null_", "_data_"})
_LAST_SENTINEL: str = "work._last_"
_INPUT_KEYWORDS: frozenset[str] = frozenset({"set", "merge", "update", "modify"})

# PROCs that do NOT read a dataset by default, so an absent ``data=`` is not an
# implicit ``_LAST_`` read (they are library-, file-, or catalog-oriented).
_NON_CONSUMING_PROCS: frozenset[str] = frozenset(
    {
        "format", "printto", "options", "goptions", "datasets", "catalog",
        "template", "sql", "import", "export", "xcopy", "copy", "cport", "cimport",
    }
)
# PROCs whose ``in=``/``out=`` name LIBRARIES, not datasets (PROC XCOPY/COPY/…).
_LIBRARY_PROCS: frozenset[str] = frozenset({"xcopy", "copy", "cport", "cimport"})
_DATALINES: frozenset[str] = frozenset(
    {"datalines", "cards", "lines", "datalines4", "cards4", "lines4"}
)
_FILE_SKIP: frozenset[str] = frozenset({"log", "print"})

_PROC_NAME_RE = re.compile(r"\s*proc\s+(\w+)", re.IGNORECASE)
_DS_TOKEN_RE = re.compile(r"^[A-Za-z_][\w]*(?:\.[A-Za-z_][\w]*)?$")
# A macro-variable reference is ``&`` immediately followed by a name char. This
# distinguishes ``&dsn`` (a macro-driven NAME) from ``&`` used as the logical-AND
# operator inside a ``where=(... & ...)`` expression (DEFECT-6).
_MACROVAR_RE = re.compile(r"&[A-Za-z_]")
_NESTED_PARENS_RE = re.compile(r"\([^()]*\)")
_DATA_OPT_RE = re.compile(r"\bdata\s*=\s*([A-Za-z_][\w.]*)", re.IGNORECASE)
_OUT_OPT_RE = re.compile(r"\bout\s*=\s*([A-Za-z_][\w.]*)", re.IGNORECASE)
_DYN_OPT_RE = re.compile(r"\b(?:data|out)\s*=\s*&", re.IGNORECASE)
_QUOTED_RE = re.compile(r"\"([^\"]*)\"|'([^']*)'")


# --- libname / fileref collection -------------------------------------------

_LIBNAME_RE = re.compile(r"\s*libname\s+(\w+)\s+(.*)", re.IGNORECASE | re.DOTALL)
_FILENAME_RE = re.compile(r"\s*filename\s+(\w+)\s+(.*)", re.IGNORECASE | re.DOTALL)


def collect_librefs_filerefs(
    statements: list[Statement],
) -> tuple[dict[str, str], dict[str, str]]:
    """Collect ``LIBNAME``/``FILENAME`` path assignments for later resolution.

    Returns
    -------
    tuple[dict[str, str], dict[str, str]]
        ``(librefs, filerefs)`` mapping each ref to its first quoted path.
        Statements like ``libname x clear;`` (no quoted path) are ignored.
    """
    librefs: dict[str, str] = {}
    filerefs: dict[str, str] = {}
    for st in statements:
        if st.first_word == "libname":
            m = _LIBNAME_RE.match(st.orig)
            if m:
                path = _first_quoted(m.group(2))
                if path:
                    librefs[m.group(1).lower()] = path
        elif st.first_word == "filename":
            m = _FILENAME_RE.match(st.orig)
            if m:
                path = _first_quoted(m.group(2))
                if path:
                    filerefs[m.group(1).lower()] = path
    return librefs, filerefs


def _first_quoted(text: str) -> str | None:
    m = _QUOTED_RE.search(text)
    if not m:
        return None
    return m.group(1) if m.group(1) is not None else m.group(2)


# --- dataset-id normalization ------------------------------------------------


def normalize_ds_id(token: str) -> str:
    """Normalize a dataset token to ``<libref>.<name>`` (unqualified → ``work``)."""
    token = token.strip().lower()
    if "." in token:
        lib, name = token.split(".", 1)
    else:
        lib, name = "work", token
    return f"{lib}.{name}"


def _ext_id(path: str) -> str:
    return "file:" + path.strip().replace("\\", "/")


def _strip_parens(text: str) -> str:
    prev = None
    while prev != text:
        prev = text
        text = _NESTED_PARENS_RE.sub(" ", text)
    return text


def _after_keyword(masked: str, keyword: str) -> str:
    m = re.match(rf"\s*{keyword}\b", masked, re.IGNORECASE)
    return masked[m.end():] if m else masked


def _parse_dataset_tokens(after: str) -> tuple[list[str], bool]:
    """Parse a whitespace/comma-separated dataset list, returning ``(ids, dynamic)``.

    Dynamic detection looks for a macro-variable reference (``&name``) only in the
    dataset NAMES — i.e. after dropping ``(where=/keep=)`` option payloads — so a
    ``&`` used as the logical-AND operator inside an option does not falsely mark
    the step as macro-generated (DEFECT-6).
    """
    cleaned = _strip_parens(after)  # drop option payloads (where=/keep=/...) first
    dynamic = bool(_MACROVAR_RE.search(cleaned))
    ids: list[str] = []
    for raw in re.split(r"[\s,]+", cleaned.strip()):
        if not raw:
            continue
        if _MACROVAR_RE.search(raw):  # a macro-driven dataset NAME (e.g. &dsn)
            dynamic = True
            continue
        if raw.lower() in _SPECIAL_DATASETS:
            continue
        if _DS_TOKEN_RE.match(raw):
            ids.append(normalize_ds_id(raw))
    return ids, dynamic


# --- PROC SQL reference extraction -------------------------------------------

_SQL_CREATE_RE = re.compile(r"create\s+(?:table|view)\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
_SQL_INSERT_RE = re.compile(r"insert\s+into\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
_SQL_UPDATE_RE = re.compile(r"\bupdate\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
_SQL_DELETE_RE = re.compile(r"delete\s+from\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
_SQL_JOIN_RE = re.compile(r"\bjoin\s+([A-Za-z_][\w.]*)", re.IGNORECASE)
# Capture the whole FROM clause up to the next SQL clause keyword so aliased,
# comma-separated table lists (``from a as x, b as y``) are handled.
_SQL_FROM_CLAUSE_RE = re.compile(
    r"\bfrom\s+(.+?)(?=\bwhere\b|\bgroup\b|\bhaving\b|\border\b|\bon\b|;|$)",
    re.IGNORECASE | re.DOTALL,
)
_SQL_NAME_RE = re.compile(r"[A-Za-z_][\w.]*")


def _parse_sql_refs(sql_text: str) -> tuple[list[str], list[str]]:
    writes = (
        _SQL_CREATE_RE.findall(sql_text)
        + _SQL_INSERT_RE.findall(sql_text)
        + _SQL_UPDATE_RE.findall(sql_text)
        + _SQL_DELETE_RE.findall(sql_text)
    )
    reads: list[str] = []
    for clause in _SQL_FROM_CLAUSE_RE.findall(sql_text):
        for part in clause.split(","):
            toks = _SQL_NAME_RE.findall(part)
            if toks:  # first token is the table; ignore any alias after it
                reads.append(toks[0])
    reads += _SQL_JOIN_RE.findall(sql_text)
    return [normalize_ds_id(r) for r in reads], [normalize_ds_id(w) for w in writes]


# --- ODS OUTPUT dataset detection (CLAUDE.md §5: PROC output objects) ---------
# `ods output <obj>=<ds> [<obj>=<ds> ...];` materializes PROC result objects as
# datasets. The statement may sit INSIDE the proc step or at the top level just
# BEFORE it; either way the created datasets are writes of that proc step.

_ODS_OUTPUT_RE = re.compile(r"\s*ods\s+output\b(.*)", re.IGNORECASE | re.DOTALL)
_ODS_TARGET_RE = re.compile(r"=\s*([A-Za-z_][\w.]*)")


def _parse_ods_output(masked: str) -> list[str]:
    """Return the dataset ids created by an ``ods output`` statement (else [])."""
    m = _ODS_OUTPUT_RE.match(masked)
    if not m:
        return []
    body = _strip_parens(m.group(1))  # drop (keep=/where=) option payloads
    return [normalize_ds_id(t) for t in _ODS_TARGET_RE.findall(body)]


# --- step segmentation -------------------------------------------------------


class _OpenStep:
    __slots__ = ("proc_kind", "proc_name", "start", "stmts", "last_end", "ods_writes")

    def __init__(self, proc_kind: str, proc_name: str | None, start: int) -> None:
        self.proc_kind = proc_kind
        self.proc_name = proc_name
        self.start = start
        self.stmts: list[Statement] = []
        self.last_end = start
        # Datasets created by `ods output name=ds` directed at THIS step (either an
        # in-step `ods output` or a top-level one preceding the step). CLAUDE.md §5.
        self.ods_writes: list[str] = []


def extract_blocks(
    statements: list[Statement],
    original: str,
    line_map: LineMap,
    program_key: str,
    program_id: str,
    macro_regions: list[tuple[int, int]],
    filerefs: dict[str, str],
) -> list[ProcNode]:
    """Segment top-level steps and infer each step's dataset references.

    Parameters
    ----------
    statements
        The file's statement stream.
    original
        Original source text (for raw block text and quoted file paths).
    line_map
        Line map over ``original``.
    program_key
        Short program key used in block ids (``<program_key>::b<i>``).
    program_id
        Owning ``PROGRAM:<...>`` id.
    macro_regions
        ``%macro`` regions whose statements are excluded from the top-level list.
    filerefs
        ``FILENAME`` path map for resolving ``INFILE``/``FILE`` filerefs.

    Returns
    -------
    list[ProcNode]
        Top-level DATA/PROC blocks in source order with ``reads``/``writes`` set.
    """
    in_macro = lambda off: any(a <= off < b for (a, b) in macro_regions)  # noqa: E731
    procs: list[ProcNode] = []
    current: _OpenStep | None = None
    pending_ods: list[str] = []  # `ods output` writes awaiting the next proc step
    last_dataset: str | None = None  # the running SAS `_LAST_` (most recent output)
    index = 0

    def close(step: _OpenStep, end_offset: int) -> None:
        nonlocal index, last_dataset
        index += 1
        reads, writes, dynamic = _extract_step_refs(step, filerefs)
        if step.ods_writes:
            writes = _dedup(writes + step.ods_writes)
        # Resolve the `_LAST_` sentinel (implicit/explicit) against the dataset
        # most recently created BEFORE this step (CLAUDE.md §5).
        reads, r_unres = _resolve_last(reads, last_dataset)
        writes, w_unres = _resolve_last(writes, last_dataset)
        flags = ["dynamic_codegen"] if dynamic else []
        if (r_unres or w_unres) and "io_undetermined" not in flags:
            flags.append("io_undetermined")
        start_line = line_map.line_of(step.start)
        end_line = line_map.line_of(end_offset)
        source = SourceSpan(
            relative_path="",  # filled by caller
            span=(start_line, end_line),
            line_count=end_line - start_line + 1,
            text=original[step.start : end_offset + 1].strip(),
        )
        procs.append(
            ProcNode(
                id=f"{program_key}::b{index}",
                program=program_id,
                proc_kind=step.proc_kind,
                proc_name=step.proc_name,
                source=source,
                reads=[DataRef(dataset_id=i) for i in reads],
                writes=[DataRef(dataset_id=i) for i in writes],
                flags=flags,
            )
        )
        primary = _primary_output(writes)
        if primary is not None:
            last_dataset = primary

    for st in statements:
        if in_macro(st.start):
            continue
        fw = st.first_word
        if fw == "data":
            if current:
                close(current, current.last_end)
            current = _OpenStep("data", None, st.start)
            current.ods_writes = pending_ods
            pending_ods = []
            current.stmts.append(st)
            current.last_end = st.end
        elif fw == "proc":
            if current:
                close(current, current.last_end)
            m = _PROC_NAME_RE.match(st.masked)
            current = _OpenStep("proc", m.group(1).lower() if m else None, st.start)
            current.ods_writes = pending_ods
            pending_ods = []
            current.stmts.append(st)
            current.last_end = st.end
        elif fw in ("run", "quit"):
            if current:
                close(current, st.end)
                current = None
        elif fw == "ods":
            targets = _parse_ods_output(st.masked)
            if current is not None:
                current.stmts.append(st)
                current.last_end = st.end
                current.ods_writes = _dedup(current.ods_writes + targets)
            elif targets:
                pending_ods = _dedup(pending_ods + targets)
        else:
            if current:
                current.stmts.append(st)
                current.last_end = st.end

    if current:
        close(current, current.last_end)
    return procs


def _dedup(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _extract_step_refs(
    step: _OpenStep, filerefs: dict[str, str]
) -> tuple[list[str], list[str], bool]:
    reads: list[str] = []
    writes: list[str] = []
    dynamic = False

    if step.proc_kind == "data":
        for st in step.stmts:
            fw = st.first_word
            if fw == "data":
                ids, dyn = _parse_dataset_tokens(_after_keyword(st.masked, "data"))
                writes.extend(ids)
                dynamic |= dyn
            elif fw in _INPUT_KEYWORDS:
                ids, dyn = _parse_dataset_tokens(_after_keyword(st.masked, fw))
                reads.extend(ids)
                dynamic |= dyn
            elif fw == "output":
                ids, dyn = _parse_dataset_tokens(_after_keyword(st.masked, "output"))
                writes.extend(ids)
                dynamic |= dyn
            elif fw == "infile":
                ext = _resolve_file_ref(st.orig, "infile", filerefs)
                if ext:
                    reads.append(ext)
            elif fw == "file":
                ext = _resolve_file_ref(st.orig, "file", filerefs)
                if ext:
                    writes.append(ext)
    else:  # PROC block
        # PROC XCOPY/COPY/… address LIBRARIES via in=/out=, not datasets — skip the
        # generic data=/out= scan so out=WORK is not misread as a dataset (DEFECT-4).
        if step.proc_name not in _LIBRARY_PROCS:
            for st in step.stmts:
                for tok in _DATA_OPT_RE.findall(st.masked):
                    reads.append(normalize_ds_id(tok))
                for tok in _OUT_OPT_RE.findall(st.masked):
                    writes.append(normalize_ds_id(tok))
                if _DYN_OPT_RE.search(st.masked):
                    dynamic = True
        if step.proc_name == "sql":
            sql_text = "\n".join(s.masked for s in step.stmts)
            r, w = _parse_sql_refs(sql_text)
            reads.extend(r)
            writes.extend(w)
        elif step.proc_name == "import":
            for st in step.stmts:
                path = _opt_path(st.orig, "datafile")
                if path:
                    reads.append(_ext_id(path))
        elif step.proc_name == "export":
            for st in step.stmts:
                path = _opt_path(st.orig, "outfile")
                if path:
                    writes.append(_ext_id(path))

        # A data-consuming PROC with no explicit input reads the running `_LAST_`
        # dataset (CLAUDE.md §5); inject the sentinel for later resolution.
        if (
            not reads
            and step.proc_name is not None
            and step.proc_name not in _NON_CONSUMING_PROCS
        ):
            reads.append(_LAST_SENTINEL)
        # `proc sort` with no out= sorts its input IN PLACE (reads AND writes it).
        if step.proc_name == "sort" and reads and not writes:
            writes = list(reads)

    return _dedup(reads), _dedup(writes), dynamic


def _resolve_last(ids: list[str], last_dataset: str | None) -> tuple[list[str], bool]:
    """Resolve the ``_LAST_`` sentinel to the running last dataset.

    Returns ``(resolved_ids, had_unresolved)``; an unresolved ``_LAST_`` (no prior
    output) is dropped and signals an ``io_undetermined`` flag.
    """
    out: list[str] = []
    unresolved = False
    for i in ids:
        if i == _LAST_SENTINEL:
            if last_dataset:
                out.append(last_dataset)
            else:
                unresolved = True
        else:
            out.append(i)
    return _dedup(out), unresolved


def _primary_output(writes: list[str]) -> str | None:
    """The most recently created SAS dataset among ``writes`` (the new ``_LAST_``)."""
    sas = [w for w in writes if not w.startswith("file:")]
    return sas[-1] if sas else None


_OPT_PATH_RE = {
    "datafile": re.compile(r"datafile\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)", re.IGNORECASE),
    "outfile": re.compile(r"outfile\s*=\s*(\"[^\"]*\"|'[^']*'|\S+)", re.IGNORECASE),
}


def _opt_path(orig: str, option: str) -> str | None:
    m = _OPT_PATH_RE[option].search(orig)
    if not m:
        return None
    val = m.group(1)
    if val[:1] in ("'", '"'):
        return val[1:-1]
    return val


_FILE_REF_RE = re.compile(
    r"\s*(?:infile|file)\s+(\"[^\"]*\"|'[^']*'|[A-Za-z_]\w*)", re.IGNORECASE
)


def _resolve_file_ref(orig: str, keyword: str, filerefs: dict[str, str]) -> str | None:
    m = _FILE_REF_RE.match(orig)
    if not m:
        return None
    tok = m.group(1)
    if tok[:1] in ("'", '"'):
        return _ext_id(tok[1:-1])
    low = tok.lower()
    if low in _DATALINES or low in _FILE_SKIP:
        return None
    if low in filerefs:
        return _ext_id(filerefs[low])
    return None
