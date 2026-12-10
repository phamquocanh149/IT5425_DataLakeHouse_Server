"""Synthetic incident injection for the monitoring dashboard (``/api/*``).

The dashboard picks a **feed + feature + anomaly type**. The backend fabricates an abnormal
batch from the latest real batch of that feed, serves it as an in-memory overlay, and runs the
real detection rules (:mod:`climate_platform.modules.monitor.rules`) on the fabricated rows.
Alerts live in an in-memory ledger, so ``data_lake/serving`` and ``metadata/monitor.sqlite3``
are never touched.

This replaces the old prebuilt-scenario demo mode: there are no fixture files and no scenario
catalog anymore. Everything is generated on demand.
"""

from __future__ import annotations

import copy
import json
import statistics
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.modules.monitor import rules, service
from climate_platform.modules.monitor.alerts import VALID_STATUSES
from climate_platform.modules.monitor.events import EventBus

# Anomaly types the dashboard may inject. ``scope`` tells the UI whether a feature is required.
ANOMALY_TYPES = {
    "OUTLIER": {"label": "Giá trị bất thường thống kê", "scope": "feature"},
    "UNIT_SHIFT": {"label": "Đổi đơn vị / thang đo", "scope": "feature"},
    "OUT_OF_RANGE": {"label": "Giá trị ngoài miền vật lý", "scope": "feature"},
    "NULL_SPIKE": {"label": "Tỷ lệ NA tăng vọt", "scope": "feature"},
    "FLATLINE": {"label": "Giá trị đứng yên", "scope": "feature"},
    "LATE_BATCH": {"label": "Lô về trễ hạn", "scope": "feed"},
    "LOW_COMPLETENESS": {"label": "Độ phủ thấp", "scope": "feed"},
    "REGION_OUTAGE": {"label": "Mất dữ liệu theo vùng", "scope": "feed"},
    "SCHEMA_DRIFT": {"label": "Thay đổi lược đồ", "scope": "feed"},
    "DUPLICATE_BATCH": {"label": "Lô trùng lặp", "scope": "feed"},
}

_FEATURE_TYPES = {name for name, spec in ANOMALY_TYPES.items() if spec["scope"] == "feature"}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _epoch(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)
    except ValueError:
        return None


def _json_value(value, default):
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


