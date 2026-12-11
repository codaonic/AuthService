import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.admin import api as admin_api
from app.admin import teams_api
from app.admin.seed import ensure_default_admin
from app.audit import start_audit_writer, stop_audit_writer
from app.config import get_settings
from app.db.session import init_db_schema, wait_for_database
from app.middleware.rate_limit import limiter
from app.middleware.origin_check import OriginCheckMiddleware
from app.middleware.security_headers import SecurityHeadersMiddleware
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.oidc import errors as oauth_errors
from app.oidc.keys import get_key_manager
from app.oidc import (
    account_apps,
    account_delete,
    account_mfa,
    authorize,
    discovery,
    introspect,
    jwks,
    logout,
    password_reset,
    prm,
    register,
    revoke,
    token,
    userinfo,
    webauthn,
)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await wait_for_database()
    await init_db_schema()
    if os.environ.get("FORWARDED_ALLOW_IPS", "").count("/") >= 3:
        logging.getLogger("app").warning(
            "FORWARDED_ALLOW_IPS trusts every private network. Set it to your reverse proxy's address."
        )
    await ensure_default_admin()
    await start_audit_writer()
    rotation = asyncio.create_task(_rotate_signing_keys())
    yield
    rotation.cancel()
    await stop_audit_writer()


async def _rotate_signing_keys() -> None:
    """Check hourly whether the signing key is due for rotation."""
    settings = get_settings()
    log = logging.getLogger("app.keys")
    while True:
        try:
            kid = await asyncio.to_thread(
                get_key_manager().rotate_if_due,
                settings.signing_key_rotation_days * 86400,
                settings.signing_key_retire_hours * 3600,
            )
            if kid:
                log.info("rotated signing key, new kid %s", kid)
        except Exception:  # never take the app down over this
            log.exception("signing key rotation failed")
        await asyncio.sleep(3600)


_docs = get_settings().api_docs_enabled
app = FastAPI(
    title="Auth Service",
    lifespan=lifespan,
    docs_url="/docs" if _docs else None,
    redoc_url="/redoc" if _docs else None,
    openapi_url="/openapi.json" if _docs else None,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_exception_handler(StarletteHTTPException, oauth_errors.http_exception_handler)
app.add_exception_handler(RequestValidationError, oauth_errors.validation_exception_handler)
app.add_middleware(SlowAPIMiddleware)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(OriginCheckMiddleware)

app.mount("/static", StaticFiles(directory="app/static"), name="static")

app.include_router(discovery.router)
app.include_router(prm.router)
app.include_router(jwks.router)
app.include_router(authorize.router)
app.include_router(password_reset.router)
app.include_router(webauthn.router)
app.include_router(account_delete.router)
app.include_router(token.router)
app.include_router(register.router)
app.include_router(revoke.router)
app.include_router(introspect.router)
app.include_router(account_apps.router)
app.include_router(account_mfa.router)
app.include_router(logout.router)
app.include_router(userinfo.router)

# JSON API for the admin console (React SPA, served below).
app.include_router(admin_api.router)
app.include_router(teams_api.router)

# Operator-facing admin console -- a React SPA built by `frontend/` (see its
# README) into `frontend/dist`. Registered after admin_api.router so
# /admin/api/* is matched by the real API above, not swallowed by the
# catch-all below. Any other /admin/* path returns the SPA shell and React
# Router takes over client-side.
FRONTEND_DIST = Path("frontend/dist")
if (FRONTEND_DIST / "assets").is_dir():
    app.mount("/admin/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="admin-assets")


@app.get("/favicon.ico", include_in_schema=False)
async def root_favicon_ico():
    ico = Path("app/static/favicon.ico")
    if ico.is_file():
        return FileResponse(ico, media_type="image/x-icon")
    raise HTTPException(404)


@app.get("/favicon.svg", include_in_schema=False)
async def root_favicon_svg():
    svg = Path("app/static/favicon.svg")
    if svg.is_file():
        return FileResponse(svg, media_type="image/svg+xml")
    raise HTTPException(404)


@app.get("/admin", include_in_schema=False)
@app.get("/admin/{full_path:path}", include_in_schema=False)
async def admin_spa(full_path: str = ""):
    if full_path:
        # Resolve and confine to FRONTEND_DIST so encoded "../" can't escape it.
        root = FRONTEND_DIST.resolve()
        static_candidate = (root / full_path).resolve()
        if static_candidate.is_relative_to(root) and static_candidate.is_file():
            return FileResponse(static_candidate)
    index_file = FRONTEND_DIST / "index.html"
    if not index_file.is_file():
        raise HTTPException(
            503,
            "Admin console isn't built yet -- run `npm install && npm run build` in frontend/, "
            "or `npm run dev` there for local development against this API.",
        )
    return FileResponse(index_file)


@app.get("/healthz")
async def healthz():
    return {"status": "ok"}
