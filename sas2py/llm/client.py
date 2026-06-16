"""LLM API wrapper (key from ``.env``) — CLAUDE.md §9.

A thin, provider-agnostic wrapper around the chat/completions API used by the
translator (§3.3) and debugger (§3.6). The default provider is **Anthropic
(Claude)**; the model id comes from ``config.yaml`` and the API key from ``.env``
via :class:`~sas2py.config.Secrets` (never from ``config/`` — CLAUDE.md §9, §11).

Pipeline placement
-------------------
Cross-cutting service for the two LLM-backed stages. Keeping all provider details
here means the stages depend only on this interface, not on a specific SDK.

Notes
-----
This wrapper is deliberately small: it does **not** know about SAS. The SAS→pandas
domain knowledge lives in :mod:`sas2py.llm.prompts` (the §5/§6 idiom guide), which
callers compose into the prompts they pass here.

OPEN QUESTION: multi-provider support. v1 targets Anthropic only; if another
provider is added, gate selection on a ``config.yaml`` field and read the matching
``.env`` key. The :class:`LLMClient` surface is intended to stay provider-neutral.
"""

from __future__ import annotations

from dataclasses import dataclass

from sas2py.config import Config, Secrets


@dataclass
class LLMResponse:
    """A normalized LLM completion result.

    Attributes
    ----------
    text
        The model's text output (e.g. generated Python, or a fix).
    model
        The model id that produced it.
    input_tokens, output_tokens
        Token usage, for cost/telemetry; ``None`` if unavailable.
    stop_reason
        Provider stop reason (e.g. ``"end_turn"``, ``"max_tokens"``), for
        detecting truncated output.
    """

    text: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    stop_reason: str | None = None


class LLMClient:
    """Provider wrapper for chat completions (default: Anthropic / Claude).

    Parameters
    ----------
    config
        Resolved configuration; supplies :class:`~sas2py.config.LLMSettings`
        (model, temperature, max tokens).
    secrets
        Loaded secrets; supplies the API key (from ``.env``).
    """

    def __init__(self, config: Config, secrets: Secrets) -> None:
        # No logic in Phase 0. Implementation will construct the provider SDK
        # client from config.llm + secrets.anthropic_api_key.
        raise NotImplementedError("# TODO(phase 2): init provider SDK from config/secrets")

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = None,
        max_tokens: int | None = None,
        temperature: float | None = None,
    ) -> LLMResponse:
        """Run a single completion request.

        Parameters
        ----------
        prompt
            User-content prompt (typically composed from
            :mod:`sas2py.llm.prompts`).
        system
            Optional system instruction (e.g. the SAS→pandas idiom guide).
        max_tokens
            Per-call override of ``config.llm.max_tokens``.
        temperature
            Per-call override of ``config.llm.temperature`` (default ``0.0`` for
            deterministic translation).

        Returns
        -------
        LLMResponse
            Normalized completion with text and usage metadata.

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.

        Notes
        -----
        Should surface a truncated ``stop_reason`` (e.g. ``max_tokens``) so the
        translator can react rather than emit half a module.
        """
        raise NotImplementedError("# TODO(phase 2): call provider, normalize response")
