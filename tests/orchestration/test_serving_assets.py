"""Dagster serving assets: dependency wiring, cache input resolution and idempotent skip.

No Dagster server is needed; these exercise the asset graph and the pure helpers the assets call.
Skipped when the optional Dagster extra is not installed (``requirements-dagster.txt``).
"""

from __future__ import annotations

import json

import pytest

pytest.importorskip("dagster")

from climate_platform.orchestration import serving  # noqa: E402
from climate_platform.serving import inputs as serving_inputs  # noqa: E402


def _write(path, payload=b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return path


def _complete_manifest(directory, **extra):
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "manifest.json").write_text(
        json.dumps({"status": "complete", **extra}), encoding="utf-8"
    )
    return directory


def test_feed_assets_depend_on_medallion_and_prereqs():
    from dagster import AssetKey

    from climate_platform.orchestration.definitions import defs

    graph = defs.get_repository_def().asset_graph
    for source in serving.SERVING_SOURCES:
        parents = {
            key.to_user_string()
            for key in graph.get(AssetKey(f"serving_feeds_{source}")).parent_keys
        }
        assert {
            f"{source}_silver",
            f"{source}_gold",
            serving.CATALOG_KEY,
            serving.GRID_KEY,
        } <= parents


def test_serving_job_excludes_medallion_but_backfill_includes_it():
    from climate_platform.orchestration.definitions import defs

    repo = defs.get_repository_def()

    def selected(name):
        return {key.to_user_string() for key in repo.get_job(name).asset_layer.selected_asset_keys}

    scheduled = selected("serving_publish_all")
    assert serving.CATALOG_KEY in scheduled
    assert "serving_feeds_usgs" in scheduled
    assert not any(key.endswith(("_silver", "_gold")) for key in scheduled)

    backfill = selected("serving_backfill_all")
    assert {"usgs_gold", "usgs_silver", "serving_feeds_usgs"} <= backfill


def test_resolve_noaa_inputs(tmp_path):
    cache = tmp_path / "cache"
    daily = _write(cache / "noaa" / "silver" / "climate_daily.parquet")
    weekly = _write(cache / "noaa" / "gold" / "climate_weekly.parquet")

    resolved = serving_inputs.resolve("noaa", cache)

    assert resolved.ready
    assert set(resolved.fingerprint_paths) == {daily, weekly}
    assert resolved.refresh_kwargs == {
        "silver_root": cache / "noaa" / "silver",
        "gold_root": cache / "noaa" / "gold",
    }


def test_resolve_nldas_inputs(tmp_path):
    cache = tmp_path / "cache"
    _write(
        cache
        / "nldas"
        / "silver"
        / "hourly"
        / "product=fora"
        / "date=2022-01-01"
        / "hour=00"
        / "data.parquet"
    )

    resolved = serving_inputs.resolve("nldas", cache)

    assert resolved.ready
    assert resolved.refresh_kwargs == {"silver_root": cache / "nldas" / "silver"}


def test_resolve_usdm_inputs(tmp_path):
    cache = tmp_path / "cache"
    grid = _write(cache / "usdm" / "source" / "gold" / "data" / "usdmfinal.csv", b"grid\n")

    resolved = serving_inputs.resolve("usdm", cache)

    assert resolved.ready
    assert resolved.fingerprint_paths == (grid,)
    assert resolved.refresh_kwargs == {"usdmfinal": grid}


def test_resolve_usdm_inputs_prefers_built_gold_products(tmp_path):
    cache = tmp_path / "cache"
    _write(cache / "usdm" / "source" / "gold" / "data" / "usdmfinal.csv", b"grid\n")
    product = _write(
        cache
        / "usdm"
        / "products"
        / "gold"
        / "source=usdm"
        / "week_date=2022-05-03"
        / "build=abc"
        / "out.csv",
        b"time,grid,lon,lat,drought\n",
    )
    products_root = product.parents[2]

    resolved = serving_inputs.resolve("usdm", cache)

    assert resolved.ready
    assert resolved.fingerprint_paths == (products_root,)
    assert resolved.refresh_kwargs == {"usdmfinal": products_root}


def test_resolve_usgs_inputs_picks_latest_completed_runs(tmp_path):
    cache = tmp_path / "cache"
    silver_root = cache / "usgs" / "silver"
    gold_root = cache / "usgs" / "gold"
    silver_run = _complete_manifest(
        silver_root / "medallion" / "silver" / "run1", completed_at="2026-01-01T00:00:00"
    )
    weekly_run = _complete_manifest(
        silver_root / "medallion" / "weekly" / "run1",
        completed_at="2026-01-02T00:00:00",
        silver_run=str(silver_run.resolve()),
    )
    gold_run = _complete_manifest(
        gold_root / "medallion" / "gold" / "run1",
        completed_at="2026-01-03T00:00:00",
        weekly_run=str(weekly_run.resolve()),
    )

    resolved = serving_inputs.resolve("usgs", cache)

    assert resolved.ready
    assert resolved.fingerprint_paths == (gold_run, silver_run, weekly_run)
    assert resolved.refresh_kwargs == {
        "gold_run": gold_run,
        "silver_run": silver_run,
        "weekly_run": weekly_run,
    }


def test_resolve_reports_missing_inputs(tmp_path):
    resolved = serving_inputs.resolve("usgs", tmp_path / "empty")

    assert resolved.ready is False
    assert resolved.reason


def test_refresh_feed_passes_resolved_inputs(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    daily = _write(cache / "noaa" / "silver" / "climate_daily.parquet")
    weekly = _write(cache / "noaa" / "gold" / "climate_weekly.parquet")
    captured = {}

    def fake_maybe_refresh(source, **kwargs):
        captured.update(source=source, kwargs=kwargs)
        return {"source": source, "skipped": False, "feeds": []}

    monkeypatch.setattr(serving.trigger, "maybe_refresh", fake_maybe_refresh)

    serving.refresh_feed(
        "noaa", cache_root=cache, serving_dir=tmp_path / "serving", log=lambda *_: None
    )

    assert captured["source"] == "noaa"
    assert captured["kwargs"]["silver_root"] == cache / "noaa" / "silver"
    assert captured["kwargs"]["gold_root"] == cache / "noaa" / "gold"
    assert set(captured["kwargs"]["fingerprint_paths"]) == {daily, weekly}


def test_refresh_feed_is_idempotent_for_unchanged_inputs(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    _write(cache / "noaa" / "silver" / "climate_daily.parquet")
    calls = []

    monkeypatch.setattr(
        serving.trigger.refresh,
        "refresh_source",
        lambda *args, **kwargs: calls.append(kwargs) or {"feeds": ["noaa_tele"]},
    )

    first = serving.refresh_feed(
        "noaa", cache_root=cache, serving_dir=tmp_path / "serving", log=lambda *_: None
    )
    second = serving.refresh_feed(
        "noaa", cache_root=cache, serving_dir=tmp_path / "serving", log=lambda *_: None
    )

    assert first["skipped"] is False
    assert second["skipped"] is True
    assert len(calls) == 1


def test_refresh_feed_skips_when_no_cache_inputs(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(
        serving.trigger, "maybe_refresh", lambda *a, **k: calls.append(k) or {"skipped": False}
    )

    report = serving.refresh_feed(
        "usgs", cache_root=tmp_path / "empty", serving_dir=tmp_path / "serving", log=lambda *_: None
    )

    assert report["skipped"] is True
    assert calls == []
