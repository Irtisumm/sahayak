"""FastAPI application factory and entrypoint.

Run with: ``uvicorn apps.api.main:app --reload``
"""

from __future__ import annotations

import structlog
from fastapi import FastAPI

from apps.api.errors import install_error_handlers
from apps.api.middleware import TraceIdMiddleware
from apps.api.routes.health import router as health_router
from core.config import get_settings
from core.logging import configure_logging

log = structlog.get_logger("apps.api.main")


def create_app() -> FastAPI:
    """Build and configure the ASGI app (kept factory-style for testability)."""
    settings = get_settings()
    configure_logging(settings.log_level, json_logs=settings.log_json)

    app = FastAPI(
        title="Sahayak",
        version="0.1.0",
        docs_url="/docs",
        openapi_url="/openapi.json",
    )
    app.add_middleware(TraceIdMiddleware)
    install_error_handlers(app)

    app.include_router(health_router)

    log.info("app_created", env=settings.app_env)
    return app


app = create_app()
