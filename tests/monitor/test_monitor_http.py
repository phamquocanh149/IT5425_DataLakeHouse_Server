import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pathlib import Path

from climate_platform.config import settings
from climate_platform.modules.monitor import alerts, inject
from climate_platform.modules.monitor.controller import monitor_router


def _has_parquet() -> bool:
    try:
        import pandas  # noqa: F401
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


_REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    inject.clear_cache()
    app = FastAPI()
    app.include_router(monitor_router())
    yield TestClient(app, headers={"X-API-Key": "test-only-admin"})
    inject.clear_cache()
    alerts._INITIALIZED.clear()


def test_monitor_requires_authentication(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    app = FastAPI()
    app.include_router(monitor_router())
    response = TestClient(app).get("/api/catalog")
    alerts._INITIALIZED.clear()
    assert response.status_code == 401


def test_catalog_endpoint_matches_dashboard_shape(client):
    response = client.get("/api/catalog")
    assert response.status_code == 200
    catalog = response.json()
    assert {dataset["id"] for dataset in catalog["datasets"]} >= {"usdm", "nldas"}
    assert all(dataset["feeds"] for dataset in catalog["datasets"])


def test_batches_endpoint_accepts_missing_feed_id(client, monkeypatch):
    from climate_platform.modules.monitor import service

    monkeypatch.setattr(service, "batches", lambda *args, **kwargs: [])
    assert client.get("/api/batches").status_code == 200


def test_app_installs_monitor_cors():
    from starlette.middleware.cors import CORSMiddleware

    from climate_platform.app import app

    assert any(middleware.cls is CORSMiddleware for middleware in app.user_middleware)


def test_alert_endpoints_use_contract_fields_and_note(client):
    created = client.post(
        "/api/alerts",
        json={
            "ruleId": "LATE_BATCH",
            "feedId": "nldas_hourly",
            "severity": "warning",
            "message": "late",
            "slot": 1651510800000,
        },
    )
    assert created.status_code == 200
    alert = created.json()
    assert alert["type"] == "LATE_BATCH"
    assert alert["runbookId"] == "LATE_BATCH"
    assert alert["feedId"] == "nldas_hourly"
    assert alert["status"] == "open"

    acked = client.post(f"/api/alerts/{alert['id']}/ack")
    assert acked.status_code == 200
    assert acked.json()["status"] == "ack"

    resolved = client.post(f"/api/alerts/{alert['id']}/resolve", json={"note": "đã kiểm tra"})
    assert resolved.status_code == 200
    assert resolved.json()["status"] == "resolved"
    assert resolved.json()["note"] == "đã kiểm tra"


def test_ack_unknown_alert_is_404(client):
    assert client.post("/api/alerts/missing/ack").status_code == 404


def test_alerts_endpoint_filters_by_data_window(client):
    day = 86400 * 1000
    base = 1651510800000
    for index in range(3):
        created = client.post(
            "/api/alerts",
            json={
                "ruleId": "OUTLIER",
                "feedId": "nldas_hourly",
                "severity": "warning",
                "message": f"m{index}",
                "slot": base + index * day,
            },
        )
        assert created.status_code == 200

    windowed = client.get(f"/api/alerts?from={base + day}&to={base + 2 * day}")
    assert windowed.status_code == 200
    assert {row["slot"] for row in windowed.json()} == {base + day, base + 2 * day}

    page = client.get(f"/api/alerts?from={base}&to={base + 2 * day}&limit=1&offset=1")
    assert page.status_code == 200
    assert len(page.json()) == 1


def test_alerts_endpoint_hides_not_yet_arrived_with_at(client):
    day = 86400 * 1000
    base = 1651510800000
    for index in range(3):
        created = client.post(
            "/api/alerts",
            json={
                "ruleId": "OUTLIER",
                "feedId": "nldas_hourly",
                "severity": "warning",
                "message": f"m{index}",
                "slot": base + index * day,
            },
        )
        assert created.status_code == 200

    # As-of the middle slot: only the alerts that had arrived by then are returned.
    arrived = client.get(f"/api/alerts?at={base + day}")
    assert arrived.status_code == 200
    assert {row["slot"] for row in arrived.json()} == {base, base + day}

    # As-of before the first slot: nothing has flowed in yet.
    assert client.get(f"/api/alerts?at={base - day}").json() == []


def test_outliers_endpoint_returns_dto_and_requires_auth(tmp_path, monkeypatch):
    from climate_platform.modules.monitor import service

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    app = FastAPI()
    app.include_router(monitor_router())
    sample = [
        {
            "feedId": "nldas_hourly",
            "featureId": "tsoil",
            "slot": 1780282800000,
            "z": 6.2,
            "mean": 305.8,
            "mu": 297.1,
            "sd": 1.4,
            "severity": "warning",
            "hotCells": [
                {
                    "id": "c41",
                    "lon": -116.6,
                    "lat": 44.6,
                    "region": "NW",
                    "state": "Washington",
                    "v": 305.8,
                }
            ],
            "where": {
                "region": "NW",
                "cells": ["c41"],
                "states": ["Washington"],
                "lon": -116.6,
                "lat": 44.6,
                "vMax": 305.8,
                "vMin": 305.8,
            },
        }
    ]
    monkeypatch.setattr(service, "outliers", lambda *args, **kwargs: sample)

    assert TestClient(app).get("/api/outliers").status_code == 401
    response = TestClient(app, headers={"X-API-Key": "test-only-admin"}).get(
        "/api/outliers?feedId=nldas_hourly&threshold=4.0"
    )
    alerts._INITIALIZED.clear()
    assert response.status_code == 200
    assert response.json() == sample


@pytest.mark.skipif(not _has_parquet(), reason="pandas/pyarrow required for Parquet serving E2E")
def test_serving_to_monitor_http_outlier_end_to_end(tmp_path, monkeypatch):
    import pandas as pd

    from climate_platform.modules.monitor import rules
    from climate_platform.serving.feeds import build_feed_tables

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()

    grid = pd.DataFrame(
        [
            {
                "cell_id": "C6",
                "lon": -122.25,
                "lat": 48.75,
                "region": "NW",
                "dir": "W",
                "state": "Washington",
            },
            {
                "cell_id": "D8",
                "lon": -121.25,
                "lat": 45.75,
                "region": "NW",
                "dir": "W",
                "state": "Oregon",
            },
        ]
    )
    rows = []
    base_slot = 1680000000000
    for idx in range(6):
        slot = base_slot + idx * 3_600_000
        val = 315.0 if idx == 5 else 290.0 + (idx % 2) * 0.5
        for cell_id in ("C6", "D8"):
            rows.append(
                {
                    "slot": slot,
                    "feature_id": "tsoil",
                    "cell_id": cell_id,
                    "value": val,
                }
            )
    serving_dir = tmp_path / "data_lake" / "serving"
    build_feed_tables("nldas_hourly", pd.DataFrame(rows), grid, serving_dir)
    rules.scan(root=serving_dir, feeds=["nldas_hourly"])

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    batches = http.get("/api/batches?feedId=nldas_hourly").json()
    last_batch = batches[-1]
    outlier_flags = [f for f in last_batch["flags"] if f["type"] == "OUTLIER"]
    assert outlier_flags
    assert outlier_flags[0]["where"]["region"] == "NW"
    assert last_batch["features"]["tsoil"]["hotCells"]

    outliers = http.get("/api/outliers?feedId=nldas_hourly").json()
    assert len(outliers) == 1
    assert outliers[0]["featureId"] == "tsoil"
    assert outliers[0]["where"]["states"] == ["Oregon", "Washington"]

    alert_list = http.get("/api/alerts").json()
    outlier_alerts = [a for a in alert_list if a["type"] == "OUTLIER"]
    assert outlier_alerts
    assert outlier_alerts[0]["where"]["region"] == "NW"
    alerts._INITIALIZED.clear()


def test_incidents_lists_targets_and_injects_synthetic_outlier(client):
    listed = client.get("/api/incidents")
    assert listed.status_code == 200
    body = listed.json()
    feed_ids = {feed["feedId"] for feed in body["feeds"]}
    assert "nldas_hourly" in feed_ids
    assert {item["id"] for item in body["types"]} >= {"OUTLIER", "UNIT_SHIFT"}
    assert body["active"] == [] and body["activeList"] == []

    injected = client.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "soilm", "type": "OUTLIER"},
    )
    assert injected.status_code == 200
    result = injected.json()
    assert len(result["active"]) == 1
    assert result["active"][0]["feedId"] == "nldas_hourly"
    assert result["active"][0]["type"] == "OUTLIER"
    assert result["alerts"] >= 1
    assert result["batch"]["features"]["soilm"]["z"] > 4

    batches = client.get("/api/batches?feedId=nldas_hourly").json()
    assert batches and batches[-1]["source"] == "synthetic"
    assert any(flag["type"] == "OUTLIER" for flag in batches[-1]["flags"])

    outliers = client.get("/api/outliers?feedId=nldas_hourly").json()
    assert any(item["featureId"] == "soilm" for item in outliers)

    alert_list = client.get("/api/alerts").json()
    assert any(a["type"] == "OUTLIER" and a["featureId"] == "soilm" for a in alert_list)
    # Injected alerts stay in memory; the live SQLite ledger is never created.
    assert not alerts.db_path().exists()

    cleared = client.post("/api/incidents/clear", json={})
    assert cleared.status_code == 200
    assert cleared.json()["activeList"] == []
    assert client.get("/api/incidents").json()["active"] == []


