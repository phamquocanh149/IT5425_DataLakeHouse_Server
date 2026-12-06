"""Batch summary + feature/zone aggregates for ``/api/batches`` and ``/api/status``.

Input is a long ``observations`` frame (``slot`` epoch-ms, ``feature_id``, ``cell_id``,
``value``) plus the annotated grid. Output is the three serving tables per feed:

- ``feeds/<feed>/slots/year=*/data.parquet``   — one row per slot (batch summary)
- ``feeds/<feed>/features/year=*/data.parquet`` — one row per (slot, feature)
- ``feeds/<feed>/zones/year=*/data.parquet``    — one row per (slot, feature, zone)

Climatology ``mu``/``sd`` is leak-safe: an explicit baseline frame wins, otherwise it is the
expanding mean/std of *prior* slots (the current slot is never used to normalise itself).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from climate_platform.serving.parquet_io import _require_pandas, write_frame
from climate_platform.serving.paths import feed_path, serving_root

FEED_DATASETS = {
    "usdm_weekly": "usdm",
    "nldas_hourly": "nldas",
    "usgs_daily": "usgs",
    "noaa_tele": "noaa",
    "noaa_enso": "noaa",
}

# NOAA teleconnection/ENSO are global indices carried on one synthetic cell, so they have no
# region split (the dashboard shows "–" for their regional coverage). Every other feed is
# aggregated per NOAA climate region.
GLOBAL_FEEDS = frozenset({"noaa_tele", "noaa_enso"})

SLOT_COLUMNS = [
    "batch_id",
    "feed_id",
    "dataset_id",
    "slot",
    "started_at",
    "arrived_at",
    "latency_min",
    "rows",
    "expected_rows",
    "region_rows",
    "columns",
    "checksum",
    "duplicate",
    "status",
    "usdm_week",
]
FEATURE_COLUMNS = [
    "slot",
    "feature_id",
    "mean",
    "mu",
    "sd",
    "null_rate",
    "z",
    "vmin",
    "vmax",
    "hot_cells",
]
ZONE_COLUMNS = ["slot", "feature_id", "zone_id", "value", "expected", "sd"]
HOT_CELL_Z = 4.0
HOT_CELL_LIMIT = 50


def _year(series):
    pd = _require_pandas()
    return pd.to_datetime(series, unit="ms", utc=True).dt.year


def _scalar(value):
    """JSON-safe scalar (numpy scalars -> Python, NaN/NA -> None)."""
    if value is None:
        return None
    if hasattr(value, "item"):
        value = value.item()
    try:
        if value != value:
            return None
    except (TypeError, ValueError):
        return None
    return value


def _hot_cells_by_slot(observations) -> dict:
    """Per-(slot, feature) cells whose value deviates >4 sd from their own prior slots."""
    _require_pandas()
    if observations.empty:
        return {}
    frame = observations.sort_values(["feature_id", "cell_id", "slot"]).copy()
    grouped = frame.groupby(["feature_id", "cell_id"], sort=False)["value"]
    prior_mean = grouped.transform(lambda series: series.shift(1).expanding().mean())
    prior_std = grouped.transform(lambda series: series.shift(1).expanding().std())
    z = (frame["value"] - prior_mean) / prior_std.where(prior_std != 0)
    hot = frame[z.abs() > HOT_CELL_Z].copy()
    if hot.empty:
        return {}
    hot["abs_z"] = z.loc[hot.index].abs()
    result = {}
    for (slot, feature_id), group in hot.groupby(["slot", "feature_id"], sort=False):
        cells = []
        for row in group.sort_values("abs_z", ascending=False).head(HOT_CELL_LIMIT).itertuples():
            cells.append(
                {
                    "id": str(row.cell_id),
                    "lon": _scalar(getattr(row, "lon", None)),
                    "lat": _scalar(getattr(row, "lat", None)),
                    "region": _scalar(getattr(row, "region", None)),
                    "state": _scalar(getattr(row, "state", None)),
                    "v": _scalar(row.value),
                }
            )
        result[(slot, feature_id)] = json.dumps(cells)
    return result


def _feature_stats(observations, baseline=None):
    pd = _require_pandas()
    grouped = observations.groupby(["slot", "feature_id"], dropna=False)
    stats = grouped["value"].agg(["mean", "min", "max", "count"]).reset_index()
    stats = stats.rename(columns={"min": "vmin", "max": "vmax"})
    totals = grouped["cell_id"].nunique().reset_index(name="total")
    stats = stats.merge(totals, on=["slot", "feature_id"], how="left")
    stats["null_rate"] = 1 - stats["count"] / stats["total"].replace(0, pd.NA)

    if baseline is not None:
        stats = stats.merge(baseline[["feature_id", "mu", "sd"]], on="feature_id", how="left")
    else:
        stats = stats.sort_values(["feature_id", "slot"]).reset_index(drop=True)
        stats["mu"] = stats.groupby("feature_id")["mean"].transform(
            lambda series: series.shift(1).expanding().mean()
        )
        stats["sd"] = stats.groupby("feature_id")["mean"].transform(
            lambda series: series.shift(1).expanding().std()
        )
    denominator = stats["sd"].where(stats["sd"] != 0)
    stats["z"] = (stats["mean"] - stats["mu"]) / denominator
    hot_cells = _hot_cells_by_slot(observations)
    stats["hot_cells"] = [
        hot_cells.get((slot, feature_id))
        for slot, feature_id in zip(stats["slot"], stats["feature_id"])
    ]
    return stats[FEATURE_COLUMNS]


def _zone_frame(observations, label_column, prefix, features):
    pd = _require_pandas()
    if label_column not in observations.columns:
        return pd.DataFrame(columns=ZONE_COLUMNS)
    grouped = observations.dropna(subset=[label_column]).groupby(
        ["slot", "feature_id", label_column], dropna=False
    )
    frame = grouped["value"].agg(value="mean").reset_index()
    frame["zone_id"] = prefix + frame[label_column].astype(str)
    frame = frame.merge(
        features[["slot", "feature_id", "mu", "sd"]], on=["slot", "feature_id"], how="left"
    )
    frame["expected"] = frame["mu"]
    return frame[ZONE_COLUMNS]


def _all_zone(observations, features):
    _require_pandas()
    grouped = observations.groupby(["slot", "feature_id"])
    frame = grouped["value"].agg(value="mean").reset_index()
    frame["zone_id"] = "all"
    frame = frame.merge(
        features[["slot", "feature_id", "mu", "sd"]], on=["slot", "feature_id"], how="left"
    )
    frame["expected"] = frame["mu"]
    return frame[ZONE_COLUMNS]


def _expected_cells_by_region(grid):
    """Map each NOAA region to the number of reference cells it contains.

    ``expected`` coverage is measured in cells (not feature rows) so it matches the dashboard
    contract: ``regionRows[region] = [received_cells, expected_cells]``. Cells with no region
    mapping are bucketed as ``UNMAPPED``; the monitor API filters that key out.
    """
    _require_pandas()
    if grid is None or "region" not in getattr(grid, "columns", []):
        return {}
    cells = grid.loc[:, ["cell_id", "region"]].drop_duplicates()
    regions = cells["region"].fillna("UNMAPPED").astype(str)
    return {str(region): int(count) for region, count in regions.value_counts().items()}


def _region_rows_by_slot(valid, expected_by_region):
    """Build ``{slot: json({region: [received, expected]})}`` for region-split feeds."""
    _require_pandas()
    if not expected_by_region or valid.empty:
        return {}
    cells = valid.loc[:, ["slot", "cell_id", "region"]].drop_duplicates(subset=["slot", "cell_id"])
    cells = cells.assign(region=cells["region"].fillna("UNMAPPED").astype(str))
    grouped = cells.groupby(["slot", "region"])["cell_id"].nunique()
    per_slot: dict[int, dict[str, int]] = {}
    for (slot, region), count in grouped.items():
        per_slot.setdefault(slot, {})[str(region)] = int(count)
    return {
        slot: json.dumps(
            {
                region: [got.get(region, 0), expected]
                for region, expected in expected_by_region.items()
            },
            sort_keys=True,
        )
        for slot, got in per_slot.items()
    }


def _slots_frame(feed_id, observations, grid, slots):
    _require_pandas()
    if slots is not None:
        frame = slots.copy()
        for column in SLOT_COLUMNS:
            if column not in frame.columns:
                frame[column] = None
        frame["feed_id"] = feed_id
        frame["dataset_id"] = frame["dataset_id"].fillna(FEED_DATASETS.get(feed_id))
        return frame[SLOT_COLUMNS]

    valid = observations.dropna(subset=["value"])
    if feed_id in GLOBAL_FEEDS:
        # Global indices: one value per feature, no spatial regions.
        counts = valid.groupby("slot")["feature_id"].nunique().reset_index(name="rows")
        expected_by_region: dict[str, int] = {}
        region_rows: dict[int, str] = {}
    else:
        # Coverage is the share of reference cells that reported at least one value.
        counts = (
            valid.drop_duplicates(subset=["slot", "cell_id"])
            .groupby("slot")["cell_id"]
            .nunique()
            .reset_index(name="rows")
        )
        expected_by_region = _expected_cells_by_region(grid)
        region_rows = _region_rows_by_slot(valid, expected_by_region)

    frame = counts.copy()
    frame["batch_id"] = frame["slot"].map(lambda value: f"B{int(value)}")
    frame["feed_id"] = feed_id
    frame["dataset_id"] = FEED_DATASETS.get(feed_id)
    frame["started_at"] = frame["slot"]
    frame["arrived_at"] = frame["slot"]
    frame["latency_min"] = 0.0
    expected_total = int(sum(expected_by_region.values()))
    frame["expected_rows"] = expected_total if expected_total else frame["rows"]
    frame["region_rows"] = frame["slot"].map(lambda value: region_rows.get(value, "{}"))
    frame["columns"] = json.dumps([])
    frame["checksum"] = None
    frame["duplicate"] = False
    frame["status"] = "complete"
    frame["usdm_week"] = None
    return frame[SLOT_COLUMNS]


def build_feed_tables(
    feed_id: str,
    observations,
    grid,
    output_root: str | Path,
    *,
    slots=None,
    baseline=None,
    levels=None,
) -> dict:
    """Build slots/features/zones Parquet tables for one feed; returns written paths."""
    pd = _require_pandas()
    required = {"slot", "feature_id", "cell_id", "value"}
    if not required <= set(observations.columns):
        raise ValueError(
            f"Observations missing columns: {sorted(required - set(observations.columns))}"
        )

    frame = observations.merge(
        grid[
            [
                col
                for col in ("cell_id", "region", "dir", "lon", "lat", "state")
                if col in grid.columns
            ]
        ],
        on="cell_id",
        how="left",
    )
    if levels is not None:
        frame = frame.merge(
            levels[["slot", "cell_id", "level"]], on=["slot", "cell_id"], how="left"
        )

    features = _feature_stats(frame, baseline=baseline)
    zone_frames = [
        _all_zone(frame, features),
        _zone_frame(frame, "dir", "dir:", features),
        _zone_frame(frame, "region", "rg:", features),
    ]
    if levels is not None:
        zone_frames.append(_zone_frame(frame, "level", "lv:", features))
    zones = pd.concat([z for z in zone_frames if len(z)], ignore_index=True)
    slot_table = _slots_frame(feed_id, frame, grid, slots)

    # Replace, don't merge: a feed rebuild recomputes every slot from Silver/Gold, so any
    # existing table partitions are stale. Without this an incremental (seeded) build leaves
    # orphan ``year=`` partitions behind — e.g. old ``year=1970`` dirs when a slot unit fix
    # moves slots from seconds to epoch-ms — and ``/api/batches`` then reads both.
    feed_dir = serving_root(output_root) / "feeds" / feed_id
    for table in ("slots", "features", "zones"):
        shutil.rmtree(feed_dir / table, ignore_errors=True)

    written = {"slots": [], "features": [], "zones": []}
    for table, data in (("slots", slot_table), ("features", features), ("zones", zones)):
        if data.empty:
            continue
        data = data.copy()
        data["year"] = _year(data["slot"])
        for year, group in data.groupby("year"):
            target = feed_path(feed_id, table, int(year), root=output_root)
            write_frame(group.drop(columns=["year"]), target)
            written[table].append(str(target))

    # Every serving artifact carries a manifest (BUCKET_DESIGN.MD section 9) so the
    # dashboard can audit which slot/feature/zone tables one build produced.
    _write_feed_manifest(feed_id, output_root, slot_table, features, zones, baseline)
    return {
        "feed_id": feed_id,
        "slots": len(slot_table),
        "features": len(features),
        "zones": len(zones),
        "paths": written,
    }


def _write_feed_manifest(feed_id, output_root, slot_table, features, zones, baseline):
    from climate_platform.serving.manifest import write_manifest
    from climate_platform.serving.paths import serving_root

    directory = Path(serving_root(output_root)) / "feeds" / feed_id
    directory.mkdir(parents=True, exist_ok=True)
    schema = []
    for column in FEATURE_COLUMNS:
        schema.append(
            {
                "name": column,
                "type": "string" if column in ("feature_id", "hot_cells") else "number",
            }
        )
    write_manifest(
        directory,
        source=FEED_DATASETS.get(feed_id, feed_id),
        dataset=feed_id,
        rows=int(len(features)),
        schema=schema,
        extra={
            "slots": int(len(slot_table)),
            "zones": int(len(zones)),
            "baseline": baseline if baseline is None else "explicit",
            "baseline_window": None if baseline is None else {"note": "explicit baseline frame"},
        },
    )
