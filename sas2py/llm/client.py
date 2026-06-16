"""LLM API wrapper (key from ``.env``) — CLAUDE.md §9.

A thin, **multi-provider** wrapper used by the translator (§3.3) and debugger
(§3.6). The active provider is chosen in ``config.yaml`` (``llm.provider``); the
API key comes from ``.env`` via :class:`~sas2py.config.Secrets` (never from
``config/`` — CLAUDE.md §9, §11). Two Azure-hosted providers are supported, one
selected at a time:

- :data:`PROVIDER_ANTHROPIC` — Claude via the Azure **Anthropic Messages** API
  (``system`` + ``messages`` + ``max_tokens``; ``anthropic-version`` header).
- :data:`PROVIDER_RESPONSES` — GPT via the Azure **OpenAI Responses** API
  (``instructions`` + ``input`` + ``max_output_tokens``; no version header).

Both normalize to the same :class:`LLMResponse`, so callers (and the
:class:`CompletionClient` protocol the translator depends on) are provider-neutral.

Implementation notes
--------------------
The conda env carries only ``pandas``, so this uses the **standard-library**
``urllib.request`` rather than ``httpx``/``requests``/an SDK. The auth header name
(``api-key`` vs ``x-api-key``) and whether ``temperature`` is sent are configurable
per provider; :meth:`LLMClient.smoke_test` makes one minimal call to confirm a
``200`` + text and auto-falls back between auth headers on ``401``.

Tests inject a fake satisfying :class:`CompletionClient` and **never hit Azure**.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from sas2py.config import Config, Secrets

logger = logging.getLogger(__name__)

# Provider keys (selected by ``config.llm.provider``). They differ in API shape:
# Anthropic uses /messages (system + messages); the Responses provider uses the
# Azure OpenAI /responses API (instructions + input + max_output_tokens).
PROVIDER_RESPONSES: str = "azure_openai_responses"
PROVIDER_ANTHROPIC: str = "azure_anthropic"

# Transient HTTP statuses worth retrying with backoff (rate limit / gateway / busy).
_RETRYABLE_STATUS: frozenset[int] = frozenset({429, 500, 502, 503, 504})
_MAX_RETRIES: int = 4
_BACKOFF_BASE_S: float = 1.5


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


@runtime_checkable
class CompletionClient(Protocol):
    """The minimal surface the translator/debugger depend on (mockable)."""

    def complete(
        self,
        prompt: str,
        *,
        system: str | None = ...,
        max_tokens: int | None = ...,
        temperature: float | None = ...,
    ) -> LLMResponse:
        """Run a single completion request and return normalized text."""
        ...


class LLMError(RuntimeError):
    """Raised when the LLM endpoint returns a non-200 or unparseable response."""


class LLMClient:
    """Azure-hosted Anthropic ``/messages`` client (stdlib ``urllib``).

    Parameters
    ----------
    config
        Resolved configuration; supplies :class:`~sas2py.config.LLMSettings`
        (endpoint, deployment/model, headers, temperature, max tokens).
    secrets
        Loaded secrets; supplies the API key (from ``.env``).

    Raises
    ------
    LLMError
        If no API key is available.
    """

    def __init__(self, config: Config, secrets: Secrets) -> None:
        self._llm = config.llm
        self._api_key = secrets.llm_api_key
        self._auth_header = self._llm.auth_header
        if not self._api_key:
            raise LLMError(
                "no API key found — set ANTHROPIC_AZURE_API_KEY in .env "
                "(see .env.example)."
            )

    # -- public API ----------------------------------------------------------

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
            Optional system instruction (the SAS→pandas idiom guide).
        max_tokens, temperature
            Per-call overrides of the configured defaults.

        Returns
        -------
        LLMResponse
            Normalized completion with text and usage metadata.

        Raises
        ------
        LLMError
            On transport failure or a non-200 / unparseable response.
        """
        return self._post(
            prompt,
            system=system,
            max_tokens=max_tokens,
            temperature=temperature,
            auth_header=self._auth_header,
        )

    def smoke_test(self) -> dict[str, object]:
        """Make one minimal call; confirm a 200 + text. Auto-fallback on 401.

        Returns
        -------
        dict
            ``{"ok": bool, "auth_header": str, "model": str, "text": str,
            "error": str | None}`` describing what worked — surfaced by
            ``translate --smoke-test``.
        """
        candidates = [self._auth_header]
        for alt in ("x-api-key", "api-key"):  # try the other header on 401
            if alt not in candidates:
                candidates.append(alt)

        last_error: str | None = None
        for header in candidates:
            try:
                resp = self._post(
                    "Reply with the single word: OK.",
                    system=None,
                    max_tokens=16,
                    temperature=0.0,
                    auth_header=header,
                )
            except LLMError as exc:
                last_error = str(exc)
                if "401" not in last_error and "403" not in last_error:
                    break  # a non-auth error won't be fixed by another header
                continue
            self._auth_header = header  # remember what worked
            return {
                "ok": bool(resp.text.strip()),
                "auth_header": header,
                "model": resp.model,
                "text": resp.text.strip(),
                "error": None,
            }
        return {
            "ok": False,
            "auth_header": self._auth_header,
            "model": self._llm.model,
            "text": "",
            "error": last_error,
        }

    # -- transport -----------------------------------------------------------

    def _is_responses(self) -> bool:
        """Whether the active provider speaks the Azure OpenAI Responses API."""
        return self._llm.provider == PROVIDER_RESPONSES

    def _build_request(
        self,
        prompt: str,
        system: str | None,
        max_tokens: int | None,
        temperature: float | None,
        auth_header: str,
    ) -> tuple[dict[str, object], dict[str, str]]:
        """Build the (body, headers) for the active provider's API shape."""
        cap = max_tokens or self._llm.max_tokens
        headers = {"content-type": "application/json", auth_header: self._api_key or ""}
        if self._is_responses():
            # Azure OpenAI Responses API: instructions (system) + input (user).
            body: dict[str, object] = {
                "model": self._llm.model,
                "input": prompt,
                "max_output_tokens": cap,
            }
            if system:
                body["instructions"] = system
        else:
            # Anthropic Messages API: system + messages.
            headers["anthropic-version"] = self._llm.anthropic_version
            body = {
                "model": self._llm.model,
                "max_tokens": cap,
                "messages": [{"role": "user", "content": prompt}],
            }
            if system:
                body["system"] = system
        # Some deployments (Anthropic here, GPT-5 reasoning) reject `temperature`.
        if self._llm.send_temperature:
            body["temperature"] = self._llm.temperature if temperature is None else temperature
        return body, headers

    def _post(
        self,
        prompt: str,
        *,
        system: str | None,
        max_tokens: int | None,
        temperature: float | None,
        auth_header: str,
    ) -> LLMResponse:
        body, headers = self._build_request(prompt, system, max_tokens, temperature, auth_header)
        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self._llm.base_url, data=data, headers=headers, method="POST"
        )
        last_exc: LLMError | None = None
        for attempt in range(1, _MAX_RETRIES + 1):
            try:
                with urllib.request.urlopen(req, timeout=120) as resp:  # noqa: S310 (configured URL)
                    payload = json.loads(resp.read().decode("utf-8"))
                if self._is_responses():
                    return _parse_responses_response(payload, fallback_model=self._llm.model)
                return _parse_messages_response(payload, fallback_model=self._llm.model)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "replace")[:500]
                last_exc = LLMError(f"HTTP {exc.code} from {self._llm.base_url}: {detail}")
                if exc.code not in _RETRYABLE_STATUS or attempt == _MAX_RETRIES:
                    raise last_exc from exc
            except urllib.error.URLError as exc:
                last_exc = LLMError(f"transport error to {self._llm.base_url}: {exc.reason}")
                if attempt == _MAX_RETRIES:
                    raise last_exc from exc
            delay = _BACKOFF_BASE_S * (2 ** (attempt - 1))
            logger.warning(
                "LLM call failed (%s); retry %d/%d in %.1fs",
                last_exc, attempt, _MAX_RETRIES - 1, delay,
            )
            time.sleep(delay)
        raise last_exc or LLMError("LLM call failed")  # pragma: no cover


