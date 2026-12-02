"""Lazy Parquet read/write helpers shared by serving builders and the monitor API.

The lean API environment may not ship the scientific stack, so every import is deferred and
callers get an actionable :class:`RuntimeError` instead of an ``ImportError`` at module load.
``has_parquet_support()`` lets the API answer ``503`` (or an empty collection) when the
optional dependency is absent.
"""

from __future__ import annotations

import os
from pathlib import Path


def _missing(module: str) -> RuntimeError:
    return RuntimeError(
        f"Parquet support requires the optional dependency {module!r}. "
        "Install requirements-nldas.txt (pandas + pyarrow) on the serving builder/worker host."
    )


def has_parquet_support() -> bool:
    try:
        import pyarrow  # noqa: F401

        return True
    except ImportError:
        try:
            import pandas  # noqa: F401

            return True
        except ImportError:
            return False


def _require_pandas():
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover - exercised only without deps
        raise _missing("pandas") from exc
    return pd


def require_numpy():
    try:
        import numpy as np
    except ImportError as exc:  # pragma: no cover
        raise _missing("numpy") from exc
    return np


def write_frame(frame, path: str | Path) -> Path:
    """Atomically write a pandas DataFrame to Parquet (no index column)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    try:
        frame.to_parquet(temporary, index=False)
        os.replace(temporary, path)
    except Exception:
        Path(temporary).unlink(missing_ok=True)
        raise
    return path


def read_rows(path: str | Path, columns=None) -> list[dict]:
    """Read a Parquet file into ``list[dict]``; return ``[]`` when the file is absent."""
    path = Path(path)
    if not path.exists():
        return []
    try:
        import pyarrow.parquet as pq
    except ImportError:
        try:
            import pandas as pd
        except ImportError as exc:  # pragma: no cover
            raise _missing("pyarrow") from exc
        frame = pd.read_parquet(path, columns=columns)
        return frame.to_dict("records")
    table = pq.read_table(path, columns=columns)
    return table.to_pylist()


def read_glob(pattern: str | Path, columns=None) -> list[dict]:
    """Read every Parquet file matched by ``pattern`` (sorted), concatenating rows."""
    from glob import glob

    rows: list[dict] = []
    for path in sorted(glob(str(pattern), recursive=True)):
        rows.extend(read_rows(path, columns=columns))
    return rows


def read_rows_glob(directory: str | Path, suffix: str = "*.parquet", columns=None) -> list[dict]:
    rows: list[dict] = []
    base = Path(directory)
    if not base.exists():
        return rows
    for path in sorted(base.rglob(suffix)):
        rows.extend(read_rows(path, columns=columns))
    return rows
