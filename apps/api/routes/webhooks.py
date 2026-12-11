"""Webhook endpoints (webhook mode). Polling remains the default intake."""

from __future__ import annotations

from typing import Any

import structlog
from fastapi import APIRouter, Request

from apps.api.errors import ApiError

router = APIRouter(tags=["webhooks"])
log = structlog.get_logger("apps.api.routes.webhooks")


@router.post("/webhooks/telegram")
async def telegram_webhook(request: Request) -> dict[str, bool]:
    deps = request.app.state.deps
    adapter = deps.adapters.get("telegram")
    if adapter is None:
        raise ApiError("NO_ADAPTER", "Telegram adapter not configured", 500)

    if not await adapter.verify(request):
        raise ApiError("INVALID_SECRET", "Unauthorized", 401)

    payload = await _json_body(request)
    await deps.gateway.ingest("telegram", payload)
    return {"ok": True}


async def _json_body(request: Request) -> dict[str, Any]:
    try:
        data = await request.json()
    except Exception as exc:
        raise ApiError("BAD_JSON", "Invalid JSON body", 400) from exc
    if not isinstance(data, dict):
        raise ApiError("BAD_JSON", "Invalid JSON body", 400)
    return data
