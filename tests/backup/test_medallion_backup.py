"""Stage 5 complete checkpoints: corruption, lineage, recipes, WAL and restore replay."""

import json
import sqlite3

import pytest

from scripts.backup.medallion_backup import create, restore, verify, reconcile, pipeline_lock
from climate_platform.config import settings
from tests.usdm.test_usdm import pipeline, run  # noqa: F401


def materialize_local_bronze(pipeline, store):
    """Mirror the in-memory S3 objects into the legacy local Bronze layout.

    The application writes Bronze to the object store; the checkpoint format still supports
    legacy local Bronze, and these tests exercise that capture/reconcile path offline.
    """
    root = pipeline[1].parent
    registry = root / "metadata/ingestion.sqlite3"
    with sqlite3.connect(registry) as db:
        rows = db.execute(
            "SELECT file_id, stored_path FROM observations WHERE s3_object_key IS NOT NULL"
        ).fetchall()
        for file_id, uri in rows:
            bucket, _, key = uri[len("s3://") :].partition("/")
            destination = root / "data_lake" / "bronze" / key
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(store.data[key])
            db.execute(
                "UPDATE observations SET stored_path=?, s3_bucket=NULL, s3_object_key=NULL, "
                "s3_version_id=NULL WHERE file_id=?",
                ("data_lake/bronze/" + key, file_id),
            )
        db.commit()


def seed_store_from_restored(root, store):
    """Re-materialise restored local Bronze back into the in-memory object store."""
    from climate_platform.s3.keys import object_key

    registry = root / "metadata/ingestion.sqlite3"
    with sqlite3.connect(registry) as db:
        rows = db.execute(
            "SELECT file_id, source, source_date, dataset_key, revision, sha256, "
            "original_filename, stored_path FROM observations"
        ).fetchall()
        for file_id, source, day, dkey, revision, sha, name, local in rows:
            key = object_key(source, day, dkey, revision, sha, name)
            store.data[key] = (root / local).read_bytes()
            store.versions[key] = ["v-" + sha[:8]]
            db.execute(
                "UPDATE observations SET s3_bucket=?, s3_object_key=?, s3_version_id=? "
                "WHERE file_id=?",
                (store.bucket, key, "v-" + sha[:8], file_id),
            )
        db.commit()


def make(pipeline, tmp_path, store):
    assert run(pipeline)["succeeded"] == 1
    materialize_local_bronze(pipeline, store)
    root = pipeline[1].parent
    bundle = tmp_path / "checkpoint"
    create(root, bundle, images=["test-image"], writers_stopped=True)
    return root, bundle


def test_restore_history_and_replay(pipeline, tmp_path, offline_object_store, monkeypatch):
    assert run(pipeline)["succeeded"] == 1
    pipeline[2].write_bytes(b"corrected source")
    root, bundle = make(pipeline, tmp_path, offline_object_store)
    with sqlite3.connect(root / "metadata/access.sqlite3") as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE usage (bytes INTEGER)")
        db.execute("INSERT INTO usage VALUES (123)")
        db.commit()
        second = tmp_path / "checkpoint-with-accounting"
        create(root, second, images=["test-image"], writers_stopped=True)
    target = tmp_path / "restored"
    result = restore(second, target)
    assert result["builds"] == result["observations"] == result["gold_rows"] == 2
    assert result["s3_objects_pending_live_verification"] == 0
    with sqlite3.connect(target / "metadata/access.sqlite3") as db:
        assert db.execute("SELECT bytes FROM usage").fetchone()[0] == 123
    seed_store_from_restored(target, offline_object_store)
    monkeypatch.setattr(settings, "BASE_DIR", target)
    from climate_platform.datasets.usdm.processor import run_pipeline

    assert run_pipeline(pipeline[0], target / "products", "fixture-python")["skipped"] == 1
    with pytest.raises(ValueError, match="NEW"):
        restore(bundle, target)


@pytest.mark.parametrize("component", ["raw", "silver", "warehouse", "recipe", "extra"])
def test_corruption_rejected_before_target_creation(
    pipeline, tmp_path, offline_object_store, component
):
    _, bundle = make(pipeline, tmp_path, offline_object_store)
    root = bundle / "payload"
    paths = {
        "raw": next(p for p in (root / "data_lake/bronze").rglob("*") if p.is_file()),
        "silver": next((root / "products/silver").rglob("*.parquet")),
        "warehouse": root / "products/warehouse.sqlite3",
        "recipe": next((root / "recipes").glob("*.py")),
        "extra": root / "unexpected",
    }
    paths[component].write_bytes(b"corrupt")
    target = tmp_path / "restore"
    with pytest.raises(ValueError, match="checksum"):
        restore(bundle, target)
    assert not target.exists()


def test_missing_historical_recipe_fails_closed(pipeline, tmp_path, offline_object_store):
    import shutil

    run(pipeline)
    materialize_local_bronze(pipeline, offline_object_store)
    old = next((pipeline[1] / "recipes").glob("*.py"))
    supplied = tmp_path / "historical.py"
    shutil.copyfile(old, supplied)
    old.unlink()
    with pytest.raises(FileNotFoundError):
        create(pipeline[1].parent, tmp_path / "bad", images=["test"], writers_stopped=True)
    assert not (tmp_path / "bad/manifest.json").exists()
    complete = tmp_path / "complete"
    create(pipeline[1].parent, complete, recipes=[supplied], images=["test"], writers_stopped=True)
    restored = tmp_path / "restored"
    restore(complete, restored)
    # Historical recipes survive restore -> another backup without external files.
    create(restored, tmp_path / "second", images=["test"], writers_stopped=True)


