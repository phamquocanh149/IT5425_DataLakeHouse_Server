"""Build the ``serving/usgs/stations`` table the dashboard reads for the "Trạm đo" layer.

One job: join the latest USGS weekly station percentiles with station coordinates and the
canonical region/corn labels, then write ``usgs/stations/date=<latest>/data.parquet`` plus a
manifest. This is the gage side of ``GET /api/spatial`` (``gages``); without it the endpoint
still works but returns no stations.

Inputs are the run directories of the USGS medallion (not the whole layer root):

- ``silver_run/stations.parquet`` (``site_id, lon, lat``)
- ``silver_run/station_grid.parquet`` (``site_id, grid_id``)
- ``weekly_run/station_weekly/year=*/*.parquet`` (``site_id, week_date, p7, p14, p28, n_days28``)
- ``grid_path`` (serving ``grid/reference.parquet``: ``cell_id, region, corn``), optional
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.serving.manifest import write_manifest
from climate_platform.serving.parquet_io import _require_pandas, read_frame_glob, read_rows
from climate_platform.serving.paths import usgs_stations_path

WEEKLY_COLUMNS = ["site_id", "week_date", "p7", "p14", "p28", "n_days28"]


def _latest_weekly_frame(weekly_run: Path):
    pd = _require_pandas()
    base = weekly_run / "station_weekly"
    if not base.is_dir():
        return pd.DataFrame()
    year_dirs = sorted(path for path in base.glob("year=*") if path.is_dir())
    if not year_dirs:
        return pd.DataFrame()
    # Read the latest year as one projected Arrow scan instead of ~10k per-file DataFrames.
    return read_frame_glob(year_dirs[-1], columns=WEEKLY_COLUMNS)


def build_usgs_stations(
    *,
    silver_run,
    weekly_run,
    output_root,
    grid_path=None,
    day: str | None = None,
    days: int = 30,
    log=print,
) -> dict:
    """Write ``usgs/stations/date=<day>/data.parquet``; return a small report."""
    pd = _require_pandas()
    silver = Path(silver_run)
    stations = pd.read_parquet(silver / "stations.parquet")
    if stations.empty:
        raise ValueError(f"USGS silver stations table is empty: {silver}")

    weekly = _latest_weekly_frame(Path(weekly_run))
    if weekly.empty:
        raise ValueError(f"USGS weekly station_weekly has no rows: {weekly_run}")
    week_date = day or str(pd.to_datetime(weekly["week_date"]).max().date())
    latest = weekly[pd.to_datetime(weekly["week_date"]).dt.date.astype(str) == week_date].copy()

    renamed = stations.rename(columns={"site_id": "station_id"})
    keep = [column for column in ("station_id", "lon", "lat") if column in renamed.columns]
    frame = renamed[keep].copy()

    alignment = silver / "station_grid.parquet"
    region_by_cell = {}
    corn_by_cell = {}
    if grid_path and Path(grid_path).is_file():
        for row in read_rows(grid_path):
            region_by_cell[row.get("cell_id")] = row.get("region")
            corn_by_cell[row.get("cell_id")] = bool(row.get("corn"))
    grid_by_site = {}
    if alignment.is_file():
        grid_by_site = dict(
            pd.read_parquet(alignment)[["site_id", "grid_id"]].itertuples(index=False, name=None)
        )

    percentiles = latest.rename(columns={"site_id": "station_id"}).set_index("station_id")
    rows = []
    for record in frame.itertuples(index=False):
        site = record.station_id
        source = percentiles.loc[site] if site in percentiles.index else None
        cell = grid_by_site.get(site)
        p7 = _value(source, "p7")
        n28 = _value(source, "n_days28")
        rows.append(
            {
                "station_id": site,
                "lon": record.lon,
                "lat": record.lat,
                "region": region_by_cell.get(cell),
                "corn": corn_by_cell.get(cell, False),
                "today": "ok" if p7 is not None else "na",
                "missing30": max(0, int(days - n28)) if n28 is not None else 0,
                "days": days,
                "p7": p7,
                "p14": _value(source, "p14"),
                "p28": _value(source, "p28"),
            }
        )

    out = pd.DataFrame(rows)
    target = usgs_stations_path(week_date, root=output_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    out.to_parquet(target, index=False)
    write_manifest(
        target.parent,
        source="usgs",
        dataset="stations",
        rows=int(len(out)),
        extra={"date": week_date, "with_values": int(out["today"].eq("ok").sum())},
    )
    log(f"[serving-usgs-stations] {week_date}: {len(out)} stations")
    return {"date": week_date, "stations": int(len(out)), "path": str(target)}


def _value(row, column):
    if row is None or column not in row.index:
        return None
    value = row[column]
    if value is None:
        return None
    try:
        if value != value:  # NaN
            return None
    except (TypeError, ValueError):
        return None
    return float(value)
