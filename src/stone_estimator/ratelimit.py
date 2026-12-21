"""Per-client request limit for the unauthenticated estimate routes.

The counter lives in process memory, so it limits one server process. A serverless
host runs several, which makes this a floor, not the whole defense: pair it with a
firewall rate-limit rule at the edge. A client that exceeds the limit gets 429 with
``Retry-After``; nothing is silently dropped or allowed through.
"""

import threading
import time
from collections import deque

from fastapi import HTTPException, Request

from stone_estimator.config import Settings

WINDOW_SECONDS = 60.0
MAX_TRACKED_CLIENTS = 10_000


class SlidingWindowLimiter:
    def __init__(self, limit: int, window: float = WINDOW_SECONDS) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str, now: float | None = None) -> int | None:
        """Record a request. Returns seconds to wait when over the limit, else None."""
        moment = time.monotonic() if now is None else now
        cutoff = moment - self.window
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                if len(self._hits) >= MAX_TRACKED_CLIENTS:
                    self._evict(cutoff)
                hits = self._hits[key] = deque()
            while hits and hits[0] <= cutoff:
                hits.popleft()
            if len(hits) >= self.limit:
                return max(1, int(hits[0] + self.window - moment) + 1)
            hits.append(moment)
            return None

    def _evict(self, cutoff: float) -> None:
        stale = [k for k, v in self._hits.items() if not v or v[-1] <= cutoff]
        for key in stale:
            del self._hits[key]
        if len(self._hits) >= MAX_TRACKED_CLIENTS:
            oldest = min(self._hits, key=lambda k: self._hits[k][-1])
            del self._hits[oldest]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


_limiter: SlidingWindowLimiter | None = None
_login_limiter: SlidingWindowLimiter | None = None
_reset_limiter: SlidingWindowLimiter | None = None


def get_limiter(limit: int) -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None or _limiter.limit != limit:
        _limiter = SlidingWindowLimiter(limit)
    return _limiter


def get_login_limiter(limit: int) -> SlidingWindowLimiter:
    global _login_limiter
    if _login_limiter is None or _login_limiter.limit != limit:
        _login_limiter = SlidingWindowLimiter(limit)
    return _login_limiter


def get_reset_limiter(limit: int) -> SlidingWindowLimiter:
    global _reset_limiter
    if _reset_limiter is None or _reset_limiter.limit != limit:
        _reset_limiter = SlidingWindowLimiter(limit)
    return _reset_limiter


def reset_limiter() -> None:
    global _limiter, _login_limiter, _reset_limiter
    _limiter = None
    _login_limiter = None
    _reset_limiter = None


def client_address(request: Request, settings: Settings) -> str:
    """The address to count against. A configured header that is missing is an error."""
    header = settings.client_ip_header
    if header:
        raw = request.headers.get(header)
        value = raw.split(",")[0].strip() if raw else ""
        if not value:
            raise HTTPException(status_code=400, detail="client address is unavailable")
        return value
    if request.client is None or not request.client.host:
        raise HTTPException(status_code=400, detail="client address is unavailable")
    return request.client.host


def enforce_public_rate_limit(request: Request, settings: Settings) -> None:
    """Raise 429 when this client is over the unauthenticated estimate limit."""
    limit = settings.public_estimate_rate_limit
    if limit <= 0:
        return
    retry_after = get_limiter(limit).hit(client_address(request, settings))
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many estimates from this address. Try again in a minute.",
            headers={"Retry-After": str(retry_after)},
        )


def enforce_login_rate_limit(request: Request, settings: Settings) -> None:
    """Raise 429 when this client is over the shop sign-in limit."""
    limit = settings.login_rate_limit
    if limit <= 0:
        return
    retry_after = get_login_limiter(limit).hit(client_address(request, settings))
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many sign-in attempts from this address. Try again in a minute.",
            headers={"Retry-After": str(retry_after)},
        )


def enforce_reset_rate_limit(request: Request, settings: Settings) -> None:
    """Raise 429 when this client is over the password-reset limit.

    The numeric cap matches shop sign-in. The counter is separate so a burst
    of reset requests cannot lock a user out of ``/login``.
    """
    limit = settings.login_rate_limit
    if limit <= 0:
        return
    retry_after = get_reset_limiter(limit).hit(client_address(request, settings))
    if retry_after is not None:
        raise HTTPException(
            status_code=429,
            detail="Too many password-reset attempts from this address. Try again in a minute.",
            headers={"Retry-After": str(retry_after)},
        )
