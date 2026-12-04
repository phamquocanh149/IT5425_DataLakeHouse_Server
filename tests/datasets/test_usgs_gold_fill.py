"""USGS Gold derivatives: filled flat table and the 20x20 local-donor tree."""

from __future__ import annotations

import pandas as pd
import pytest

from climate_platform.datasets.usgs.gold_fill import (
    LEVELS,
    WINDOWS,
    add_filled_columns,
    build_derivatives,
    local_products,
)


def _weekly_frame(donors: bool) -> pd.DataFrame:
    """A 25-cell single-column lattice; only cell ``R0`` can have HUC donors."""
    rows = []
    for index in range(25):
        row = {
            "grid_id": f"R{index}",
            "week_date": pd.Timestamp("2020-01-07"),
            "run_id": "1",
        }
        for window in WINDOWS:
            row[f"p{window}"] = None
            row[f"n_stations{window}"] = 0
            row[f"reason{window}"] = "no_valid_station"
            for level in LEVELS:
                row[f"mean_huc{level}_{window}"] = None
                row[f"idw_huc{level}_{window}"] = None
                row[f"n_donors_huc{level}_{window}"] = 0
                row[f"reason_huc{level}_{window}"] = "no_valid_donors"
        if donors and index == 0:
            row["mean_huc8_7"] = 15.0
            row["idw_huc8_7"] = 15.0
            row["n_donors_huc8_7"] = 2
            row["reason_huc8_7"] = "ok"
        rows.append(row)
    return pd.DataFrame(rows)


def _lineage_frame() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "grid_id": "R0",
                "week_date": pd.Timestamp("2020-01-07"),
                "window": 7,
                "level": 8,
                "site_ids": ["near", "far"],
                "percentiles": [10.0, 20.0],
                "distances_degrees": [2.5, 12.0],
            }
        ],
        columns=[
            "grid_id",
            "week_date",
            "window",
            "level",
            "site_ids",
            "percentiles",
            "distances_degrees",
        ],
    )


@pytest.fixture
def gold_and_silver(tmp_path):
    gold_run = tmp_path / "gold" / "medallion" / "gold" / "123"
    weekly_dir = gold_run / "grid_weekly" / "year=2020"
    lineage_dir = gold_run / "lineage" / "year=2020"
    weekly_dir.mkdir(parents=True)
    lineage_dir.mkdir(parents=True)
    _weekly_frame(donors=True).to_parquet(weekly_dir / "20200107.parquet", index=False)
    _lineage_frame().to_parquet(lineage_dir / "20200107.parquet", index=False)

    silver = tmp_path / "silver"
    silver.mkdir()
    pd.DataFrame(
        {
            "grid_id": [f"R{i}" for i in range(25)],
            "Lon": [-100.0] * 25,
            "Lat": [40.0 - 0.5 * i for i in range(25)],
        }
    ).to_parquet(silver / "grid.parquet", index=False)
    pd.DataFrame({"site_id": ["near", "far"], "grid_id": ["R5", "R24"]}).to_parquet(
        silver / "station_grid.parquet", index=False
    )
    return gold_run, silver, gold_run.parent.parent


def test_add_filled_columns_prefers_idw_then_huc_order():
    frame = _weekly_frame(donors=True)
    filled, summary = add_filled_columns(frame)
    assert filled.loc[0, "p7_filled"] == 15.0
    assert filled.loc[0, "p7_fill_method"] == "idw"
    assert filled.loc[0, "p7_fill_huc_level"] == "8"
    assert filled.loc[1, "p7_fill_method"] == "unfilled"
    assert summary["7"]["original_missing"] == 25


def test_local_products_clip_donors_to_neighborhood(gold_and_silver):
    gold_run, silver, _ = gold_and_silver
    stats, weeks = local_products(gold_run, silver)
    assert stats[("R0", pd.Timestamp("2020-01-07"), 7, 8)] == (10.0, 10.0, 1)
    assert len(weeks) == 1
    local_lineage = next(iter(weeks.values()))[1]
    assert local_lineage["level"].tolist() == [8]
    assert local_lineage["site_ids"].tolist() == [["near"]]
    assert local_lineage["percentiles"].tolist() == [[10.0]]


def test_build_derivatives_writes_flat_and_local_tree(gold_and_silver):
    gold_run, silver, medallion = gold_and_silver
    result = build_derivatives(gold_run, silver)

    flat = pd.read_parquet(medallion / "gold_filled" / "123" / "gold_with_fills.parquet")
    row = flat[flat.grid_id == "R0"].iloc[0]
    assert row["p7_filled_all_huc"] == 15.0
    assert row["p7_filled"] == 10.0
    assert row["p7_fill_method"] == "idw"
    assert row["mean_huc8_7_local20"] == 10.0
    assert row["n_donors_huc8_7_local20"] == 1
    assert (medallion / "gold_filled" / "123" / "gold_with_fills.report.json").is_file()

    local_weekly = pd.read_parquet(
        medallion / "gold_local_20x20" / "grid_weekly" / "year=2020" / "20200107.parquet"
    )
    local = local_weekly[local_weekly.grid_id == "R0"].iloc[0]
    assert local["reason_huc8_7"] == "ok_local"
    assert local["n_donors_huc8_7"] == 1
    assert local["mean_huc8_7"] == 10.0
    assert local["reason7"] == "no_valid_station"
    assert result["rows"] == 25
