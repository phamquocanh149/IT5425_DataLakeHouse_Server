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


def fallback_context(
    *, live_root: str | Path | None = None, demo_dir: str | Path | None = None
) -> DemoScenarioContext | None:
    """Return the configured demo fallback context when live serving is empty, else None."""
    scenario = (settings.MONITOR_DEMO_FALLBACK or "").strip()
    if not scenario:
        return None
    if has_live_serving_data(live_root):
        return None
    try:
        return get_context(scenario, root=demo_dir)
    except (ValueError, FileNotFoundError):
        return None
