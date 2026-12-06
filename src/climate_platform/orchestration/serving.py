"""Dagster serving layer: versioned, idempotent rebuilds downstream of the medallion.

The serving assets are a reconciler/backstop for the publisher fast path. They reuse
:func:`climate_platform.serving.trigger.maybe_refresh` and
:func:`climate_platform.serving.trigger.maybe_build_versioned`, so there is a single build
implementation: a snapshot is written under ``versions/<id>``, verified, then swapped into
``current`` atomically while ``/api/*`` keeps reading the previous version. Inputs come from
the local medallion cache (input plan A), the same Silver/Gold the publisher reads.

Dependencies use non-data ``deps=`` edges: a serving-only job materializes just the serving
assets (Dagster does not re-run the medallion), while an end-to-end/backfill job that selects
both runs medallion then serving in order.
"""

from pathlib import Path

from dagster import (
    AssetExecutionContext,
    AssetKey,
    Config,
    MetadataValue,
    RetryPolicy,
    asset,
)

from climate_platform.serving import inputs as serving_inputs
from climate_platform.serving import trigger

SERVING_SOURCES = ("nldas", "noaa", "usdm", "usgs")
CATALOG_KEY = "serving_catalog"
GRID_KEY = "serving_grid"
CATALOG_VERSION = "v1"


class ServingConfig(Config):
    """Run-scoped options shared by every serving asset (defaults keep scheduled runs quiet)."""

    cache_root: str = ""
    serving_dir: str = ""
    force: bool = False
    build_id: str = ""
    keep: int = 0
    states_geojson: str = ""


def _cache_root(config: ServingConfig) -> Path:
    return Path(config.cache_root) if config.cache_root else serving_inputs.default_cache_root()


def _serving_dir(config: ServingConfig):
    return Path(config.serving_dir) if config.serving_dir else None


def _build_id(config: ServingConfig):
    return config.build_id or None


def _keep(config: ServingConfig):
    return config.keep or None


def default_grid_source() -> Path:
    """The packaged NLDAS reference grid used to annotate serving cells."""
    from climate_platform.datasets.nldas import paths as nldas_paths

    return Path(nldas_paths.default_references()) / "grid_reference.parquet"


def build_catalog_snapshot(version_dir, *, log=print) -> dict:
    """Write the static serving catalog into the active version directory."""
    from climate_platform.serving.catalog import write_catalog

    target = write_catalog(version_dir, CATALOG_VERSION)
    log(f"[serving-catalog] wrote {target}")
    return {"catalog": str(target)}


def build_grid_snapshot(version_dir, *, states_geojson=None, log=print) -> dict:
    """Annotate the NLDAS reference grid and write the adjacency table."""
    from climate_platform.serving.grid import build_adjacency, build_grid_reference
    from climate_platform.serving.manifest import write_manifest
    from climate_platform.serving.paths import grid_path

    source = default_grid_source()
    reference = build_grid_reference(
        source,
        grid_path("reference.parquet", root=version_dir),
        states_geojson=states_geojson,
    )
    edges = build_adjacency(None, grid_path("adjacency.parquet", root=version_dir))
    write_manifest(
        Path(version_dir) / "grid",
        source="nldas",
        dataset="grid",
        files=None,
        extra={"inputs": {"grid_reference": str(source), "states_geojson": states_geojson}},
    )
    log(f"[serving-grid] wrote {reference} (+ adjacency {edges})")
    return {"reference": str(reference), "adjacency": str(edges)}


def refresh_feed(
    source: str,
    *,
    cache_root,
    serving_dir=None,
    force: bool = False,
    build_id=None,
    keep=None,
    log=print,
) -> dict:
    """Resolve ``source``'s cache inputs and rebuild its feeds only when they changed."""
    resolved = serving_inputs.resolve(source, cache_root)
    if not resolved.ready:
        log(f"[serving] {source}: no ready inputs under {cache_root} ({resolved.reason}); skip")
        return {"source": source, "skipped": True, "reason": resolved.reason}
    return trigger.maybe_refresh(
        source,
        fingerprint_paths=list(resolved.fingerprint_paths),
        serving_dir=serving_dir,
        force=force,
        build_id=build_id,
        keep=keep,
        log=log,
        **resolved.refresh_kwargs,
    )


def _metadata(report: dict) -> dict:
    return {
        "skipped": bool(report.get("skipped")),
        "fingerprint": report.get("fingerprint"),
        "feeds": MetadataValue.json(report.get("feeds", [])),
        "reason": report.get("reason"),
    }


@asset(
    name=CATALOG_KEY,
    group_name="serving",
    compute_kind="python",
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    description="Write the static serving catalog into a versioned snapshot.",
)
def serving_catalog(context: AssetExecutionContext, config: ServingConfig) -> dict:
    report = trigger.maybe_build_versioned(
        CATALOG_KEY,
        lambda version_dir: build_catalog_snapshot(version_dir, log=context.log.info),
        serving_dir=_serving_dir(config),
        force=config.force,
        build_id=_build_id(config),
        keep=_keep(config),
        log=context.log.info,
    )
    context.add_output_metadata(_metadata(report))
    return report


@asset(
    name=GRID_KEY,
    group_name="serving",
    compute_kind="python",
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    description="Annotate the NLDAS reference grid into a versioned snapshot.",
)
def serving_grid(context: AssetExecutionContext, config: ServingConfig) -> dict:
    source = default_grid_source()
    report = trigger.maybe_build_versioned(
        GRID_KEY,
        lambda version_dir: build_grid_snapshot(
            version_dir,
            states_geojson=config.states_geojson or None,
            log=context.log.info,
        ),
        fingerprint_paths=(source,) if source.exists() else (),
        serving_dir=_serving_dir(config),
        requires=(source,),
        force=config.force,
        build_id=_build_id(config),
        keep=_keep(config),
        log=context.log.info,
    )
    context.add_output_metadata(_metadata(report))
    return report


def _serving_feed_asset(source: str):
    deps = [
        AssetKey(f"{source}_silver"),
        AssetKey(f"{source}_gold"),
        AssetKey(CATALOG_KEY),
        AssetKey(GRID_KEY),
    ]
    # NLDAS/USGS group their cells by the USDM level in force (``lv:*`` zones), which the USDM
    # serving feed stages as ``usdm/history``. Depend on it so a cold end-to-end run builds USDM
    # first instead of silently dropping the level zones.
    if source in {"nldas", "usgs"}:
        deps.append(AssetKey("serving_feeds_usdm"))

    @asset(
        name=f"serving_feeds_{source}",
        group_name="serving",
        deps=deps,
        compute_kind="python",
        retry_policy=RetryPolicy(max_retries=2, delay=30),
        description=(
            f"Rebuild {source} serving feeds (versioned + atomic swap) from the medallion cache."
        ),
    )
    def _asset(context: AssetExecutionContext, config: ServingConfig) -> dict:
        report = refresh_feed(
            source,
            cache_root=_cache_root(config),
            serving_dir=_serving_dir(config),
            force=config.force,
            build_id=_build_id(config),
            keep=_keep(config),
            log=context.log.info,
        )
        context.add_output_metadata(_metadata(report))
        return report

    return _asset


source_serving_assets = [_serving_feed_asset(source) for source in SERVING_SOURCES]
serving_assets = [serving_catalog, serving_grid, *source_serving_assets]
serving_asset_keys = [CATALOG_KEY, GRID_KEY, *(f"serving_feeds_{s}" for s in SERVING_SOURCES)]
source_serving_asset_keys = {source: [f"serving_feeds_{source}"] for source in SERVING_SOURCES}
