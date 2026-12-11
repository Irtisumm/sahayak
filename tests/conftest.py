"""Shared pytest fixtures and configuration."""

# pytest-asyncio is configured in pyproject.toml (asyncio_mode = "auto").
# Step-1 tests use TestClient (sync) and monkeypatch async readiness checks.
