"""Shape checks for the committed supply-chain evidence (MVP-032e). No Docker, network or scanners.

Validates docs/supply-chain/ as written by scripts/supply_chain.sh: the manifest parses and lists
the expected images, each SBOM hash matches its committed file, the summaries exist, and the script
does not reference a `latest` tool image.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

REPO = Path(__file__).resolve().parents[2]
SUPPLY_DIR = REPO / "docs" / "supply-chain"
SCRIPT = REPO / "scripts" / "supply_chain.sh"
EXPECTED_IMAGES = {
    "dkms-api",
    "dkms-s3dev",
    "dkms-worker",
    "dkms-embedder",
    "nginx-gateway",
    "postgres-pgvector",
}
LATEST_REF = re.compile(r"(:latest\b|@latest\b)")


def _manifest() -> dict[str, Any]:
    data = json.loads((SUPPLY_DIR / "image-manifest.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_manifest_lists_expected_images() -> None:
    images = _manifest()["images"]
    assert set(images) == EXPECTED_IMAGES


def test_manifest_entries_have_required_fields() -> None:
    required = {
        "reference",
        "image_id",
        "repo_digests",
        "created",
        "size_bytes",
        "base_image",
        "sbom_file",
        "sbom_sha256",
        "uv_lock_sha256",
        "git_commit",
        "tool_versions",
    }
    for name, entry in _manifest()["images"].items():
        missing = required - set(entry)
        assert not missing, f"{name} lacks {sorted(missing)}"


def test_manifest_sbom_hashes_match_committed_files() -> None:
    for name, entry in _manifest()["images"].items():
        sbom = SUPPLY_DIR / entry["sbom_file"]
        assert sbom.is_file(), f"{name}: committed SBOM {sbom} is missing"
        assert _sha256(sbom) == entry["sbom_sha256"], f"{name}: SBOM sha256 mismatch"
        assert sbom.stat().st_size <= 1_572_864 or sbom.suffix == ".gz", (
            f"{name}: SBOM above the 1.5 MB limit without gzip"
        )


def test_manifest_uv_lock_hash_matches_lock_file() -> None:
    expected = _sha256(REPO / "uv.lock")
    for name, entry in _manifest()["images"].items():
        assert entry["uv_lock_sha256"] == expected, f"{name}: uv.lock sha256 differs"


@pytest.mark.parametrize("filename", ["advisories.md", "licenses.md", "README.md"])
def test_summary_documents_exist_and_are_non_empty(filename: str) -> None:
    path = SUPPLY_DIR / filename
    assert path.is_file(), f"{path} is missing"
    assert path.stat().st_size > 0, f"{path} is empty"


def test_advisories_states_point_in_time_limit() -> None:
    text = (SUPPLY_DIR / "advisories.md").read_text(encoding="utf-8")
    assert "Point-in-time result" in text
    assert "not a security assurance" in text
    assert "Grype vulnerability DB" in text


def test_supply_chain_script_has_no_latest_tool_reference() -> None:
    text = SCRIPT.read_text(encoding="utf-8")
    assert "set -euo pipefail" in text
    offenders = [line for line in text.splitlines() if LATEST_REF.search(line)]
    assert offenders == [], f"latest-tagged reference in scripts/supply_chain.sh: {offenders}"
