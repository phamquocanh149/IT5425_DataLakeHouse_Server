"""Shared errors: the exception filter + the shared domain error.

Maps domain errors to HTTP responses and standardizes the ``{"detail": ...}`` payload
while keeping full compatibility with FastAPI/Starlette ``HTTPException`` handling.

``PortalError`` (status + code) is the shared domain error used by the data layer
(``common/fs.py``, the monitor demo served under ``/api/*``). It lives here so those
layers can raise it without depending on a feature module.
"""

from fastapi import HTTPException
from starlette.responses import JSONResponse


class PortalError(Exception):
    def __init__(self, status, code, message=None):
        self.status, self.code = status, code
        self.message = message or code.replace("_", " ").capitalize()


async def http_exception_handler(request, exc: HTTPException):
    return JSONResponse(
        {"detail": exc.detail},
        status_code=exc.status_code,
        headers=exc.headers,
    )


def register_exception_handlers(app) -> None:
    """Install the application-wide exception filters on ``app``."""
    app.add_exception_handler(HTTPException, http_exception_handler)
