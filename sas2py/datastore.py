"""Parquet-backed emulation of the SAS WORK / libname store (CLAUDE.md §4).

SAS shares global *dataset* state across steps and files (the WORK library and
assigned libnames). We emulate that explicitly by materializing every intermediate
to a file under ``workspace/work/``. Each generated module reads its inputs from,
and writes its outputs to, this store — which is exactly what makes every file
independently runnable, debuggable, and reconcilable, and makes the data contracts
between steps explicit.

Keys are the **dataset ids** used throughout the pipeline:

- ``"<libref>.<name>"`` — a SAS dataset (a WORK/libname member);
- ``"file:<path>"`` — an external file (csv/excel/sas7bdat). On first read the
  physical file is loaded (relative to the input root) and cached into the store.

Generated modules use the module-level :func:`load` / :func:`save` convenience
functions, which resolve a default :class:`DataStore` from environment variables
(set by the run harness): ``SAS2PY_WORK`` (the WORK root), ``SAS2PY_INPUT_ROOT``
(the codebase folder, for resolving ``file:`` ids), and — when the orchestrator
runs — ``SAS2PY_ISOLATED`` / ``SAS2PY_SCOPE``.

WORK isolation (CLAUDE.md §4; orchestrator Stage 4)
---------------------------------------------------
SAS ``WORK`` is **per-session**: same-named WORK datasets in independent programs
are different tables. In **isolated** mode the store scopes any WORK dataset
(libref ``work`` / unqualified) to a per-program subdirectory, while permanent
librefs and ``file:`` ids resolve to a single **shared** store (true cross-program
lineage). In the default **flat** mode (``isolated=False``) every id resolves under
one root — preserving the original single-run behavior used by the translator's
per-file verification.

Storage format
--------------
Parquet is preferred (CLAUDE.md §4, via ``pyarrow``). If ``pyarrow`` is
unavailable the store transparently falls back to pickle so flows still run; both
preserve pandas dtypes faithfully (CLAUDE.md §2/§5).
"""

from __future__ import annotations

import importlib.util
import logging
import os
import re
import shutil
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    import pandas as pd

logger = logging.getLogger(__name__)

# Prefer parquet (§4); fall back to pickle so a missing engine never blocks a run.
# OPEN QUESTION: CLAUDE.md §4 mandates parquet for intermediates. The conda env
# may lack pyarrow; pickle is a faithful, dependency-free fallback that preserves
# dtypes. Revisit once the deployment env reliably carries pyarrow.
_PARQUET_OK: bool = importlib.util.find_spec("pyarrow") is not None
_EXT: str = ".parquet" if _PARQUET_OK else ".pkl"

_DELIMITED = {".csv", ".tsv", ".txt", ".dat"}
_EXCEL = {".xlsx", ".xls", ".xlsm"}
_SAS = {".sas7bdat", ".xpt"}

_SAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


def safe_filename(dataset_id: str) -> str:
    """Map a dataset id to a filesystem-safe stem (collision-free for our ids)."""
    return _SAFE_RE.sub("_", dataset_id).strip("_")


def is_work_id(dataset_id: str) -> bool:
    """Whether ``dataset_id`` is a temporary WORK dataset (per-session scope).

    ``file:`` ids are external (shared); a ``<libref>.<name>`` id is WORK only when
    its libref is ``work``; an unqualified name defaults to ``work`` (SAS rule).
    """
    if dataset_id.startswith("file:"):
        return False
    libref = dataset_id.split(".", 1)[0] if "." in dataset_id else "work"
    return libref.lower() == "work"


