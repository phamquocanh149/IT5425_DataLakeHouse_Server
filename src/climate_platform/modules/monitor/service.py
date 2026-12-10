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
import math
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from climate_platform.medallion.io import read_json
from climate_platform.modules.monitor import rules
from climate_platform.serving import paths as serving_paths
from climate_platform.serving.catalog import (
    catalog_checksum,
    default_catalog,
    feeds as catalog_feeds,
)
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


# Static catalog fields owned by ``serving/catalog.py`` (the documented single source). A
# serving snapshot written by an older build carries a stale copy of these; the dashboard API
# must not keep serving old ranges/cadence after a deploy, so it overlays them from code.
_CATALOG_CODE_FIELDS = (
    "catalog_version",
    "datasets",
    "regions",
    "levels",
    "zones",
    "directions",
    "units",
    "baseline_window",
    "grid",
)


def catalog(root=None) -> dict:
    root = _frozen_root(root)
    path = serving_paths.catalog_path("v1", root=root)
    base = default_catalog()
    if not Path(path).exists():
        return base
    stored = read_json(path)
    for key in _CATALOG_CODE_FIELDS:
        stored[key] = base[key]
    stored["checksum"] = catalog_checksum(
        {key: value for key, value in stored.items() if key != "checksum"}
    )
    return stored


def _feed_rows(feed_id, table, root=None):
    directory = _root(root) / "feeds" / feed_id / table
    return read_rows_glob(directory)


def _group(rows, key):
    grouped = {}
    for row in rows:
        grouped.setdefault(row[key], []).append(row)
    return grouped


def _batch(slot_row, features_by_slot, zones_by_slot, *, catalog_data=None):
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
            "byZone": None,
            "hotCells": json.loads(hot) if hot else [],
        }
    for zone in zones_by_slot.get(slot, []):
        entry = features.setdefault(zone["feature_id"], {"byZone": {}})
        if entry.get("byZone") is None:
            entry["byZone"] = {}
        entry["byZone"][zone["zone_id"]] = [
            zone.get("value"),
            zone.get("expected"),
            zone.get("sd"),
        ]
    feed_id = slot_row.get("feed_id")
    flags = rules.slot_flags(
        feed_id, slot_row, features_by_slot.get(slot, []), catalog_data=catalog_data
    )
    region_rows = json.loads(slot_row.get("region_rows") or "{}")
    if isinstance(catalog_data, dict) and catalog_data.get("regions"):
        valid_regions = {
            r["id"] for r in catalog_data["regions"] if isinstance(r, dict) and "id" in r
        }
        if valid_regions:
            region_rows = {k: v for k, v in region_rows.items() if k in valid_regions}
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
        "regionRows": region_rows,
        "columns": json.loads(slot_row.get("columns") or "[]"),
        "features": features,
        "extra": {},
        "checksum": slot_row.get("checksum"),
        "duplicate": bool(slot_row.get("duplicate")),
        "flags": flags,
    }


def _feed_batches(
    feed_id, *, from_ms=None, to_ms=None, limit=2000, root=None, catalog_data=None
) -> list[dict]:
    slots = _feed_rows(feed_id, "slots", root)
    if from_ms is not None:
        slots = [row for row in slots if row["slot"] >= from_ms]
    if to_ms is not None:
        slots = [row for row in slots if row["slot"] <= to_ms]
    slots = sorted(slots, key=lambda row: row["slot"])[-limit:]
    features_by_slot = _group(_feed_rows(feed_id, "features", root), "slot")
    zones_by_slot = _group(_feed_rows(feed_id, "zones", root), "slot")
    return [
        _batch(row, features_by_slot, zones_by_slot, catalog_data=catalog_data) for row in slots
    ]


def batches(
    feed_id=None, *, from_ms=None, to_ms=None, limit=2000, root=None, catalog_data=None
) -> list[dict]:
    """Return batches for one feed, or every catalog feed when ``feed_id`` is omitted.

    ``limit`` applies per feed so one busy feed cannot hide the others. The dashboard calls
    ``/api/batches`` without a feed filter on its initial load.
    """
    root = _frozen_root(root)
    if feed_id:
        return _feed_batches(
            feed_id,
            from_ms=from_ms,
            to_ms=to_ms,
            limit=limit,
            root=root,
            catalog_data=catalog_data,
        )
    rows: list[dict] = []
    for feed in _catalog_feeds(catalog_data or catalog(root)):
        rows.extend(
            _feed_batches(
                feed["id"],
                from_ms=from_ms,
                to_ms=to_ms,
                limit=limit,
                root=root,
                catalog_data=catalog_data,
            )
        )
    return rows


