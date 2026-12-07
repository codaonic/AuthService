from urllib.parse import urlsplit

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.config import get_settings

UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Endpoints that clients call directly (server-to-server, native apps, or
# browser apps with their own credentials), never with this service's
# cookies doing the authorising. They are left to their own client
# authentication.
EXEMPT_PATHS = {"/token", "/revoke", "/introspect", "/register", "/logout"}


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}".lower()


class OriginCheckMiddleware(BaseHTTPMiddleware):
    """Refuse state-changing browser requests that come from another origin.

    Cookies here are SameSite=Lax, which stops other *sites* from sending them
    but not other origins on the same site (a sibling subdomain), and does not
    stop a cross-site top-level form post from setting a new session cookie
    (login CSRF). Every form and fetch this service serves posts from its own
    origin -- including the embedded sign-in, whose iframe is this origin -- so
    anything else is refused.

    Browsers send `Origin` on these requests; when it's missing, fall back to
    `Sec-Fetch-Site`. Requests with neither (non-browser callers) pass, as
    they carry no ambient cookies of a victim.
    """

    async def dispatch(self, request: Request, call_next):
        if request.method in UNSAFE_METHODS and request.url.path not in EXEMPT_PATHS:
            origin = request.headers.get("origin")
            fetch_site = request.headers.get("sec-fetch-site")
            settings = get_settings()
            allowed = {_origin_of(settings.issuer)} | {
                _origin_of(o.strip()) for o in settings.trusted_origins.split(",") if o.strip()
            }
            if origin == "null" and fetch_site == "same-origin":
                # A page with `Referrer-Policy: no-referrer` (ours used to
                # send it, a proxy may still add it) makes browsers send
                # `Origin: null` even on its own form posts. Sec-Fetch-Site
                # is set by the browser and can't be forged by a page, so it
                # settles those; `null` from a sandboxed frame or another
                # site arrives with cross-site and is still refused below.
                pass
            elif origin is not None:
                if origin == "null" or origin.lower() not in allowed:
                    return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
            elif fetch_site in ("cross-site", "same-site"):
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)
