"""Stage 1 — Inventory: parse a SAS codebase into a node inventory (CLAUDE.md §3.1).

Recursively parses ``*.sas`` under ``--codebase-folder``, extracts a flat set of
mixed-kind nodes — Program, Proc (DATA step / PROC block), Macro, Dataset, Column —
and emits two consistent views of the *same* node set:

- ``output/inventory.json`` — canonical, sliceable per program.
- ``output/inventory.md`` — human-supervisor view.

Dataset detection is **reference-driven** (CLAUDE.md §3.1): the dataset node set is
exactly the deduplicated set of datasets/files referenced by any script's
reads/writes. Roles (input/output/intermediate) are aggregated across the whole
codebase. Columns are inferred best-effort from each dataset's physical file when
one can be located; otherwise the dataset is flagged ``schema_unreadable`` — never
fabricated.

Out of scope (still stubs): edges / dependency graph, and every later stage.

CLI
---
``python -m sas2py.stages.inventory --codebase-folder <path> [--output-dir <path>]``
also reachable via ``python -m sas2py inventory ...``.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sas2py.models import (
    ColumnNode,
    DatasetNode,
    Inventory,
    InventoryStats,
    MacroNode,
    ProcNode,
    ProgramNode,
    SourceSpan,
)
from sas2py.parsing.blocks import collect_librefs_filerefs, extract_blocks
from sas2py.parsing.macros import extract_macro_calls, extract_macros
from sas2py.parsing.tokenizer import (
    LineMap,
    decode_source,
    mask_comments_and_strings,
    split_statements,
)

logger = logging.getLogger(__name__)

SCHEMA_VERSION = "1.0"
_SAMPLE_ROWS = 200
_DELIMITED_EXT = {".csv", ".tsv", ".txt", ".dat"}
_EXCEL_EXT = {".xlsx", ".xls", ".xlsm"}
_SAS_EXT = {".sas7bdat", ".xpt"}


# ---------------------------------------------------------------------------
# Per-file parse result
# ---------------------------------------------------------------------------


@dataclass
class ParsedFile:
    """Everything extracted from a single ``.sas`` file before global resolution."""

    relative_path: str
    program: ProgramNode
    procs: list[ProcNode]
    macros: list[MacroNode]
    librefs: dict[str, str] = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Program-id assignment (stem collisions, CLAUDE.md §5: ID collisions)
# ---------------------------------------------------------------------------


def assign_program_keys(relative_paths: list[str]) -> dict[str, str]:
    """Map each relative path to a unique program key (the ``PROGRAM:<key>`` stem).

    Default key is the file stem. On a stem collision across subfolders, the key is
    disambiguated by prefixing parent folder name(s); a numeric suffix is the last
    resort.

    Notes
    -----
    OPEN QUESTION: the disambiguation policy (folder-prefix vs numeric suffix vs
    full relative path) is a convention choice — see the OPEN QUESTION log. We keep
    the bare stem whenever it is unique so the common case matches the spec
    (``PROGRAM:dm``).
    """
    by_stem: dict[str, list[str]] = {}
    for rp in relative_paths:
        by_stem.setdefault(Path(rp).stem, []).append(rp)

    keys: dict[str, str] = {}
    used: set[str] = set()
    for stem, paths in by_stem.items():
        if len(paths) == 1:
            keys[paths[0]] = _dedup_key(stem, used)
            continue
        for rp in paths:  # collision: prefix with parent folder, then numeric
            parent = Path(rp).parent.name
            candidate = f"{parent}_{stem}" if parent else stem
            keys[rp] = _dedup_key(candidate, used)
    return keys


def _dedup_key(candidate: str, used: set[str]) -> str:
    key = candidate
    n = 2
    while key in used:
        key = f"{candidate}_{n}"
        n += 1
    used.add(key)
    return key


# ---------------------------------------------------------------------------
# Per-file parsing
# ---------------------------------------------------------------------------


def parse_file(path: Path, relative_path: str, program_key: str) -> ParsedFile:
    """Parse one ``.sas`` file into program/proc/macro nodes (no global resolution).

    Parameters
    ----------
    path
        Absolute path to the file.
    relative_path
        Path relative to the codebase root (POSIX slashes).
    program_key
        Unique key for ``PROGRAM:<key>`` and block ids.

    Returns
    -------
    ParsedFile
        Nodes for this file, with macro calls unresolved and ``source.text`` raw.
    """
    text, used_fallback = decode_source(path)
    masked = mask_comments_and_strings(text)
    line_map = LineMap(text)
    statements = split_statements(masked, text, line_map)

    program_id = f"PROGRAM:{program_key}"
    librefs, filerefs = collect_librefs_filerefs(statements)
    macros, regions = extract_macros(masked, text, line_map, program_id)
    procs = extract_blocks(
        statements, text, line_map, program_key, program_id, regions, filerefs
    )
    calls = extract_macro_calls(statements, line_map, regions)

    for node in (*procs, *macros):  # stamp the real relative path
        if node.source is not None:
            node.source.relative_path = relative_path

    n_lines = text.count("\n") + 1
    flags = ["encoding_fallback"] if used_fallback else []
    program = ProgramNode(
        id=program_id,
        source=SourceSpan(relative_path, (1, n_lines), n_lines, None),
        calls=calls,
        flags=flags,
    )
    return ParsedFile(relative_path, program, procs, macros, librefs)


# ---------------------------------------------------------------------------
# Global build
# ---------------------------------------------------------------------------


def build_inventory(codebase_folder: Path) -> Inventory:
    """Build the full inventory for a SAS codebase (CLAUDE.md §3.1).

    Parameters
    ----------
    codebase_folder
        SAS source root, parsed recursively for ``*.sas`` (case-insensitive).

    Returns
    -------
    Inventory
        Programs, procs, macros, datasets, and columns, with cross-reference
        integrity (every referenced id exists as a node).
    """
    root = codebase_folder.resolve()
    sas_files = sorted(
        (p for p in root.rglob("*") if p.is_file() and p.suffix.lower() == ".sas"),
        key=lambda p: p.as_posix().lower(),
    )
    rel = {p: p.relative_to(root).as_posix() for p in sas_files}
    keys = assign_program_keys([rel[p] for p in sas_files])

    parsed = [parse_file(p, rel[p], keys[rel[p]]) for p in sas_files]

    programs = [pf.program for pf in parsed]
    procs = [proc for pf in parsed for proc in pf.procs]
    macros = _resolve_macro_identities([m for pf in parsed for m in pf.macros])
    librefs = {k: v for pf in parsed for k, v in pf.librefs.items()}

    _resolve_macro_calls(programs, macros)
    datasets = _aggregate_datasets(procs)
    columns = _infer_all_columns(datasets, root, librefs)

    inv = Inventory(
        schema_version=SCHEMA_VERSION,
        codebase_folder=root.name,
        generated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        programs=programs,
        procs=procs,
        macros=macros,
        datasets=datasets,
        columns=columns,
    )
    inv.stats = _compute_stats(inv)
    return inv


def _resolve_macro_identities(macros: list[MacroNode]) -> list[MacroNode]:
    """Assign unique ids to macros, keeping ``macro::<name>`` unless it collides.

    SAS macro names are session-global, but an *arbitrary* codebase may be a set of
    independent programs that each define a different macro of the same name. When a
    name is defined in more than one program, each definition is disambiguated as
    ``macro::<name>::<program_key>`` rather than silently dropping all but the first
    (DEFECT-3). A same-file redefinition keeps the first.
    """
    by_id: dict[str, list[MacroNode]] = {}
    for m in macros:
        by_id.setdefault(m.id, []).append(m)

    result: list[MacroNode] = []
    for mid, group in by_id.items():
        programs: list[str] = []
        for m in group:
            if m.program not in programs:
                programs.append(m.program)
        if len(programs) <= 1:  # unique name, or redefined in the same file
            result.append(group[0])
            continue
        seen: set[str] = set()  # one node per defining program, program-scoped id
        for m in group:
            if m.program in seen:
                continue
            seen.add(m.program)
            m.id = f"{mid}::{m.program.split(':', 1)[1]}"
            result.append(m)
    return result


def _resolve_macro_calls(programs: list[ProgramNode], macros: list[MacroNode]) -> None:
    """Fill ``macro_id`` for each call; flag programs that call undefined macros.

    A call resolves to a macro defined in the SAME program first (handling
    same-name macros across files, DEFECT-3); else to the unique macro of that
    name; else it is left unresolved and the program is flagged.
    """
    resolver: dict[str, list[MacroNode]] = {}
    for m in macros:
        name = m.id[len("macro::") :].split("::", 1)[0].lower()
        resolver.setdefault(name, []).append(m)

    for prog in programs:
        undefined = False
        for call in prog.calls:
            candidates = resolver.get(call.name.lower(), [])
            same_file = [m for m in candidates if m.program == prog.id]
            if same_file:
                call.macro_id = same_file[0].id
            elif len(candidates) == 1:
                call.macro_id = candidates[0].id
            else:
                call.macro_id = None
                undefined = True
        if undefined and "undefined_macro" not in prog.flags:
            prog.flags.append("undefined_macro")


def _aggregate_datasets(procs: list[ProcNode]) -> list[DatasetNode]:
    """Build the deduplicated dataset node set with aggregated roles."""
    read_ids: set[str] = set()
    write_ids: set[str] = set()
    order: list[str] = []
    seen: set[str] = set()
    for proc in procs:
        for ref in proc.reads:
            read_ids.add(ref.dataset_id)
            if ref.dataset_id not in seen:
                seen.add(ref.dataset_id)
                order.append(ref.dataset_id)
        for ref in proc.writes:
            write_ids.add(ref.dataset_id)
            if ref.dataset_id not in seen:
                seen.add(ref.dataset_id)
                order.append(ref.dataset_id)

    datasets: list[DatasetNode] = []
    for ds_id in order:
        is_read = ds_id in read_ids
        is_write = ds_id in write_ids
        role = (
            "intermediate"
            if is_read and is_write
            else "input"
            if is_read
            else "output"
            if is_write
            else "unknown"
        )
        flags = ["io_undetermined"] if role == "unknown" else []
        if ds_id.startswith("file:"):
            datasets.append(
                DatasetNode(
                    id=ds_id,
                    ref_type="external_file",
                    role=role,
                    libref=None,
                    name=None,
                    flags=flags,
                )
            )
        else:
            lib, name = ds_id.split(".", 1)
            datasets.append(
                DatasetNode(
                    id=ds_id,
                    ref_type="sas_dataset",
                    role=role,
                    libref=lib,
                    name=name,
                    flags=flags,
                )
            )
    return datasets


# ---------------------------------------------------------------------------
# Physical-file location + column inference (best-effort)
# ---------------------------------------------------------------------------


def _infer_all_columns(
    datasets: list[DatasetNode], root: Path, librefs: dict[str, str]
) -> list[ColumnNode]:
    """Locate each dataset's physical file and infer columns; flag the unreadable."""
    columns: list[ColumnNode] = []
    for ds in datasets:
        physical = _locate_physical(ds, root, librefs)
        if physical is not None:
            ds.physical_path = physical.relative_to(root).as_posix() if _under(
                physical, root
            ) else str(physical)
            cols = _read_columns(physical, ds.id)
        else:
            cols = None
        if cols:
            ds.columns_status = "known"
            ds.column_ids = [c.id for c in cols]
            columns.extend(cols)
        else:
            ds.columns_status = "unknown"
            ds.column_ids = []
            if "schema_unreadable" not in ds.flags:
                ds.flags.append("schema_unreadable")
    return columns


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _locate_physical(ds: DatasetNode, root: Path, librefs: dict[str, str]) -> Path | None:
    """Try to find the physical file backing a dataset node within ``root``."""
    if ds.ref_type == "external_file":
        raw = ds.id[len("file:") :]
        candidates = [Path(raw), root / raw]
        for cand in candidates:
            if cand.is_file():
                return cand
        return _find_by_name(root, Path(raw).name)

    # SAS dataset: search for <name>.sas7bdat / .xpt, preferring the libref path.
    assert ds.name is not None
    search_roots: list[Path] = []
    if ds.libref and ds.libref in librefs:
        lib_path = Path(librefs[ds.libref])
        search_roots.append(lib_path if lib_path.is_absolute() else root / lib_path)
    search_roots.append(root)
    for base in search_roots:
        if not base.exists():
            continue
        for ext in _SAS_EXT:
            hit = _find_by_name(base, f"{ds.name}{ext}")
            if hit is not None:
                return hit
    return None


