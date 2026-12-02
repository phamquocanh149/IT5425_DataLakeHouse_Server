"""Map the medallion publish cache to the four Gold roots the datamart merges.

The publisher fast path writes Silver/Gold under ``MEDALLION_PUBLISH_CACHE_ROOT/<source>`` and
then uploads the same tree to MinIO. The serving layer reads that local cache (input plan A);
the warehouse merge must do the same, so this module translates the per-source cache layout
into :class:`~climate_platform.datamart.paths.GoldRoots` instead of the standalone
``data_lake/gold/<source>`` defaults. Resolution is read-only and never raises for missing
data: an incomplete cache is reported as ``ready=False`` so the scheduled Dagster asset can
wait instead of failing every run.

Cache layout handled here (as written by the dataset publishers):

- ``nldas`` — ``<cache>/nldas/gold/<PRODUCT>/year=*/data.parquet``
- ``noaa``  — ``<cache>/noaa/gold/climate_weekly.parquet``
- ``usdm``  — ``<cache>/usdm/products/gold/source=usdm/week_date=*/build=*/*.csv``
- ``usgs``  — the newest bundle ``<cache>/usgs/bundles/<sha>/gold`` (or legacy
  ``<cache>/usgs/gold``) that holds a completed ``medallion/gold`` run.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from climate_platform.datamart import readers, spec
from climate_platform.datamart.paths import GoldRoots


@dataclass(frozen=True)
class CacheResolution:
    """The resolved Gold roots, or the sources whose Gold is not available yet."""

    roots: GoldRoots | None
    missing: tuple[str, ...] = ()
    reason: str = ""

    @property
    def ready(self) -> bool:
        return self.roots is not None


def _nldas_ready(root: Path) -> bool:
    try:
        for product in spec.NLDAS_PRODUCT_COLUMNS:
            readers.nldas_partitions(root, product)
    except (FileNotFoundError, ValueError):
        return False
    return True


def _noaa_ready(root: Path) -> bool:
    try:
        readers.noaa_path(root)
    except (FileNotFoundError, ValueError):
        return False
    return True


def _usdm_root(base: Path) -> Path | None:
    for candidate in (base / "usdm" / "products", base / "usdm"):
        try:
            readers.discover_usdm(candidate)
        except (FileNotFoundError, ValueError):
            continue
        return candidate
    return None


def _usgs_completed_at(path: Path) -> str | None:
    """Return the ``completed_at`` of the newest complete Gold run under ``path``, else None."""
    try:
        run = readers.discover_usgs_run(path)
    except (FileNotFoundError, ValueError, OSError):
        return None
    try:
        manifest = json.loads((Path(run) / "manifest.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return str(manifest.get("completed_at") or "")


def _usgs_root(base: Path) -> Path | None:
    usgs = base / "usgs"
    candidates: list[Path] = []
    bundles = usgs / "bundles"
    if bundles.is_dir():
        candidates.extend(
            snapshot / "gold"
            for snapshot in sorted(bundles.iterdir(), key=lambda path: path.name, reverse=True)
            if snapshot.is_dir()
        )
    candidates.append(usgs / "gold")

    best_stamp = None
    best_root = None
    for candidate in candidates:
        stamp = _usgs_completed_at(candidate)
        if stamp is None:
            continue
        if best_stamp is None or stamp > best_stamp:
            best_stamp, best_root = stamp, candidate
    return best_root


def resolve_cache_roots(cache_root, *, usgs_run=None) -> CacheResolution:
    """Resolve ``cache_root`` into the four Gold roots, or report what is missing."""
    base = Path(cache_root)
    nldas = base / "nldas" / "gold"
    noaa = base / "noaa" / "gold"
    usdm = _usdm_root(base)

    if usgs_run is not None:
        usgs = Path(usgs_run)
        if _usgs_completed_at(usgs) is None:
            usgs = None
    else:
        usgs = _usgs_root(base)

    missing = []
    if not _nldas_ready(nldas):
        missing.append("nldas")
    if not _noaa_ready(noaa):
        missing.append("noaa")
    if usdm is None:
        missing.append("usdm")
    if usgs is None:
        missing.append("usgs")
    if missing:
        return CacheResolution(
            None,
            tuple(missing),
            "Gold not ready in the medallion cache: " + ", ".join(missing),
        )
    return CacheResolution(GoldRoots(nldas=nldas, noaa=noaa, usdm=usdm, usgs=usgs))
