"""Document parser port (plan section 6; design 7.1-7.2)."""

from pathlib import Path
from typing import Protocol

from dkms.domain.indexing import ParsedDocument


class DocumentParser(Protocol):
    def parse(
        self,
        input_file: Path,
        mime_type: str,
        *,
        language_hint: str,
        timeout_seconds: int,
    ) -> ParsedDocument: ...