def _find_by_name(base: Path, filename: str) -> Path | None:
    target = filename.lower()
    for p in base.rglob("*"):
        if p.is_file() and p.name.lower() == target:
            return p
    return None


def _read_columns(path: Path, dataset_id: str) -> list[ColumnNode] | None:
    """Read a file header and infer columns, or ``None`` if unreadable."""
    ext = path.suffix.lower()
    try:
        if ext in _DELIMITED_EXT:
            return _read_delimited(path, dataset_id)
        if ext in _EXCEL_EXT:
            return _read_with_pandas(path, dataset_id, kind="excel")
        if ext in _SAS_EXT:
            return _read_with_pandas(path, dataset_id, kind="sas")
        # Unknown extension: last-ditch delimited attempt.
        return _read_delimited(path, dataset_id)
    except Exception as exc:  # never crash the inventory on a bad file
        logger.warning("Could not read schema for %s (%s): %s", dataset_id, path, exc)
        return None


def _make_column(
    dataset_id: str, name: str, dtype: str, nullable: bool, position: int, label: str | None
) -> ColumnNode:
    return ColumnNode(
        id=f"{dataset_id}.{name}",
        dataset_id=dataset_id,
        name=name,
        dtype=dtype,
        nullable=nullable,
        position=position,
        label=label,
    )


