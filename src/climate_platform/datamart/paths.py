"""Resolve the four Gold roots and the warehouse output directory.

One job: turn optional CLI overrides into explicit paths. Defaults reuse ``MedallionPaths``
for NLDAS/NOAA/USGS and auto-detect the local USDM replay/release product tree.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from climate_platform.medallion.contracts import Layer
from climate_platform.medallion.paths import MedallionPaths


@dataclass(frozen=True)
class GoldRoots:
    nldas: Path
    noaa: Path
    usdm: Path
    usgs: Path


def _server_root() -> Path:
    from climate_platform.config import settings

    return Path(settings.BASE_DIR) if settings.BASE_DIR else Path.cwd()


def default_gold_root(source: str) -> Path:
    return MedallionPaths(source).root(Layer.GOLD)


def _usdm_candidates() -> list[Path]:
    root = _server_root()
    entries = []
    environment = os.environ.get("USDM_OUTPUT_ROOT")
    if environment:
        entries.append(Path(environment))
    entries.append(root / ".test-runs" / "usdm-stage3" / "products")
    releases = root / "data_lake" / "portal" / "releases"
    if releases.is_dir():
        for release in sorted(releases.iterdir(), key=lambda path: path.name, reverse=True):
            entries.extend([release / "products", release])
    return entries


def resolve_usdm_root(explicit: Path | None = None) -> Path:
    """Return an explicit root, ``USDM_OUTPUT_ROOT`` or the newest local release."""
    if explicit is not None:
        return Path(explicit)
    for candidate in _usdm_candidates():
        if (candidate / "gold" / "source=usdm").is_dir():
            return candidate
        if (candidate / "source=usdm").is_dir():
            return candidate
    raise FileNotFoundError(
        "USDM Gold root not found; pass --usdm-root pointing at the replay/release "
        "directory that contains gold/source=usdm"
    )


def resolve_roots(
    *,
    nldas: Path | None = None,
    noaa: Path | None = None,
    usdm: Path | None = None,
    usgs: Path | None = None,
) -> GoldRoots:
    return GoldRoots(
        nldas=Path(nldas) if nldas is not None else default_gold_root("nldas"),
        noaa=Path(noaa) if noaa is not None else default_gold_root("noaa"),
        usdm=resolve_usdm_root(usdm),
        usgs=Path(usgs) if usgs is not None else default_gold_root("usgs"),
    )


def default_output_dir() -> Path:
    from climate_platform.config import settings

    return Path(settings.warehouse_path)


def build_output_dir() -> Path:
    """Where a warehouse build writes its local working copy.

    ``WAREHOUSE_OUTPUT_DIR`` wins so the containerized Dagster worker can build on the
    persistent ``medallion-cache`` volume (``/worker-cache/warehouse``) instead of the
    ephemeral ``BASE_DIR/warehouse`` path; the CLI keeps ``settings.warehouse_path``.
    """
    value = os.environ.get("WAREHOUSE_OUTPUT_DIR")
    if value:
        return Path(value)
    return default_output_dir()
