"""Configuration and secret loading for the transpiler.

Splits **non-secret configuration** (``config/config.yaml`` → :class:`Config`)
from **secrets** (``.env`` → :class:`Secrets`), enforcing CLAUDE.md §9/§11: API
keys live only in ``.env`` and are never read from or written to ``config/``.

Pipeline placement
-------------------
Foundational, alongside :mod:`sas2py.models`. The CLI (``cli.py``) loads a
:class:`Config` + :class:`Secrets` once and threads them through all six stages.

Notes
-----
The configuration **dataclasses are defined concretely** (they are a structural
contract, like §7). The *loading functions* contain I/O/parsing logic and are
therefore stubbed for Phase 0.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# Configuration structure (concrete — mirrors config/config.yaml)
# ---------------------------------------------------------------------------


@dataclass
class LLMSettings:
    """LLM parameters for the translator/debugger (CLAUDE.md §9, llm/client.py).

    Covers the Azure-hosted Anthropic ``/messages`` endpoint used in v1. The exact
    Azure auth header and whether the request body ``model`` must be the deployment
    name are *uncertain* and therefore configurable — verified by the client's
    ``--smoke-test`` (see :mod:`sas2py.llm.client`).

    Attributes
    ----------
    provider
        Provider key (``"azure_anthropic"`` for v1).
    base_url
        Full ``/messages`` endpoint URL.
    deployment
        Azure deployment name.
    model
        Value sent as the request body ``model`` (defaults to ``deployment``).
    anthropic_version
        ``anthropic-version`` header value.
    auth_header
        Header carrying the API key (``"api-key"``; falls back to ``"x-api-key"``
        on 401 during the smoke test).
    temperature
        Sampling temperature; ``0.0`` for deterministic translation.
    max_tokens
        Output token cap per request.
    """

    provider: str = "azure_anthropic"
    base_url: str = ""
    deployment: str = ""
    model: str = "claude-opus-4-8"
    anthropic_version: str = "2023-06-01"
    auth_header: str = "api-key"
    temperature: float = 0.0
    send_temperature: bool = True
    max_tokens: int = 8192


@dataclass
class TargetSettings:
    """Target-language settings (CLAUDE.md §9).

    Attributes
    ----------
    library
        Canonical target library; ``"pandas"`` for v1.
    use_duckdb_for_sql
        Optional DuckDB path for PROC SQL-heavy translation (documented, off by
        default).
    """

    library: str = "pandas"
    use_duckdb_for_sql: bool = False


@dataclass
class Tolerances:
    """Reconciliation tolerances (CLAUDE.md §2; consumed by reconcile.py).

    Attributes
    ----------
    float_rtol, float_atol
        Relative/absolute tolerance for numeric comparison.
    treat_missing_as_equal
        Match SAS numeric missing (``.`` and special missings) exactly rather
        than via NaN-equality, honoring their "smallest value" sort semantics
        (CLAUDE.md §5: missing values).
    strip_trailing_blanks
        Compare CHAR columns ignoring fixed-width trailing blanks
        (CLAUDE.md §5: char vars).
    case_sensitive_char
        Whether CHAR comparison is case-sensitive (SAS values are; names are not).
    """

    float_rtol: float = 1.0e-6
    float_atol: float = 1.0e-9
    treat_missing_as_equal: bool = True
    strip_trailing_blanks: bool = True
    case_sensitive_char: bool = True


@dataclass
class AttemptLimits:
    """Debugger iteration limits (CLAUDE.md §3.6).

    Attributes
    ----------
    per_file_limit
        Maximum debug attempts per non-reconciling file before it is reported as
        unresolved (never silently marked done — CLAUDE.md §3.6, §11).
    """

    per_file_limit: int = 5


@dataclass
class OrchestratorSettings:
    """DAG-executor settings (CLAUDE.md §3.4).

    Attributes
    ----------
    max_parallelism
        Degree of independent-branch parallelism.
    fail_fast
        Stop the whole run on first node failure, or continue other branches.
    """

    max_parallelism: int = 4
    fail_fast: bool = False


@dataclass
class ModelPrice:
    """Per-1,000-token input/output price for one model (telemetry cost estimate).

    Prices are non-secret and deployment-specific (Azure custom pricing), so they
    live in ``config.yaml`` and default to ``0.0`` (cost reported as ``0`` until set).

    Attributes
    ----------
    input_per_1k, output_per_1k
        Currency cost per 1,000 input / output tokens.
    """

    input_per_1k: float = 0.0
    output_per_1k: float = 0.0


@dataclass
class Pricing:
    """Token pricing table used to turn token usage into a $ estimate (telemetry).

    Attributes
    ----------
    models
        ``model id -> ModelPrice``. The model id is the value the provider returns
        in :class:`~sas2py.llm.client.LLMResponse.model`.
    default
        Fallback price for models not listed in ``models``.
    """

    models: dict[str, ModelPrice] = field(default_factory=dict)
    default: ModelPrice = field(default_factory=ModelPrice)

    def price_for(self, model: str | None) -> ModelPrice:
        """Return the configured price for ``model`` (or the default)."""
        if model is not None and model in self.models:
            return self.models[model]
        return self.default

    def cost(self, model: str | None, input_tokens: int | None, output_tokens: int | None) -> float:
        """Estimate the $ cost of one call from its token usage."""
        price = self.price_for(model)
        return round(
            (input_tokens or 0) / 1000.0 * price.input_per_1k
            + (output_tokens or 0) / 1000.0 * price.output_per_1k,
            6,
        )


@dataclass
class Paths:
    """Resolved workspace paths (CLAUDE.md §8 layout).

    All paths are absolute once resolved against the repo root. Mirrors the
    ``paths:`` block of ``config.yaml``.
    """

    sas_src: Path
    input: Path
    expected: Path
    built: Path
    work: Path
    output: Path


@dataclass
class Config:
    """Top-level non-secret configuration (CLAUDE.md §9).

    The parsed form of ``config/config.yaml``. Contains **no secrets** — those are
    in :class:`Secrets`.
    """

    llm: LLMSettings = field(default_factory=LLMSettings)
    target: TargetSettings = field(default_factory=TargetSettings)
    tolerances: Tolerances = field(default_factory=Tolerances)
    attempts: AttemptLimits = field(default_factory=AttemptLimits)
    orchestrator: OrchestratorSettings = field(default_factory=OrchestratorSettings)
    pricing: Pricing = field(default_factory=Pricing)
    paths: Paths | None = None


@dataclass
class Secrets:
    """Secret values loaded from ``.env`` (CLAUDE.md §9, §11).

    Never serialized to ``config/`` or any committed artifact.

    Attributes
    ----------
    azure_api_key
        Key for the Azure-hosted Anthropic endpoint (``ANTHROPIC_AZURE_API_KEY``);
        required before any LLM-backed stage (translator, debugger) runs.
    anthropic_api_key
        Direct-Anthropic key (``ANTHROPIC_API_KEY``), kept for back-compat.
    """

    azure_api_key: str | None = None
    anthropic_api_key: str | None = None

    @property
    def llm_api_key(self) -> str | None:
        """The key to use for the configured provider (Azure preferred)."""
        return self.azure_api_key or self.anthropic_api_key


# ---------------------------------------------------------------------------
# Loading — dependency-free (the conda env carries only pandas, so we parse the
# small, fixed-shape config.yaml and .env ourselves rather than require pyyaml /
# python-dotenv).
# ---------------------------------------------------------------------------

# Keys that must never appear in config/ (secrets belong in .env — CLAUDE.md §11).
_FORBIDDEN_CONFIG_KEYS: frozenset[str] = frozenset(
    {"api_key", "anthropic_api_key", "anthropic_azure_api_key", "azure_api_key", "secret"}
)


def _coerce_scalar(raw: str) -> object:
    """Coerce a YAML scalar string to bool / int / float / None / str."""
    s = raw.strip()
    if (s.startswith('"') and s.endswith('"')) or (s.startswith("'") and s.endswith("'")):
        return s[1:-1]
    low = s.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    if low in ("null", "~", ""):
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)  # handles 1.0e-9 style
    except ValueError:
        return s


def _strip_inline_comment(value: str) -> str:
    """Drop a ``# ...`` inline comment that is not inside quotes."""
    in_single = in_double = False
    for i, ch in enumerate(value):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or value[i - 1].isspace():
                return value[:i]
    return value