def _feed_outliers(
    feed_id,
    *,
    from_ms=None,
    to_ms=None,
    feature=None,
    threshold=rules.OUTLIER_Z,
    limit=2000,
    root=None,
) -> list[dict]:
    rows = _feed_rows(feed_id, "features", root)
    items: list[dict] = []
    for row in rows:
        slot = row.get("slot")
        if slot is None:
            continue
        if from_ms is not None and slot < from_ms:
            continue
        if to_ms is not None and slot > to_ms:
            continue
        if feature is not None and row.get("feature_id") != feature:
            continue
        details = rules.outlier_details(row, threshold=threshold)
        if details is None:
            continue
        items.append({"feedId": feed_id, "slot": slot, **details})
    items.sort(key=lambda item: (item["slot"], abs(item["z"]) if item["z"] is not None else -1.0))
    return items[-limit:]


def outliers(
    feed_id=None,
    *,
    from_ms=None,
    to_ms=None,
    feature=None,
    threshold=rules.OUTLIER_Z,
    limit=2000,
    root=None,
    catalog_data=None,
) -> list[dict]:
    """Return outlier DTOs from serving feature tables for one or every catalog feed."""
    root = _frozen_root(root)
    if feed_id:
        return _feed_outliers(
            feed_id,
            from_ms=from_ms,
            to_ms=to_ms,
            feature=feature,
            threshold=threshold,
            limit=limit,
            root=root,
        )
    rows: list[dict] = []
    for feed in _catalog_feeds(catalog_data or catalog(root)):
        rows.extend(
            _feed_outliers(
                feed["id"],
                from_ms=from_ms,
                to_ms=to_ms,
                feature=feature,
                threshold=threshold,
                limit=limit,
                root=root,
            )
        )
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


_GRID_META_CACHE: dict[str, dict[str, dict]] = {}


