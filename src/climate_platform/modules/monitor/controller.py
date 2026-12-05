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
from climate_platform.modules.monitor import demo as demo_store
from climate_platform.modules.monitor import events as event_bus
from climate_platform.modules.monitor import rules, service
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
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(demo_store.merge_catalog, ctx)
            return ctx.catalog_data
        return _guarded(service.catalog)

    @router.get("/batches")
    async def get_batches(
        feedId: str | None = Query(None),
        from_ms: int | None = Query(None, alias="from"),
        to_ms: int | None = Query(None, alias="to"),
        limit: int = Query(2000, ge=1, le=20000),
    ):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(
                    demo_store.merge_batches,
                    ctx,
                    feedId,
                    from_ms=from_ms,
                    to_ms=to_ms,
                    limit=limit,
                )
            demo_rows = _guarded(
                service.batches,
                feedId,
                from_ms=from_ms,
                to_ms=to_ms,
                limit=limit,
                root=ctx.serving_dir,
                catalog_data=ctx.catalog_data,
            )
            return [{**row, "source": "test-data"} for row in demo_rows]
        live_rows = _guarded(service.batches, feedId, from_ms=from_ms, to_ms=to_ms, limit=limit)
        return [{**row, "source": "live"} for row in live_rows]

    @router.get("/status")
    async def get_status():
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(demo_store.merge_status, ctx)
            return _guarded(ctx.status_payload)
        return _guarded(service.status)

    @router.get("/spatial")
    async def get_spatial(at: int | None = Query(None)):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(demo_store.merge_spatial, ctx, at_ms=at)
            return _guarded(service.spatial, at_ms=at, root=ctx.serving_dir)
        return _guarded(service.spatial, at_ms=at)

    @router.get("/usdm/history")
    async def get_usdm_history(weeks: int | None = Query(None, ge=1, le=520)):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(demo_store.merge_usdm_history, ctx, weeks=weeks)
            return _guarded(service.usdm_history, weeks=weeks, root=ctx.serving_dir)
        return _guarded(service.usdm_history, weeks=weeks)

    @router.get("/regions/{region_id}/outlook")
    async def get_outlook(region_id: str):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(demo_store.merge_outlook, ctx, region_id)
            return _guarded(service.outlook, region_id, root=ctx.serving_dir)
        return _guarded(service.outlook, region_id)

    @router.get("/forecast/drought")
    async def get_drought_forecast(
        region: str | None = Query(None),
        state: str | None = Query(None),
        limit: int = Query(5000, ge=1, le=20000),
    ):
        return _guarded(service.drought_forecast, region=region, state=state, limit=limit)

    @router.get("/forecast/drought/regions")
    async def get_drought_forecast_regions():
        return _guarded(service.drought_forecast_regions)

    @router.get("/forecast/drought/model")
    async def get_drought_forecast_model():
        return _guarded(service.drought_forecast_model)

    @router.get("/outliers")
    async def get_outliers(
        feedId: str | None = Query(None),
        from_ms: int | None = Query(None, alias="from"),
        to_ms: int | None = Query(None, alias="to"),
        feature: str | None = Query(None),
        threshold: float = Query(rules.OUTLIER_Z, ge=0),
        limit: int = Query(2000, ge=1, le=20000),
    ):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(
                    demo_store.merge_outliers,
                    ctx,
                    feedId,
                    from_ms=from_ms,
                    to_ms=to_ms,
                    feature=feature,
                    threshold=threshold,
                    limit=limit,
                )
            return _guarded(
                service.outliers,
                feedId,
                from_ms=from_ms,
                to_ms=to_ms,
                feature=feature,
                threshold=threshold,
                limit=limit,
                root=ctx.serving_dir,
                catalog_data=ctx.catalog_data,
            )
        return _guarded(
            service.outliers,
            feedId,
            from_ms=from_ms,
            to_ms=to_ms,
            feature=feature,
            threshold=threshold,
            limit=limit,
        )

    @router.get("/alerts")
    async def get_alerts(status: str | None = Query(None)):
        ctx, has_live = demo_store.active_overlay()
        if ctx is not None:
            return _guarded(demo_store.merge_alerts, ctx, status=status, include_live=has_live)
        return alert_store.list_alerts(status=status)

    @router.post("/alerts")
    async def create_alert(payload: dict):
        ctx, has_live = demo_store.active_overlay()
        use_demo_store = ctx is not None and not has_live
        store = ctx.alerts if use_demo_store else alert_store
        if ctx is not None:
            _guarded(ctx.ensure_scanned)
        try:
            alert = store.create(
                rule_id=str(payload["ruleId"]),
                feed_id=str(payload["feedId"]),
                severity=str(payload.get("severity", "warning")),
                message=str(payload.get("message", "")),
                slot=payload.get("slot"),
                meta=payload.get("meta"),
            )
        except (KeyError, ValueError) as exc:
            raise HTTPException(400, str(exc)) from exc
        if ctx is not None:
            ctx.bus.publish({"type": "alert", "alert": alert})
        event_bus.publish_alert(alert)
        return alert

    @router.post("/alerts/{alert_id}/ack")
    async def ack_alert(alert_id: str):
        return _update_alert_status(alert_id, "ack")

    @router.post("/alerts/{alert_id}/resolve")
    async def resolve_alert(alert_id: str, payload: dict | None = Body(None)):
        note = (payload or {}).get("note")
        return _update_alert_status(alert_id, "resolved", note=note)

    @router.get("/stream")
    async def stream(request: Request):
        bus = event_bus.bus
        queue = bus.subscribe()

        def _tick_now() -> int:
            ctx, has_live = demo_store.active_overlay()
            if ctx is not None:
                if has_live:
                    try:
                        return demo_store.merge_status(ctx)["now"]
                    except RuntimeError:
                        pass
                return ctx.now_ms()
            return int(time.time() * 1000)

        async def events():
            last_sig = demo_store.live_serving_signature()
            try:
                yield _sse({"type": "tick", "now": _tick_now()})
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=settings.MONITOR_CADENCE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        current_sig = demo_store.live_serving_signature()
                        if current_sig != last_sig:
                            last_sig = current_sig
                            event = {"type": "reset"}
                        else:
                            event = {"type": "tick", "now": _tick_now()}
                    yield _sse(event)
            finally:
                bus.unsubscribe(queue)

        return StreamingResponse(
            events(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    return router


def _update_alert_status(alert_id: str, status: str, *, note: str | None = None):
    ctx, has_live = demo_store.active_overlay()
    if ctx is not None:
        _guarded(ctx.ensure_scanned)
        try:
            demo_result = ctx.alerts.set_status(alert_id, status, note=note)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if demo_result is not None:
            ctx.bus.publish({"type": "alertUpdate", "alert": demo_result})
            event_bus.publish_alert_update(demo_result)
            return demo_result
        if not has_live and not alert_store.db_path().exists():
            raise HTTPException(404, "Alert not found")
    alert = _transition(alert_id, status, note=note)
    event_bus.publish_alert_update(alert)
    return alert


def _transition(alert_id: str, status: str, *, note: str | None = None, store=alert_store):
    try:
        result = store.set_status(alert_id, status, note=note)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    if result is None:
        raise HTTPException(404, "Alert not found")
    return result
