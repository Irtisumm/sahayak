"""Unit tests for the standard error response contract (PROJECT_PLAN.md 4.5.3)."""

from __future__ import annotations

from fastapi import FastAPI, Query
from fastapi.testclient import TestClient
from starlette.exceptions import HTTPException as StarletteHTTPException

from apps.api.errors import ApiError, install_error_handlers
from apps.api.middleware import TraceIdMiddleware


def _make_app() -> FastAPI:
    app = FastAPI()
    app.add_middleware(TraceIdMiddleware)
    install_error_handlers(app)

    @app.get("/boom/api")
    async def boom_api() -> None:
        raise ApiError("TEAPOT", "I am a teapot", status_code=418, details={"x": 1})

    @app.get("/boom/http")
    async def boom_http() -> None:
        raise StarletteHTTPException(status_code=404, detail="nope")

    @app.get("/boom/unhandled")
    async def boom_unhandled() -> None:
        raise RuntimeError("kaboom")

    @app.get("/boom/validation")
    async def boom_validation(q: int = Query(...)) -> dict[str, int]:
        return {"q": q}

    return app


# raise_server_exceptions=False so the generic Exception handler's 500 response
# is returned (as in production under uvicorn) rather than re-raised by TestClient.
client = TestClient(_make_app(), raise_server_exceptions=False)


def _assert_envelope(body: dict) -> None:
    assert set(body.keys()) == {"error"}
    error = body["error"]
    assert set(error.keys()) == {"code", "message", "details", "trace_id"}
    assert isinstance(error["trace_id"], str)
    assert len(error["trace_id"]) > 0


def test_api_error_format() -> None:
    response = client.get("/boom/api")

    assert response.status_code == 418
    body = response.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "TEAPOT"
    assert body["error"]["message"] == "I am a teapot"
    assert body["error"]["details"] == {"x": 1}


def test_http_exception_uses_standard_format() -> None:
    response = client.get("/boom/http")

    assert response.status_code == 404
    body = response.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "HTTP_404"
    assert body["error"]["message"] == "nope"


def test_unhandled_exception_is_500_without_leaking() -> None:
    response = client.get("/boom/unhandled")

    assert response.status_code == 500
    body = response.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "INTERNAL_ERROR"
    assert "kaboom" not in body["error"]["message"]


def test_validation_error_uses_standard_format() -> None:
    response = client.get("/boom/validation?q=not-an-int")

    assert response.status_code == 422
    body = response.json()
    _assert_envelope(body)
    assert body["error"]["code"] == "VALIDATION_ERROR"
    assert "errors" in body["error"]["details"]


def test_trace_id_is_echoed_and_round_trips() -> None:
    response = client.get("/boom/api", headers={"X-Request-ID": "trace-123"})

    assert response.headers["X-Request-ID"] == "trace-123"
    assert response.json()["error"]["trace_id"] == "trace-123"
