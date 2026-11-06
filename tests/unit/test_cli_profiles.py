"""Unit tests for the seed-profile CLI decision logic (MVP-008). No database or network."""

from __future__ import annotations

import hashlib

import pytest

from dkms.cli.main import main
from dkms.cli.models import (
    EMBEDDING_MODEL_ID,
    PREPROCESSING_SPEC,
    ProfileConflictError,
    ProfileIdentity,
    SeedAction,
    build_identity,
    plan_seed,
    preprocessing_hash,
)
from dkms.domain import ValidationError

PINNED_PREPROCESSING_HASH = hashlib.sha256(PREPROCESSING_SPEC.encode("utf-8")).hexdigest()


def test_preprocessing_hash_is_sha256_of_the_documented_spec() -> None:
    assert preprocessing_hash() == PINNED_PREPROCESSING_HASH
    assert len(preprocessing_hash()) == 64
    # The spec carries no instruction prefix (BGE-M3 passages and queries are embedded raw).
    assert "instruction" in PREPROCESSING_SPEC and "none" in PREPROCESSING_SPEC


def test_build_identity_fixes_model_dimension_metric_and_normalization() -> None:
    identity = build_identity("rev-1")
    assert identity == ProfileIdentity(
        model_id=EMBEDDING_MODEL_ID,
        model_revision="rev-1",
        dimensions=1024,
        normalized=True,
        distance_metric="cosine",
        preprocessing_hash=PINNED_PREPROCESSING_HASH,
    )


@pytest.mark.parametrize("revision", ["", " padded ", "bad\x01rev", "x" * 129])
def test_build_identity_rejects_invalid_revisions(revision: str) -> None:
    with pytest.raises(ValidationError):
        build_identity(revision)


def test_plan_seed_inserts_when_no_active_profile() -> None:
    assert plan_seed(None, build_identity("rev-1")) is SeedAction.INSERT


def test_plan_seed_is_a_noop_for_the_same_identity() -> None:
    wanted = build_identity("rev-1")
    assert plan_seed(wanted, wanted) is SeedAction.NOOP


@pytest.mark.parametrize("field", ["model_revision", "preprocessing_hash", "dimensions"])
def test_plan_seed_refuses_a_different_identity(field: str) -> None:
    wanted = build_identity("rev-1")
    values = {
        "model_revision": "rev-2",
        "preprocessing_hash": "f" * 64,
        "dimensions": 768,
    }
    active = ProfileIdentity(**{**wanted.__dict__, field: values[field]})
    with pytest.raises(ProfileConflictError, match="different identity"):
        plan_seed(active, wanted)


def test_main_requires_the_migrator_dsn(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.delenv("DKMS_MIGRATION_DATABASE_URL", raising=False)
    assert main(["seed-profile", "--tenant-id", "t1"]) == 2
    assert "DKMS_MIGRATION_DATABASE_URL" in capsys.readouterr().err


def test_main_rejects_a_non_psycopg_dsn(monkeypatch: pytest.MonkeyPatch, capsys) -> None:
    monkeypatch.setenv("DKMS_MIGRATION_DATABASE_URL", "postgresql://u:p@127.0.0.1:1/x")
    assert main(["seed-profile", "--tenant-id", "t1"]) == 2
    assert "postgresql+psycopg://" in capsys.readouterr().err


def test_main_rejects_an_invalid_tenant_before_connecting(
    monkeypatch: pytest.MonkeyPatch, capsys
) -> None:
    # The DSN points nowhere: a validation failure must not reach the network.
    monkeypatch.setenv("DKMS_MIGRATION_DATABASE_URL", "postgresql+psycopg://u:p@127.0.0.1:1/x")
    assert main(["seed-profile", "--tenant-id", "bad\x01tenant"]) == 2
    assert "error" in capsys.readouterr().err


def test_main_requires_tenant_id(capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["seed-profile"])
    assert exc.value.code == 2
