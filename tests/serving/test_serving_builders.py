import pytest

pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from climate_platform.serving import parquet_io  # noqa: E402
from climate_platform.serving.feeds import build_feed_tables  # noqa: E402
from climate_platform.serving.grid import annotate_grid, direction_of  # noqa: E402
from climate_platform.serving.usdm import build_usdm_history, level_of  # noqa: E402


def _grid_frame(pd):
    return pd.DataFrame(
        {
            "grid_id": ["C0", "C1", "C2", "C3"],
            "lon": [-120.0, -70.0, -95.5, -110.0],
            "lat": [45.0, 40.0, 39.5, 30.0],
        }
    )


def test_direction_buckets_and_grid_annotation():
    assert direction_of(-95.5, 39.5) == "C"
    assert direction_of(-120.0, 45.0) == "W"
    assert direction_of(-70.0, 30.0) == "E"
    import pandas as pd

    frame = annotate_grid(_grid_frame(pd))
    assert list(frame.columns) == ["cell_id", "lon", "lat", "region", "dir", "state", "corn"]
    assert frame.set_index("cell_id").loc["C0", "dir"] == "W"


def test_usdm_history_maps_levels_and_order(tmp_path):
    csv = tmp_path / "usdmfinal.csv"
    csv.write_text(
        "time,grid,lon,lat,drought\n"
        "20220503,C0,-120,45,0\n"
        "20220503,C1,-70,40,D2\n"
        "20220510,C0,-120,45,D1\n"
        "20220510,C1,-70,40,D4\n",
        encoding="utf-8",
    )
    report = build_usdm_history(csv, tmp_path / "serving")
    assert report["weeks"] == 2
    rows = parquet_io.read_rows_glob(tmp_path / "serving" / "usdm" / "history")
    latest = sorted(rows, key=lambda row: (row["week_date"], row["order"]))
    assert [row["level"] for row in latest if row["week_date"] == "2022-05-10"] == [1, 5]
    assert latest[0]["order"] == 0 and latest[1]["order"] == 1


def test_usdm_history_reads_built_gold_product_tree(tmp_path):
    product_root = tmp_path / "products" / "gold" / "source=usdm"
    for week, level in (("2022-05-03", "D2"), ("2022-05-10", "D4")):
        row = product_root / f"week_date={week}" / "build=abc" / "out.csv"
        row.parent.mkdir(parents=True, exist_ok=True)
        row.write_text(
            f"time,grid,lon,lat,drought\n{week.replace('-', '')},C0,-120,45,{level}\n",
            encoding="utf-8",
        )

    report = build_usdm_history(product_root, tmp_path / "serving")

    assert report["weeks"] == 2
    rows = parquet_io.read_rows_glob(tmp_path / "serving" / "usdm" / "history")
    assert sorted(row["level"] for row in rows) == [3, 5]


def test_level_of_rejects_unknown():
    assert level_of("D0") == 1 and level_of("0") == 0
    with pytest.raises(ValueError):
        level_of("D9")


def test_feeds_aggregate_features_zones_and_leak_safe_z(tmp_path):
    import pandas as pd

    grid = annotate_grid(_grid_frame(pd))[["cell_id", "region", "dir"]]
    observations = pd.DataFrame(
        {
            "slot": [1000, 1000, 1000, 1000, 2000, 2000, 2000, 2000],
            "feature_id": ["soilm"] * 8,
            "cell_id": ["C0", "C1", "C2", "C3"] * 2,
            "value": [1.0, 2.0, None, 4.0, 2.0, 4.0, 6.0, 8.0],
        }
    )
    report = build_feed_tables("nldas_hourly", observations, grid, tmp_path)
    assert report["slots"] == 2

    features = parquet_io.read_rows_glob(tmp_path / "feeds" / "nldas_hourly" / "features")
    by_slot = {row["slot"]: row for row in features}
    # First slot has no prior slot, so it cannot normalise itself.
    assert by_slot[1000]["mu"] is None
    assert by_slot[1000]["null_rate"] == pytest.approx(0.25)
    # Second slot's baseline is the first slot's mean (7/3), never its own value.
    assert by_slot[2000]["mu"] == pytest.approx((1.0 + 2.0 + 4.0) / 3)

    zones = parquet_io.read_rows_glob(tmp_path / "feeds" / "nldas_hourly" / "zones")
    zone_ids = {row["zone_id"] for row in zones}
    assert "all" in zone_ids
    assert any(zone.startswith("dir:") for zone in zone_ids)
    assert any(zone.startswith("rg:") for zone in zone_ids)
    all_slot = next(row for row in zones if row["slot"] == 2000 and row["zone_id"] == "all")
    assert all_slot["expected"] == pytest.approx((1.0 + 2.0 + 4.0) / 3)
    assert all_slot["sd"] == pytest.approx(pd.Series([1.0, 2.0, 4.0]).std())