class MemoryAlertStore:
    """In-memory alert ledger mirroring :mod:`climate_platform.modules.monitor.alerts`."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._rows: list[dict] = []

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()

    def _project(self, entry: dict) -> dict:
        meta = entry["meta"]
        default_ts = entry["slot"] if entry["slot"] is not None else _epoch(entry["created_at"])
        first_at = meta.get("firstAt", default_ts)
        return {
            "id": entry["alert_id"],
            "type": entry["rule_id"],
            "runbookId": entry["rule_id"],
            "severity": entry["severity"],
            "datasetId": meta.get("datasetId"),
            "feedId": entry["feed_id"],
            "featureId": meta.get("featureId"),
            "region": meta.get("region"),
            "slot": entry["slot"],
            "lastSlot": meta.get("lastSlot", entry["slot"]),
            "batchIds": list(meta.get("batchIds", [])),
            "firstAt": first_at,
            "lastAt": meta.get("lastAt", first_at),
            "count": int(meta.get("count", 1)),
            "message": entry["message"],
            "detail": meta.get("detail"),
            "status": entry["status"],
            "note": meta.get("note", ""),
            "where": copy.deepcopy(meta.get("where")),
            "createdAt": entry["created_at"],
            "updatedAt": entry["updated_at"],
        }

    def create(
        self,
        *,
        rule_id: str,
        feed_id: str,
        severity: str,
        message: str,
        slot: int | None = None,
        status: str = "open",
        meta: dict | None = None,
        alert_id: str | None = None,
    ) -> dict:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid alert status: {status}")
        now = _now_iso()
        stamp = slot if slot is not None else _epoch(now)
        payload = copy.deepcopy(meta or {})
        payload.setdefault("count", 1)
        payload.setdefault("firstAt", stamp)
        payload.setdefault("lastAt", stamp)
        payload.setdefault("lastSlot", slot)
        entry = {
            "alert_id": alert_id or uuid.uuid4().hex,
            "rule_id": rule_id,
            "feed_id": feed_id,
            "severity": severity,
            "status": status,
            "slot": slot,
            "message": message,
            "created_at": now,
            "updated_at": now,
            "meta": payload,
        }
        with self._lock:
            self._rows.insert(0, entry)
            return self._project(entry)

    def list_alerts(self, *, status: str | None = None, limit: int = 500) -> list[dict]:
        capped = max(1, min(limit, 5000))
        with self._lock:
            rows = [row for row in self._rows if status is None or row["status"] == status]
            return [self._project(row) for row in rows[:capped]]

    def upsert_grouped(
        self,
        *,
        rule_id: str,
        feed_id: str,
        severity: str,
        message: str,
        slot: int | None = None,
        feature_id: str | None = None,
        region: str | None = None,
        detail: str | None = None,
        dataset_id: str | None = None,
        batch_id: str | None = None,
        where: dict | None = None,
        window_ms: int | None = None,
    ) -> dict:
        now = _now_iso()
        stamp = slot if slot is not None else (_epoch(now) or 0)
        with self._lock:
            for existing in self._rows[:20]:
                if (
                    existing["rule_id"] == rule_id
                    and existing["feed_id"] == feed_id
                    and existing["status"] == "open"
                    and existing["meta"].get("featureId") == feature_id
                    and existing["meta"].get("region") == region
                ):
                    meta = existing["meta"]
                    last_at = (
                        meta.get("lastAt")
                        or existing["slot"]
                        or _epoch(existing["created_at"])
                        or stamp
                    )
                    if window_ms is None or abs(stamp - last_at) <= window_ms:
                        meta["count"] = int(meta.get("count", 1)) + 1
                        meta["lastAt"] = max(last_at, stamp)
                        meta["lastSlot"] = max(meta.get("lastSlot") or 0, slot or 0)
                        if detail:
                            meta["detail"] = detail
                        batch_ids = meta.get("batchIds", [])
                        if batch_id and batch_id not in batch_ids:
                            batch_ids.append(batch_id)
                        meta["batchIds"] = batch_ids
                        if where is not None:
                            meta["where"] = copy.deepcopy(where)
                        existing["severity"] = severity
                        existing["message"] = message
                        existing["updated_at"] = now
                        return self._project(existing)
        return self.create(
            rule_id=rule_id,
            feed_id=feed_id,
            severity=severity,
            message=message,
            slot=slot,
            meta={
                "featureId": feature_id,
                "region": region,
                "datasetId": dataset_id,
                "detail": detail,
                "batchIds": [batch_id] if batch_id else [],
                "where": where,
            },
        )

    def set_status(self, alert_id: str, status: str, note: str | None = None) -> dict | None:
        if status not in VALID_STATUSES:
            raise ValueError(f"Invalid alert status: {status}")
        now = _now_iso()
        with self._lock:
            for entry in self._rows:
                if entry["alert_id"] == alert_id:
                    entry["status"] = status
                    entry["updated_at"] = now
                    if note is not None:
                        entry["meta"]["note"] = note
                    return self._project(entry)
        return None


def _safe_feed_rows(feed_id: str, table: str, root=None) -> list[dict]:
    try:
        return service._feed_rows(feed_id, table, root)
    except RuntimeError:
        return []


def _catalog(root=None) -> dict:
    return service.catalog(root=root)


def _flatten_feeds(catalog: dict) -> list[dict]:
    return service._catalog_feeds(catalog)


def _feed_by_id(feed_id: str, catalog: dict) -> dict | None:
    for feed in _flatten_feeds(catalog):
        if feed["id"] == feed_id:
            return feed
    return None


def _feature_by_id(feed: dict, feature_id: str | None) -> dict | None:
    if feature_id is None:
        return None
    for feature in feed.get("features", []):
        if feature.get("id") == feature_id:
            return feature
    return None


def _range_mid(spec: dict | None, fallback: float = 1.0) -> float:
    if spec and spec.get("range"):
        low, high = spec["range"]
        return (float(low) + float(high)) / 2.0
    return fallback


def _span(spec: dict | None) -> float:
    if spec and spec.get("range"):
        low, high = spec["range"]
        return max(float(high) - float(low), 1e-9)
    return 2.0


def _latest_slot(rows: list[dict]) -> dict | None:
    if not rows:
        return None
    return max(rows, key=lambda row: row.get("slot") or 0)


def _feature_history(feed_id: str, feature_id: str | None, root=None) -> list[dict]:
    if feature_id is None:
        return []
    rows = [
        row
        for row in _safe_feed_rows(feed_id, "features", root)
        if row.get("feature_id") == feature_id
    ]
    return sorted(rows, key=lambda row: row.get("slot") or 0)


def _base_numbers(feature: dict | None, history: list[dict]) -> tuple[float, float, float]:
    """Return ``(mean, mu, sd)`` seeded from the latest real batch, else catalog range."""
    base = history[-1] if history else {}
    mu = base.get("mu")
    mean = base.get("mean")
    sd = base.get("sd")
    if mu is None:
        mu = _range_mid(feature)
    if mean is None:
        mean = mu
    if sd is None or not sd:
        sd = _span(feature) / 6.0
    return float(mean), float(mu), float(sd)


def _fabricate_slot_row(
    feed: dict,
    *,
    slot: int,
    cadence_ms: int,
    base_slot_row: dict | None,
    rows: int | None = None,
    expected_rows: int | None = None,
    latency_min: float | None = None,
    region_rows: dict | None = None,
    columns: list[str] | None = None,
    duplicate: bool = False,
) -> dict:
    feed_id = feed["id"]
    base_expected = (base_slot_row or {}).get("expected_rows") or expected_rows or 819
    base_columns = _json_value((base_slot_row or {}).get("columns"), None)
    if base_columns is None:
        base_columns = [feature["id"] for feature in feed.get("features", [])]
    base_regions = _json_value((base_slot_row or {}).get("region_rows"), {})
    return {
        "feed_id": feed_id,
        "dataset_id": feed.get("datasetId"),
        "slot": int(slot),
        "batch_id": f"INJ-{uuid.uuid4().hex[:10]}",
        "started_at": int(slot) - max(cadence_ms // 2, 60_000),
        "arrived_at": int(slot) + max(cadence_ms // 2, 60_000),
        "latency_min": latency_min if latency_min is not None else feed.get("latencyMin"),
        "rows": rows if rows is not None else base_expected,
        "expected_rows": expected_rows if expected_rows is not None else base_expected,
        "region_rows": json.dumps(region_rows if region_rows is not None else base_regions),
        "columns": json.dumps(columns if columns is not None else base_columns),
        "checksum": uuid.uuid4().hex,
        "duplicate": bool(duplicate),
    }


def _fabricate_feature_row(
    feed_id: str,
    feature_id: str,
    *,
    slot: int,
    mean: float,
    mu: float,
    sd: float,
    null_rate: float,
    z: float | None,
    hot_cells: list[dict] | None = None,
) -> dict:
    vmin = mean - 2 * sd
    vmax = mean + 2 * sd
    return {
        "feed_id": feed_id,
        "feature_id": feature_id,
        "slot": int(slot),
        "mean": mean,
        "mu": mu,
        "sd": sd,
        "null_rate": null_rate,
        "z": z,
        "vmin": vmin,
        "vmax": vmax,
        "hot_cells": json.dumps(hot_cells) if hot_cells else None,
    }


def fabricate(
    feed: dict,
    feature: dict | None,
    anomaly_type: str,
    *,
    region: str | None = None,
    root=None,
    slot: int | None = None,
) -> dict:
    """Build the abnormal slot/feature rows for one injection.

    Returns ``{"slots": [...], "features": [...], "severity": str, "message": str,
    "slot": int}``. Feature-level cases perturb the latest real batch; feed-level cases only
    change slot metadata (latency, completeness, regions, columns, duplicate).

    ``slot`` pins the fabricated batch to an explicit epoch-ms slot. The dashboard passes the
    next slot of its own simulated clock so the fault lands on the point that arrives next in
    the time-travel view; when omitted the batch lands one cadence past the newest real slot.
    """
    feed_id = feed["id"]
    feature_id = feature["id"] if feature else None
    cadence_ms = rules._cadence_ms(feed) or 3_600_000
    now_ms = int(time.time() * 1000)

    slots_real = _safe_feed_rows(feed_id, "slots", root)
    base_slot_row = _latest_slot(slots_real)
    if slot is not None:
        new_slot = int(slot)
    elif base_slot_row is not None:
        new_slot = int(base_slot_row["slot"]) + cadence_ms
    else:
        new_slot = (now_ms // cadence_ms) * cadence_ms

    history = _feature_history(feed_id, feature_id, root)
    mean, mu, sd = _base_numbers(feature, history)
    null_rate = float((history[-1] if history else {}).get("null_rate") or 0.0)
    severity = rules.SEVERITY.get(anomaly_type, "warning")

    slots: list[dict] = []
    features: list[dict] = []
    message = f"{anomaly_type} · {feed_id}"
    if feature_id:
        message = f"{message} · {feature_id}"

    if anomaly_type == "OUTLIER":
        z_target = 6.5
        value = mu + z_target * sd
        if feature and feature.get("range"):
            low, high = feature["range"]
            value = min(max(value, float(low) + 1e-6), float(high) - 1e-6)
        hot = [{"id": f"inj-{uuid.uuid4().hex[:6]}", "region": region, "v": value}]
        slots.append(
            _fabricate_slot_row(
                feed, slot=new_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
            )
        )
        features.append(
            _fabricate_feature_row(
                feed_id,
                feature_id,
                slot=new_slot,
                mean=value,
                mu=mu,
                sd=sd,
                null_rate=null_rate,
                z=z_target,
                hot_cells=hot,
            )
        )
    elif anomaly_type == "UNIT_SHIFT":
        means = [row.get("mean") for row in history[-12:] if row.get("mean") is not None]
        if len(means) >= 4:
            baseline = statistics.median(means)
        else:
            baseline = mean
            existing_slots = {row.get("slot") for row in slots_real}
            for step in range(4, 0, -1):
                prior_slot = new_slot - step * cadence_ms
                if prior_slot in existing_slots:
                    continue
                slots.append(
                    _fabricate_slot_row(
                        feed, slot=prior_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
                    )
                )
                features.append(
                    _fabricate_feature_row(
                        feed_id,
                        feature_id,
                        slot=prior_slot,
                        mean=mean,
                        mu=mu,
                        sd=sd,
                        null_rate=null_rate,
                        z=0.0,
                    )
                )
        value = float(baseline) * 16.0
        slots.append(
            _fabricate_slot_row(
                feed, slot=new_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
            )
        )
        features.append(
            _fabricate_feature_row(
                feed_id,
                feature_id,
                slot=new_slot,
                mean=value,
                mu=mu,
                sd=sd,
                null_rate=null_rate,
                z=6.5,
            )
        )
    elif anomaly_type == "OUT_OF_RANGE":
        if feature and feature.get("range"):
            low, high = feature["range"]
            value = float(high) + max(abs(float(high)) * 0.5, 1.0)
        else:
            value = max(mean, 0.0) * 10 + 100.0
        slots.append(
            _fabricate_slot_row(
                feed, slot=new_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
            )
        )
        features.append(
            _fabricate_feature_row(
                feed_id,
                feature_id,
                slot=new_slot,
                mean=value,
                mu=mu,
                sd=sd,
                null_rate=null_rate,
                z=3.0,
            )
        )
    elif anomaly_type == "NULL_SPIKE":
        baseline_null = float(feed.get("baselineNull") or 0.0)
        slots.append(
            _fabricate_slot_row(
                feed, slot=new_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
            )
        )
        features.append(
            _fabricate_feature_row(
                feed_id,
                feature_id,
                slot=new_slot,
                mean=mean,
                mu=mu,
                sd=sd,
                null_rate=baseline_null + 0.25,
                z=0.0,
            )
        )
    elif anomaly_type == "FLATLINE":
        # Freeze four consecutive slots (three prior + the new one) to the same value.
        value = mean
        existing_slots = {row.get("slot") for row in slots_real}
        prior_slots = [int(row["slot"]) for row in history[-3:]]
        step = 1
        while len(prior_slots) < 3:
            prior_slot = new_slot - step * cadence_ms
            if prior_slot not in existing_slots:
                slots.append(
                    _fabricate_slot_row(
                        feed, slot=prior_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
                    )
                )
                prior_slots.insert(0, prior_slot)
            step += 1
        for prior_slot in prior_slots:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=prior_slot,
                    mean=value,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
        slots.append(
            _fabricate_slot_row(
                feed, slot=new_slot, cadence_ms=cadence_ms, base_slot_row=base_slot_row
            )
        )
        features.append(
            _fabricate_feature_row(
                feed_id,
                feature_id,
                slot=new_slot,
                mean=value,
                mu=mu,
                sd=sd,
                null_rate=null_rate,
                z=0.0,
            )
        )
    elif anomaly_type == "LATE_BATCH":
        latency = float(feed.get("latencyMin") or 0) + float(feed.get("slaMin") or 60) * 2.0
        slots.append(
            _fabricate_slot_row(
                feed,
                slot=new_slot,
                cadence_ms=cadence_ms,
                base_slot_row=base_slot_row,
                latency_min=latency,
            )
        )
        if feature_id:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=new_slot,
                    mean=mean,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
    elif anomaly_type == "LOW_COMPLETENESS":
        expected = (base_slot_row or {}).get("expected_rows") or 819
        slots.append(
            _fabricate_slot_row(
                feed,
                slot=new_slot,
                cadence_ms=cadence_ms,
                base_slot_row=base_slot_row,
                rows=max(1, int(expected * 0.5)),
            )
        )
        if feature_id:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=new_slot,
                    mean=mean,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
    elif anomaly_type == "REGION_OUTAGE":
        expected = (base_slot_row or {}).get("expected_rows") or 100
        regions = _json_value((base_slot_row or {}).get("region_rows"), {})
        chosen = region
        if chosen is None and regions:
            chosen = next(iter(regions))
        if chosen is None:
            chosen = "S"
        slots.append(
            _fabricate_slot_row(
                feed,
                slot=new_slot,
                cadence_ms=cadence_ms,
                base_slot_row=base_slot_row,
                region_rows={chosen: [0, expected]},
            )
        )
        if feature_id:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=new_slot,
                    mean=mean,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
    elif anomaly_type == "SCHEMA_DRIFT":
        columns = [item["id"] for item in feed.get("features", [])]
        if feature_id and feature_id in columns:
            columns = [name for name in columns if name != feature_id]
        elif columns:
            columns = columns[:-1]
        slots.append(
            _fabricate_slot_row(
                feed,
                slot=new_slot,
                cadence_ms=cadence_ms,
                base_slot_row=base_slot_row,
                columns=columns,
            )
        )
        if feature_id:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=new_slot,
                    mean=mean,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
    elif anomaly_type == "DUPLICATE_BATCH":
        slots.append(
            _fabricate_slot_row(
                feed,
                slot=new_slot,
                cadence_ms=cadence_ms,
                base_slot_row=base_slot_row,
                duplicate=True,
            )
        )
        if feature_id:
            features.append(
                _fabricate_feature_row(
                    feed_id,
                    feature_id,
                    slot=new_slot,
                    mean=mean,
                    mu=mu,
                    sd=sd,
                    null_rate=null_rate,
                    z=0.0,
                )
            )
    else:  # pragma: no cover - guarded by ANOMALY_TYPES at the API boundary
        raise ValueError(f"Unsupported anomaly type: {anomaly_type}")

    # Keep the spread columns inside the physical range so a pure OUTLIER is not also
    # reported as OUT_OF_RANGE; OUT_OF_RANGE keeps its mean outside the range on purpose.
    if feature and feature.get("range"):
        low, high = float(feature["range"][0]), float(feature["range"][1])
        for row in features:
            if low <= row["mean"] <= high:
                row["vmin"] = max(row["vmin"], low)
                row["vmax"] = min(row["vmax"], high)

    return {
        "slots": slots,
        "features": features,
        "severity": severity,
        "message": message,
        "slot": new_slot,
    }


class InjectionStore:
    """Thread-safe runtime set of synthetic injections plus their in-memory alerts."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: list[dict] = []
        self.alerts = MemoryAlertStore()
        self.bus = EventBus()

    def _public(self) -> list[dict]:
        return [
            {
                "id": item["id"],
                "feedId": item["feedId"],
                "featureId": item["featureId"],
                "type": item["type"],
                "region": item["region"],
                "slot": item["slot"],
                "severity": item["severity"],
                "message": item["message"],
                "createdAt": item["createdAt"],
            }
            for item in self._items
        ]

    def active(self) -> list[dict]:
        with self._lock:
            return self._public()

    def rows(self) -> tuple[list[dict], list[dict]]:
        with self._lock:
            slots: list[dict] = []
            features: list[dict] = []
            for item in self._items:
                slots.extend(copy.deepcopy(item["slots"]))
                features.extend(copy.deepcopy(item["features"]))
        return slots, features

    def add(self, item: dict) -> None:
        with self._lock:
            self._items.append(item)

    def remove(self, injection_id: str | None = None) -> None:
        with self._lock:
            if injection_id is None:
                self._items = []
            else:
                self._items = [item for item in self._items if item["id"] != injection_id]

    def clear(self) -> None:
        with self._lock:
            self._items = []
        self.alerts.clear()


