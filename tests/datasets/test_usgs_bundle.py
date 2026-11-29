"""USGS transport bundle producer: encode, validate and restore."""

import json
import sqlite3

import pytest

from climate_platform.datasets.usgs import bundle, workspace


def _write(path, data=b"hello!"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_write_and_restore_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "PART_SIZE", 4096)
    source = tmp_path / "source"
    names = sorted(
        bundle.REQUIRED | {"raw/test.json.gz", "normalized/region=01/year=2020/site.parquet"}
    )
    payload = b"h" * 2000
    entries = [(name, _write(source / name, payload)) for name in names]
    output = tmp_path / "bundle"
    output.mkdir()

    manifest = bundle.write(entries, output, "2024-12-31")
    data = bundle.load_manifest(manifest)
    assert data["source_date"] == "2024-12-31"
    assert {entry["path"] for entry in data["files"]} == set(names)
    assert len(data["parts"]) > 1

    parts = [output / f"part-{index:04d}.bin" for index in range(len(data["parts"]))]
    restored = tmp_path / "restored"
    restored.mkdir()
    bundle.restore(data["files"], parts, restored)
    for name in names:
        assert (restored / name).read_bytes() == payload


def test_write_rejects_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(bundle, "PART_SIZE", 8)
    evil = _write(tmp_path / "evil", b"x")
    output = tmp_path / "bundle"
    output.mkdir()
    with pytest.raises(ValueError):
        bundle.write([("../escape", evil)], output, "2024-12-31")


def test_workspace_export_builds_valid_bundle(tmp_path):
    source = tmp_path / "source"
    reports = source / "reports"
    reports.mkdir(parents=True)
    (reports / "workflow_status.json").write_text(json.dumps({"status": "complete"}))
    (reports / "quality.json").write_text(json.dumps({"all_jobs_successful": True}))
    (reports / "raw_audit.json").write_text(json.dumps({"passed": True}))
    (source / "catalog.json").write_text("{}")
    _write(source / "grid_huc_inputs/grid.csv", b"site,lon,lat\n")
    _write(source / "grid_huc_inputs/wbd/WBDHU8.gpkg", b"gpkg")
    _write(source / "raw/test.json.gz", b"raw")
    _write(source / "normalized/region=01/year=2020/site.parquet", b"parquet")
    with sqlite3.connect(source / "checkpoint.sqlite") as db:
        db.execute("CREATE TABLE jobs (site TEXT)")
        db.execute("INSERT INTO jobs VALUES ('01')")

    output = tmp_path / "bundle"
    workspace.export(source, output, "2024-12-31")

    data = bundle.load_manifest(output / "manifest.json")
    names = {entry["path"] for entry in data["files"]}
    assert {"checkpoint.sqlite", "catalog.json", "raw/test.json.gz"} <= names
    assert any(name.startswith("normalized/") for name in names)

    restored = tmp_path / "restored"
    restored.mkdir()
    bundle.restore(
        data["files"],
        [output / f"part-{index:04d}.bin" for index in range(len(data["parts"]))],
        restored,
    )
    assert (restored / "normalized/region=01/year=2020/site.parquet").read_bytes() == b"parquet"
    assert (restored / "checkpoint.sqlite").stat().st_size > 0


def test_workspace_export_requires_passing_reports(tmp_path):
    source = tmp_path / "source"
    reports = source / "reports"
    reports.mkdir(parents=True)
    (reports / "workflow_status.json").write_text(json.dumps({"status": "running"}))
    with pytest.raises(ValueError):
        workspace.export(source, tmp_path / "bundle", "2024-12-31")
