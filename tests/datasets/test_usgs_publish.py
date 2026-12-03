"""Unit tests for the USGS auto-publish adapter (no crawl, no real S3)."""

from __future__ import annotations

import hashlib
import io
import os
import sys
import types
import zipfile
from dataclasses import dataclass
from pathlib import Path

import pytest

from climate_platform.datasets.usgs import publish
from climate_platform.modules.processing import auto_publish


@dataclass
class Record:
    source: str = "usgs"
    status: str = "VERIFIED"
    is_current: bool = True
    s3_object_key: str = "key"
    s3_bucket: str = "climate-bronze"
    dataset_key: str = ""
    original_filename: str = "workspace.zip"
    sha256: str = ""
    size_bytes: int = 0
    source_date: str = "2026-01-01"
    received_at: str = "2026-01-01T00:00:00+00:00"
    revision: int = 1
    file_id: str = "file"


class FakeStore:
    bucket = "climate-bronze"

    def __init__(self, payloads):
        self.payloads = payloads
        self.downloaded = []

    def download(self, key, destination, *, expected_size=None, expected_sha256=None):
        data = self.payloads[key]
        assert len(data) == expected_size
        assert hashlib.sha256(data).hexdigest() == expected_sha256
        destination = Path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        self.downloaded.append(key)
        return destination


@pytest.mark.parametrize(
    "member",
    [
        "\\..\\evil.txt",
        "..\\evil",
        "C:/evil",
        "C:\\evil",
        "//host/share/x",
        "/etc/passwd",
        "a/../../evil",
        "folder/file:stream",
    ],
)
def test_safe_member_rejects_windows_escape_vectors(member):
    with pytest.raises(ValueError):
        publish._safe_member(member)


def test_extract_rejects_member_that_escapes_target(tmp_path):
    archive = tmp_path / "escape.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("../evil.txt", b"evil")
    target = tmp_path / "bronze"

    with pytest.raises(ValueError):
        publish._extract(archive, target)
    assert not (tmp_path / "evil.txt").exists()


def test_extract_preserves_nested_relative_paths(tmp_path):
    archive = tmp_path / "workspace.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("cache/bronze/file.txt", b"payload")
    target = tmp_path / "bronze"

    publish._extract(archive, target)

    assert (target / "cache" / "bronze" / "file.txt").read_bytes() == b"payload"


def test_extract_rejects_zip_bomb(tmp_path, monkeypatch):
    archive = tmp_path / "bomb.zip"
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as bundle:
        bundle.writestr("big.bin", b"0" * 8192)
    monkeypatch.setattr(auto_publish, "MAX_ARCHIVE_UNCOMPRESSED_BYTES", 1024)

    with pytest.raises(ValueError):
        publish._extract(archive, tmp_path / "bronze")


def test_extract_rejects_member_count_limit(tmp_path, monkeypatch):
    archive = tmp_path / "many.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("a.txt", b"a")
        bundle.writestr("b.txt", b"b")
    monkeypatch.setattr(auto_publish, "MAX_ARCHIVE_MEMBERS", 1)

    with pytest.raises(ValueError):
        publish._extract(archive, tmp_path / "bronze")


def test_zip_state_prefers_newest_duplicate(tmp_path):
    old = Record(
        original_filename="workspace.zip",
        sha256="a" * 64,
        received_at="2026-01-01T00:00:00+00:00",
        revision=1,
    )
    new = Record(
        original_filename="workspace.zip",
        sha256="b" * 64,
        received_at="2026-01-02T00:00:00+00:00",
        revision=2,
    )

    assert publish._zip_state([new, old]) == {"workspace.zip": "b" * 64}


def test_non_zip_target_uses_original_filename_not_dataset_key(tmp_path):
    record = Record(dataset_key="../../outside/place", original_filename="../normal.csv")
    target = publish._target_for(tmp_path / "uploads", tmp_path / "bronze", record)

    assert target == tmp_path / "bronze" / "normal.csv"


def test_zip_target_ignores_dataset_key(tmp_path):
    record = Record(dataset_key="../../outside/place", original_filename="archive.zip")
    target = publish._target_for(tmp_path / "uploads", tmp_path / "bronze", record)

    assert target == tmp_path / "uploads" / "archive.zip"


