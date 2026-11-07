"""Isolated parsing child: ``python -m dkms.worker.parse_child`` (MVP-018c).

The parent (:mod:`dkms.worker.subprocess_parser`) starts this module in its own process group with
a scrubbed environment and a private working directory. The child:

1. applies the resource limits from argv before anything else is imported or read;
2. parses one input file with the text parser (text/plain, text/markdown) or the Docling parser
   (application/pdf, DOCX);
3. writes exactly one result file into ``--out-dir``, never to stdout:
   - success: ``artifact.json`` (MVP-017 canonical artifact, exit 0);
   - typed failure: ``error.json`` = ``{"code": <ParseErrorCode>, "retryable": bool}`` (exit 3).

Any other exit (an uncaught exception, or a signal) is a crash that the parent reports as
``PARSE_CHILD_FAILED`` or ``PARSE_RESOURCE_LIMIT``. The child reads no settings and no secrets; the
model locations come only from ``DKMS_MODELS_DIR`` and ``DKMS_EMBEDDING_MANIFEST_PATH``.

The text path imports nothing from Docling or torch: Docling loads only in the PDF/DOCX branch.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import resource
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Final
from uuid import UUID

from dkms.adapters.parsing.artifact import serialize_artifact
from dkms.adapters.parsing.text import (
    MIME_TEXT_MARKDOWN,
    MIME_TEXT_PLAIN,
    ParseError,
    ParseErrorCode,
    TextDocumentParser,
    is_allocation_failure,
)
from dkms.domain.indexing import ParsedDocument
from dkms.model_artifacts.manifest import (
    ManifestError,
    ModelArtifactError,
    default_docling_dir,
    load_manifest,
)

if TYPE_CHECKING:
    from dkms.adapters.parsing.docling import DoclingDocumentParser

__all__ = [
    "ARTIFACT_FILE",
    "ERROR_FILE",
    "EXIT_CRASH",
    "EXIT_OK",
    "EXIT_TYPED_FAILURE",
    "PLACEHOLDER_UUID",
    "main",
]

ARTIFACT_FILE: Final = "artifact.json"
ERROR_FILE: Final = "error.json"
EXIT_OK: Final = 0
EXIT_CRASH: Final = 1
EXIT_TYPED_FAILURE: Final = 3
PR_SET_PDEATHSIG: Final = 1
# The child does not know the version, generation or extraction IDs. It writes these placeholders
# and the parent ignores them (it returns a ParsedDocument only). See contracts.md (MVP-018c).
PLACEHOLDER_UUID: Final = UUID(int=0)
_HASH_CHUNK_BYTES: Final = 1024 * 1024
_DOCLING_MIMES: Final = frozenset(
    {
        "application/pdf",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    }
)
_TEXT_MIMES: Final = frozenset({MIME_TEXT_PLAIN, MIME_TEXT_MARKDOWN})
MODEL_ENV_MODELS_DIR: Final = "DKMS_MODELS_DIR"
MODEL_ENV_MANIFEST: Final = "DKMS_EMBEDDING_MANIFEST_PATH"


def _die_with_parent() -> None:
    """Ask the kernel to SIGKILL this child when the parent dies (Linux PR_SET_PDEATHSIG).

    The signal is tied to the parent *thread* that called ``Popen``, not to the parent process: the
    parse handler thread lives for the whole parse, so this covers an abrupt worker death (SIGKILL,
    OOM) during a parse. Grandchildren (for example Tesseract) are not covered; the parent's
    process-group kill handles them on every normal path. Any failure (non-Linux, no ``prctl``,
    a ctypes error) is ignored: the child then runs as before.
    """
    if not sys.platform.startswith("linux"):
        return
    try:
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl(PR_SET_PDEATHSIG, signal.SIGKILL, 0, 0, 0)
    except (OSError, AttributeError, ValueError, TypeError):
        return


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m dkms.worker.parse_child")
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--mime", required=True)
    parser.add_argument("--language", default="und")
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--timeout-seconds", type=int, required=True)
    parser.add_argument("--max-chars", type=int, required=True)
    parser.add_argument("--max-pdf-pages", type=int, required=True)
    parser.add_argument("--max-docx-bytes", type=int, required=True)
    parser.add_argument("--max-docx-entries", type=int, required=True)
    parser.add_argument("--max-ratio", type=int, required=True)
    parser.add_argument("--cpu-seconds", type=int, required=True)
    parser.add_argument("--memory-bytes", type=int, required=True)
    parser.add_argument("--nofile", type=int, required=True)
    parser.add_argument("--fsize-bytes", type=int, required=True)
    # Optional for compatibility: when given, the child exits at once if it is no longer a child of
    # this process (the parent died before PR_SET_PDEATHSIG was armed).
    parser.add_argument("--parent-pid", type=int, default=None)
    return parser


def _lower_limit(which: int, value: int) -> None:
    """Set soft and hard limits to ``value``, clamped to the current hard limit."""
    _soft, hard = resource.getrlimit(which)
    if hard != resource.RLIM_INFINITY:
        value = min(value, hard)
    resource.setrlimit(which, (value, value))


def apply_resource_limits(args: argparse.Namespace) -> None:
    """Core dumps off, CPU seconds, address space, open files and output file size.

    Called first in :func:`main`. ``RLIMIT_AS`` is the memory cap: it was measured against the
    pinned Docling/torch stack (see contracts.md, MVP-018c) and the native PDF and DOCX parses fit
    under the default 6 GiB. Exceeding it surfaces as MemoryError, which is mapped to
    ``PARSE_RESOURCE_LIMIT``.
    """
    _lower_limit(resource.RLIMIT_CORE, 0)
    _lower_limit(resource.RLIMIT_CPU, args.cpu_seconds)
    _lower_limit(resource.RLIMIT_AS, args.memory_bytes)
    _lower_limit(resource.RLIMIT_NOFILE, args.nofile)
    _lower_limit(resource.RLIMIT_FSIZE, args.fsize_bytes)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _docling_parser(args: argparse.Namespace) -> DoclingDocumentParser:
    # Imported here so the text path never loads Docling or torch.
    from dkms.adapters.parsing.docling import DoclingDocumentParser

    models_dir = os.environ.get(MODEL_ENV_MODELS_DIR)
    manifest_path = os.environ.get(MODEL_ENV_MANIFEST)
    if not models_dir or not manifest_path:
        raise ModelArtifactError("model locations are not configured")
    manifest = load_manifest(Path(manifest_path))
    return DoclingDocumentParser(
        manifest=manifest,
        artifacts_dir=default_docling_dir(Path(models_dir)),
        max_pdf_pages=args.max_pdf_pages,
        max_extracted_chars=args.max_chars,
        max_docx_uncompressed_bytes=args.max_docx_bytes,
        max_docx_entries=args.max_docx_entries,
        max_compression_ratio=args.max_ratio,
    )


def _parse(args: argparse.Namespace) -> tuple[ParsedDocument, str]:
    """Parse the input and return the document with the SHA-256 of the bytes that were read."""
    if args.mime in _TEXT_MIMES:
        parser = TextDocumentParser(max_chars=args.max_chars)
        source_sha = _sha256_file(args.input)
        document = parser.parse(
            args.input,
            args.mime,
            language_hint=args.language,
            timeout_seconds=args.timeout_seconds,
        )
        return document, source_sha
    if args.mime in _DOCLING_MIMES:
        docling = _docling_parser(args)
        source_sha = _sha256_file(args.input)
        document = docling.parse(
            args.input,
            args.mime,
            language_hint=args.language,
            timeout_seconds=args.timeout_seconds,
        )
        return document, source_sha
    raise ParseError(ParseErrorCode.UNSUPPORTED_MIME_TYPE)


def _write_new(path: Path, data: bytes) -> None:
    with path.open("xb") as handle:
        handle.write(data)


def _write_error(out_dir: Path, code: ParseErrorCode, *, retryable: bool) -> None:
    payload = json.dumps({"code": code.value, "retryable": retryable}, sort_keys=True)
    _write_new(out_dir / ERROR_FILE, payload.encode("utf-8"))


def run(args: argparse.Namespace) -> int:
    """Parse and write the result file. Returns the exit code (see the module docstring)."""
    try:
        document, source_sha = _parse(args)
        data = serialize_artifact(
            document,
            version_id=PLACEHOLDER_UUID,
            source_sha256=source_sha,
            generation_id=PLACEHOLDER_UUID,
            extraction_id=PLACEHOLDER_UUID,
        )
        _write_new(args.out_dir / ARTIFACT_FILE, data)
        return EXIT_OK
    except ParseError as exc:
        _write_error(args.out_dir, exc.code, retryable=exc.retryable)
        return EXIT_TYPED_FAILURE
    except (ManifestError, ModelArtifactError):
        _write_error(args.out_dir, ParseErrorCode.MODEL_ARTIFACT_UNAVAILABLE, retryable=True)
        return EXIT_TYPED_FAILURE
    except MemoryError:
        _write_error(args.out_dir, ParseErrorCode.PARSE_RESOURCE_LIMIT, retryable=False)
        return EXIT_TYPED_FAILURE
    except Exception as exc:
        # Torch raises RuntimeError("... can't allocate memory") from its CPU allocator. Anything
        # else is a crash (exit 1), which the parent reports as PARSE_CHILD_FAILED.
        if not is_allocation_failure(exc):
            raise
        _write_error(args.out_dir, ParseErrorCode.PARSE_RESOURCE_LIMIT, retryable=False)
        return EXIT_TYPED_FAILURE


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _die_with_parent()
    if args.parent_pid is not None and os.getppid() != args.parent_pid:
        # The parent died between Popen and the prctl call above, so the signal will never come.
        return EXIT_CRASH
    os.umask(0o077)
    try:
        apply_resource_limits(args)
    except (OSError, ValueError):
        return EXIT_CRASH
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
