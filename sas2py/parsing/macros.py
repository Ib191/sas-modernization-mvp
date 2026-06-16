"""Macro detection: definitions, parameters, global I/O, and call sites (CLAUDE.md §6).

Heuristic (not a full macro processor). Identifies ``%macro``…``%mend`` regions,
extracts each macro's parameters and the global macro variables it reads/writes,
and finds top-level macro *invocations* recorded on the calling program.

Macro scoping rule (CLAUDE.md §5): blocks lexically inside ``%macro``…``%mend``
belong to the macro, not the program's top-level PROC list — so this module also
reports the macro *regions* (offset spans) that :mod:`sas2py.parsing.blocks` uses
to exclude in-macro steps. Code-generating macros (``%do`` loops, ``call
execute``, or macros that wrap whole DATA/PROC steps) are flagged
``dynamic_codegen`` rather than silently mis-parsed (CLAUDE.md §11).
"""

from __future__ import annotations

import re

from sas2py.models import MacroCall, MacroNode, MacroParam, SourceSpan
from sas2py.parsing.tokenizer import LineMap, Statement

# ``%word`` tokens that are macro *language*, not user-macro calls. Anything not
# in this set is treated as a call (heuristic — see OPEN QUESTION in inventory.py).
MACRO_NONCALL: frozenset[str] = frozenset(
    {
        # statements / control flow
        "macro", "mend", "let", "global", "local", "do", "end", "if", "then",
        "else", "while", "until", "put", "goto", "return", "abort", "include",
        "run", "list", "window", "display", "input", "syscall", "sysexec",
        "copy", "symdel", "inc", "to", "by",
        # common macro functions
        "sysfunc", "qsysfunc", "sysevalf", "eval", "str", "nrstr", "quote",
        "nrquote", "bquote", "nrbquote", "superq", "unquote", "upcase", "lowcase",
        "qupcase", "substr", "qsubstr", "scan", "qscan", "index", "length",
        "sysget", "symget", "symexist", "sysmexecname", "sysprod", "datatyp",
        "verify", "trim", "left", "cmpres", "qcmpres", "sysrput", "compstor",
    }
)

_MACRO_PARAMS_RE = re.compile(r"%macro\s+[A-Za-z_]\w*\s*\((.*?)\)", re.IGNORECASE | re.DOTALL)
_AMP_RE = re.compile(r"&+([A-Za-z_]\w*)")
_LOCAL_RE = re.compile(r"%local\s+([A-Za-z_][\w\s]*)", re.IGNORECASE)
_GLOBAL_RE = re.compile(r"%global\s+([A-Za-z_][\w\s]*)", re.IGNORECASE)
_LET_RE = re.compile(r"%let\s+([A-Za-z_]\w*)", re.IGNORECASE)
_SYMPUT_RE = re.compile(
    r"call\s+symput[x]?\s*\(\s*['\"]?([A-Za-z_]\w*)", re.IGNORECASE
)
_CALL_RE = re.compile(r"%([A-Za-z_]\w*)")


def _parse_params(macro_stmt_orig: str) -> list[MacroParam]:
    """Parse a ``%macro`` parameter list from the original statement text."""
    m = _MACRO_PARAMS_RE.search(macro_stmt_orig)
    if not m:
        return []
    params: list[MacroParam] = []
    depth = 0
    buf = ""
    parts: list[str] = []
    for ch in m.group(1):  # split on top-level commas only
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(buf)
            buf = ""
        else:
            buf += ch
    parts.append(buf)
    for part in parts:
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            name, default = part.split("=", 1)
            params.append(MacroParam(name=name.strip(), default=default.strip() or None))
        else:
            params.append(MacroParam(name=part, default=None))
    return params


def _names(pattern_matches: list[str]) -> set[str]:
    out: set[str] = set()
    for chunk in pattern_matches:
        out.update(tok.lower() for tok in chunk.split())
    return out


_MACRO_BOUNDARY_RE = re.compile(r"%(macro|mend)\b", re.IGNORECASE)
_STEP_IN_BODY_RE = re.compile(r"(?:^|;)\s*(?:data|proc)\b", re.IGNORECASE)


