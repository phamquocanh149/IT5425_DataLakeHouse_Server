"""Extract long ``(slot, feature_id, cell_id, value)`` observations from Silver/Gold.

This is the input contract for :func:`climate_platform.serving.feeds.build_feed_tables`.
Each extractor reads one already-normalised artifact and reshapes it to the long form the
batch aggregator expects, so the five dashboard feeds share a single aggregation engine.

Global indicators (NOAA teleconnection/ENSO) are not per grid cell; they are carried on a
single synthetic cell id (``CONUS``) which yields only the ``all`` zone, matching the
dashboard contract (``byZone`` is empty for national indices).
"""

from __future__ import annotations

from pathlib import Path

from climate_platform.serving.nldas_hourly import FEATURES as NLDAS_FEATURES
from climate_platform.serving.parquet_io import _require_pandas, read_rows_glob

GLOBAL_CELL = "CONUS"

USDM_FEATURES = ("drought", "d2plus")
USGS_FEATURES = {"p7": "percFlow7day", "p14": "percFlow14day", "p28": "percFlow28day"}
NOAA_TELE_FEATURES = ("pna", "nao", "ao")
NOAA_ENSO_FEATURES = ("enso", "enso14", "enso28", "enso84")


def _epoch_ms(series):
    pd = _require_pandas()
    # ``astype("int64")`` on a datetime series is in the dtype's own unit, not always
    # nanoseconds (pandas >= 2 can resolve to us/ms/s), so normalise to ns explicitly
    # before dividing. Otherwise the slot lands 1000x too small (~1970) and the
    # dashboard cannot align the batch with its scheduled slot.
    stamp = pd.to_datetime(series, utc=True)
    naive_utc = stamp.dt.tz_convert("UTC").dt.tz_localize(None)
    return naive_utc.astype("datetime64[ns]").astype("int64") // 1_000_000


def _long(frame, value_columns, *, slot_column="slot", cell_column="cell_id"):
    _require_pandas()
    keep = [slot_column, cell_column, *value_columns]
    missing = [column for column in keep if column not in frame.columns]
    if missing:
        raise ValueError(f"Observations source missing columns: {missing}")
    melted = frame[keep].melt(
        id_vars=[slot_column, cell_column],
        value_vars=list(value_columns),
        var_name="feature_id",
        value_name="value",
    )
    return melted.rename(columns={slot_column: "slot", cell_column: "cell_id"})[
        ["slot", "feature_id", "cell_id", "value"]
    ]


def nldas_hourly_observations(
    silver_root: str | Path, *, start: str | None = None, end: str | None = None
):
    """Read ``silver/nldas/hourly/product=*/date=/hour=/data.parquet`` into long form."""
    pd = _require_pandas()
    base = Path(silver_root) / "hourly"
    frames = []
    for path in sorted(base.glob("product=*/date=*/hour=*/data.parquet")):
        day = path.parent.parent.name.split("=", 1)[1]
        if start is not None and day < start:
            continue
        if end is not None and day > end:
            continue
        frames.append(pd.read_parquet(path))
    if not frames:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    frame = frames[0]
    for extra in frames[1:]:
        shared = [
            column for column in extra.columns if column not in frame.columns or column == "grid_id"
        ]
        frame = frame.merge(extra[shared], on="grid_id", how="outer")
    frame = frame.rename(columns={"grid_id": "cell_id"})
    return _long(frame, [name for name in NLDAS_FEATURES if name in frame.columns])


