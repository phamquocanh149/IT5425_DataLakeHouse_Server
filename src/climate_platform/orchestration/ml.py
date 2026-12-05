"""Dagster ML layer: batch t+7d drought forecasting from a pre-trained Random Forest checkpoint.

Single downstream asset ``drought_rf_forecast`` wired after ``warehouse_gold`` and
``serving_grid``: loads an existing ``model_checkpoint.joblib`` (never trains inside Dagster),
scores the latest warehouse week, and publishes cell/region forecasts into the versioned
serving tree (atomic ``current`` swap) for the lean API.
"""

from __future__ import annotations

from dagster import (
    AssetExecutionContext,
    AssetKey,
    Config,
    RetryPolicy,
    asset,
)

from climate_platform.ml import pipeline as ml_pipeline
from climate_platform.orchestration.serving import GRID_KEY
from climate_platform.orchestration.warehouse import WAREHOUSE_KEY

ML_GROUP = "ml"
DROUGHT_FORECAST_KEY = "drought_rf_forecast"


class DroughtForecastConfig(Config):
    """Run-scoped options for the checkpoint-based drought Random Forest forecast asset."""

    warehouse_dir: str = ""
    checkpoint_path: str = ""
    serving_dir: str = ""
    grid_reference: str = ""
    issue_date: str = ""
    force: bool = False
    build_id: str = ""
    keep: int = 0


@asset(
    name=DROUGHT_FORECAST_KEY,
    group_name=ML_GROUP,
    deps=[AssetKey(WAREHOUSE_KEY), AssetKey(GRID_KEY)],
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    compute_kind="python",
    description=(
        "Score the latest warehouse week with a pre-trained model_checkpoint.joblib and publish "
        "t+7d cell and region drought forecasts into the versioned serving layer."
    ),
)
def drought_rf_forecast(context: AssetExecutionContext, config: DroughtForecastConfig) -> dict:
    report = ml_pipeline.run_forecast(
        warehouse_path=config.warehouse_dir or None,
        model_path=config.checkpoint_path or None,
        serving_dir=config.serving_dir or None,
        grid_reference_path=config.grid_reference or None,
        issue_date=config.issue_date or None,
        force=config.force,
        build_id=config.build_id or None,
        keep=config.keep or None,
        log=context.log.info,
    )
    context.add_output_metadata(
        {
            "status": report.get("status"),
            "reason": report.get("reason"),
            "model_id": report.get("model_id"),
            "as_of_week": report.get("as_of_week"),
            "target_week": report.get("target_week"),
            "cells": report.get("cells"),
            "regions": report.get("regions"),
            "fingerprint": report.get("fingerprint"),
        }
    )
    return report


ml_assets = [drought_rf_forecast]
ml_asset_keys = [DROUGHT_FORECAST_KEY]
