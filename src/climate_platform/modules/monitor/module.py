"""Monitor module wiring: expose the single dashboard ``/api/*`` router."""

from fastapi import APIRouter

from climate_platform.modules.monitor.controller import monitor_router


def build_monitor_module() -> APIRouter:
    return monitor_router()
