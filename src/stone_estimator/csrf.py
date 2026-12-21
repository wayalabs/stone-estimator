"""Same-origin checks for cookie-authenticated and login form posts.

``X-API-Key`` clients are not cookie-authenticated, so they skip this check.
A browser POST sends ``Origin``. ``Referer`` is accepted when Origin is absent.
"""

from urllib.parse import urlparse

from fastapi import HTTPException, Request

CSRF_DETAIL = "cross-site request blocked"


def request_origin(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto")
    scheme = proto.split(",")[0].strip() if proto else request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}"


def origin_allowed(request: Request, candidate: str) -> bool:
    parsed = urlparse(candidate)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False
    expected = urlparse(request_origin(request))
    return parsed.scheme == expected.scheme and parsed.netloc == expected.netloc


def enforce_same_origin(request: Request) -> None:
    origin = request.headers.get("origin")
    # Chrome serializes Origin as "null" when Referrer-Policy is no-referrer.
    if origin and origin != "null":
        if origin_allowed(request, origin):
            return
        raise HTTPException(status_code=403, detail=CSRF_DETAIL)
    referer = request.headers.get("referer")
    if referer and origin_allowed(request, referer):
        return
    # no-referrer omits Referer and can make Chrome send Origin: null. Browsers
    # still send Sec-Fetch-Site, which a cross-site form cannot forge.
    if request.headers.get("sec-fetch-site") == "same-origin":
        return
    raise HTTPException(status_code=403, detail=CSRF_DETAIL)


def safe_next_path(raw: str | None, default: str = "/estimate") -> str:
    """Return a same-site path, or ``default`` when ``raw`` is an open redirect."""
    if raw is None:
        return default
    value = raw.strip()
    if not value.startswith("/") or value.startswith("//"):
        return default
    if "\\" in value or "://" in value:
        return default
    parsed = urlparse(value)
    if parsed.scheme or parsed.netloc:
        return default
    if not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return default
    return value
