"""Authorization policy: which upload sources a collector client may use."""

from climate_platform.config import settings


def allowed_sources(client_id):
    for record in settings.API_KEYS:
        if record.client_id == client_id:
            return record.sources if record.role == "collector" else set()
    return {
        "collector01": settings.COLLECTOR_SOURCES,
        "client01": {"usdm", "noaa"},
        "client02": {"usgs", "nldas"},
    }.get(client_id, set())
