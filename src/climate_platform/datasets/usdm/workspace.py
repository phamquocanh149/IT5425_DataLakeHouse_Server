"""USDM Bronze workspace transport: deterministic weekly ZIPs plus the grid reference.

One job: bind the shared transport layer to USDM. A workspace bundle carries one
deterministic ``USDM_<date>_M.zip`` per week (the same container the publisher extracts) plus
``usdmfinal.csv``, so a snapshot restores directly under the publisher's upload cache.
"""

from __future__ import annotations

import shutil
from pathlib import Path

from climate_platform.datasets.usdm import bronze
from climate_platform.medallion.transport import upload as _upload
from climate_platform.medallion.transport import workspace as _workspace
from climate_platform.medallion.transport.spec import BundleFormat, WorkspaceSpec

SOURCE = "usdm"
PREFIX = "usdm/workspace-v1/"
GRID_NAME = "usdmfinal.csv"
DEFAULT_GRID = Path(__file__).with_name("resources") / "grid_reference.csv"


def format():
    return BundleFormat(
        source=SOURCE,
        prefix=PREFIX,
        default_date="2022-12-31",
        allowed=lambda name: name == GRID_NAME or name.upper().startswith("USDM_"),
    )


def _grid(root):
    candidate = Path(root) / "gold" / "data" / GRID_NAME
    if candidate.is_file():
        return candidate
    if DEFAULT_GRID.is_file():
        return DEFAULT_GRID
    raise ValueError("USDM workspace has no grid reference usdmfinal.csv")


def _shapefiles(root):
    shp_dir = Path(root) / "bronze" / "data" / "shp"
    return sorted(shp_dir.glob("USDM_*.shp")) if shp_dir.is_dir() else []


def _gate(root):
    if not _shapefiles(root):
        raise ValueError("USDM workspace has no M shapefiles")


def _package(root, staging):
    entries = []
    for shp in _shapefiles(root):
        target = staging / f"{shp.stem}.zip"
        bronze.package_raw(shp, target)
        entries.append((target.name, target))
    entries.append((GRID_NAME, _grid(root)))
    return entries


def export(source, output, source_date):
    """Package each week's shapefile sidecars as a deterministic ZIP, plus the grid."""
    root = Path(source).resolve()
    output = Path(output).resolve()
    staging = output.parent / (output.name + ".staging")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(parents=True)
    spec = WorkspaceSpec(source=SOURCE, format=format(), required=frozenset({GRID_NAME}))
    try:
        entries = _package(root, staging)
        return _workspace.export(
            root,
            output,
            source_date,
            spec,
            gate=_gate,
            entries=lambda _: entries,
        )
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def upload(output, url, api_key, log=print):
    """Upload a previously exported USDM bundle, resuming from ``*.uploaded`` markers."""
    return _upload.run(output, url, api_key, format(), log)