def _parse_messages_response(payload: dict, fallback_model: str) -> LLMResponse:
    """Normalize an Anthropic ``/messages`` response into :class:`LLMResponse`."""
    blocks = payload.get("content", [])
    text = "".join(
        b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"
    )
    usage = payload.get("usage", {}) or {}
    return LLMResponse(
        text=text,
        model=str(payload.get("model", fallback_model)),
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        stop_reason=payload.get("stop_reason"),
    )


def _parse_responses_response(payload: dict, fallback_model: str) -> LLMResponse:
    """Normalize an Azure OpenAI ``/responses`` response into :class:`LLMResponse`.

    The text lives in ``output[] -> (type=message).content[] -> (type=output_text)``;
    ``status`` (e.g. ``"completed"``/``"incomplete"``) maps to ``stop_reason``.
    """
    text = ""
    for item in payload.get("output", []):
        if isinstance(item, dict) and item.get("type") == "message":
            for chunk in item.get("content", []):
                if isinstance(chunk, dict) and chunk.get("type") == "output_text":
                    text += chunk.get("text", "")
    usage = payload.get("usage", {}) or {}
    return LLMResponse(
        text=text,
        model=str(payload.get("model", fallback_model)),
        input_tokens=usage.get("input_tokens"),
        output_tokens=usage.get("output_tokens"),
        stop_reason=payload.get("status"),
    )
