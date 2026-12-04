"""Dagster ML layer: 4-source drought Random Forest training and batch t+1 forecast.

Two downstream assets wired after ``warehouse_gold`` (the merged NLDAS+USGS+NOAA+USDM weekly
table):

1. ``drought_rf_model``: trains & chronologically evaluates the 6-class Random Forest model when
   the warehouse fingerprint changes, and publishes the versioned bundle to ``climate-warehouse``.
2. ``drought_rf_forecast``: scores the latest warehouse week for ``t+1`` and writes cell/region
   forecasts into the versioned serving tree (atomic ``current`` swap) for the lean API.
"""

from __future__ import annotations

from dagster import (
    AssetExecutionContext,
    AssetKey,
    Config,
    MetadataValue,
    RetryPolicy,
    asset,
)

from climate_platform.ml import pipeline as ml_pipeline
from climate_platform.ml import spec as ml_spec
from climate_platform.orchestration.serving import GRID_KEY
from climate_platform.orchestration.warehouse import WAREHOUSE_KEY

ML_GROUP = "ml"
DROUGHT_MODEL_KEY = "drought_rf_model"
DROUGHT_FORECAST_KEY = "drought_rf_forecast"


class DroughtMLConfig(Config):
    """Run-scoped options shared by the drought Random Forest assets."""

    warehouse_dir: str = ""
    model_dir: str = ""
    serving_dir: str = ""
    grid_reference: str = ""
    force: bool = False
    publish: bool = True
    min_train_weeks: int = ml_spec.MIN_TRAIN_WEEKS
    min_val_weeks: int = ml_spec.MIN_VAL_WEEKS
    val_fraction: float = ml_spec.VAL_FRACTION
    refit_full: bool = True
    build_id: str = ""
    keep: int = 0


@asset(
    name=DROUGHT_MODEL_KEY,
    group_name=ML_GROUP,
    deps=[AssetKey(WAREHOUSE_KEY)],
    required_resource_keys={"layer_stores"},
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    compute_kind="python",
    description=(
        "Train and chronologically evaluate the 1-week-ahead USDM drought Random Forest model "
        "using all four Gold datasets (NLDAS, USGS, NOAA, USDM) from warehouse_gold."
    ),
)
def drought_rf_model(context: AssetExecutionContext, config: DroughtMLConfig) -> dict:
    store = context.resources.layer_stores["warehouse"] if config.publish else None
    report = ml_pipeline.run_train(
        warehouse_path=config.warehouse_dir or None,
        model_dir=config.model_dir or None,
        force=config.force,
        store=store,
        min_train_weeks=config.min_train_weeks,
        min_val_weeks=config.min_val_weeks,
        val_fraction=config.val_fraction,
        refit_full=config.refit_full,
        log=context.log.info,
    )
    context.add_output_metadata(
        {
            "status": report.get("status"),
            "reason": report.get("reason"),
            "model_id": report.get("model_id"),
            "fingerprint": report.get("fingerprint"),
            "metrics_summary": MetadataValue.json(report.get("metrics_summary")),
            "feature_importance_by_source": MetadataValue.json(
                report.get("feature_importance_by_source")
            ),
            "published": MetadataValue.json(report.get("published")),
        }
    )
    return report


@asset(
    name=DROUGHT_FORECAST_KEY,
    group_name=ML_GROUP,
    deps=[AssetKey(DROUGHT_MODEL_KEY), AssetKey(WAREHOUSE_KEY), AssetKey(GRID_KEY)],
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    compute_kind="python",
    description=(
        "Score the latest 4-source warehouse week with drought_rf_model and publish t+1 cell "
        "and region drought forecasts into the versioned serving layer."
    ),
)
def drought_rf_forecast(context: AssetExecutionContext, config: DroughtMLConfig) -> dict:
    report = ml_pipeline.run_forecast(
        warehouse_path=config.warehouse_dir or None,
        model_path=config.model_dir or None,
        serving_dir=config.serving_dir or None,
        grid_reference_path=config.grid_reference or None,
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


ml_assets = [drought_rf_model, drought_rf_forecast]
ml_asset_keys = [DROUGHT_MODEL_KEY, DROUGHT_FORECAST_KEY]
