"""Typed application settings (MVP-003).

All settings are read from environment variables prefixed with ``DKMS_`` (and
from a local ``.env`` file when present). Secrets use ``SecretStr`` so they are
masked in ``repr``/``model_dump``; use :meth:`Settings.redacted` for a safe
logging view. Importing this module or constructing ``Settings`` performs no
network, database, storage or model I/O.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from dkms.domain.currency import parse_tenant_timezone
from dkms.domain.identifiers import parse_identifier_kinds
from dkms.domain.visibility import TenantSharingPolicy, parse_sharing_roles

MiB = 1024 * 1024

EMBEDDING_MODEL_ID = "BAAI/bge-m3"
EMBEDDING_MODEL_REVISION = "5617a9f61b028005a4858fdac845db406aefb181"

REDACTED = "**********"
MIN_AUDIT_HASH_KEY_BYTES = 32


class Settings(BaseSettings):
    """Process configuration. Environment variables use the ``DKMS_`` prefix."""

    requires_audit_key: ClassVar[bool] = True

    model_config = SettingsConfigDict(
        env_prefix="DKMS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="forbid",
        frozen=True,
    )

    # Runtime mode -------------------------------------------------------
    environment: Literal["development", "test", "production"] = "development"
    debug: bool = False
    auth_mode: Literal["trusted_headers"] = "trusted_headers"

    # Persistence (sync SQLAlchemy 2.0 + psycopg 3) ---------------------
    database_url: SecretStr | None = None

    # S3-compatible original storage ------------------------------------
    s3_endpoint_url: str | None = None
    s3_bucket: str | None = None
    s3_region: str = "us-east-1"
    s3_access_key_id: SecretStr | None = None
    s3_secret_access_key: SecretStr | None = None

    # Upload and parsing limits (plan section 7.2 starter pilot policy) -
    max_upload_bytes: int = Field(default=25 * MiB, gt=0)
    max_pdf_pages: int = Field(default=200, gt=0)
    max_docx_uncompressed_bytes: int = Field(default=100 * MiB, gt=0)
    max_docx_entries: int = Field(default=1000, gt=0)
    max_compression_ratio: int = Field(default=100, gt=0)
    max_extracted_chars: int = Field(default=1_000_000, gt=0)
    max_chunks: int = Field(default=5000, gt=0)
    metadata_max_bytes: int = Field(default=16384, gt=0)
    max_collections_per_request: int = Field(default=20, gt=0)
    # Allowance for multipart framing (boundaries, part headers) on top of file + metadata.
    upload_multipart_overhead_bytes: int = Field(default=64 * 1024, gt=0)
    # Idempotency replay window (design 5.2, ADR-014 decision 3): a new upload_operations row gets
    # expires_at = now() + this many hours. Migration 0006 backfills existing rows with 48 hours.
    idempotency_ttl_hours: int = Field(default=48, gt=0)

    # TENANT sharing gate (S11-011c). Off by default: any owner may set TENANT visibility on a
    # document or a collection. When on, setting TENANT requires one of the roles in
    # tenant_sharing_roles (comma list of Role values; DKMS_ADMIN is the only role today).
    tenant_visibility_requires_role: bool = False
    tenant_sharing_roles: str = "DKMS_ADMIN"

    # Identifier extraction (S11-014b, design 7.6): comma list of the kinds extracted from text
    # and from queries. Default: all five extraction kinds. TITLE and DOCUMENT_REF are not
    # extracted from text, so naming them fails startup. Wiring into indexing is S11-014c.
    identifier_patterns: str = "PERMIT_CASE,ARTICLE_REF,BOE_ID,CADASTRAL_REF,GENERIC_CODE"

    # Tenant time zone (S11-015e): one IANA name for the whole deployment (there is no per-tenant
    # zone table yet). It sets "today" for validity_status when a request gives no as_of. Checked
    # at startup: an unknown name fails here. ``UTC`` needs no tz database.
    tenant_timezone: str = "UTC"

    # Search limits -------------------------------------------------------
    search_max_query_chars: int = Field(default=2000, gt=0)
    search_max_limit: int = Field(default=50, gt=0)
    # RRF weight of the identifier branch, w_id (design 7.6; S11-014d). Keyword and hybrid modes.
    # Must be finite and greater than zero. Default 2.0 places an exact identifier hit first.
    search_identifier_weight: float = Field(default=2.0, gt=0, allow_inf_nan=False)
    # Keyword-only mode (MVP-028c): when false, semantic/hybrid search fail at once with 503
    # EMBEDDING_UNAVAILABLE without loading any model; keyword search is unaffected. Readiness
    # reports the models check as ``disabled``. Production default stays true.
    search_semantic_enabled: bool = True
    # Keyed hash of search query text for SEARCH_EXECUTED audit rows (MVP-028b2). Optional outside
    # production; required in production. When unset, search audit rows carry no query_hash.
    audit_hash_key: SecretStr | None = None

    # DEV-ONLY identity fixture: a request with none of the X-User-Id, X-Tenant-Id or X-User-Roles
    # headers is authenticated as the fixed dev user/tenant (domain.identity). It is never a
    # substitute for the trusted ingress. Rejected when environment == "production".
    dev_identity: bool = False

    # Readiness (GET /health/ready, MVP-028c): per-check wall-clock bound for db, storage, models.
    readiness_timeout_seconds: float = Field(default=2.0, gt=0, le=30)

    # Worker limits -------------------------------------------------------
    worker_lease_seconds: int = Field(default=300, gt=0)
    worker_heartbeat_seconds: int = Field(default=30, gt=0)
    worker_max_attempts: int = Field(default=5, gt=0)
    worker_concurrency: int = Field(default=1, ge=1, le=1)
    # REFRESH_LEXICAL claims (S11-014e2, ADR-014): live refresh leases allowed across all workers.
    # 0 disables refresh claims. Index jobs are always claimed first and are not capped.
    refresh_lexical_max_leased: int = Field(default=1, ge=0)

    # Isolated parsing child (MVP-018c): wall-clock timeout and address-space cap. Must stay
    # strictly below the worker lease (design §8.2; checked in _check_production_safety).
    parser_timeout_seconds: int = Field(default=240, gt=0, le=3600)
    parser_memory_limit_mb: int = Field(default=6144, gt=0)

    # Pluggable backends (fake adapters are test/local only) -------------
    # How the API and the worker get vectors: ``bge_m3`` loads the model in the process, ``http``
    # calls the embedder service (ADR 019).
    embedding_backend: Literal["bge_m3", "fake", "http"] = "bge_m3"
    # What the embedder service runs: a name in ``dkms.embedder.backends.BACKENDS``.
    embedder_backend: str = "bge_m3"
    # Chunks the embedder service gives the model in one call. A query waits for the call already
    # running, so smaller is quicker for search. 1 measured best on CPU (ADR 019).
    embedder_document_batch_size: int = Field(default=1, ge=1, le=64)
    parser_backend: Literal["docling", "text_only", "fake"] = "docling"
    storage_backend: Literal["s3", "fake"] = "s3"

    # Model artifacts ----------------------------------------------------
    embedding_model_id: str = EMBEDDING_MODEL_ID
    embedding_model_revision: str = EMBEDDING_MODEL_REVISION
    models_dir: Path = Path("models/cache")
    embedding_manifest_path: Path = Path("models/manifest.json")
    # Bounded CPU threads for torch (None = min(os.cpu_count(), 4)). See adapters/embeddings.
    embedding_torch_threads: int | None = Field(default=None, ge=1, le=64)
    # Max wait for the single model slot before a query fails with EMBEDDING_UNAVAILABLE.
    embedding_query_timeout_seconds: float = Field(default=10.0, gt=0, le=300)
    # Max query embedding calls in flight per API process (running or abandoned after a timeout).
    # A semantic/hybrid request beyond this fails at once with EMBEDDING_UNAVAILABLE.
    embedding_query_max_inflight: int = Field(default=2, ge=1)
    # Worker startup: max wait for the BGE-M3 load before the worker exits without claiming jobs.
    embedding_load_timeout_seconds: float = Field(default=600.0, gt=0)

    # Embedder service client (``embedding_backend=http``). Documents use the document URL when
    # it is set, so queries and indexing can be scaled as separate pools.
    embedding_service_url: str | None = None
    embedding_service_document_url: str | None = None
    # Shared bearer token between the clients and the embedder service. Required in production.
    embedding_service_token: SecretStr | None = None
    # Longest wait for one document batch from the service. Queries use the query timeout above.
    embedding_request_timeout_seconds: float = Field(default=120.0, gt=0)

    # Test-only worker pause seam (ADR 013). Armed only when environment == "test"; elsewhere it
    # is inert (see test_pause_seam). Both names are needed together.
    worker_test_pause_step: Literal["before_parse", "after_extraction", "before_publish"] | None = (
        None
    )
    worker_test_pause_file: Path | None = None

    @model_validator(mode="after")
    def _check_production_safety(self) -> Self:
        if (self.worker_test_pause_step is None) != (self.worker_test_pause_file is None):
            raise ValueError(
                "DKMS_WORKER_TEST_PAUSE_STEP and DKMS_WORKER_TEST_PAUSE_FILE must be set together"
            )
        if self.environment == "production":
            fake = {
                "embedding_backend": self.embedding_backend,
                "embedder_backend": self.embedder_backend,
                "parser_backend": self.parser_backend,
                "storage_backend": self.storage_backend,
            }
            rejected = sorted(name for name, value in fake.items() if value == "fake")
            if rejected:
                raise ValueError(
                    "fake adapters are not allowed when DKMS_ENVIRONMENT=production: "
                    + ", ".join(rejected)
                )
            if self.debug:
                raise ValueError("DKMS_DEBUG must be false when DKMS_ENVIRONMENT=production")
            if self.audit_hash_key is None and self.requires_audit_key:
                raise ValueError("DKMS_AUDIT_HASH_KEY is required when DKMS_ENVIRONMENT=production")
            if self.dev_identity:
                raise ValueError("DKMS_DEV_IDENTITY must be false when DKMS_ENVIRONMENT=production")
        token = self.embedding_service_token
        if token is not None and not token.get_secret_value().strip():
            raise ValueError("DKMS_EMBEDDING_SERVICE_TOKEN must not be blank")
        if self.embedding_backend == "http":
            if not self.embedding_service_url:
                raise ValueError(
                    "DKMS_EMBEDDING_SERVICE_URL is required when DKMS_EMBEDDING_BACKEND=http"
                )
            if self.environment == "production" and self.embedding_service_token is None:
                raise ValueError(
                    "DKMS_EMBEDDING_SERVICE_TOKEN is required when DKMS_ENVIRONMENT=production"
                )
            if self.embedding_request_timeout_seconds >= self.worker_lease_seconds:
                raise ValueError(
                    "DKMS_EMBEDDING_REQUEST_TIMEOUT_SECONDS must be less than "
                    "DKMS_WORKER_LEASE_SECONDS"
                )
        if (
            self.audit_hash_key is not None
            and len(self.audit_hash_key.get_secret_value().encode("utf-8"))
            < MIN_AUDIT_HASH_KEY_BYTES
        ):
            raise ValueError(
                f"DKMS_AUDIT_HASH_KEY must be at least {MIN_AUDIT_HASH_KEY_BYTES} bytes"
            )
        if self.worker_heartbeat_seconds >= self.worker_lease_seconds:
            raise ValueError(
                "DKMS_WORKER_HEARTBEAT_SECONDS must be less than DKMS_WORKER_LEASE_SECONDS"
            )
        if self.parser_timeout_seconds >= self.worker_lease_seconds:
            raise ValueError(
                "DKMS_PARSER_TIMEOUT_SECONDS must be less than DKMS_WORKER_LEASE_SECONDS"
            )
        parse_identifier_kinds(self.identifier_patterns)
        parse_tenant_timezone(self.tenant_timezone)
        roles = parse_sharing_roles(self.tenant_sharing_roles)
        if self.tenant_visibility_requires_role and not roles:
            raise ValueError(
                "DKMS_TENANT_SHARING_ROLES must name at least one role when "
                "DKMS_TENANT_VISIBILITY_REQUIRES_ROLE is true"
            )
        return self

    def tenant_sharing_policy(self) -> TenantSharingPolicy:
        """The TENANT sharing gate from settings (validated by ``_check_production_safety``)."""
        return TenantSharingPolicy(
            requires_role=self.tenant_visibility_requires_role,
            roles=parse_sharing_roles(self.tenant_sharing_roles),
        )

    def test_pause_seam(self) -> tuple[str, Path] | None:
        """``(step, gate file)`` when the pause seam is armed; always None outside ``test``."""
        if (
            self.environment != "test"
            or self.worker_test_pause_step is None
            or self.worker_test_pause_file is None
        ):
            return None
        return self.worker_test_pause_step, self.worker_test_pause_file

    def redacted(self) -> dict[str, Any]:
        """Return a log-safe mapping: secrets are replaced by a fixed mask."""
        data: dict[str, Any] = {}
        for name in type(self).model_fields:
            value = getattr(self, name)
            if isinstance(value, SecretStr):
                data[name] = REDACTED
            elif value is None:
                data[name] = None
            elif isinstance(value, Path):
                data[name] = str(value)
            else:
                data[name] = value
        return data


class EmbedderSettings(Settings):
    """Settings of the embedder service, which writes no audit rows and so needs no audit key."""

    requires_audit_key: ClassVar[bool] = False
