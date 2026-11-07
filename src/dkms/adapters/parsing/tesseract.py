"""Tesseract CLI OCR settings, pins and pure checks (MVP-018b). Imports no Docling code.

The OCR engine is the system Tesseract binary installed in the worker image by the `ocr` stage
(Dockerfile: tesseract-ocr 5.3.0-2, tesseract-ocr-eng 1:4.1.0-2, tesseract-ocr-spa 1:4.1.0-2,
tesseract-ocr-osd 1:4.1.0-2). Docling runs it as a subprocess; nothing is downloaded.

Why the traineddata hashes live here and not in ``models/manifest.json``: the manifest schema
describes Hugging Face model files with a repository revision and license. The Tesseract data
comes from a pinned Debian snapshot (Dockerfile ``DEBIAN_SNAPSHOT`` plus exact package versions).
Adding a second source kind to the manifest would change its schema for one engine, so the pins
are constants reviewed with the Dockerfile instead (ADR 009 addendum). Each parse re-checks the
installed files against these constants and fails closed on any difference.
"""

from __future__ import annotations

import hashlib
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Final

from dkms.adapters.parsing.text import ParseError, ParseErrorCode
from dkms.domain import JsonValue
from dkms.model_artifacts.manifest import ModelArtifactError

__all__ = [
    "OCR_ENGINE",
    "OCR_LANGUAGES",
    "OCR_SCALE",
    "SYSTEM_TESSDATA_DIR",
    "TESSERACT_BINARY",
    "TESSERACT_VERSION_LINE",
    "TRAINEDDATA_SHA256",
    "ocr_options_payload",
    "probe_tesseract",
    "verify_traineddata",
]

OCR_ENGINE: Final = "tesseract-cli"
# OCR always runs with these languages in this order (Tesseract treats the order as preference).
# The document's language hint does not change OCR; it only sets the `language` field.
OCR_LANGUAGES: Final[tuple[str, ...]] = ("eng", "spa")
# Auxiliary data that Docling needs for its orientation probe on every OCR region. It is not
# hashed (not part of the pinned OCR language set) but must be installed.
REQUIRED_AUXILIARY_TRAINEDDATA: Final[tuple[str, ...]] = ("osd",)
# Docling's default rendering scale (216 DPI), pinned explicitly so a Docling default change
# cannot alter OCR output silently.
OCR_SCALE: Final = 3.0
TESSERACT_BINARY: Final = "tesseract"
# First line of `tesseract --version` in the worker image (Tesseract 5.3.0).
TESSERACT_VERSION_LINE: Final = "tesseract 5.3.0"
SYSTEM_TESSDATA_DIR: Final = Path("/usr/share/tesseract-ocr/5/tessdata")
# SHA-256 of the traineddata files shipped by tesseract-ocr-eng 1:4.1.0-2 and
# tesseract-ocr-spa 1:4.1.0-2 in the image (computed inside dkms/test-ml:dev and dkms/worker:dev).
TRAINEDDATA_SHA256: Final[Mapping[str, str]] = {
    "eng": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "spa": "6f2e04d02774a18f01bed44b1111f2cd7f3ba7ac9dc4373cd3f898a40ea6b464",
}
_PROBE_TIMEOUT_SECONDS: Final = 10
_READ_CHUNK_BYTES: Final = 1024 * 1024


def ocr_options_payload(
    *,
    languages: tuple[str, ...] | None = None,
    version_line: str | None = None,
    traineddata_sha256: Mapping[str, str] | None = None,
    scale: float | None = None,
) -> dict[str, JsonValue]:
    """The OCR part of the adapter's options payload (canonical JSON values only). Pure.

    Built from the pins, not from files read at construction, so the pipeline fingerprint is
    stable and computable without touching the disk. The pins are read at call time (not bound as
    defaults at import), so a changed pin is always reflected. A parse verifies the installed
    files match these pins before any OCR, so a successful parse matches the recorded fingerprint.
    """
    languages = OCR_LANGUAGES if languages is None else languages
    version_line = TESSERACT_VERSION_LINE if version_line is None else version_line
    traineddata_sha256 = TRAINEDDATA_SHA256 if traineddata_sha256 is None else traineddata_sha256
    scale = OCR_SCALE if scale is None else scale
    return {
        "engine": OCR_ENGINE,
        "languages": list(languages),
        "mode": "default",
        "force_full_page_ocr": False,
        "replace_broken_text_layer": False,
        "scale": scale,
        "psm": None,
        "tesseract_version": version_line,
        "traineddata_sha256": {name: traineddata_sha256[name] for name in sorted(languages)},
    }


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_READ_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def verify_traineddata(
    tessdata_dir: Path,
    *,
    expected_sha256: Mapping[str, str] = TRAINEDDATA_SHA256,
) -> None:
    """Check the installed traineddata against the pins. Never downloads and never repairs.

    A missing file is ``OCR_UNAVAILABLE`` (not retryable: the image is misconfigured). A file whose
    hash differs from the pin raises ``ModelArtifactError`` (the same fail-closed class as the
    Docling artifacts). Messages name language codes only, never paths.
    """
    for name in OCR_LANGUAGES:
        path = tessdata_dir / f"{name}.traineddata"
        if not path.is_file():
            raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=False)
        if _sha256_file(path) != expected_sha256[name]:
            raise ModelArtifactError(
                f"installed Tesseract data for '{name}' does not match the pin"
            )
    for name in REQUIRED_AUXILIARY_TRAINEDDATA:
        if not (tessdata_dir / f"{name}.traineddata").is_file():
            raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=False)


def probe_tesseract(
    command: str = TESSERACT_BINARY,
    *,
    expected_version_line: str = TESSERACT_VERSION_LINE,
) -> None:
    """Run ``<command> --version`` (no shell) and compare its first line with the pin.

    Missing binary: ``OCR_UNAVAILABLE`` not retryable. A non-zero exit or timeout:
    ``OCR_UNAVAILABLE`` retryable (possibly transient). A different version:
    ``ModelArtifactError``. Output is read privately and never included in a raised message.
    """
    try:
        completed = subprocess.run(
            [command, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=_PROBE_TIMEOUT_SECONDS,
            check=False,
            shell=False,
        )
    except FileNotFoundError:
        raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=False) from None
    except subprocess.TimeoutExpired:
        raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=True) from None
    except OSError:
        raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=False) from None
    if completed.returncode != 0:
        raise ParseError(ParseErrorCode.OCR_UNAVAILABLE, retryable=True)
    output = completed.stdout.decode("utf-8", "replace") or completed.stderr.decode(
        "utf-8", "replace"
    )
    first_line = output.strip().split("\n")[0].strip()
    if first_line != expected_version_line:
        raise ModelArtifactError("the installed Tesseract version does not match the pin")