def _grid_metadata(root=None) -> dict[str, dict]:
    """Load optional cell_id -> {lon, lat, state, region, dir, corn} lookup for spatial cells."""
    base = _root(root)
    cache_key = str(base.resolve()) if base.exists() else str(base)
    cached = _GRID_META_CACHE.get(cache_key)
    if cached is not None:
        return cached
    lookup: dict[str, dict] = {}
    grid_parquet = base / "grid" / "v1" / "cells.parquet"
    if grid_parquet.is_file():
        for row in read_rows(grid_parquet):
            cid = row.get("cell_id") or row.get("grid")
            if cid:
                lookup[str(cid)] = row
    else:
        for parent in base.parents:
            candidate = parent / "source" / "grid_catalog.json"
            if candidate.is_file():
                try:
                    data = json.loads(candidate.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    break
                for row in data.get("rows", []):
                    cid = row.get("grid") or row.get("cell_id")
                    if cid:
                        lookup[str(cid)] = row
                break
    _GRID_META_CACHE[cache_key] = lookup
    return lookup


def _finite(val):
    return None if isinstance(val, float) and not math.isfinite(val) else val


def _enrich_cell(row: dict, grid_meta: dict[str, dict]) -> dict:
    if row.get("lon") is not None and row.get("lat") is not None:
        return row
    cid = row.get("cell_id")
    meta = grid_meta.get(str(cid)) if cid is not None else None
    if not meta:
        return row
    merged = dict(row)
    for key in ("lon", "lat", "state", "region", "dir", "corn"):
        val = _finite(meta.get(key))
        if merged.get(key) is None and val is not None:
            merged[key] = val
    return merged


def _usdm_week_dates(rows) -> list[str]:
    """Sorted distinct USDM issue weeks (``YYYY-MM-DD``) present in the history rows."""
    return sorted({str(row["week_date"]) for row in rows if row.get("week_date")})


def _select_usdm_week(weeks: list[str], at_ms) -> str | None:
    """USDM issue week to display for ``at_ms``: latest on or before it, else the earliest."""
    if not weeks:
        return None
    if at_ms is None:
        return weeks[-1]
    day = datetime.fromtimestamp(int(at_ms) / 1000.0, tz=timezone.utc).date().isoformat()
    candidates = [week for week in weeks if week <= day]
    return candidates[-1] if candidates else weeks[0]


def _grid_cells_from_usdm(root, at_ms=None):
    """Synthesize drought-level cells from the serving grid + USDM weekly history.

    ``/api/spatial`` normally reads the optional ``nldas/hourly`` cells table, which carries
    per-cell soil moisture/coverage from the legacy hourly Silver build. A versioned serving
    tree refreshed from the weekly Gold products has no such table, so the ``mức hạn`` map would
    render empty. The grid reference and the USDM weekly history are always present, so fall
    back to those. Returns ``(week, cells)`` with cells shaped like the serving cells rows.
    """
    base = _root(root)
    grid_path = base / "grid" / "reference.parquet"
    if not grid_path.is_file():
        return None, []
    grid_rows = read_rows(grid_path)
    history = read_rows_glob(base / "usdm" / "history")
    if not grid_rows or not history:
        return None, []
    weeks = _usdm_week_dates(history)
    week = _select_usdm_week(weeks, at_ms)
    if week is None:
        return None, []
    index = weeks.index(week)
    previous_week = weeks[index - 1] if index > 0 else None

    def levels_for(week_date):
        if week_date is None:
            return {}
        return {
            str(row["cell_id"]): row.get("level")
            for row in history
            if str(row.get("week_date")) == week_date
        }

    current = levels_for(week)
    previous = levels_for(previous_week)
    cells = []
    for row in grid_rows:
        cid = row.get("cell_id")
        if cid is None or str(cid) not in current:
            continue
        cells.append(
            {
                "cell_id": str(cid),
                "lon": row.get("lon"),
                "lat": row.get("lat"),
                "state": row.get("state"),
                "region": row.get("region"),
                "dir": row.get("dir"),
                "corn": row.get("corn"),
                "usdm_level": current.get(str(cid)),
                "prev_usdm_level": previous.get(str(cid)),
            }
        )
    return week, cells


def spatial(*, at_ms=None, root=None) -> dict:
    root = _frozen_root(root)
    (day, hour), cells = _latest_cells(root, at_ms)
    synthesized_week = None
    if not cells:
        synthesized_week, cells = _grid_cells_from_usdm(root, at_ms)
        if cells:
            day, hour = synthesized_week, 0
    if cells and any(row.get("lon") is None or row.get("lat") is None for row in cells):
        grid_meta = _grid_metadata(root)
        if grid_meta:
            cells = [_enrich_cell(row, grid_meta) for row in cells]
    gages = []
    stations_root = _root(root) / "usgs" / "stations"
    if stations_root.exists():
        day_dirs = sorted(stations_root.glob("date=*"))
        if day_dirs:
            gages = [_gage(row) for row in read_rows(day_dirs[-1] / "data.parquet")]
    history = _usdm_weeks(root)
    if synthesized_week is not None:
        usdm_slot = _epoch_ms(synthesized_week)
    else:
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


def _forecast_meta(root) -> dict | None:
    path = serving_paths.forecast_drought_meta_path(root=root)
    if Path(path).is_file():
        return read_json(path)
    return None


# USDM issue weeks are effective on Tuesday (weekday() == 1 in UTC).
_USDM_WEEKDAY = 1
_WEEK_FORMATS = ("%Y-%m-%d", "%Y%m%d")


def _normalize_week(value) -> str | None:
    """Parse a ``YYYY-MM-DD`` or ``YYYYMMDD`` week into an ISO date string, else ``None``."""
    text = str(value or "").strip()
    if not text:
        return None
    for fmt in _WEEK_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def _week_of(at_ms: int) -> str:
    """USDM issue week (Tuesday on or before) that contains ``at_ms`` (epoch ms, UTC)."""
    day = datetime.fromtimestamp(int(at_ms) / 1000.0, tz=timezone.utc).date()
    offset = (day.weekday() - _USDM_WEEKDAY) % 7
    return (day - timedelta(days=offset)).isoformat()


def _requested_week(*, at_ms=None, week=None) -> str | None:
    explicit = _normalize_week(week)
    if explicit is not None:
        return explicit
    if at_ms is not None:
        return _week_of(at_ms)
    return None


def _forecast_snapshots(root=None) -> list[dict]:
    """Available drought forecasts (active version, retained versions, weekly history).

    Each snapshot is a stable, already-resolved serving directory so a concurrent ``current``
    swap cannot mix its ``meta.json`` with another version's parquet. The append-only
    ``forecast_history/`` tree (one mini serving base per issue week) lets the selector pick the
    forecast for the week the dashboard is viewing even beyond the small retained-version count.
    """
    candidates = [serving_paths.serving_root(root)]
    versions = serving_paths.versions_root(root)
    if versions.is_dir():
        candidates.extend(sorted(child for child in versions.iterdir() if child.is_dir()))
    history = serving_paths.forecast_drought_history_root(root=root)
    if history.is_dir():
        candidates.extend(sorted(child for child in history.iterdir() if child.is_dir()))
    snapshots: list[dict] = []
    seen: set[str] = set()
    for base in candidates:
        meta = _forecast_meta(base)
        if not meta:
            continue
        as_of = _normalize_week(meta.get("as_of_week"))
        if not as_of or as_of in seen:
            continue
        seen.add(as_of)
        snapshots.append(
            {
                "root": base,
                "meta": meta,
                "asOfWeek": as_of,
                "targetWeek": _normalize_week(meta.get("target_week")) or as_of,
            }
        )
    snapshots.sort(key=lambda item: item["asOfWeek"], reverse=True)
    return snapshots


def _select_snapshot(snapshots: list[dict], requested_week: str | None) -> tuple[dict | None, str]:
    """Pick the as-of forecast for ``requested_week``: exact, latest-on-or-before, or earliest."""
    if not snapshots:
        return None, "none"
    if requested_week is None:
        return snapshots[0], "latest"
    on_or_before = [s for s in snapshots if s["asOfWeek"] <= requested_week]
    if on_or_before:
        chosen = on_or_before[0]
        return chosen, ("exact" if chosen["asOfWeek"] == requested_week else "asof")
    return snapshots[-1], "earliest"


def _forecast_range(requested_week: str | None, snapshot: dict) -> bool | None:
    if requested_week is None:
        return None
    return snapshot["asOfWeek"] <= requested_week <= snapshot["targetWeek"]


def _region_forecast_item(row: dict) -> dict:
    target_week = str(row["target_week"])
    return {
        "regionId": row.get("region_id"),
        "asOfWeek": row.get("as_of_week"),
        "targetWeek": target_week,
        "targetSlot": _epoch_ms(target_week),
        "horizonWeeks": int(row.get("horizon_weeks") or 1),
        "cells": int(row.get("cells") or 0),
        "meanCurrentLevel": row.get("mean_current_level"),
        "meanPredictedLevel": row.get("mean_predicted_level"),
        "meanExpectedLevel": row.get("mean_expected_level"),
        "d2PlusShare": row.get("d2_plus_share"),
        "worseningShare": row.get("worsening_share"),
        "improvingShare": row.get("improving_share"),
        "modelId": row.get("model_id"),
    }


def _cell_forecast_item(row: dict) -> dict:
    target_week = str(row["target_week"])
    return {
        "id": row.get("cell_id"),
        "lon": row.get("lon"),
        "lat": row.get("lat"),
        "region": row.get("region"),
        "state": row.get("state"),
        "corn": bool(row.get("corn")),
        "asOfWeek": row.get("as_of_week"),
        "targetWeek": target_week,
        "targetSlot": _epoch_ms(target_week),
        "horizonWeeks": int(row.get("horizon_weeks") or 1),
        "currentLevel": row.get("current_level"),
        "currentLabel": row.get("current_label"),
        "predictedLevel": row.get("predicted_level"),
        "predictedLabel": row.get("predicted_label"),
        "deltaLevel": row.get("delta_level"),
        "expectedLevel": row.get("expected_level"),
        "confidence": row.get("confidence"),
        "probabilities": {
            "0": row.get("prob_0"),
            "D0": row.get("prob_d0"),
            "D1": row.get("prob_d1"),
            "D2": row.get("prob_d2"),
            "D3": row.get("prob_d3"),
            "D4": row.get("prob_d4"),
        },
        "modelId": row.get("model_id"),
    }


def _region_outlook_fc(region_id: str, root) -> list[dict]:
    path = serving_paths.forecast_drought_regions_path(root=root)
    if not Path(path).is_file():
        return []
    items = []
    for row in read_rows(path):
        if row.get("region_id") != region_id:
            continue
        target_week = str(row["target_week"])
        items.append(
            {
                "t": _epoch_ms(target_week),
                "weekDate": target_week,
                "asOfWeek": row.get("as_of_week"),
                "v": row.get("mean_predicted_level"),
                "expected": row.get("mean_expected_level"),
                "d2": row.get("d2_plus_share"),
                "worseningShare": row.get("worsening_share"),
                "improvingShare": row.get("improving_share"),
                "horizonWeeks": int(row.get("horizon_weeks") or 1),
                "modelId": row.get("model_id"),
            }
        )
    items.sort(key=lambda item: item["t"])
    return items


def drought_forecast_model(*, root=None) -> dict:
    """Return active 4-source drought Random Forest metadata, metrics, and feature importances."""
    root = _frozen_root(root)
    meta = _forecast_meta(root)
    return {"available": meta is not None, "model": meta}


def drought_forecast_regions(*, at_ms=None, week=None, root=None) -> dict:
    """Return region-level t+1 drought summaries for the week at/covering ``at_ms``/``week``."""
    requested = _requested_week(at_ms=at_ms, week=week)
    snapshot, selection = _select_snapshot(_forecast_snapshots(root), requested)
    if snapshot is None:
        return {
            "available": False,
            "meta": None,
            "regions": [],
            "requestedWeek": requested,
            "asOfWeek": None,
            "targetWeek": None,
            "inRange": False,
            "selection": selection,
        }
    path = serving_paths.forecast_drought_regions_path(root=snapshot["root"])
    regions = (
        [_region_forecast_item(row) for row in read_rows(path)] if Path(path).is_file() else []
    )
    return {
        "available": bool(regions),
        "meta": snapshot["meta"],
        "regions": regions,
        "requestedWeek": requested,
        "asOfWeek": snapshot["asOfWeek"],
        "targetWeek": snapshot["targetWeek"],
        "inRange": _forecast_range(requested, snapshot),
        "selection": selection,
    }


def drought_forecast(
    *,
    region: str | None = None,
    state: str | None = None,
    limit: int = 5000,
    at_ms=None,
    week=None,
    root=None,
) -> dict:
    """Return cell-level t+1 drought predictions for the week at/covering ``at_ms``/``week``."""
    requested = _requested_week(at_ms=at_ms, week=week)
    snapshot, selection = _select_snapshot(_forecast_snapshots(root), requested)
    if snapshot is None:
        return {
            "available": False,
            "meta": None,
            "count": 0,
            "cells": [],
            "requestedWeek": requested,
            "asOfWeek": None,
            "targetWeek": None,
            "inRange": False,
            "selection": selection,
        }
    meta = snapshot["meta"]
    base = {
        "meta": meta,
        "requestedWeek": requested,
        "asOfWeek": snapshot["asOfWeek"],
        "targetWeek": snapshot["targetWeek"],
        "inRange": _forecast_range(requested, snapshot),
        "selection": selection,
    }
    path = serving_paths.forecast_drought_cells_path(root=snapshot["root"])
    if not Path(path).is_file():
        return {"available": False, "count": 0, "cells": [], **base}
    rows = read_rows(path)
    if region is not None:
        rows = [row for row in rows if row.get("region") == region]
    if state is not None:
        wanted = state.strip().lower()
        rows = [row for row in rows if str(row.get("state") or "").strip().lower() == wanted]
    cells = [_cell_forecast_item(row) for row in rows[:limit]]
    return {"available": True, "count": len(cells), "cells": cells, **base}


def outlook(region_id, *, root=None) -> dict:
    """Region outlook from the last N hourly cells + t+1 drought RF forecast when available."""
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
    fc = _region_outlook_fc(region_id, root)
    return {
        "regionId": region_id,
        "at": at,
        "cells": cells_count,
        "hist": hist,
        "usdm": usdm,
        "fc": fc,
        "method": "serving-cells+rf-t1" if fc else "serving-cells",
    }
