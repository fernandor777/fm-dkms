"""Liveness probe. Must not depend on DB, S3, or models (readiness is MVP-028)."""

from typing import Final

from fastapi import APIRouter

router = APIRouter(tags=["health"])

_LIVE_BODY: Final = {"status": "ok"}


@router.get("/health/live")
def live() -> dict[str, str]:
    return dict(_LIVE_BODY)
