"""Isolated demo mode for monitoring scenarios (e.g. ``test-data/artifacts/isolated``).

Reads prebuilt scenario serving trees strictly read-only and evaluates them through the real
:mod:`climate_platform.modules.monitor.service` and :mod:`climate_platform.modules.monitor.rules`
code, while storing alert state strictly in memory so production ``data_lake/serving`` and
``metadata/monitor.sqlite3`` are never touched.
"""

from __future__ import annotations

import copy
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path

from climate_platform.common.errors import PortalError
from climate_platform.common.fs import contained
from climate_platform.config import settings
from climate_platform.modules.monitor import rules, service
from climate_platform.modules.monitor.alerts import VALID_STATUSES
from climate_platform.modules.monitor.events import EventBus

_SCENARIO_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _epoch(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)
    except ValueError:
        return None


class DemoAlertStore:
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
            rows = [r for r in self._rows if status is None or r["status"] == status]
            return [self._project(r) for r in rows[:capped]]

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


def _normalize_synthetic_catalog(catalog_data: dict, serving_dir: Path) -> dict:
    """Align synthetic fixture weekly ``weekday`` with JS ``Date.getUTCDay()`` (0=Sun..6=Sat)."""
    if not isinstance(catalog_data, dict) or not catalog_data.get("synthetic"):
        return catalog_data
    normalized = copy.deepcopy(catalog_data)
    for dataset in normalized.get("datasets", []):
        for feed in dataset.get("feeds", []):
            if feed.get("cadence") != "weekly":
                continue
            try:
                slots = service._feed_rows(feed["id"], "slots", serving_dir)
            except RuntimeError:
                slots = []
            if slots:
                sample_slot = slots[-1].get("slot")
                if sample_slot is not None:
                    dt = datetime.fromtimestamp(sample_slot / 1000.0, tz=timezone.utc)
                    feed["weekday"] = (dt.weekday() + 1) % 7
    return normalized


class DemoScenarioContext:
    """Read-only serving tree + isolated in-memory alert store and SSE bus for one scenario."""

    def __init__(self, scenario: str, serving_dir: Path) -> None:
        self.scenario = scenario
        self.serving_dir = serving_dir
        self.alerts = DemoAlertStore()
        self.bus = EventBus()
        self._lock = threading.Lock()
        self._scanned = False
        self._catalog_data = _normalize_synthetic_catalog(
            service.catalog(root=serving_dir), serving_dir
        )
        self._as_of_ms: int | None = None

    @property
    def catalog_data(self) -> dict:
        return self._catalog_data

    def status_payload(self) -> dict:
        """Return serving status anchored 1h past the newest batch so UI windows include it."""
        payload = service.status(root=self.serving_dir)
        now_ms = self._as_of_ms
        if now_ms is None:
            latest_slots = [
                feed["latestSlot"]
                for feed in payload.get("feeds", [])
                if feed.get("latestSlot") is not None
            ]
            if latest_slots:
                now_ms = max(latest_slots) + 3_600_000
                self._as_of_ms = now_ms
        if now_ms is not None:
            payload["now"] = now_ms
        return payload

    def now_ms(self) -> int:
        if self._as_of_ms is None:
            try:
                self.status_payload()
            except RuntimeError:
                pass
        if self._as_of_ms is not None:
            return self._as_of_ms
        return int(time.time() * 1000)

    def ensure_scanned(self) -> None:
        if self._scanned:
            return
        with self._lock:
            if self._scanned:
                return
            rules.scan(
                root=self.serving_dir,
                alert_store=self.alerts,
                catalog_data=self._catalog_data,
            )
            self._scanned = True

    def reset(self) -> dict:
        with self._lock:
            self.alerts.clear()
            self._scanned = False
            result = rules.scan(
                root=self.serving_dir,
                alert_store=self.alerts,
                catalog_data=self._catalog_data,
            )
            self._scanned = True
            return {"scenario": self.scenario, "reset": True, **result}


_CONTEXTS: dict[tuple[str, str], DemoScenarioContext] = {}
_CONTEXT_LOCK = threading.Lock()


def clear_cache() -> None:
    """Clear cached scenario contexts (used by tests)."""
    with _CONTEXT_LOCK:
        _CONTEXTS.clear()


def demo_root(root: str | Path | None = None) -> Path:
    return Path(root) if root is not None else settings.monitor_demo_path


