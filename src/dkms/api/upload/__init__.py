"""Bounded multipart upload intake and format validation (MVP-011).

Import-safe: nothing here imports boto3, SQLAlchemy, psycopg, a parser or a model library.
Routes are wired by MVP-012; ``create_app`` installs ``BodyLimitMiddleware`` for the upload routes.
"""

from dkms.api.upload.filenames import content_disposition_attachment, sanitize_display_filename
from dkms.api.upload.limits import BodyLimitMiddleware, is_upload_route, upload_max_body_bytes
from dkms.api.upload.receiver import (
    ReceivedUpload,
    UploadClientDisconnected,
    asgi_body_chunks,
    parse_content_digest_sha256,
    parse_metadata_json,
    receive_upload,
    request_body_chunks,
)
from dkms.api.upload.validation import UploadKind, validate_received_upload

__all__ = [
    "BodyLimitMiddleware",
    "ReceivedUpload",
    "UploadClientDisconnected",
    "UploadKind",
    "asgi_body_chunks",
    "content_disposition_attachment",
    "is_upload_route",
    "parse_content_digest_sha256",
    "parse_metadata_json",
    "receive_upload",
    "request_body_chunks",
    "sanitize_display_filename",
    "upload_max_body_bytes",
    "validate_received_upload",
]