# --- delimited inference (no pandas dependency) ------------------------------

_INT_RE = re.compile(r"^[+-]?\d+$")
_FLOAT_RE = re.compile(r"^[+-]?(?:\d+\.\d*|\.\d+|\d+)(?:[eE][+-]?\d+)?$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$")
_BOOL_VALUES = {"true", "false"}


def _read_delimited(path: Path, dataset_id: str) -> list[ColumnNode] | None:
    with path.open("r", encoding="utf-8", errors="replace", newline="") as fh:
        sample = fh.read(8192)
        fh.seek(0)
        delimiter = _sniff_delimiter(sample, path.suffix.lower())
        reader = csv.reader(fh, delimiter=delimiter)
        try:
            header = next(reader)
        except StopIteration:
            return None
        rows: list[list[str]] = []
        for i, row in enumerate(reader):
            if i >= _SAMPLE_ROWS:
                break
            rows.append(row)
    if not header:
        return None
    columns: list[ColumnNode] = []
    for pos, name in enumerate(header):
        values = [row[pos] for row in rows if pos < len(row)]
        dtype = _infer_delimited_dtype(values)
        nullable = any(v.strip() == "" for v in values) or len(values) < len(rows)
        columns.append(_make_column(dataset_id, name.strip(), dtype, nullable, pos, None))
    return columns


