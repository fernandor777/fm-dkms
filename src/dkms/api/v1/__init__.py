"""Versioned (/v1) API routers. Resource routers are added by later issues."""

from fastapi import APIRouter

router = APIRouter(prefix="/v1")

from dkms.api.v1 import documents as _documents  # noqa: E402
from dkms.api.v1 import versions as _versions  # noqa: E402

router.include_router(_documents.router)
router.include_router(_versions.router)

__all__ = ["router"]
