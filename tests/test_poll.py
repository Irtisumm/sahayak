"""Telegram poller tests: network-error resilience and 409 conflict shutdown."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from apps.telegram_poller import run_poller
from core.channels.telegram import TelegramAPIError


async def test_run_poller_survives_single_read_timeout(fake_deps, monkeypatch) -> None:
    calls: list[int] = []

    async def fake_get_updates(offset: int, long_poll_timeout: int = 30) -> list[dict[str, Any]]:
        calls.append(1)
        raise httpx.ReadTimeout("read timed out")

    monkeypatch.setattr(fake_deps.telegram, "get_updates", fake_get_updates)

    await run_poller(fake_deps, once=True)

    assert calls == [1]


async def test_run_poller_stops_on_409(fake_deps, monkeypatch) -> None:
    calls: list[int] = []

    async def fake_get_updates(offset: int, long_poll_timeout: int = 30) -> list[dict[str, Any]]:
        calls.append(1)
        raise TelegramAPIError("conflict", retryable=False, status_code=409)

    monkeypatch.setattr(fake_deps.telegram, "get_updates", fake_get_updates)

    await run_poller(fake_deps, once=True)

    assert calls == [1]


def test_handle_409_is_non_retryable(fake_deps) -> None:
    response = httpx.Response(409, json={"ok": False, "description": "conflict: another poller"})

    with pytest.raises(TelegramAPIError) as excinfo:
        fake_deps.telegram._handle("getUpdates", response)

    assert excinfo.value.status_code == 409
    assert excinfo.value.retryable is False
