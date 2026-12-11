"""Telegram/WhatsApp webhook endpoints (Roadmap Phase 1+).

Contract: adapters normalize payloads into a ``UnifiedMessage`` (3.4); the
gateway verifies, journalizes and enqueues. Implemented in later steps.
"""

from fastapi import APIRouter

router = APIRouter(tags=["webhooks"])
