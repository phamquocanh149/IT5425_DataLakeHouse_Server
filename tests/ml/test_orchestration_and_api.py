"""Tests for ML reconciler pipelines, CLI entrypoints, versioned serving, and Monitor API."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from climate_platform.config import settings
from climate_platform.ml import cli as ml_cli
from climate_platform.ml import pipeline as ml_pipeline
from climate_platform.modules.monitor.controller import monitor_router
from tests.ml.conftest import write_synthetic_grid_reference, write_synthetic_warehouse


class _FakePublishStore:
    def __init__(self):
        self.keys: list[str] = []

    def publish(self, path, key, *, content_type="application/octet-stream"):
        data = Path(path).read_bytes()
        self.keys.append(key)
        return {
            "key": key,
            "sha256": hashlib.sha256(data).hexdigest(),
            "size_bytes": len(data),
            "uploaded": True,
        }


def test_run_train_waiting_complete_and_skipped(tmp_path):
    model_dir = tmp_path / "models" / "drought_rf"
    empty_wh = tmp_path / "empty_warehouse"

    waiting = ml_pipeline.run_train(
        warehouse_path=empty_wh, model_dir=model_dir, log=lambda *_: None
    )
    assert waiting["status"] == "WAITING"

    short_wh = write_synthetic_warehouse(tmp_path / "short" / "gold_merged.parquet", num_weeks=6)
    waiting_short = ml_pipeline.run_train(
        warehouse_path=short_wh, model_dir=model_dir, min_train_weeks=12, log=lambda *_: None
    )
    assert waiting_short["status"] == "WAITING"
    assert "Not enough labeled weeks" in waiting_short["reason"]

    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    store = _FakePublishStore()
    first = ml_pipeline.run_train(
        warehouse_path=wh,
        model_dir=model_dir,
        store=store,
        params={"n_estimators": 15, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )
    assert first["status"] == "complete"
    assert first["published"]["pointer"] == "models/drought_rf/current.json"
    assert len(store.keys) == 4

    second = ml_pipeline.run_train(
        warehouse_path=wh,
        model_dir=model_dir,
        store=store,
        params={"n_estimators": 15, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )
    assert second["status"] == "SKIPPED"
    assert len(store.keys) == 4


def test_forecast_serving_and_monitor_http_api(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    monkeypatch.setattr(settings, "MONITOR_AUTH_REQUIRED", False)
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)

    app = FastAPI()
    app.include_router(monitor_router())
    client = TestClient(app)

    # Before forecast is built, endpoints degrade cleanly with backward-compatible payloads.
    pre_outlook = client.get("/api/regions/ENC/outlook")
    assert pre_outlook.status_code == 200
    assert pre_outlook.json()["fc"] == []
    assert pre_outlook.json()["method"] == "serving-cells"

    pre_fc = client.get("/api/forecast/drought")
    assert pre_fc.status_code == 200
    assert pre_fc.json()["available"] is False

    pre_model = client.get("/api/forecast/drought/model")
    assert pre_model.status_code == 200
    assert pre_model.json()["available"] is False

    # Train and publish batch t+1 forecast into versioned serving tree.
    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    model_dir = tmp_path / "models" / "drought_rf"
    grid_ref = write_synthetic_grid_reference(tmp_path / "grid" / "reference.parquet")
    serving_dir = settings.serving_path

    train_report = ml_pipeline.run_train(
        warehouse_path=wh,
        model_dir=model_dir,
        params={"n_estimators": 20, "max_depth": 6, "min_samples_leaf": 1, "n_jobs": 1},
        log=lambda *_: None,
    )
    assert train_report["status"] == "complete"

    fc_report = ml_pipeline.run_forecast(
        warehouse_path=wh,
        model_path=model_dir,
        serving_dir=serving_dir,
        grid_reference_path=grid_ref,
        log=lambda *_: None,
    )
    assert fc_report["status"] == "complete"
    assert fc_report["cells"] == 6
    assert (serving_dir / "current" / "forecast" / "drought" / "manifest.json").is_file()

    # Unchanged inputs skip cleanly.
    fc_skip = ml_pipeline.run_forecast(
        warehouse_path=wh,
        model_path=model_dir,
        serving_dir=serving_dir,
        grid_reference_path=grid_ref,
        log=lambda *_: None,
    )
    assert fc_skip["status"] == "SKIPPED"

    # Outlook now includes the RF t+1 forecast in `fc`.
    post_outlook = client.get("/api/regions/ENC/outlook")
    assert post_outlook.status_code == 200
    body = post_outlook.json()
    assert body["method"] == "serving-cells+rf-t1"
    assert len(body["fc"]) == 1
    assert body["fc"][0]["horizonWeeks"] == 1
    assert body["fc"][0]["modelId"] == train_report["model_id"]

    # Dedicated forecast endpoints return full camelCase cell, region, and model payloads.
    cells_resp = client.get("/api/forecast/drought", params={"region": "ENC"})
    assert cells_resp.status_code == 200
    cells_payload = cells_resp.json()
    assert cells_payload["available"] is True
    assert cells_payload["count"] == 2
    first_cell = cells_payload["cells"][0]
    assert set(first_cell["probabilities"]) == {"0", "D0", "D1", "D2", "D3", "D4"}
    assert first_cell["region"] == "ENC"

    state_resp = client.get("/api/forecast/drought", params={"state": "iowa"})
    assert state_resp.status_code == 200
    assert state_resp.json()["count"] == 2

    regions_resp = client.get("/api/forecast/drought/regions")
    assert regions_resp.status_code == 200
    assert regions_resp.json()["available"] is True
    assert {r["regionId"] for r in regions_resp.json()["regions"]} == {"ENC", "NE", "NW", "SE", "W"}

    model_resp = client.get("/api/forecast/drought/model")
    assert model_resp.status_code == 200
    model_payload = model_resp.json()
    assert model_payload["available"] is True
    assert model_payload["model"]["required_sources"] == ["nldas", "usgs", "noaa", "usdm"]
    assert set(model_payload["model"]["feature_importance_by_source"]) == {
        "nldas",
        "usgs",
        "noaa",
        "spatial_temporal",
    }


def test_cli_train_and_predict_end_to_end(tmp_path, capsys):
    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    model_dir = tmp_path / "models" / "drought_rf"
    serving_dir = tmp_path / "serving"

    rc_train = ml_cli.train_main(
        [
            "--warehouse",
            str(wh),
            "--output-dir",
            str(model_dir),
            "--n-estimators",
            "15",
            "--max-depth",
            "6",
            "--min-samples-leaf",
            "1",
        ]
    )
    assert rc_train == 0
    train_out = json.loads(capsys.readouterr().out)
    assert train_out["status"] == "complete"

    rc_predict = ml_cli.predict_main(
        [
            "--warehouse",
            str(wh),
            "--model-dir",
            str(model_dir),
            "--serving-dir",
            str(serving_dir),
        ]
    )
    assert rc_predict == 0
    predict_out = json.loads(capsys.readouterr().out)
    assert predict_out["status"] == "complete"
    assert predict_out["cells"] == 6


def test_dagster_ml_assets_and_schedule_wired():
    pytest.importorskip("dagster")
    from dagster import AssetKey

    from climate_platform.orchestration.definitions import defs
    from climate_platform.orchestration.ml import DROUGHT_FORECAST_KEY, DROUGHT_MODEL_KEY
    from climate_platform.orchestration.serving import GRID_KEY
    from climate_platform.orchestration.warehouse import WAREHOUSE_KEY

    repo = defs.get_repository_def()
    graph = repo.asset_graph

    model_parents = {
        key.to_user_string() for key in graph.get(AssetKey(DROUGHT_MODEL_KEY)).parent_keys
    }
    assert model_parents == {WAREHOUSE_KEY}

    forecast_parents = {
        key.to_user_string() for key in graph.get(AssetKey(DROUGHT_FORECAST_KEY)).parent_keys
    }
    assert forecast_parents == {DROUGHT_MODEL_KEY, WAREHOUSE_KEY, GRID_KEY}

    selected = {
        key.to_user_string()
        for key in repo.get_job("ml_drought_all").asset_layer.selected_asset_keys
    }
    assert selected == {DROUGHT_MODEL_KEY, DROUGHT_FORECAST_KEY}
