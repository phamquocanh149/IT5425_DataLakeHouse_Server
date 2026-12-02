"""NOAA auto-publish adapter: Bronze S3 snapshot files -> local medallion -> artifacts."""

from __future__ import annotations

import os
from pathlib import Path

from climate_platform.config import settings
from climate_platform.datasets.noaa import bronze, pipeline, spec
from climate_platform.datasets.noaa import workspace as noaa_workspace
from climate_platform.medallion.io import outputs_complete, read_json, write_json_atomic
from climate_platform.medallion.runner import medallion_lock
from climate_platform.medallion.transport import restore as transport_restore
from climate_platform.modules.processing.auto_publish import (
    PublishResult,
    download_records,
    prune_cache,
    record_order,
    record_targets,
    safe_record_name,
    tree_artifacts,
)


def _record_path(root, record):
    return (
        Path(root)
        / f"ingest_date={record.source_date}"
        / safe_record_name(record.original_filename)
    )


def sync_bronze(records, bronze_store, bronze_root, log=print):
    def target_for(record):
        return _record_path(bronze_root, record)

    counts = download_records(records, bronze_store, target_for, log=log)
    prune_cache(Path(bronze_root), record_targets(records, bronze_store, target_for))
    return counts


def _latest_complete_snapshot(bronze_root):
    folders = sorted(Path(bronze_root).glob("ingest_date=*"))
    for folder in reversed(folders):
        if bronze.is_snapshot_complete(folder):
            return folder
    return None


def _calendar_path(configured=None, snapshot_dir=None):
    if configured:
        return Path(configured)
    value = os.environ.get("NOAA_WEEK_DATES_CSV")
    if value:
        return Path(value)
    if snapshot_dir is not None:
        bundled = Path(snapshot_dir) / "usdm_week_dates.csv"
        if bundled.is_file():
            return bundled
    from climate_platform.datasets.noaa import paths as noaa_paths

    return noaa_paths.default_week_dates_csv()


def _build_state_path(cache_root):
    return Path(cache_root) / "noaa_build_state.json"


def _last_built_sha(cache_root):
    """Return the manifest hash the current Silver/Gold cache was built from, if known."""
    try:
        state = read_json(_build_state_path(cache_root))
    except (OSError, ValueError):
        return None
    return state.get("manifest_sha256") if isinstance(state, dict) else None


def _serving_missing(serving_dir):
    """True when the NOAA dashboard feeds were never built (or the serving volume is fresh)."""
    from climate_platform.serving.paths import serving_root

    base = serving_root(serving_dir) / "feeds"
    return not all((base / feed).is_dir() for feed in ("noaa_tele", "noaa_enso"))


class NoaaPublisher:
    source = "noaa"

    def __init__(self, key_prefix="source=noaa", week_dates_csv=None):
        self.key_prefix = key_prefix
        self.week_dates_csv = week_dates_csv

    def run(self, records, *, bronze_store, cache_root, log=print):
        result = PublishResult(source=self.source)
        current = [
            record
            for record in records
            if record.source == self.source
            and record.status == "VERIFIED"
            and record.is_current
            and record.s3_object_key
        ]
        result.bronze_records = len(current)
        eligible = [record for record in current if record.s3_bucket == bronze_store.bucket]
        result.bronze_records = len(eligible)
        cache_root = Path(cache_root)
        bronze_root = cache_root / "bronze"
        silver_root = cache_root / "silver"
        gold_root = cache_root / "gold"
        cache_root.mkdir(parents=True, exist_ok=True)

        with medallion_lock(
            cache_root / "publish.lock", f"NOAA publisher already running ({cache_root})"
        ):
            manifests = transport_restore.manifest_records(eligible, noaa_workspace.format())
            rebuilt_from = None
            built_date = None
            force_rebuild = False
            if manifests:
                receipt = max(manifests, key=record_order)
                rebuilt_from = receipt.sha256
                built_date = receipt.source_date
                # A new manifest hash means a new crawl snapshot: rebuild even though the
                # previous Silver/Gold completion markers are still present.
                force_rebuild = _last_built_sha(cache_root) != rebuilt_from
                snapshot = bronze_root / f"ingest_date={receipt.source_date}"
                try:
                    transport_restore.restore_bundle(
                        receipt,
                        eligible,
                        bronze_store,
                        snapshot,
                        noaa_workspace.format(),
                        log=log,
                    )
                except transport_restore.WaitingForParts as exc:
                    result.reason = str(exc)
                    return [], result
                except Exception as exc:
                    result.failures["bundle"] = f"{type(exc).__name__}: {exc}"
                    return [], result
            else:
                try:
                    result.bronze_downloaded, result.bronze_cached = sync_bronze(
                        eligible, bronze_store, bronze_root, log
                    )
                except Exception as exc:
                    result.failures["bronze_sync"] = f"{type(exc).__name__}: {exc}"
                    return [], result

            snapshot = _latest_complete_snapshot(bronze_root)
            if snapshot is None:
                result.reason = (
                    "no complete NOAA snapshot in Bronze (need _manifest.json and 4 files)"
                )
                return [], result

            calendar = _calendar_path(self.week_dates_csv, snapshot)
            context = pipeline.default_context(
                bronze_root=bronze_root,
                silver_root=silver_root,
                gold_root=gold_root,
                week_dates_csv=calendar,
                snapshot_dir=snapshot,
                lock_file=cache_root / "noaa.lock",
                overwrite=force_rebuild,
            )
            try:
                report = pipeline.run(context, log)
            except Exception as exc:
                result.failures["pipeline"] = f"{type(exc).__name__}: {exc}"
                return [], result
            result.ready = report.ready
            result.reason = report.reason
            if report.details.get("calendar_ok") is False:
                note = "Gold skipped: missing NOAA week calendar (week_dates.csv)"
                result.reason = f"{report.reason}; {note}" if report.reason else note
            result.failures.update(report.failures)
            result.details = {"snapshot": str(snapshot), **report.details}

            silver_ok = outputs_complete(silver_root, spec.COMPLETE_MARKER, spec.SILVER_OUTPUTS)
            gold_ok = outputs_complete(gold_root, spec.COMPLETE_MARKER, spec.GOLD_OUTPUTS)
            artifacts = []
            if silver_ok:
                artifacts += tree_artifacts("silver", silver_root, self.key_prefix)
            if gold_ok:
                artifacts += tree_artifacts("gold", gold_root, self.key_prefix)

            if silver_ok and gold_ok:
                if rebuilt_from:
                    try:
                        write_json_atomic(
                            _build_state_path(cache_root),
                            {"manifest_sha256": rebuilt_from, "source_date": built_date},
                        )
                    except OSError as exc:
                        result.details["build_state_error"] = str(exc)
                # Refresh the dashboard feeds into the shared serving volume so a new
                # snapshot reaches the API without running the full serving CLI. This is
                # best-effort: a serving failure must not undo a good medallion publish.
                if force_rebuild or _serving_missing(settings.serving_path):
                    try:
                        from climate_platform.serving.refresh import refresh_noaa

                        result.details["serving"] = refresh_noaa(
                            silver_root=silver_root,
                            gold_root=gold_root,
                            serving_dir=settings.serving_path,
                            log=log,
                        )
                    except Exception as exc:
                        result.details["serving"] = {"error": f"{type(exc).__name__}: {exc}"}
            return artifacts, result