def test_feeds_build_level_zones_when_levels_given(tmp_path):
    import pandas as pd

    grid = annotate_grid(_grid_frame(pd))[["cell_id", "region", "dir"]]
    observations = pd.DataFrame(
        {
            "slot": [1000, 1000, 1000, 1000],
            "feature_id": ["soilm"] * 4,
            "cell_id": ["C0", "C1", "C2", "C3"],
            "value": [10.0, 20.0, 30.0, 40.0],
        }
    )
    levels = pd.DataFrame(
        {
            "slot": [1000, 1000, 1000, 1000],
            "cell_id": ["C0", "C1", "C2", "C3"],
            "level": [0, 0, 3, 3],
        }
    )
    build_feed_tables("nldas_hourly", observations, grid, tmp_path, levels=levels)

    zones = parquet_io.read_rows_glob(tmp_path / "feeds" / "nldas_hourly" / "zones")
    by_zone = {row["zone_id"]: row["value"] for row in zones if row["slot"] == 1000}
    assert by_zone["lv:0"] == pytest.approx((10.0 + 20.0) / 2)
    assert by_zone["lv:3"] == pytest.approx((30.0 + 40.0) / 2)


def test_feeds_attach_hot_cells(tmp_path):
    import json

    import pandas as pd

    grid = annotate_grid(_grid_frame(pd))[["cell_id", "region", "dir", "lon", "lat", "state"]]
    observations = pd.DataFrame(
        {
            "slot": [1000, 2000, 3000, 1000, 2000, 3000],
            "feature_id": ["soilm"] * 6,
            "cell_id": ["C0", "C0", "C0", "C1", "C1", "C1"],
            "value": [1.0, 2.0, 100.0, 1.0, 1.0, 1.0],
        }
    )
    build_feed_tables("nldas_hourly", observations, grid, tmp_path)
    features = parquet_io.read_rows_glob(tmp_path / "feeds" / "nldas_hourly" / "features")
    latest = next(row for row in features if row["slot"] == 3000)
    cells = json.loads(latest["hot_cells"])
    assert [cell["id"] for cell in cells] == ["C0"]
    assert cells[0]["region"] == "W"
    assert cells[0]["v"] == 100.0


def test_slots_track_region_coverage(tmp_path):
    import json

    import pandas as pd

    grid = annotate_grid(_grid_frame(pd))[["cell_id", "region", "dir"]]
    observations = pd.DataFrame(
        {
            "slot": [1000, 1000, 1000, 1000, 2000, 2000, 2000, 2000],
            "feature_id": ["soilm"] * 8,
            "cell_id": ["C0", "C1", "C2", "C3"] * 2,
            "value": [1.0, 2.0, None, 4.0, 2.0, 4.0, 6.0, 8.0],
        }
    )
    build_feed_tables("nldas_hourly", observations, grid, tmp_path)

    slots = {
        row["slot"]: row
        for row in parquet_io.read_rows_glob(tmp_path / "feeds" / "nldas_hourly" / "slots")
    }
    # Coverage is cell-based: slot 1000 is missing C2, so 3/4 cells reported.
    assert slots[1000]["rows"] == 3
    assert slots[1000]["expected_rows"] == 4
    assert slots[2000]["rows"] == 4

    region_c2 = grid.set_index("cell_id").loc["C2", "region"]
    first = json.loads(slots[1000]["region_rows"])
    second = json.loads(slots[2000]["region_rows"])
    assert first[region_c2] == [0, 1]
    assert second[region_c2] == [1, 1]
    assert sum(expected for _got, expected in first.values()) == 4


def test_global_feeds_have_no_region_rows(tmp_path):
    import pandas as pd

    grid = annotate_grid(_grid_frame(pd))[["cell_id", "region"]]
    observations = pd.DataFrame(
        {
            "slot": [1000, 1000, 1000],
            "feature_id": ["pna", "nao", "ao"],
            "cell_id": ["CONUS"] * 3,
            "value": [1.0, 2.0, 3.0],
        }
    )
    build_feed_tables("noaa_tele", observations, grid, tmp_path)

    slots = parquet_io.read_rows_glob(tmp_path / "feeds" / "noaa_tele" / "slots")
    assert slots[0]["rows"] == 3
    assert slots[0]["expected_rows"] == 3
    assert slots[0]["region_rows"] == "{}"
