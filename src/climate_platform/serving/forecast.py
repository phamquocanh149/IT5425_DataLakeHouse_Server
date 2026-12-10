"""Serving writer for precomputed drought Random Forest forecasts.

Writes cell-level predictions, region-level outlook summaries, model metadata, and a verified
serving manifest into ``<version_dir>/forecast/drought/`` so the lean Monitoring API reads them
without importing scikit-learn.
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.medallion.io import write_json_atomic
from climate_platform.serving.manifest import write_manifest
from climate_platform.serving.parquet_io import write_frame
from climate_platform.serving.paths import (
    forecast_drought_cells_path,
    forecast_drought_dir,
    forecast_drought_meta_path,
    forecast_drought_regions_path,
)


def write_drought_forecast(version_dir: str | Path, cells_df, regions_df, meta: dict) -> dict:
    """Write ``cells.parquet``, ``regions.parquet``, ``meta.json``, and ``manifest.json``."""
    base = forecast_drought_dir(root=version_dir)
    base.mkdir(parents=True, exist_ok=True)

    cells_path = write_frame(cells_df, forecast_drought_cells_path(root=version_dir))
    regions_path = write_frame(regions_df, forecast_drought_regions_path(root=version_dir))
    meta_path = forecast_drought_meta_path(root=version_dir)
    write_json_atomic(meta_path, meta)

    manifest_path = write_manifest(
        base,
        source="ml",
        dataset="drought_rf_forecast",
        rows=int(len(cells_df)),
        snapshot=str(meta.get("target_week") or ""),
        extra={
            "model_id": meta.get("model_id"),
            "as_of_week": meta.get("as_of_week"),
            "target_week": meta.get("target_week"),
            "horizon_weeks": meta.get("horizon_weeks", 1),
            "required_sources": meta.get("required_sources", ["nldas", "usgs", "noaa", "usdm"]),
        },
    )
    return {
        "cells": str(cells_path),
        "regions": str(regions_path),
        "meta": str(meta_path),
        "manifest": str(manifest_path),
    }


def write_drought_forecast_history(week_root, cells_df, regions_df, meta: dict) -> dict:
    """Write one issue-week forecast under a ``forecast_history/<as_of>/`` week root.

    The week root is a miniature serving base, so this reuses the versioned writer's layout and
    manifest unchanged. Backfill calls this once per week instead of churning ``versions/``.
    """
    return write_drought_forecast(week_root, cells_df, regions_df, meta)