def parse_simple_yaml(text: str) -> dict[str, object]:
    """Parse the indentation-nested map subset of YAML used by ``config.yaml``.

    Supports nested mappings (2-space indent), scalar coercion, ``#`` comments and
    inline comments, and quoted strings. Lists and multi-line scalars are *not*
    supported (and not used by ``config.yaml``).

    Parameters
    ----------
    text
        YAML document text.

    Returns
    -------
    dict
        Nested ``dict`` of plain Python scalars.

    Raises
    ------
    ValueError
        On inconsistent indentation that cannot be resolved to a parent.
    """
    root: dict[str, object] = {}
    # Stack of (indent, mapping) frames; root has indent -1.
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]
    for lineno, rawline in enumerate(text.splitlines(), start=1):
        line = rawline.rstrip()
        stripped = line.lstrip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(stripped)
        if ":" not in stripped:
            raise ValueError(f"config.yaml line {lineno}: expected 'key: value'")
        key, _, rest = stripped.partition(":")
        key = key.strip()
        value = _strip_inline_comment(rest).strip()
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise ValueError(f"config.yaml line {lineno}: bad indentation")
        parent = stack[-1][1]
        if value == "":  # opens a nested mapping
            child: dict[str, object] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _coerce_scalar(value)
    return root


def _section(data: dict[str, object], name: str) -> dict[str, object]:
    sec = data.get(name)
    return sec if isinstance(sec, dict) else {}


