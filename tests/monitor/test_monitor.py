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


def test_alert_times_follow_data_slot_not_scan_time(monitor_env):
    first_slot = 1651510800000
    second_slot = first_slot + 7 * 86400 * 1000
    created = alerts.upsert_grouped(
        rule_id="LOW_COMPLETENESS",
        feed_id="usgs_daily",
        severity="serious",
        message="LOW_COMPLETENESS · usgs_daily",
        slot=first_slot,
        window_ms=14 * 86400 * 1000,
    )
    assert created["slot"] == first_slot
    assert created["firstAt"] == first_slot
    assert created["lastAt"] == first_slot
    assert created["createdAt"]  # detection wall-clock time kept separately

    updated = alerts.upsert_grouped(
        rule_id="LOW_COMPLETENESS",
        feed_id="usgs_daily",
        severity="serious",
        message="LOW_COMPLETENESS · usgs_daily",
        slot=second_slot,
        window_ms=14 * 86400 * 1000,
    )
    assert updated["id"] == created["id"]
    assert updated["count"] == 2
    assert updated["firstAt"] == first_slot
    assert updated["lastAt"] == second_slot
    assert updated["lastSlot"] == second_slot


def test_ledger_rescan_is_idempotent(monitor_env):
    window = 14 * 86400 * 1000
    slot = 1651510800000
    first = alerts.upsert_grouped(
        rule_id="REGION_OUTAGE",
        feed_id="usgs_daily",
        severity="serious",
        message="m",
        slot=slot,
        region="NW",
        window_ms=window,
    )
    again = alerts.upsert_grouped(
        rule_id="REGION_OUTAGE",
        feed_id="usgs_daily",
        severity="serious",
        message="m",
        slot=slot,
        region="NW",
        window_ms=window,
    )
    assert again["id"] == first["id"]
    assert again["count"] == 1
    assert len(alerts.list_alerts(status="open")) == 1


def test_ledger_splits_when_data_gap_exceeds_window(monitor_env):
    window = 7 * 86400 * 1000
    start = 1651510800000
    first = alerts.upsert_grouped(
        rule_id="MISSING_BATCH",
        feed_id="nldas_hourly",
        severity="serious",
        message="m1",
        slot=start,
        window_ms=window,
    )
    same = alerts.upsert_grouped(
        rule_id="MISSING_BATCH",
        feed_id="nldas_hourly",
        severity="serious",
        message="m2",
        slot=start + window,
        window_ms=window,
    )
    assert same["id"] == first["id"]

    far = alerts.upsert_grouped(
        rule_id="MISSING_BATCH",
        feed_id="nldas_hourly",
        severity="serious",
        message="m3",
        slot=start + 5 * window,
        window_ms=window,
    )
    assert far["id"] != first["id"]
    assert far["count"] == 1
    assert len(alerts.list_alerts(status="open")) == 2


def test_list_alerts_filters_by_data_window(monitor_env):
    step = 86400 * 1000
    base = 1651510800000
    for index in range(3):
        alerts.upsert_grouped(
            rule_id="OUTLIER",
            feed_id="nldas_hourly",
            severity="warning",
            message=f"m{index}",
            slot=base + index * step,
            feature_id="apcp",
            region="NW",
            window_ms=step // 2,
        )
    assert len(alerts.list_alerts()) == 3

    window = alerts.list_alerts(from_ms=base + step, to_ms=base + 2 * step)
    assert {row["slot"] for row in window} == {base + step, base + 2 * step}

    page = alerts.list_alerts(from_ms=base, to_ms=base + 2 * step, limit=1, offset=1)
    assert len(page) == 1


def test_open_alerts_age_out_past_the_cutoff(monitor_env):
    day = 86400 * 1000
    old = 1651510800000
    recent = old + 10 * day
    alerts.upsert_grouped(
        rule_id="R", feed_id="F", severity="serious", message="old", slot=old, window_ms=1000
    )
    alerts.upsert_grouped(
        rule_id="R", feed_id="F", severity="serious", message="new", slot=recent, window_ms=1000
    )
    assert len(alerts.list_alerts(status="open")) == 2

    with alerts.batch() as store:
        resolved = store.resolve_stale({"F": recent - day})

    assert resolved == 1
    open_rows = alerts.list_alerts(status="open")
    assert len(open_rows) == 1
    assert open_rows[0]["slot"] == recent
    assert len(alerts.list_alerts(status="resolved")) == 1


def test_batched_scan_counts_distinct_slots_and_stays_stable(monitor_env):
    window = 8 * 86400 * 1000
    step = 7 * 86400 * 1000
    base = 1651510800000
    slots = [base + i * step for i in range(5)]

    def run():
        with alerts.batch() as store:
            for slot in slots:
                store.upsert_grouped(
                    rule_id="LOW_COMPLETENESS",
                    feed_id="usgs_daily",
                    severity="serious",
                    message="m",
                    slot=slot,
                    window_ms=window,
                )

    run()
    rows = alerts.list_alerts(status="open")
    assert len(rows) == 1
    assert rows[0]["count"] == len(slots)
    assert rows[0]["firstAt"] == slots[0]
    assert rows[0]["lastAt"] == slots[-1]

    run()  # a second identical scan must not inflate the count
    rows = alerts.list_alerts(status="open")
    assert len(rows) == 1
    assert rows[0]["count"] == len(slots)


