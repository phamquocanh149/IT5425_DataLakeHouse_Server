"""USGS auto-publish adapter: uploaded crawl workspace -> medallion -> artifacts."""

from __future__ import annotations

import json
import os
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.common.hashing import file_hash
from climate_platform.datasets.usgs import bundle
from climate_platform.medallion.runner import MedallionLockError, medallion_lock
from climate_platform.modules.processing import auto_publish
from climate_platform.modules.processing.auto_publish import (
    PublishResult,
    download_records,
    prune_cache,
    record_targets,
    safe_record_name,
    tree_artifacts,
)

_EXTRACTION_STATE = ".extraction.json"


def _safe_member(name):
    return auto_publish.safe_archive_parts(name)


def _extract(archive, target):
    target = Path(target).resolve()
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as bundle:
        members = bundle.infolist()
        auto_publish.check_archive_limits(members)
        total = 0
        for member in members:
            relative = _safe_member(member.filename)
            destination = target.joinpath(*relative)
            if not destination.resolve().is_relative_to(target):
                raise ValueError("USGS archive member escapes the Bronze root")
            if member.is_dir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            total += auto_publish.extract_member_limited(
                bundle,
                member,
                destination,
                max_bytes=auto_publish.MAX_ARCHIVE_UNCOMPRESSED_BYTES - total,
            )


def _target_for(uploads, bronze_root, record):
    name = safe_record_name(record.original_filename)
    if name.lower().endswith(".zip"):
        return Path(uploads) / name
    return Path(bronze_root) / name


def _zip_records(records):
    """Newest record per archive name; a stale duplicate must not win."""
    latest = {}
    for record in sorted(records, key=auto_publish.record_order):
        if record.original_filename.lower().endswith(".zip"):
            latest[safe_record_name(record.original_filename)] = record
    return latest


def _zip_state(records):
    return {name: record.sha256 for name, record in _zip_records(records).items()}


def _write_state(path, state):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
    temporary.replace(path)


def _refresh_serving(details, log=print):
    """Best-effort versioned serving refresh after a successful USGS medallion build.

    A serving failure must not undo a good medallion publish; the previous serving snapshot
    stays active until the new one verifies and atomically swaps in.
    """
    from climate_platform.config import settings
    from climate_platform.serving.trigger import maybe_refresh

    if not settings.SERVING_AUTO_REFRESH:
        return {"skipped": "auto-refresh disabled"}
    gold_run = details.get("gold_run")
    silver_run = details.get("silver_run")
    weekly_run = details.get("weekly_run")
    if not (gold_run and silver_run and weekly_run):
        return {"skipped": "missing run paths"}
    return maybe_refresh(
        "usgs",
        fingerprint_paths=[gold_run, silver_run, weekly_run],
        serving_dir=settings.serving_path,
        gold_run=gold_run,
        silver_run=silver_run,
        weekly_run=weekly_run,
        log=log,
    )


def _derivative_artifacts(manifest, gold_run, bundle_prefix):
    """Artifacts for the ``gold_filled`` / ``gold_local_20x20`` siblings of a Gold run."""
    derivatives = manifest.get("gold_derivatives") or {}
    if not derivatives:
        return []
    medallion = Path(gold_run).parent.parent
    prefix = f"{bundle_prefix}/medallion"
    artifacts = []
    for key in ("gold_filled", "gold_filled_report"):
        value = derivatives.get(key)
        if value and Path(value).is_file():
            relative = Path(value).relative_to(medallion).as_posix()
            artifacts.append(auto_publish.Artifact("gold", Path(value), f"{prefix}/{relative}"))
    local_root = derivatives.get("gold_local_20x20")
    if local_root and Path(local_root).is_dir():
        for path in sorted(Path(local_root).rglob("*")):
            if path.is_file():
                relative = path.relative_to(medallion).as_posix()
                artifacts.append(auto_publish.Artifact("gold", path, f"{prefix}/{relative}"))
    return artifacts