def resolve_scenario_serving(scenario: str, *, root: str | Path | None = None) -> Path:
    """Validate ``scenario`` safely and return its ``incident/serving`` directory."""
    if not isinstance(scenario, str) or not _SCENARIO_RE.fullmatch(scenario):
        raise ValueError(f"Invalid demo scenario name: {scenario!r}")
    base = demo_root(root)
    if not base.is_dir():
        raise FileNotFoundError(f"Demo root not found: {base}")
    try:
        scenario_dir = contained(base, scenario)
    except PortalError as exc:
        raise ValueError(f"Invalid demo scenario path: {scenario!r}") from exc
    serving_dir = scenario_dir / "incident" / "serving"
    if not serving_dir.is_dir():
        raise FileNotFoundError(f"Demo scenario not found: {scenario}")
    return serving_dir


def list_scenarios(*, root: str | Path | None = None) -> list[str]:
    """List every available scenario under ``demo_root`` that has an ``incident/serving`` tree."""
    base = demo_root(root)
    if not base.is_dir():
        return []
    scenarios: list[str] = []
    for entry in sorted(base.iterdir(), key=lambda path: path.name):
        if not entry.is_dir() or not _SCENARIO_RE.fullmatch(entry.name):
            continue
        if (entry / "incident" / "serving").is_dir():
            scenarios.append(entry.name)
    return scenarios


def get_context(scenario: str, *, root: str | Path | None = None) -> DemoScenarioContext:
    serving_dir = resolve_scenario_serving(scenario, root=root)
    key = (str(serving_dir.resolve()), scenario)
    with _CONTEXT_LOCK:
        context = _CONTEXTS.get(key)
        if context is None:
            context = DemoScenarioContext(scenario, serving_dir)
            _CONTEXTS[key] = context
        return context


def has_live_serving_data(root: str | Path | None = None) -> bool:
    """Return True once real crawled serving Parquet files exist under ``settings.serving_path``."""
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


def demo_mode() -> str:
    """Return normalized ``MONITOR_DEMO_MODE`` (``'merge'`` or ``'fallback'``)."""
    mode = (settings.MONITOR_DEMO_MODE or "merge").strip().lower()
    return "fallback" if mode == "fallback" else "merge"


def configured_context(*, demo_dir: str | Path | None = None) -> DemoScenarioContext | None:
    """Return the configured ``MONITOR_DEMO_FALLBACK`` context regardless of live data."""
    scenario = (settings.MONITOR_DEMO_FALLBACK or "").strip()
    if not scenario:
        return None
    try:
        return get_context(scenario, root=demo_dir)
    except (ValueError, FileNotFoundError):
        return None


def fallback_context(
    *, live_root: str | Path | None = None, demo_dir: str | Path | None = None
) -> DemoScenarioContext | None:
    """Return the configured demo fallback context when live serving is empty, else None."""
    if has_live_serving_data(live_root):
        return None
    return configured_context(demo_dir=demo_dir)


def active_overlay(
    *, live_root: str | Path | None = None, demo_dir: str | Path | None = None
) -> tuple[DemoScenarioContext | None, bool]:
    """Resolve ``(demo_ctx, has_live)`` according to ``MONITOR_DEMO_MODE``.

    - ``merge`` (default): keeps ``demo_ctx`` active even after live serving is populated so
      crawled batches/outliers/alerts append alongside the test-data scenario.
    - ``fallback``: drops ``demo_ctx`` as soon as live serving contains crawled Parquet files.
    """
    has_live = has_live_serving_data(live_root)
    ctx = configured_context(demo_dir=demo_dir)
    if ctx is None:
        return None, has_live
    if demo_mode() == "fallback" and has_live:
        return None, True
    return ctx, has_live


def _feed_has_live_slots(feed_id: str, live_root: str | Path | None = None) -> bool:
    from climate_platform.serving import paths as serving_paths

    slots_dir = serving_paths.serving_root(live_root) / "feeds" / feed_id / "slots"
    return slots_dir.is_dir() and any(slots_dir.glob("**/*.parquet"))


def merge_catalog(ctx: DemoScenarioContext, *, live_root: str | Path | None = None) -> dict:
    """Merge live catalog with the test-data scenario catalog.

    Feeds that already have crawled live slots keep live cadence metadata; feeds that have not
    been crawled yet preserve test-data cadence metadata so their batches plot cleanly.
    """
    live_cat = copy.deepcopy(service.catalog(root=live_root))
    demo_feeds: dict[str, dict] = {}
    for dataset in ctx.catalog_data.get("datasets", []):
        for feed in dataset.get("feeds", []):
            demo_feeds[feed["id"]] = feed

    for dataset in live_cat.get("datasets", []):
        for feed in dataset.get("feeds", []):
            demo_feed = demo_feeds.get(feed["id"])
            if not demo_feed:
                continue
            if not _feed_has_live_slots(feed["id"], live_root):
                for key in ("cadence", "weekday", "atHour", "latencyMin", "slaMin", "unitRows"):
                    if key in demo_feed:
                        feed[key] = demo_feed[key]
            existing_ids = {f["id"] for f in feed.get("features", [])}
            merged_features = list(feed.get("features", []))
            for demo_feat in demo_feed.get("features", []):
                if demo_feat["id"] not in existing_ids:
                    merged_features.append(copy.deepcopy(demo_feat))
                    existing_ids.add(demo_feat["id"])
            feed["features"] = merged_features

    live_cat["demoScenario"] = ctx.scenario
    live_cat["merged"] = True
    return live_cat


