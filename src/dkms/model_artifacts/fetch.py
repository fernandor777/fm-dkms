"""Explicit model prefetch (MVP-020a): the only code path in DKMS that touches the network.

Invoked only by `make models-fetch` (`python -m dkms.cli models fetch`). The runtime never calls
this module. Rules:

- URLs are built only from the manifest as `<origin>/<model id>/resolve/<revision>/<path>` and
  refused if they differ. The default origin is `https://huggingface.co` (the manifest host).
- Redirects are followed only to `https` hosts in ALLOWED_REDIRECT_HOSTS (the Hugging Face
  download hosts observed in a real fetch of this revision: huggingface.co and us.aws.cdn.hf.co;
  add another host only after observing it). Any other host, a plain-http target or more than
  MAX_REDIRECTS hops is refused.
- Bytes stream to `<path>.part` in bounded chunks, never past the manifest size. The part file is
  renamed onto the final name only after size and SHA-256 match. Mismatches delete the part file.
- Files already present with the manifest size and SHA-256 are skipped, never rewritten.
- Docling entries (MVP-018a) use `<origin>/<repo id>/resolve/<repo revision>/<path in repo>` for
  their `docling_sources` repository, under the same rules, into `docling_dest`.
- No credentials are read or sent. Logs contain only file paths, sizes and status.
"""

from __future__ import annotations

import os
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from http.client import HTTPMessage
from pathlib import Path
from typing import IO, Final, Literal

from dkms.model_artifacts.manifest import (
    ManifestFile,
    ModelManifest,
    check_file,
    pinned_docling_download_url,
    pinned_download_url,
    sha256_file,
)

DEFAULT_ORIGIN: Final = "https://huggingface.co"
ALLOWED_REDIRECT_HOSTS: Final = frozenset(
    {
        "huggingface.co",
        "us.aws.cdn.hf.co",
    }
)
MAX_REDIRECTS: Final = 5
CHUNK_BYTES: Final = 1024 * 1024
TIMEOUT_SECONDS: Final = 60.0
PART_SUFFIX: Final = ".part"
_LOOPBACK_HOSTS: Final = frozenset({"127.0.0.1", "localhost"})

FileStatus = Literal["verified", "downloaded"]


class FetchError(RuntimeError):
    """A download, redirect, URL or verification failure. Messages never include credentials."""


@dataclass(frozen=True)
class FetchedFile:
    path: str
    status: FileStatus
    size_bytes: int


def check_download_url(
    manifest: ModelManifest, path: str, url: str, origin: str = DEFAULT_ORIGIN
) -> None:
    """Refuse any URL that is not the exact pinned-revision URL for this manifest path."""
    expected = pinned_download_url(manifest, path, origin)
    if url != expected:
        raise FetchError(f"refusing off-pattern download URL for {path}")


def check_docling_download_url(
    manifest: ModelManifest, entry: ManifestFile, url: str, origin: str
) -> None:
    """Refuse any docling URL that is not the exact pinned-revision URL for this entry."""
    if url != pinned_docling_download_url(manifest, entry, origin):
        raise FetchError(f"refusing off-pattern download URL for {entry.path}")


def check_origin(origin: str, manifest: ModelManifest, allow_loopback_http: bool) -> None:
    """Origin must be https on the manifest host. Loopback http is for tests only."""
    parsed = urllib.parse.urlsplit(origin)
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise FetchError("origin must be scheme://host[:port] without a path")
    if parsed.scheme == "https" and parsed.hostname == manifest.model.source_host:
        return
    if allow_loopback_http and parsed.scheme == "http" and parsed.hostname in _LOOPBACK_HOSTS:
        return
    raise FetchError(f"origin is not the manifest source host https://{manifest.model.source_host}")


def _redirect_target_allowed(target: str, origin: str, allow_loopback_http: bool) -> bool:
    parsed = urllib.parse.urlsplit(target)
    if parsed.scheme == "https" and parsed.hostname in ALLOWED_REDIRECT_HOSTS:
        return True
    origin_parsed = urllib.parse.urlsplit(origin)
    return (
        allow_loopback_http
        and parsed.scheme == origin_parsed.scheme
        and parsed.netloc == origin_parsed.netloc
    )


class _PinnedRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, origin: str, allow_loopback_http: bool) -> None:
        self._origin = origin
        self._allow_loopback_http = allow_loopback_http

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urljoin(req.full_url, newurl)
        if not _redirect_target_allowed(target, self._origin, self._allow_loopback_http):
            raise FetchError("refusing redirect to a host outside the allowed download hosts")
        return super().redirect_request(req, fp, code, msg, headers, target)