def test_catalog_falls_back_to_default_without_serving_files(monitor_env):
    catalog = service.catalog()
    assert len(catalog["datasets"]) == 4
    assert sum(len(dataset["feeds"]) for dataset in catalog["datasets"]) == 5


def test_catalog_overlays_code_owned_fields_over_stale_snapshot(monitor_env):
    # A serving snapshot written before a range/cadence fix must not keep pinning the old
    # metadata: static fields come from code (catalog.py is the single source).
    import copy

    from climate_platform.serving.catalog import default_catalog, write_catalog

    stale = copy.deepcopy(default_catalog("v1"))
    for dataset in stale["datasets"]:
        for feed in dataset["feeds"]:
            for feature in feed["features"]:
                if feature["id"] == "apcp":
                    feature["range"] = [0, 60]  # old hourly-scaled range
    write_catalog(catalog=stale)

    catalog = service.catalog()
    apcp = next(
        feature
        for dataset in catalog["datasets"]
        for feed in dataset["feeds"]
        for feature in feed["features"]
        if feature["id"] == "apcp"
    )
    assert apcp["range"] == [0, 1000]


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


def test_spatial_falls_back_to_grid_and_usdm_history(monitor_env):
    # A versioned serving tree refreshed from weekly Gold has no ``nldas/hourly`` cells table,
    # so the drought-level map used to come back empty. The grid reference + USDM history are
    # always present; the spatial endpoint must synthesize cells from them.
    import pandas as pd

    serving = settings.serving_path
    (serving / "grid").mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "cell_id": ["AA10", "AA11", "AA12"],
            "lon": [-120.25, -119.75, -119.25],
            "lat": [36.75, 36.75, 36.75],
            "region": ["W", "W", "W"],
            "dir": ["W", "W", "W"],
            "state": ["California", "California", "California"],
            "corn": [True, False, False],
        }
    ).to_parquet(serving / "grid" / "reference.parquet", index=False)
    history_dir = serving / "usdm" / "history" / "year=2022"
    history_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "week_date": ["2022-06-21"] * 3 + ["2022-06-28"] * 3,
            "cell_id": ["AA10", "AA11", "AA12"] * 2,
            "level": [1, 2, 2, 3, 2, 4],
            "order": [0, 1, 2] * 2,
        }
    ).to_parquet(history_dir / "data.parquet", index=False)

    result = service.spatial()

    assert result["at"] is not None
    assert result["usdmSlot"] is not None
    assert len(result["cells"]) == 3
    by_id = {cell["id"]: cell for cell in result["cells"]}
    assert by_id["AA10"]["level"] == 3
    assert by_id["AA10"]["prevLevel"] == 1
    assert by_id["AA12"]["level"] == 4
    assert by_id["AA12"]["prevLevel"] == 2

    at_older = service.spatial(at_ms=1655769600000)  # 2022-06-21 UTC
    older = {cell["id"]: cell for cell in at_older["cells"]}
    assert older["AA10"]["level"] == 1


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
    from climate_platform.modules.monitor.inject import MemoryAlertStore

    store = MemoryAlertStore()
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


def _write_forecast_snapshot(version_dir, *, as_of, target, model_id):
    import pyarrow as pa
    import pyarrow.parquet as pq

    from climate_platform.medallion.io import write_json_atomic

    out = version_dir / "forecast" / "drought"
    out.mkdir(parents=True, exist_ok=True)
    write_json_atomic(
        out / "meta.json",
        {
            "model_id": model_id,
            "as_of_week": as_of,
            "target_week": target,
            "horizon_weeks": 1,
            "cells": 1,
            "regions": 1,
        },
    )
    cell = {
        "cell_id": "ENC1",
        "lon": -77.0,
        "lat": 35.0,
        "region": "ENC",
        "state": "North Carolina",
        "corn": True,
        "as_of_week": as_of,
        "target_week": target,
        "horizon_weeks": 1,
        "current_level": 1,
        "current_label": "D0",
        "predicted_level": 2,
        "predicted_label": "D1",
        "delta_level": 1,
        "expected_level": 1.6,
        "confidence": 0.7,
        "prob_0": 0.05,
        "prob_d0": 0.2,
        "prob_d1": 0.5,
        "prob_d2": 0.15,
        "prob_d3": 0.07,
        "prob_d4": 0.03,
        "model_id": model_id,
    }
    region = {
        "region_id": "ENC",
        "as_of_week": as_of,
        "target_week": target,
        "horizon_weeks": 1,
        "cells": 1,
        "mean_current_level": 1.0,
        "mean_predicted_level": 2.0,
        "mean_expected_level": 1.6,
        "d2_plus_share": 0.25,
        "worsening_share": 0.5,
        "improving_share": 0.1,
        "model_id": model_id,
    }
    pq.write_table(pa.Table.from_pylist([cell]), out / "cells.parquet")
    pq.write_table(pa.Table.from_pylist([region]), out / "regions.parquet")


