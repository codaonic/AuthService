"""OAuth-shaped error bodies (RFC 6749 §5.2, RFC 6750 §3).

Protocol endpoints answer `{"error": ..., "error_description": ...}` so any
OAuth library can tell what went wrong. `detail` is kept alongside for
existing callers that read it.
"""

import re

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException


class Refused(HTTPException):
    """A refusal whose response is the bare OAuth error (`invalid_grant`,
    ...) but whose `reason` goes to the server log -- several different
    causes share one error code, and only the log should tell them apart."""

    def __init__(self, error: str, reason: str, status_code: int = 400):
        super().__init__(status_code, error)
        self.reason = reason

OAUTH_PATHS = {"/token", "/introspect", "/revoke", "/register", "/userinfo"}
ERROR_CODE = re.compile(r"^[a-z_]+$")
KNOWN = {
    "invalid_request", "invalid_client", "invalid_grant", "unauthorized_client", "unsupported_grant_type",
    "invalid_scope", "invalid_target", "invalid_token", "insufficient_scope", "invalid_client_metadata",
    "invalid_redirect_uri", "access_denied", "server_error", "temporarily_unavailable",
}


def _split(detail: object) -> tuple[str, str | None]:
    if not isinstance(detail, str):
        return "invalid_request", None
    code, _, description = detail.partition(":")
    code = code.strip()
    if ERROR_CODE.match(code) and code in KNOWN:
        return code, description.strip() or None
    return "invalid_request", detail


def _oauth_response(request: Request, status: int, detail: object, headers: dict | None = None) -> JSONResponse:
    error, description = _split(detail)
    if request.url.path == "/userinfo" and status == 401:
        error = "invalid_token"
    body = {"error": error, "detail": detail}
    if description:
        body["error_description"] = description
    headers = dict(headers or {})
    headers["Cache-Control"] = "no-store"
    if status == 401:
        scheme = "Bearer" if request.url.path == "/userinfo" else "Basic"
        headers.setdefault("WWW-Authenticate", f'{scheme} error="{error}"' if scheme == "Bearer" else 'Basic realm="token"')
    return JSONResponse(body, status_code=status, headers=headers)


async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    if request.url.path in OAUTH_PATHS:
        return _oauth_response(request, exc.status_code, exc.detail, getattr(exc, "headers", None))
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code, headers=getattr(exc, "headers", None))


async def validation_exception_handler(request: Request, exc: RequestValidationError):
    if request.url.path in OAUTH_PATHS:
        missing = ", ".join(str(e["loc"][-1]) for e in exc.errors())
        return _oauth_response(request, 400, f"invalid_request: missing or invalid {missing}")
    from fastapi.exception_handlers import request_validation_exception_handler

    return await request_validation_exception_handler(request, exc)
