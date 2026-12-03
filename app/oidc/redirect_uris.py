"""What may be registered as a redirect URI (or post-logout redirect URI).

Checked wherever one is saved: the admin console, the CLI, self-registration
(/register) and CIMD documents. /authorize still matches the requested URI
exactly against the registered list; these rules decide what may be on that
list in the first place (RFC 9700 §4.1, RFC 8252 §7):

- a full URL without a #fragment, user:password@, whitespace or wildcards
- https anywhere; plain http only for this machine (loopback), where
  nothing crosses a network -- or a private address, for apps an admin adds
- an app's own scheme (com.example.app:/callback, cursor://...) for native
  apps, but never one a browser would run or read locally (javascript:,
  data:, file:, ...)
"""

import ipaddress
from urllib.parse import urlsplit

MAX_URI_LENGTH = 2000
MAX_URIS = 20

# A browser would run these, read local files with them, or show attacker
# content under them, instead of handing the code to an application.
DANGEROUS_SCHEMES = frozenset(
    {"javascript", "data", "vbscript", "file", "about", "blob", "filesystem", "view-source"}
)


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_private(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return False


def is_dangerous(uri: str) -> bool:
    """Checked again at /authorize, for anything saved before these rules."""
    return urlsplit(uri.strip()).scheme.lower() in DANGEROUS_SCHEMES


def redirect_uri_problem(uri: object, *, allow_private_http: bool = False) -> str | None:
    """Why `uri` can't be registered, or None if it can."""
    if not isinstance(uri, str) or not uri:
        return "A redirect URI must be text"
    if len(uri) > MAX_URI_LENGTH:
        return f"A redirect URI can be at most {MAX_URI_LENGTH} characters"
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in uri):
        return f"{uri!r} contains spaces or control characters"
    try:
        parts = urlsplit(uri)
        parts.port  # raises on a malformed port
    except ValueError:
        return f"{uri} is not a valid URL"
    scheme = parts.scheme.lower()
    if not scheme:
        return f"{uri} must be a full URL, starting with https://"
    if "#" in uri:
        return f"{uri} can't contain a #fragment"
    if scheme in DANGEROUS_SCHEMES:
        return f"{uri} uses {scheme}:, which can't be a redirect URI"
    if scheme not in ("http", "https"):
        # A native app's own scheme: there must be something after it.
        # "localhost:3000/cb" or "example.com:8080/cb" parse as a scheme
        # too -- that's a URL missing its https://.
        if parts.path[:1].isdigit():
            return f"{uri} must be a full URL, starting with https://"
        if not (parts.netloc or parts.path):
            return f"{uri} must say where in the app to return to"
        return None
    host = parts.hostname
    if not host:
        return f"{uri} has no host"
    if "@" in parts.netloc:
        return f"{uri} can't contain a user name or password"
    if "*" in uri:
        return f"{uri} contains *, but wildcards aren't supported: list each URI in full"
    if scheme == "https" or _is_loopback(host) or (allow_private_http and _is_private(host)):
        return None
    if allow_private_http:
        return f"{uri} must use https (plain http only for localhost or a private address)"
    return f"{uri} must use https (plain http only for localhost)"


def validated_redirect_uris(uris: object, *, allow_private_http: bool = False) -> list[str]:
    """The list, unchanged, or ValueError naming the first problem."""
    if not isinstance(uris, list):
        raise ValueError("Redirect URIs must be a list")
    if len(uris) > MAX_URIS:
        raise ValueError(f"At most {MAX_URIS} redirect URIs")
    for uri in uris:
        if problem := redirect_uri_problem(uri, allow_private_http=allow_private_http):
            raise ValueError(problem)
    return list(uris)
