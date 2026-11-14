"""Stable test builders for contracts (MVP-005).

Identities and IDs are fixed so fixtures are reproducible across runs. Builders return
domain objects; tests that need API DTOs construct them directly from raw payloads.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

from dkms.domain.documents import CreateDocumentCommand, ExternalReference, ValidatedUpload
from dkms.domain.identity import IdentityContext, Role
from dkms.domain.indexing import ExtractedBlock, IndexedChunk, ParsedDocument
from dkms.domain.jobs import JobKind, JobLease
from dkms.domain.search import SearchCommand, SearchFilters

TENANT_A = "tenant-a"
TENANT_B = "tenant-b"
USER_ALICE = "user-alice"
USER_BOB = "user-bob"
USER_ADMIN = "user-admin"

# Stable UUIDs. The version nibble is 4 so they look like server-generated UUID4 values.
COLLECTION_ID_1 = UUID("c0000000-0000-4000-8000-000000000001")
COLLECTION_ID_2 = UUID("c0000000-0000-4000-8000-000000000002")
DOCUMENT_ID_1 = UUID("d0000000-0000-4000-8000-000000000001")
DOCUMENT_ID_2 = UUID("d0000000-0000-4000-8000-000000000002")
VERSION_ID_1 = UUID("e0000000-0000-4000-8000-000000000001")
VERSION_ID_2 = UUID("e0000000-0000-4000-8000-000000000002")
JOB_ID_1 = UUID("f0000000-0000-4000-8000-000000000001")
GENERATION_ID_1 = UUID("a0000000-0000-4000-8000-000000000001")
EXTRACTION_ID_1 = UUID("b0000000-0000-4000-8000-000000000001")
CHUNK_ID_1 = UUID("10000000-0000-4000-8000-000000000001")
PROFILE_ID_1 = UUID("20000000-0000-4000-8000-000000000001")

SHA256_EXAMPLE = "a" * 64
FINGERPRINT_EXAMPLE = "b" * 64
REQUEST_ID = "req-test-0001"

FIXED_NOW = datetime(2026, 11, 5, 12, 0, 0, tzinfo=UTC)


def make_identity(
    tenant_id: str = TENANT_A,
    user_id: str = USER_ALICE,
    roles: frozenset[str] = frozenset(),
    request_id: str = REQUEST_ID,
) -> IdentityContext:
    return IdentityContext(tenant_id=tenant_id, user_id=user_id, roles=roles, request_id=request_id)


def tenant_a_alice() -> IdentityContext:
    return make_identity(TENANT_A, USER_ALICE)


def tenant_a_bob() -> IdentityContext:
    return make_identity(TENANT_A, USER_BOB)


def tenant_b_alice() -> IdentityContext:
    return make_identity(TENANT_B, USER_ALICE)


def tenant_a_admin() -> IdentityContext:
    return make_identity(TENANT_A, USER_ADMIN, frozenset({Role.DKMS_ADMIN.value}))


def tenant_b_admin() -> IdentityContext:
    return make_identity(TENANT_B, USER_ADMIN, frozenset({Role.DKMS_ADMIN.value}))


def make_external_reference(
    ref_type: str = "PROCESS_DEFINITION",
    ref_id: str = "BUILDING_PERMIT",
    relation_kind: str = "RELATED",
) -> ExternalReference:
    return ExternalReference(ref_type=ref_type, ref_id=ref_id, relation_kind=relation_kind)


def make_create_document_command(**overrides: object) -> CreateDocumentCommand:
    """A valid Spanish PRIVATE document command; override any field by keyword."""
    values: dict[str, object] = {
        "title": "Building permit procedure",
        "description": "Staff guidance",
        "doc_type": "PROCESS_GUIDE",
        "language": "es",
        "visibility": "PRIVATE",
        "metadata": {"department": "Planning"},
        "references": (make_external_reference(),),
        "collection_ids": (COLLECTION_ID_1,),
        "source_client": "geopermit",
    }
    values.update(overrides)
    return CreateDocumentCommand(**values)


def make_validated_upload(tmp_path: Path, *, name: str = "guide.txt") -> ValidatedUpload:
    """Build an upload value object for a small in-memory payload written under ``tmp_path``.

    The file is written with server-style naming; the display name is kept only as metadata.
    """
    payload = b"Solicitud de permiso de construccion.\n"
    local = tmp_path / "upload.bin"
    local.write_bytes(payload)
    return ValidatedUpload(
        local_path=local,
        original_filename=name,
        mime_type="text/plain",
        size_bytes=len(payload),
        sha256=hashlib.sha256(payload).hexdigest(),
    )


def make_parsed_document(text: str = "Requisitos para permiso.") -> ParsedDocument:
    block = ExtractedBlock(
        text=text,
        section_path=("Requisitos",),
        page_start=None,
        page_end=None,
        source_locator={"start": 0, "end": len(text)},
    )
    return ParsedDocument(
        blocks=(block,),
        canonical_text=text,
        page_count=None,
        language="es",
        parser_id="text_only",
        parser_version="1",
        options_hash=FINGERPRINT_EXAMPLE,
        warnings=(),
    )


def make_indexed_chunk(
    content: str = "Requisitos para permiso.",
    *,
    ordinal: int = 0,
    chunk_id: UUID = CHUNK_ID_1,
) -> IndexedChunk:
    return IndexedChunk(
        id=chunk_id,
        ordinal=ordinal,
        content=content,
        content_hash=hashlib.sha256(content.encode("utf-8")).hexdigest(),
        section_path=("Requisitos",),
        page_start=None,
        page_end=None,
        char_start=0,
        char_end=len(content),
        token_count=5,
        source_locator={"start": 0, "end": len(content)},
    )


def make_job_lease(
    *,
    kind: JobKind = JobKind.INDEX_VERSION,
    tenant_id: str = TENANT_A,
    attempt: int = 1,
    claim_generation: int = 1,
    lease_seconds: int = 120,
) -> JobLease:
    return JobLease(
        job_id=JOB_ID_1,
        kind=kind,
        tenant_id=tenant_id,
        document_id=DOCUMENT_ID_1,
        version_id=VERSION_ID_1,
        worker_id="worker-1",
        claim_generation=claim_generation,
        lease_until=FIXED_NOW + timedelta(seconds=lease_seconds),
        pipeline_fingerprint=FINGERPRINT_EXAMPLE,
        attempt=attempt,
    )


def make_search_command(
    query: str = "requisitos para construir cerca de un humedal",
    *,
    mode: str = "hybrid",
    collection_ids: tuple[UUID, ...] | None = None,
    version_scope: str = "published",
    version_ids: tuple[UUID, ...] = (),
    limit: int = 10,
) -> SearchCommand:
    return SearchCommand(
        query=query,
        mode=mode,
        filters=SearchFilters(
            collection_ids=collection_ids,
            document_types=(),
            reference_type=None,
            reference_id=None,
            version_ids=version_ids,
        ),
        version_scope=version_scope,
        limit=limit,
    )
