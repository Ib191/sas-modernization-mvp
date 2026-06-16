"""Single-script run harness (subprocess isolation) — shared by translator & orchestrator.

Runs one generated ``.py`` in a child process against the parquet/pickle datastore,
capturing stdout, stderr, and the exit code. It is the **shared** execution
primitive used both by the translator's per-file verification loop and by the
Stage 4 **orchestrator** (the canonical DAG executor, CLAUDE.md §3.4).

Isolation rationale
-------------------
Each step runs in its own process so a crash, a polluted global, or a stray
``sys.exit`` cannot corrupt the caller or another step. State is shared only
through the datastore (CLAUDE.md §4), addressed via environment variables the child
reads:

- ``SAS2PY_WORK``        — the datastore root;
- ``SAS2PY_INPUT_ROOT``  — the codebase folder (resolves ``file:`` inputs);
- ``SAS2PY_ISOLATED``    — ``"1"`` enables per-program WORK scoping (orchestrator);
- ``SAS2PY_SCOPE``       — the active program scope when isolated;
- ``PYTHONPATH``         — augmented so the child can ``import sas2py``.
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class RunResult:
    """Outcome of one subprocess script run.

    Attributes
    ----------
    returncode
        Child process exit code (``0`` = success / raised nothing).
    stdout, stderr
        Captured streams (``stderr`` carries the traceback on failure).
    timed_out
        ``True`` if the run exceeded the timeout and was killed.
    """

    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        """Whether the script exited 0 and did not time out."""
        return self.returncode == 0 and not self.timed_out

    @property
    def error_text(self) -> str:
        """Best available error text (traceback) for the debug loop."""
        return (self.stderr or self.stdout).strip()


def repo_root() -> Path:
    """Repository root (the directory containing the ``sas2py`` package)."""
    return Path(__file__).resolve().parent.parent


def run_script(
    py_path: Path,
    *,
    work_dir: Path,
    input_root: Path,
    clean: bool = False,
    timeout: float = 300.0,
    isolated: bool = False,
    scope: str | None = None,
) -> RunResult:
    """Execute one translated ``.py`` in a subprocess against ``work_dir``.

    Parameters
    ----------
    py_path
        The generated module to run.
    work_dir
        The datastore root (``SAS2PY_WORK``).
    input_root
        Codebase folder for resolving ``file:`` inputs (``SAS2PY_INPUT_ROOT``).
    clean
        If ``True``, empty ``work_dir`` before running (a clean run).
    timeout
        Seconds before the child is killed.
    isolated
        Enable per-program WORK isolation in the child's datastore
        (``SAS2PY_ISOLATED``). The orchestrator sets this; the translator does not.
    scope
        The active program scope when ``isolated`` (``SAS2PY_SCOPE``).

    Returns
    -------
    RunResult
        Captured exit code, stdout, and stderr.
    """
    work_dir = Path(work_dir)
    if clean and work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)

    root = repo_root()
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = os.pathsep.join(p for p in (str(root), existing_pp) if p)
    env["SAS2PY_WORK"] = str(work_dir.resolve())
    env["SAS2PY_INPUT_ROOT"] = str(Path(input_root).resolve())
    env["SAS2PY_ISOLATED"] = "1" if isolated else "0"
    if scope:
        env["SAS2PY_SCOPE"] = scope
    else:
        env.pop("SAS2PY_SCOPE", None)

    try:
        proc = subprocess.run(
            [sys.executable, str(py_path)],
            capture_output=True,
            text=True,
            env=env,
            cwd=str(root),
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return RunResult(
            returncode=124,
            stdout=exc.stdout or "" if isinstance(exc.stdout, str) else "",
            stderr=f"TimeoutExpired after {timeout}s",
            timed_out=True,
        )
    return RunResult(returncode=proc.returncode, stdout=proc.stdout, stderr=proc.stderr)