def nldas_weekly_observations(
    gold_root: str | Path, *, start: str | None = None, end: str | None = None
):
    """Read the weekly NLDAS Gold products into long form.

    The current NLDAS medallion aggregates each week into a wide
    ``gold/<PRODUCT>/year=*/data.parquet`` table (one row per ``(grid_id, week_date)``), so the
    serving layer no longer has the legacy hourly ``silver/hourly/product=/date=/hour=`` tree to
    read. This joins the FORA (``apcp``/``pevap``) and NOAH (10 variables) weekly products and
    reshapes them to the ``(slot, feature_id, cell_id, value)`` contract the shared feed
    aggregator expects.
    """
    pd = _require_pandas()
    base = Path(gold_root)
    merged = None
    for product in ("FORA", "NOAH"):
        frames = [
            pd.read_parquet(path) for path in sorted(base.glob(f"{product}/year=*/data.parquet"))
        ]
        if not frames:
            continue
        product_frame = pd.concat(frames, ignore_index=True)
        if start is not None or end is not None:
            week = pd.to_datetime(product_frame["week_date"])
            if start is not None:
                product_frame = product_frame[week >= pd.Timestamp(start)]
            if end is not None:
                product_frame = product_frame[week <= pd.Timestamp(end)]
        columns = [name for name in NLDAS_FEATURES if name in product_frame.columns]
        product_frame = product_frame[["grid_id", "week_date", *columns]]
        if merged is None:
            merged = product_frame
        else:
            merged = merged.merge(product_frame, on=["grid_id", "week_date"], how="outer")
    if merged is None or merged.empty:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    merged = merged.rename(columns={"grid_id": "cell_id"})
    merged["slot"] = _epoch_ms(merged["week_date"])
    return _long(merged, [name for name in NLDAS_FEATURES if name in merged.columns])


def usdm_observations(history_rows):
    """Build drought (level 0..5) and d2plus (share %) observations from USDM history rows."""
    pd = _require_pandas()
    if not history_rows:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    frame = pd.DataFrame(history_rows)
    frame["slot"] = _epoch_ms(frame["week_date"])
    frame["drought"] = frame["level"].astype(float)
    frame["d2plus"] = (frame["level"] >= 3).astype(float) * 100.0
    return _long(frame, list(USDM_FEATURES))


def usgs_frame_observations(frame):
    """Build percFlow7/14/28 observations from a ``grid_weekly`` DataFrame.

    Takes the frame directly so callers can read only the five columns the feed needs; the
    Gold ``grid_weekly`` table is wide (48 columns) and materialising it whole is what made
    the old row-based read exceed memory.
    """
    pd = _require_pandas()
    if frame is None or frame.empty:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    frame = frame.rename(columns={"grid_id": "cell_id"})
    frame["slot"] = _epoch_ms(frame["week_date"])
    value_columns = {
        source: target for source, target in USGS_FEATURES.items() if source in frame.columns
    }
    frame = frame.rename(columns=value_columns)
    return _long(frame, list(value_columns.values()), cell_column="cell_id")


def usgs_observations(grid_weekly_rows):
    """Build percFlow7/14/28 observations from ``grid_weekly`` rows (grid_id/week_date/p*)."""
    pd = _require_pandas()
    if not grid_weekly_rows:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    return usgs_frame_observations(pd.DataFrame(grid_weekly_rows))


def noaa_tele_observations(climate_daily_rows):
    """Build daily pna/nao/ao observations on the synthetic global cell."""
    pd = _require_pandas()
    if not climate_daily_rows:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    frame = pd.DataFrame(climate_daily_rows)
    frame["slot"] = _epoch_ms(frame["date"])
    frame["cell_id"] = GLOBAL_CELL
    return _long(frame, [name for name in NOAA_TELE_FEATURES if name in frame.columns])


def noaa_enso_observations(climate_weekly_rows):
    """Build weekly enso/14/28/84 observations on the synthetic global cell."""
    pd = _require_pandas()
    if not climate_weekly_rows:
        return pd.DataFrame(columns=["slot", "feature_id", "cell_id", "value"])
    frame = pd.DataFrame(climate_weekly_rows)
    frame["slot"] = _epoch_ms(frame["week_date"])
    frame["cell_id"] = GLOBAL_CELL
    return _long(frame, [name for name in NOAA_ENSO_FEATURES if name in frame.columns])


def read_table(path: str | Path) -> list[dict]:
    """Read a single Parquet file as rows (``[]`` when absent)."""
    from climate_platform.serving.parquet_io import read_rows

    return read_rows(path)


def read_tree(directory: str | Path, columns=None) -> list[dict]:
    """Read every Parquet file under ``directory`` as rows (optionally projected)."""
    return read_rows_glob(directory, columns=columns)