def _sniff_delimiter(sample: str, ext: str) -> str:
    if ext == ".tsv":
        return "\t"
    try:
        return csv.Sniffer().sniff(sample, delimiters=",;\t|").delimiter
    except csv.Error:
        return ","


def _infer_delimited_dtype(values: list[str]) -> str:
    nonempty = [v.strip() for v in values if v.strip() != ""]
    if not nonempty:
        return "string"
    if all(_INT_RE.match(v) for v in nonempty):
        return "integer"
    if all(_FLOAT_RE.match(v) for v in nonempty):
        return "float"
    if all(v.lower() in _BOOL_VALUES for v in nonempty):
        return "boolean"
    if all(_DATETIME_RE.match(v) for v in nonempty):
        return "datetime"
    if all(_DATE_RE.match(v) for v in nonempty):
        return "date"
    return "string"


# --- pandas-based inference (Excel / SAS files) ------------------------------


def _read_with_pandas(path: Path, dataset_id: str, *, kind: str) -> list[ColumnNode] | None:
    import pandas as pd  # imported lazily; only needed for excel/sas files

    if kind == "excel":
        frame = pd.read_excel(path, nrows=_SAMPLE_ROWS)
    else:  # sas7bdat / xpt
        frame = pd.read_sas(path)
        if len(frame) > _SAMPLE_ROWS:
            frame = frame.head(_SAMPLE_ROWS)

    columns: list[ColumnNode] = []
    for pos, name in enumerate(frame.columns):
        series = frame[name]
        dtype = _map_pandas_dtype(series)
        nullable = bool(series.isna().any())
        columns.append(
            _make_column(dataset_id, str(name), dtype, nullable, pos, None)
        )
    return columns