def test_explicit_roots_win_over_environment_without_mutation(tmp_path, monkeypatch):
    from climate_platform.datasets.usgs import paths
    from climate_platform.datasets.usgs.config import Config

    monkeypatch.setenv("USGS_SILVER_ROOT", str(tmp_path / "env-silver"))
    monkeypatch.setenv("USGS_GOLD_ROOT", str(tmp_path / "env-gold"))
    before = dict(os.environ)
    cfg = Config(
        output=str(tmp_path / "bronze"),
        silver_root=str(tmp_path / "cache-silver"),
        gold_root=str(tmp_path / "cache-gold"),
    )

    silver, gold = paths.resolve_roots(cfg)

    assert silver == tmp_path / "cache-silver"
    assert gold == tmp_path / "cache-gold"
    assert dict(os.environ) == before


def _workspace_zip(payload, *, stale=True):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("checkpoint.sqlite", payload)
        if stale:
            bundle.writestr("stale.txt", b"stale")
    return buffer.getvalue()


def test_publisher_reextracts_when_zip_set_changes(tmp_path, monkeypatch):
    first, second = _workspace_zip(b"first"), _workspace_zip(b"second", stale=False)
    record = Record(
        s3_object_key="zip",
        original_filename="workspace.zip",
        sha256=hashlib.sha256(first).hexdigest(),
        size_bytes=len(first),
    )
    store = FakeStore({"zip": first})
    publisher = publish.UsgsPublisher()
    fake_pipeline = types.SimpleNamespace(
        run=lambda *args, **kwargs: pytest.fail("pipeline should not run without grid/WBD"),
        _completed_runs=lambda *args, **kwargs: [],
    )
    monkeypatch.setitem(sys.modules, "climate_platform.datasets.usgs.pipeline", fake_pipeline)

    _, result = publisher.run([record], bronze_store=store, cache_root=tmp_path)
    assert result.reason.startswith("missing USGS grid/WBD")

    new_record = Record(
        s3_object_key="zip2",
        original_filename="workspace.zip",
        sha256=hashlib.sha256(second).hexdigest(),
        size_bytes=len(second),
    )
    store.payloads["zip2"] = second
    _, result = publisher.run([new_record], bronze_store=store, cache_root=tmp_path)

    assert (tmp_path / "bronze" / "checkpoint.sqlite").read_bytes() == b"second"
    assert not (tmp_path / "bronze" / "stale.txt").exists()
    assert result.reason.startswith("missing USGS grid/WBD")


def test_legacy_non_zip_workspace_keeps_bronze_without_extraction_state(tmp_path, monkeypatch):
    """Flat (non-zip) USGS uploads must not crash on the zip extraction-state writer."""
    payload = b"sqlite-bytes"
    record = Record(
        s3_object_key="cp",
        original_filename="checkpoint.sqlite",
        dataset_key="checkpoint.sqlite",
        sha256=hashlib.sha256(payload).hexdigest(),
        size_bytes=len(payload),
    )
    store = FakeStore({"cp": payload})
    publisher = publish.UsgsPublisher()
    fake_pipeline = types.SimpleNamespace(
        run=lambda *args, **kwargs: pytest.fail("pipeline should not run without grid/WBD"),
        _completed_runs=lambda *args, **kwargs: [],
    )
    monkeypatch.setitem(sys.modules, "climate_platform.datasets.usgs.pipeline", fake_pipeline)

    artifacts, result = publisher.run([record], bronze_store=store, cache_root=tmp_path)

    assert not artifacts
    assert result.failures == {}
    assert (tmp_path / "bronze" / "checkpoint.sqlite").read_bytes() == payload
    assert result.reason.startswith("missing USGS grid/WBD")