def test_incidents_inject_rejects_invalid_targets(client):
    unknown_feed = client.post(
        "/api/incidents/inject", json={"feedId": "NOPE", "featureId": "soilm", "type": "OUTLIER"}
    )
    assert unknown_feed.status_code == 400
    unknown_type = client.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "soilm", "type": "NOPE"},
    )
    assert unknown_type.status_code == 400
    unknown_feature = client.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "nope", "type": "OUTLIER"},
    )
    assert unknown_feature.status_code == 400
    # FLATLINE only makes sense for features declared flat=true (soilm is flat, apcp is not).
    non_flat = client.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "apcp", "type": "FLATLINE"},
    )
    assert non_flat.status_code == 400
    mistyped = client.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "soilm", "type": 5},
    )
    assert mistyped.status_code == 400
    assert client.get("/api/incidents").json()["activeList"] == []


@pytest.mark.skipif(not _has_parquet(), reason="pandas/pyarrow required for Parquet serving E2E")
def test_incidents_inject_merges_with_live_serving(tmp_path, monkeypatch):
    import pandas as pd

    from climate_platform.modules.monitor import rules
    from climate_platform.serving.feeds import build_feed_tables

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    inject.clear_cache()

    grid = pd.DataFrame(
        [
            {
                "cell_id": "C6",
                "lon": -122.25,
                "lat": 48.75,
                "region": "NW",
                "dir": "W",
                "state": "Washington",
            }
        ]
    )
    rows = []
    base_slot = 1780000000000
    for idx in range(6):
        rows.append(
            {
                "slot": base_slot + idx * 3_600_000,
                "feature_id": "tsoil",
                "cell_id": "C6",
                "value": 290.0 + (idx % 2) * 0.5,
            }
        )
    serving_dir = tmp_path / "data_lake" / "serving"
    build_feed_tables("nldas_hourly", pd.DataFrame(rows), grid, serving_dir)
    rules.scan(root=serving_dir, feeds=["nldas_hourly"])

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    before = http.get("/api/batches?feedId=nldas_hourly").json()
    assert len(before) == 6
    assert all(batch["source"] == "live" for batch in before)

    injected = http.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "soilm", "type": "OUTLIER"},
    )
    assert injected.status_code == 200
    assert injected.json()["alerts"] >= 1

    merged = http.get("/api/batches?feedId=nldas_hourly").json()
    sources = {batch["source"] for batch in merged}
    assert {"live", "synthetic"} <= sources
    assert merged[-1]["feedId"] == "nldas_hourly"

    outlier_features = {
        item["featureId"] for item in http.get("/api/outliers?feedId=nldas_hourly").json()
    }
    assert "soilm" in outlier_features

    merged_alerts = http.get("/api/alerts").json()
    assert any(
        a["type"] == "OUTLIER" and a["featureId"] == "soilm" and a.get("source") == "synthetic"
        for a in merged_alerts
    )

    inject.clear_cache()
    alerts._INITIALIZED.clear()


