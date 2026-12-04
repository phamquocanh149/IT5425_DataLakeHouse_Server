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


def read_frame_glob(directory: str | Path, suffix: str = "*.parquet", columns=None):
    """Read a Parquet directory tree straight into one pandas DataFrame.

    Unlike :func:`read_rows_glob`, this never builds an intermediate ``list[dict]`` (which is
    large and column-blind for wide tables) and projects ``columns`` inside Arrow, so a wide
    table can be read without materialising every column. Returns an empty frame when there is
    nothing to read or the optional stack is absent for the source.

    Files are read one at a time and concatenated with permissive type promotion, because the
    medallion trees are not schema-uniform (for example an all-null ``p7`` week is written as a
    null-typed column) and a single dataset scan rejects that mix.
    """
    base = Path(directory)
    pd = _require_pandas()
    files = sorted(str(path) for path in base.rglob(suffix)) if base.exists() else []
    if not files:
        return pd.DataFrame()
    wanted = list(columns) if columns else None
    try:
        import pyarrow as pa
        import pyarrow.parquet as pq
    except ImportError:
        frames = [pd.read_parquet(path, columns=wanted) for path in files]
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
    tables = []
    for path in files:
        if wanted is not None:
            try:
                tables.append(pq.read_table(path, columns=wanted))
                continue
            except Exception:
                table = pq.read_table(path)
                tables.append(table.select([name for name in wanted if name in table.column_names]))
                continue
        tables.append(pq.read_table(path))
    try:
        table = pa.concat_tables(tables, promote_options="permissive")
    except TypeError:  # older pyarrow without promote_options
        table = pa.concat_tables(tables)
    return table.to_pandas()
