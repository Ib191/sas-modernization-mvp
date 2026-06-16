"""Heuristic lexical front end for SAS source (CLAUDE.md §3.1).

This is intentionally **not** a full SAS grammar or AST (see the task scope). It
provides just enough lexing for the inventory stage to find statement and block
boundaries reliably:

- :func:`decode_source` — robust decoding with a cp1252/latin-1 fallback.
- :func:`mask_comments_and_strings` — blanks out comment and string *content*
  (preserving length and newlines) so that a ``;`` inside a comment/string never
  terminates a statement and ``%``/``&`` inside them are not mistaken for macro
  triggers (CLAUDE.md §5).
- :class:`LineMap` — offset → 1-based line number.
- :func:`split_statements` — split masked text on real ``;`` into
  :class:`Statement` records, handling ``datalines``/``cards`` raw-data blocks.

Downstream, :mod:`sas2py.parsing.blocks` and :mod:`sas2py.parsing.macros` consume
the :class:`Statement` stream.
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass
from pathlib import Path

# Decoding order: prefer utf-8; fall back to cp1252 then latin-1. latin-1 maps
# every byte, so it is the guaranteed last resort (CLAUDE.md §5: encoding).
_ENCODINGS: tuple[str, ...] = ("utf-8", "cp1252", "latin-1")

# Keywords that introduce an inline raw-data block whose body must not be lexed as
# code. ``*4`` variants are terminated by ``;;;;`` instead of ``;``.
_DATALINES_KEYWORDS: frozenset[str] = frozenset(
    {"datalines", "cards", "lines", "datalines4", "cards4", "lines4"}
)

_FIRST_WORD_RE = re.compile(r"\s*(%?[A-Za-z_]\w*)")


def decode_source(path: Path) -> tuple[str, bool]:
    """Read a ``.sas`` file as text, never crashing on a decode error.

    Parameters
    ----------
    path
        File to read.

    Returns
    -------
    tuple[str, bool]
        ``(text, used_fallback)`` where ``used_fallback`` is ``True`` if decoding
        required a non-utf-8 codec (the caller should flag ``encoding_fallback``).

    Notes
    -----
    SAS files are frequently cp1252/latin-1 (CLAUDE.md §5: encoding). Newlines are
    normalized to ``\\n`` so offsets and line numbers are stable across platforms.
    """
    raw = path.read_bytes()
    for i, enc in enumerate(_ENCODINGS):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        return text, i != 0
    # Unreachable: latin-1 always succeeds, but stay defensive.
    text = raw.decode("latin-1", errors="replace")
    return text.replace("\r\n", "\n").replace("\r", "\n"), True


class LineMap:
    """Map character offsets to 1-based line numbers for a text buffer."""

    def __init__(self, text: str) -> None:
        # Offset at which each line starts; line 1 starts at offset 0.
        self._starts: list[int] = [0]
        for m in re.finditer(r"\n", text):
            self._starts.append(m.end())

    def line_of(self, offset: int) -> int:
        """Return the 1-based line number containing ``offset``."""
        return bisect.bisect_right(self._starts, offset)


def mask_comments_and_strings(text: str) -> str:
    """Replace comment/string *content* with spaces, preserving length & newlines.

    The returned buffer is the same length as ``text`` (so offsets map 1:1 back to
    the original) but contains no comment or string characters. Real statement
    terminators (``;``) and macro triggers (``%``/``&``) survive only where they
    are actually code.

    Parameters
    ----------
    text
        Original SAS source.

    Returns
    -------
    str
        Masked source of identical length.

    Notes
    -----
    Handles the three SAS comment forms and both quote styles (CLAUDE.md §5):

    - ``/* ... */`` block comments (a ``;`` inside is inert),
    - ``* ... ;`` statement comments (only when ``*`` starts a statement),
    - ``%* ... ;`` macro comments,
    - ``'...'`` / ``"..."`` strings with doubled-quote escaping.
    """
    n = len(text)
    out: list[str] = []
    i = 0
    at_stmt_start = True  # True at start and immediately after a real ';'

    def blank(ch: str) -> str:
        return "\n" if ch == "\n" else " "

    while i < n:
        ch = text[i]
        nxt = text[i + 1] if i + 1 < n else ""

        if ch == "/" and nxt == "*":  # /* block comment */
            out.append("  ")
            i += 2
            while i < n and not (text[i] == "*" and i + 1 < n and text[i + 1] == "/"):
                out.append(blank(text[i]))
                i += 1
            if i < n:  # consume closing */
                out.append("  ")
                i += 2
            continue

        if ch == "%" and nxt == "*":  # %* macro comment ;
            out.append("  ")
            i += 2
            while i < n and text[i] != ";":
                out.append(blank(text[i]))
                i += 1
            if i < n:  # keep the terminating ';'
                out.append(";")
                i += 1
            at_stmt_start = True
            continue

        if ch == "*" and at_stmt_start:  # * statement comment ;
            out.append(" ")
            i += 1
            while i < n and text[i] != ";":
                out.append(blank(text[i]))
                i += 1
            if i < n:
                out.append(";")
                i += 1
            at_stmt_start = True
            continue

        if ch == "'" or ch == '"':  # quoted string
            quote = ch
            out.append(blank(ch))
            i += 1
            at_stmt_start = False
            while i < n:
                if text[i] == quote:
                    if i + 1 < n and text[i + 1] == quote:  # escaped doubled quote
                        out.append("  ")
                        i += 2
                        continue
                    out.append(blank(text[i]))  # closing quote
                    i += 1
                    break
                out.append(blank(text[i]))
                i += 1
            continue

        # Normal code character.
        out.append(ch)
        if ch == ";":
            at_stmt_start = True
        elif not ch.isspace():
            at_stmt_start = False
        i += 1

    return "".join(out)


@dataclass
class Statement:
    """One ``;``-terminated SAS statement.

    Attributes
    ----------
    masked
        Masked text of the statement (no comments/strings), excluding the ``;``.
    orig
        Original text of the same span (comments/strings intact) — used to recover
        quoted paths that masking blanked out.
    start, end
        Character offsets into the source: ``start`` is the first char of the
        statement; ``end`` is the offset of the terminating ``;`` (or end-of-file
        for an unterminated trailing statement).
    line
        1-based line number of ``start``.
    first_word
        Lower-cased leading token (including a leading ``%``), or ``""``.
    """

    masked: str
    orig: str
    start: int
    end: int
    line: int
    first_word: str


def _first_word(masked_segment: str) -> str:
    m = _FIRST_WORD_RE.match(masked_segment)
    return m.group(1).lower() if m else ""


def split_statements(masked: str, original: str, line_map: LineMap) -> list[Statement]:
    """Split masked source into :class:`Statement` records on real ``;``.

    Parameters
    ----------
    masked
        Output of :func:`mask_comments_and_strings`.
    original
        The original source (same length as ``masked``).
    line_map
        Line map over the original source.

    Returns
    -------
    list[Statement]
        Non-empty statements in source order. ``datalines``/``cards`` raw-data
        bodies are skipped so their content is never lexed as statements
        (CLAUDE.md §5).
    """
    statements: list[Statement] = []
    n = len(masked)
    i = 0
    seg_start = 0
    while i < n:
        if masked[i] == ";":
            stmt = _make_statement(masked, original, seg_start, i, line_map)
            if stmt is not None:
                statements.append(stmt)
                if stmt.first_word in _DATALINES_KEYWORDS:
                    i, seg_start = _skip_datalines(
                        masked, i + 1, four="4" in stmt.first_word
                    )
                    continue
            seg_start = i + 1
        i += 1

    tail = _make_statement(masked, original, seg_start, n, line_map)
    if tail is not None:
        statements.append(tail)
    return statements


def _make_statement(
    masked: str, original: str, seg_start: int, end: int, line_map: LineMap
) -> Statement | None:
    """Build a :class:`Statement`, anchored at its first non-whitespace char.

    Returns ``None`` for whitespace-only segments. Anchoring ``start`` past leading
    whitespace keeps a block's span line accurate even when it follows the previous
    statement's trailing newline.
    """
    seg = masked[seg_start:end]
    lead = len(seg) - len(seg.lstrip())
    start = seg_start + lead
    if start >= end:  # whitespace-only segment
        return None
    masked_seg = masked[start:end]
    return Statement(
        masked=masked_seg,
        orig=original[start:end],
        start=start,
        end=end,
        line=line_map.line_of(start),
        first_word=_first_word(masked_seg),
    )


def _skip_datalines(masked: str, pos: int, *, four: bool) -> tuple[int, int]:
    """Skip an inline raw-data block, returning ``(new_i, new_seg_start)``.

    The block ends at a line whose only content is ``;`` (or ``;;;;`` for the
    ``*4`` forms). The scan resumes immediately after that terminator line.
    """
    n = len(masked)
    terminator = ";;;;" if four else ";"
    line_start = pos
    i = pos
    while i < n:
        if masked[i] == "\n":
            line = masked[line_start:i].strip()
            if line == terminator:
                return i + 1, i + 1
            line_start = i + 1
        i += 1
    # Reached EOF without an explicit terminator.
    return n, n
