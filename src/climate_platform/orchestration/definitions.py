"""Dagster code location: four medallion assets, one shared S3 resource and a schedule."""

import os
from pathlib import Path

from dagster import (
    AssetExecutionContext,
    AssetKey,
    AssetOut,
    AssetSelection,
    AssetSpec,
    Config,
    DefaultScheduleStatus,
    Definitions,
    MetadataValue,
    Output,
    RetryPolicy,
    ScheduleDefinition,
    define_asset_job,
    in_process_executor,
    multi_asset,
    resource,
)

from climate_platform.config import settings
from climate_platform.modules.processing.auto_publish import (
    default_publishers,
    publish_source,
)
from climate_platform.orchestration.ml import (
    DROUGHT_FORECAST_KEY,
    DROUGHT_MODEL_KEY,
    ml_asset_keys,
    ml_assets,
)
from climate_platform.orchestration.serving import (
    serving_asset_keys,
    serving_assets,
    source_serving_asset_keys,
)
from climate_platform.orchestration.warehouse import WAREHOUSE_KEY, warehouse_assets
from climate_platform.repositories.catalog_repository import metadata_manager
from climate_platform.s3.layers import LayerStore

SOURCES = ("nldas", "noaa", "usdm", "usgs")
LAYERS = ("silver", "gold")

# Runs that execute medallion assets share a concurrency tag so the QueuedRunCoordinator
# (deploy/dagster/dagster.yaml) lets exactly one of them run at once and QUEUES the rest,
# instead of launching overlapping runs that fight over the non-blocking publisher lock.
MEDALLION_CONCURRENCY = {"dagster/concurrency_key": "medallion"}


class PublishConfig(Config):
    cache_root: str = ""


@resource
def layer_stores(_context):
    return {
        "bronze": LayerStore(settings.S3_BUCKET_BRONZE),
        "silver": LayerStore(settings.S3_BUCKET_SILVER),
        "gold": LayerStore(settings.S3_BUCKET_GOLD),
        "warehouse": LayerStore(settings.S3_BUCKET_WAREHOUSE),
    }


def _source_asset(source):
    @multi_asset(
        name=f"{source}_medallion",
        group_name=source,
        outs={
            layer: AssetOut(
                key=f"{source}_{layer}",
                group_name=source,
                kinds={"parquet"} if layer == "silver" else {"parquet", "csv"},
                description=f"{source} {layer} products published to MinIO",
            )
            for layer in LAYERS
        },
        deps=[AssetKey(f"{source}_bronze")],
        required_resource_keys={"layer_stores"},
        retry_policy=RetryPolicy(max_retries=2, delay=30),
        compute_kind="python",
    )
    def _asset(context: AssetExecutionContext, config: PublishConfig):
        metadata_manager.initialize_once()
        records = metadata_manager.list_all(source_filter=source, read_only=True)
        publisher = default_publishers([source])[0]
        cache_root = Path(
            config.cache_root
            or os.environ.get("MEDALLION_PUBLISH_CACHE_ROOT")
            or settings.scratch_path / "medallion-publish"
        )
        result = publish_source(
            publisher,
            records,
            stores=context.resources.layer_stores,
            cache_root=cache_root / source,
            log=context.log.info,
        )
        if result.failures:
            raise RuntimeError(f"{source} auto-publish failed: {result.failures}")
        metadata = {
            "ready": result.ready,
            "reason": result.reason,
            "bronze_records": result.bronze_records,
            "bronze_downloaded": result.bronze_downloaded,
            "bronze_cached": result.bronze_cached,
            "details": MetadataValue.json(result.details),
        }
        yield Output(
            result.silver_objects,
            output_name="silver",
            metadata={"objects": result.silver_objects, **metadata},
        )
        yield Output(
            result.gold_objects,
            output_name="gold",
            metadata={"objects": result.gold_objects, **metadata},
        )

    return _asset


source_assets = [
    AssetSpec(
        f"{source}_bronze",
        group_name=source,
        kinds={"s3"},
        description="Immutable Client uploads in the climate-bronze bucket",
    )
    for source in SOURCES
]
medallion_assets = [_source_asset(source) for source in SOURCES]

publish_all_job = define_asset_job(
    "medallion_publish_all",
    selection=[f"{source}_{layer}" for source in SOURCES for layer in LAYERS],
    description="Sync Bronze and publish Silver/Gold for every dataset.",
    tags=MEDALLION_CONCURRENCY,
)
source_jobs = [
    define_asset_job(
        f"medallion_publish_{source}",
        selection=[f"{source}_silver", f"{source}_gold"],
        description=f"Sync Bronze and publish Silver/Gold for {source}.",
        tags=MEDALLION_CONCURRENCY,
    )
    for source in SOURCES
]
publish_schedule = ScheduleDefinition(
    job=publish_all_job,
    cron_schedule="*/30 * * * *",
    default_status=DefaultScheduleStatus.RUNNING,
    description="Materialize every dataset's medallion every thirty minutes.",
)