class DataStore:
    """A file-backed key-value store of datasets keyed by dataset id (§4).

    Parameters
    ----------
    work_root
        Base directory for materialized datasets (``workspace/work/``). Created if
        missing.
    input_root
        Root for resolving ``file:<path>`` ids to physical files (the codebase
        folder). Defaults to the current directory.
    isolated
        When ``True``, WORK datasets are scoped per :attr:`scope` and permanent /
        ``file:`` ids go to a single shared store (orchestrator mode). When
        ``False`` (default), all ids resolve flat under ``work_root`` (translator
        mode — preserves prior behavior).
    scope
        The active program scope for WORK isolation (set per program by the
        orchestrator); ignored when ``isolated`` is ``False``.
    """

    def __init__(
        self,
        work_root: Path,
        input_root: Path | None = None,
        *,
        isolated: bool = False,
        scope: str | None = None,
    ) -> None:
        self.work_root = Path(work_root)
        self.input_root = Path(input_root) if input_root is not None else Path(".")
        self.isolated = isolated
        self.scope = scope
        self.work_root.mkdir(parents=True, exist_ok=True)
        self._index: dict[str, Path] = {}

    def set_scope(self, scope: str | None) -> None:
        """Set the active per-program WORK scope (isolated mode)."""
        self.scope = scope
        self._index.clear()

    # -- path resolution -----------------------------------------------------

    def _base_dir(self, dataset_id: str) -> Path:
        if not self.isolated:
            return self.work_root  # flat layout (backward compatible)
        if is_work_id(dataset_id):
            return self.work_root / "_work" / safe_filename(self.scope or "_noscope")
        return self.work_root / "_shared"

    def path_for(self, dataset_id: str) -> Path:
        """Return the path backing ``dataset_id`` (may not yet exist)."""
        path = self._base_dir(dataset_id) / f"{safe_filename(dataset_id)}{_EXT}"
        self._index[dataset_id] = path
        return path

    def exists(self, dataset_id: str) -> bool:
        """Whether ``dataset_id`` is already materialized in its store location."""
        return self.path_for(dataset_id).exists()

    def can_resolve(self, dataset_id: str) -> bool:
        """Whether a :meth:`load` would succeed without a producer running.

        ``True`` if the dataset is already materialized, or it is a ``file:`` id
        whose physical file exists (so it can be ingested on demand).
        """
        if self.exists(dataset_id):
            return True
        if dataset_id.startswith("file:"):
            rel = dataset_id[len("file:") :]
            return (self.input_root / rel).is_file() or Path(rel).is_file()
        return False

    # -- read / write --------------------------------------------------------

    def load(self, dataset_id: str) -> "pd.DataFrame":
        """Load ``dataset_id`` into a DataFrame.

        For a ``file:`` id, the physical file is read (and cached) on first access.
        For a SAS dataset id, the WORK parquet/pickle is read.

        Raises
        ------
        FileNotFoundError
            If a SAS dataset has not been produced yet or a ``file:`` input is
            missing — surfaced by the caller as a flow failure.
        """
        path = self.path_for(dataset_id)
        if path.exists():
            return _read_store(path)
        if dataset_id.startswith("file:"):
            frame = self._read_physical_for(dataset_id)
            self.save(dataset_id, frame)  # cache into the store
            return frame
        raise FileNotFoundError(
            f"dataset '{dataset_id}' is not materialized at {path} "
            "(missing input or a not-yet-produced intermediate)."
        )

    def save(self, dataset_id: str, frame: "pd.DataFrame") -> Path:
        """Materialize ``frame`` as the store member ``dataset_id``; return its path."""
        path = self.path_for(dataset_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        _write_store(path, frame)
        return path

    def clear_work(self) -> None:
        """Delete all WORK intermediates for a clean re-run (input/ untouched)."""
        if self.work_root.exists():
            shutil.rmtree(self.work_root)
        self.work_root.mkdir(parents=True, exist_ok=True)
        self._index.clear()

    # -- physical file ingestion --------------------------------------------

    def _read_physical_for(self, dataset_id: str) -> "pd.DataFrame":
        rel = dataset_id[len("file:") :]
        candidates = [self.input_root / rel, Path(rel)]
        for cand in candidates:
            if cand.is_file():
                return _read_physical(cand)
        raise FileNotFoundError(
            f"external input '{dataset_id}' not found under {self.input_root} "
            f"(looked for {rel})."
        )


# ---------------------------------------------------------------------------
# Storage backend (parquet preferred, pickle fallback)
# ---------------------------------------------------------------------------


def _read_store(path: Path) -> "pd.DataFrame":
    import pandas as pd

    if path.suffix == ".parquet":
        return pd.read_parquet(path)
    return pd.read_pickle(path)


def _write_store(path: Path, frame: "pd.DataFrame") -> None:
    if path.suffix == ".parquet":
        frame.to_parquet(path, index=False)
    else:
        frame.to_pickle(path)


def _read_physical(path: Path) -> "pd.DataFrame":
    """Read an external physical file with the reader for its extension."""
    import pandas as pd

    ext = path.suffix.lower()
    if ext in _DELIMITED:
        sep = "\t" if ext == ".tsv" else ","
        return pd.read_csv(path, sep=sep)
    if ext in _EXCEL:
        return pd.read_excel(path)  # may require openpyxl; surfaced clearly if absent
    if ext in _SAS:
        return pd.read_sas(path)
    # Unknown extension: best-effort delimited read.
    return pd.read_csv(path)


# ---------------------------------------------------------------------------
# Module-level convenience API (used by generated modules)
# ---------------------------------------------------------------------------

_default_store: DataStore | None = None


def _store() -> DataStore:
    """Lazily build the default store from the run-harness environment variables."""
    global _default_store
    if _default_store is None:
        work = Path(os.environ.get("SAS2PY_WORK", "workspace/work"))
        inp = Path(os.environ.get("SAS2PY_INPUT_ROOT", "."))
        isolated = os.environ.get("SAS2PY_ISOLATED") == "1"
        scope = os.environ.get("SAS2PY_SCOPE") or None
        _default_store = DataStore(work, input_root=inp, isolated=isolated, scope=scope)
    return _default_store


def reset_default_store() -> None:
    """Drop the cached default store (e.g. after changing env vars in-process)."""
    global _default_store
    _default_store = None


def load(dataset_id: str) -> "pd.DataFrame":
    """Module-level read via the default store (see :meth:`DataStore.load`)."""
    return _store().load(dataset_id)


def save(dataset_id: str, frame: "pd.DataFrame") -> Path:
    """Module-level write via the default store (see :meth:`DataStore.save`)."""
    return _store().save(dataset_id, frame)