def build_opener(origin: str, allow_loopback_http: bool) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_PinnedRedirectHandler(origin, allow_loopback_http))


def fetch_model(
    manifest: ModelManifest,
    dest: Path,
    *,
    docling_dest: Path | None = None,
    origin: str = DEFAULT_ORIGIN,
    allow_loopback_http: bool = False,
    opener: urllib.request.OpenerDirector | None = None,
    timeout: float = TIMEOUT_SECONDS,
    on_status: Callable[[FetchedFile], None] | None = None,
) -> list[FetchedFile]:
    """Make every manifest file present and verified under `dest`, and every docling entry under
    `docling_dest` (required when the manifest lists docling entries).

    Stops at the first failure with FetchError; files finished before it stay verified.
    """
    if manifest.docling and docling_dest is None:
        raise FetchError("docling_dest is required when the manifest lists docling entries")
    check_origin(origin, manifest, allow_loopback_http)
    active_opener = opener or build_opener(origin, allow_loopback_http)
    results: list[FetchedFile] = []
    for entry in manifest.files:
        result = _fetch_one(entry, dest, origin, active_opener, timeout, _bge_url(manifest, origin))
        results.append(result)
        if on_status is not None:
            on_status(result)
    for entry in manifest.docling:
        if docling_dest is None:  # pragma: no cover - guarded above
            raise FetchError("docling_dest is required")
        result = _fetch_one(
            entry, docling_dest, origin, active_opener, timeout, _docling_url(manifest, origin)
        )
        results.append(result)
        if on_status is not None:
            on_status(result)
    return results


def _bge_url(manifest: ModelManifest, origin: str) -> Callable[[ManifestFile], str]:
    def url_for(entry: ManifestFile) -> str:
        url = pinned_download_url(manifest, entry.path, origin)
        check_download_url(manifest, entry.path, url, origin)
        return url

    return url_for


def _docling_url(manifest: ModelManifest, origin: str) -> Callable[[ManifestFile], str]:
    def url_for(entry: ManifestFile) -> str:
        url = pinned_docling_download_url(manifest, entry, origin)
        check_docling_download_url(manifest, entry, url, origin)
        return url

    return url_for


def _fetch_one(
    entry: ManifestFile,
    dest: Path,
    origin: str,
    opener: urllib.request.OpenerDirector,
    timeout: float,
    url_for: Callable[[ManifestFile], str],
) -> FetchedFile:
    if check_file(dest, entry) is None:
        return FetchedFile(entry.path, "verified", entry.size_bytes)

    url = url_for(entry)
    final = dest / entry.path
    part = dest / (entry.path + PART_SUFFIX)
    final.parent.mkdir(parents=True, exist_ok=True)
    try:
        _download_to(url, part, entry, opener, timeout)
        reason = _part_mismatch(part, entry)
        if reason is not None:
            raise FetchError(f"{entry.path}: {reason}")
        os.replace(part, final)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    return FetchedFile(entry.path, "downloaded", entry.size_bytes)


def _download_to(
    url: str,
    part: Path,
    entry: ManifestFile,
    opener: urllib.request.OpenerDirector,
    timeout: float,
) -> None:
    request = urllib.request.Request(url, headers={"User-Agent": "dkms-models-fetch/1"})
    try:
        with opener.open(request, timeout=timeout) as response, part.open("wb") as handle:
            written = 0
            while chunk := response.read(CHUNK_BYTES):
                written += len(chunk)
                if written > entry.size_bytes:
                    raise FetchError(f"{entry.path}: download exceeds manifest size")
                handle.write(chunk)
            handle.flush()
            os.fsync(handle.fileno())
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise FetchError(f"{entry.path}: HTTP {exc.code} from source host") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise FetchError(f"{entry.path}: network error ({type(exc).__name__})") from None


def _part_mismatch(part: Path, entry: ManifestFile) -> str | None:
    """Size, then SHA-256, of a downloaded part file. Returns a short reason or None."""
    actual_size = part.stat().st_size
    if actual_size != entry.size_bytes:
        return f"size mismatch (expected {entry.size_bytes}, got {actual_size}); download discarded"
    if sha256_file(part) != entry.sha256:
        return "sha256 mismatch; download discarded"
    return None