_STORE = InjectionStore()


def clear_cache() -> None:
    """Reset injections and alerts (used by tests and after live serving rebuilds)."""
    _STORE.clear()


def has_live_serving_data(root: str | Path | None = None) -> bool:
    """Return True once real crawled serving Parquet files exist under ``serving_path``."""
    from climate_platform.serving import paths as serving_paths

    base = serving_paths.serving_root(root)
    if not base.is_dir():
        return False
    feeds_dir = base / "feeds"
    if feeds_dir.is_dir() and any(feeds_dir.glob("*/slots/**/*.parquet")):
        return True
    hourly_dir = base / "nldas" / "hourly"
    if hourly_dir.is_dir() and any(hourly_dir.glob("date=*/hour=*/cells.parquet")):
        return True
    usdm_dir = base / "usdm" / "history"
    if usdm_dir.is_dir() and any(usdm_dir.glob("**/*.parquet")):
        return True
    return False


def live_serving_signature(root: str | Path | None = None) -> tuple[tuple[str, int, int], ...]:
    """Lightweight fingerprint of live serving Parquet files for SSE auto-refresh."""
    from climate_platform.serving import paths as serving_paths

    base = serving_paths.serving_root(root)
    if not base.is_dir():
        return ()
    entries: list[tuple[str, int, int]] = []
    for path in sorted(base.rglob("*.parquet")):
        try:
            st = path.stat()
        except OSError:
            continue
        entries.append((str(path.relative_to(base)), st.st_mtime_ns, st.st_size))
    return tuple(entries)