def test_bundle_roundtrip_waits_for_verified_parts(tmp_path, monkeypatch):
    import json

    from climate_platform.datasets.usgs import bundle

    monkeypatch.setattr(bundle, "PART_SIZE", 8)
    names = sorted(
        bundle.REQUIRED | {"raw/test.json.gz", "normalized/region=01/year=2020/test.parquet"}
    )
    payload = b"hello!" * len(names)
    chunks = [payload[i : i + 8] for i in range(0, len(payload), 8)]

    def entry(data):
        return {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}

    inventory = json.dumps(
        {
            "version": 1,
            "files": [{"path": name, **entry(b"hello!")} for name in names],
            "parts": [entry(chunk) for chunk in chunks],
        }
    ).encode()

    def receipt(key, data):
        record = Record(
            dataset_key=key,
            source_date=bundle.DATE,
            s3_object_key=key,
            sha256=entry(data)["sha256"],
            size_bytes=len(data),
        )
        record.client_id = "collector"
        return record

    manifest = receipt(bundle.MANIFEST, inventory)
    keys = [bundle.part_key(manifest.sha256, i) for i in range(len(chunks))]
    store = FakeStore({bundle.MANIFEST: inventory, **dict(zip(keys, chunks))})
    publisher = publish.UsgsPublisher()
    artifacts, result = publisher.run([manifest], bronze_store=store, cache_root=tmp_path)
    assert not artifacts and not result.ready and not result.failures
    assert result.reason == "Waiting for USGS part 0"

    records = [manifest, *(receipt(key, chunk) for key, chunk in zip(keys, chunks))]
    pipeline = types.ModuleType("climate_platform.datasets.usgs.pipeline")
    config_values = {}

    def config_from_values(values):
        config_values.update(values)
        return values

    pipeline.config_from_values = config_from_values
    pipeline.run = lambda *args, **kwargs: types.SimpleNamespace(
        ready=False, reason="fixture stops after restore", failures={}, details={}
    )
    manifest_module = types.ModuleType("climate_platform.datasets.usgs.manifest")
    manifest_module.verified = lambda *args, **kwargs: pytest.fail("No completed run")
    monkeypatch.setitem(sys.modules, pipeline.__name__, pipeline)
    monkeypatch.setitem(sys.modules, manifest_module.__name__, manifest_module)
    _, result = publisher.run(records, bronze_store=store, cache_root=tmp_path)
    assert result.reason == "fixture stops after restore"
    assert config_values["regions"] == ("01",)
    root = tmp_path / "bundles" / manifest.sha256 / "bronze"
    assert all((root / name).read_bytes() == b"hello!" for name in names)


def test_publisher_skips_when_lock_is_held(tmp_path):
    """A busy publish lock is a skipped cycle, not a failed asset."""
    from climate_platform.medallion.lock import exclusive_run

    publisher = publish.UsgsPublisher()
    publisher.lock_timeout = 0.1
    record = Record(s3_object_key="cp", dataset_key="checkpoint.sqlite")

    with exclusive_run(tmp_path / "publish.lock"):
        artifacts, result = publisher.run([record], bronze_store=FakeStore({}), cache_root=tmp_path)

    assert artifacts == []
    assert result.failures == {}
    assert "skipped" in result.reason


@pytest.mark.gis
def test_grid_huc_mapping_reuses_content_cache(tmp_path, monkeypatch):
    pytest.importorskip("geopandas")
    import pandas as pd

    from climate_platform.datasets.usgs import silver as silver_mod

    grid = pd.DataFrame({"grid_id": ["a", "b"], "Lon": [1.0, 2.0], "Lat": [3.0, 4.0]})
    grid_path = tmp_path / "grid.csv"
    grid_path.write_text("grid_id,lon,lat\na,1,3\nb,2,4\n", encoding="utf-8")
    wbd_path = tmp_path / "wbd.gpkg"
    wbd_path.write_bytes(b"wbd")
    calls = {"read_huc": 0}

    def fake_read_huc(path, layer, field):
        calls["read_huc"] += 1
        return object(), "EPSG:4326"

    def fake_map_grid(frame, _wbd):
        return frame.assign(huc8=["01010101"] * len(frame))

    monkeypatch.setattr(silver_mod, "read_huc", fake_read_huc)
    monkeypatch.setattr(silver_mod, "map_grid", fake_map_grid)
    cache = tmp_path / ".gis-cache"

    first, crs_first = silver_mod._grid_huc_mapping(grid, grid_path, wbd_path, cache)
    second, crs_second = silver_mod._grid_huc_mapping(grid, grid_path, wbd_path, cache)

    assert calls["read_huc"] == 1
    assert list(first.huc8) == list(second.huc8) == ["01010101", "01010101"]
    assert crs_first == crs_second == "EPSG:4326"
