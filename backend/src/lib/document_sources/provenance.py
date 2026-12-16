"""Provider-neutral provenance helpers for document-source backed imports."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import Text, cast, func, or_, select
from sqlalchemy.orm import Session, noload

from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    FILE_ROLE_MAIN,
    DocumentReferenceLink,
    PDFDocument,
    PDFDocumentFile,
)

from .registry import get_document_source_provider_metadata


_SCALAR_PROVENANCE_FIELDS = (
    "provider",
    "reference_id",
    "reference_curie",
    "source_file_id",
    "pdf_artifact_id",
    "converted_artifact_id",
    "converted_artifact_sha256",
    "source_md5",
    "file_class",
    "file_extension",
    "artifact_status",
    "import_status",
    "imported_at",
    "access_scope",
    "viewer_mode",
)

# Provenance of the paper itself.
_PAPER_SQL_TO_PUBLIC_FIELD = {
    "source_provider": "provider",
    "source_provider_reference_id": "reference_id",
    "source_provider_reference_curie": "reference_curie",
    "source_external_ids": "external_ids",
}

# Provenance of the paper's main file. ``display_mode`` keeps its public name
# ``viewer_mode`` while the viewer shows the main file only.
_FILE_SQL_TO_PUBLIC_FIELD = {
    "source_provider_source_file_id": "source_file_id",
    "source_provider_pdf_artifact_id": "pdf_artifact_id",
    "source_provider_converted_artifact_id": "converted_artifact_id",
    "source_converted_artifact_sha256": "converted_artifact_sha256",
    "source_md5": "source_md5",
    "source_file_class": "file_class",
    "source_file_extension": "file_extension",
    "source_artifact_status": "artifact_status",
    "source_import_status": "import_status",
    "source_imported_at": "imported_at",
    "source_access_scope": "access_scope",
    "source_access_group_ids": "access_group_ids",
    "display_mode": "viewer_mode",
}

_SENSITIVE_KEY_PARTS = (
    "secret",
    "token",
    "cookie",
    "authorization",
    "password",
    "credential",
    "markdown",
    "content",
    "payload",
    "path",
)


def build_document_source_provenance(document: PDFDocument) -> dict[str, Any] | None:
    """Return compact, non-secret source provenance for API/Weaviate metadata."""

    provenance = sanitize_document_source_provenance(_raw_provenance_from_document(document))
    if provenance is None:
        return None

    provider_metadata = get_document_source_provider_metadata(provenance["provider"])
    if provider_metadata is not None:
        provenance["provider_metadata"] = provider_metadata
    return provenance


def sanitize_document_source_provenance(raw: Any) -> dict[str, Any] | None:
    """Allowlist compact provenance fields before public or Weaviate exposure."""

    raw_mapping = _coerce_mapping(raw)
    if not raw_mapping:
        return None

    provider = _string_or_none(raw_mapping.get("provider"))
    if provider is None:
        return None

    sanitized: dict[str, Any] = {"provider": provider}
    for key in _SCALAR_PROVENANCE_FIELDS:
        if key == "provider":
            continue
        value = raw_mapping.get(key)
        if key == "imported_at":
            value = _serialize_datetime(value)
        else:
            value = _string_or_none(value)
        if value is not None:
            sanitized[key] = value

    external_ids = sanitize_external_ids(raw_mapping.get("external_ids"))
    if external_ids:
        sanitized["external_ids"] = external_ids

    access_group_ids = _sanitize_access_group_ids(raw_mapping.get("access_group_ids"))
    if access_group_ids:
        sanitized["access_group_ids"] = access_group_ids

    return sanitized


def find_existing_document_by_source(
    db: Session,
    *,
    user_id: int,
    source_provider: str,
    reference_id: str | None = None,
    reference_curie: str | None = None,
    converted_artifact_id: str | None = None,
    source_md5: str | None = None,
) -> PDFDocument | None:
    """Find a user-owned document with matching provider provenance.

    Reference ids are the paper's; the converted artifact and MD5 are its main file's.
    """

    match_clauses = []
    if reference_id:
        match_clauses.append(PDFDocument.source_provider_reference_id == reference_id)
    if reference_curie:
        match_clauses.append(PDFDocument.source_provider_reference_curie == reference_curie)
    if converted_artifact_id:
        match_clauses.append(
            PDFDocumentFile.source_provider_converted_artifact_id == converted_artifact_id
        )
    if source_md5:
        match_clauses.append(PDFDocumentFile.source_md5 == source_md5)

    if not match_clauses:
        return None

    return db.execute(
        select(PDFDocument)
        .join(
            PDFDocumentFile,
            (PDFDocumentFile.document_id == PDFDocument.id)
            & (PDFDocumentFile.role == FILE_ROLE_MAIN),
        )
        .where(
            PDFDocument.user_id == user_id,
            PDFDocument.source_provider == source_provider,
            or_(*match_clauses),
        )
        .limit(1)
    ).scalar_one_or_none()


def _escape_like_pattern(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _iter_external_id_strings(value: object) -> list[str]:
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        result: list[str] = []
        for item in value:
            if isinstance(item, str) and item.strip():
                result.append(item.strip())
        return result
    return []


def _external_ids_match_reference(
    external_ids: object,
    upper_candidates: tuple[str, ...],
) -> bool:
    """Exact structural match of reference candidates against stored external_ids."""
    if not isinstance(external_ids, Mapping) or not upper_candidates:
        return False

    lower_key_map: dict[str, list[str]] = {}
    for raw_key, raw_value in external_ids.items():
        if not isinstance(raw_key, str):
            continue
        values = [entry.upper() for entry in _iter_external_id_strings(raw_value)]
        if values:
            lower_key_map[raw_key.strip().lower()] = values

    cross_refs = set(lower_key_map.get("cross_references", ()))

    for candidate in upper_candidates:
        if candidate in cross_refs:
            return True
        if ":" in candidate:
            prefix, _, local_id = candidate.partition(":")
            prefix_key = prefix.strip().lower()
            local_clean = local_id.strip()
            if prefix_key and local_clean:
                values = lower_key_map.get(prefix_key, ())
                if local_clean in values or candidate in values:
                    return True
        elif not candidate.isdigit():
            for key, values in lower_key_map.items():
                if key == "cross_references":
                    continue
                if candidate in values:
                    return True

    return False


def find_owned_document_by_reference(
    db: Session,
    *,
    user_id: int,
    reference: str,
    normalized_reference: str | None = None,
) -> PDFDocument | None:
    """DB-first lookup for a completed library paper owned by ``user_id``.

    Checks provider provenance CURIEs, curator reference links, and stored
    ``external_ids`` without contacting any upstream document source.

    When ``normalized_reference`` is provided, matches exclusively against that
    canonical namespaced identifier so bare numeric identifiers cannot collide
    with unrelated internal database keys.
    """
    normalized_clean = normalized_reference.strip() if isinstance(normalized_reference, str) else ""
    raw_clean = reference.strip() if isinstance(reference, str) else ""

    if normalized_clean:
        candidates = [normalized_clean]
    elif raw_clean:
        candidates = [raw_clean]
    else:
        return None

    upper_candidates = tuple(dict.fromkeys(candidate.upper() for candidate in candidates))

    direct_match = db.execute(
        select(PDFDocument)
        .options(noload(PDFDocument.files))
        .outerjoin(
            DocumentReferenceLink,
            DocumentReferenceLink.document_id == PDFDocument.id,
        )
        .where(
            PDFDocument.user_id == user_id,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            func.lower(PDFDocument.status) == "completed",
            or_(
                func.upper(PDFDocument.source_provider_reference_curie).in_(upper_candidates),
                func.upper(DocumentReferenceLink.reference_curie).in_(upper_candidates),
            ),
        )
        .order_by(PDFDocument.upload_timestamp.desc())
        .limit(1)
    ).scalar_one_or_none()
    if direct_match is not None:
        return direct_match

    like_tokens: list[str] = []
    for candidate in candidates:
        if ":" in candidate:
            _, _, local_part = candidate.partition(":")
            token = local_part.strip()
        else:
            token = candidate
        if token and token.upper() not in {existing.upper() for existing in like_tokens}:
            like_tokens.append(token)

    if not like_tokens:
        return None

    like_clauses = []
    for token in like_tokens:
        pattern = f"%{_escape_like_pattern(token)}%"
        like_clauses.append(
            cast(PDFDocument.source_external_ids, Text).ilike(pattern, escape="\\")
        )
        like_clauses.append(
            cast(DocumentReferenceLink.external_ids, Text).ilike(pattern, escape="\\")
        )

    rows = db.execute(
        select(PDFDocument, DocumentReferenceLink.external_ids)
        .options(noload(PDFDocument.files))
        .outerjoin(
            DocumentReferenceLink,
            DocumentReferenceLink.document_id == PDFDocument.id,
        )
        .where(
            PDFDocument.user_id == user_id,
            PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
            func.lower(PDFDocument.status) == "completed",
            or_(
                PDFDocument.source_external_ids.is_not(None),
                DocumentReferenceLink.external_ids.is_not(None),
            ),
            or_(*like_clauses),
        )
        .order_by(PDFDocument.upload_timestamp.desc())
    ).all()

    for document, link_external_ids in rows:
        if _external_ids_match_reference(document.source_external_ids, upper_candidates):
            return document
        if _external_ids_match_reference(link_external_ids, upper_candidates):
            return document

    return None


def _serialize_datetime(value: object) -> str | None:
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return None


def _raw_provenance_from_document(document: PDFDocument) -> dict[str, Any]:
    raw: dict[str, Any] = {}
    # A paper of supplements only reports its paper-level provenance alone.
    main_file = document.main_file_or_none
    sources: list[tuple[Any, dict[str, str]]] = [(document, _PAPER_SQL_TO_PUBLIC_FIELD)]
    if main_file is not None:
        sources.append((main_file, _FILE_SQL_TO_PUBLIC_FIELD))
    for source, fields in sources:
        for sql_field, public_field in fields.items():
            value = getattr(source, sql_field)
            if value is not None:
                raw[public_field] = value
    return raw


def _coerce_mapping(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if hasattr(raw, "model_dump"):
        payload = raw.model_dump(exclude_none=True)
        return payload if isinstance(payload, dict) else {}
    if isinstance(raw, dict):
        return dict(raw)
    return {}


def _string_or_none(value: object) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    if isinstance(value, (int, float, bool)):
        return str(value)
    return None


def sanitize_external_ids(value: object) -> dict[str, str | list[str]] | None:
    """Allowlist non-sensitive external publication identifiers."""
    if not isinstance(value, Mapping):
        return None

    sanitized: dict[str, str | list[str]] = {}
    for raw_key, raw_value in value.items():
        key = _string_or_none(raw_key)
        if key is None or _is_sensitive_key(key):
            continue

        scalar_value = _string_or_none(raw_value)
        if scalar_value is not None:
            sanitized[key] = scalar_value
            continue

        if isinstance(raw_value, Sequence) and not isinstance(raw_value, (str, bytes, bytearray)):
            values = [
                item
                for item in (_string_or_none(item) for item in raw_value)
                if item is not None
            ]
            if values:
                sanitized[key] = values

    return sanitized or None


def _sanitize_access_group_ids(value: object) -> list[str] | None:
    if not isinstance(value, list):
        return None

    group_ids = [
        group_id
        for group_id in (_string_or_none(raw_value) for raw_value in value)
        if group_id is not None
    ]
    return group_ids or None


def _is_sensitive_key(key: str) -> bool:
    normalized = key.lower()
    return any(part in normalized for part in _SENSITIVE_KEY_PARTS)
