import pytest

from climate_platform.config import settings
from climate_platform.modules.monitor import alerts, service


@pytest.fixture
def monitor_env(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "BASE_DIR", tmp_path)
    monkeypatch.setattr(settings, "METADATA_DIR", "metadata")
    alerts._INITIALIZED.clear()
    yield tmp_path
    alerts._INITIALIZED.clear()


def test_alert_ledger_create_list_and_transition(monitor_env):
    created = alerts.create(
        rule_id="late_batch",
        feed_id="nldas_hourly",
        severity="warning",
        message="slot late",
        slot=1651510800000,
    )
    assert created["status"] == "open"
    assert alerts.list_alerts(status="open")[0]["id"] == created["id"]

    acked = alerts.set_status(created["id"], "ack")
    assert acked["status"] == "ack"
    resolved = alerts.set_status(created["id"], "resolved")
    assert resolved["status"] == "resolved"
    assert alerts.list_alerts(status="open") == []


def test_alert_transition_unknown_returns_none(monitor_env):
    assert alerts.set_status("does-not-exist", "ack") is None


def test_catalog_falls_back_to_default_without_serving_files(monitor_env):
    catalog = service.catalog()
    assert len(catalog["datasets"]) == 4
    assert sum(len(dataset["feeds"]) for dataset in catalog["datasets"]) == 5


def test_status_degrades_to_empty_when_no_serving_data(monitor_env):
    status = service.status()
    assert {feed["feedId"] for feed in status["feeds"]} >= {"nldas_hourly", "usdm_weekly"}
    assert all(feed["latestSlot"] is None for feed in status["feeds"])


def test_usdm_history_empty_without_files(monitor_env):
    assert service.usdm_history() == []


def test_batches_without_feed_id_aggregates_catalog_feeds(monitor_env, monkeypatch):
    def fake_rows(feed_id, table, root=None):
        if table != "slots":
            return []
        return [
            {
                "batch_id": f"B-{feed_id}",
                "feed_id": feed_id,
                "dataset_id": feed_id,
                "slot": 1651510800000,
                "started_at": 1651510800000,
                "arrived_at": 1651510800000,
                "latency_min": 0,
                "rows": 1,
                "expected_rows": 1,
                "region_rows": "{}",
                "columns": "[]",
                "checksum": None,
                "duplicate": False,
            }
        ]

    monkeypatch.setattr(service, "_feed_rows", fake_rows)
    rows = service.batches()
    assert {row["feedId"] for row in rows} == {feed["id"] for feed in service.catalog_feeds()}
    assert [row["feedId"] for row in service.batches("nldas_hourly")] == ["nldas_hourly"]


def test_spatial_degrades_to_empty_without_files(monitor_env):
    result = service.spatial()
    assert result["at"] is None
    assert result["cells"] == []
    assert result["gages"] == []


def test_outlook_degrades_to_empty_without_files(monitor_env):
    result = service.outlook("NE")
    assert result["hist"] == [] and result["usdm"] == []
    assert result["regionId"] == "NE"


def test_outliers_filters_by_feed_time_feature_and_threshold(monitor_env, monkeypatch):
    import json

    hot = json.dumps(
        [
            {
                "id": "C6",
                "lon": -122.25,
                "lat": 48.75,
                "region": "NW",
                "state": "Washington",
                "v": 4.0,
            }
        ]
    )

    def fake_rows(feed_id, table, root=None):
        if table != "features" or feed_id != "nldas_hourly":
            return []
        return [
            {
                "slot": 1687824000000,
                "feature_id": "snod",
                "mean": 0.12,
                "mu": 0.02,
                "sd": 0.04,
                "z": 2.68,
                "hot_cells": hot,
            },
            {
                "slot": 1688428800000,
                "feature_id": "soilm",
                "mean": 49.9,
                "mu": 20.0,
                "sd": 3.1,
                "z": 9.6,
                "hot_cells": None,
            },
            {
                "slot": 1688428800000,
                "feature_id": "tsoil",
                "mean": 295.0,
                "mu": 294.5,
                "sd": 1.2,
                "z": 0.4,
                "hot_cells": None,
            },
        ]

    monkeypatch.setattr(service, "_feed_rows", fake_rows)

    all_items = service.outliers("nldas_hourly")
    assert [item["featureId"] for item in all_items] == ["snod", "soilm"]
    assert all_items[0]["severity"] == "warning"
    assert all_items[0]["hotCells"][0]["id"] == "C6"
    assert all_items[0]["where"]["region"] == "NW"
    assert all_items[1]["where"] is None

    strict = service.outliers("nldas_hourly", threshold=8.0)
    assert [item["featureId"] for item in strict] == ["soilm"]

    by_feature = service.outliers("nldas_hourly", feature="snod", from_ms=1687824000000)
    assert len(by_feature) == 1 and by_feature[0]["featureId"] == "snod"


def test_demo_alert_store_never_creates_sqlite_ledger(monitor_env):
    from climate_platform.modules.monitor.demo import DemoAlertStore

    store = DemoAlertStore()
    created = store.upsert_grouped(
        rule_id="OUTLIER",
        feed_id="nldas_hourly",
        severity="warning",
        message="OUTLIER · nldas_hourly · snod",
        slot=1687824000000,
        feature_id="snod",
        where={"region": "NW", "cells": ["C6"]},
    )
    assert created["type"] == "OUTLIER"
    assert created["where"]["region"] == "NW"
    assert store.set_status(created["id"], "ack")["status"] == "ack"
    assert not alerts.db_path().exists()
