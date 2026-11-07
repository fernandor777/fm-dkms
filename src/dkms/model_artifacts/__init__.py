"""Pinned model artifacts (MVP-020a): manifest, offline verification and explicit prefetch."""

from dkms.model_artifacts.manifest import (
    ManifestError,
    ModelManifest,
    VerificationResult,
    default_model_dir,
    load_manifest,
    verify_model_dir,
)

__all__ = [
    "ManifestError",
    "ModelManifest",
    "VerificationResult",
    "default_model_dir",
    "load_manifest",
    "verify_model_dir",
]