# Serving builds share one non-blocking ``.serving-build.lock``, so the serving steps must run
# one at a time; the in-process executor serialises them (cross-run overlap relies on retries).
serving_all_job = define_asset_job(
    "serving_publish_all",
    selection=AssetSelection.assets(*serving_asset_keys),
    executor_def=in_process_executor,
    description=(
        "Rebuild every versioned serving feed from the medallion cache; unchanged inputs skip "
        "without swapping current."
    ),
)
serving_source_jobs = [
    define_asset_job(
        f"serving_publish_{source}",
        selection=AssetSelection.assets(*source_serving_asset_keys[source]),
        executor_def=in_process_executor,
        description=f"Rebuild {source} serving feeds (versioned + atomic swap).",
    )
    for source in SOURCES
]
serving_backfill_job = define_asset_job(
    "serving_backfill_all",
    selection=AssetSelection.assets(
        *[f"{source}_{layer}" for source in SOURCES for layer in LAYERS],
        *serving_asset_keys,
    ),
    executor_def=in_process_executor,
    tags=MEDALLION_CONCURRENCY,
    description=(
        "Full medallion + serving rebuild for manual backfill; pass config.force to bypass the "
        "serving fingerprint."
    ),
)
serving_schedule = ScheduleDefinition(
    job=serving_all_job,
    # Offset from the medallion ``*/30`` schedule (minutes 2,32,...) to reduce overlap with the
    # publisher hook that also holds the serving lock.
    cron_schedule="2-59/30 * * * *",
    default_status=DefaultScheduleStatus.RUNNING,
    description=(
        "Reconcile versioned serving feeds every thirty minutes as the backstop for the publisher "
        "fast path."
    ),
)

# Warehouse builds are one downstream asset; the in-process executor plus the build's own
# non-blocking lock keep concurrent schedule runs from interleaving their output files.
warehouse_all_job = define_asset_job(
    "warehouse_publish_all",
    selection=[WAREHOUSE_KEY],
    executor_def=in_process_executor,
    description=(
        "Merge the four Gold products into the weekly warehouse and publish the snapshot once "
        "every source is ready."
    ),
)
warehouse_backfill_job = define_asset_job(
    "warehouse_backfill_all",
    selection=AssetSelection.assets(
        *[f"{source}_{layer}" for source in SOURCES for layer in LAYERS],
        *serving_asset_keys,
        WAREHOUSE_KEY,
    ),
    executor_def=in_process_executor,
    tags=MEDALLION_CONCURRENCY,
    description=(
        "Full medallion + serving + warehouse rebuild for manual backfill; pass config.force to "
        "bypass the warehouse fingerprint."
    ),
)
warehouse_schedule = ScheduleDefinition(
    job=warehouse_all_job,
    # Run after the medallion (``*/30``) and serving (``2-59/30``) schedules so the cache is fresh.
    cron_schedule="4-59/30 * * * *",
    default_status=DefaultScheduleStatus.RUNNING,
    description=(
        "Build and publish the weekly warehouse every thirty minutes; skips while any Gold source "
        "is missing or unchanged."
    ),
)

ml_drought_train_job = define_asset_job(
    "ml_drought_train",
    selection=[DROUGHT_MODEL_KEY],
    executor_def=in_process_executor,
    description=(
        "Train and evaluate the 4-source drought Random Forest model when warehouse_gold changes."
    ),
)
ml_drought_forecast_job = define_asset_job(
    "ml_drought_forecast",
    selection=[DROUGHT_FORECAST_KEY],
    executor_def=in_process_executor,
    description="Generate batch t+1 drought forecasts and publish into the versioned serving layer.",
)
ml_drought_all_job = define_asset_job(
    "ml_drought_all",
    selection=AssetSelection.assets(*ml_asset_keys),
    executor_def=in_process_executor,
    description=(
        "Train the 4-source drought Random Forest model and publish t+1 forecasts to serving."
    ),
)
ml_drought_schedule = ScheduleDefinition(
    job=ml_drought_all_job,
    # Offset from medallion/serving/warehouse schedules; skips cheaply when warehouse is unchanged.
    cron_schedule="9-59/15 * * * *",
    default_status=DefaultScheduleStatus.RUNNING,
    description=(
        "Reconcile drought Random Forest model and t+1 serving forecasts every 15 minutes; skips "
        "when warehouse_gold is missing, incomplete, or unchanged."
    ),
)

defs = Definitions(
    assets=[*source_assets, *medallion_assets, *serving_assets, *warehouse_assets, *ml_assets],
    jobs=[
        publish_all_job,
        *source_jobs,
        serving_all_job,
        *serving_source_jobs,
        serving_backfill_job,
        warehouse_all_job,
        warehouse_backfill_job,
        ml_drought_train_job,
        ml_drought_forecast_job,
        ml_drought_all_job,
    ],
    schedules=[publish_schedule, serving_schedule, warehouse_schedule, ml_drought_schedule],
    resources={"layer_stores": layer_stores},
)
