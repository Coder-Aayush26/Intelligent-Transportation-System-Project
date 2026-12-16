"""Lightweight, zero-dependency sliding-window rate limiter for FastAPI routes."""
from collections import defaultdict, deque
import os
import threading
import time
from typing import Callable, Deque, Dict

from fastapi import HTTPException, Request, status


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by bucket and client IP."""

    def __init__(self) -> None:
        self._hits: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def reset(self) -> None:
        """Clear all tracked request timestamps (useful in tests)."""
        with self._lock:
            self._hits.clear()

    def check(self, key: str, max_requests: int, window_seconds: int) -> None:
        """Record a request for `key` and raise HTTP 429 if the window quota is exceeded."""
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            q = self._hits[key]
            while q and q[0] <= cutoff:
                q.popleft()

            if len(q) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=f"Rate limit exceeded. Too many requests; please retry in {retry_after} seconds.",
                    headers={"Retry-After": str(retry_after)},
                )

            q.append(now)


rate_limiter = SlidingWindowRateLimiter()


def get_client_ip(request: Request) -> str:
    """Extract client IP respecting X-Forwarded-For proxy headers (e.g. Render / Vercel)."""
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first_ip = forwarded.split(",")[0].strip()
        if first_ip:
            return first_ip
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def rate_limit(bucket: str, max_requests: int, window_seconds: int = 60) -> Callable:
    """Create a FastAPI dependency enforcing `max_requests` per `window_seconds` per IP."""

    async def _dependency(request: Request) -> None:
        if os.getenv("DISABLE_RATE_LIMIT", "").lower() in ("1", "true", "yes"):
            return
        client_ip = get_client_ip(request)
        rate_limiter.check(f"{bucket}:{client_ip}", max_requests=max_requests, window_seconds=window_seconds)

    return _dependency