class SyntheticContext:
    """Read-only view over the injected rows plus the live serving layer (duck-types demo)."""

    def __init__(self, store: InjectionStore, *, root: str | Path | None = None) -> None:
        self.store = store
        self.root = root
        self.scenario = "synthetic"
        self.alerts = store.alerts
        self.bus = store.bus

    @property
    def catalog_data(self) -> dict:
        return _catalog(self.root)

    def batches(
        self,
        feed_id: str | None = None,
        *,
        from_ms: int | None = None,
        to_ms: int | None = None,
        limit: int = 2000,
    ) -> list[dict]:
        slots, features = self.store.rows()
        if feed_id:
            slots = [row for row in slots if row.get("feed_id") == feed_id]
            features = [row for row in features if row.get("feed_id") == feed_id]
        if from_ms is not None:
            slots = [row for row in slots if row["slot"] >= from_ms]
        if to_ms is not None:
            slots = [row for row in slots if row["slot"] <= to_ms]
        catalog = self.catalog_data
        features_by_slot: dict[int, list[dict]] = {}
        for feature in features:
            features_by_slot.setdefault(feature.get("slot"), []).append(feature)
        slots.sort(key=lambda row: row["slot"])
        return [
            service._batch(row, features_by_slot, {}, catalog_data=catalog)
            for row in slots[-limit:]
        ]

    def outliers(
        self,
        feed_id: str | None = None,
        *,
        from_ms: int | None = None,
        to_ms: int | None = None,
        feature: str | None = None,
        threshold: float = rules.OUTLIER_Z,
        limit: int = 2000,
    ) -> list[dict]:
        _, features = self.store.rows()
        items: list[dict] = []
        for row in features:
            slot = row.get("slot")
            if slot is None:
                continue
            if feed_id and row.get("feed_id") != feed_id:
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
            items.append({"feedId": row.get("feed_id"), "slot": slot, **details})
        items.sort(
            key=lambda item: (item["slot"], abs(item["z"]) if item.get("z") is not None else -1.0)
        )
        return items[-limit:]

    def spatial(self, *, at_ms: int | None = None) -> dict:
        return service.spatial(at_ms=at_ms, root=self.root)

    def usdm_history(self, *, weeks: int | None = None) -> list[dict]:
        return service.usdm_history(weeks=weeks, root=self.root)

    def outlook(self, region_id: str) -> dict:
        return service.outlook(region_id, root=self.root)

    def status_payload(self) -> dict:
        payload = service.status(root=self.root)
        _apply_injected_status(payload, self.store)
        return payload

    def now_ms(self) -> int:
        try:
            now = self.status_payload().get("now")
        except RuntimeError:
            now = None
        return int(now) if now else int(time.time() * 1000)

    def ensure_scanned(self) -> None:  # detection already ran at injection time
        return None


