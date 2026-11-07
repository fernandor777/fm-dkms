"""Pinned model artifacts (MVP-020a): manifest, offline verification and explicit prefetch."""

from dkms.model_artifacts.manifest import (
    ManifestError,
    ModelArtifactError,
    ModelManifest,
    VerificationResult,
    default_model_dir,
    load_manifest,
    require_verified,
    verify_model_dir,
)

__all__ = [
    "ManifestError",
    "ModelArtifactError",
    "ModelManifest",
    "VerificationResult",
    "default_model_dir",
    "load_manifest",
    "require_verified",
    "verify_model_dir",
]
