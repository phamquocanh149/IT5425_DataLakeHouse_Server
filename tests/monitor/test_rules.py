from climate_platform.modules.monitor.rules import slot_flags


def _types(flags):
    return {flag["type"] for flag in flags}


def _slot(**overrides):
    row = {
        "batch_id": "B1",
        "feed_id": "nldas_hourly",
        "slot": 1651510800000,
        "latency_min": 10,
        "rows": 100,
        "expected_rows": 100,
        "region_rows": "{}",
        "columns": "[]",
        "duplicate": False,
    }
    row.update(overrides)
    return row


def test_low_completeness_and_late_batch():
    flags = slot_flags("nldas_hourly", _slot(rows=50, latency_min=200), [])
    assert {"LOW_COMPLETENESS", "LATE_BATCH"} <= _types(flags)


def test_out_of_range_outlier_and_null_spike():
    features = [
        {"feature_id": "snowc", "mean": 2.0, "z": 6.0, "null_rate": 0.0},
    ]
    flags = slot_flags("nldas_hourly", _slot(), features)
    assert {"OUT_OF_RANGE", "OUTLIER"} <= _types(flags)

    usgs = [
        {"feature_id": "percFlow7day", "mean": 50.0, "z": 0.1, "null_rate": 0.5},
    ]
    flags = slot_flags("usgs_daily", _slot(feed_id="usgs_daily"), usgs)
    assert "NULL_SPIKE" in _types(flags)  # > 0.334 + 0.10


def test_duplicate_region_outage_and_schema_drift():
    slot = _slot(region_rows='{"NE": [1, 10]}', duplicate=True, columns='["unexpected"]')
    flags = slot_flags("nldas_hourly", slot, [])
    assert {"DUPLICATE_BATCH", "REGION_OUTAGE", "SCHEMA_DRIFT"} <= _types(flags)


def test_healthy_slot_has_no_flags():
    features = [{"feature_id": "apcp", "mean": 1.0, "z": 0.5, "null_rate": 0.0}]
    assert slot_flags("nldas_hourly", _slot(), features) == []


def test_weekly_apcp_mean_in_range_is_not_out_of_range():
    # NLDAS serving aggregates to a weekly product where apcp is a weekly sum (~385 kg/m2 at
    # its peak). The range must cover that, so a real weekly mean is healthy and must not
    # paint every slot critical.
    features = [{"feature_id": "apcp", "mean": 237.7, "z": 0.5, "null_rate": 0.0}]
    assert "OUT_OF_RANGE" not in _types(slot_flags("nldas_hourly", _slot(), features))


def test_out_of_range_uses_batch_mean_not_cell_extremes():
    # A few extreme cells (vmax) with a normal field mean must not raise OUT_OF_RANGE.
    features = [
        {
            "feature_id": "apcp",
            "mean": 240.0,
            "vmin": 0.0,
            "vmax": 9000.0,
            "z": 0.5,
            "null_rate": 0.0,
        }
    ]
    assert "OUT_OF_RANGE" not in _types(slot_flags("nldas_hourly", _slot(), features))


def test_grossly_out_of_range_apcp_still_flags():
    features = [{"feature_id": "apcp", "mean": 5000.0, "z": 0.5, "null_rate": 0.0}]
    assert "OUT_OF_RANGE" in _types(slot_flags("nldas_hourly", _slot(), features))


def test_outlier_flag_carries_hot_cell_location():
    import json

    features = [
        {
            "feature_id": "apcp",
            "mean": 1.0,
            "z": 6.0,
            "null_rate": 0.0,
            "hot_cells": json.dumps(
                [
                    {
                        "id": "c1",
                        "lon": -120.0,
                        "lat": 45.0,
                        "region": "NW",
                        "state": "Washington",
                        "v": 9.0,
                    },
                    {
                        "id": "c2",
                        "lon": -119.0,
                        "lat": 46.0,
                        "region": "NW",
                        "state": "Oregon",
                        "v": 7.0,
                    },
                ]
            ),
        }
    ]
    flags = slot_flags("nldas_hourly", _slot(), features)
    outlier = next(flag for flag in flags if flag["type"] == "OUTLIER")
    assert outlier["where"]["region"] == "NW"
    assert outlier["where"]["states"] == ["Oregon", "Washington"]
    assert outlier["where"]["cells"] == ["c1", "c2"]
    assert outlier["where"]["vMax"] == 9.0
    assert outlier["where"]["vMin"] == 7.0


def test_isolated_hot_cells_drive_outliers_view_not_per_slot_dot():
    import json

    from climate_platform.modules.monitor.rules import outlier_details

    feature = {
        "feature_id": "snod",
        "mean": 0.12,
        "mu": 0.02,
        "sd": 0.04,
        "z": 2.68,
        "null_rate": 0.0,
        "hot_cells": json.dumps(
            [
                {
                    "id": "C6",
                    "lon": -122.25,
                    "lat": 48.75,
                    "region": "NW",
                    "state": "Washington",
                    "v": 4.0,
                },
                {
                    "id": "D8",
                    "lon": -121.25,
                    "lat": 45.75,
                    "region": "NW",
                    "state": "Oregon",
                    "v": 4.0,
                },
            ]
        ),
    }
    # Per-slot flags use the batch mean only: a lone hot cell must not paint the weekly dot.
    assert "OUTLIER" not in _types(slot_flags("nldas_hourly", _slot(), [feature]))

    # The dedicated outliers view still surfaces the isolated cluster and its location.
    details = outlier_details(feature)
    assert details is not None
    assert details["featureId"] == "snod"
    assert details["where"]["region"] == "NW"
    assert details["where"]["states"] == ["Oregon", "Washington"]
    assert details["where"]["cells"] == ["C6", "D8"]

    # Default threshold includes isolated hot-cell clusters; stricter threshold filters strictly by |z|.
    assert outlier_details(feature, threshold=8.0) is None


def test_slot_flags_accepts_custom_catalog_data():
    custom_catalog = {
        "datasets": [
            {
                "id": "nldas",
                "feeds": [
                    {
                        "id": "nldas_hourly",
                        "latencyMin": 40,
                        "slaMin": 60,
                        "features": [{"id": "apcp", "range": [0, 5000]}],
                    }
                ],
            }
        ]
    }
    features = [{"feature_id": "apcp", "mean": 1200.0, "vmin": 0.0, "vmax": 2500.0, "z": 0.5}]
    assert "OUT_OF_RANGE" in _types(slot_flags("nldas_hourly", _slot(), features))
    assert "OUT_OF_RANGE" not in _types(
        slot_flags("nldas_hourly", _slot(), features, catalog_data=custom_catalog)
    )
