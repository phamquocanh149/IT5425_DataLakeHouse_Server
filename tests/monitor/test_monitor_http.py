import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from climate_platform.config import settings
from climate_platform.modules.monitor import alerts
from climate_platform.modules.monitor.controller import monitor_router


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    app = FastAPI()
    app.include_router(monitor_router())
    yield TestClient(app, headers={"X-API-Key": "test-only-admin"})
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
