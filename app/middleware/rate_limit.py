from typing import Callable

from fastapi import HTTPException, Request, Response, status
from jose import JWTError
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.redis_client import get_redis
from app.core.security import decode_token

# Stricter limit for AI-calling routes -- these hit Groq and cost real money per call.
AI_LIMITED_PREFIXES = ("/api/v1/ai/", "/api/v1/vocabulary/levels/")
AI_LIMITED_SUFFIXES = ("/suggest", "/quiz/submit")


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Redis-backed fixed-window rate limiting, keyed by authenticated user_id when a valid
    access token is present (falls back to IP for unauthenticated requests). Uses an atomic
    INCR + EXPIRE per window rather than an in-memory list, so it works correctly across
    multiple backend workers/processes.
    """

    def __init__(
        self,
        app,
        requests_per_minute: int = 60,
        ai_requests_per_minute: int = 10,
        exclude_paths: list[str] | None = None,
    ):
        super().__init__(app)
        self.requests_per_minute = requests_per_minute
        self.ai_requests_per_minute = ai_requests_per_minute
        self.exclude_paths = exclude_paths or [
            "/health", "/api/v1/docs", "/api/v1/openapi.json",
            "/assets", "/static", "/favicon.ico", "/logo",
        ]

    def _client_key(self, request: Request) -> str:
        auth_header = request.headers.get("authorization", "")
        if auth_header.lower().startswith("bearer "):
            token = auth_header[7:]
            try:
                payload = decode_token(token)
                user_id = payload.get("sub")
                if user_id and payload.get("type") == "access":
                    return f"user:{user_id}"
            except JWTError:
                pass
        # Behind the nginx reverse proxy, request.client.host is always nginx's own
        # address -- X-Real-IP carries the actual client IP (set via $remote_addr in
        # the nginx config). Falls back to request.client for local/direct-connection dev.
        # Railway's edge sets X-Forwarded-For (client first); nginx on the old VPS
        # set X-Real-IP. Honour both, else every anonymous visitor collapses into a
        # single shared bucket keyed on the proxy's own address.
        forwarded = request.headers.get("x-forwarded-for", "")
        real_ip = forwarded.split(",")[0].strip() or request.headers.get("x-real-ip")
        client_ip = real_ip or (request.client.host if request.client else "unknown")
        return f"ip:{client_ip}"

    def _is_ai_route(self, path: str) -> bool:
        if path.startswith("/api/v1/ai/"):
            return True
        return path.startswith("/api/v1/vocabulary/levels/") and any(
            path.endswith(suffix) for suffix in AI_LIMITED_SUFFIXES
        )

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        path = request.url.path
        if any(path.startswith(p) for p in self.exclude_paths):
            return await call_next(request)

        is_ai_route = self._is_ai_route(path)
        limit = self.ai_requests_per_minute if is_ai_route else self.requests_per_minute
        client_key = self._client_key(request)
        bucket = "ai" if is_ai_route else "general"
        redis_key = f"ratelimit:{bucket}:{client_key}"

        try:
            redis = get_redis()
            # INCR is atomic, so exactly one caller ever observes count == 1 for a given
            # key -- only that caller sets the window's expiry, avoiding a race and avoiding
            # a dependency on Redis 7's EXPIRE NX flag (not guaranteed on the deployed version).
            count = await redis.incr(redis_key)
            if count == 1:
                await redis.expire(redis_key, 60)
        except Exception:
            # Redis unreachable: fail open rather than taking the whole API down.
            return await call_next(request)

        if count > limit:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many requests. Please try again later.",
                headers={"Retry-After": "60"},
            )

        response = await call_next(request)
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(max(0, limit - count))
        return response
