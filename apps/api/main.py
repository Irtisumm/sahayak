"""FastAPI application factory and entrypoint."""

from __future__ import annotations

import structlog
from fastapi import FastAPI

from apps.api.errors import install_error_handlers
from apps.api.middleware import TraceIdMiddleware
from apps.api.routes.health import router as health_router
from apps.api.routes.webhooks import router as webhook_router
from core.config import get_settings
from core.deps import Deps
from core.logging import configure_logging

log = structlog.get_logger("apps.api.main")


def create_app(deps: Deps | None = None) -> FastAPI:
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

    if deps is None:
        deps = Deps(settings)
    app.state.deps = deps

    app.include_router(health_router)
    app.include_router(webhook_router)

    log.info("app_created", env=settings.app_env)
    return app


app = create_app()