def _apply_injected_status(payload: dict, store: InjectionStore) -> None:
    injected_slots, _ = store.rows()
    if not injected_slots:
        return
    latest: dict[str, int] = {}
    for row in injected_slots:
        feed_id = row.get("feed_id")
        if not feed_id:
            continue
        latest[feed_id] = max(latest.get(feed_id, 0), int(row.get("slot") or 0))
    feeds = payload.setdefault("feeds", [])
    by_id = {feed.get("feedId"): feed for feed in feeds}
    next_slots = payload.setdefault("nextSlot", {})
    for feed_id, slot in latest.items():
        feed = by_id.get(feed_id)
        if feed is None:
            continue
        cadence_ms = int(feed.get("cadenceSeconds") or 0) * 1000
        current = feed.get("latestSlot")
        feed["latestSlot"] = max(current or 0, slot) if current is not None else slot
        feed["batches"] = int(feed.get("batches") or 0) + 1
        if cadence_ms > 0:
            feed["nextSlot"] = feed["latestSlot"] + cadence_ms
            next_slots[feed_id] = feed["nextSlot"]
        payload["now"] = max(int(payload.get("now") or 0), feed["latestSlot"] + 3_600_000)
    payload["demoScenario"] = "synthetic"
    payload["synthetic"] = True


