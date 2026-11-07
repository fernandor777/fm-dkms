"""Pinned model artifact manifest and offline verification (MVP-020a).

`models/manifest.json` lists every model file the runtime may load, with its exact size and
SHA-256, for one model at one pinned commit revision. This module is standard library only and
performs no network I/O: `verify_model_dir` is safe to call from readiness checks and providers.

Layout on disk: `<models_dir>/<model id with "/" replaced by "--">/<revision>/<manifest path>`,
so the directory can be passed to a local loader as-is.

Docling artifacts (MVP-018a) come from one or more Hugging Face repositories, each pinned to its own
commit revision in `docling_sources`. Each `docling` entry's path starts with its repository folder
(`<id with "/" replaced by "--">/`) and continues with the path inside that repository. They live
under `<models_dir>/docling/`, the directory Docling is pointed at with an explicit artifacts path.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

SCHEMA_VERSION: Final = 1
SOURCE_HOST: Final = "huggingface.co"
HASH_CHUNK_BYTES: Final = 1024 * 1024

_MODEL_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
_REVISION_RE: Final = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_TOP_KEYS: Final = frozenset({"docling", "docling_sources", "files", "model", "schema_version"})
_MODEL_KEYS: Final = frozenset({"id", "license", "license_source", "revision", "source_host"})
_DOCLING_SOURCE_KEYS: Final = frozenset(
    {"id", "license", "license_source", "revision", "source_host"}
)
_FILE_KEYS: Final = frozenset({"path", "sha256", "size_bytes"})
DOCLING_DIR_NAME: Final = "docling"


class ManifestError(ValueError):
    """The manifest file is missing, unreadable or does not match the schema."""


class ProblemKind(StrEnum):
    MISSING = "missing"
    NOT_A_FILE = "not_a_file"
    SIZE_MISMATCH = "size_mismatch"
    SHA256_MISMATCH = "sha256_mismatch"


@dataclass(frozen=True)
class ManifestFile:
    path: str
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class ModelIdentity:
    id: str
    revision: str
    license: str
    license_source: str
    source_host: str


@dataclass(frozen=True)
class DoclingSource:
    """One Hugging Face repository that Docling artifacts are taken from, at a pinned revision."""

    id: str
    revision: str
    license: str
    license_source: str
    source_host: str

    @property
    def folder(self) -> str:
        return model_dir_name(self.id)


@dataclass(frozen=True)
class ModelManifest:
    model: ModelIdentity
    files: tuple[ManifestFile, ...]
    # Docling artifacts (MVP-018a). Each path starts with a `docling_sources` folder.
    docling: tuple[ManifestFile, ...] = field(default=())
    docling_sources: tuple[DoclingSource, ...] = field(default=())


@dataclass(frozen=True)
class FileProblem:
    path: str
    kind: ProblemKind
    detail: str


@dataclass(frozen=True)
class VerificationResult:
    ok: bool
    files_checked: int
    problems: tuple[FileProblem, ...]


def model_dir_name(model_id: str) -> str:
    """Directory name for a model id: `BAAI/bge-m3` -> `BAAI--bge-m3`."""
    return model_id.replace("/", "--")


def default_model_dir(models_dir: Path, manifest: ModelManifest) -> Path:
    """Where a manifest's artifacts live under the configured models directory."""
    return models_dir / model_dir_name(manifest.model.id) / manifest.model.revision


def default_docling_dir(models_dir: Path) -> Path:
    """Root of the Docling artifacts tree (`<models_dir>/docling`)."""
    return models_dir / DOCLING_DIR_NAME


def pinned_download_url(manifest: ModelManifest, path: str, origin: str) -> str:
    """The only URL form that may be fetched: `<origin>/<id>/resolve/<revision>/<path>`."""
    return f"{origin}/{manifest.model.id}/resolve/{manifest.model.revision}/{path}"


def docling_source_for(manifest: ModelManifest, entry: ManifestFile) -> DoclingSource:
    """The repository a docling entry belongs to (its first path segment is the folder)."""
    folder = entry.path.split("/", 1)[0]
    for source in manifest.docling_sources:
        if source.folder == folder:
            return source
    raise ManifestError("docling entry has no declared source")


def docling_repo_path(manifest: ModelManifest, entry: ManifestFile) -> str:
    """The path of a docling entry inside its Hugging Face repository."""
    return entry.path.split("/", 1)[1]


def pinned_docling_download_url(manifest: ModelManifest, entry: ManifestFile, origin: str) -> str:
    """`<origin>/<repo id>/resolve/<repo revision>/<path in repo>` for a docling entry."""
    source = docling_source_for(manifest, entry)
    return f"{origin}/{source.id}/resolve/{source.revision}/{docling_repo_path(manifest, entry)}"


def load_manifest(path: Path) -> ModelManifest:
    """Read and validate a manifest file. Raises ManifestError (never a partial result)."""
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {type(exc).__name__}") from exc
    return parse_manifest(raw)