def _map_pandas_dtype(series: Any) -> str:
    import pandas as pd

    dt = series.dtype
    if pd.api.types.is_bool_dtype(dt):
        return "boolean"
    if pd.api.types.is_integer_dtype(dt):
        return "integer"
    if pd.api.types.is_float_dtype(dt):
        return "float"
    if pd.api.types.is_datetime64_any_dtype(dt):
        return "datetime"
    return "string"


# ---------------------------------------------------------------------------
# Stats
# ---------------------------------------------------------------------------


def _compute_stats(inv: Inventory) -> InventoryStats:
    flagged = sum(
        1
        for node in (
            *inv.programs,
            *inv.procs,
            *inv.macros,
            *inv.datasets,
            *inv.columns,
        )
        if node.flags
    )
    return InventoryStats(
        programs=len(inv.programs),
        procs=len(inv.procs),
        macros=len(inv.macros),
        datasets=len(inv.datasets),
        columns=len(inv.columns),
        flagged=flagged,
    )


# ---------------------------------------------------------------------------
# Serialization — JSON (canonical) and Markdown (human view)
# ---------------------------------------------------------------------------


def inventory_to_dict(inv: Inventory) -> dict[str, Any]:
    """Serialize an :class:`Inventory` to the canonical ``inventory.json`` shape."""
    nodes: list[dict[str, Any]] = []
    nodes.extend(_program_dict(p) for p in inv.programs)
    nodes.extend(_proc_dict(p) for p in inv.procs)
    nodes.extend(_macro_dict(m) for m in inv.macros)
    nodes.extend(_dataset_dict(d) for d in inv.datasets)
    nodes.extend(_column_dict(c) for c in inv.columns)
    return {
        "schema_version": inv.schema_version,
        "codebase_folder": inv.codebase_folder,
        "generated_at": inv.generated_at,
        "stats": {
            "programs": inv.stats.programs,
            "procs": inv.stats.procs,
            "macros": inv.stats.macros,
            "datasets": inv.stats.datasets,
            "columns": inv.stats.columns,
            "flagged": inv.stats.flagged,
        },
        "nodes": nodes,
    }


def _source_dict(src: SourceSpan, *, with_text: bool) -> dict[str, Any]:
    d: dict[str, Any] = {
        "relative_path": src.relative_path,
        "span": [src.span[0], src.span[1]],
        "line_count": src.line_count,
    }
    if with_text:
        d["text"] = src.text
    return d


def _program_dict(p: ProgramNode) -> dict[str, Any]:
    return {
        "id": p.id,
        "kind": "program",
        "source": _source_dict(p.source, with_text=False),
        "calls": [
            {"name": c.name, "macro_id": c.macro_id, "line": c.line} for c in p.calls
        ],
        "flags": list(p.flags),
    }