def active_overlay(*, root: str | Path | None = None) -> tuple[SyntheticContext | None, bool]:
    """Return ``(ctx, has_live)``; ctx is present only while an injection is active."""
    has_live = has_live_serving_data(root)
    if not _STORE.active():
        return None, has_live
    return SyntheticContext(_STORE, root=root), has_live


def _tag(rows: list[dict], source: str) -> list[dict]:
    tagged = []
    for row in rows:
        item = dict(row)
        item.setdefault("source", source)
        tagged.append(item)
    return tagged


def merge_catalog(ctx: SyntheticContext) -> dict:
    """Live catalog (injections do not change catalog shape)."""
    return service.catalog(root=ctx.root)


def merge_batches(
    ctx: SyntheticContext,
    feed_id: str | None = None,
    *,
    from_ms: int | None = None,
    to_ms: int | None = None,
    limit: int = 2000,
) -> list[dict]:
    """Combine injected batches with live crawled batches (an injected fault wins on overlap).

    The dashboard injects on the *next* slot of its own clock, which usually already carries a
    real crawled batch (the serving log spans the whole dataset while the demo clock time-travels
    inside it). The synthetic row therefore replaces the live row for that exact slot so the
    fabricated fault is what the next arrival shows; live rows elsewhere are untouched.
    """
    injected_rows = ctx.batches(feed_id, from_ms=from_ms, to_ms=to_ms, limit=limit)
    live_rows = service.batches(feed_id, from_ms=from_ms, to_ms=to_ms, limit=limit, root=ctx.root)
    by_feed: dict[str, dict[tuple[int, bool, str], dict]] = {}
    feed_order: list[str] = []

    def _add(batch: dict, *, replace_slot_key: bool) -> None:
        fid = str(batch.get("feedId") or "")
        if fid not in by_feed:
            by_feed[fid] = {}
            feed_order.append(fid)
        bucket = by_feed[fid]
        slot = int(batch["slot"])
        dup = bool(batch.get("duplicate"))
        if replace_slot_key:
            for existing_key in [key for key in bucket if key[0] == slot and key[1] == dup]:
                del bucket[existing_key]
        bucket[(slot, dup, str(batch.get("id") or ""))] = batch

    for row in live_rows:
        _add(_tag([row], "live")[0], replace_slot_key=False)
    for row in injected_rows:
        _add(_tag([row], "synthetic")[0], replace_slot_key=True)

    merged: list[dict] = []
    for fid in feed_order:
        ordered = sorted(
            by_feed[fid].values(),
            key=lambda item: (item["slot"], 1 if item.get("duplicate") else 0),
        )
        merged.extend(ordered[-limit:])
    return merged


