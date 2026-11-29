"""Shared Bronze workspace transport: bundle format, per-dataset export and restore."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest

from climate_platform.medallion.transport import bundle, restore
from climate_platform.medallion.transport.spec import BundleFormat


def _format(part_size=2048):
    return BundleFormat(
        source="test",
        prefix="test/workspace-v1/",
        default_date="2022-12-31",
        allowed=lambda name: "/" not in name,
        part_size=part_size,
    )


def _write(path, data=b"hello!"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def test_bundle_roundtrip(tmp_path):
    fmt = _format()
    source = tmp_path / "source"
    names = ["a.json", "b.csv"]
    payload = b"h" * 3000
    entries = [(name, _write(source / name, payload)) for name in names]
    output = tmp_path / "bundle"
    output.mkdir()

    manifest = bundle.write(entries, output, fmt, "2024-12-31")
    data = bundle.load_manifest(manifest, fmt)
    assert data["source_date"] == "2024-12-31"
    assert {entry["path"] for entry in data["files"]} == set(names)
    assert len(data["parts"]) > 1

    restored = tmp_path / "restored"
    restored.mkdir()
    bundle.restore(
        data["files"],
        [output / f"part-{index:04d}.bin" for index in range(len(data["parts"]))],
        restored,
    )
    for name in names:
        assert (restored / name).read_bytes() == payload


def test_bundle_rejects_path_traversal(tmp_path):
    evil = _write(tmp_path / "evil", b"x")
    output = tmp_path / "bundle"
    output.mkdir()
    with pytest.raises(ValueError):
        bundle.write([("../escape", evil)], output, _format(), "2024-12-31")


def test_nldas_workspace_export(tmp_path):
    from climate_platform.datasets.nldas import workspace as nldas_workspace

    source = tmp_path / "bronze"
    fora = source / "FORA" / "2021-06" / "nldas_fora0125_h.a20210615.0000.020.nc"
    noah = source / "NOAH" / "2021-06" / "nldas_noah0125_h.a20210615.0000.020.nc"
    _write(fora, b"nc")
    _write(noah, b"nc")

    output = tmp_path / "bundle"
    nldas_workspace.export(source, output, "2021-06-22")

    fmt = nldas_workspace.format()
    data = bundle.load_manifest(output / "manifest.json", fmt)
    names = {entry["path"] for entry in data["files"]}
    assert names == {
        "FORA/2021-06/nldas_fora0125_h.a20210615.0000.020.nc",
        "NOAH/2021-06/nldas_noah0125_h.a20210615.0000.020.nc",
    }


def test_noaa_workspace_export(tmp_path):
    from climate_platform.datasets.noaa import spec as noaa_spec
    from climate_platform.datasets.noaa import workspace as noaa_workspace

    snapshot = tmp_path / "bronze" / "ingest_date=2026-01-01"
    snapshot.mkdir(parents=True)
    (snapshot / "_manifest.json").write_text("{}")
    for name in noaa_spec.REQUIRED_BRONZE_FILES:
        (snapshot / name).write_bytes(b"x")

    output = tmp_path / "bundle"
    noaa_workspace.export(tmp_path / "bronze", output, "2026-01-01")

    data = bundle.load_manifest(output / "manifest.json", noaa_workspace.format())
    names = {entry["path"] for entry in data["files"]}
    assert "_manifest.json" in names
    assert set(noaa_spec.REQUIRED_BRONZE_FILES) <= names


def test_usdm_workspace_export(tmp_path):
    from climate_platform.datasets.usdm import workspace as usdm_workspace

    shp_dir = tmp_path / "source" / "bronze" / "data" / "shp"
    for suffix in (".shp", ".shx", ".dbf", ".prj"):
        _write(shp_dir / f"USDM_20210622_M{suffix}", b"sidecar")
    grid = _write(tmp_path / "source" / "gold" / "data" / "usdmfinal.csv", b"grid,lon,lat\n")

    output = tmp_path / "bundle"
    usdm_workspace.export(tmp_path / "source", output, "2021-06-22")

    data = bundle.load_manifest(output / "manifest.json", usdm_workspace.format())
    names = {entry["path"] for entry in data["files"]}
    assert names == {"USDM_20210622_M.zip", "usdmfinal.csv"}
    assert grid.is_file()


@dataclass
class Record:
    dataset_key: str
    client_id: str
    source_date: str
    sha256: str
    size_bytes: int
    s3_object_key: str


class FakeStore:
    bucket = "climate-bronze"

    def __init__(self, payloads):
        self.payloads = payloads

    def download(self, key, destination, *, expected_size=None, expected_sha256=None):
        data = self.payloads[key]
        assert len(data) == expected_size
        assert hashlib.sha256(data).hexdigest() == expected_sha256
        Path(destination).parent.mkdir(parents=True, exist_ok=True)
        Path(destination).write_bytes(data)
        return destination


def _records_for(tmp_path, fmt):
    source = tmp_path / "source"
    entries = [(name, _write(source / name, name.encode())) for name in ("a.json", "b.csv")]
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()
    manifest = bundle.write(entries, bundle_dir, fmt, "2024-12-31")
    manifest_bytes = manifest.read_bytes()
    manifest_hash = hashlib.sha256(manifest_bytes).hexdigest()
    payloads = {"manifest": manifest_bytes}
    records = [
        Record(
            fmt.manifest_key,
            "client",
            "2024-12-31",
            manifest_hash,
            len(manifest_bytes),
            "manifest",
        )
    ]
    data = json.loads(manifest_bytes)
    for index, entry in enumerate(data["parts"]):
        payload = (bundle_dir / f"part-{index:04d}.bin").read_bytes()
        key = fmt.part_key(manifest_hash, index)
        payloads[f"part-{index}"] = payload
        records.append(
            Record(key, "client", "2024-12-31", entry["sha256"], entry["size"], f"part-{index}")
        )
    return records, FakeStore(payloads)


def test_restore_bundle_rebuilds_workspace(tmp_path):
    fmt = _format()
    records, store = _records_for(tmp_path, fmt)
    receipt = records[0]

    target = restore.restore_bundle(receipt, records, store, tmp_path / "bronze", fmt)

    assert (target / "a.json").read_bytes() == b"a.json"
    assert (target / "b.csv").read_bytes() == b"b.csv"


def test_restore_bundle_waits_for_missing_parts(tmp_path):
    fmt = _format()
    records, store = _records_for(tmp_path, fmt)

    with pytest.raises(restore.WaitingForParts):
        restore.restore_bundle(records[0], records[:1], store, tmp_path / "bronze", fmt)


def test_manifest_records_match_only_the_manifest_key():
    fmt = _format()
    manifest = SimpleNamespace(dataset_key=fmt.manifest_key)
    part = SimpleNamespace(dataset_key=fmt.part_key("abc", 0))
    legacy = SimpleNamespace()

    assert restore.manifest_records([manifest, part, legacy], fmt) == [manifest]
