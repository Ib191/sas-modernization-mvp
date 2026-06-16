"""LLM access for the transpiler: client wrapper + SAS→pandas prompt library.

Used by the **translator** (§3.3) and **debugger** (§3.6) stages. The API key is
loaded from ``.env`` (never ``config/`` — CLAUDE.md §9, §11) and threaded in via
:class:`~sas2py.config.Secrets`.

- :mod:`sas2py.llm.client`  — provider wrapper (default: Anthropic / Claude).
- :mod:`sas2py.llm.prompts` — prompt templates and the SAS→pandas idiom guide
  (the encoded §5 translation contract); its full content is filled in a later
  phase.
"""

from __future__ import annotations

__all__: list[str] = []