@pytest.mark.skipif(not _has_parquet(), reason="pandas/pyarrow required for Parquet serving E2E")
def test_incidents_explicit_slot_overrides_live_batch(tmp_path, monkeypatch):
    import pandas as pd

    from climate_platform.modules.monitor import rules
    from climate_platform.serving.feeds import build_feed_tables

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    inject.clear_cache()

    grid = pd.DataFrame(
        [
            {
                "cell_id": "C6",
                "lon": -122.25,
                "lat": 48.75,
                "region": "NW",
                "dir": "W",
                "state": "Washington",
            }
        ]
    )
    base_slot = 1780000000000
    rows = [
        {
            "slot": base_slot + idx * 3_600_000,
            "feature_id": "tsoil",
            "cell_id": "C6",
            "value": 290.0 + (idx % 2) * 0.5,
        }
        for idx in range(6)
    ]
    serving_dir = tmp_path / "data_lake" / "serving"
    build_feed_tables("nldas_hourly", pd.DataFrame(rows), grid, serving_dir)
    rules.scan(root=serving_dir, feeds=["nldas_hourly"])

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    target = base_slot + 2 * 3_600_000
    injected = http.post(
        "/api/incidents/inject",
        json={"feedId": "nldas_hourly", "featureId": "soilm", "type": "OUTLIER", "slot": target},
    )
    assert injected.status_code == 200
    assert injected.json()["active"][0]["slot"] == target

    merged = http.get(f"/api/batches?feedId=nldas_hourly&from={target}&to={target}").json()
    assert len(merged) == 1
    batch = merged[0]
    # The dashboard injects on the "next" slot, which usually already has a real batch;
    # the synthetic fault must replace that live row so the arrival shows the fault.
    assert batch["source"] == "synthetic"
    assert batch["slot"] == target
    assert any(flag["type"] == "OUTLIER" for flag in batch["flags"])

    inject.clear_cache()
    alerts._INITIALIZED.clear()


def test_incidents_inject_rejects_bad_slot(client):
    for bad in [True, 1.5, "123", 0, -5]:
        resp = client.post(
            "/api/incidents/inject",
            json={"feedId": "nldas_hourly", "featureId": "soilm", "type": "OUTLIER", "slot": bad},
        )
        assert resp.status_code == 400
    assert client.get("/api/incidents").json()["activeList"] == []


def test_serve_monitor_ui_auto_binds_default_api():
    import importlib.util

    script_path = _REPO_ROOT / "scripts" / "ops" / "serve_monitor_ui.py"
    spec = importlib.util.spec_from_file_location("serve_monitor_ui", script_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sample_html = (
        "<html><body>"
        '<script src="js/config.js"></script>'
        '<script src="js/api.js?v=4"></script>'
        '<script src="js/app.js?v=4"></script>'
        "</body></html>"
    )
    injected = mod.inject_html(sample_html, "http://127.0.0.1:8000")
    assert 'window.__CLIMATE_DEFAULT_API = "http://127.0.0.1:8000"' in injected
    assert injected.index("window.__CLIMATE_DEFAULT_API") < injected.index(
        '<script src="js/config.js"></script>'
    )
