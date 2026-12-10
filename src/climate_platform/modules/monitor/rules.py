"""Dashboard alert rules (the 14 detection rules from ``monitor-ui/README.md``).

Two entry points:

- :func:`slot_flags` — cheap per-slot flags attached to every ``Batch`` returned by
  ``/api/batches`` (``LATE_BATCH``, ``LOW_COMPLETENESS``, ``REGION_OUTAGE``, ``NULL_SPIKE``,
  ``OUT_OF_RANGE``, ``OUTLIER``, ``DUPLICATE_BATCH``, ``SCHEMA_DRIFT``).
- :func:`scan` — offline pass over the built ``serving/feeds/*`` that creates grouped alerts
  in the ``metadata/monitor.sqlite3`` ledger, covering the rules that need slot history
  (``MISSING_BATCH``, ``UNIT_SHIFT``, ``FLATLINE``, ``DERIVED_MISMATCH``) plus the USDM
  ``LABEL_JUMP`` and the soil-moisture ``EARLY_WARNING``.

Thresholds mirror the dashboard simulator and EDA notes (USGS null baseline 0.334, apcp is a
16-pixel sum, ENSO derived columns are rolling means).
"""

from __future__ import annotations

import json
import statistics
from collections import Counter
from pathlib import Path

from climate_platform.serving.catalog import feed_by_id, feeds as catalog_feeds, feature_by_id

LOW_COMPLETENESS = 0.9
REGION_OUTAGE = 0.5
NULL_SPIKE_DELTA = 0.10
OUTLIER_Z = 4.0
ISOLATED_OUTLIER_MIN_CELLS = 1
UNIT_SHIFT_RATIOS = (16.0, 24.0, 1000.0)
UNIT_SHIFT_TOLERANCE = 0.15
FLATLINE_LENGTH = 4
LABEL_JUMP_SHARE = 0.02
EARLY_WARNING_CELLS = 20
EARLY_WARNING_Z = -1.5
DERIVED_TOLERANCE = 0.05

SEVERITY = {
    "MISSING_BATCH": "serious",
    "LATE_BATCH": "warning",
    "LOW_COMPLETENESS": "serious",
    "REGION_OUTAGE": "serious",
    "NULL_SPIKE": "warning",
    "OUT_OF_RANGE": "critical",
    "OUTLIER": "warning",
    "UNIT_SHIFT": "serious",
    "FLATLINE": "warning",
    "DUPLICATE_BATCH": "info",
    "SCHEMA_DRIFT": "serious",
    "DERIVED_MISMATCH": "warning",
    "LABEL_JUMP": "serious",
    "EARLY_WARNING": "info",
}


def _json(value, default):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _number(value):
    return value if isinstance(value, (int, float)) else None


