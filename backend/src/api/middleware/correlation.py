"""HTTP correlation middleware."""
import time
import re
from uuid import uuid4

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from src.observability.context import call_id_context, request_id_context
from src.observability.metrics import (
    http_request_duration_seconds,
    http_requests_total,
)


_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _route_label(request: Request) -> str:
    """The route template ("/api/voice-assistant/audio/{audio_id}"), never the raw path.

    A raw path as a metric label gives every audio id, and every URL a scanner makes up, its own time series,
    which grows without limit. Paths that match no route share one label.
    """
    route = request.scope.get("route")
    return getattr(route, "path", None) or "unmatched"


def safe_request_id(supplied: str) -> str:
    """The caller's X-Request-ID when it is short and plain, otherwise a new one, so it cannot inject text into logs."""
    return supplied if _REQUEST_ID.match(supplied or "") else uuid4().hex


class CorrelationMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        request_id = safe_request_id(request.headers.get("X-Request-ID", ""))
        token = request_id_context.set(request_id)
        call_id = request.query_params.get("call_sid") or request.query_params.get("CallSid")
        call_token = call_id_context.set(call_id) if call_id else None
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            path = _route_label(request)
            elapsed = time.perf_counter() - started
            http_request_duration_seconds.labels(request.method, path).observe(elapsed)
            http_requests_total.labels(request.method, path, str(status)).inc()
            request_id_context.reset(token)
            if call_token is not None:
                call_id_context.reset(call_token)