def _proc_dict(p: ProcNode) -> dict[str, Any]:
    return {
        "id": p.id,
        "kind": "proc",
        "program": p.program,
        "attrs": {"proc_kind": p.proc_kind, "proc_name": p.proc_name},
        "source": _source_dict(p.source, with_text=True),
        "reads": [{"dataset_id": r.dataset_id, "columns": r.columns} for r in p.reads],
        "writes": [{"dataset_id": w.dataset_id, "columns": w.columns} for w in p.writes],
        "flags": list(p.flags),
    }


def _macro_dict(m: MacroNode) -> dict[str, Any]:
    return {
        "id": m.id,
        "kind": "macro",
        "program": m.program,
        "attrs": {
            "params": [{"name": p.name, "default": p.default} for p in m.params],
            "reads_globals": list(m.reads_globals),
            "writes_globals": list(m.writes_globals),
        },
        "source": _source_dict(m.source, with_text=True) if m.source else None,
        "flags": list(m.flags),
    }


def _dataset_dict(d: DatasetNode) -> dict[str, Any]:
    return {
        "id": d.id,
        "kind": "dataset",
        "attrs": {
            "ref_type": d.ref_type,
            "role": d.role,
            "libref": d.libref,
            "name": d.name,
            "physical_path": d.physical_path,
        },
        "columns": {"status": d.columns_status},
        "column_ids": list(d.column_ids),
        "flags": list(d.flags),
    }


def _column_dict(c: ColumnNode) -> dict[str, Any]:
    return {
        "id": c.id,
        "kind": "column",
        "attrs": {
            "dataset_id": c.dataset_id,
            "name": c.name,
            "dtype": c.dtype,
            "nullable": c.nullable,
            "label": c.label,
            "position": c.position,
        },
        "flags": list(c.flags),
    }


def render_markdown(inv: Inventory) -> str:
    """Render the human-supervisor ``inventory.md`` view from the same node set."""
    lines: list[str] = []
    lines.append(f"# SAS Inventory — `{inv.codebase_folder}`")
    lines.append("")
    s = inv.stats
    lines.append(
        f"_Generated {inv.generated_at} · {s.programs} programs · {s.procs} procs · "
        f"{s.macros} macros · {s.datasets} datasets · {s.columns} columns · "
        f"**{s.flagged} flagged**_"
    )
    lines.append("")

    procs_by_program: dict[str, list[ProcNode]] = {}
    for proc in inv.procs:
        procs_by_program.setdefault(proc.program, []).append(proc)

    lines.append("## Programs")
    lines.append("")
    for prog in inv.programs:
        span = prog.source.span
        flag_txt = f" — flags: {', '.join(prog.flags)}" if prog.flags else ""
        lines.append(
            f"### `{prog.id}` — `{prog.source.relative_path}` "
            f"(lines {span[0]}–{span[1]}){flag_txt}"
        )
        lines.append("")
        rows = procs_by_program.get(prog.id, [])
        if rows:
            lines.append("| block | kind | proc | span | lines | reads | writes |")
            lines.append("|---|---|---|---|---|---|---|")
            for p in rows:
                lines.append(
                    f"| `{p.id}` | {p.proc_kind} | {p.proc_name or '—'} | "
                    f"{p.source.span[0]}–{p.source.span[1]} | {p.source.line_count} | "
                    f"{_join_refs(p.reads)} | {_join_refs(p.writes)} |"
                )
        else:
            lines.append("_No top-level steps._")
        called = ", ".join(
            f"{c.name} (line {c.line}{'' if c.macro_id else ', undefined'})"
            for c in prog.calls
        )
        lines.append("")
        lines.append(f"Macros called: {called or '—'}")
        lines.append("")

    lines.append("## Macros")
    lines.append("")
    if inv.macros:
        lines.append("| name | params | reads globals | writes globals | span | source |")
        lines.append("|---|---|---|---|---|---|")
        for m in inv.macros:
            params = ", ".join(
                p.name + (f"={p.default}" if p.default else "") for p in m.params
            )
            span = f"{m.source.span[0]}–{m.source.span[1]}" if m.source else "—"
            src = m.source.relative_path if m.source else "—"
            flag_txt = f" ⚑{','.join(m.flags)}" if m.flags else ""
            lines.append(
                f"| `{m.id}`{flag_txt} | {params or '—'} | "
                f"{', '.join(m.reads_globals) or '—'} | "
                f"{', '.join(m.writes_globals) or '—'} | {span} | `{src}` |"
            )
    else:
        lines.append("_No macros defined._")
    lines.append("")

    lines.append("## Datasets & Columns")
    lines.append("")
    columns_by_ds: dict[str, list[ColumnNode]] = {}
    for col in inv.columns:
        columns_by_ds.setdefault(col.dataset_id, []).append(col)
    for ds in inv.datasets:
        phys = ds.physical_path or "—"
        flag_txt = f" — flags: {', '.join(ds.flags)}" if ds.flags else ""
        lines.append(
            f"### `{ds.id}` — role: {ds.role}, {ds.ref_type}, `{phys}`{flag_txt}"
        )
        lines.append("")
        cols = columns_by_ds.get(ds.id, [])
        if ds.columns_status == "known" and cols:
            lines.append("| column | dtype | nullable | label | pos |")
            lines.append("|---|---|---|---|---|")
            for c in cols:
                lines.append(
                    f"| {c.name} | {c.dtype} | {c.nullable} | {c.label or '—'} | "
                    f"{c.position} |"
                )
        else:
            lines.append("_schema unknown_")
        lines.append("")

    return "\n".join(lines)