def _as_float(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _hot_cells(feature_row) -> list[dict]:
    raw = feature_row.get("hot_cells")
    if not raw:
        return []
    if isinstance(raw, list):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return value if isinstance(value, list) else []


def parse_hot_cells(feature_row) -> list[dict]:
    """Return validated hot-cell dicts from a serving feature row."""
    return [cell for cell in _hot_cells(feature_row) if isinstance(cell, dict)]


def _where_from_hot_cells(cells):
    """Locate an outlier cluster for the dashboard's ``where`` object."""
    cells = [cell for cell in cells if isinstance(cell, dict)]
    if not cells:
        return None
    region_counts = Counter(str(cell["region"]) for cell in cells if cell.get("region"))
    region = region_counts.most_common(1)[0][0] if region_counts else None
    states = sorted({str(cell["state"]) for cell in cells if cell.get("state")})
    lons = [value for cell in cells if (value := _as_float(cell.get("lon"))) is not None]
    lats = [value for cell in cells if (value := _as_float(cell.get("lat"))) is not None]
    values = [value for cell in cells if (value := _as_float(cell.get("v"))) is not None]
    return {
        "region": region,
        "cells": [str(cell.get("id")) for cell in cells if cell.get("id") is not None],
        "states": states,
        "lon": sum(lons) / len(lons) if lons else None,
        "lat": sum(lats) / len(lats) if lats else None,
        "vMax": max(values) if values else None,
        "vMin": min(values) if values else None,
    }


def outlier_details(
    feature_row,
    *,
    threshold: float = OUTLIER_Z,
    min_hot_cells: int = ISOLATED_OUTLIER_MIN_CELLS,
    isolated: bool = True,
) -> dict | None:
    """Evaluate one serving feature row for batch-mean or isolated-cluster outliers.

    Triggers when ``|z| > threshold`` (coherent batch shift) or when precomputed per-cell
    ``hot_cells`` (built at ``HOT_CELL_Z = 4.0``) meet ``min_hot_cells`` while ``threshold``
    is at or below ``OUTLIER_Z``.

    ``isolated=False`` disables the per-cell branch. The per-slot dashboard dot uses this so a
    lone hot cell (routine for a 3000-cell field) does not paint every week; the dedicated
    outliers view keeps the isolated-cluster detection.
    """
    z = _number(feature_row.get("z"))
    cells = parse_hot_cells(feature_row)
    batch_hit = z is not None and abs(z) > threshold
    isolated_hit = isolated and threshold <= OUTLIER_Z and len(cells) >= max(1, int(min_hot_cells))
    if not batch_hit and not isolated_hit:
        return None
    return {
        "featureId": feature_row["feature_id"],
        "z": z,
        "mean": _number(feature_row.get("mean")),
        "mu": _number(feature_row.get("mu")),
        "sd": _number(feature_row.get("sd")),
        "severity": SEVERITY["OUTLIER"],
        "hotCells": cells,
        "where": _where_from_hot_cells(cells),
    }


def _catalog_feeds_from(catalog_data) -> list[dict]:
    if not catalog_data:
        return catalog_feeds()
    flattened: list[dict] = []
    for dataset in catalog_data.get("datasets", []):
        if "feeds" in dataset:
            for feed in dataset["feeds"]:
                flattened.append({**feed, "datasetId": dataset.get("id")})
        elif "feedId" in dataset:
            flattened.append({**dataset, "id": dataset.get("id") or dataset["feedId"]})
    return flattened or catalog_feeds()


def _feed_spec(feed_id: str, catalog_data=None) -> dict | None:
    if catalog_data is None:
        return feed_by_id(feed_id)
    for feed in _catalog_feeds_from(catalog_data):
        if feed.get("id") == feed_id:
            return feed
    return None


def _feature_spec(feed_id: str, feature_id: str, feed: dict | None, catalog_data=None):
    if catalog_data is None:
        return feature_by_id(feed_id, feature_id)
    if feed is None:
        return None
    for feature in feed.get("features", []):
        if feature.get("id") == feature_id:
            return feature
    return None


def slot_flags(feed_id, slot_row, feature_rows, *, catalog_data=None) -> list[dict]:
    """Compute the per-slot flags the dashboard shows on a batch (subset of the 14 rules)."""
    feed = _feed_spec(feed_id, catalog_data)
    flags: list[dict] = []
    if feed is None:
        return flags

    latency = _number(slot_row.get("latency_min"))
    if latency is not None and latency > feed.get("latencyMin", 0) + feed.get("slaMin", 0) / 2:
        flags.append({"type": "LATE_BATCH"})

    # Coverage thresholds are relative to the feed's normal coverage. A station-based feed
    # (USGS) only ever reports ~70% of the reference grid and some regions fewer still, so an
    # absolute 0.9/0.5 would flag every batch; the catalog declares that baseline.
    baseline_completeness = _number(feed.get("baselineCompleteness"))
    if baseline_completeness is None:
        baseline_completeness = 1.0

    rows = _number(slot_row.get("rows"))
    expected = _number(slot_row.get("expected_rows"))
    if rows is not None and expected and rows / expected < LOW_COMPLETENESS * baseline_completeness:
        flags.append({"type": "LOW_COMPLETENESS"})

    if slot_row.get("duplicate"):
        flags.append({"type": "DUPLICATE_BATCH"})

    region_floor = REGION_OUTAGE * baseline_completeness
    for region, pair in _json(slot_row.get("region_rows"), {}).items():
        if isinstance(pair, (list, tuple)) and len(pair) >= 2 and pair[1]:
            if pair[0] / pair[1] < region_floor:
                flags.append({"type": "REGION_OUTAGE", "region": region})

    baseline_null = feed.get("baselineNull", 0.0)
    for feature in feature_rows:
        feature_id = feature["feature_id"]
        spec = _feature_spec(feed_id, feature_id, feed, catalog_data)
        null_rate = _number(feature.get("null_rate"))
        if null_rate is not None and null_rate > baseline_null + NULL_SPIKE_DELTA:
            flags.append({"type": "NULL_SPIKE", "featureId": feature_id})
        if spec and spec.get("range"):
            low, high = spec["range"]
            # Compare the batch mean (the served aggregate) only. ``vmin``/``vmax`` are
            # per-cell extremes of the whole field: a few extreme cells are expected and are
            # not comparable to a field-level physical range, so using them paints a whole
            # week red for a single hot cell.
            mean = _number(feature.get("mean"))
            if mean is not None and (mean < low or mean > high):
                flags.append({"type": "OUT_OF_RANGE", "featureId": feature_id})
        outlier = outlier_details(feature, isolated=False)
        if outlier is not None:
            flag = {"type": "OUTLIER", "featureId": feature_id}
            if outlier["where"] is not None:
                flag["where"] = outlier["where"]
            flags.append(flag)

    columns = _json(slot_row.get("columns"), [])
    if columns:
        expected_features = {feature["id"] for feature in feed["features"]}
        if not expected_features <= set(columns):
            missing = sorted(expected_features - set(columns))
            flags.append({"type": "SCHEMA_DRIFT", "detail": f"missing {missing}"})
    return flags


def _read(root, *parts):
    from climate_platform.serving.parquet_io import read_rows

    return read_rows(Path(root).joinpath(*parts))


def _read_tree(root, *parts):
    from climate_platform.serving.parquet_io import read_rows_glob

    return read_rows_glob(Path(root).joinpath(*parts))


def _cadence_ms(feed) -> int:
    seconds = feed.get("cadenceSeconds") or {"hourly": 3600, "daily": 86400, "weekly": 604800}.get(
        feed.get("cadence"), 0
    )
    return int(seconds) * 1000


def _message(rule, feed_id, feature_id=None, region=None, detail=None):
    parts = [rule, feed_id]
    if feature_id:
        parts.append(feature_id)
    if region:
        parts.append(region)
    text = " · ".join(parts)
    return f"{text}: {detail}" if detail else text


def scan(root=None, feeds=None, *, alert_store=None, catalog_data=None) -> dict:
    """Run all detection rules over the built serving feeds; return alert counts."""
    from climate_platform.modules.monitor import alerts as default_alerts
    from climate_platform.serving.paths import serving_root

    alerts = alert_store if alert_store is not None else default_alerts
    base = serving_root(root)
    all_feeds = _catalog_feeds_from(catalog_data)
    feed_ids = feeds or [feed["id"] for feed in all_feeds if feed["id"] in _available(base)]
    created = 0
    by_feed = {}
    cutoffs: dict[str, int] = {}

    # The ledger exposes ``batch()``: one read + one write transaction for the whole scan. The
    # in-memory overlay (``MemoryAlertStore``) has no batch and is skipped.
    factory = getattr(alerts, "batch", None)
    store = factory() if factory is not None else alerts
    try:
        for feed_id in feed_ids:
            feed = _feed_spec(feed_id, catalog_data)
            if feed is None:
                continue
            feed_alerts, latest = _scan_feed(base, feed, store, catalog_data=catalog_data)
            by_feed[feed_id] = feed_alerts
            created += feed_alerts
            if latest is not None:
                # An incident that has not recurred within one grouping window (2×cadence) of the
                # newest data is closed, so the "open" list tracks the current state instead of
                # accumulating every anomaly in the feed's whole history.
                cutoffs[feed_id] = latest - max(_cadence_ms(feed) * 2, 1)

        label_jumps = _scan_label_jump(base, store)
        early = _scan_early_warning(base, store)
        by_feed["usdm_weekly"] = by_feed.get("usdm_weekly", 0) + label_jumps
        by_feed["nldas_hourly"] = by_feed.get("nldas_hourly", 0) + early
        created += label_jumps + early

        resolve_stale = getattr(store, "resolve_stale", None)
        resolved = resolve_stale(cutoffs) if resolve_stale is not None else 0
    finally:
        close = getattr(store, "close", None)
        if close is not None:
            close()
    return {"alerts": created, "byFeed": by_feed, "resolved": resolved}


def _available(base) -> set[str]:
    directory = Path(base) / "feeds"
    if not directory.exists():
        return set()
    return {path.name for path in directory.iterdir() if path.is_dir()}


def _scan_feed(base, feed, alerts, *, catalog_data=None) -> tuple[int, int | None]:
    """Read one feed's serving tables, then detect on the in-memory rows.

    Returns ``(hits, latest_slot)`` so the caller can age out alerts older than the newest data.
    """
    feed_id = feed["id"]
    feed_dir = Path(base) / "feeds" / feed_id
    slots = _read(feed_dir, "slots")
    if not slots:
        return 0, None
    features_by_slot: dict[int, list[dict]] = {}
    for feature in _read(feed_dir, "features"):
        features_by_slot.setdefault(feature.get("slot"), []).append(feature)
    hits = scan_feed_rows(feed, slots, features_by_slot, alerts, catalog_data=catalog_data)
    latest = max((row.get("slot") or 0) for row in slots) or None
    return hits, latest


def scan_feed_rows(feed, slots, features_by_slot, alerts, *, catalog_data=None) -> int:
    """Run the feed-level detection rules over in-memory serving rows.

    ``slots`` are ``slots`` parquet rows and ``features_by_slot`` maps ``slot -> [feature
    row, ...]``. This lets synthetic injections be detected without writing a Parquet tree,
    while still reusing the exact same rules as :func:`scan`.
    """
    slots = sorted(slots, key=lambda row: row.get("slot") or 0)
    if not slots:
        return 0
    cadence = _cadence_ms(feed)
    window = max(cadence * 2, 1)
    severity_default = SEVERITY
    count = 0
    feed_id = feed["id"]

    for index, slot_row in enumerate(slots):
        slot = slot_row.get("slot")
        feature_rows = features_by_slot.get(slot, [])
        duplicate = bool(slot_row.get("duplicate"))
        batch_id = slot_row.get("batch_id")

        if duplicate:
            alerts.upsert_grouped(
                rule_id="DUPLICATE_BATCH",
                feed_id=feed_id,
                severity=SEVERITY["DUPLICATE_BATCH"],
                message=_message("DUPLICATE_BATCH", feed_id, detail=f"slot {slot}"),
                slot=slot,
                dataset_id=feed.get("datasetId"),
                batch_id=batch_id,
                window_ms=window,
            )
            count += 1

        for flag in slot_flags(feed_id, slot_row, feature_rows, catalog_data=catalog_data):
            rule = flag["type"]
            if rule == "DUPLICATE_BATCH":
                continue
            region = flag.get("region") or (flag.get("where") or {}).get("region")
            alerts.upsert_grouped(
                rule_id=rule,
                feed_id=feed_id,
                severity=severity_default.get(rule, "warning"),
                message=_message(rule, feed_id, flag.get("featureId"), region),
                slot=slot,
                feature_id=flag.get("featureId"),
                region=region,
                detail=flag.get("detail"),
                dataset_id=feed.get("datasetId"),
                batch_id=batch_id,
                where=flag.get("where"),
                window_ms=window,
            )
            count += 1

        if index:
            previous = slots[index - 1].get("slot") or 0
            if cadence and slot - previous > cadence * 1.5:
                severity = "critical" if feed_id == "usdm_weekly" else SEVERITY["MISSING_BATCH"]
                alerts.upsert_grouped(
                    rule_id="MISSING_BATCH",
                    feed_id=feed_id,
                    severity=severity,
                    message=_message("MISSING_BATCH", feed_id, detail=f"gap {previous} -> {slot}"),
                    slot=slot,
                    dataset_id=feed.get("datasetId"),
                    window_ms=window,
                )
                count += 1

    count += _scan_unit_shift(feed_id, feed, slots, features_by_slot, window, alerts)
    count += _scan_flatline(feed_id, feed, slots, features_by_slot, window, alerts)
    count += _scan_derived(feed_id, feed, slots, features_by_slot, window, alerts)
    return count


def _series(feature_id, slots, features_by_slot):
    points = []
    for slot_row in slots:
        slot = slot_row.get("slot")
        for feature in features_by_slot.get(slot, []):
            if feature["feature_id"] == feature_id:
                points.append((slot, feature))
    return points


def _scan_unit_shift(feed_id, feed, slots, features_by_slot, window, alerts) -> int:
    count = 0
    for feature in feed["features"]:
        feature_id = feature["id"]
        points = _series(feature_id, slots, features_by_slot)
        means = [_number(point.get("mean")) for _, point in points]
        for index, (slot, point) in enumerate(points):
            z = _number(point.get("z"))
            if z is None or abs(z) <= OUTLIER_Z:
                continue
            history = [value for value in means[max(0, index - 12) : index] if value is not None]
            if len(history) < 4:
                continue
            median = statistics.median(history)
            mean = _number(point.get("mean"))
            if not median or mean is None:
                continue
            ratio = mean / median
            if not _ratio_hit(ratio):
                continue
            alerts.upsert_grouped(
                rule_id="UNIT_SHIFT",
                feed_id=feed_id,
                severity=SEVERITY["UNIT_SHIFT"],
                message=_message(
                    "UNIT_SHIFT",
                    feed_id,
                    feature_id,
                    detail=f"ratio {ratio:.1f} (nghi ×16/24/1000)",
                ),
                slot=slot,
                feature_id=feature_id,
                dataset_id=feed.get("datasetId"),
                window_ms=window,
            )
            count += 1
    return count


def _ratio_hit(ratio) -> bool:
    for target in UNIT_SHIFT_RATIOS:
        for value in (target, 1 / target):
            if abs(ratio - value) <= UNIT_SHIFT_TOLERANCE * value:
                return True
    return False


def _scan_flatline(feed_id, feed, slots, features_by_slot, window, alerts) -> int:
    count = 0
    for feature in feed["features"]:
        if not feature.get("flat"):
            continue
        feature_id = feature["id"]
        points = _series(feature_id, slots, features_by_slot)
        means = [_number(point.get("mean")) for _, point in points]
        if len(means) < FLATLINE_LENGTH:
            continue
        tail = means[-FLATLINE_LENGTH:]
        if any(value is None for value in tail):
            continue
        if max(tail) - min(tail) <= 1e-9 * max(1.0, abs(tail[0])):
            slot = points[-1][0]
            alerts.upsert_grouped(
                rule_id="FLATLINE",
                feed_id=feed_id,
                severity=SEVERITY["FLATLINE"],
                message=_message(
                    "FLATLINE", feed_id, feature_id, detail=f"{FLATLINE_LENGTH} slot trùng nhau"
                ),
                slot=slot,
                feature_id=feature_id,
                dataset_id=feed.get("datasetId"),
                window_ms=window,
            )
            count += 1
    return count


def _scan_derived(feed_id, feed, slots, features_by_slot, window, alerts) -> int:
    derived = {
        feature["id"]: feature["derivedFrom"]
        for feature in feed["features"]
        if feature.get("derivedFrom")
    }
    if not derived:
        return 0
    base_points = _series("enso", slots, features_by_slot)
    base_values = []
    for _, point in base_points:
        base_values.append(_number(point.get("mean")))
    count = 0
    for feature_id, (source, size) in derived.items():
        for index, (slot, point) in enumerate(base_points):
            value = _number(point.get("mean"))
            if value is None:
                continue
            window_values = [
                item
                for item in base_values[max(0, index - int(size) + 1) : index + 1]
                if item is not None
            ]
            if len(window_values) < int(size):
                continue
            expected = sum(window_values) / len(window_values)
            derived_points = _series(feature_id, slots, features_by_slot)
            actual = next((_number(p.get("mean")) for s, p in derived_points if s == slot), None)
            if actual is None:
                continue
            if abs(actual - expected) > DERIVED_TOLERANCE:
                alerts.upsert_grouped(
                    rule_id="DERIVED_MISMATCH",
                    feed_id=feed_id,
                    severity=SEVERITY["DERIVED_MISMATCH"],
                    message=_message(
                        "DERIVED_MISMATCH",
                        feed_id,
                        feature_id,
                        detail=f"lệch {abs(actual - expected):.3f} so với TB trượt",
                    ),
                    slot=slot,
                    feature_id=feature_id,
                    dataset_id=feed.get("datasetId"),
                    window_ms=window,
                )
                count += 1
    return count


def _scan_label_jump(base, alerts) -> int:
    rows = _read_tree(base, "usdm", "history")
    if not rows:
        return 0
    weeks: dict[str, list[dict]] = {}
    for row in rows:
        weeks.setdefault(row["week_date"], []).append(row)
    ordered = [week for week in sorted(weeks)]
    count = 0
    for previous, current in zip(ordered, ordered[1:]):
        prev = {row["cell_id"]: row["level"] for row in weeks[previous]}
        changes = 0
        total = 0
        for row in weeks[current]:
            before = prev.get(row["cell_id"])
            if before is None:
                continue
            total += 1
            if abs(row["level"] - before) >= 2:
                changes += 1
        if total and changes / total > LABEL_JUMP_SHARE:
            alerts.upsert_grouped(
                rule_id="LABEL_JUMP",
                feed_id="usdm_weekly",
                severity=SEVERITY["LABEL_JUMP"],
                message=_message(
                    "LABEL_JUMP",
                    "usdm_weekly",
                    detail=f"{changes}/{total} ô đổi ≥2 mức tuần {current}",
                ),
                slot=None,
                dataset_id="usdm",
            )
            count += 1
    return count


def _scan_early_warning(base, alerts) -> int:
    cells_dir = Path(base) / "nldas" / "hourly"
    if not cells_dir.exists():
        return 0
    files = sorted(cells_dir.glob("date=*/hour=*/cells.parquet"))
    if not files:
        return 0
    from climate_platform.serving.parquet_io import read_rows

    rows = read_rows(files[-1])
    return 0 if not rows else _early_warning_rows(rows, alerts)


def _early_warning_rows(rows, alerts) -> int:
    hits = [
        row
        for row in rows
        if (_number(row.get("soil_z")) is not None and row["soil_z"] <= EARLY_WARNING_Z)
        and (_number(row.get("usdm_level")) is not None and row["usdm_level"] <= 1)
    ]
    if len(hits) < EARLY_WARNING_CELLS:
        return 0
    slot = hits[0].get("slot")
    alerts.upsert_grouped(
        rule_id="EARLY_WARNING",
        feed_id="nldas_hourly",
        severity=SEVERITY["EARLY_WARNING"],
        message=_message(
            "EARLY_WARNING",
            "nldas_hourly",
            detail=f"{len(hits)} ô đất rất khô nhưng USDM ≤ D1",
        ),
        slot=slot,
        dataset_id="nldas",
        where={"cells": [row.get("cell_id") for row in hits[:20]]},
    )
    return 1