def _build_forecast_versions():
    serving = settings.serving_path
    versions = serving / "versions"
    _write_forecast_snapshot(
        versions / "v1", as_of="2022-05-03", target="2022-05-10", model_id="rf_v1"
    )
    _write_forecast_snapshot(
        versions / "v2", as_of="2022-05-24", target="2022-05-31", model_id="rf_v2"
    )
    (serving / "current").symlink_to(versions / "v2", target_is_directory=True)
    return serving


def _ms(day):
    from datetime import datetime, timezone

    return int(datetime.strptime(day, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def test_drought_forecast_selects_snapshot_by_dashboard_time(monitor_env, monkeypatch):
    pytest.importorskip("pyarrow")
    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)
    _build_forecast_versions()

    latest = service.drought_forecast()
    assert latest["selection"] == "latest"
    assert latest["meta"]["model_id"] == "rf_v2"
    assert latest["inRange"] is None

    exact = service.drought_forecast(at_ms=_ms("2022-05-05"))
    assert exact["selection"] == "exact"
    assert exact["requestedWeek"] == "2022-05-03"
    assert exact["meta"]["model_id"] == "rf_v1"
    assert exact["inRange"] is True

    between = service.drought_forecast(week="2022-05-17")
    assert between["selection"] == "asof"
    assert between["asOfWeek"] == "2022-05-03"
    assert between["inRange"] is False

    before = service.drought_forecast(at_ms=_ms("2020-03-31"))
    assert before["selection"] == "earliest"
    assert before["available"] is True and before["inRange"] is False

    regions = service.drought_forecast_regions(at_ms=_ms("2022-05-05"))
    assert regions["asOfWeek"] == "2022-05-03"
    assert {r["regionId"] for r in regions["regions"]} == {"ENC"}


def test_forecast_http_endpoint_accepts_at(monitor_env, monkeypatch):
    pytest.importorskip("pyarrow")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from climate_platform.modules.monitor.controller import monitor_router

    monkeypatch.setattr(settings, "LOCAL_DATA_DIR", "data_lake")
    monkeypatch.setattr(settings, "SERVING_VERSIONING", True)
    monkeypatch.setattr(settings, "MONITOR_AUTH_REQUIRED", False)
    _build_forecast_versions()

    app = FastAPI()
    app.include_router(monitor_router())
    client = TestClient(app)

    resp = client.get("/api/forecast/drought", params={"at": _ms("2022-05-05")})
    assert resp.status_code == 200
    body = resp.json()
    assert body["available"] is True
    assert body["requestedWeek"] == "2022-05-03"
    assert body["meta"]["model_id"] == "rf_v1"

    regions = client.get("/api/forecast/drought/regions", params={"week": "2022-05-24"})
    assert regions.status_code == 200
    assert regions.json()["asOfWeek"] == "2022-05-24"


def test_alert_list_as_of_clips_to_arrived_slots(monitor_env):
    day = 86400 * 1000
    base = 1651510800000
    for index in range(3):
        alerts.upsert_grouped(
            rule_id="OUT_OF_RANGE",
            feed_id="nldas_hourly",
            severity="critical",
            message="m",
            slot=base + index * day,
            feature_id="apcp",
            window_ms=5 * day,
        )

    # No cutoff: the whole grouped span is visible.
    everything = alerts.list_alerts()
    assert len(everything) == 1
    assert everything[0]["count"] == 3
    assert everything[0]["lastAt"] == base + 2 * day

    # As-of the second slot: count/lastAt stop at what has arrived by the dashboard clock.
    partial = alerts.list_alerts(at_ms=base + day)
    assert len(partial) == 1
    assert partial[0]["count"] == 2
    assert partial[0]["firstAt"] == base
    assert partial[0]["lastAt"] == base + day
    assert partial[0]["lastSlot"] == base + day

    # Before the incident starts: it has not flowed in yet, so it is hidden.
    assert alerts.list_alerts(at_ms=base - day) == []


def test_as_of_recovers_slots_from_batch_ids_for_legacy_rows():
    day = 86400 * 1000
    base = 1651510800000
    row = {
        "slot": base,
        "firstAt": base,
        "lastSlot": base + 5 * day,
        "lastAt": base + 5 * day,
        "count": 3,
        "batchIds": [f"B{base}", f"B{base + 2 * day}", f"B{base + 5 * day}"],
    }
    clipped = alerts.as_of(row, base + 2 * day)
    assert clipped["count"] == 2
    assert clipped["lastAt"] == base + 2 * day
    assert clipped["lastSlot"] == base + 2 * day

    # One day before the first hit: not yet arrived.
    assert alerts.as_of(row, base - day) is None