def _join_refs(refs: list[Any]) -> str:
    return ", ".join(r.dataset_id for r in refs) or "—"


# ---------------------------------------------------------------------------
# Writers + run entry point
# ---------------------------------------------------------------------------


def write_inventory(inv: Inventory, output_dir: Path) -> tuple[Path, Path]:
    """Write ``inventory.json`` and ``inventory.md`` to ``output_dir``."""
    output_dir.mkdir(parents=True, exist_ok=True)
    json_path = output_dir / "inventory.json"
    md_path = output_dir / "inventory.md"
    json_path.write_text(
        json.dumps(inventory_to_dict(inv), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    md_path.write_text(render_markdown(inv), encoding="utf-8")
    return json_path, md_path


def run_inventory(codebase_folder: Path, output_dir: Path) -> Inventory:
    """Build the inventory and write both views; the stage's public entry point."""
    logger.info("Parsing SAS codebase at %s", codebase_folder)
    inv = build_inventory(codebase_folder)
    json_path, md_path = write_inventory(inv, output_dir)
    logger.info(
        "Inventory: %d programs, %d procs, %d macros, %d datasets, %d columns "
        "(%d flagged) → %s, %s",
        inv.stats.programs,
        inv.stats.procs,
        inv.stats.macros,
        inv.stats.datasets,
        inv.stats.columns,
        inv.stats.flagged,
        json_path,
        md_path,
    )
    return inv


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the inventory stage's argument parser (shared with the dispatcher)."""
    parser = argparse.ArgumentParser(
        prog="sas2py inventory",
        description="Stage 1 — parse a SAS codebase into a node inventory.",
    )
    parser.add_argument(
        "--codebase-folder",
        required=True,
        type=Path,
        help="SAS source root, parsed recursively for *.sas (case-insensitive).",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("output"),
        help="Where to write inventory.json / inventory.md (default: ./output).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -m sas2py.stages.inventory``."""
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    args = build_arg_parser().parse_args(argv)
    folder: Path = args.codebase_folder
    if not folder.is_dir():
        logger.error("--codebase-folder is not a directory: %s", folder)
        return 2
    inv = run_inventory(folder, args.output_dir)
    print(
        f"inventory: {inv.stats.programs} programs, {inv.stats.procs} procs, "
        f"{inv.stats.macros} macros, {inv.stats.datasets} datasets, "
        f"{inv.stats.columns} columns, {inv.stats.flagged} flagged → "
        f"{args.output_dir}/inventory.json"
    )
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