def merge_batches(
    ctx: DemoScenarioContext,
    feed_id: str | None = None,
    *,
    from_ms: int | None = None,
    to_ms: int | None = None,
    limit: int = 2000,
    live_root: str | Path | None = None,
) -> list[dict]:
    """Combine test-data batches with live crawled batches per feed (live wins on exact overlap)."""
    demo_rows = service.batches(
        feed_id,
        from_ms=from_ms,
        to_ms=to_ms,
        limit=limit,
        root=ctx.serving_dir,
        catalog_data=ctx.catalog_data,
    )
    live_rows = service.batches(
        feed_id,
        from_ms=from_ms,
        to_ms=to_ms,
        limit=limit,
        root=live_root,
    )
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
            for existing_key in [k for k in bucket if k[0] == slot and k[1] == dup]:
                del bucket[existing_key]
        key = (slot, dup, str(batch.get("id") or ""))
        bucket[key] = batch

    for row in demo_rows:
        tagged = dict(row)
        tagged.setdefault("source", "test-data")
        _add(tagged, replace_slot_key=False)
    for row in live_rows:
        tagged = dict(row)
        tagged.setdefault("source", "live")
        _add(tagged, replace_slot_key=True)

    merged: list[dict] = []
    for fid in feed_order:
        ordered = sorted(
            by_feed[fid].values(),
            key=lambda item: (item["slot"], 1 if item.get("duplicate") else 0),
        )
        merged.extend(ordered[-limit:])
    return merged


def merge_outliers(
    ctx: DemoScenarioContext,
    feed_id: str | None = None,
    *,
    from_ms: int | None = None,
    to_ms: int | None = None,
    feature: str | None = None,
    threshold: float = rules.OUTLIER_Z,
    limit: int = 2000,
    live_root: str | Path | None = None,
) -> list[dict]:
    """Combine test-data outliers with live crawled outliers (live wins on same feed/feature/slot)."""
    demo_items = service.outliers(
        feed_id,
        from_ms=from_ms,
        to_ms=to_ms,
        feature=feature,
        threshold=threshold,
        limit=limit,
        root=ctx.serving_dir,
        catalog_data=ctx.catalog_data,
    )
    live_items = service.outliers(
        feed_id,
        from_ms=from_ms,
        to_ms=to_ms,
        feature=feature,
        threshold=threshold,
        limit=limit,
        root=live_root,
    )
    by_feed: dict[str, dict[tuple[str, int], dict]] = {}
    feed_order: list[str] = []
    for item in demo_items + live_items:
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


def merge_status(ctx: DemoScenarioContext, *, live_root: str | Path | None = None) -> dict:
    """Combine test-data and live status summaries, anchoring ``now`` past the newest slot."""
    demo_st = ctx.status_payload()
    live_st = service.status(root=live_root)
    demo_by_id = {f["feedId"]: f for f in demo_st.get("feeds", [])}
    live_by_id = {f["feedId"]: f for f in live_st.get("feeds", [])}

    feed_ids: list[str] = []
    for fid in list(live_by_id) + list(demo_by_id):
        if fid not in feed_ids:
            feed_ids.append(fid)

    feeds = []
    next_slots: dict[str, int | None] = {}
    latest_candidates: list[int] = []
    for fid in feed_ids:
        live_f = live_by_id.get(fid)
        demo_f = demo_by_id.get(fid)
        live_batches = int((live_f or {}).get("batches") or 0)
        demo_batches = int((demo_f or {}).get("batches") or 0)
        slots = [
            s
            for s in ((live_f or {}).get("latestSlot"), (demo_f or {}).get("latestSlot"))
            if s is not None
        ]
        latest = max(slots) if slots else None
        if latest is not None:
            latest_candidates.append(latest)
        base = live_f if (live_f and live_batches > 0) else (demo_f or live_f or {})
        cadence_sec = int(base.get("cadenceSeconds") or 0)
        next_slot = (
            latest + cadence_sec * 1000 if (latest is not None and cadence_sec > 0) else None
        )
        next_slots[fid] = next_slot
        feeds.append(
            {
                "feedId": fid,
                "datasetId": base.get("datasetId"),
                "cadenceSeconds": cadence_sec,
                "latestSlot": latest,
                "nextSlot": next_slot,
                "batches": live_batches + demo_batches,
            }
        )

    now_ms = (max(latest_candidates) + 3_600_000) if latest_candidates else live_st["now"]
    return {
        "now": now_ms,
        "feeds": feeds,
        "running": live_st.get("running", []),
        "nextSlot": next_slots,
        "demoScenario": ctx.scenario,
        "merged": True,
    }