def _build_macro_node(
    name: str,
    head_orig: str,
    body_masked: str,
    body_orig: str,
    start: int,
    end: int,
    original: str,
    line_map: LineMap,
    program_id: str,
) -> MacroNode:
    params = _parse_params(head_orig)
    param_names = {p.name.lower() for p in params}
    locals_ = _names(_LOCAL_RE.findall(body_masked))
    locals_.update(t.lower() for t in _LET_RE.findall(body_masked))
    declared_globals = _names(_GLOBAL_RE.findall(body_masked))
    symput_targets = {t.lower() for t in _SYMPUT_RE.findall(body_orig)}

    amp_refs = {t.lower() for t in _AMP_RE.findall(body_masked)}
    reads_globals = sorted(amp_refs - param_names - locals_)
    writes_globals = sorted(declared_globals | symput_targets)

    dynamic = (
        "%do" in body_masked.lower()
        or "call execute" in body_orig.lower()
        or _STEP_IN_BODY_RE.search(body_masked) is not None
    )

    start_line = line_map.line_of(start)
    end_line = line_map.line_of(end)
    source = SourceSpan(
        relative_path="",  # filled by the caller (it knows the path)
        span=(start_line, end_line),
        line_count=end_line - start_line + 1,
        text=original[start : end + 1].strip(),
    )
    return MacroNode(
        id=f"macro::{name}",
        program=program_id,
        params=params,
        reads_globals=reads_globals,
        writes_globals=writes_globals,
        source=source,
        flags=["dynamic_codegen"] if dynamic else [],
    )


def extract_macros(
    masked: str,
    original: str,
    line_map: LineMap,
    program_id: str,
) -> tuple[list[MacroNode], list[tuple[int, int]]]:
    """Extract macro definitions and their lexical regions.

    Scans ``%macro``/``%mend`` boundaries by character offset (not statement
    start), so a function-style macro whose body is a bare expression with no
    terminating ``;`` (``%mend`` following the expression on the same logical
    statement) is still closed correctly.

    Parameters
    ----------
    masked
        Comment/string-masked source (boundaries inside strings/comments are gone).
    original
        Original source text (for raw block text, params, and symput targets).
    line_map
        Line map over ``original``.
    program_id
        ``PROGRAM:<...>`` id of the defining file.

    Returns
    -------
    tuple[list[MacroNode], list[tuple[int, int]]]
        ``(macros, regions)`` where each region is a ``[start, end)`` offset span
        of a ``%macro``…``%mend`` (used to scope out in-macro steps).

    Notes
    -----
    Handles nested definitions via a stack (CLAUDE.md §5: macro scoping). An
    unmatched ``%macro`` (no ``%mend``) is left unclosed and ignored rather than
    swallowing the rest of the file.
    """
    macros: list[MacroNode] = []
    regions: list[tuple[int, int]] = []
    stack: list[int] = []
    eof = len(masked) - 1

    for m in _MACRO_BOUNDARY_RE.finditer(masked):
        if m.group(1).lower() == "macro":
            stack.append(m.start())
            continue
        if not stack:  # stray %mend
            continue
        start = stack.pop()
        head_semi = masked.find(";", start)
        head_end = head_semi if head_semi != -1 else eof
        mend_semi = masked.find(";", m.end())
        end = mend_semi if mend_semi != -1 else eof

        head_match = re.match(r"%macro\s+(\w+)", masked[start:], re.IGNORECASE)
        name = head_match.group(1) if head_match else f"anon_{start}"
        head_orig = original[start:head_end]
        body_masked = masked[head_end + 1 : m.start()]
        body_orig = original[head_end + 1 : m.start()]

        node = _build_macro_node(
            name, head_orig, body_masked, body_orig, start, end,
            original, line_map, program_id,
        )
        macros.append(node)
        regions.append((start, end + 1))

    return macros, regions


def extract_macro_calls(
    statements: list[Statement],
    line_map: LineMap,
    macro_regions: list[tuple[int, int]],
) -> list[MacroCall]:
    """Find top-level macro invocations (outside any ``%macro``…``%mend``).

    Parameters
    ----------
    statements
        The file's statement stream.
    line_map
        Line map over the source.
    macro_regions
        Regions to exclude (calls inside a macro body belong to the macro).

    Returns
    -------
    list[MacroCall]
        Calls with ``macro_id`` left ``None`` (resolved later against the codebase
        macro set). Duplicate ``(name, line)`` pairs are removed.

    Notes
    -----
    Excludes macro-language keywords/functions (:data:`MACRO_NONCALL`) and
    ``%include`` (code, not a call). This is heuristic; see the OPEN QUESTION on
    distinguishing user macros from unknown macro functions.
    """
    calls: list[MacroCall] = []
    seen: set[tuple[str, int]] = set()
    for st in statements:
        if any(a <= st.start < b for (a, b) in macro_regions):
            continue
        for m in _CALL_RE.finditer(st.masked):
            name = m.group(1)
            if name.lower() in MACRO_NONCALL:
                continue
            line = line_map.line_of(st.start + m.start())
            key = (name.lower(), line)
            if key in seen:
                continue
            seen.add(key)
            calls.append(MacroCall(name=name, macro_id=None, line=line))
    return calls
