"""USGS gage serving table (``serving/usgs/stations``)."""

from __future__ import annotations

import pytest

pytest.importorskip("pandas")
pytest.importorskip("pyarrow")

from climate_platform.serving.parquet_io import read_rows  # noqa: E402
from climate_platform.serving.usgs_stations import build_usgs_stations  # noqa: E402


def _setup(tmp_path):
    import pandas as pd

    silver = tmp_path / "silver"
    silver.mkdir()
    pd.DataFrame({"site_id": ["A", "B"], "lon": [-100.0, -90.0], "lat": [40.0, 35.0]}).to_parquet(
        silver / "stations.parquet", index=False
    )
    pd.DataFrame({"site_id": ["A", "B"], "grid_id": ["C0", "C1"]}).to_parquet(
        silver / "station_grid.parquet", index=False
    )

    weekly = tmp_path / "weekly" / "station_weekly" / "year=2022"
    weekly.mkdir(parents=True)
    pd.DataFrame(
        {
            "site_id": ["A", "B"],
            "week_date": ["2022-05-03", "2022-05-03"],
            "p7": [12.0, None],
            "p14": [15.0, None],
            "p28": [20.0, None],
            "n_days28": [28, 5],
        }
    ).to_parquet(weekly / "sites.parquet", index=False)

    out = tmp_path / "serving"
    (out / "grid").mkdir(parents=True)
    pd.DataFrame(
        {"cell_id": ["C0", "C1"], "region": ["WNC", "S"], "corn": [True, False]}
    ).to_parquet(out / "grid" / "reference.parquet", index=False)
    return silver, tmp_path / "weekly", out


def test_build_usgs_stations_joins_latest_week(tmp_path):
    silver, weekly, out = _setup(tmp_path)

    report = build_usgs_stations(
        silver_run=silver,
        weekly_run=weekly,
        output_root=out,
        grid_path=out / "grid" / "reference.parquet",
        log=lambda *_: None,
    )

    assert report["date"] == "2022-05-03"
    assert report["stations"] == 2
    rows = read_rows(out / "usgs" / "stations" / "date=2022-05-03" / "data.parquet")
    by_id = {row["station_id"]: row for row in rows}
    assert by_id["A"]["today"] == "ok"
    assert by_id["A"]["region"] == "WNC"
    assert by_id["A"]["corn"] is True
    assert by_id["A"]["p7"] == 12.0
    assert by_id["A"]["missing30"] == 2
    assert by_id["B"]["today"] == "na"
    assert by_id["B"]["region"] == "S"
    assert by_id["B"]["missing30"] == 25
    assert (out / "usgs" / "stations" / "date=2022-05-03" / "manifest.json").is_file()
