"""Explicit prefetch against a loopback http.server (MVP-020a). No external network."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from dkms.model_artifacts.fetch import (
    FetchError,
    check_docling_download_url,
    check_download_url,
    check_origin,
    fetch_model,
)
from dkms.model_artifacts.manifest import (
    DoclingSource,
    ManifestFile,
    ModelIdentity,
    ModelManifest,
)

REVISION = "b" * 40
MODEL_ID = "test/model"
RESOLVE_PREFIX = f"/{MODEL_ID}/resolve/{REVISION}/"


@dataclass
class _Server:
    base_url: str
    served: dict[str, bytes]
    requests: list[str] = field(default_factory=list)
    redirects: dict[str, str] = field(default_factory=dict)


@pytest.fixture
def server() -> Iterator[_Server]:
    state = _Server(base_url="", served={})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # silence test output
            return

        def do_GET(self) -> None:
            state.requests.append(self.path)
            if self.path in state.redirects:
                self.send_response(302)
                self.send_header("Location", state.redirects[self.path])
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if not self.path.startswith(RESOLVE_PREFIX):
                self.send_error(404)
                return
            name = self.path[len(RESOLVE_PREFIX) :]
            body = state.served.get(name)
            if body is None:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    state.base_url = f"http://127.0.0.1:{httpd.server_address[1]}"
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield state
    finally:
        httpd.shutdown()
        httpd.server_close()


def _manifest(files: dict[str, bytes]) -> ModelManifest:
    entries = tuple(
        ManifestFile(path=p, size_bytes=len(d), sha256=hashlib.sha256(d).hexdigest())
        for p, d in sorted(files.items())
    )
    return ModelManifest(
        model=ModelIdentity(
            id=MODEL_ID,
            revision=REVISION,
            license="MIT",
            license_source="unit test",
            source_host="huggingface.co",
        ),
        files=entries,
    )


FILES = {"1_Pooling/config.json": b'{"p": 1}', "model.bin": b"weights-" * 1000}


def test_fetch_downloads_verifies_and_renames_atomically(server: _Server, tmp_path: Path) -> None:
    server.served.update(FILES)
    dest = tmp_path / "model"
    results = fetch_model(
        _manifest(FILES),
        dest,
        origin=server.base_url,
        allow_loopback_http=True,
    )
    assert [r.status for r in results] == ["downloaded", "downloaded"]
    for rel, data in FILES.items():
        assert (dest / rel).read_bytes() == data
    assert not list(dest.rglob("*.part"))


def test_second_fetch_skips_verified_files(server: _Server, tmp_path: Path) -> None:
    server.served.update(FILES)
    dest = tmp_path / "model"
    fetch_model(_manifest(FILES), dest, origin=server.base_url, allow_loopback_http=True)
    server.requests.clear()
    results = fetch_model(_manifest(FILES), dest, origin=server.base_url, allow_loopback_http=True)
    assert [r.status for r in results] == ["verified", "verified"]
    assert server.requests == []


def test_fetch_resumes_by_downloading_only_missing_files(server: _Server, tmp_path: Path) -> None:
    server.served.update(FILES)
    dest = tmp_path / "model"
    (dest / "1_Pooling").mkdir(parents=True)
    (dest / "1_Pooling" / "config.json").write_bytes(FILES["1_Pooling/config.json"])
    results = fetch_model(_manifest(FILES), dest, origin=server.base_url, allow_loopback_http=True)
    assert [r.status for r in results] == ["verified", "downloaded"]
    assert server.requests == [RESOLVE_PREFIX + "model.bin"]


def test_hash_mismatch_is_rejected_and_leaves_no_final_file(
    server: _Server, tmp_path: Path
) -> None:
    server.served["model.bin"] = b"X" * len(FILES["model.bin"])  # same size, wrong bytes
    dest = tmp_path / "model"
    with pytest.raises(FetchError, match="sha256 mismatch"):
        fetch_model(
            _manifest({"model.bin": FILES["model.bin"]}),
            dest,
            origin=server.base_url,
            allow_loopback_http=True,
        )
    assert not (dest / "model.bin").exists()
    assert not (dest / "model.bin.part").exists()


def test_oversized_download_is_stopped_and_discarded(server: _Server, tmp_path: Path) -> None:
    server.served["model.bin"] = FILES["model.bin"] + b"extra"
    dest = tmp_path / "model"
    with pytest.raises(FetchError, match="exceeds manifest size"):
        fetch_model(
            _manifest({"model.bin": FILES["model.bin"]}),
            dest,
            origin=server.base_url,
            allow_loopback_http=True,
        )
    assert not (dest / "model.bin").exists()
    assert not (dest / "model.bin.part").exists()


def test_http_error_is_a_fetch_error(server: _Server, tmp_path: Path) -> None:
    dest = tmp_path / "model"
    with pytest.raises(FetchError, match="HTTP 404"):
        fetch_model(
            _manifest({"model.bin": b"abc"}),
            dest,
            origin=server.base_url,
            allow_loopback_http=True,
        )
    assert not (dest / "model.bin").exists()


def test_redirect_within_the_same_origin_is_followed(server: _Server, tmp_path: Path) -> None:
    server.served["real.bin"] = b"payload"
    server.redirects[RESOLVE_PREFIX + "model.bin"] = RESOLVE_PREFIX + "real.bin"
    dest = tmp_path / "model"
    fetch_model(
        _manifest({"model.bin": b"payload"}),
        dest,
        origin=server.base_url,
        allow_loopback_http=True,
    )
    assert (dest / "model.bin").read_bytes() == b"payload"


def test_redirect_to_a_foreign_host_is_refused(server: _Server, tmp_path: Path) -> None:
    server.redirects[RESOLVE_PREFIX + "model.bin"] = "https://evil.example/model.bin"
    dest = tmp_path / "model"
    with pytest.raises(FetchError, match="redirect to a host outside"):
        fetch_model(
            _manifest({"model.bin": b"payload"}),
            dest,
            origin=server.base_url,
            allow_loopback_http=True,
        )
    assert not (dest / "model.bin").exists()
    assert not any("evil" in r for r in server.requests)


def test_off_pattern_urls_are_refused() -> None:
    manifest = _manifest({"model.bin": b"x"})
    origin = "https://huggingface.co"
    good = f"{origin}/{MODEL_ID}/resolve/{REVISION}/model.bin"
    check_download_url(manifest, "model.bin", good, origin)
    off_pattern = [
        f"{origin}/{MODEL_ID}/resolve/main/model.bin",
        f"{origin}/{MODEL_ID}/blob/{REVISION}/model.bin",
        f"https://evil.example/{MODEL_ID}/resolve/{REVISION}/model.bin",
        f"{origin}/{MODEL_ID}/resolve/{REVISION}/other.bin",
        f"http://huggingface.co/{MODEL_ID}/resolve/{REVISION}/model.bin",
    ]
    for url in off_pattern:
        with pytest.raises(FetchError, match="off-pattern"):
            check_download_url(manifest, "model.bin", url, origin)


def test_origin_must_be_the_manifest_host_unless_loopback_test_mode() -> None:
    manifest = _manifest({"model.bin": b"x"})
    check_origin("https://huggingface.co", manifest, allow_loopback_http=False)
    for origin, loopback in (
        ("https://evil.example", False),
        ("http://huggingface.co", False),
        ("http://127.0.0.1:9", False),
        ("https://huggingface.co/extra", False),
        ("https://evil.example", True),
    ):
        with pytest.raises(FetchError):
            check_origin(origin, manifest, allow_loopback_http=loopback)
    check_origin("http://127.0.0.1:9", manifest, allow_loopback_http=True)


# Docling entries (MVP-018a): URLs come from the entry's own repository and revision. --------

DOCLING_FOLDER = "test--model"
DOCLING_IN_REPO = "sub/x.bin"
DOCLING_DATA = b"docling-bytes" * 50


def _docling_manifest(path: str = f"{DOCLING_FOLDER}/{DOCLING_IN_REPO}") -> ModelManifest:
    base = _manifest({"model.bin": b"x"})
    entry = ManifestFile(
        path=path, size_bytes=len(DOCLING_DATA), sha256=hashlib.sha256(DOCLING_DATA).hexdigest()
    )
    source = DoclingSource(
        id=MODEL_ID,
        revision=REVISION,
        license="MIT",
        license_source="unit test",
        source_host="huggingface.co",
    )
    return ModelManifest(
        model=base.model, files=base.files, docling=(entry,), docling_sources=(source,)
    )


def test_docling_entries_download_from_their_repository_into_docling_dest(
    server: _Server, tmp_path: Path
) -> None:
    server.served[DOCLING_IN_REPO] = DOCLING_DATA
    server.served["model.bin"] = b"x"
    dest = tmp_path / "bge"
    docling_dest = tmp_path / "docling"
    results = fetch_model(
        _docling_manifest(),
        dest,
        docling_dest=docling_dest,
        origin=server.base_url,
        allow_loopback_http=True,
    )
    statuses = {r.path: r.status for r in results}
    assert statuses[f"{DOCLING_FOLDER}/{DOCLING_IN_REPO}"] == "downloaded"
    assert (docling_dest / DOCLING_FOLDER / DOCLING_IN_REPO).read_bytes() == DOCLING_DATA
    assert not list(docling_dest.rglob("*.part"))
    assert f"{RESOLVE_PREFIX}{DOCLING_IN_REPO}" in server.requests


def test_docling_entries_require_a_docling_destination(server: _Server, tmp_path: Path) -> None:
    with pytest.raises(FetchError, match="docling_dest is required"):
        fetch_model(
            _docling_manifest(),
            tmp_path / "bge",
            origin=server.base_url,
            allow_loopback_http=True,
        )


def test_off_pattern_docling_urls_are_refused() -> None:
    manifest = _docling_manifest()
    entry = manifest.docling[0]
    origin = "https://huggingface.co"
    good = f"{origin}/{MODEL_ID}/resolve/{REVISION}/{DOCLING_IN_REPO}"
    check_docling_download_url(manifest, entry, good, origin)
    for url in (
        f"{origin}/{MODEL_ID}/resolve/main/{DOCLING_IN_REPO}",
        f"{origin}/{MODEL_ID}/resolve/{REVISION}/{DOCLING_FOLDER}/{DOCLING_IN_REPO}",
        f"{origin}/other/resolve/{REVISION}/{DOCLING_IN_REPO}",
    ):
        with pytest.raises(FetchError, match="off-pattern"):
            check_docling_download_url(manifest, entry, url, origin)
