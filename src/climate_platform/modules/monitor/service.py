"""Read-only service backing the monitoring dashboard ``/api/*`` contract.

Reads the local serving layer (a Docker volume shared with the Dagster workers) and shapes it to the
dashboard contract (``monitor-ui/README.md``): camelCase cell/gage fields, ``Batch`` objects
with ``features``/``byZone``/``flags``, ``{now, running, nextSlot}`` status, and a multi-hour
region outlook. Parquet access is lazy: if the optional scientific stack is missing the read
helpers raise ``RuntimeError`` and the controller maps that to ``503``. JSON catalog reads
always work.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.medallion.io import read_json
from climate_platform.modules.monitor import rules
from climate_platform.serving import paths as serving_paths
from climate_platform.serving.catalog import default_catalog, feeds as catalog_feeds
from climate_platform.serving.parquet_io import read_rows, read_rows_glob

_CADENCE_SECONDS = {"hourly": 3600, "daily": 86400, "weekly": 604800}


def _root(root=None):
    return serving_paths.serving_root(root)


def _frozen_root(root=None):
    """Resolve the active serving version once so a mid-request swap cannot mix versions.

    A resolved version directory carries no ``current`` pointer, so passing it back through
    :func:`_root` is a no-op and every sub-read in one request sees the same snapshot.
    """
    return _root(root)


def _epoch_ms(day: str, hour: int = 0) -> int:
    stamp = datetime.strptime(day, "%Y-%m-%d").replace(hour=hour, tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000)


def _cadence_seconds(feed) -> int:
    return int(feed.get("cadenceSeconds") or _CADENCE_SECONDS.get(feed.get("cadence"), 0))


def catalog(root=None) -> dict:
    root = _frozen_root(root)
    path = serving_paths.catalog_path("v1", root=root)
    if Path(path).exists():
        return read_json(path)
    return default_catalog()


def _feed_rows(feed_id, table, root=None):
    directory = _root(root) / "feeds" / feed_id / table
    return read_rows_glob(directory)


def _group(rows, key):
    grouped = {}
    for row in rows:
        grouped.setdefault(row[key], []).append(row)
    return grouped


def _batch(slot_row, features_by_slot, zones_by_slot):
    slot = slot_row["slot"]
    features = {}
    for feature in features_by_slot.get(slot, []):
        feature_id = feature["feature_id"]
        hot = feature.get("hot_cells")
        features[feature_id] = {
            "mean": feature.get("mean"),
            "mu": feature.get("mu"),
            "sd": feature.get("sd"),
            "nullRate": feature.get("null_rate"),
            "z": feature.get("z"),
            "min": feature.get("vmin"),
            "max": feature.get("vmax"),
            "byZone": {},
            "hotCells": json.loads(hot) if hot else [],
        }
    for zone in zones_by_slot.get(slot, []):
        entry = features.setdefault(zone["feature_id"], {"byZone": {}})
        entry.setdefault("byZone", {})[zone["zone_id"]] = [
            zone.get("value"),
            zone.get("expected"),
            zone.get("sd"),
        ]
    feed_id = slot_row.get("feed_id")
    flags = rules.slot_flags(feed_id, slot_row, features_by_slot.get(slot, []))
    return {
        "id": slot_row.get("batch_id"),
        "feedId": feed_id,
        "datasetId": slot_row.get("dataset_id"),
        "slot": slot,
        "startedAt": slot_row.get("started_at"),
        "arrivedAt": slot_row.get("arrived_at"),
        "latencyMin": slot_row.get("latency_min"),
        "rows": slot_row.get("rows"),
        "expectedRows": slot_row.get("expected_rows"),
        "regionRows": json.loads(slot_row.get("region_rows") or "{}"),
        "columns": json.loads(slot_row.get("columns") or "[]"),
        "features": features,
        "extra": {},
        "checksum": slot_row.get("checksum"),
        "duplicate": bool(slot_row.get("duplicate")),
        "flags": flags,
    }


def _feed_batches(feed_id, *, from_ms=None, to_ms=None, limit=2000, root=None) -> list[dict]:
    slots = _feed_rows(feed_id, "slots", root)
    if from_ms is not None:
        slots = [row for row in slots if row["slot"] >= from_ms]
    if to_ms is not None:
        slots = [row for row in slots if row["slot"] <= to_ms]
    slots = sorted(slots, key=lambda row: row["slot"])[-limit:]
    features_by_slot = _group(_feed_rows(feed_id, "features", root), "slot")
    zones_by_slot = _group(_feed_rows(feed_id, "zones", root), "slot")
    return [_batch(row, features_by_slot, zones_by_slot) for row in slots]


def batches(feed_id=None, *, from_ms=None, to_ms=None, limit=2000, root=None) -> list[dict]:
    """Return batches for one feed, or every catalog feed when ``feed_id`` is omitted.

    ``limit`` applies per feed so one busy feed cannot hide the others. The dashboard calls
    ``/api/batches`` without a feed filter on its initial load.
    """
    root = _frozen_root(root)
    if feed_id:
        return _feed_batches(feed_id, from_ms=from_ms, to_ms=to_ms, limit=limit, root=root)
    rows: list[dict] = []
    for feed in _catalog_feeds(catalog(root)):
        rows.extend(_feed_batches(feed["id"], from_ms=from_ms, to_ms=to_ms, limit=limit, root=root))
    return rows


def _catalog_feeds(data) -> list[dict]:
    """Flatten nested ``datasets[].feeds`` (current) or accept a legacy flat list."""
    flattened = []
    for dataset in data.get("datasets", []):
        if "feeds" in dataset:
            for feed in dataset["feeds"]:
                flattened.append({**feed, "datasetId": dataset.get("id")})
        elif "feedId" in dataset:
            flattened.append({**dataset, "id": dataset.get("id") or dataset["feedId"]})
    return flattened or catalog_feeds()


def status(*, root=None) -> dict:
    root = _frozen_root(root)
    now = int(time.time() * 1000)
    feeds = []
    next_slots = {}
    for feed in _catalog_feeds(catalog(root)):
        feed_id = feed["id"]
        try:
            slots = _feed_rows(feed_id, "slots", root)
        except RuntimeError:
            slots = []
        latest = max((row["slot"] for row in slots), default=None)
        cadence_ms = _cadence_seconds(feed) * 1000
        next_slot = latest + cadence_ms if latest is not None else None
        next_slots[feed_id] = next_slot
        feeds.append(
            {
                "feedId": feed_id,
                "datasetId": feed.get("datasetId"),
                "cadenceSeconds": _cadence_seconds(feed),
                "latestSlot": latest,
                "nextSlot": next_slot,
                "batches": len(slots),
            }
        )
    return {"now": now, "feeds": feeds, "running": [], "nextSlot": next_slots}


def _cell_files(root=None):
    base = _root(root) / "nldas" / "hourly"
    files = []
    if base.exists():
        for path in sorted(base.glob("date=*/hour=*/cells.parquet")):
            day = path.parent.parent.name.split("=", 1)[1]
            hour = int(path.parent.name.split("=", 1)[1])
            files.append((day, hour, path))
    return files


def _latest_cells(root=None, at_ms=None):
    files = _cell_files(root)
    if not files:
        return (None, None), []
    if at_ms is None:
        day, hour, path = files[-1]
    else:
        candidates = [item for item in files if _epoch_ms(item[0], item[1]) <= at_ms]
        day, hour, path = candidates[-1] if candidates else files[-1]
    return (day, hour), read_rows(path)


def _cell(row) -> dict:
    """Map one serving cells row to the dashboard ``Cell`` contract (camelCase)."""
    payload = {
        "id": row.get("cell_id"),
        "lon": row.get("lon"),
        "lat": row.get("lat"),
        "state": row.get("state"),
        "region": row.get("region"),
        "dir": row.get("dir"),
        "corn": bool(row.get("corn")),
        "level": row.get("usdm_level"),
        "prevLevel": row.get("prev_usdm_level"),
        "soilZ": row.get("soil_z"),
        "nldasCoverage": row.get("nldas_coverage"),
    }
    # Keep the raw feature values too (useful for drill-down); they never shadow contract keys.
    for key, value in row.items():
        if key not in payload and key not in _RAW_CELL_KEYS:
            payload.setdefault(key, value)
    return payload


_RAW_CELL_KEYS = {
    "cell_id",
    "usdm_level",
    "prev_usdm_level",
    "soil_z",
    "nldas_coverage",
}


def _gage(row) -> dict:
    return {
        "id": row.get("station_id") or row.get("id"),
        "lon": row.get("lon"),
        "lat": row.get("lat"),
        "region": row.get("region"),
        "corn": bool(row.get("corn")),
        "today": row.get("today"),
        "missing30": row.get("missing30"),
        "days": row.get("days"),
        "p7": row.get("p7"),
        "p14": row.get("p14"),
        "p28": row.get("p28"),
    }


def spatial(*, at_ms=None, root=None) -> dict:
    root = _frozen_root(root)
    (day, hour), cells = _latest_cells(root, at_ms)
    gages = []
    stations_root = _root(root) / "usgs" / "stations"
    if stations_root.exists():
        day_dirs = sorted(stations_root.glob("date=*"))
        if day_dirs:
            gages = [_gage(row) for row in read_rows(day_dirs[-1] / "data.parquet")]
    history = _usdm_weeks(root)
    usdm_slot = _epoch_ms(history[-1][0]) if history else None
    slot = _epoch_ms(day, hour) if day else None
    return {
        "at": slot,
        "usdmSlot": usdm_slot,
        "cells": [_cell(row) for row in cells],
        "gages": gages,
    }


def _usdm_weeks(root=None):
    rows = read_rows_glob(_root(root) / "usdm" / "history")
    weeks = {}
    for row in rows:
        weeks.setdefault(row["week_date"], []).append(row)
    ordered = []
    for week in sorted(weeks):
        levels = [row["level"] for row in sorted(weeks[week], key=lambda item: item["order"])]
        ordered.append((week, levels))
    return ordered


def usdm_history(*, weeks=None, root=None) -> list[dict]:
    root = _frozen_root(root)
    series = _usdm_weeks(root)
    if weeks:
        series = series[-int(weeks) :]
    return [
        {"slot": _epoch_ms(week), "weekDate": week, "levels": levels} for week, levels in series
    ]


def _recent_cell_slots(root, limit=24):
    files = _cell_files(root)[-limit:]
    return [(day, hour, read_rows(path)) for day, hour, path in files]


def outlook(region_id, *, root=None) -> dict:
    """Region outlook from the last N hourly cells (hist soil moisture + USDM level series)."""
    root = _frozen_root(root)
    recent = _recent_cell_slots(root, limit=24)
    hist = []
    usdm = []
    cells_count = 0
    at = None
    for day, hour, rows in recent:
        region_cells = [row for row in rows if row.get("region") == region_id]
        values = [row.get("soil_z") for row in region_cells if row.get("soil_z") is not None]
        levels = [
            row.get("usdm_level") for row in region_cells if row.get("usdm_level") is not None
        ]
        stamp = _epoch_ms(day, hour)
        at = stamp
        cells_count = max(cells_count, len(region_cells))
        if values:
            hist.append({"t": stamp, "v": sum(values) / len(values)})
        if levels:
            d2 = sum(1 for level in levels if level >= 3) / len(levels)
            usdm.append({"t": stamp, "v": sum(levels) / len(levels), "d2": d2})
    return {
        "regionId": region_id,
        "at": at,
        "cells": cells_count,
        "hist": hist,
        "usdm": usdm,
        "fc": [],
        "method": "serving-cells",
    }
