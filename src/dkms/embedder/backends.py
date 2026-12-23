"""What the embedder service can run. ``DKMS_EMBEDDER_BACKEND`` names one entry of ``BACKENDS``.

To add another model or an external embedding API, write a class that satisfies
:class:`EmbeddingBackend` and register a factory for it here. The service checks every backend's
output (count, 1024 dimensions, finite, unit norm), so a backend that returns something else must
convert it. The identity it declares is what gets compared with the tenant's embedding profile.

The service is not the only thing tied to the current model: see ADR 019, "Switching models".
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final, Protocol

from dkms.adapters.embeddings.bge_m3 import provider_from_settings
from dkms.adapters.embeddings.fake import FakeEmbeddingProvider
from dkms.config import Settings
from dkms.ports.embeddings import EmbeddingProvider


class EmbeddingBackend(EmbeddingProvider, Protocol):
    @property
    def backend_name(self) -> str:
        """Reported with the identity; clients refuse ``fake`` outside test."""

    def load(self) -> None:
        """Make the backend ready (load weights, check credentials). Raises when it cannot."""


BackendFactory = Callable[[Settings], EmbeddingBackend]

BACKENDS: Final[Mapping[str, BackendFactory]] = MappingProxyType(
    {
        "bge_m3": provider_from_settings,
        "fake": FakeEmbeddingProvider,  # refuses production by itself
    }
)


def build_backend(settings: Settings) -> EmbeddingBackend:
    factory = BACKENDS.get(settings.embedder_backend)
    if factory is None:
        raise ValueError(
            f"unknown DKMS_EMBEDDER_BACKEND; known backends: {', '.join(sorted(BACKENDS))}"
        )
    return factory(settings)
