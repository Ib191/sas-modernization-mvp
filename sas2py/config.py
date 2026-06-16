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

    Attributes
    ----------
    model
        Model identifier (default: latest capable Claude model).
    temperature
        Sampling temperature; ``0.0`` for deterministic translation.
    max_tokens
        Output token cap per request.
    """

    model: str = "claude-opus-4-8"
    temperature: float = 0.0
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

    float_rtol: float = 1.0e-9
    float_atol: float = 1.0e-12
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
    paths: Paths | None = None


@dataclass
class Secrets:
    """Secret values loaded from ``.env`` (CLAUDE.md §9, §11).

    Never serialized to ``config/`` or any committed artifact.

    Attributes
    ----------
    anthropic_api_key
        Key for the default LLM provider; required before any LLM-backed stage
        (translator, debugger) runs.
    """

    anthropic_api_key: str | None = None


# ---------------------------------------------------------------------------
# Loading (stubbed — I/O + parsing logic deferred)
# ---------------------------------------------------------------------------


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
        If the YAML is malformed or contains a key under a secret name (guard
        against secrets leaking into ``config/`` — CLAUDE.md §11).
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 1): parse YAML, resolve paths")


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

    Raises
    ------
    NotImplementedError
        Always, in Phase 0.
    """
    raise NotImplementedError("# TODO(phase 1): read .env via python-dotenv")