class UsgsPublisher:
    source = "usgs"

    def __init__(self, key_prefix="source=usgs", start=None, end=None):
        self.key_prefix = key_prefix
        self.start = start or os.environ.get("USGS_START", "2020-01-01")
        self.end = end or os.environ.get("USGS_END", "2022-12-31")
        # Wait this long for an in-flight USGS build, then SKIP the cycle instead of
        # failing the Dagster asset. A full GIS build runs far longer than the scheduled
        # interval, so a fail-fast non-blocking lock only produces false failures.
        self.lock_timeout = float(os.environ.get("USGS_PUBLISH_LOCK_TIMEOUT_SECONDS", "30"))

    @staticmethod
    def _workspace_regions(bronze):
        partitions = Path(bronze) / "normalized"
        regions = sorted(
            path.name.removeprefix("region=")
            for path in partitions.glob("region=*")
            if path.is_dir()
        )
        if not regions:
            raise ValueError("USGS workspace has no normalized region partitions")
        return tuple(regions)

    @staticmethod
    def _workspace_site_count(bronze):
        return len(
            {
                path.stem
                for path in (Path(bronze) / "normalized").glob("region=*/year=*/*.parquet")
                if path.is_file()
            }
        )

    @staticmethod
    def _build_label(created_at):
        value = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("USGS stage manifest timestamp must include a timezone")
        return value.astimezone(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S.%fZ")

    def _run_bundle(self, receipt, records, store, root, log):
        result = PublishResult(source=self.source, bronze_records=len(records))
        root.mkdir(parents=True, exist_ok=True)
        # Share one lock with the non-bundle fallback so two publishers cannot race.
        with medallion_lock(
            root.parent / "publish.lock",
            "USGS bundle already running",
            timeout=self.lock_timeout,
        ):
            inventory = root / "manifest.json"
            store.download(
                receipt.s3_object_key,
                inventory,
                expected_size=receipt.size_bytes,
                expected_sha256=receipt.sha256,
            )
            data = bundle.load_manifest(inventory)
            if bundle.manifest_source_date(data) != receipt.source_date:
                raise ValueError("USGS bundle source date does not match its registry record")
            snapshot = root / receipt.sha256
            snapshot.mkdir(exist_ok=True)
            bronze = snapshot / "bronze"
            candidates = {
                r.dataset_key: r
                for r in records
                if r.client_id == receipt.client_id and r.source_date == receipt.source_date
            }
            if not bronze.exists():
                staging = snapshot / "staging"
                if staging.exists():
                    shutil.rmtree(staging)
                staging.mkdir()
                uploads = snapshot / "parts"
                uploads.mkdir(exist_ok=True)
                paths = []
                for index, entry in enumerate(data["parts"]):
                    key = bundle.part_key(receipt.sha256, index)
                    record = candidates.get(key)
                    if record is None:
                        result.reason = f"Waiting for USGS part {index}"
                        return [], result
                    if (record.sha256, record.size_bytes) != (entry["sha256"], entry["size"]):
                        raise ValueError(f"USGS part {index} does not match manifest")
                    path = uploads / f"{index:04d}"
                    paths.append(path)
                    if (
                        path.is_file()
                        and path.stat().st_size == record.size_bytes
                        and file_hash(path) == record.sha256
                    ):
                        result.bronze_cached += 1
                    else:
                        if shutil.disk_usage(uploads).free < record.size_bytes:
                            raise ValueError("Insufficient space to download USGS Bronze")
                        store.download(
                            record.s3_object_key,
                            path,
                            expected_size=record.size_bytes,
                            expected_sha256=record.sha256,
                        )
                        result.bronze_downloaded += 1
                bundle.restore(data["files"], paths, staging)
                staging.rename(bronze)
                shutil.rmtree(uploads)
            # Imported here so the API/ingestion process does not load the heavy GIS/science
            # modules when it only registers publishers; ``auto_publish`` also imports this
            # adapter lazily.
            from climate_platform.datasets.usgs import pipeline
            from climate_platform.datasets.usgs.manifest import verified

            cfg = pipeline.config_from_values(
                {
                    "output": str(bronze),
                    "silver_root": str(snapshot / "silver"),
                    "gold_root": str(snapshot / "gold"),
                    "regions": self._workspace_regions(bronze),
                }
            )
            report = pipeline.run(
                cfg,
                bronze / "grid_huc_inputs/grid.csv",
                bronze / "grid_huc_inputs/wbd/WBDHU8.gpkg",
                gis_cache=root.parent / ".gis-cache",
                log=log,
            )
            result.ready, result.reason = report.ready, report.reason
            result.failures.update(report.failures)
            regions = self._workspace_regions(bronze)
            region_label = "-".join(regions)
            site_count = self._workspace_site_count(bronze)
            if not site_count:
                raise ValueError("USGS workspace has no normalized site files")
            bundle_label = f"{site_count}sites-{receipt.sha256[:16]}"
            result.details = {
                **report.details,
                "bundle_sha256": receipt.sha256,
                "bundle_prefix": (
                    f"{self.key_prefix}/snapshot={receipt.source_date}/region={region_label}"
                    f"/bundle={bundle_label}"
                ),
            }
            if not result.ready or result.failures:
                return [], result
            try:
                result.details["serving"] = _refresh_serving(result.details, log)
            except Exception as exc:
                result.details["serving"] = {"error": f"{type(exc).__name__}: {exc}"}
            artifacts = []
            for stage in ("silver", "weekly", "gold"):
                run = Path(report.details[f"{stage}_run"])
                pipeline_manifest = verified(run, expected_stage=stage)
                layer = "gold" if stage == "gold" else "silver"
                prefix = (
                    f"{result.details['bundle_prefix']}/medallion/{stage}"
                    f"/build={self._build_label(pipeline_manifest['created_at'])}"
                )
                for name in [item["path"] for item in pipeline_manifest["outputs"]] + [
                    "manifest.json"
                ]:
                    artifacts.append(auto_publish.Artifact(layer, run / name, f"{prefix}/{name}"))
                if stage == "gold":
                    artifacts += _derivative_artifacts(
                        pipeline_manifest, run, result.details["bundle_prefix"]
                    )
            return artifacts, result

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
        eligible = [r for r in current if r.s3_bucket == bronze_store.bucket]
        manifests = [r for r in eligible if r.dataset_key == bundle.MANIFEST]
        if manifests:
            try:
                return self._run_bundle(
                    max(manifests, key=auto_publish.record_order),
                    eligible,
                    bronze_store,
                    Path(cache_root) / "bundles",
                    log,
                )
            except MedallionLockError as exc:
                # Another USGS build is still running: skip this cycle, do not fail the
                # asset. The in-flight build will publish; the next tick catches up.
                result.reason = f"USGS bundle already running; skipped this cycle ({exc})"
                return [], result
            except Exception as exc:
                result.failures["bundle"] = f"{type(exc).__name__}: {exc}"
                return [], result
        try:
            with medallion_lock(
                Path(cache_root) / "publish.lock",
                "USGS publisher already running",
                timeout=self.lock_timeout,
            ):
                return self._run_legacy(eligible, bronze_store, Path(cache_root), log)
        except MedallionLockError as exc:
            result.reason = f"USGS publisher already running; skipped this cycle ({exc})"
            return [], result

    def _run_legacy(self, eligible, bronze_store, cache_root, log):
        result = PublishResult(source=self.source)
        current = [r for r in eligible if not r.dataset_key.startswith(bundle.PREFIX)]
        result.bronze_records = len(current)
        uploads = cache_root / "uploads"
        bronze_root = cache_root / "bronze"
        silver_root = cache_root / "silver"
        gold_root = cache_root / "gold"
        cache_root.mkdir(parents=True, exist_ok=True)
        # Non-zip records land flat in ``bronze_root`` and never touch ``uploads``; the
        # extraction-state writer below still needs the directory to exist.
        uploads.mkdir(parents=True, exist_ok=True)

        def target_for(record):
            return _target_for(uploads, bronze_root, record)

        try:
            result.bronze_downloaded, result.bronze_cached = download_records(
                current, bronze_store, target_for, log=log
            )
            state_file = uploads / _EXTRACTION_STATE
            targets = record_targets(current, bronze_store, target_for)
            markers = [
                uploads / (target.name + ".extracted")
                for target in targets
                if target.name.lower().endswith(".zip")
            ]
            prune_cache(uploads, targets, extra=[state_file, *markers])
            state = _zip_state(current)
            previous = {}
            if state_file.is_file():
                try:
                    previous = json.loads(state_file.read_text(encoding="utf-8"))
                except ValueError:
                    previous = {}
            if state != previous:
                if bronze_root.is_symlink():
                    bronze_root.unlink()
                elif bronze_root.exists():
                    shutil.rmtree(bronze_root)
                for marker in uploads.glob("*.extracted"):
                    marker.unlink()
            for name, record in _zip_records(current).items():
                archive = uploads / name
                marker = uploads / (name + ".extracted")
                if marker.is_file() and marker.read_text(encoding="ascii").strip() == record.sha256:
                    continue
                _extract(archive, bronze_root)
                marker.parent.mkdir(parents=True, exist_ok=True)
                marker.write_text(record.sha256 + "\n", encoding="ascii")
            _write_state(state_file, state)
        except Exception as exc:
            result.failures["bronze_layout"] = f"{type(exc).__name__}: {exc}"
            return [], result

        if not (bronze_root / "checkpoint.sqlite").is_file():
            result.reason = (
                "no USGS crawl workspace in Bronze (need checkpoint.sqlite + catalog.json)"
            )
            return [], result

        from climate_platform.datasets.usgs import pipeline as usgs_pipeline
        from climate_platform.datasets.usgs.config import Config

        grid = os.environ.get("USGS_GRID") or str(bronze_root / "grid_huc_inputs" / "grid.csv")
        wbd = os.environ.get("USGS_WBD") or str(
            bronze_root / "grid_huc_inputs" / "wbd" / "WBDHU8.gpkg"
        )
        if not Path(grid).is_file() or not Path(wbd).is_file():
            result.reason = "missing USGS grid/WBD inputs (set USGS_GRID and USGS_WBD)"
            return [], result
        try:
            regions = self._workspace_regions(bronze_root)
        except ValueError:
            regions = None
        cfg = Config(
            start=self.start,
            end=self.end,
            output=str(bronze_root),
            silver_root=str(silver_root),
            gold_root=str(gold_root),
            **(dict(regions=regions) if regions else {}),
        ).check()
        try:
            report = usgs_pipeline.run(cfg, grid, wbd, log=log)
        except Exception as exc:
            result.failures["pipeline"] = f"{type(exc).__name__}: {exc}"
            return [], result
        result.ready = report.ready
        result.reason = report.reason
        result.failures.update(report.failures)
        result.details = report.details
        if result.ready and not result.failures:
            try:
                result.details["serving"] = _refresh_serving(result.details, log)
            except Exception as exc:
                result.details["serving"] = {"error": f"{type(exc).__name__}: {exc}"}

        artifacts = []
        if usgs_pipeline._completed_runs(silver_root, "silver"):
            artifacts += tree_artifacts("silver", silver_root, self.key_prefix)
        if usgs_pipeline._completed_runs(gold_root, "gold"):
            artifacts += tree_artifacts("gold", gold_root, self.key_prefix)
        return artifacts, result