def parse_manifest(text: str) -> ModelManifest:
    try:
        data: Any = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"manifest is not valid JSON: {exc.msg}") from exc
    return manifest_from_dict(data)


def manifest_from_dict(data: Any) -> ModelManifest:
    obj = _expect_object(data, "manifest")
    _expect_keys(obj, _TOP_KEYS, "manifest")
    version = obj["schema_version"]
    if type(version) is not int or version != SCHEMA_VERSION:
        raise ManifestError(f"manifest schema_version must be {SCHEMA_VERSION}")

    model_obj = _expect_object(obj["model"], "model")
    _expect_keys(model_obj, _MODEL_KEYS, "model")
    model = ModelIdentity(
        id=_expect_str(model_obj["id"], "model.id", _MODEL_ID_RE),
        revision=_expect_str(model_obj["revision"], "model.revision", _REVISION_RE),
        license=_expect_nonempty(model_obj["license"], "model.license"),
        license_source=_expect_nonempty(model_obj["license_source"], "model.license_source"),
        source_host=_expect_nonempty(model_obj["source_host"], "model.source_host"),
    )
    if model.source_host != SOURCE_HOST:
        raise ManifestError(f"model.source_host must be {SOURCE_HOST!r}")

    files = _parse_files(obj["files"], "files")
    if not files:
        raise ManifestError("files must not be empty")
    sources = _parse_docling_sources(obj["docling_sources"])
    docling = _parse_files(obj["docling"], "docling")
    folders = {source.folder for source in sources}
    for entry in docling:
        if "/" not in entry.path or entry.path.split("/", 1)[0] not in folders:
            raise ManifestError("docling entries must sit under a docling_sources folder")
    if docling and not sources:
        raise ManifestError("docling entries require docling_sources")
    return ModelManifest(model=model, files=files, docling=docling, docling_sources=sources)


def dump_manifest(manifest: ModelManifest) -> str:
    """Canonical text: sorted keys, two-space indent, trailing newline. Deterministic."""
    doc = {
        "docling": [_file_dict(f) for f in manifest.docling],
        "docling_sources": [_source_dict(s) for s in manifest.docling_sources],
        "files": [_file_dict(f) for f in manifest.files],
        "model": {
            "id": manifest.model.id,
            "license": manifest.model.license,
            "license_source": manifest.model.license_source,
            "revision": manifest.model.revision,
            "source_host": manifest.model.source_host,
        },
        "schema_version": SCHEMA_VERSION,
    }
    return json.dumps(doc, sort_keys=True, indent=2, ensure_ascii=False) + "\n"


def find_manifest_file(manifest: ModelManifest, path: str) -> ManifestFile:
    """The `files` entry with exactly this relative path. Raises ManifestError when absent."""
    for entry in manifest.files:
        if entry.path == path:
            return entry
    raise ManifestError(f"manifest lists no required file {path!r}")


