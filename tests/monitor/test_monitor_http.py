from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from climate_platform.config import settings
from climate_platform.modules.monitor import alerts, demo
from climate_platform.modules.monitor.controller import monitor_router


def _has_parquet() -> bool:
    try:
        import pandas  # noqa: F401
        import pyarrow  # noqa: F401
    except ImportError:
        return False
    return True


_REPO_ROOT = Path(__file__).resolve().parents[2]
_TEST_DATA_ISOLATED = _REPO_ROOT / "test-data" / "artifacts" / "isolated"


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


def test_demo_fallback_rejects_invalid_or_missing_scenario(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "MONITOR_DEMO_DIR", str(tmp_path / "demo_root"))
    demo.clear_cache()

    monkeypatch.setattr(settings, "MONITOR_DEMO_FALLBACK", "bad.name")
    assert demo.fallback_context() is None

    monkeypatch.setattr(settings, "MONITOR_DEMO_FALLBACK", "UNKNOWN")
    assert demo.fallback_context() is None
    demo.clear_cache()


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


@pytest.mark.skipif(
    not (_has_parquet() and (_TEST_DATA_ISOLATED / "OUTLIER" / "incident" / "serving").is_dir()),
    reason="requires pandas/pyarrow and test-data OUTLIER fixture",
)
def test_outlier_fallback_end_to_end_on_single_api_and_live_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    monkeypatch.setattr(settings, "MONITOR_DEMO_DIR", str(_TEST_DATA_ISOLATED))
    monkeypatch.setattr(settings, "MONITOR_DEMO_FALLBACK", "OUTLIER")
    alerts._INITIALIZED.clear()
    demo.clear_cache()

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    status = http.get("/api/status").json()
    assert 1672531200000 <= status["now"] <= 1704067200000

    # Weekly synthetic feeds align with JS Date.getUTCDay() (Tuesday = 2) so charts match slots.
    cat = http.get("/api/catalog").json()
    for ds in cat["datasets"]:
        for feed in ds["feeds"]:
            assert feed["weekday"] == 2

    # Batches filter out UNMAPPED region keys so dashboard regionCompleteness never throws.
    valid_regions = {r["id"] for r in cat["regions"]}
    batches = http.get("/api/batches?feedId=nldas_hourly&limit=2").json()
    assert batches and all(set(b["regionRows"]) <= valid_regions for b in batches)

    # Spatial cells are enriched with lon/lat coordinates so the map renders.
    spatial = http.get("/api/spatial").json()
    assert spatial["cells"] and all(
        c["lon"] is not None and c["lat"] is not None for c in spatial["cells"]
    )

    outliers = http.get("/api/outliers?feedId=nldas_hourly").json()
    features = {item["featureId"]: item for item in outliers}
    assert {"snod", "soilm"} <= set(features)
    assert features["snod"]["where"]["region"] == "NW"
    assert features["snod"]["where"]["states"] == ["Idaho", "Oregon", "Washington"]
    assert len(features["snod"]["hotCells"]) == 50

    alert_list = http.get("/api/alerts").json()
    snod_alert = next(a for a in alert_list if a["type"] == "OUTLIER" and a["featureId"] == "snod")
    assert snod_alert["severity"] == "warning"
    assert snod_alert["region"] == "NW"
    assert snod_alert["where"]["region"] == "NW"
    assert any(a["type"] == "OUTLIER" and a["featureId"] == "soilm" for a in alert_list)

    acked = http.post(f"/api/alerts/{snod_alert['id']}/ack")
    assert acked.status_code == 200 and acked.json()["status"] == "ack"

    # Live alert SQLite DB remains untouched while serving fallback OUTLIER data.
    assert not alerts.db_path().exists()
    demo.clear_cache()
    alerts._INITIALIZED.clear()


def test_monitor_demo_fallback_serves_demo_until_live_serving_exists(tmp_path, monkeypatch):
    scenario_serving = (
        tmp_path / "demo_root" / "OUTLIER" / "incident" / "serving" / "catalog" / "v1"
    )
    scenario_serving.mkdir(parents=True)
    (scenario_serving / "catalog.json").write_text(
        '{"datasets": [], "demoMarker": "OUTLIER"}', encoding="utf-8"
    )

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    monkeypatch.setattr(settings, "MONITOR_DEMO_DIR", str(tmp_path / "demo_root"))
    monkeypatch.setattr(settings, "MONITOR_DEMO_FALLBACK", "OUTLIER")
    monkeypatch.setattr(settings, "MONITOR_DEMO_MODE", "fallback")
    demo.clear_cache()
    alerts._INITIALIZED.clear()

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    # No live serving Parquet yet -> /api/catalog automatically falls back to OUTLIER demo.
    assert http.get("/api/catalog").json().get("demoMarker") == "OUTLIER"
    assert not alerts.db_path().exists()

    # Once real crawled serving Parquet exists -> /api/* switches immediately to live data.
    live_slot = (
        tmp_path / "data_lake" / "serving" / "feeds" / "nldas_hourly" / "slots" / "year=2026"
    )
    live_slot.mkdir(parents=True)
    (live_slot / "data.parquet").write_bytes(b"stub")

    assert demo.has_live_serving_data() is True
    live_catalog = http.get("/api/catalog").json()
    assert "demoMarker" not in live_catalog
    assert http.get("/api/alerts").json() == []
    demo.clear_cache()
    alerts._INITIALIZED.clear()


