"""System routes: liveness, readiness and a minimal Prometheus metrics endpoint."""

from fastapi import APIRouter
from starlette.responses import JSONResponse, PlainTextResponse

from climate_platform.modules.system.readiness import readiness
from climate_platform.repositories.catalog_repository import metadata_manager


def system_router() -> APIRouter:
    router = APIRouter()

    @router.get("/livez", tags=["System"])
    async def liveness():
        return {"status": "ok", "service": "climate-data-server"}

    @router.get("/health", tags=["System"], deprecated=True)
    @router.get("/readyz", tags=["System"])
    def health_check():
        ok = readiness.check()
        return JSONResponse(
            {"status": "ok" if ok else "unavailable", "service": "climate-data-server"},
            status_code=200 if ok else 503,
            headers={"Cache-Control": "no-store"},
        )

    @router.get("/metrics", tags=["System"], include_in_schema=False)
    def metrics():
        ready = 1 if readiness.check() else 0
        try:
            observations = metadata_manager.count_all()
        except Exception:
            observations = 0
        body = (
            "# HELP climate_platform_ready 1 when readiness probes pass\n"
            "# TYPE climate_platform_ready gauge\n"
            f"climate_platform_ready {ready}\n"
            "# HELP climate_platform_observations_total Registered observations\n"
            "# TYPE climate_platform_observations_total gauge\n"
            f"climate_platform_observations_total {observations}\n"
        )
        return PlainTextResponse(body, media_type="text/plain; version=0.0.4")

    return router
