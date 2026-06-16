"""Parquet-backed emulation of the SAS WORK / libname store (CLAUDE.md §4).

SAS shares global state across steps and files: the WORK library, assigned
libnames, and (separately) macro variables persist for the duration of a run. We
emulate the *dataset* side of that shared state **explicitly** by materializing
every intermediate to **parquet** under ``workspace/work/``. Each translated
script reads its inputs from, and writes its outputs to, this store — which is
exactly what makes every file independently runnable, debuggable, and
reconcilable, and makes the data contracts between steps explicit.

Pipeline placement
-------------------
Cross-cutting infrastructure used by the **orchestrator** (§3.4, when running a
built step) and the **validator** (§3.5, to fetch a step's actual output for
reconciliation). Input datasets live under ``input/`` and reference outputs under
``expected/``; transient WORK/libname members live under ``work/``.

SAS-specific concerns this module MUST preserve
-----------------------------------------------
- **Dtype fidelity.** Round-tripping through parquet must not silently coerce
  SAS NUM/CHAR types in a way that breaks reconciliation (CLAUDE.md §2).
- **Missing values.** Numeric missing (``.`` and special missings ``.A``–``.Z``)
  and character missing (blank) must survive the round trip with their distinct
  semantics, since they sort smallest and propagate through arithmetic unlike a
  generic NaN (CLAUDE.md §5: missing values). A pandas dtype must be chosen that
  can represent these without information loss.
- **Char width / trailing blanks.** CHAR columns are fixed-width and blank-padded;
  the store should not silently strip or alter padding in a way that changes
  later joins/compares (CLAUDE.md §5: char vars). (Whether to store padded or
  stripped is an OPEN QUESTION below.)
- **Dates/datetimes.** Values that are SAS dates/datetimes are integers/floats off
  the 1960-01-01 epoch; the store persists the *stored numeric form* unless a
  step has explicitly converted to a temporal type (CLAUDE.md §5: epoch).
- **Name resolution.** Libname/member names are case-insensitive in SAS; this
  store normalizes them (see :meth:`DataStore.path_for`) so ``WORK.foo`` and
  ``work.FOO`` address the same parquet file.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from sas2py.models import DatasetRef

if TYPE_CHECKING:  # pragma: no cover - typing only; pandas is a runtime dep
    import pandas as pd

# OPEN QUESTION: should CHAR columns be stored blank-padded to their SAS length,
# or stripped with the length carried as column metadata? Padded preserves SAS
# join/compare semantics literally; stripped is friendlier to pandas. Decide in
# Phase 1 alongside the inventory's length inference.


class DataStore:
    """A parquet-backed key-value store of datasets keyed by ``libname.name``.

    Emulates SAS shared dataset state (CLAUDE.md §4). One parquet file per
    dataset member, addressed case-insensitively. Reading input data, writing
    WORK intermediates, and fetching a step's actual output for reconciliation all
    go through this single abstraction.

    Parameters
    ----------
    work_root
        Directory backing the WORK library and assigned libnames
        (``workspace/work/``).
    input_root
        Directory holding the original input datasets the SAS consumes
        (``workspace/input/``); read-only.
    expected_root
        Directory holding the reference SAS outputs used as reconciliation truth
        (``workspace/expected/``); read-only.
    """

    def __init__(
        self,
        work_root: Path,
        input_root: Path | None = None,
        expected_root: Path | None = None,
    ) -> None:
        # No logic in Phase 0; attribute documentation only.
        # self.work_root, self.input_root, self.expected_root hold the roots above.
        raise NotImplementedError("# TODO(phase 1): store roots, ensure dirs exist")

    def path_for(self, ref: DatasetRef, *, root: Path | None = None) -> Path:
        """Resolve a dataset reference to its parquet path.

        Normalizes libname/member case (SAS name resolution is case-insensitive)
        and maps ``libname.name`` to ``<root>/<LIBNAME>/<NAME>.parquet``.

        Parameters
        ----------
        ref
            The dataset to locate.
        root
            Override the backing root (e.g. ``input_root``/``expected_root``);
            defaults to the WORK root.

        Returns
        -------
        Path
            The parquet path (which may not yet exist).

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 1): normalize names, build path")

    def exists(self, ref: DatasetRef, *, root: Path | None = None) -> bool:
        """Return whether a dataset is materialized in the given root.

        Parameters
        ----------
        ref
            The dataset to check.
        root
            Backing root override; defaults to the WORK root.

        Returns
        -------
        bool
            ``True`` if the backing parquet file exists.

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 1): existence check via path_for")

    def read(self, ref: DatasetRef, *, root: Path | None = None) -> "pd.DataFrame":
        """Read a dataset into a pandas DataFrame.

        Must restore dtypes and missing-value semantics faithfully so downstream
        comparisons are valid (CLAUDE.md §5: missing values, char vars, epoch).

        Parameters
        ----------
        ref
            The dataset to read.
        root
            Backing root override; defaults to the WORK root. Use ``input_root``
            for source inputs and ``expected_root`` for reference outputs.

        Returns
        -------
        pandas.DataFrame
            The dataset, with SAS NUM/CHAR semantics preserved.

        Raises
        ------
        FileNotFoundError
            If the dataset is not materialized.
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 1): read_parquet + dtype restore")

    def write(self, ref: DatasetRef, frame: "pd.DataFrame") -> Path:
        """Materialize a DataFrame as the WORK/libname member ``ref``.

        Persists the dataset so a *subsequent* step (run independently) can read
        it — the mechanism by which shared SAS state is made explicit
        (CLAUDE.md §4). Must preserve dtypes and missing-value distinctions
        (CLAUDE.md §5).

        Parameters
        ----------
        ref
            Destination dataset (always written under the WORK root).
        frame
            The data to persist.

        Returns
        -------
        Path
            Path of the written parquet file.

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 1): to_parquet with dtype metadata")

    def list_datasets(self, *, root: Path | None = None) -> list[DatasetRef]:
        """List all materialized datasets under a root.

        Parameters
        ----------
        root
            Backing root to scan; defaults to the WORK root.

        Returns
        -------
        list[DatasetRef]
            One reference per materialized member.

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 1): glob parquet files into refs")

    def clear_work(self) -> None:
        """Delete all WORK intermediates for a clean re-run.

        Mirrors SAS clearing the WORK library between sessions; ``input/`` and
        ``expected/`` are never touched.

        Raises
        ------
        NotImplementedError
            Always, in Phase 0.
        """
        raise NotImplementedError("# TODO(phase 3): remove WORK parquet files")
