"""Tests for checkpoint-only ML reconciler, CLI entrypoint, versioned serving, and Monitor API."""

from __future__ import annotations

import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from climate_platform.config import settings
from climate_platform.ml import cli as ml_cli
from climate_platform.ml import pipeline as ml_pipeline
from climate_platform.ml import predict, spec
from climate_platform.modules.monitor.controller import monitor_router
from tests.ml.conftest import (
    write_synthetic_checkpoint,
    write_synthetic_grid_reference,
    write_synthetic_warehouse,
)


def test_run_forecast_waiting_when_warehouse_or_checkpoint_missing(tmp_path):
    predict.clear_model_cache()
    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    missing_dir = tmp_path / "missing_models"

    waiting_ckpt = ml_pipeline.run_forecast(
        warehouse_path=wh,
        model_path=missing_dir,
        serving_dir=tmp_path / "serving",
        log=lambda *_: None,
    )
    assert waiting_ckpt["status"] == "WAITING"

    ckpt = write_synthetic_checkpoint(tmp_path / spec.CHECKPOINT_FILENAME, num_weeks=16)
    waiting_wh = ml_pipeline.run_forecast(
        warehouse_path=tmp_path / "missing_wh",
        model_path=ckpt,
        serving_dir=tmp_path / "serving",
        log=lambda *_: None,
    )
    assert waiting_wh["status"] == "WAITING"


def test_forecast_serving_and_monitor_http_api(tmp_path, monkeypatch):
    predict.clear_model_cache()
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

    # Run batch t+1 forecast from an existing pre-trained checkpoint into versioned serving tree.
    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    model_dir = tmp_path / "models" / "drought_rf"
    write_synthetic_checkpoint(model_dir / spec.CHECKPOINT_FILENAME, num_weeks=16)
    grid_ref = write_synthetic_grid_reference(tmp_path / "grid" / "reference.parquet")
    serving_dir = settings.serving_path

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
    assert body["fc"][0]["modelId"] == "model_checkpoint"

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
    assert model_payload["model"]["checkpoint_file"] == spec.CHECKPOINT_FILENAME
    assert model_payload["model"]["inference_sources"] == ["nldas", "usgs", "noaa"]
    assert set(model_payload["model"]["feature_importance_by_source"]) == {
        "nldas",
        "usgs",
        "noaa",
        "spatial_temporal",
    }


def test_cli_predict_end_to_end_with_checkpoint(tmp_path, capsys):
    predict.clear_model_cache()
    wh = write_synthetic_warehouse(tmp_path / "wh" / "gold_merged.parquet", num_weeks=16)
    ckpt = write_synthetic_checkpoint(tmp_path / "models" / spec.CHECKPOINT_FILENAME, num_weeks=16)
    serving_dir = tmp_path / "serving"

    rc_predict = ml_cli.predict_main(
        [
            "--warehouse",
            str(wh),
            "--checkpoint",
            str(ckpt),
            "--serving-dir",
            str(serving_dir),
        ]
    )
    assert rc_predict == 0
    predict_out = json.loads(capsys.readouterr().out)
    assert predict_out["status"] == "complete"
    assert predict_out["cells"] == 6


def test_dagster_ml_forecast_asset_has_no_training_dependency():
    pytest.importorskip("dagster")
    from dagster import AssetKey

    from climate_platform.orchestration.definitions import defs
    from climate_platform.orchestration.ml import DROUGHT_FORECAST_KEY
    from climate_platform.orchestration.serving import GRID_KEY
    from climate_platform.orchestration.warehouse import WAREHOUSE_KEY

    repo = defs.get_repository_def()
    graph = repo.asset_graph

    forecast_parents = {
        key.to_user_string() for key in graph.get(AssetKey(DROUGHT_FORECAST_KEY)).parent_keys
    }
    assert forecast_parents == {WAREHOUSE_KEY, GRID_KEY}

    selected = {
        key.to_user_string()
        for key in repo.get_job("ml_drought_forecast").asset_layer.selected_asset_keys
    }
    assert selected == {DROUGHT_FORECAST_KEY}
    assert not repo.has_job("ml_drought_train")
    assert not repo.has_job("ml_drought_all")
