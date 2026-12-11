"""Admin API for the Skill Library (Roadmap Phase 5+)."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/skills", tags=["skills"])