def load_config(config_path: Path, repo_root: Path | None = None) -> Config:
    """Parse ``config/config.yaml`` into a :class:`Config`.

    Parameters
    ----------
    config_path
        Path to the YAML config file.
    repo_root
        Root used to resolve the relative ``paths:`` entries into absolute
        :class:`Paths`. Defaults to ``config_path``'s grandparent.

    Returns
    -------
    Config
        Fully populated configuration with resolved, absolute paths.

    Raises
    ------
    FileNotFoundError
        If ``config_path`` does not exist.
    ValueError
        If the YAML contains a key under a secret name (guard against secrets
        leaking into ``config/`` — CLAUDE.md §11).
    """
    if not config_path.is_file():
        raise FileNotFoundError(f"config not found: {config_path}")
    root = repo_root or config_path.parent.parent
    data = parse_simple_yaml(config_path.read_text(encoding="utf-8"))

    _guard_no_secrets(data)

    # The active provider is selected by ``llm.provider`` and configured under
    # ``llm.providers.<name>``. A flat ``llm:`` block (no ``providers``) is still
    # accepted for back-compat — its fields are read directly.
    llm = _section(data, "llm")
    provider = str(llm.get("provider", "azure_anthropic"))
    providers = _section(llm, "providers")
    src = _section(providers, provider) or llm
    deployment = str(src.get("deployment", "") or "")
    llm_settings = LLMSettings(
        provider=provider,
        base_url=str(src.get("base_url", "") or ""),
        deployment=deployment,
        model=str(src.get("model", deployment) or deployment or "claude-opus-4-8"),
        anthropic_version=str(src.get("anthropic_version", "2023-06-01")),
        auth_header=str(src.get("auth_header", "api-key")),
        temperature=float(src.get("temperature", llm.get("temperature", 0.0))),  # type: ignore[arg-type]
        send_temperature=bool(src.get("send_temperature", True)),
        max_tokens=int(src.get("max_tokens", 8192)),  # type: ignore[arg-type]
    )

    target = _section(data, "target")
    target_settings = TargetSettings(
        library=str(target.get("library", "pandas")),
        use_duckdb_for_sql=bool(target.get("use_duckdb_for_sql", False)),
    )

    tol = _section(data, "tolerances")
    tolerances = Tolerances(
        float_rtol=float(tol.get("float_rtol", 1.0e-9)),  # type: ignore[arg-type]
        float_atol=float(tol.get("float_atol", 1.0e-12)),  # type: ignore[arg-type]
        treat_missing_as_equal=bool(tol.get("treat_missing_as_equal", True)),
        strip_trailing_blanks=bool(tol.get("strip_trailing_blanks", True)),
        case_sensitive_char=bool(tol.get("case_sensitive_char", True)),
    )

    att = _section(data, "attempts")
    attempts = AttemptLimits(per_file_limit=int(att.get("per_file_limit", 5)))  # type: ignore[arg-type]

    orch = _section(data, "orchestrator")
    orchestrator = OrchestratorSettings(
        max_parallelism=int(orch.get("max_parallelism", 4)),  # type: ignore[arg-type]
        fail_fast=bool(orch.get("fail_fast", False)),
    )

    pricing = _parse_pricing(_section(data, "pricing"))

    paths = _resolve_paths(_section(data, "paths"), root)

    return Config(
        llm=llm_settings,
        target=target_settings,
        tolerances=tolerances,
        attempts=attempts,
        orchestrator=orchestrator,
        pricing=pricing,
        paths=paths,
    )


