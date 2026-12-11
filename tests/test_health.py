"""Unit tests for /health and /ready (readiness checks monkeypatched)."""

from __future__ import annotations

from fastapi.testclient import TestClient
from pytest import MonkeyPatch

from apps.api.main import app
from apps.api.routes import health

client = TestClient(app)


async def _ok() -> bool:
    return True


async def _down() -> bool:
    return False


def test_health_always_ok() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_ready_when_all_dependencies_up(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(health, "_check_database", _ok)
    monkeypatch.setattr(health, "_check_redis", _ok)

    response = client.get("/ready")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "redis": "ok"},
    }


def test_ready_503_when_redis_down(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(health, "_check_database", _ok)
    monkeypatch.setattr(health, "_check_redis", _down)

    response = client.get("/ready")

    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "not_ready"
    assert body["checks"] == {"database": "ok", "redis": "unavailable"}


def test_ready_503_when_database_down(monkeypatch: MonkeyPatch) -> None:
    monkeypatch.setattr(health, "_check_database", _down)
    monkeypatch.setattr(health, "_check_redis", _ok)

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"
