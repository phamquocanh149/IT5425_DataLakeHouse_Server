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
from climate_platform.modules.monitor import inject as inject_store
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
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(inject_store.merge_catalog, ctx)
            return ctx.catalog_data
        return _guarded(service.catalog)

    @router.get("/batches")
    async def get_batches(
        feedId: str | None = Query(None),
        from_ms: int | None = Query(None, alias="from"),
        to_ms: int | None = Query(None, alias="to"),
        limit: int = Query(2000, ge=1, le=20000),
    ):
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(
                    inject_store.merge_batches,
                    ctx,
                    feedId,
                    from_ms=from_ms,
                    to_ms=to_ms,
                    limit=limit,
                )
            injected_rows = _guarded(
                ctx.batches,
                feedId,
                from_ms=from_ms,
                to_ms=to_ms,
                limit=limit,
            )
            return [{**row, "source": "synthetic"} for row in injected_rows]
        live_rows = _guarded(service.batches, feedId, from_ms=from_ms, to_ms=to_ms, limit=limit)
        return [{**row, "source": "live"} for row in live_rows]

    @router.get("/status")
    async def get_status():
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(inject_store.merge_status, ctx)
            return _guarded(ctx.status_payload)
        return _guarded(service.status)

    @router.get("/spatial")
    async def get_spatial(at: int | None = Query(None)):
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(inject_store.merge_spatial, ctx, at_ms=at)
            return _guarded(ctx.spatial, at_ms=at)
        return _guarded(service.spatial, at_ms=at)

    @router.get("/usdm/history")
    async def get_usdm_history(weeks: int | None = Query(None, ge=1, le=520)):
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(inject_store.merge_usdm_history, ctx, weeks=weeks)
            return _guarded(ctx.usdm_history, weeks=weeks)
        return _guarded(service.usdm_history, weeks=weeks)

    @router.get("/regions/{region_id}/outlook")
    async def get_outlook(region_id: str):
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(inject_store.merge_outlook, ctx, region_id)
            return _guarded(ctx.outlook, region_id)
        return _guarded(service.outlook, region_id)

    @router.get("/forecast/drought")
    async def get_drought_forecast(
        region: str | None = Query(None),
        state: str | None = Query(None),
        limit: int = Query(5000, ge=1, le=20000),
        at: int | None = Query(None, description="Dashboard time (epoch ms, UTC)"),
        week: str | None = Query(None, description="Issue week YYYY-MM-DD or YYYYMMDD"),
    ):
        return _guarded(
            service.drought_forecast,
            region=region,
            state=state,
            limit=limit,
            at_ms=at,
            week=week,
        )

    @router.get("/forecast/drought/regions")
    async def get_drought_forecast_regions(
        at: int | None = Query(None, description="Dashboard time (epoch ms, UTC)"),
        week: str | None = Query(None, description="Issue week YYYY-MM-DD or YYYYMMDD"),
    ):
        return _guarded(service.drought_forecast_regions, at_ms=at, week=week)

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
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            if has_live:
                return _guarded(
                    inject_store.merge_outliers,
                    ctx,
                    feedId,
                    from_ms=from_ms,
                    to_ms=to_ms,
                    feature=feature,
                    threshold=threshold,
                    limit=limit,
                )
            return _guarded(
                ctx.outliers,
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
        )

    @router.get("/alerts")
    async def get_alerts(
        status: str | None = Query(None),
        from_ms: int | None = Query(None, alias="from", description="Data window start (epoch ms)"),
        to_ms: int | None = Query(None, alias="to", description="Data window end (epoch ms)"),
        at_ms: int | None = Query(
            None, alias="at", description="As-of data time (epoch ms): hide/clip not-yet-arrived"
        ),
        limit: int = Query(500, ge=1, le=20000),
        offset: int = Query(0, ge=0),
    ):
        ctx, has_live = inject_store.active_overlay()
        if ctx is not None:
            return _guarded(
                inject_store.merge_alerts,
                ctx,
                status=status,
                include_live=has_live,
                from_ms=from_ms,
                to_ms=to_ms,
                at_ms=at_ms,
                limit=limit,
                offset=offset,
            )
        return alert_store.list_alerts(
            status=status, from_ms=from_ms, to_ms=to_ms, at_ms=at_ms, limit=limit, offset=offset
        )

    @router.post("/alerts")
    async def create_alert(payload: dict):
        ctx, has_live = inject_store.active_overlay()
        use_inject_store = ctx is not None and not has_live
        store = ctx.alerts if use_inject_store else alert_store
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

    @router.get("/incidents")
    async def get_incidents():
        return inject_store.incident_state()

    @router.post("/incidents/inject")
    async def inject_incidents(payload: dict):
        feed_id = payload.get("feedId")
        feature_id = payload.get("featureId")
        anomaly_type = payload.get("type")
        region = payload.get("region")
        slot = payload.get("slot")
        if not isinstance(feed_id, str) or not feed_id.strip():
            raise HTTPException(400, "feedId must be a non-empty string")
        if feature_id is not None and not isinstance(feature_id, str):
            raise HTTPException(400, "featureId must be a string")
        if not isinstance(anomaly_type, str) or not anomaly_type.strip():
            raise HTTPException(400, "type must be a non-empty string")
        if region is not None and not isinstance(region, str):
            raise HTTPException(400, "region must be a string")
        if slot is not None and (isinstance(slot, bool) or not isinstance(slot, int)):
            raise HTTPException(400, "slot must be an epoch-ms integer")
        try:
            result = inject_store.inject_incidents(
                feed_id.strip(),
                anomaly_type.strip(),
                feature_id=(
                    feature_id.strip()
                    if isinstance(feature_id, str) and feature_id.strip()
                    else None
                ),
                region=(region.strip() if isinstance(region, str) and region.strip() else None),
                slot=slot,
            )
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        event_bus.bus.publish({"type": "reset"})
        return result

    @router.post("/incidents/clear")
    async def clear_incidents(payload: dict | None = Body(None)):
        injection_id = (payload or {}).get("id")
        if injection_id is not None and not isinstance(injection_id, str):
            raise HTTPException(400, "id must be a string")
        result = inject_store.clear_incidents(injection_id=injection_id)
        event_bus.bus.publish({"type": "reset"})
        return result

    @router.get("/stream")
    async def stream(request: Request):
        bus = event_bus.bus
        queue = bus.subscribe()

        def _tick_now() -> int:
            ctx, has_live = inject_store.active_overlay()
            if ctx is not None:
                if has_live:
                    try:
                        return inject_store.merge_status(ctx)["now"]
                    except RuntimeError:
                        pass
                return ctx.now_ms()
            return int(time.time() * 1000)

        async def events():
            last_sig = inject_store.live_serving_signature()
            try:
                yield _sse({"type": "tick", "now": _tick_now()})
                while not await request.is_disconnected():
                    try:
                        event = await asyncio.wait_for(
                            queue.get(), timeout=settings.MONITOR_CADENCE_SECONDS
                        )
                    except asyncio.TimeoutError:
                        current_sig = inject_store.live_serving_signature()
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
    ctx, has_live = inject_store.active_overlay()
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
