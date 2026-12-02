"""Monitoring dashboard API router (``/api/*``).

Reads the serving layer for catalog/batches/status/spatial/usdm/outlook and the monitor
control DB for alerts. A missing scientific stack (no pyarrow) degrades to ``503`` instead of
crashing the process. ``/api/stream`` emits default SSE ``message`` events whose ``data:`` is a
JSON object with a ``type`` field, matching ``monitor-ui/js/api.js`` ``subscribe``.
"""

from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request
from starlette.responses import StreamingResponse

from climate_platform.config import settings
from climate_platform.modules.monitor import alerts as alert_store
from climate_platform.modules.monitor import events as event_bus
from climate_platform.modules.monitor import service
from climate_platform.modules.monitor.auth import monitor_auth


def _guarded(call, *args, **kwargs):
    try:
        return call(*args, **kwargs)
    except RuntimeError as exc:
        raise HTTPException(503, str(exc)) from exc


def _sse(payload: dict) -> str:
    return f"data: {json.dumps(payload)}\n\n"


def monitor_router() -> APIRouter:
    router = APIRouter(prefix="/api", tags=["Monitor"], dependencies=[Depends(monitor_auth)])

    @router.get("/catalog")
    async def get_catalog():
        return _guarded(service.catalog)

    @router.get("/batches")
    async def get_batches(
        feedId: str | None = Query(None),
        from_ms: int | None = Query(None, alias="from"),
        to_ms: int | None = Query(None, alias="to"),
        limit: int = Query(2000, ge=1, le=20000),
    ):
        return _guarded(service.batches, feedId, from_ms=from_ms, to_ms=to_ms, limit=limit)

    @router.get("/status")
    async def get_status():
        return _guarded(service.status)

    @router.get("/spatial")
    async def get_spatial(at: int | None = Query(None)):
        return _guarded(service.spatial, at_ms=at)

    @router.get("/usdm/history")
    async def get_usdm_history(weeks: int | None = Query(None, ge=1, le=520)):
        return _guarded(service.usdm_history, weeks=weeks)

    @router.get("/regions/{region_id}/outlook")
    async def get_outlook(region_id: str):
        return _guarded(service.outlook, region_id)

    @router.get("/alerts")
    async def get_alerts(status: str | None = Query(None)):
        return alert_store.list_alerts(status=status)

    @router.post("/alerts")
    async def create_alert(payload: dict):
        try:
            alert = alert_store.create(
                rule_id=str(payload["ruleId"]),
                feed_id=str(payload["feedId"]),
                severity=str(payload.get("severity", "warning")),
                message=str(payload.get("message", "")),
                slot=payload.get("slot"),
                meta=payload.get("meta"),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        event_bus.publish_alert(alert)
        return alert

    @router.post("/alerts/{alert_id}/ack")
    async def ack_alert(alert_id: str):
        alert = _transition(alert_id, "ack")
        event_bus.publish_alert_update(alert)
        return alert

    @router.post("/alerts/{alert_id}/resolve")
    async def resolve_alert(alert_id: str, payload: dict | None = Body(None)):
        note = (payload or {}).get("note")
        alert = _transition(alert_id, "resolved", note=note)
        event_bus.publish_alert_update(alert)
        return alert

    @router.get("/stream")
    async def stream(request: Request):
        queue = event_bus.bus.subscribe()

        async def events():
            try:
                yield _sse({"type": "tick", "now": int(time.time() * 1000)})
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=settings.MONITOR_CADENCE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        event = {"type": "tick", "now": int(time.time() * 1000)}
                    yield _sse(event)
            finally:
                event_bus.bus.unsubscribe(queue)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return router


def _transition(alert_id: str, status: str, *, note: str | None = None):
    try:
        result = alert_store.set_status(alert_id, status, note=note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "Alert not found")
    return result
