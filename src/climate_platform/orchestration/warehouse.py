"""Dagster warehouse layer: merge the four Gold products once they are all ready.

The medallion assets publish Silver/Gold into the local publisher cache and MinIO. This asset
reuses the datamart (``climate_platform.datamart``) to merge those Gold products into one weekly
grid table and upload the snapshot to the ``climate-warehouse`` bucket. It is a **reconciler**:
it waits (returns ``WAITING``) while any source is missing from the cache, skips unchanged
inputs via a ``(path, size, mtime-ns)`` fingerprint, and merges the Tuesday weeks common to every
source (set ``strict=true`` to instead require each source to cover the full union). The build is
serialised by a non-blocking lock, and the local working copy lives on ``WAREHOUSE_OUTPUT_DIR``
(Compose: ``/worker-cache/warehouse``).

Dependencies use non-data ``deps=`` edges like the serving layer, so ``warehouse_publish_all``
materializes only the warehouse while ``warehouse_backfill_all`` can select medallion + serving
and warehouse and run them in order.
"""

from datetime import datetime, timezone
from pathlib import Path

from dagster import (
    AssetExecutionContext,
    AssetKey,
    Config,
    MetadataValue,
    RetryPolicy,
    asset,
)

from climate_platform.datamart import cache, pipeline, spec
from climate_platform.datamart.paths import build_output_dir
from climate_platform.datamart.publish import publish_snapshot
from climate_platform.medallion.io import read_json, write_json_atomic
from climate_platform.medallion.lock import exclusive_run
from climate_platform.serving import trigger as serving_trigger

SOURCES = ("nldas", "noaa", "usdm", "usgs")
WAREHOUSE_KEY = "warehouse_gold"
WAREHOUSE_GROUP = "warehouse"
LOCK_NAME = ".warehouse-build.lock"
STATE_NAME = "_warehouse_build_state.json"
FORMAT = "both"


class WarehouseConfig(Config):
    """Run-scoped options shared by the warehouse asset (scheduled defaults are quiet)."""

    cache_root: str = ""
    output_dir: str = ""
    strict: bool = False
    keep_r25: bool = False
    force: bool = False
    publish: bool = True


def _cache_root(config: WarehouseConfig) -> Path:
    if config.cache_root:
        return Path(config.cache_root)
    from climate_platform.serving import inputs as serving_inputs

    return serving_inputs.default_cache_root()


def _output_dir(config: WarehouseConfig) -> Path:
    return Path(config.output_dir) if config.output_dir else build_output_dir()


def _state_path(output_dir: Path) -> Path:
    return output_dir / STATE_NAME


def _read_state(output_dir: Path) -> dict:
    try:
        return read_json(_state_path(output_dir))
    except (OSError, ValueError):
        return {}


def _complete(output_dir: Path) -> bool:
    return pipeline.skip_if_complete(output_dir, spec.DEFAULT_NAME, FORMAT, overwrite=False)


def _fingerprint(roots) -> str:
    return serving_trigger.fingerprint(roots.nldas, roots.noaa, roots.usdm, roots.usgs)


def _skip_if_built(state: dict, fingerprint: str, *, require_published: bool) -> bool:
    if state.get("fingerprint") != fingerprint:
        return False
    return bool(state.get("published")) if require_published else True


def run_warehouse(
    *,
    cache_root,
    output_dir,
    strict: bool = False,
    keep_r25: bool = False,
    force: bool = False,
    store=None,
    log=print,
) -> dict:
    """Resolve cache Gold, build the merge when ready, and publish the snapshot to ``store``.

    Returns a report whose ``status`` is one of ``WAITING`` (a source is missing/incomplete),
    ``BUSY`` (another build holds the lock), ``SKIPPED`` (unchanged inputs already published),
    or ``complete``. S3 upload errors are not swallowed, so Dagster retries them.
    """
    output_dir = Path(output_dir)
    resolution = cache.resolve_cache_roots(cache_root)
    if not resolution.ready:
        log(f"[warehouse] waiting: {resolution.reason}")
        return {
            "status": "WAITING",
            "reason": resolution.reason,
            "missing": list(resolution.missing),
        }

    roots = resolution.roots
    fingerprint = _fingerprint(roots)
    require_published = store is not None
    if (
        not force
        and _skip_if_built(
            _read_state(output_dir), fingerprint, require_published=require_published
        )
        and _complete(output_dir)
    ):
        log(f"[warehouse] unchanged ({fingerprint[:12]}); skip")
        return {"status": "SKIPPED", "fingerprint": fingerprint, "reason": "unchanged inputs"}

    try:
        with exclusive_run(output_dir / LOCK_NAME):
            state = _read_state(output_dir)
            if (
                not force
                and _skip_if_built(state, fingerprint, require_published=require_published)
                and _complete(output_dir)
            ):
                log(f"[warehouse] unchanged ({fingerprint[:12]}); skip")
                return {"status": "SKIPPED", "fingerprint": fingerprint}
            report = pipeline.build(
                roots,
                output_dir,
                strict=strict,
                keep_r25=keep_r25,
                output_format=FORMAT,
                overwrite=True,
                log=log,
            )
    except BlockingIOError:
        log("[warehouse] another build is running; skip")
        return {"status": "BUSY", "fingerprint": fingerprint, "reason": "build lock held"}
    except (FileNotFoundError, ValueError) as exc:
        log(f"[warehouse] waiting: {exc}")
        return {"status": "WAITING", "fingerprint": fingerprint, "reason": str(exc)}

    published = publish_snapshot(output_dir, store, log=log) if store is not None else None
    write_json_atomic(
        _state_path(output_dir),
        {
            "fingerprint": fingerprint,
            "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "rows": report.get("rows"),
            "weeks": report.get("weeks"),
            "published": published,
        },
    )
    return {
        "status": report.get("status", "complete"),
        "fingerprint": fingerprint,
        "rows": report.get("rows"),
        "outputs": report.get("outputs", {}),
        "published": published,
    }


@asset(
    name=WAREHOUSE_KEY,
    group_name=WAREHOUSE_GROUP,
    deps=[AssetKey(f"{source}_gold") for source in SOURCES],
    required_resource_keys={"layer_stores"},
    retry_policy=RetryPolicy(max_retries=2, delay=30),
    compute_kind="python",
    description=(
        "Merge the four Gold products into the weekly warehouse and publish the snapshot to "
        "climate-warehouse once every source is ready."
    ),
)
def warehouse_gold(context: AssetExecutionContext, config: WarehouseConfig) -> dict:
    store = context.resources.layer_stores["warehouse"] if config.publish else None
    report = run_warehouse(
        cache_root=_cache_root(config),
        output_dir=_output_dir(config),
        strict=config.strict,
        keep_r25=config.keep_r25,
        force=config.force,
        store=store,
        log=context.log.info,
    )
    context.add_output_metadata(
        {
            "status": report.get("status"),
            "reason": report.get("reason"),
            "fingerprint": report.get("fingerprint"),
            "rows": report.get("rows"),
            "published": MetadataValue.json(report.get("published")),
        }
    )
    return report


warehouse_assets = [warehouse_gold]
