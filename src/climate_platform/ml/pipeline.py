"""Reconciler runner for batch drought Random Forest forecasting from a pre-trained checkpoint.

Kept free of Dagster imports so both the Dagster asset (``orchestration/ml.py``) and the
console CLI (``ml/cli.py``) share one idempotent, lock-protected inference implementation.
"""

from __future__ import annotations

import os
from pathlib import Path

from climate_platform.config import settings
from climate_platform.datamart.paths import build_output_dir
from climate_platform.ml import features, predict, spec
from climate_platform.serving import forecast as serving_forecast
from climate_platform.serving import paths as serving_paths
from climate_platform.serving import trigger as serving_trigger

FORECAST_SERVING_KEY = "forecast_drought"


def default_checkpoint_path() -> Path:
    """Resolve the default pre-trained checkpoint file or directory.

    Precedence:
    1. ``ML_CHECKPOINT_PATH`` (direct file or directory containing ``model_checkpoint.joblib``)
    2. ``ML_MODEL_DIR`` / ``drought_rf``
    3. ``<BASE_DIR>/models/drought_rf``
    """
    direct = os.environ.get("ML_CHECKPOINT_PATH")
    if direct:
        return Path(direct)
    configured_dir = os.environ.get("ML_MODEL_DIR")
    if configured_dir:
        return Path(configured_dir) / spec.MODEL_NAME
    return settings.BASE_DIR / "models" / spec.MODEL_NAME


def default_warehouse_dir() -> Path:
    return build_output_dir()


def run_forecast(
    *,
    warehouse_path: str | Path | None = None,
    model_path: str | Path | None = None,
    serving_dir: str | Path | None = None,
    grid_reference_path: str | Path | None = None,
    issue_date: str | None = None,
    force: bool = False,
    build_id: str | None = None,
    keep: int | None = None,
    log=print,
) -> dict:
    """Run batch t+1 drought inference from a pre-trained checkpoint into versioned serving."""
    source_root = Path(warehouse_path) if warehouse_path else default_warehouse_dir()
    model_source = Path(model_path) if model_path else default_checkpoint_path()

    try:
        resolved_warehouse = features.resolve_warehouse_file(source_root)
        model_file, card_file = predict.resolve_model_paths(model_source)
    except FileNotFoundError as exc:
        log(f"[ml-forecast] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    grid_ref = (
        Path(grid_reference_path)
        if grid_reference_path is not None
        else serving_paths.grid_path("reference.parquet", root=serving_dir)
    )
    if not grid_ref.is_file():
        grid_ref = None

    fp_inputs = [resolved_warehouse, model_file]
    if card_file is not None:
        fp_inputs.append(card_file)
    if grid_ref is not None:
        fp_inputs.append(grid_ref)

    summary_holder: dict = {}

    def _builder(version_dir: Path) -> dict:
        cells_df, regions_df, meta = predict.predict_next_week(
            resolved_warehouse,
            model_source,
            grid_reference_path=grid_ref,
            issue_date=issue_date,
        )
        written = serving_forecast.write_drought_forecast(version_dir, cells_df, regions_df, meta)
        summary_holder.update(
            model_id=meta["model_id"],
            as_of_week=meta["as_of_week"],
            target_week=meta["target_week"],
            cells=meta["cells"],
            regions=meta["regions"],
            written=written,
        )
        log(
            f"[ml-forecast] wrote {meta['cells']} cells / {meta['regions']} regions for "
            f"target_week={meta['target_week']} (checkpoint={meta['model_id']})"
        )
        return written

    try:
        report = serving_trigger.maybe_build_versioned(
            FORECAST_SERVING_KEY,
            _builder,
            fingerprint_paths=tuple(fp_inputs),
            serving_dir=serving_dir,
            force=force or issue_date is not None,
            build_id=build_id,
            keep=keep,
            log=log,
        )
    except ValueError as exc:
        log(f"[ml-forecast] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    if report.get("skipped"):
        return {
            "status": "SKIPPED",
            "fingerprint": report.get("fingerprint"),
            "reason": report.get("reason") or "unchanged inputs",
        }
    return {
        "status": "complete",
        "fingerprint": report.get("fingerprint"),
        **summary_holder,
        "serving_report": report.get("report"),
    }


def run_forecast_range(
    *,
    warehouse_path: str | Path | None = None,
    model_path: str | Path | None = None,
    serving_dir: str | Path | None = None,
    grid_reference_path: str | Path | None = None,
    start: str | None = None,
    end: str | None = None,
    log=print,
) -> dict:
    """Backfill one t+7d forecast snapshot per warehouse week into ``forecast_history/``.

    The features are built once and reused across weeks, so a full-window backfill is cheap. Each
    week lands in its own ``<serving>/forecast_history/<as_of>/`` tree that the monitor API's
    snapshot selector reads exactly like a retained version, letting the dashboard pick the
    forecast that matches the week being viewed instead of a single frozen "latest" artifact.
    """
    source_root = Path(warehouse_path) if warehouse_path else default_warehouse_dir()
    model_source = Path(model_path) if model_path else default_checkpoint_path()

    grid_ref = (
        Path(grid_reference_path)
        if grid_reference_path is not None
        else serving_paths.grid_path("reference.parquet", root=serving_dir)
    )
    if not grid_ref.is_file():
        grid_ref = None

    try:
        items = predict.predict_weeks(
            source_root,
            model_source,
            start=start,
            end=end,
            grid_reference_path=grid_ref,
        )
    except FileNotFoundError as exc:
        log(f"[ml-backfill] waiting: {exc}")
        return {"status": "WAITING", "reason": str(exc)}

    base = serving_paths.serving_base(serving_dir)
    weeks: list[dict] = []
    for as_of, cells_df, regions_df, meta in items:
        week_root = serving_paths.forecast_drought_history_week_root(as_of, root=base)
        serving_forecast.write_drought_forecast_history(week_root, cells_df, regions_df, meta)
        weeks.append(
            {"as_of_week": as_of, "target_week": meta["target_week"], "cells": meta["cells"]}
        )
        log(f"[ml-backfill] {as_of} -> {meta['target_week']} ({meta['cells']} cells)")

    return {"status": "complete", "count": len(weeks), "weeks": weeks}
