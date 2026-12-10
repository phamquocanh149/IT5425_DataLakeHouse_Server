"""Local filesystem paths for the serving layer.

The dashboard API's read source is this local tree (a Docker volume shared between the API and
the Dagster workers); the paths below mirror the relative layout under the serving root.

Versioned layout (default): builders write an immutable snapshot under
``<base>/versions/<build_id>`` and flip ``<base>/current`` (a symlink) atomically, so readers
never observe a half-written or mixed tree. :func:`serving_root` resolves ``current``; when the
pointer is absent (or versioning is disabled) it returns the legacy flat tree unchanged.
"""

from __future__ import annotations

import os
import time
from pathlib import Path

from climate_platform.config import settings

CURRENT_POINTER = "current"
VERSIONS_DIR = "versions"
_POINTER_ATTEMPTS = 50
_POINTER_RETRY_SECONDS = 0.001


def serving_base(root: str | Path | None = None) -> Path:
    """The configured serving root, *without* resolving the ``current`` pointer."""
    return Path(root) if root is not None else settings.serving_path


def current_pointer(root: str | Path | None = None) -> Path:
    return serving_base(root) / CURRENT_POINTER


def versions_root(root: str | Path | None = None) -> Path:
    return serving_base(root) / VERSIONS_DIR


def _resolve_pointer(base: Path) -> Path | None:
    """Resolve ``current`` via ``readlink`` (atomic) with retries for a concurrent swap/prune.

    ``Path.is_dir()`` follows the symlink with a plain ``stat`` and can report missing for a
    split second while ``os.replace`` swaps the link, which would wrongly fall back to the
    empty legacy tree. ``os.readlink`` returns the directory entry that is currently linked,
    so a reader always resolves the old or the new target, never ``base``.
    """
    pointer = base / CURRENT_POINTER
    # A versioned deployment keeps a ``versions`` tree; a legacy one has neither. The pointer
    # may report a transient ``EINVAL``/``ENOENT`` while ``os.replace`` swaps the link, so retry
    # until the swap settles instead of falling back to the (possibly empty) legacy base.
    legacy = not (base / VERSIONS_DIR).is_dir()
    for _ in range(_POINTER_ATTEMPTS):
        try:
            raw = os.readlink(pointer)
        except FileNotFoundError:
            return None
        except OSError:
            if legacy:
                return None
            time.sleep(_POINTER_RETRY_SECONDS)
            continue
        target = Path(raw)
        if not target.is_absolute():
            target = base / raw
        try:
            if target.is_dir():
                return target.resolve()
        except OSError:
            pass
        time.sleep(_POINTER_RETRY_SECONDS)
    return None


def serving_root(root: str | Path | None = None) -> Path:
    """Resolve the active serving tree: ``current`` when versioning is on, else the base."""
    base = serving_base(root)
    if settings.SERVING_VERSIONING:
        resolved = _resolve_pointer(base)
        if resolved is not None:
            return resolved
    return base


def catalog_path(version: str = "v1", *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "catalog" / version / "catalog.json"


def grid_path(name: str = "reference.parquet", *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "grid" / name


def feed_path(feed_id: str, table: str, year: int | str, *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "feeds" / feed_id / table / f"year={int(year)}" / "data.parquet"


def nldas_hourly_path(day: str, hour: str | int, *, root: str | Path | None = None) -> Path:
    return (
        serving_root(root)
        / "nldas"
        / "hourly"
        / f"date={day}"
        / f"hour={int(hour):02d}"
        / "cells.parquet"
    )


def usdm_history_path(year: int | str, *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "usdm" / "history" / f"year={int(year)}" / "data.parquet"


def usdm_cells_path(*, root: str | Path | None = None) -> Path:
    return serving_root(root) / "usdm" / "cells.parquet"


def usgs_stations_path(day: str, *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "usgs" / "stations" / f"date={day}" / "data.parquet"


def outlook_path(region_id: str, *, root: str | Path | None = None) -> Path:
    return serving_root(root) / "outlook" / f"region={region_id}" / "data.parquet"


def forecast_drought_dir(*, root: str | Path | None = None) -> Path:
    return serving_root(root) / "forecast" / "drought"


def forecast_drought_cells_path(*, root: str | Path | None = None) -> Path:
    return forecast_drought_dir(root=root) / "cells.parquet"


def forecast_drought_regions_path(*, root: str | Path | None = None) -> Path:
    return forecast_drought_dir(root=root) / "regions.parquet"


def forecast_drought_meta_path(*, root: str | Path | None = None) -> Path:
    return forecast_drought_dir(root=root) / "meta.json"


def forecast_drought_history_root(*, root: str | Path | None = None) -> Path:
    """Append-only store of per-issue-week forecasts, kept outside the versioned tree.

    Each child directory is itself a miniature serving base (``<as_of>/forecast/drought/``), so
    :func:`forecast_drought_*_path` and :func:`write_drought_forecast` work unchanged when the
    child directory is passed as ``root``. Unlike ``versions/`` this tree is never pruned, so a
    backfill can keep one snapshot per week for the whole replay window.
    """
    return serving_base(root) / "forecast_history"


def forecast_drought_history_week_root(as_of: str, *, root: str | Path | None = None) -> Path:
    """Root of a single weekly forecast snapshot, ready to pass to ``write_drought_forecast``."""
    return forecast_drought_history_root(root=root) / str(as_of)
