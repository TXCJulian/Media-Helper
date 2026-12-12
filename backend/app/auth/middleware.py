from fastapi import Request
from fastapi.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.auth.session import check_session
from app.core import config

_AUTH_EXEMPT_EXACT = {"/health", "/openapi.json"}
_AUTH_EXEMPT_PREFIXES = ("/auth/", "/docs", "/redoc")


class AuthMiddleware:
    """Pure ASGI middleware - avoids BaseHTTPMiddleware's streaming/SSE buffering issues."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not config.AUTH_ENABLED:
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        if path in _AUTH_EXEMPT_EXACT or any(
            path.startswith(p) for p in _AUTH_EXEMPT_PREFIXES
        ):
            await self.app(scope, receive, send)
            return
        request = Request(scope)
        if not check_session(request):
            response = JSONResponse(
                {"detail": "Authentication required"}, status_code=401
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)
