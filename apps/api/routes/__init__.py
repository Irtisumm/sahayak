"""API route modules (webhooks + admin API)."""

from fastapi import APIRouter

health_router = APIRouter(tags=["health"])

# Importing the submodules registers their routes on their own routers. The
# routers below are mounted by stage as their steps land (see apps/api/main.py).
__all__ = ["health_router"]
