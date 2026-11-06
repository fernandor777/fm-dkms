"""Embedding profile seeding for one tenant (plan 5.1, MVP-008).

`python -m dkms.cli seed-profile --tenant-id T` inserts the initial BGE-M3 profile for a tenant.
It never downloads a model and never contacts the network: the identity is fixed by this module
and the Settings default revision. The DB work runs as the migrator role
(DKMS_MIGRATION_DATABASE_URL), because runtime may only UPDATE `active` on profiles.

Idempotent: a second call with the same identity changes nothing. An active profile with a
different identity is a conflict, and the command refuses to run (exit 1).
"""

from __future__ import annotations

import hashlib
import unicodedata
import uuid
from dataclasses import dataclass
from enum import StrEnum

from sqlalchemy import Engine, text

from dkms.domain import validate_opaque_id

EMBEDDING_MODEL_ID = "BAAI/bge-m3"
EMBEDDING_DIMENSIONS = 1024
DISTANCE_METRIC = "cosine"

# Documented preprocessing contract. Its SHA-256 is stored as embedding_profiles.preprocessing_hash.
# Changing this text changes the hash, so every existing profile must be replaced by a new one.
# The text carries no instruction prefix: BGE-M3 dense passages and queries are embedded raw.
PREPROCESSING_SPEC = (
    "dkms-embedding-preprocessing v1\n"
    "unicode: NFC normalization of the input text\n"
    "whitespace: CRLF and CR become LF; each run of whitespace becomes one ASCII space;\n"
    "    leading and trailing whitespace is removed\n"
    "instruction prefix: none, for passages and queries alike\n"
    "tokenizer: BGE-M3 tokenizer, max_length 512 tokens including special tokens\n"
    "pooling: CLS token; output is L2-normalized to unit norm (tolerance 1e-3); float32\n"
)

# Advisory lock keys for seeding (two int4 keys, see seed_profile).
_LOCK_CLASS = "dkms-embedding-profile-seed"


class SeedAction(StrEnum):
    INSERT = "inserted"
    NOOP = "unchanged"


class ProfileConflictError(RuntimeError):
    """An active profile with a different identity already exists for the tenant."""


@dataclass(frozen=True)
class ProfileIdentity:
    model_id: str
    model_revision: str
    dimensions: int
    normalized: bool
    distance_metric: str
    preprocessing_hash: str


def preprocessing_hash() -> str:
    """Lowercase hex SHA-256 of PREPROCESSING_SPEC (UTF-8)."""
    normalized_spec = unicodedata.normalize("NFC", PREPROCESSING_SPEC)
    return hashlib.sha256(normalized_spec.encode("utf-8")).hexdigest()


def build_identity(model_revision: str) -> ProfileIdentity:
    revision = validate_opaque_id(model_revision, field="model_revision", max_chars=128)
    return ProfileIdentity(
        model_id=EMBEDDING_MODEL_ID,
        model_revision=revision,
        dimensions=EMBEDDING_DIMENSIONS,
        normalized=True,
        distance_metric=DISTANCE_METRIC,
        preprocessing_hash=preprocessing_hash(),
    )


def plan_seed(active: ProfileIdentity | None, wanted: ProfileIdentity) -> SeedAction:
    """Pure decision: insert when no active profile exists, no-op when it matches, else conflict."""
    if active is None:
        return SeedAction.INSERT
    if active == wanted:
        return SeedAction.NOOP
    raise ProfileConflictError(
        "an active embedding profile with a different identity already exists for this tenant "
        f"(model_revision={active.model_revision!r}, preprocessing_hash="
        f"{active.preprocessing_hash!r}); deactivate it through a reviewed change before seeding"
    )


def seed_profile(engine: Engine, tenant_id: str, model_revision: str) -> tuple[SeedAction, str]:
    """Seed the tenant's active profile in one short transaction. Returns (action, profile_id)."""
    tenant = validate_opaque_id(tenant_id, field="tenant_id")
    wanted = build_identity(model_revision)
    with engine.begin() as conn:
        # Serialize concurrent seeds for the same tenant (transaction-scoped advisory lock).
        conn.execute(
            text("SELECT pg_advisory_xact_lock(hashtext(:lock_class), hashtext(:tenant))"),
            {"lock_class": _LOCK_CLASS, "tenant": tenant},
        )
        row = conn.execute(
            text(
                "SELECT id, model_id, model_revision, dimensions, normalized, distance_metric, "
                "preprocessing_hash FROM embedding_profiles "
                "WHERE tenant_id = :tenant AND active"
            ),
            {"tenant": tenant},
        ).first()
        active = (
            None
            if row is None
            else ProfileIdentity(
                model_id=row.model_id,
                model_revision=row.model_revision,
                dimensions=row.dimensions,
                normalized=row.normalized,
                distance_metric=row.distance_metric,
                preprocessing_hash=row.preprocessing_hash.strip(),
            )
        )
        action = plan_seed(active, wanted)
        if action is SeedAction.NOOP:
            assert row is not None
            return action, str(row.id)
        profile_id = uuid.uuid4()
        conn.execute(
            text(
                "INSERT INTO embedding_profiles (id, tenant_id, model_id, model_revision, "
                "dimensions, normalized, distance_metric, preprocessing_hash, active) "
                "VALUES (:id, :tenant, :model_id, :model_revision, :dimensions, :normalized, "
                ":distance_metric, :preprocessing_hash, true)"
            ),
            {
                "id": profile_id,
                "tenant": tenant,
                "model_id": wanted.model_id,
                "model_revision": wanted.model_revision,
                "dimensions": wanted.dimensions,
                "normalized": wanted.normalized,
                "distance_metric": wanted.distance_metric,
                "preprocessing_hash": wanted.preprocessing_hash,
            },
        )
        return action, str(profile_id)
