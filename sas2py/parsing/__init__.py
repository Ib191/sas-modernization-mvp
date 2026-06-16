"""SAS source parsing: tokenizer, block extraction, and macro strategy.

This subpackage is the front end consumed by the **inventory** stage
(CLAUDE.md §3.1). It turns raw ``.sas`` text into:

- a token stream (:mod:`sas2py.parsing.tokenizer`),
- elementary blocks with dataset/macro-var lineage
  (:mod:`sas2py.parsing.blocks`), and
- macro definitions with an EXPAND/FUNCTION resolution strategy
  (:mod:`sas2py.parsing.macros`, CLAUDE.md §6).

It is the layer where SAS's lexical quirks (comment styles, quoting, the macro
trigger characters ``%``/``&``, case-insensitivity, statement terminators) are
absorbed so that downstream stages work with structured artifacts.
"""

from __future__ import annotations

__all__: list[str] = []
