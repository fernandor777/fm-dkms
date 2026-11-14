"""Deterministic generator for the MVP-031 synthetic golden corpus.

Every document is original, synthetic text authored here (licence CC0-1.0). The generator is pure:
the same code always yields the same bytes. Native PDFs are hand-written PDF 1.4 (Helvetica,
WinAnsi); scanned PDFs reuse ``build_scanned_pdf`` from ``tests/fixtures/documents/builders.py``
(Pillow raster at 300 DPI). DOCX zip entries use a fixed timestamp.

Usage::

    python eval/corpus/build.py --out <dir> [--manifest eval/corpus/manifest.json]

``--out`` receives the generated files plus ``manifest.json``. ``--manifest`` also writes the
manifest to a second path (used to refresh the committed manifest).

Requires Pillow for the two scanned PDFs (see the MVP-031a report for the dev-environment gap).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import sys
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GENERATOR_VERSION = "mvp-031a-2"
PROVENANCE: dict[str, str] = {
    "source": "synthetic",
    "author": "DKMS MVP-031 generator",
    "licence": "CC0-1.0",
}

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TESTS_DIR = _REPO_ROOT / "tests"
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from fixtures.documents.builders import build_scanned_pdf  # noqa: E402

MIME_PDF = "application/pdf"
MIME_DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MIME_TXT = "text/plain"
MIME_MD = "text/markdown"

_ZIP_TIME = (2024, 1, 1, 0, 0, 0)


@dataclass(frozen=True)
class DocSpec:
    doc_id: str
    filename: str
    mime_type: str
    language: str
    kind: str  # native_pdf | scan_pdf | docx | txt | md
    folder: str
    version: int
    supersedes: str | None
    identifier: str
    page_count: int | None
    phrases: tuple[tuple[str, int | None], ...]
    render: Callable[[], bytes]


# Native PDF -----------------------------------------------------------------------------------


def _pdf_literal(text: str) -> bytes:
    raw = text.encode("cp1252")
    return raw.replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)")


def _text_op(size: int, x: int, y: int, text: str) -> bytes:
    return b"BT /F1 %d Tf %d %d Td (%s) Tj ET\n" % (size, x, y, _pdf_literal(text))


def _table_ops(top: int, rows: Sequence[Sequence[str]]) -> bytes:
    row_height = 22
    col_x = (72, 272, 472)
    body = b""
    for row_index, row in enumerate(rows):
        y_top = top - row_index * row_height
        for col_index, cell in enumerate(row):
            x0 = col_x[col_index]
            x1 = col_x[col_index + 1]
            body += b"%d %d %d %d re S\n" % (x0, y_top - row_height, x1 - x0, row_height)
            body += _text_op(11, x0 + 6, y_top - row_height + 7, cell)
    return body


def _stream(content: bytes) -> bytes:
    return b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream"


def _assemble_pdf(objects: Sequence[bytes]) -> bytes:
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % number + body + b"\nendobj\n"
    xref_offset = len(out)
    out += b"xref\n0 %d\n" % (len(objects) + 1)
    out += b"0000000000 65535 f \n"
    for offset in offsets:
        out += b"%010d 00000 n \n" % offset
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\n" % (len(objects) + 1)
    out += b"startxref\n%d\n%%%%EOF\n" % xref_offset
    return bytes(out)


def _native_pdf(pages: Sequence[bytes]) -> bytes:
    count = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(count))
    font_number = 3 + 2 * count
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [%s] /Count %d >>" % (kids.encode(), count),
    ]
    for index, content in enumerate(pages):
        objects.append(
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
            % (font_number, 4 + 2 * index)
        )
        objects.append(_stream(content))
    objects.append(
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
    )
    return _assemble_pdf(objects)


def _pdf_permit_guide_en() -> bytes:
    page1 = (
        _text_op(20, 72, 720, "Residential Building Permit Guide")
        + _text_op(12, 72, 680, "Permit BP-2024-00417 covers a single-family home addition.")
        + _text_op(
            12, 72, 660, "Plans must show setbacks from the property line and the zoning district."
        )
        + _text_op(12, 72, 640, "Plan review usually takes ten business days after intake.")
    )
    page2 = (
        _text_op(20, 72, 720, "Inspection Fee Schedule")
        + _text_op(12, 72, 690, "Fees apply to each inspection requested after plan approval.")
        + _table_ops(650, (("Inspection type", "Fee (USD)"), ("Framing", "120"), ("Final", "60")))
    )
    return _native_pdf([page1, page2])


def _pdf_licencia_guia_es() -> bytes:
    page1 = (
        _text_op(20, 72, 720, "Guía de licencias de construcción")
        + _text_op(12, 72, 680, "La licencia LIC-ES-2023-0098 autoriza la reforma de una vivienda.")
        + _text_op(
            12, 72, 660, "La solicitud debe incluir planos firmados por un profesional registrado."
        )
    )
    page2 = (
        _text_op(20, 72, 720, "Calendario de inspecciones")
        + _text_op(
            12, 72, 690, "Las inspecciones eléctricas se realizan antes de cerrar las paredes."
        )
        + _table_ops(650, (("Inspección", "Plazo (días)"), ("Eléctrica", "5"), ("Sanitaria", "7")))
    )
    return _native_pdf([page1, page2])


# Scanned PDF (reuses the shared builder) ------------------------------------------------------


def _scan_en() -> bytes:
    return build_scanned_pdf("Final inspection INS-2024-00733 passed")


def _scan_es() -> bytes:
    return build_scanned_pdf("Inspección aprobada LIC-ES-2023-0455")


# DOCX -----------------------------------------------------------------------------------------

_W_NS = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
_DOCX_CONTENT_TYPES = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
    b'<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'  # noqa: E501
    b'<Default Extension="xml" ContentType="application/xml"/>'
    b'<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'  # noqa: E501
    b'<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'  # noqa: E501
    b"</Types>"
)
_DOCX_ROOT_RELS = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'  # noqa: E501
    b"</Relationships>"
)
_DOCX_DOC_RELS = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
    b'<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'  # noqa: E501
    b"</Relationships>"
)
_DOCX_STYLES = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    f"<w:styles {_W_NS}>"
    '<w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>'  # noqa: E501
    '<w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/>'
    '<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="0"/></w:pPr></w:style>'
    '<w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/>'
    '<w:basedOn w:val="Normal"/><w:pPr><w:outlineLvl w:val="1"/></w:pPr></w:style>'
    "</w:styles>"
).encode()


def _xml(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _docx_para(text: str, style: str | None = None) -> str:
    ppr = f'<w:pPr><w:pStyle w:val="{style}"/></w:pPr>' if style else ""
    return f'<w:p>{ppr}<w:r><w:t xml:space="preserve">{_xml(text)}</w:t></w:r></w:p>'


def _docx_table(rows: Sequence[Sequence[str]]) -> str:
    grid = "".join('<w:gridCol w:w="3000"/>' for _ in rows[0])
    body = f"<w:tbl><w:tblGrid>{grid}</w:tblGrid>"
    for row in rows:
        body += "<w:tr>" + "".join(f"<w:tc>{_docx_para(c)}</w:tc>" for c in row) + "</w:tr>"
    return body + "</w:tbl>"


def _zip(entries: Sequence[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in entries:
            info = zipfile.ZipInfo(name, date_time=_ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return buffer.getvalue()


def _docx_zoning() -> bytes:
    body = (
        _docx_para("Zoning Verification Procedure", "Heading1")
        + _docx_para(
            "Zoning verification ZON-2025-00112 confirms the parcel allows the proposed use."
        )
        + _docx_para("Required Documents", "Heading2")
        + _docx_para("Applicants attach a survey and a site plan to the request.")
        + _docx_table(
            (("Document", "Required"), ("Survey", "Yes"), ("Site plan", "Yes"), ("Photos", "No"))
        )
    )
    document = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<w:document {_W_NS}><w:body>{body}</w:body></w:document>"
    ).encode()
    return _zip(
        [
            ("[Content_Types].xml", _DOCX_CONTENT_TYPES),
            ("_rels/.rels", _DOCX_ROOT_RELS),
            ("word/_rels/document.xml.rels", _DOCX_DOC_RELS),
            ("word/document.xml", document),
            ("word/styles.xml", _DOCX_STYLES),
        ]
    )


# Text and Markdown ----------------------------------------------------------------------------

_TXT_CHECKLIST_EN = (
    "Inspection checklist CHK-2025-00582\n\n"
    "Framing: confirm header sizes and bracing.\n"
    "Electrical rough-in: confirm box fill and grounding.\n"
)
_TXT_ZONING_ES = (
    "Zonificación ZON-ES-2025-0310\n\n"
    "El uso comercial en zona residencial requiere audiencia pública.\n"
    "Los horarios de obra se limitan de lunes a sábado.\n"
)
_MD_FEE_V1 = (
    "# Fee Schedule FEE-2026-0007\n\n"
    "Plan review fee: 250 USD per submission.\n\n"
    "## Reinspection\n\n"
    "A reinspection fee of 80 USD applies after a failed visit.\n"
)
_MD_FEE_V2 = (
    "# Fee Schedule FEE-2026-0007 (revision 2)\n\n"
    "Plan review fee: 300 USD per submission.\n\n"
    "## Reinspection\n\n"
    "A reinspection fee of 95 USD applies after a failed visit.\n"
)
_MD_PLAN_ES = (
    "# Plan de revisión PR-ES-2026-0042\n\n"
    "El plan de revisión de licencias tarda diez días hábiles.\n\n"
    "## Documentos\n\n"
    "La solicitud debe incluir planos firmados y una copia de la escritura.\n"
)


def _utf8(text: str) -> Callable[[], bytes]:
    return lambda: text.encode("utf-8")


def _specs() -> tuple[DocSpec, ...]:
    return (
        DocSpec(
            doc_id="permit-guide-en-pdf",
            filename="permit-guide-en.pdf",
            mime_type=MIME_PDF,
            language="en",
            kind="native_pdf",
            folder="permits-en",
            version=1,
            supersedes=None,
            identifier="BP-2024-00417",
            page_count=2,
            phrases=(
                ("Residential Building Permit Guide", 1),
                ("BP-2024-00417", 1),
                ("setbacks from the property line", 1),
                ("Plan review usually takes ten business days", 1),
                ("Inspection Fee Schedule", 2),
                ("Framing", 2),
            ),
            render=_pdf_permit_guide_en,
        ),
        DocSpec(
            doc_id="licencia-guia-es-pdf",
            filename="licencia-guia-es.pdf",
            mime_type=MIME_PDF,
            language="es",
            kind="native_pdf",
            folder="licencias-es",
            version=1,
            supersedes=None,
            identifier="LIC-ES-2023-0098",
            page_count=2,
            phrases=(
                ("Guía de licencias de construcción", 1),
                ("LIC-ES-2023-0098", 1),
                ("planos firmados por un profesional", 1),
                ("Calendario de inspecciones", 2),
                ("Las inspecciones eléctricas se realizan", 2),
            ),
            render=_pdf_licencia_guia_es,
        ),
        DocSpec(
            doc_id="inspection-scan-en",
            filename="inspection-scan-en.pdf",
            mime_type=MIME_PDF,
            language="en",
            kind="scan_pdf",
            folder="permits-en",
            version=1,
            supersedes=None,
            identifier="INS-2024-00733",
            page_count=1,
            phrases=(("Final inspection", 1), ("passed", 1)),
            render=_scan_en,
        ),
        DocSpec(
            doc_id="licencia-escaneada-es",
            filename="licencia-escaneada-es.pdf",
            mime_type=MIME_PDF,
            language="es",
            kind="scan_pdf",
            folder="licencias-es",
            version=1,
            supersedes=None,
            identifier="LIC-ES-2023-0455",
            page_count=1,
            phrases=(("aprobada", 1),),
            render=_scan_es,
        ),
        DocSpec(
            doc_id="zoning-procedure-docx",
            filename="zoning-procedure.docx",
            mime_type=MIME_DOCX,
            language="en",
            kind="docx",
            folder="shared",
            version=1,
            supersedes=None,
            identifier="ZON-2025-00112",
            page_count=None,
            phrases=(
                ("Zoning Verification Procedure", None),
                ("ZON-2025-00112", None),
                ("Required Documents", None),
                ("site plan", None),
            ),
            render=_docx_zoning,
        ),
        DocSpec(
            doc_id="inspection-checklist-en-txt",
            filename="inspection-checklist-en.txt",
            mime_type=MIME_TXT,
            language="en",
            kind="txt",
            folder="permits-en",
            version=1,
            supersedes=None,
            identifier="CHK-2025-00582",
            page_count=None,
            phrases=(
                ("CHK-2025-00582", None),
                ("confirm header sizes and bracing", None),
                ("confirm box fill and grounding", None),
            ),
            render=_utf8(_TXT_CHECKLIST_EN),
        ),
        DocSpec(
            doc_id="zonificacion-es-txt",
            filename="zonificacion-es.txt",
            mime_type=MIME_TXT,
            language="es",
            kind="txt",
            folder="licencias-es",
            version=1,
            supersedes=None,
            identifier="ZON-ES-2025-0310",
            page_count=None,
            phrases=(
                ("ZON-ES-2025-0310", None),
                ("uso comercial en zona residencial", None),
                ("horarios de obra", None),
            ),
            render=_utf8(_TXT_ZONING_ES),
        ),
        DocSpec(
            doc_id="fee-schedule-en-md",
            filename="fee-schedule-en.md",
            mime_type=MIME_MD,
            language="en",
            kind="md",
            folder="shared",
            version=1,
            supersedes=None,
            identifier="FEE-2026-0007",
            page_count=None,
            phrases=(
                ("FEE-2026-0007", None),
                ("Plan review fee: 250 USD per submission", None),
                ("reinspection fee of 80 USD", None),
            ),
            render=_utf8(_MD_FEE_V1),
        ),
        DocSpec(
            doc_id="fee-schedule-en-md-v2",
            filename="fee-schedule-en-v2.md",
            mime_type=MIME_MD,
            language="en",
            kind="md",
            folder="shared",
            version=2,
            supersedes="fee-schedule-en-md",
            identifier="FEE-2026-0007",
            page_count=None,
            phrases=(
                ("FEE-2026-0007", None),
                ("Plan review fee: 300 USD per submission", None),
                ("reinspection fee of 95 USD", None),
            ),
            render=_utf8(_MD_FEE_V2),
        ),
        DocSpec(
            doc_id="plan-revision-es-md",
            filename="plan-revision-es.md",
            mime_type=MIME_MD,
            language="es",
            kind="md",
            folder="licencias-es",
            version=1,
            supersedes=None,
            identifier="PR-ES-2026-0042",
            page_count=None,
            phrases=(
                ("PR-ES-2026-0042", None),
                ("tarda diez días hábiles", None),
                ("planos firmados y una copia de la escritura", None),
            ),
            render=_utf8(_MD_PLAN_ES),
        ),
    ) + _lexical_specs()


# Stage 1.1 lexical cases (S11-014f). Synthetic text only, TXT and Markdown, appended after the
# Stage 1 documents so their bytes and hashes do not change. Each document is labelled by one
# query group in eval/queries.json (acc-*, id-*, en-reg-*). Identifier documents share one norm
# where the design requires several surface forms (GP 2026/0142); the labelled tie group lives in
# the queries, not here.

_ACC_EDIFICACION = (
    "# Anexo de superficies\n\n"
    "La edificación principal tiene una superficie útil declarada en el anexo.\n\n"
    "La superficie útil se mide según el anexo técnico vigente.\n"
)
_ACC_CONSTRUCCION = (
    "# Registro de contratos\n\n"
    "El contrato de construcción de tendidos eléctricos se firma ante notario.\n"
)
_ACC_VIA_PUBLICA = (
    "# Ocupación de la vía pública\n\n"
    "La ocupación de la vía pública con andamios se comunica al servicio municipal.\n"
)
_ACC_INSPECCION = (
    "# Inspección final\n\nLa inspección final se programa después de cerrar las instalaciones.\n"
)
_ACC_URBANIZACION = (
    "# Proyectos de urbanización\n\n"
    "La urbanización de nuevos sectores incluye redes de agua y saneamiento.\n"
)
_ACC_INFORMACION = (
    "Solicitud de información\n\n"
    "La información catastral del terreno se consulta en el registro municipal.\n"
)
_ACC_AUTORIZACION = (
    "# Autorización de cambio de uso\n\n"
    "La autorización de cambio de uso depende de la zonificación vigente.\n"
)
_ACC_DEMOLICION = (
    "# Demolición controlada\n\n"
    "La demolición de cubiertas se notifica con diez días de antelación.\n"
)
_ACC_ADMINISTRACION = (
    "Administración del expediente\n\n"
    "La administración municipal conserva el expediente completo durante diez años.\n"
)
_ACC_TECNICO = "Informe técnico\n\nEl informe técnico describe la solidez del forjado existente.\n"

_ID_GP_CANONICAL = (
    "# Expediente GP-2026-0142\n\nEl expediente GP-2026-0142 queda en trámite municipal.\n"
)
_ID_GP_SPACED = (
    "Resolución del expediente GP 2026/0142 para el archivo.\n"
    "El plazo de alegaciones se cuenta desde la notificación.\n"
)
_ID_GP_TABLE = (
    "# Permit register\n\n"
    "| Permit | Status |\n"
    "|---|---|\n"
    '| "GP-2026-0142" | under review |\n'
    "| Plan review fee | 120 USD |\n"
)
_ID_GP_DECOY = (
    "# Expediente vecino GP-2026-0143\n\nEl expediente GP-2026-0143 sigue pendiente de dictamen.\n"
)
_ID_BOE = (
    "# Publicación en el BOE\n\nLa norma consta publicada en BOE-A-2015-10565 de esta semana.\n"
)
_ID_ART_DOTTED = (
    "# Reglamento de sellos\n\nEl art. 12.3 fija la vigencia del registro de sellos municipales.\n"
)
_ID_ART_WORD = (
    "Artículo 12 del reglamento.\nEl artículo 12 regula el color de las etiquetas del archivo.\n"
)
_ID_CAD = "Referencia catastral 1234567VK3413E0001JH de la parcela objeto del expediente.\n"
_ID_CAD_NEAR = "Referencia catastral 1234567VK3413E0001JX de la parcela vecina.\n"
_ID_GENERIC = (
    "# Código de expediente\n\nEl código EXP-7KQ-93 identifica la solicitud de cerramiento.\n"
)
_ID_DATE_VERSION = "Fecha de publicación 2026-05-12, versión v1.2.3 del texto refundido.\n"

_EN_PERMIT_REVIEW = (
    "# Permit review timeline\n\n"
    "The permit review board meets each Tuesday and issues written comments within fifteen days.\n"
)
_EN_VARIANCE = (
    "Variance requests\n\n"
    "The applicant files a variance request when a setback cannot be met. "
    "The board holds a public hearing before any decision.\n"
)
_EN_APPEALS = (
    "# Appeals procedure\n\n"
    "An appeal must be filed within thirty days after the decision. "
    "The appeal board reviews the record and may request an inspection.\n"
)
_EN_CERTIFICATE = (
    "Certificate of occupancy\n\n"
    "The building official issues a certificate of occupancy after the final inspection passes "
    "and all fees are paid.\n"
)


def _lex(
    doc_id: str,
    filename: str,
    kind: str,
    language: str,
    folder: str,
    identifier: str,
    phrases: Sequence[str],
    body: str,
) -> DocSpec:
    mime = MIME_MD if kind == "md" else MIME_TXT
    return DocSpec(
        doc_id=doc_id,
        filename=filename,
        mime_type=mime,
        language=language,
        kind=kind,
        folder=folder,
        version=1,
        supersedes=None,
        identifier=identifier,
        page_count=None,
        phrases=tuple((text, None) for text in phrases),
        render=_utf8(body),
    )


def _lexical_specs() -> tuple[DocSpec, ...]:
    accents = "acentos-es"
    identifiers = "identificadores"
    english = "english-lexical"
    return (
        _lex(
            "acc-edificacion-es-md",
            "acc-edificacion-es.md",
            "md",
            "es",
            accents,
            "",
            ("La edificación principal tiene una superficie útil", "superficie útil se mide"),
            _ACC_EDIFICACION,
        ),
        _lex(
            "acc-construccion-es-md",
            "acc-construccion-es.md",
            "md",
            "es",
            accents,
            "",
            ("El contrato de construcción de tendidos eléctricos",),
            _ACC_CONSTRUCCION,
        ),
        _lex(
            "acc-via-publica-es-md",
            "acc-via-publica-es.md",
            "md",
            "es",
            accents,
            "",
            ("ocupación de la vía pública con andamios",),
            _ACC_VIA_PUBLICA,
        ),
        _lex(
            "acc-inspeccion-es-md",
            "acc-inspeccion-es.md",
            "md",
            "es",
            accents,
            "",
            ("La inspección final se programa",),
            _ACC_INSPECCION,
        ),
        _lex(
            "acc-urbanizacion-es-md",
            "acc-urbanizacion-es.md",
            "md",
            "es",
            accents,
            "",
            ("La urbanización de nuevos sectores",),
            _ACC_URBANIZACION,
        ),
        _lex(
            "acc-informacion-es-txt",
            "acc-informacion-es.txt",
            "txt",
            "es",
            accents,
            "",
            ("La información catastral del terreno",),
            _ACC_INFORMACION,
        ),
        _lex(
            "acc-autorizacion-es-md",
            "acc-autorizacion-es.md",
            "md",
            "es",
            accents,
            "",
            ("La autorización de cambio de uso",),
            _ACC_AUTORIZACION,
        ),
        _lex(
            "acc-demolicion-es-md",
            "acc-demolicion-es.md",
            "md",
            "es",
            accents,
            "",
            ("La demolición de cubiertas",),
            _ACC_DEMOLICION,
        ),
        _lex(
            "acc-administracion-es-txt",
            "acc-administracion-es.txt",
            "txt",
            "es",
            accents,
            "",
            ("La administración municipal conserva",),
            _ACC_ADMINISTRACION,
        ),
        _lex(
            "acc-tecnico-es-txt",
            "acc-tecnico-es.txt",
            "txt",
            "es",
            accents,
            "",
            ("El informe técnico describe",),
            _ACC_TECNICO,
        ),
        _lex(
            "id-gp-canonical-es-md",
            "id-gp-canonical-es.md",
            "md",
            "es",
            identifiers,
            "GP-2026-0142",
            ("GP-2026-0142", "queda en trámite municipal"),
            _ID_GP_CANONICAL,
        ),
        _lex(
            "id-gp-spaced-es-txt",
            "id-gp-spaced-es.txt",
            "txt",
            "es",
            identifiers,
            "GP 2026/0142",
            ("GP 2026/0142", "El plazo de alegaciones se cuenta"),
            _ID_GP_SPACED,
        ),
        _lex(
            "id-gp-table-en-md",
            "id-gp-table-en.md",
            "md",
            "en",
            identifiers,
            "GP-2026-0142",
            ("GP-2026-0142", "under review"),
            _ID_GP_TABLE,
        ),
        _lex(
            "id-gp-decoy-es-md",
            "id-gp-decoy-es.md",
            "md",
            "es",
            identifiers,
            "GP-2026-0143",
            ("GP-2026-0143", "sigue pendiente de dictamen"),
            _ID_GP_DECOY,
        ),
        _lex(
            "id-boe-es-md",
            "id-boe-es.md",
            "md",
            "es",
            identifiers,
            "BOE-A-2015-10565",
            ("BOE-A-2015-10565", "La norma consta publicada"),
            _ID_BOE,
        ),
        _lex(
            "id-art-dotted-es-md",
            "id-art-dotted-es.md",
            "md",
            "es",
            identifiers,
            "art. 12.3",
            ("art. 12.3", "fija la vigencia del registro de sellos"),
            _ID_ART_DOTTED,
        ),
        _lex(
            "id-art-word-es-txt",
            "id-art-word-es.txt",
            "txt",
            "es",
            identifiers,
            "artículo 12",
            ("artículo 12", "regula el color de las etiquetas"),
            _ID_ART_WORD,
        ),
        _lex(
            "id-cad-es-txt",
            "id-cad-es.txt",
            "txt",
            "es",
            identifiers,
            "1234567VK3413E0001JH",
            ("1234567VK3413E0001JH", "de la parcela objeto del expediente"),
            _ID_CAD,
        ),
        _lex(
            "id-cad-near-es-txt",
            "id-cad-near-es.txt",
            "txt",
            "es",
            identifiers,
            "1234567VK3413E0001JX",
            ("1234567VK3413E0001JX", "de la parcela vecina"),
            _ID_CAD_NEAR,
        ),
        _lex(
            "id-generic-es-md",
            "id-generic-es.md",
            "md",
            "es",
            identifiers,
            "EXP-7KQ-93",
            ("EXP-7KQ-93", "identifica la solicitud de cerramiento"),
            _ID_GENERIC,
        ),
        _lex(
            "id-date-version-es-txt",
            "id-date-version-es.txt",
            "txt",
            "es",
            identifiers,
            "",
            ("2026-05-12", "v1.2.3"),
            _ID_DATE_VERSION,
        ),
        _lex(
            "en-permit-review-md",
            "en-permit-review.md",
            "md",
            "en",
            english,
            "",
            (
                "The permit review board meets each Tuesday",
                "issues written comments within fifteen days",
            ),
            _EN_PERMIT_REVIEW,
        ),
        _lex(
            "en-variance-txt",
            "en-variance.txt",
            "txt",
            "en",
            english,
            "",
            (
                "files a variance request when a setback cannot be met",
                "holds a public hearing before any decision",
            ),
            _EN_VARIANCE,
        ),
        _lex(
            "en-appeals-md",
            "en-appeals.md",
            "md",
            "en",
            english,
            "",
            (
                "An appeal must be filed within thirty days",
                "reviews the record and may request an inspection",
            ),
            _EN_APPEALS,
        ),
        _lex(
            "en-certificate-txt",
            "en-certificate.txt",
            "txt",
            "en",
            english,
            "",
            (
                "The building official issues a certificate of occupancy",
                "all fees are paid",
            ),
            _EN_CERTIFICATE,
        ),
    )


def render_corpus(kinds: frozenset[str] | None = None) -> list[tuple[DocSpec, bytes]]:
    """Generate documents in memory, in manifest order.

    ``kinds`` limits the output to some document kinds. Scanned PDFs need Pillow, so callers that
    run without it (the integration image) pass ``frozenset({"txt", "md"})``.
    """
    return [(spec, spec.render()) for spec in _specs() if kinds is None or spec.kind in kinds]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def corpus_sha256(sha256s: Sequence[str]) -> str:
    """Hash over the sorted per-document sha256 values, newline-joined."""
    return _sha256("\n".join(sorted(sha256s)).encode("ascii"))


def build_manifest(rendered: Sequence[tuple[DocSpec, bytes]]) -> dict[str, Any]:
    documents: list[dict[str, Any]] = []
    for spec, data in rendered:
        documents.append(
            {
                "id": spec.doc_id,
                "filename": spec.filename,
                "mime_type": spec.mime_type,
                "language": spec.language,
                "kind": spec.kind,
                "folder": spec.folder,
                "version": spec.version,
                "supersedes": spec.supersedes,
                "identifier": spec.identifier,
                "page_count": spec.page_count,
                "expected_phrases": [{"text": t, "page": p} for t, p in spec.phrases],
                "provenance": dict(PROVENANCE),
                "sha256": _sha256(data),
            }
        )
    return {
        "generator_version": GENERATOR_VERSION,
        "corpus_sha256": corpus_sha256([d["sha256"] for d in documents]),
        "documents": documents,
    }


def render_manifest_json(manifest: dict[str, Any]) -> str:
    return json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"


def write_corpus(out_dir: Path) -> dict[str, Any]:
    """Write every document into ``out_dir`` and return the manifest for those bytes."""
    out_dir.mkdir(parents=True, exist_ok=True)
    rendered = render_corpus()
    for spec, data in rendered:
        (out_dir / spec.filename).write_bytes(data)
    return build_manifest(rendered)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, required=True, help="directory for corpus files")
    parser.add_argument("--manifest", type=Path, help="also write manifest.json to this path")
    args = parser.parse_args(argv)
    manifest = write_corpus(args.out)
    text = render_manifest_json(manifest)
    (args.out / "manifest.json").write_text(text, encoding="utf-8")
    if args.manifest is not None:
        args.manifest.parent.mkdir(parents=True, exist_ok=True)
        args.manifest.write_text(text, encoding="utf-8")
    print(f"wrote {len(manifest['documents'])} documents to {args.out}")
    print(f"corpus_sha256={manifest['corpus_sha256']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
