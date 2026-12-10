"""Alert ledger for the monitoring dashboard (``metadata/monitor.sqlite3``).

ORM-only access to the :class:`climate_platform.entity.monitor.Alert` table, with the same
short-lived-connection contract as the other repositories. Rows are stored with the ledger
columns and projected to the dashboard ``Alert`` contract (``type/runbookId/datasetId/...``);
the extra contract fields live in ``meta_json`` so no schema migration is needed.

A scan is **idempotent and data-anchored**. Every hit is de-duplicated by ``batch_id`` (or
slot), ``count`` is the number of distinct hits, and grouping uses the *data* slot window
instead of the wall-clock scan time. :func:`batch` keeps the whole scan in memory and flushes
it in one transaction, so re-running detection does not inflate counts and does not open a
connection per slot.
"""

from __future__ import annotations

import json
import threading
import uuid
from datetime import datetime, timezone

from sqlalchemy import case, insert, select, update

from climate_platform.config import settings
from climate_platform.entity.monitor import Alert, MonitorBase
from climate_platform.repositories.database import (
    connection,
    engine_for,
    retry_locked,
    transaction,
)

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
    slot = mapping["slot"]
    last_slot = meta.get("lastSlot", slot)
    # ``firstAt``/``lastAt`` are data times (the serving slot), so an alert lines up with the
    # batch log and ``/api/batches`` instead of showing the wall-clock time the scan ran. The
    # detection time is kept in ``createdAt``/``updatedAt``. Rules without a slot (e.g.
    # ``LABEL_JUMP``) fall back to the detection time.
    fallback = _epoch(mapping["created_at"])
    first_at = slot if slot is not None else fallback
    last_at = last_slot if last_slot is not None else first_at
    return {
        "id": mapping["alert_id"],
        "type": mapping["rule_id"],
        "runbookId": mapping["rule_id"],
        "severity": mapping["severity"],
        "datasetId": meta.get("datasetId"),
        "feedId": mapping["feed_id"],
        "featureId": meta.get("featureId"),
        "region": meta.get("region"),
        "slot": slot,
        "lastSlot": last_slot,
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


def _hit_token(slot, batch_id, message):
    """Stable identity for one detection, independent of when the scan runs."""
    if batch_id:
        return f"batch:{batch_id}"
    if slot is not None:
        return f"slot:{slot}"
    return f"msg:{message}"


def _meta_keys(meta) -> list[str]:
    return [str(key) for key in (meta.get("keys") or [])]


def _meta_slots(meta) -> list[int]:
    return sorted({int(slot) for slot in (meta.get("slots") or []) if slot is not None})


def _meta_last_slot(meta, fallback):
    """Last *data* slot in the alert's span, independent of the detection time."""
    slots = _meta_slots(meta)
    if slots:
        return slots[-1]
    last = meta.get("lastSlot")
    return int(last) if last is not None else fallback


def _append_hit(meta, *, slot, token, detail, where, batch_id):
    """Fold one new hit into ``meta``: append its identity, slot and derived span/count."""
    merged = dict(meta)
    keys = _meta_keys(merged)
    keys.append(token)
    merged["keys"] = keys
    slots = _meta_slots(merged)
    if slot is not None and int(slot) not in slots:
        slots.append(int(slot))
        slots.sort()
    merged["slots"] = slots
    merged["count"] = len(keys)
    if slots:
        merged["firstAt"] = slots[0]
        merged["lastSlot"] = slots[-1]
        merged["lastAt"] = slots[-1]
    if detail:
        merged["detail"] = detail
    if where is not None:
        merged["where"] = where
    if batch_id:
        batch_ids = [str(item) for item in (merged.get("batchIds") or [])]
        if batch_id not in batch_ids:
            batch_ids.append(batch_id)
        merged["batchIds"] = batch_ids
    return merged


def _new_row(*, rule_id, feed_id, severity, message, slot, status, meta, alert_id):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    alert_id = alert_id or uuid.uuid4().hex
    payload = dict(meta or {})
    payload.setdefault("count", 1)
    payload.setdefault("keys", [_hit_token(slot, None, message)] if slot is not None else [])
    if slot is not None:
        payload.setdefault("slots", [int(slot)])
        payload.setdefault("lastSlot", int(slot))
        payload.setdefault("firstAt", int(slot))
        payload.setdefault("lastAt", int(slot))
    return {
        "alert_id": alert_id,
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
    row = _new_row(
        rule_id=rule_id,
        feed_id=feed_id,
        severity=severity,
        message=message,
        slot=slot,
        status=status,
        meta=meta,
        alert_id=alert_id,
    )
    with connection(db_path()) as db:
        db.execute(insert(Alert).values(**row))
    return _row(row)


def in_window(row: dict, from_ms: int | None, to_ms: int | None) -> bool:
    """Whether an alert's data span overlaps ``[from_ms, to_ms]`` (epoch ms, either open)."""
    if from_ms is None and to_ms is None:
        return True
    start = row.get("slot") if row.get("slot") is not None else row.get("firstAt")
    end = row.get("lastSlot") if row.get("lastSlot") is not None else row.get("lastAt")
    if end is None:
        end = start
    if from_ms is not None and (end is None or end < from_ms):
        return False
    if to_ms is not None and (start is None or start > to_ms):
        return False
    return True


def _slots_from_batch_ids(batch_ids) -> list[int]:
    """Recover hit slots from ``batch_id``s (``B<slot>``); legacy rows carry no ``slots`` list."""
    slots = set()
    for item in batch_ids or []:
        text = str(item)
        if text[:1] == "B" and text[1:].isdigit():
            slots.add(int(text[1:]))
    return sorted(slots)


def as_of(row: dict, at_ms: int | None, slots: list[int] | None = None) -> dict | None:
    """Clip a projected alert to what had arrived by ``at_ms`` (epoch ms), or ``None`` if not yet.

    The dashboard clock advances through historical data, so an alert must not appear before the
    data behind it has "flowed in". ``slots`` is the alert's distinct data slots (from
    ``meta_json``); when it is missing (legacy rows) the slots are recovered from ``batchIds``
    (``B<slot>``). Either way ``count``/``lastSlot``/``lastAt`` are clipped to the slots at or
    before ``at_ms``; without any slot info (e.g. the synthetic overlay) only timestamps clamp.
    """
    if at_ms is None:
        return row
    start = row.get("slot") if row.get("slot") is not None else row.get("firstAt")
    if start is not None and start > at_ms:
        return None
    effective = list(slots) if slots else _slots_from_batch_ids(row.get("batchIds"))
    clipped = dict(row)
    arrived = [slot for slot in effective if slot <= at_ms]
    if arrived:
        clipped["lastSlot"] = arrived[-1]
        clipped["lastAt"] = arrived[-1]
        clipped["count"] = len(arrived)
    else:
        if clipped.get("lastSlot") is not None:
            clipped["lastSlot"] = min(clipped["lastSlot"], at_ms)
        if clipped.get("lastAt") is not None:
            clipped["lastAt"] = min(clipped["lastAt"], at_ms)
    return clipped


def list_alerts(
    *,
    status: str | None = None,
    from_ms: int | None = None,
    to_ms: int | None = None,
    at_ms: int | None = None,
    limit: int = 500,
    offset: int = 0,
) -> list[dict]:
    """List alerts, optionally scoped to a data-time window (same window as the batch log).

    ``lastSlot`` lives in ``meta_json`` so a windowed read filters in Python over a generous
    cap; without a window it keeps the original capped, newest-first ``created_at`` order.
    ``at_ms`` is an as-of cutoff: alerts whose data has not reached it are dropped, and a grouped
    alert is clipped to the slots that had arrived, so ``count``/``lastAt`` never run ahead of the
    dashboard clock.
    """
    initialize_once()
    windowed = from_ms is not None or to_ms is not None or at_ms is not None
    offset = max(0, offset)
    limit = max(1, min(limit, 20000))
    # Active (open/ack) alerts sort before resolved ones so a capped page still contains every
    # current incident; within a group, newest data (`lastSlot`) first when windowed.
    active_first = case((Alert.status == "resolved", 1), else_=0)
    statement = select(Alert)
    if status:
        statement = statement.where(Alert.status == status)
    statement = statement.order_by(active_first, Alert.created_at.desc())
    statement = statement.limit(20000 if windowed else min(limit + offset, 5000))
    rows = []
    with connection(db_path()) as db:
        for mapping in db.execute(statement).mappings().all():
            raw = dict(mapping)
            clipped = as_of(_row(raw), at_ms, _meta_slots(_meta(raw)))
            if clipped is not None:
                rows.append(clipped)
    if from_ms is not None or to_ms is not None:
        rows = [row for row in rows if in_window(row, from_ms, to_ms)]
    if windowed:
        rows.sort(
            key=lambda row: (
                row.get("status") == "resolved",
                -(row.get("lastSlot") or row.get("lastAt") or 0),
            )
        )
    return rows[offset : offset + limit]


class _LedgerBatch:
    """Scan-scoped in-memory ledger; all writes flush in one transaction on :meth:`close`.

    Loading once and writing once turns a scan over N flagged slots from O(N) connections and
    commits into a single read plus a single ``BEGIN IMMEDIATE`` transaction.
    """

    def __init__(self) -> None:
        initialize_once()
        self._rows: dict[str, dict] = {}
        self._index: dict[tuple, list[str]] = {}
        self._dirty: set[str] = set()
        self._new: set[str] = set()
        self._closed = False
        with connection(db_path()) as db:
            for mapping in db.execute(select(Alert)).mappings().all():
                row = dict(mapping)
                self._rows[row["alert_id"]] = row
                self._index.setdefault(self._identity(row), []).append(row["alert_id"])

    @staticmethod
    def _identity(row) -> tuple:
        meta = _meta(row)
        return (row["rule_id"], row["feed_id"], meta.get("featureId"), meta.get("region"))

    def _candidates(self, identity) -> list[dict]:
        return [self._rows[alert_id] for alert_id in self._index.get(identity, [])]

    def _store_new(self, row) -> dict:
        self._rows[row["alert_id"]] = row
        self._index.setdefault(self._identity(row), []).append(row["alert_id"])
        self._dirty.add(row["alert_id"])
        self._new.add(row["alert_id"])
        return _row(row)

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
        row = _new_row(
            rule_id=rule_id,
            feed_id=feed_id,
            severity=severity,
            message=message,
            slot=slot,
            status=status,
            meta=meta,
            alert_id=alert_id,
        )
        return self._store_new(row)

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
        """Create an alert, or fold a hit into a matching one within the *data* window.

        Idempotent: a hit already recorded (same ``batch_id``/slot) is a no-op even across
        re-scans and across statuses, so resolving an old alert cannot resurrect it.
        """
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        identity = (rule_id, feed_id, feature_id, region)
        token = _hit_token(slot, batch_id, message)
        candidates = self._candidates(identity)

        for row in candidates:
            if token in _meta_keys(_meta(row)):
                return _row(row)

        target = None
        for row in candidates:
            if row["status"] == "resolved":
                continue
            meta = _meta(row)
            if "keys" not in meta:
                # Legacy row from before de-duplication: adopt and rebuild its span from this
                # scan so the count self-heals to the distinct slots instead of staying inflated.
                target = row
                break
            end = _meta_last_slot(meta, row["slot"])
            if slot is None or window_ms is None or end is None:
                target = row
                break
            if abs(int(slot) - int(end)) <= window_ms:
                target = row
                break

        if target is not None:
            merged = _append_hit(
                _meta(target),
                slot=slot,
                token=token,
                detail=detail,
                where=where,
                batch_id=batch_id,
            )
            if dataset_id and not merged.get("datasetId"):
                merged["datasetId"] = dataset_id
            target["severity"] = severity
            target["message"] = message
            target["updated_at"] = now
            target["meta_json"] = json.dumps(merged)
            self._dirty.add(target["alert_id"])
            return _row(target)

        meta = {
            "featureId": feature_id,
            "region": region,
            "datasetId": dataset_id,
            "detail": detail,
            "batchIds": [batch_id] if batch_id else [],
            "where": where,
        }
        return self.create(
            rule_id=rule_id,
            feed_id=feed_id,
            severity=severity,
            message=message,
            slot=slot,
            meta=meta,
        )

    def resolve_stale(self, cutoffs: dict[str, int]) -> int:
        """Resolve open alerts whose data span ended before the per-feed cutoff.

        Keeps the "open" list tracking the newest data: once a feed has delivered clean slots
        past an incident, that incident is historical, not current. The rows are kept (status
        ``resolved``) and their tokens still de-duplicate, so a later scan cannot resurrect them.
        """
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        resolved = 0
        for row in self._rows.values():
            if row["status"] != "open":
                continue
            cutoff = cutoffs.get(row["feed_id"])
            if cutoff is None:
                continue
            end = _meta_last_slot(_meta(row), row["slot"])
            if end is not None and int(end) < cutoff:
                row["status"] = "resolved"
                row["updated_at"] = now
                self._dirty.add(row["alert_id"])
                resolved += 1
        return resolved

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._dirty:
            return
        with transaction(db_path(), busy_timeout=30) as db:
            for alert_id in self._dirty:
                row = self._rows[alert_id]
                if alert_id in self._new:
                    db.execute(insert(Alert).values(**row))
                else:
                    db.execute(
                        update(Alert)
                        .where(Alert.alert_id == alert_id)
                        .values(
                            severity=row["severity"],
                            message=row["message"],
                            status=row["status"],
                            updated_at=row["updated_at"],
                            meta_json=row["meta_json"],
                        )
                    )
            db.commit()

    def __enter__(self) -> "_LedgerBatch":
        return self

    def __exit__(self, exc_type, exc, traceback) -> bool:
        self.close()
        return False


def batch() -> _LedgerBatch:
    """Open a scan-scoped :class:`_LedgerBatch` (use as a context manager or call ``close``)."""
    return _LedgerBatch()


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
    """Create/increment one alert in its own transaction (see :class:`_LedgerBatch`)."""
    with _LedgerBatch() as store:
        return store.upsert_grouped(
            rule_id=rule_id,
            feed_id=feed_id,
            severity=severity,
            message=message,
            slot=slot,
            feature_id=feature_id,
            region=region,
            detail=detail,
            dataset_id=dataset_id,
            batch_id=batch_id,
            where=where,
            window_ms=window_ms,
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
