"""Security helpers: headers middleware, origin check, in-memory rate limiting."""
from __future__ import annotations

import time
from collections import defaultdict, deque
from typing import Deque, Dict, Tuple

from fastapi import HTTPException, Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

from .config import settings


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        csp = (
            "default-src 'self'; "
            "style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'self'; "
            "form-action 'self'"
        )
        response.headers.setdefault("Content-Security-Policy", csp)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Permissions-Policy", "microphone=(self)")
        return response


def _host_from_url(url: str) -> str:
    # url like https://example.com:443/path
    try:
        without_scheme = url.split("://", 1)[1]
        hostport = without_scheme.split("/", 1)[0]
        return hostport.lower()
    except Exception:
        return ""


def check_origin(request: Request) -> None:
    """Validate Origin/Referer for mutating requests and WS handshakes."""
    origin = request.headers.get("origin")
    referer = request.headers.get("referer")
    source = origin or referer
    if not source:
        # Allow non-browser clients (curl/smoke tests) that don't send Origin.
        # For cookie-authenticated browser requests Origin is expected; we also
        # rely on SameSite=Lax cookie as defense in depth.
        return
    host = _host_from_url(source)
    # Accept configured domain and localhost/127.0.0.1 for local runs.
    allowed = {
        settings.domain.lower(),
        f"{settings.domain.lower()}:{settings.app_port}",
        "localhost",
        "127.0.0.1",
        f"localhost:{settings.app_port}",
        f"127.0.0.1:{settings.app_port}",
        "localhost:8080",
        "127.0.0.1:8080",
        "localhost:5173",
        "127.0.0.1:5173",
    }
    # also allow the actual Host header (covers reverse proxy cases)
    req_host = (request.headers.get("host") or "").lower()
    if req_host:
        allowed.add(req_host)
    if host not in allowed:
        raise HTTPException(status_code=403, detail="Недопустимый источник запроса")


class RateLimiter:
    """Simple in-memory sliding-window rate limiter."""

    def __init__(self) -> None:
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)

    def check(self, key: str, limit: int, window_seconds: int) -> Tuple[bool, int]:
        now = time.monotonic()
        q = self._hits[key]
        cutoff = now - window_seconds
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= limit:
            retry_after = max(1, int(window_seconds - (now - q[0])))
            return False, retry_after
        q.append(now)
        return True, 0

    def reset(self, key: str) -> None:
        self._hits.pop(key, None)


login_limiter = RateLimiter()
chat_limiter = RateLimiter()


def client_ip(request: Request) -> str:
    # uvicorn with --proxy-headers will set scope client/headers appropriately;
    # fall back to direct client.
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"
