"""S11-016c (F-07): startup sweeps for dkms-stage-*, dkms-upload-* and dkms-parse-*.

Same rule as the original parse sweep: only real directories, never symlinks, an mtime older than
one hour, and only the prefixes the process owns. Every test points the default temporary root at
``tmp_path``, so the real ``/tmp`` is never swept.
"""

from __future__ import annotations

import logging
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from dkms.adapters import temp_dirs
from dkms.adapters.temp_dirs import sweep_stale_temp_dirs
from dkms.config import Settings
from dkms.main import create_app
from dkms.worker import main as worker_main
from dkms.worker import subprocess_parser
from dkms.worker.subprocess_parser import sweep_stale_parse_dirs

HOUR = 3600
# Real time: the startup sweeps read the wall clock, so the fixture ages are relative to it.
NOW = time.time()


def _aged_dir(path: Path, age_seconds: float) -> Path:
    path.mkdir(parents=True)
    (path / "payload.bin").write_bytes(b"residue")
    os.utime(path, (NOW - age_seconds, NOW - age_seconds))
    return path


def _settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        database_url=SecretStr("postgresql+psycopg://u:p@h/d"),
    )


@pytest.fixture
def temp_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "tmp"
    root.mkdir()
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(root))
    return root


def test_sweep_removes_stale_dirs_of_each_listed_prefix_only(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    stage_old = _aged_dir(base / "dkms-stage-old", 2 * HOUR)
    parse_old = _aged_dir(base / "dkms-parse-old", 2 * HOUR)
    upload_old = _aged_dir(base / "dkms-upload-old", 2 * HOUR)
    stage_fresh = _aged_dir(base / "dkms-stage-fresh", 10)
    other_old = _aged_dir(base / "unrelated-old", 2 * HOUR)
    stage_file = base / "dkms-stage-file"
    stage_file.write_text("not a directory")
    os.utime(stage_file, (NOW - 2 * HOUR, NOW - 2 * HOUR))
    target = _aged_dir(tmp_path / "target", 2 * HOUR)
    link = base / "dkms-stage-link"
    link.symlink_to(target, target_is_directory=True)
    os.utime(link, (NOW - 2 * HOUR, NOW - 2 * HOUR), follow_symlinks=False)

    removed = sweep_stale_temp_dirs(("dkms-stage-", "dkms-parse-"), base, now=lambda: NOW)

    assert removed == 2
    assert not stage_old.exists()
    assert not parse_old.exists()
    assert upload_old.is_dir()  # not a prefix of this sweep
    assert stage_fresh.is_dir()
    assert other_old.is_dir()
    assert stage_file.is_file()
    assert link.is_symlink()
    assert (target / "payload.bin").read_bytes() == b"residue"


def test_sweep_with_no_prefix_or_missing_base_removes_nothing(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    kept = _aged_dir(base / "dkms-stage-old", 2 * HOUR)
    assert sweep_stale_temp_dirs((), base, now=lambda: NOW) == 0
    assert sweep_stale_temp_dirs(("dkms-stage-",), tmp_path / "missing", now=lambda: NOW) == 0
    assert kept.is_dir()


def test_threshold_is_the_one_hour_rule_of_the_parse_sweep() -> None:
    assert temp_dirs.STALE_TEMP_DIR_SECONDS == 3600.0
    assert subprocess_parser.STALE_PARSE_DIR_SECONDS == temp_dirs.STALE_TEMP_DIR_SECONDS


def test_parse_sweep_keeps_its_signature_and_behaviour(tmp_path: Path) -> None:
    base = tmp_path / "tmp"
    base.mkdir()
    parse_old = _aged_dir(base / "dkms-parse-old", 2 * HOUR)
    stage_old = _aged_dir(base / "dkms-stage-old", 2 * HOUR)
    assert sweep_stale_parse_dirs(base, now=lambda: NOW) == 1
    assert not parse_old.exists()
    assert stage_old.is_dir()


def test_worker_startup_sweeps_parse_and_stage_but_not_upload(temp_root: Path) -> None:
    parse_old = _aged_dir(temp_root / "dkms-parse-old", 2 * HOUR)
    stage_old = _aged_dir(temp_root / "dkms-stage-old", 2 * HOUR)
    upload_old = _aged_dir(temp_root / "dkms-upload-old", 2 * HOUR)
    stage_fresh = _aged_dir(temp_root / "dkms-stage-fresh", 60)

    worker_main._sweep_stale_temp_dirs_at_startup()

    assert not parse_old.exists()
    assert not stage_old.exists()
    assert upload_old.is_dir()  # the API owns upload directories
    assert stage_fresh.is_dir()


def test_worker_startup_sweep_failure_is_logged_and_does_not_raise(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failing(*args: Any, **kwargs: Any) -> int:
        raise OSError("disk unavailable")

    monkeypatch.setattr(worker_main, "sweep_stale_temp_dirs", failing)
    with caplog.at_level(logging.WARNING, logger="dkms.worker"):
        worker_main._sweep_stale_temp_dirs_at_startup()
    assert "stale temporary directory sweep failed; continuing" in caplog.text


def test_api_startup_sweeps_stale_upload_dirs_and_keeps_fresh_ones(temp_root: Path) -> None:
    upload_old = _aged_dir(temp_root / "dkms-upload-old", 2 * HOUR)
    upload_fresh = _aged_dir(temp_root / "dkms-upload-fresh", 60)
    stage_old = _aged_dir(temp_root / "dkms-stage-old", 2 * HOUR)
    parse_old = _aged_dir(temp_root / "dkms-parse-old", 2 * HOUR)
    app = create_app(_settings())
    with TestClient(app):
        pass

    assert not upload_old.exists()
    assert upload_fresh.is_dir()
    # The API process does not own worker prefixes.
    assert stage_old.is_dir()
    assert parse_old.is_dir()


def test_api_startup_sweep_failure_never_stops_startup(
    temp_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def failing(*args: Any, **kwargs: Any) -> int:
        raise OSError("disk unavailable")

    monkeypatch.setattr("dkms.main.sweep_stale_temp_dirs", failing)
    app = create_app(_settings())
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200


def test_api_startup_with_a_missing_temp_root_still_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path / "absent"))
    app = create_app(_settings())
    with TestClient(app) as client:
        assert client.get("/health/live").status_code == 200
