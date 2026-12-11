"""Admin API for approvals (Roadmap Phase 3+)."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/approvals", tags=["approvals"])
