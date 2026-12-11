"""Admin API for long-term memory (Roadmap Phase 5+)."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/memory", tags=["memory"])
