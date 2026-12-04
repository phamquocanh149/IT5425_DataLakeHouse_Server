"""Dagster warehouse layer: cache resolution, snapshot publication and wait/skip behaviour.

No Dagster server or S3 is needed; these exercise the asset graph, the cache->roots mapping and
the pure ``run_warehouse`` flow with a fake store. Skipped when the optional Dagster extra is not
installed (``requirements-dagster.txt``).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

pytest.importorskip("dagster")

from climate_platform.datamart import cache, publish  # noqa: E402
from climate_platform.datamart.paths import GoldRoots  # noqa: E402
from climate_platform.orchestration import warehouse  # noqa: E402


class _FakeStore:
    def __init__(self):
        self.calls = []

    def publish(self, path, key, *, content_type="application/octet-stream"):
        data = Path(path).read_bytes()
        self.calls.append({"path": Path(path), "key": key, "content_type": content_type})
        return {
            "key": key,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "uploaded": True,
        }


def _write(path: Path, payload: bytes = b"x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _cache(cache_root: Path) -> Path:
    _write(cache_root / "nldas" / "gold" / "FORA" / "year=2022" / "data.parquet", b"fora")
    _write(cache_root / "nldas" / "gold" / "NOAH" / "year=2022" / "data.parquet", b"noah")
    _write(cache_root / "noaa" / "gold" / "climate_weekly.parquet", b"noaa")
    _write(
        cache_root
        / "usdm"
        / "products"
        / "gold"
        / "source=usdm"
        / "week_date=2022-01-04"
        / "build=abc"
        / "deadbeef.csv",
        b"usdm",
    )
    manifest = cache_root / "usgs" / "bundles" / "sha" / "gold" / "medallion" / "gold" / "1"
    _write(
        manifest / "manifest.json",
        json.dumps(
            {"status": "complete", "stage": "gold", "completed_at": "2022-01-05T00:00:00"}
        ).encode(),
    )
    return cache_root


def test_warehouse_asset_depends_on_all_gold():
    from dagster import AssetKey

    from climate_platform.orchestration.definitions import defs

    graph = defs.get_repository_def().asset_graph
    parents = {
        key.to_user_string() for key in graph.get(AssetKey(warehouse.WAREHOUSE_KEY)).parent_keys
    }
    assert parents == {f"{source}_gold" for source in warehouse.SOURCES}


def test_warehouse_job_and_schedule_are_wired():
    from climate_platform.orchestration.definitions import defs

    repo = defs.get_repository_def()
    selected = {
        key.to_user_string()
        for key in repo.get_job("warehouse_publish_all").asset_layer.selected_asset_keys
    }
    assert selected == {warehouse.WAREHOUSE_KEY}

    schedule = next(s for s in repo.schedule_defs if s.name == "warehouse_publish_all_schedule")
    assert schedule.cron_schedule == "4-59/30 * * * *"


def test_resolve_cache_roots_maps_publisher_layout(tmp_path):
    root = _cache(tmp_path / "cache")

    resolved = cache.resolve_cache_roots(root)

    assert resolved.ready
    assert resolved.missing == ()
    assert resolved.roots == GoldRoots(
        nldas=root / "nldas" / "gold",
        noaa=root / "noaa" / "gold",
        usdm=root / "usdm" / "products",
        usgs=root / "usgs" / "bundles" / "sha" / "gold",
    )


def test_resolve_cache_roots_reports_missing_sources(tmp_path):
    resolved = cache.resolve_cache_roots(tmp_path / "empty")

    assert not resolved.ready
    assert resolved.missing == ("nldas", "noaa", "usdm", "usgs")
    assert resolved.reason


def test_publish_snapshot_uploads_data_then_manifest_then_pointer(tmp_path):
    output = tmp_path / "warehouse"
    _write(output / "gold_merged.csv", b"time,grid\n")
    _write(output / "gold_merged.parquet", b"parquet")
    (output / "gold_merged.manifest.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-12-02T04:15:08+00:00",
                "rows": 4,
                "weeks": {"count": 2, "start": "2022-01-04", "end": "2022-01-11"},
            }
        ),
        encoding="utf-8",
    )
    store = _FakeStore()

    report = publish.publish_snapshot(output, store, log=lambda *_: None)

    keys = [call["key"] for call in store.calls]
    prefix = "snapshots/gold_merged/build=20261202T041508Z"
    assert keys[:2] == [f"{prefix}/gold_merged.csv", f"{prefix}/gold_merged.parquet"]
    assert keys[2] == f"{prefix}/gold_merged.manifest.json"
    assert keys[-1] == "snapshots/gold_merged/current.json"
    assert report["pointer"] == "snapshots/gold_merged/current.json"
    assert report["build"] == "20261202T041508Z"


def test_run_warehouse_waits_without_a_complete_cache(tmp_path):
    report = warehouse.run_warehouse(
        cache_root=tmp_path / "empty",
        output_dir=tmp_path / "warehouse",
        log=lambda *_: None,
    )

    assert report["status"] == "WAITING"
    assert set(report["missing"]) == {"nldas", "noaa", "usdm", "usgs"}


def _ready_resolution(tmp_path):
    return cache.CacheResolution(
        GoldRoots(
            nldas=tmp_path / "nldas",
            noaa=tmp_path / "noaa",
            usdm=tmp_path / "usdm",
            usgs=tmp_path / "usgs",
        )
    )


def test_run_warehouse_skips_already_published_inputs(tmp_path, monkeypatch):
    output = tmp_path / "warehouse"
    output.mkdir()
    (output / warehouse.STATE_NAME).write_text(
        json.dumps({"fingerprint": "fp", "published": {"prefix": "ok"}}), encoding="utf-8"
    )
    monkeypatch.setattr(
        warehouse.cache, "resolve_cache_roots", lambda *a, **k: _ready_resolution(tmp_path)
    )
    monkeypatch.setattr(warehouse, "_fingerprint", lambda roots: "fp")
    monkeypatch.setattr(warehouse, "_complete", lambda path: True)
    monkeypatch.setattr(
        warehouse.pipeline, "build", lambda *a, **k: pytest.fail("build must not run")
    )

    report = warehouse.run_warehouse(
        cache_root=tmp_path / "cache", output_dir=output, log=lambda *_: None
    )

    assert report["status"] == "SKIPPED"


def test_run_warehouse_builds_and_publishes_when_ready(tmp_path, monkeypatch):
    output = tmp_path / "warehouse"
    resolution = _ready_resolution(tmp_path)
    built = {}

    monkeypatch.setattr(warehouse.cache, "resolve_cache_roots", lambda *a, **k: resolution)
    monkeypatch.setattr(warehouse, "_fingerprint", lambda roots: "fp2")
    monkeypatch.setattr(warehouse, "_complete", lambda path: False)
    monkeypatch.setattr(
        warehouse.pipeline,
        "build",
        lambda *a, **k: built.update(roots=a[0])
        or {"status": "complete", "rows": 12, "outputs": {}},
    )
    monkeypatch.setattr(
        warehouse, "publish_snapshot", lambda out, store, log=print: {"prefix": "snap"}
    )

    report = warehouse.run_warehouse(
        cache_root=tmp_path / "cache",
        output_dir=output,
        store=object(),
        log=lambda *_: None,
    )

    assert report["status"] == "complete"
    assert report["rows"] == 12
    assert report["published"] == {"prefix": "snap"}
    assert built["roots"] is resolution.roots
    state = json.loads((output / warehouse.STATE_NAME).read_text(encoding="utf-8"))
    assert state["fingerprint"] == "fp2"
    assert state["published"] == {"prefix": "snap"}