def merge_outliers(
    ctx: SyntheticContext,
    feed_id: str | None = None,
    *,
    from_ms: int | None = None,
    to_ms: int | None = None,
    feature: str | None = None,
    threshold: float = rules.OUTLIER_Z,
    limit: int = 2000,
) -> list[dict]:
    injected = ctx.outliers(
        feed_id, from_ms=from_ms, to_ms=to_ms, feature=feature, threshold=threshold, limit=limit
    )
    live = service.outliers(
        feed_id,
        from_ms=from_ms,
        to_ms=to_ms,
        feature=feature,
        threshold=threshold,
        limit=limit,
        root=ctx.root,
    )
    by_feed: dict[str, dict[tuple[str, int], dict]] = {}
    feed_order: list[str] = []
    # Injected rows are added last so a synthetic fault wins on an exact (feature, slot)
    # overlap, matching merge_batches where the injected batch overrides the live one.
    for item in live + injected:
        fid = str(item.get("feedId") or "")
        if fid not in by_feed:
            by_feed[fid] = {}
            feed_order.append(fid)
        by_feed[fid][(str(item.get("featureId") or ""), int(item["slot"]))] = item
    merged: list[dict] = []
    for fid in feed_order:
        ordered = sorted(
            by_feed[fid].values(),
            key=lambda item: (item["slot"], abs(item["z"]) if item.get("z") is not None else -1.0),
        )
        merged.extend(ordered[-limit:])
    return merged


def merge_status(ctx: SyntheticContext) -> dict:
    return ctx.status_payload()


def merge_spatial(ctx: SyntheticContext, *, at_ms: int | None = None) -> dict:
    return ctx.spatial(at_ms=at_ms)


def merge_usdm_history(ctx: SyntheticContext, *, weeks: int | None = None) -> list[dict]:
    return ctx.usdm_history(weeks=weeks)


def merge_outlook(ctx: SyntheticContext, region_id: str) -> dict:
    return ctx.outlook(region_id)


def merge_alerts(
    ctx: SyntheticContext,
    *,
    status: str | None = None,
    include_live: bool = False,
    from_ms: int | None = None,
    to_ms: int | None = None,
    at_ms: int | None = None,
    limit: int = 500,
    offset: int = 0,
) -> list[dict]:
    """Return injected alerts combined with live SQLite alerts (live first, deduplicated)."""
    from climate_platform.modules.monitor import alerts as alert_store

    injected_rows = ctx.alerts.list_alerts(status=status, limit=5000)
    live_rows = (
        alert_store.list_alerts(status=status, limit=5000)
        if (include_live or alert_store.db_path().exists())
        else []
    )
    seen: set[str] = set()
    combined: list[dict] = []
    for row in live_rows:
        alert_id = str(row.get("id") or "")
        if alert_id in seen:
            continue
        seen.add(alert_id)
        tagged = dict(row)
        tagged.setdefault("source", "live")
        combined.append(tagged)
    for row in injected_rows:
        alert_id = str(row.get("id") or "")
        if alert_id in seen:
            continue
        seen.add(alert_id)
        tagged = dict(row)
        tagged.setdefault("source", "synthetic")
        combined.append(tagged)
    clipped = [alert_store.as_of(row, at_ms) for row in combined]
    combined = [row for row in clipped if row is not None]
    combined = [row for row in combined if alert_store.in_window(row, from_ms, to_ms)]
    combined.sort(
        key=lambda row: (
            row.get("status") == "resolved",
            -(row.get("lastSlot") or row.get("lastAt") or 0),
        )
    )
    offset = max(0, offset)
    limit = max(1, min(limit, 20000))
    return combined[offset : offset + limit]


def _run_detection(feed: dict, root=None) -> int:
    """Detect over the real rows plus every injected row for one feed."""
    feed_id = feed["id"]
    slots_real = _safe_feed_rows(feed_id, "slots", root)
    feats_real = _safe_feed_rows(feed_id, "features", root)
    injected_slots, injected_features = _STORE.rows()

    slot_map = {row.get("slot"): row for row in slots_real}
    for row in injected_slots:
        if row.get("feed_id") == feed_id:
            slot_map[row.get("slot")] = row
    feature_map: dict[tuple[int, str], dict] = {}
    for row in feats_real:
        feature_map[(row.get("slot"), row.get("feature_id"))] = row
    for row in injected_features:
        if row.get("feed_id") == feed_id:
            feature_map[(row.get("slot"), row.get("feature_id"))] = row
    features_by_slot: dict[int, list[dict]] = {}
    for (slot, _feature_id), row in feature_map.items():
        features_by_slot.setdefault(slot, []).append(row)

    catalog = _catalog(root)
    before = len(_STORE.alerts.list_alerts(limit=5000))
    rules.scan_feed_rows(
        feed, list(slot_map.values()), features_by_slot, _STORE.alerts, catalog_data=catalog
    )
    after = len(_STORE.alerts.list_alerts(limit=5000))
    return max(0, after - before)


