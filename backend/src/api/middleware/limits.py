"""Refuses oversized request bodies before they are read."""
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from src.config.settings import settings


class BodySizeLimitMiddleware:
    """Answers 413 when Content-Length is above the largest upload the app accepts (a voice recording).

    This guards the backend when it is reached directly; behind nginx, client_max_body_size does the same earlier.
    """

    def __init__(self, app: ASGIApp, max_bytes: int | None = None) -> None:
        self.app = app
        self.max_bytes = max_bytes or settings.VOICE_MAX_AUDIO_BYTES + 1024 * 1024

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http":
            declared = dict(scope.get("headers") or []).get(b"content-length")
            if declared and declared.isdigit() and int(declared) > self.max_bytes:
                response = JSONResponse({"detail": "The request is too large."}, status_code=413)
                await response(scope, receive, send)
                return
        await self.app(scope, receive, send)