def _parse_pricing(pricing: dict[str, object]) -> Pricing:
    """Build a :class:`Pricing` table from the ``pricing:`` config section."""

    def _price(block: object) -> ModelPrice:
        b = block if isinstance(block, dict) else {}
        return ModelPrice(
            input_per_1k=float(b.get("input_per_1k", 0.0)),  # type: ignore[arg-type]
            output_per_1k=float(b.get("output_per_1k", 0.0)),  # type: ignore[arg-type]
        )

    models_section = pricing.get("models")
    models: dict[str, ModelPrice] = {}
    if isinstance(models_section, dict):
        models = {str(name): _price(block) for name, block in models_section.items()}
    return Pricing(models=models, default=_price(pricing.get("default")))


def _guard_no_secrets(data: dict[str, object]) -> None:
    """Raise if any (possibly nested) key looks like a secret (CLAUDE.md §11)."""
    for key, value in data.items():
        if key.lower() in _FORBIDDEN_CONFIG_KEYS:
            raise ValueError(f"secret-like key '{key}' must live in .env, not config/")
        if isinstance(value, dict):
            _guard_no_secrets(value)


def _resolve_paths(paths: dict[str, object], root: Path) -> Paths | None:
    if not paths:
        return None

    def _abs(key: str, default: str) -> Path:
        raw = str(paths.get(key, default))
        p = Path(raw)
        return p if p.is_absolute() else (root / p)

    return Paths(
        sas_src=_abs("sas_src", "workspace/sas_src"),
        input=_abs("input", "workspace/input"),
        expected=_abs("expected", "workspace/expected"),
        built=_abs("built", "workspace/built"),
        work=_abs("work", "workspace/work"),
        output=_abs("output", "workspace/output"),
    )


def load_secrets(env_path: Path | None = None) -> Secrets:
    """Load secrets from ``.env`` (never from ``config/``) — CLAUDE.md §9, §11.

    Parameters
    ----------
    env_path
        Path to the ``.env`` file; defaults to ``.env`` at the repo root. Values
        already present in the process environment take precedence.

    Returns
    -------
    Secrets
        Secret values; fields are ``None`` when unset.
    """
    env: dict[str, str] = {}
    if env_path is not None and env_path.is_file():
        env = _parse_dotenv(env_path.read_text(encoding="utf-8"))

    import os

    def _get(name: str) -> str | None:
        return os.environ.get(name) or env.get(name) or None

    return Secrets(
        azure_api_key=_get("ANTHROPIC_AZURE_API_KEY"),
        anthropic_api_key=_get("ANTHROPIC_API_KEY"),
    )


def _parse_dotenv(text: str) -> dict[str, str]:
    """Parse ``KEY=value`` lines from a ``.env`` file (quotes/optional ``export``)."""
    out: dict[str, str] = {}
    for rawline in text.splitlines():
        line = rawline.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export ") :]
        key, _, val = line.partition("=")
        key = key.strip()
        val = val.strip()
        if (val.startswith('"') and val.endswith('"')) or (
            val.startswith("'") and val.endswith("'")
        ):
            val = val[1:-1]
        out[key] = val
    return out