def merge_spatial(
    ctx: DemoScenarioContext,
    *,
    at_ms: int | None = None,
    live_root: str | Path | None = None,
) -> dict:
    """Return live spatial cells when available, keeping test-data cells and merging gages."""
    demo_sp = service.spatial(at_ms=at_ms, root=ctx.serving_dir)
    live_sp = service.spatial(at_ms=at_ms, root=live_root)
    use_live_cells = bool(live_sp.get("cells"))
    if use_live_cells and at_ms is not None:
        live_files = service._cell_files(live_root)
        if live_files:
            first_live_ms = service._epoch_ms(live_files[0][0], live_files[0][1])
            if at_ms < first_live_ms and demo_sp.get("cells"):
                use_live_cells = False
    cells = live_sp["cells"] if use_live_cells else demo_sp["cells"]
    at_val = live_sp["at"] if use_live_cells else demo_sp["at"]
    gages = live_sp["gages"] or demo_sp["gages"]
    usdm_slots = [s for s in (live_sp.get("usdmSlot"), demo_sp.get("usdmSlot")) if s is not None]
    return {
        "at": at_val,
        "usdmSlot": max(usdm_slots) if usdm_slots else None,
        "cells": cells,
        "gages": gages,
    }


def merge_usdm_history(
    ctx: DemoScenarioContext,
    *,
    weeks: int | None = None,
    live_root: str | Path | None = None,
) -> list[dict]:
    """Merge USDM history while keeping ``levels`` vector length consistent for dashboard charts."""
    demo_hist = service.usdm_history(root=ctx.serving_dir)
    live_hist = service.usdm_history(root=live_root)
    if not live_hist:
        series = demo_hist
    elif not demo_hist:
        series = live_hist
    elif len(live_hist[-1]["levels"]) == len(demo_hist[-1]["levels"]):
        by_week = {item["weekDate"]: item for item in demo_hist}
        for item in live_hist:
            by_week[item["weekDate"]] = item
        series = [by_week[w] for w in sorted(by_week)]
    else:
        # Different grid resolution between fixture and live serving: align with spatial cells.
        series = live_hist if service._cell_files(live_root) else demo_hist
    if weeks:
        series = series[-int(weeks) :]
    return series


def merge_outlook(
    ctx: DemoScenarioContext,
    region_id: str,
    *,
    live_root: str | Path | None = None,
) -> dict:
    """Combine regional outlook series from test-data and live serving."""
    demo_out = service.outlook(region_id, root=ctx.serving_dir)
    live_out = service.outlook(region_id, root=live_root)

    def _merge_points(first: list[dict], second: list[dict]) -> list[dict]:
        by_t = {item["t"]: item for item in first}
        for item in second:
            by_t[item["t"]] = item
        return [by_t[t] for t in sorted(by_t)][-24:]

    hist = _merge_points(demo_out.get("hist", []), live_out.get("hist", []))
    usdm = _merge_points(demo_out.get("usdm", []), live_out.get("usdm", []))
    fc = live_out.get("fc") or demo_out.get("fc") or []
    at_vals = [v for v in (demo_out.get("at"), live_out.get("at")) if v is not None]
    return {
        "regionId": region_id,
        "at": max(at_vals) if at_vals else None,
        "cells": live_out.get("cells") or demo_out.get("cells") or 0,
        "hist": hist,
        "usdm": usdm,
        "fc": fc,
        "method": "serving-cells+rf-t1" if fc else "serving-cells",
    }


def merge_alerts(
    ctx: DemoScenarioContext,
    *,
    status: str | None = None,
    include_live: bool = False,
) -> list[dict]:
    """Return test-data alerts combined with live SQLite alerts (live first, deduplicated)."""
    from climate_platform.modules.monitor import alerts as alert_store

    ctx.ensure_scanned()
    demo_rows = ctx.alerts.list_alerts(status=status)
    live_rows = (
        alert_store.list_alerts(status=status)
        if (include_live or alert_store.db_path().exists())
        else []
    )
    seen: set[str] = set()
    combined: list[dict] = []
    for row in live_rows:
        aid = str(row.get("id") or "")
        if aid in seen:
            continue
        seen.add(aid)
        tagged = dict(row)
        tagged.setdefault("source", "live")
        combined.append(tagged)
    for row in demo_rows:
        aid = str(row.get("id") or "")
        if aid in seen:
            continue
        seen.add(aid)
        tagged = dict(row)
        tagged.setdefault("source", "test-data")
        combined.append(tagged)
    return combined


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
