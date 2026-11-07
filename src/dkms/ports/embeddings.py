"""Embedding provider port (plan sections 2, 6, 8.3).

Identity attributes are read-only properties so that frozen dataclasses (and other
immutable implementations) satisfy the Protocol structurally.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Protocol


class EmbeddingError(RuntimeError):
    """A provider call failed or returned output that violates the vector contract (8.3)."""


class EmbeddingInputError(EmbeddingError):
    """Input text is not embeddable (not a string, or empty after normalization)."""


class EmbeddingUnavailable(EmbeddingError):
    """The provider cannot serve the call now (busy past the query timeout, or artifacts unusable).

    The API maps this to 503 EMBEDDING_UNAVAILABLE; keyword search is unaffected.
    """


class ProfileMismatchError(EmbeddingError):
    """The provider identity differs from the tenant's active embedding profile."""


class EmbeddingProvider(Protocol):
    @property
    def model_id(self) -> str: ...

    @property
    def model_revision(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    @property
    def preprocessing_hash(self) -> str: ...

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]: ...

    def embed_query(self, query: str) -> list[float]: ...


@dataclass(frozen=True)
class ProfileValues:
    """The immutable identity of an embedding profile (embedding_profiles columns, section 5.1)."""

    model_id: str
    model_revision: str
    dimensions: int
    preprocessing_hash: str


_PROFILE_FIELDS = ("model_id", "model_revision", "dimensions", "preprocessing_hash")


def profile_values_from_mapping(row: Mapping[str, Any]) -> ProfileValues:
    """Build ProfileValues from a row mapping (e.g. `result.row._mapping`). CHAR(64) is stripped."""
    missing = [name for name in _PROFILE_FIELDS if name not in row]
    if missing:
        raise ProfileMismatchError(f"profile is missing fields: {', '.join(missing)}")
    dimensions = row["dimensions"]
    if type(dimensions) is not int:
        raise ProfileMismatchError("profile dimensions must be an integer")
    return ProfileValues(
        model_id=str(row["model_id"]),
        model_revision=str(row["model_revision"]),
        dimensions=dimensions,
        preprocessing_hash=str(row["preprocessing_hash"]).strip(),
    )


def mismatched_profile_fields(
    *,
    model_id: str,
    model_revision: str,
    dimensions: int,
    preprocessing_hash: str,
    profile: ProfileValues | Mapping[str, Any],
) -> tuple[str, ...]:
    """Names of identity fields that differ. Values are never echoed (sanitized detail)."""
    wanted = profile if isinstance(profile, ProfileValues) else profile_values_from_mapping(profile)
    actual = {
        "model_id": model_id,
        "model_revision": model_revision,
        "dimensions": dimensions,
        "preprocessing_hash": preprocessing_hash,
    }
    expected = {
        "model_id": wanted.model_id,
        "model_revision": wanted.model_revision,
        "dimensions": wanted.dimensions,
        "preprocessing_hash": wanted.preprocessing_hash,
    }
    return tuple(name for name in _PROFILE_FIELDS if actual[name] != expected[name])


def check_profile_matches(
    provider: EmbeddingProvider, profile: ProfileValues | Mapping[str, Any]
) -> None:
    """Raise ProfileMismatchError unless the provider identity equals the tenant profile values."""
    diff = mismatched_profile_fields(
        model_id=provider.model_id,
        model_revision=provider.model_revision,
        dimensions=provider.dimensions,
        preprocessing_hash=provider.preprocessing_hash,
        profile=profile,
    )
    if diff:
        raise ProfileMismatchError(
            "embedding provider does not match the active profile; mismatched fields: "
            + ", ".join(diff)
        )