def test_warehouse_mismatch_and_pipeline_lock(pipeline, tmp_path, offline_object_store):
    run(pipeline)
    materialize_local_bronze(pipeline, offline_object_store)
    with pipeline_lock(pipeline[1]), pytest.raises(OSError):
        create(pipeline[1].parent, tmp_path / "locked", images=["test"], writers_stopped=True)
    with sqlite3.connect(pipeline[1] / "warehouse.sqlite3") as db:
        db.execute("UPDATE gold_cells SET drought='D4'")
    with pytest.raises(ValueError, match="CSV/warehouse"):
        create(pipeline[1].parent, tmp_path / "bad", images=["test"], writers_stopped=True)


def test_lineage_mismatch(pipeline, tmp_path, offline_object_store):
    _, bundle = make(pipeline, tmp_path, offline_object_store)
    root = bundle / "payload"
    with sqlite3.connect(root / "products/warehouse.sqlite3") as db:
        db.execute("UPDATE builds SET revision=99")
    with pytest.raises(ValueError, match="lineage"):
        reconcile(root)


def test_acknowledgement_and_disjoint_paths(pipeline, tmp_path):
    run(pipeline)
    with pytest.raises(ValueError, match="Stop all"):
        create(pipeline[1].parent, tmp_path / "bad", images=["test"])
    with pytest.raises(ValueError, match="distinct"):
        create(pipeline[1].parent, pipeline[1] / "bad", images=["test"], writers_stopped=True)


def test_s3_requires_volume_and_live_verification(pipeline, tmp_path, offline_object_store):
    import io

    root, bundle = make(pipeline, tmp_path, offline_object_store)
    with sqlite3.connect(root / "metadata/ingestion.sqlite3") as db:
        raw = db.execute("SELECT stored_path FROM observations").fetchone()[0]
        db.execute(
            "UPDATE observations SET s3_bucket='test',s3_object_key='raw',s3_version_id='v1'"
        )
    with pytest.raises(ValueError, match="MinIO volume"):
        create(root, tmp_path / "incomplete", images=["test"], writers_stopped=True)
    volume = tmp_path / "minio"
    (volume / ".minio.sys").mkdir(parents=True)
    (volume / "fixture").write_bytes(b"not a real MinIO volume")
    with sqlite3.connect(root / "metadata/access.sqlite3") as db:
        db.execute("CREATE TABLE usage (id INTEGER)")
    s3_bundle = tmp_path / "s3-checkpoint"

    class FakeS3:
        def get_object(self, **kwargs):
            assert kwargs == {"Bucket": "test", "Key": "raw", "VersionId": "v1"}
            return {"Body": io.BytesIO((root / raw).read_bytes())}

        def list_buckets(self):
            return {"Buckets": [{"Name": "test"}]}

        def get_bucket_versioning(self, **kwargs):
            return {"Status": "Enabled"}

        def get_paginator(self, operation):
            assert operation == "list_object_versions"
            return self

        def paginate(self, **kwargs):
            return [
                {
                    "Versions": [{"Key": "raw", "VersionId": "v1", "IsLatest": True}],
                    "DeleteMarkers": [{"Key": "removed", "VersionId": "v2", "IsLatest": True}],
                }
            ]

    from scripts.backup.medallion_backup import s3_inventory

    versions = tmp_path / "versions.json"
    versions.write_text(json.dumps(s3_inventory(FakeS3())))
    create(
        root,
        s3_bundle,
        minio=volume,
        images=["test"],
        writers_stopped=True,
        version_inventory=versions,
    )
    assert verify(s3_bundle)["reconciliation"]["s3_objects_pending_live_verification"] == 1

    assert (
        reconcile(s3_bundle / "payload", s3_client=FakeS3())["s3_objects_pending_live_verification"]
        == 0
    )


def test_manifest_corruption(pipeline, tmp_path, offline_object_store):
    _, bundle = make(pipeline, tmp_path, offline_object_store)
    (bundle / "manifest.json").write_text(json.dumps({"format_version": 99}))
    with pytest.raises(ValueError, match="Manifest checksum"):
        verify(bundle)


def test_recovery_evidence_does_not_claim_offhost_or_service_acceptance(
    pipeline, tmp_path, offline_object_store
):
    import shutil
    from scripts.backup.recovery_drill import drill

    _, bundle = make(pipeline, tmp_path, offline_object_store)
    copy = tmp_path / "second-copy"
    shutil.copytree(bundle, copy)
    evidence = drill(bundle, tmp_path / "restored", tmp_path / "report.json", verified_copy=copy)
    assert evidence["copy_bytes_verified"]
    assert evidence["data_recovery_seconds"] > 0
    assert evidence["service_rto_seconds"] is None
    assert evidence["rpo_seconds"] is None
    assert evidence["production_acceptance"] == "pending"
