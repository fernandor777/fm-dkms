"""Document parsers (MVP-017 text and Markdown; PDF/DOCX arrive in MVP-018)."""

from dkms.adapters.parsing.artifact import (
    ArtifactError,
    CanonicalArtifact,
    build_artifact,
    load_artifact,
    serialize_artifact,
)
from dkms.adapters.parsing.text import (
    ParseError,
    ParseErrorCode,
    TextDocumentParser,
    parse_text_bytes,
)

__all__ = [
    "ArtifactError",
    "CanonicalArtifact",
    "ParseError",
    "ParseErrorCode",
    "TextDocumentParser",
    "build_artifact",
    "load_artifact",
    "parse_text_bytes",
    "serialize_artifact",
]
