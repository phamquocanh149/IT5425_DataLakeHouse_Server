"""Resolve a source's serving inputs from the local medallion publish cache (input plan A).

The serving layer is built straight from the same Silver/Gold files the publisher fast path
reads, so the Dagster assets need no S3 round-trip and no duplicated build logic: this module
only maps ``<MEDALLION_PUBLISH_CACHE_ROOT>/<source>`` to the paths to fingerprint and the keyword
arguments :func:`climate_platform.serving.refresh.refresh_source` expects.

Per-source cache layout (as written by the publishers):

- ``noaa``  — ``<cache>/noaa/silver/climate_daily.parquet`` + ``<cache>/noaa/gold/climate_weekly.parquet``
- ``nldas`` — weekly ``<cache>/nldas/gold/<PRODUCT>/year=*/data.parquet`` (falls back to the
  legacy hourly ``<cache>/nldas/silver/hourly/product=*/date=*/hour=*/data.parquet``)
- ``usdm``  — ``<cache>/usdm/source/gold/data/usdmfinal.csv``
- ``usgs``  — the latest completed ``silver``/``weekly``/``gold`` run directories, from a
  bundle snapshot (``<cache>/usgs/bundles/<sha>/{silver,gold}``) or the legacy
  ``<cache>/usgs/{silver,gold}`` roots.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path

SOURCES = ("nldas", "noaa", "usdm", "usgs")


@dataclass(frozen=True)
class ServingInputs:
    """The inputs for one source's serving rebuild."""

    fingerprint_paths: tuple[Path, ...] = ()
    refresh_kwargs: dict = field(default_factory=dict)
    reason: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.fingerprint_paths)


def default_cache_root() -> Path:
    """The publisher cache root (env override, else the scratch medallion tree)."""
    from climate_platform.config import settings

    value = os.environ.get("MEDALLION_PUBLISH_CACHE_ROOT")
    return Path(value) if value else settings.scratch_path / "medallion-publish"


def resolve(source: str, cache_root: str | Path | None = None) -> ServingInputs:
    """Return the fingerprint paths and ``refresh_source`` kwargs for ``source``."""
    base = Path(cache_root) if cache_root is not None else default_cache_root()
    source_root = base / source
    if source == "noaa":
        return _noaa_inputs(source_root)
    if source == "nldas":
        return _nldas_inputs(source_root)
    if source == "usdm":
        return _usdm_inputs(source_root)
    if source == "usgs":
        return _usgs_inputs(source_root)
    raise ValueError(f"Unknown serving source: {source!r}")


def _noaa_inputs(source_root: Path) -> ServingInputs:
    silver = source_root / "silver"
    gold = source_root / "gold"
    daily = silver / "climate_daily.parquet"
    weekly = gold / "climate_weekly.parquet"
    present = tuple(path for path in (daily, weekly) if path.is_file())
    if not present:
        return ServingInputs(reason="no NOAA Silver/Gold in cache")
    return ServingInputs(present, {"silver_root": silver, "gold_root": gold})


def _nldas_inputs(source_root: Path) -> ServingInputs:
    # The current NLDAS medallion aggregates each week into wide ``gold/<PRODUCT>/year=*``
    # tables; the legacy hourly ``silver/hourly/product=/date=/hour=`` tree is only a fallback.
    gold = source_root / "gold"
    weekly = sorted(gold.glob("*/year=*/data.parquet"))
    if weekly:
        return ServingInputs((gold,), {"gold_root": gold})
    silver = source_root / "silver"
    hours = sorted(silver.glob("hourly/product=*/date=*/hour=*"))
    if not hours:
        return ServingInputs(reason="no NLDAS weekly Gold or hourly Silver in cache")
    return ServingInputs((silver,), {"silver_root": silver})


def _usdm_inputs(source_root: Path) -> ServingInputs:
    # The built Gold products (``products/gold/source=usdm/week_date=*/build=*/*.csv``)
    # carry the weekly ``time,grid,drought`` rows; the ``source/gold/data/usdmfinal.csv``
    # copy is only the grid reference, so prefer the products and fall back to it.
    products = source_root / "products" / "gold" / "source=usdm"
    if products.is_dir() and any(products.glob("week_date=*")):
        return ServingInputs((products,), {"usdmfinal": products})
    grid = source_root / "source" / "gold" / "data" / "usdmfinal.csv"
    if not grid.is_file():
        return ServingInputs(reason="no USDM grid reference in cache")
    return ServingInputs((grid,), {"usdmfinal": grid})


def _completed_runs(root: Path, stage: str):
    """Completed runs of one USGS medallion stage, oldest first (mirrors ``usgs.pipeline``)."""
    base = Path(root) / "medallion" / stage
    if not base.is_dir():
        return []
    runs = []
    for manifest in base.glob("*/manifest.json"):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("status") == "complete":
            runs.append((data.get("completed_at", ""), manifest.parent, data))
    return sorted(runs, key=lambda item: item[0])


def _latest(root: Path, stage: str, **match):
    for _, run, data in reversed(_completed_runs(root, stage)):
        if all(data.get(key) == value for key, value in match.items()):
            return run, data
    return None, None


def _usgs_runs(silver_root: Path, gold_root: Path):
    """Latest matching (completed_at, silver_run, weekly_run, gold_run) triple, or ``None``."""
    silver_run, _ = _latest(silver_root, "silver")
    if silver_run is None:
        return None
    weekly_run, _ = _latest(silver_root, "weekly", silver_run=str(Path(silver_run).resolve()))
    if weekly_run is None:
        return None
    gold_run, gold_manifest = _latest(gold_root, "gold", weekly_run=str(Path(weekly_run).resolve()))
    if gold_run is None:
        return None
    return (
        gold_manifest.get("completed_at", ""),
        Path(silver_run),
        Path(weekly_run),
        Path(gold_run),
    )


def _usgs_inputs(source_root: Path) -> ServingInputs:
    candidates = []
    legacy = _usgs_runs(source_root / "silver", source_root / "gold")
    if legacy is not None:
        candidates.append(legacy)
    bundles = source_root / "bundles"
    if bundles.is_dir():
        for snapshot in sorted(path for path in bundles.iterdir() if path.is_dir()):
            found = _usgs_runs(snapshot / "silver", snapshot / "gold")
            if found is not None:
                candidates.append(found)
    if not candidates:
        return ServingInputs(reason="no completed USGS medallion runs in cache")
    _, silver_run, weekly_run, gold_run = max(candidates, key=lambda item: item[0])
    return ServingInputs(
        (gold_run, silver_run, weekly_run),
        {"gold_run": gold_run, "silver_run": silver_run, "weekly_run": weekly_run},
    )
