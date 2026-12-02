"""Authentication for the monitoring ``/api/*`` surface.

The serving layer and the alert ledger are not public data: a caller must present a valid
API key, or carry an authenticated Portal session when Portal is mounted. This closes the
previous gap where anyone who could reach the port could read every dataset and mutate
alerts. Set ``MONITOR_AUTH_REQUIRED=false`` only for an isolated local demo.
"""

from fastapi import Request, Security
from fastapi.security import APIKeyHeader

from climate_platform.config import settings
from climate_platform.modules.auth.services.api_key import authenticate

API_KEY_HEADER = APIKeyHeader(name="X-API-Key", auto_error=False)


async def monitor_auth(request: Request, api_key: str | None = Security(API_KEY_HEADER)):
    if not settings.MONITOR_AUTH_REQUIRED:
        return None
    user = getattr(request.state, "portal_user", None)
    if user is not None:
        return user
    return authenticate(api_key)