def incident_state(root: str | Path | None = None) -> dict:
    """Describe the injectable targets, anomaly types, and what is currently injected."""
    catalog = _catalog(root)
    feeds = [
        {
            "feedId": feed["id"],
            "name": feed.get("name") or feed["id"],
            "datasetId": feed.get("datasetId"),
            "cadence": feed.get("cadence"),
            "features": [
                {
                    "id": feature["id"],
                    "label": feature.get("label") or feature["id"],
                    "unit": feature.get("unit"),
                    "range": feature.get("range"),
                    "flat": bool(feature.get("flat")),
                }
                for feature in feed.get("features", [])
            ],
        }
        for feed in _flatten_feeds(catalog)
    ]
    types = [
        {
            "id": name,
            "label": spec["label"],
            "scope": spec["scope"],
            "severity": rules.SEVERITY.get(name, "warning"),
        }
        for name, spec in ANOMALY_TYPES.items()
    ]
    active = _STORE.active()
    return {
        "feeds": feeds,
        "types": types,
        "active": active,
        "activeList": [item["id"] for item in active],
        "alerts": len(_STORE.alerts.list_alerts(limit=5000)),
        "hasLive": has_live_serving_data(root),
    }


def inject_incidents(
    feed_id: str,
    anomaly_type: str,
    *,
    feature_id: str | None = None,
    region: str | None = None,
    root: str | Path | None = None,
    slot: int | None = None,
) -> dict:
    """Fabricate one abnormal batch, store it, run detection, and return the new state."""
    catalog = _catalog(root)
    feed = _feed_by_id(feed_id, catalog)
    if feed is None:
        raise ValueError(f"Unknown feed: {feed_id!r}")
    if anomaly_type not in ANOMALY_TYPES:
        raise ValueError(f"Unknown anomaly type: {anomaly_type!r}")
    scope = ANOMALY_TYPES[anomaly_type]["scope"]
    feature = _feature_by_id(feed, feature_id)
    if scope == "feature" and feature is None:
        raise ValueError(f"Unknown feature for feed {feed_id!r}: {feature_id!r}")
    if feature_id is not None and feature is None:
        raise ValueError(f"Unknown feature for feed {feed_id!r}: {feature_id!r}")
    if anomaly_type == "FLATLINE" and not (feature and feature.get("flat")):
        raise ValueError(f"Feature {feature_id!r} không hỗ trợ FLATLINE (flat=false)")
    if slot is not None:
        if isinstance(slot, bool) or not isinstance(slot, int) or slot <= 0:
            raise ValueError(f"slot must be a positive epoch-ms integer: {slot!r}")

    fabricated = fabricate(feed, feature, anomaly_type, region=region, root=root, slot=slot)
    item = {
        "id": uuid.uuid4().hex,
        "feedId": feed_id,
        "featureId": feature_id,
        "type": anomaly_type,
        "region": region,
        "slot": fabricated["slot"],
        "severity": fabricated["severity"],
        "message": fabricated["message"],
        "createdAt": _now_iso(),
        "slots": fabricated["slots"],
        "features": fabricated["features"],
    }
    _STORE.add(item)
    _run_detection(feed, root=root)
    _STORE.bus.publish({"type": "reset"})
    batch = None
    injected = SyntheticContext(_STORE, root=root).batches(feed_id, limit=1)
    if injected:
        batch = injected[-1]
    return {
        **incident_state(root),
        "injected": _STORE.active()[-1:],
        "batch": batch,
        "alerts": len(_STORE.alerts.list_alerts(limit=5000)),
    }


def clear_incidents(*, injection_id: str | None = None, root: str | Path | None = None) -> dict:
    """Remove one injection (by id) or every injection when ``injection_id`` is None."""
    _STORE.remove(injection_id)
    # Recompute alerts for whatever still remains so a cleared incident stops being reported.
    _STORE.alerts.clear()
    remaining_slots, _ = _STORE.rows()
    remaining_feeds = {row.get("feed_id") for row in remaining_slots if row.get("feed_id")}
    if remaining_feeds:
        catalog = _catalog(root)
        for feed_id in remaining_feeds:
            feed = _feed_by_id(feed_id, catalog)
            if feed is not None:
                _run_detection(feed, root=root)
    _STORE.bus.publish({"type": "reset"})
    return incident_state(root)
