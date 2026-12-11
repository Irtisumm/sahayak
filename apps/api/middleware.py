"""Request middleware: trace-id propagation into structlog context."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from contextvars import ContextVar

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

_REQUEST_ID_HEADER = "X-Request-ID"

trace_id_context: ContextVar[str] = ContextVar("trace_id", default="-")


def current_trace_id() -> str:
    """Return the trace id for the current request context (``-`` outside one)."""
    return trace_id_context.get()


class TraceIdMiddleware(BaseHTTPMiddleware):
    """Bind a request trace id to structlog and echo it on the response.

    The id is taken from the ``X-Request-ID`` header when present, otherwise
    a fresh UUID v4 is generated.
    """

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        trace_id = request.headers.get(_REQUEST_ID_HEADER) or str(uuid.uuid4())
        token = trace_id_context.set(trace_id)
        structlog.contextvars.bind_contextvars(trace_id=trace_id)
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("trace_id")
            trace_id_context.reset(token)
        response.headers[_REQUEST_ID_HEADER] = trace_id
        return response
