"""Admin API for tasks (Roadmap Phase 2+). See section 4.5.1 endpoint table."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/tasks", tags=["tasks"])
