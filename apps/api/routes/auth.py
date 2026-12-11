"""Dashboard authentication (OTP login, JWT) — Roadmap Phase 10+."""

from fastapi import APIRouter

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])
