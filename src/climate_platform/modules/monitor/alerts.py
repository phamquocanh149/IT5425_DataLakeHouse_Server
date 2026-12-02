"""Alert ledger for the monitoring dashboard (``metadata/monitor.sqlite3``).

ORM-only access to the :class:`climate_platform.entity.monitor.Alert` table, with the same
short-lived-connection contract as the other repositories. Rows are stored with the ledger
columns and projected to the dashboard ``Alert`` contract (``type/runbookId/datasetId/...``);
the extra contract fields live in ``meta_json`` so no schema migration is needed.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone

from sqlalchemy import insert, select, update

from climate_platform.config import settings
from climate_platform.entity.monitor import Alert, MonitorBase
from climate_platform.repositories.database import connection, engine_for, retry_locked

_INITIALIZED = set()
_LOCK = threading.Lock()

VALID_STATUSES = ("open", "ack", "resolved")


def db_path():
    return settings.metadata_path / "monitor.sqlite3"


def initialize():
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    retry_locked(
        lambda: MonitorBase.metadata.create_all(engine_for(path, mode="rwc", busy_timeout=30)),
        timeout=30,
    )


def initialize_once():
    key = str(db_path().resolve())
    with _LOCK:
        if key in _INITIALIZED:
            return
        initialize()
        _INITIALIZED.add(key)


def _epoch(iso):
    if not iso:
        return None
    try:
        return int(datetime.fromisoformat(iso).timestamp() * 1000)
    except ValueError:
        return None


def _meta(mapping) -> dict:
    raw = mapping.get("meta_json")
    return json.loads(raw) if raw else {}


def _row(mapping) -> dict:
    meta = _meta(mapping)
    first_at = _epoch(mapping["created_at"])
    last_at = meta.get("lastAt", first_at)
    return {
        "id": mapping["alert_id"],
        "type": mapping["rule_id"],
        "runbookId": mapping["rule_id"],
        "severity": mapping["severity"],
        "datasetId": meta.get("datasetId"),
        "feedId": mapping["feed_id"],
        "featureId": meta.get("featureId"),
        "region": meta.get("region"),
        "slot": mapping["slot"],
        "lastSlot": meta.get("lastSlot", mapping["slot"]),
        "batchIds": meta.get("batchIds", []),
        "firstAt": first_at,
        "lastAt": last_at,
        "count": int(meta.get("count", 1)),
        "message": mapping["message"],
        "detail": meta.get("detail"),
        "status": mapping["status"],
        "note": meta.get("note", ""),
        "where": meta.get("where"),
        "createdAt": mapping["created_at"],
        "updatedAt": mapping["updated_at"],
    }


def create(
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
    initialize_once()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    payload = dict(meta or {})
    payload.setdefault("count", 1)
    payload.setdefault("lastAt", _epoch(now))
    payload.setdefault("lastSlot", slot)
    values = {
        "alert_id": alert_id or uuid.uuid4().hex,
        "rule_id": rule_id,
        "feed_id": feed_id,
        "severity": severity,
        "status": status,
        "slot": slot,
        "message": message,
        "created_at": now,
        "updated_at": now,
        "meta_json": json.dumps(payload),
    }
    with connection(db_path()) as db:
        db.execute(insert(Alert).values(**values))
    return _row(values)


def list_alerts(*, status: str | None = None, limit: int = 500) -> list[dict]:
    initialize_once()
    statement = select(Alert).order_by(Alert.created_at.desc()).limit(max(1, min(limit, 5000)))
    if status:
        statement = (
            select(Alert)
            .where(Alert.status == status)
            .order_by(Alert.created_at.desc())
            .limit(max(1, min(limit, 5000)))
        )
    with connection(db_path()) as db:
        return [_row(dict(row)) for row in db.execute(statement).mappings().all()]


def _recent_open(rule_id, feed_id, *, feature_id=None, region=None):
    with connection(db_path()) as db:
        rows = (
            db.execute(
                select(Alert)
                .where(Alert.rule_id == rule_id, Alert.feed_id == feed_id, Alert.status == "open")
                .order_by(Alert.created_at.desc())
                .limit(20)
            )
            .mappings()
            .all()
        )
    for row in rows:
        meta = _meta(row)
        if meta.get("featureId") == feature_id and meta.get("region") == region:
            return dict(row)
    return None


def upsert_grouped(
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
    """Create an alert, or increment the count of the same open alert inside ``window_ms``."""
    initialize_once()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    now_ms = _epoch(now)
    existing = _recent_open(rule_id, feed_id, feature_id=feature_id, region=region)
    if existing is not None:
        meta = _meta(existing)
        last_at = meta.get("lastAt") or _epoch(existing["created_at"]) or now_ms
        if window_ms is None or now_ms - last_at <= window_ms:
            meta["count"] = int(meta.get("count", 1)) + 1
            meta["lastAt"] = now_ms
            meta["lastSlot"] = max(meta.get("lastSlot") or 0, slot or 0)
            if detail:
                meta["detail"] = detail
            batch_ids = meta.get("batchIds", [])
            if batch_id and batch_id not in batch_ids:
                batch_ids.append(batch_id)
            meta["batchIds"] = batch_ids
            if where is not None:
                meta["where"] = where
            with connection(db_path()) as db:
                db.execute(
                    update(Alert)
                    .where(Alert.alert_id == existing["alert_id"])
                    .values(
                        severity=severity,
                        message=message,
                        updated_at=now,
                        meta_json=json.dumps(meta),
                    )
                )
            existing.update(
                {
                    "severity": severity,
                    "message": message,
                    "updated_at": now,
                    "meta_json": json.dumps(meta),
                }
            )
            return _row(existing)
    return create(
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


def set_status(alert_id: str, status: str, note: str | None = None) -> dict | None:
    if status not in VALID_STATUSES:
        raise ValueError(f"Invalid alert status: {status}")
    initialize_once()
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with connection(db_path()) as db:
        row = db.execute(select(Alert).where(Alert.alert_id == alert_id)).mappings().first()
        if row is None:
            return None
        meta = _meta(row)
        if note is not None:
            meta["note"] = note
        result = db.execute(
            update(Alert)
            .where(Alert.alert_id == alert_id)
            .values(status=status, updated_at=now, meta_json=json.dumps(meta))
        )
        if result.rowcount == 0:
            return None
        row = db.execute(select(Alert).where(Alert.alert_id == alert_id)).mappings().first()
    return _row(dict(row)) if row else None
