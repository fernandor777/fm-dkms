"""CLI exit codes for `models fetch|verify` (MVP-020a). Offline: no network is attempted."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from dkms.cli.main import main

REVISION = "c" * 40


def _write_manifest(path: Path, data: bytes, name: str = "model.bin") -> Path:
    doc = {
        "docling": [],
        "docling_sources": [],
        "files": [
            {"path": name, "sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}
        ],
        "model": {
            "id": "test/model",
            "license": "MIT",
            "license_source": "unit test",
            "revision": REVISION,
            "source_host": "huggingface.co",
        },
        "schema_version": 1,
    }
    path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    return path


def test_verify_exits_zero_when_everything_matches(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = b"weights"
    manifest = _write_manifest(tmp_path / "manifest.json", data)
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "model.bin").write_bytes(data)
    code = main(["models", "verify", "--manifest", str(manifest), "--dest", str(dest)])
    assert code == 0
    assert "models verify: ok (1 files)" in capsys.readouterr().out


def test_verify_exits_one_and_lists_problems(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    manifest = _write_manifest(tmp_path / "manifest.json", b"weights")
    dest = tmp_path / "dest"
    dest.mkdir()
    code = main(["models", "verify", "--manifest", str(manifest), "--dest", str(dest)])
    captured = capsys.readouterr()
    assert code == 1
    assert "FAILED model.bin: missing" in captured.out


def test_verify_never_downloads_when_files_are_absent(tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path / "manifest.json", b"weights")
    dest = tmp_path / "dest"
    assert main(["models", "verify", "--manifest", str(manifest), "--dest", str(dest)]) == 1
    assert not dest.exists()


def test_missing_manifest_is_a_usage_error(tmp_path: Path) -> None:
    code = main(
        ["models", "verify", "--manifest", str(tmp_path / "absent.json"), "--dest", str(tmp_path)]
    )
    assert code == 2


def test_invalid_manifest_is_a_usage_error(tmp_path: Path) -> None:
    bad = tmp_path / "manifest.json"
    bad.write_text('{"schema_version": 1}', encoding="utf-8")
    assert main(["models", "verify", "--manifest", str(bad), "--dest", str(tmp_path)]) == 2


def test_destination_that_is_a_file_is_a_usage_error(tmp_path: Path) -> None:
    manifest = _write_manifest(tmp_path / "manifest.json", b"weights")
    not_a_dir = tmp_path / "file"
    not_a_dir.write_bytes(b"x")
    code = main(["models", "fetch", "--manifest", str(manifest), "--dest", str(not_a_dir)])
    assert code == 2


def test_fetch_requires_a_subcommand() -> None:
    with pytest.raises(SystemExit) as excinfo:
        main(["models"])
    assert excinfo.value.code == 2


def test_seed_profile_still_requires_the_migrator_dsn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("DKMS_MIGRATION_DATABASE_URL", raising=False)
    assert main(["seed-profile", "--tenant-id", "t1"]) == 2
