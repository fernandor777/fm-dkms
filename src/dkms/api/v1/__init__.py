"""Versioned (/v1) API routers. Resource routers are added by later issues."""

from fastapi import APIRouter

router = APIRouter(prefix="/v1")

from dkms.api.v1 import collections as _collections  # noqa: E402
from dkms.api.v1 import documents as _documents  # noqa: E402
from dkms.api.v1 import processing as _processing  # noqa: E402
from dkms.api.v1 import reads as _reads  # noqa: E402
from dkms.api.v1 import reindex as _reindex  # noqa: E402
from dkms.api.v1 import relations as _relations  # noqa: E402
from dkms.api.v1 import search as _search  # noqa: E402
from dkms.api.v1 import versions as _versions  # noqa: E402

router.include_router(_collections.router)
router.include_router(_documents.router)
router.include_router(_processing.router)
router.include_router(_reindex.router)
router.include_router(_search.router)
router.include_router(_reads.router)
router.include_router(_relations.router)
router.include_router(_versions.router)

__all__ = ["router"]