@pytest.mark.skipif(
    not (_has_parquet() and (_TEST_DATA_ISOLATED / "OUTLIER" / "incident" / "serving").is_dir()),
    reason="requires pandas/pyarrow and test-data OUTLIER fixture",
)
def test_outlier_merge_keeps_test_data_when_live_crawled_data_added(tmp_path, monkeypatch):
    import pandas as pd

    from climate_platform.modules.monitor import rules
    from climate_platform.serving.feeds import build_feed_tables

    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    monkeypatch.setattr(settings, "MONITOR_DEMO_DIR", str(_TEST_DATA_ISOLATED))
    monkeypatch.setattr(settings, "MONITOR_DEMO_FALLBACK", "OUTLIER")
    monkeypatch.setattr(settings, "MONITOR_DEMO_MODE", "merge")
    demo.clear_cache()
    alerts._INITIALIZED.clear()

    app = FastAPI()
    app.include_router(monitor_router())
    http = TestClient(app, headers={"X-API-Key": "test-only-admin"})

    # Phase 1: before crawl -> pure OUTLIER test-data, live SQLite stays untouched.
    before_batches = http.get("/api/batches?feedId=nldas_hourly").json()
    assert len(before_batches) == 27
    assert not alerts.db_path().exists()

    # Phase 2: crawl adds real live NLDAS hourly data in 2026 with a live tsoil outlier.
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
    base_slot = 1780000000000  # 2026-05-27 UTC
    for idx in range(6):
        slot = base_slot + idx * 3_600_000
        val = 315.0 if idx == 5 else 290.0 + (idx % 2) * 0.5
        for cell_id in ("C6", "D8"):
            rows.append({"slot": slot, "feature_id": "tsoil", "cell_id": cell_id, "value": val})
    serving_dir = tmp_path / "data_lake" / "serving"
    build_feed_tables("nldas_hourly", pd.DataFrame(rows), grid, serving_dir)
    rules.scan(root=serving_dir, feeds=["nldas_hourly"])

    # Catalog marks merged=True; crawled feed uses live hourly cadence, uncrawled feeds keep demo.
    cat = http.get("/api/catalog").json()
    assert cat.get("merged") is True
    assert cat.get("demoScenario") == "OUTLIER"
    feeds_by_id = {f["id"]: f for ds in cat["datasets"] for f in ds["feeds"]}
    assert feeds_by_id["nldas_hourly"]["cadence"] == "hourly"
    assert feeds_by_id["usgs_daily"]["cadence"] == "weekly"

    # Batches preserve all 27 test-data batches AND append the 6 newly crawled batches.
    merged_batches = http.get("/api/batches?feedId=nldas_hourly").json()
    assert len(merged_batches) == 27 + 6
    assert merged_batches[0]["slot"] < 1700000000000
    assert merged_batches[0]["source"] == "test-data"
    assert merged_batches[-1]["slot"] == base_slot + 5 * 3_600_000
    assert merged_batches[-1]["source"] == "live"

    # Outliers include both test-data (snod, soilm) and live crawled (tsoil).
    merged_outliers = http.get("/api/outliers?feedId=nldas_hourly").json()
    outlier_features = {item["featureId"] for item in merged_outliers}
    assert {"snod", "soilm", "tsoil"} <= outlier_features

    # Alerts include both live crawled alert (tsoil) and test-data alerts (snod, soilm).
    merged_alerts = http.get("/api/alerts").json()
    live_alert = next(
        a for a in merged_alerts if a["type"] == "OUTLIER" and a["featureId"] == "tsoil"
    )
    demo_alert = next(
        a for a in merged_alerts if a["type"] == "OUTLIER" and a["featureId"] == "snod"
    )
    assert live_alert["source"] == "live"
    assert demo_alert["source"] == "test-data"
    assert http.post(f"/api/alerts/{live_alert['id']}/ack").json()["status"] == "ack"
    assert http.post(f"/api/alerts/{demo_alert['id']}/ack").json()["status"] == "ack"

    # Status combines batch counts and advances now past the newest crawled slot.
    st = http.get("/api/status").json()
    nldas_st = next(f for f in st["feeds"] if f["feedId"] == "nldas_hourly")
    assert nldas_st["batches"] == 27 + 6
    assert st["now"] == base_slot + 5 * 3_600_000 + 3_600_000

    # Spatial and USDM history stay populated from test-data until live spatial/USDM are crawled.
    sp = http.get("/api/spatial").json()
    assert len(sp["cells"]) == 3258
    hist = http.get("/api/usdm/history").json()
    assert len(hist) == 27

    demo.clear_cache()
    alerts._INITIALIZED.clear()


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