def sha256_file(path: Path) -> str:
    """Streaming SHA-256 of a file, lowercase hex."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def check_file(dest: Path, expected: ManifestFile) -> FileProblem | None:
    """Check one manifest file under `dest`: presence, size, then SHA-256 (size first, cheaply)."""
    target = dest / expected.path
    if not target.exists() and not target.is_symlink():
        return FileProblem(expected.path, ProblemKind.MISSING, "file not present")
    if not target.is_file():
        return FileProblem(expected.path, ProblemKind.NOT_A_FILE, "path is not a regular file")
    actual_size = target.stat().st_size
    if actual_size != expected.size_bytes:
        return FileProblem(
            expected.path,
            ProblemKind.SIZE_MISMATCH,
            f"expected {expected.size_bytes} bytes, found {actual_size}",
        )
    if sha256_file(target) != expected.sha256:
        return FileProblem(expected.path, ProblemKind.SHA256_MISMATCH, "sha256 differs")
    return None


def verify_model_dir(
    manifest: ModelManifest, dest: Path, *, docling_dest: Path | None = None
) -> VerificationResult:
    """Verify every manifest file under `dest` and, when `docling_dest` is given, every docling
    entry under it. Never downloads; unlisted files are ignored."""
    problems: list[FileProblem] = []
    for expected in manifest.files:
        problem = check_file(dest, expected)
        if problem is not None:
            problems.append(problem)
    checked = len(manifest.files)
    if docling_dest is not None:
        docling_result = verify_docling_dir(manifest, docling_dest)
        problems.extend(docling_result.problems)
        checked += docling_result.files_checked
    return VerificationResult(
        ok=not problems,
        files_checked=checked,
        problems=tuple(problems),
    )


def verify_docling_dir(manifest: ModelManifest, docling_dest: Path) -> VerificationResult:
    """Verify only the Docling entries under `docling_dest`. Never downloads."""
    problems: list[FileProblem] = []
    for expected in manifest.docling:
        problem = check_file(docling_dest, expected)
        if problem is not None:
            problems.append(problem)
    return VerificationResult(
        ok=not problems,
        files_checked=len(manifest.docling),
        problems=tuple(problems),
    )


class ModelArtifactError(RuntimeError):
    """Pinned model files are missing or do not match the manifest; nothing may be loaded."""

    def __init__(self, message: str, problems: tuple[FileProblem, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems


def require_verified(
    manifest: ModelManifest, dest: Path, *, docling_dest: Path | None = None
) -> None:
    """Raise ModelArtifactError unless every manifest file under `dest` verifies. Never downloads.

    Messages name manifest-relative paths and problem kinds only, never absolute paths or bytes.
    """
    result = verify_model_dir(manifest, dest, docling_dest=docling_dest)
    _raise_unless_ok(result)


def require_docling_verified(manifest: ModelManifest, docling_dest: Path) -> None:
    """Raise ModelArtifactError unless every docling entry verifies. Never downloads."""
    _raise_unless_ok(verify_docling_dir(manifest, docling_dest))


def _raise_unless_ok(result: VerificationResult) -> None:
    if result.ok:
        return
    summary = "; ".join(f"{p.path} ({p.kind.value})" for p in result.problems)
    raise ModelArtifactError(
        f"model artifacts failed verification ({len(result.problems)} of "
        f"{result.files_checked} files): {summary}",
        result.problems,
    )


def _file_dict(entry: ManifestFile) -> dict[str, Any]:
    return {"path": entry.path, "sha256": entry.sha256, "size_bytes": entry.size_bytes}


def _source_dict(source: DoclingSource) -> dict[str, Any]:
    return {
        "id": source.id,
        "license": source.license,
        "license_source": source.license_source,
        "revision": source.revision,
        "source_host": source.source_host,
    }


def _parse_docling_sources(value: Any) -> tuple[DoclingSource, ...]:
    if not isinstance(value, list):
        raise ManifestError("docling_sources must be a list")
    sources: list[DoclingSource] = []
    for index, item in enumerate(value):
        label = f"docling_sources[{index}]"
        obj = _expect_object(item, label)
        _expect_keys(obj, _DOCLING_SOURCE_KEYS, label)
        source = DoclingSource(
            id=_expect_str(obj["id"], f"{label}.id", _MODEL_ID_RE),
            revision=_expect_str(obj["revision"], f"{label}.revision", _REVISION_RE),
            license=_expect_nonempty(obj["license"], f"{label}.license"),
            license_source=_expect_nonempty(obj["license_source"], f"{label}.license_source"),
            source_host=_expect_nonempty(obj["source_host"], f"{label}.source_host"),
        )
        if source.source_host != SOURCE_HOST:
            raise ManifestError(f"{label}.source_host must be {SOURCE_HOST!r}")
        sources.append(source)
    ids = [source.id for source in sources]
    if len(set(ids)) != len(ids):
        raise ManifestError("docling_sources contains duplicate ids")
    if ids != sorted(ids):
        raise ManifestError("docling_sources must be sorted by id")
    folders = [source.folder for source in sources]
    if len(set(folders)) != len(folders):
        raise ManifestError("docling_sources folders collide")
    return tuple(sources)


def _parse_files(value: Any, field_name: str) -> tuple[ManifestFile, ...]:
    if not isinstance(value, list):
        raise ManifestError(f"{field_name} must be a list")
    entries: list[ManifestFile] = []
    for index, item in enumerate(value):
        label = f"{field_name}[{index}]"
        obj = _expect_object(item, label)
        _expect_keys(obj, _FILE_KEYS, label)
        size = obj["size_bytes"]
        if type(size) is not int or size <= 0:
            raise ManifestError(f"{label}.size_bytes must be a positive integer")
        entries.append(
            ManifestFile(
                path=_expect_safe_path(obj["path"], f"{label}.path"),
                size_bytes=size,
                sha256=_expect_str(obj["sha256"], f"{label}.sha256", _SHA256_RE),
            )
        )
    paths = [entry.path for entry in entries]
    if len(set(paths)) != len(paths):
        raise ManifestError(f"{field_name} contains duplicate paths")
    if paths != sorted(paths):
        raise ManifestError(f"{field_name} must be sorted by path")
    return tuple(entries)


def _expect_safe_path(value: Any, label: str) -> str:
    text = _expect_nonempty(value, label)
    parts = text.split("/")
    unsafe = (
        text.startswith("/")
        or "\\" in text
        or any(part in ("", ".", "..") for part in parts)
        or ":" in parts[0]
    )
    if unsafe:
        raise ManifestError(f"{label} must be a relative POSIX path without '..' segments")
    return text


def _expect_object(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise ManifestError(f"{label} must be an object")
    return value


def _expect_keys(obj: Mapping[str, Any], expected: frozenset[str], label: str) -> None:
    keys = set(obj)
    if keys != expected:
        missing = sorted(expected - keys)
        unknown = sorted(keys - expected)
        raise ManifestError(f"{label} keys mismatch (missing={missing}, unknown={unknown})")


def _expect_str(value: Any, label: str, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ManifestError(f"{label} has an invalid format")
    return value


def _expect_nonempty(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestError(f"{label} must be a non-empty string")
    return value
