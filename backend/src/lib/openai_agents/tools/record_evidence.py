"""Span-backed evidence-recording tool for document extraction agents."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Optional
from uuid import UUID

from agr_ai_curation_runtime.function_tools import function_tool
from agents.exceptions import ModelBehaviorError
from pydantic import ValidationError
from agr_ai_curation_runtime.document_references import (
    DocumentSelection,
    current_readable_files,
    record_files_shown,
    resolve_selections,
    scoped_document_tool,
)

from src.lib.openai_agents.config import get_record_evidence_preview_chars
from src.lib.document_sources.figure_metadata import (
    PROVIDER_FIGURE_METADATA_SECTION,
    is_provider_figure_subsection,
)
from src.lib.openai_agents.evidence_spans import (
    EvidenceSpan,
    EvidenceSpanResolutionError,
    chunk_table_segments,
    parse_evidence_span_id,
    resolve_evidence_span_id,
)
from src.lib.openai_agents.evidence_summary import (
    build_evidence_record_id,
    evidence_record_status,
    validate_evidence_summary_fields,
)
from src.schemas.domain_envelope import validate_field_path_syntax
from src.schemas.evidence_workspace import EvidenceIntegrityError, project_to_provenance
from src.lib.openai_agents.tools.evidence_workspace import (
    find_active_evidence_record,
    find_evidence_record_in_records,
)
from src.lib.weaviate_client.chunks import get_chunk_by_id

if TYPE_CHECKING:
    from ..guardrails import ToolCallTracker


logger = logging.getLogger(__name__)

# Env-configurable via RECORD_EVIDENCE_PREVIEW_CHARS (default 300); see config.py.
_PREVIEW_CHARS = get_record_evidence_preview_chars()
_SPAN_RETRY_INSTRUCTIONS = (
    "Call read_chunk for the source chunk again and select current sentence "
    "numbers (span_index) from its numbered lines. Do not provide model-authored source text."
)
_SOURCE_REVISION_FIELDS = (
    "verified_quote",
    "span_ids",
    "source_span_ids",
    "source_fragments",
    "document_id",
    "file_id",
    "file_name",
    "chunk_id",
    "chunk_ids",
    "page",
    "section",
    "subsection",
    "figure_reference",
)
_ATTACHMENT_METADATA_FIELDS = (
    "object_id",
    "pending_ref_id",
    "object_ref",
    "envelope_target",
    "envelope_targets",
    "field_path",
    "field_paths",
)
_PRESERVED_METADATA_FIELDS = (
    "agent_note",
    "created_at",
)


@dataclass(frozen=True)
class _ResolvedSpanFragment:
    span: EvidenceSpan
    chunk: dict[str, Any]
    chunk_id: str
    document_id: str
    file_id: str
    file_name: str
    page: int | None
    section: str | None
    subsection: str | None
    figure_reference: str | None
    figure_reference_blocked: bool

    def to_source_fragment(self) -> dict[str, Any]:
        parsed_span = parse_evidence_span_id(self.span.span_id)
        fragment: dict[str, Any] = {
            "span_id": self.span.span_id,
            "chunk_id": self.chunk_id,
            "document_id": self.document_id,
            "file_id": self.file_id,
            "file_name": self.file_name,
            "text": self.span.text,
            "char_start": self.span.char_start,
            "char_end": self.span.char_end,
            "text_hash": parsed_span.text_hash,
            "span_index": self.span.span_index,
            "span_type": self.span.span_type,
            "spanizer_version": self.span.spanizer_version,
        }
        if self.page is not None:
            fragment["page"] = self.page
        if self.section:
            fragment["section"] = self.section
        if self.subsection:
            fragment["subsection"] = self.subsection
        if self.figure_reference:
            fragment["figure_reference"] = self.figure_reference
        return fragment


def _build_preview(chunk_text: str) -> str:
    stripped_text = chunk_text.strip()
    if len(stripped_text) <= _PREVIEW_CHARS:
        return stripped_text

    preview = stripped_text[:_PREVIEW_CHARS].rstrip()
    if len(preview) < len(stripped_text):
        preview = preview.rstrip(" ,;:") + "..."
    return preview


def _first_non_empty(*values: Any) -> str | None:
    for value in values:
        normalized = str(value or "").strip()
        if normalized:
            return normalized
    return None


def _metadata_dict(chunk: dict[str, Any]) -> dict[str, Any]:
    metadata = chunk.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _resolve_chunk_section(chunk: dict[str, Any]) -> str | None:
    metadata = _metadata_dict(chunk)
    return _first_non_empty(
        chunk.get("parent_section"),
        chunk.get("section_title"),
        metadata.get("parent_section"),
        metadata.get("parentSection"),
        metadata.get("section_title"),
        metadata.get("sectionTitle"),
    )


def _resolve_chunk_subsection(chunk: dict[str, Any]) -> str | None:
    metadata = _metadata_dict(chunk)
    return _first_non_empty(
        chunk.get("subsection"),
        metadata.get("subsection"),
        metadata.get("subSection"),
    )


def _coerce_positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None

    try:
        page = int(value)
    except (TypeError, ValueError):
        return None

    return page if page > 0 else None


def _resolve_doc_item_page(item: dict[str, Any]) -> int | None:
    return (
        _coerce_positive_int(item.get("page"))
        or _coerce_positive_int(item.get("page_no"))
        or _coerce_positive_int(item.get("page_number"))
        or _coerce_positive_int(item.get("pageNumber"))
    )


def _resolve_chunk_page(chunk: dict[str, Any]) -> int | None:
    metadata = _metadata_dict(chunk)
    page = (
        _coerce_positive_int(chunk.get("page_number"))
        or _coerce_positive_int(metadata.get("page_number"))
        or _coerce_positive_int(metadata.get("pageNumber"))
    )

    raw_doc_items = chunk.get("doc_items")
    if not isinstance(raw_doc_items, list):
        raw_doc_items = metadata.get("doc_items")
    doc_items = raw_doc_items if isinstance(raw_doc_items, list) else []
    doc_item_pages = [
        resolved_page
        for item in doc_items
        if isinstance(item, dict)
        for resolved_page in [_resolve_doc_item_page(item)]
        if resolved_page is not None
    ]
    doc_item_pages = list(dict.fromkeys(doc_item_pages))

    if not doc_item_pages:
        return page

    if page is not None and page in doc_item_pages:
        return page

    return doc_item_pages[0]


def _resolve_exact_chunk_text(chunk: dict[str, Any]) -> str | None:
    text = chunk.get("text")
    return text if isinstance(text, str) else None


@dataclass(frozen=True)
class _FigureReferenceResolution:
    reference: str | None
    blocked: bool = False


def _resolve_stored_figure_reference(
    chunk: dict[str, Any],
    span: EvidenceSpan,
) -> _FigureReferenceResolution:
    """Resolve only persisted ingestion-time annotations for this exact span."""

    metadata = _metadata_dict(chunk)
    raw_resolution = metadata.get("figure_locator_resolution")
    if not isinstance(raw_resolution, dict) or raw_resolution.get("schema_version") != 1:
        return _FigureReferenceResolution(reference=None)
    if raw_resolution.get("status") != "resolved":
        return _FigureReferenceResolution(reference=None, blocked=True)

    raw_annotations = raw_resolution.get("annotations")
    if not isinstance(raw_annotations, list):
        return _FigureReferenceResolution(reference=None, blocked=True)
    chunk_text = _resolve_exact_chunk_text(chunk)
    if chunk_text is None:
        return _FigureReferenceResolution(reference=None, blocked=True)

    overlapping: list[dict[str, Any]] = []
    for annotation in raw_annotations:
        if not isinstance(annotation, dict):
            return _FigureReferenceResolution(reference=None, blocked=True)
        start = annotation.get("char_start")
        end = annotation.get("char_end")
        annotation_text = annotation.get("text")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or start < 0
            or end <= start
        ):
            return _FigureReferenceResolution(reference=None, blocked=True)
        if (
            not isinstance(annotation_text, str)
            or end > len(chunk_text)
            or chunk_text[start:end] != annotation_text
        ):
            return _FigureReferenceResolution(reference=None, blocked=True)
        if start < span.char_end and span.char_start < end:
            overlapping.append(annotation)

    semantic_reference: str | None = None
    semantic_annotation: dict[str, Any] | None = None
    if overlapping:
        if any(annotation.get("cardinality") != "single" for annotation in overlapping):
            return _FigureReferenceResolution(reference=None, blocked=True)
        references = _unique_non_empty(
            [annotation.get("canonical_reference") for annotation in overlapping]
        )
        if len(references) != 1:
            return _FigureReferenceResolution(reference=None, blocked=True)
        semantic_reference = references[0]
        matching_annotations = [
            annotation
            for annotation in overlapping
            if _first_non_empty(annotation.get("canonical_reference"))
            and str(annotation.get("canonical_reference")).casefold()
            == semantic_reference.casefold()
        ]
        semantic_annotation = matching_annotations[0] if matching_annotations else None

    if not _is_provider_figure_metadata_chunk(chunk):
        return _FigureReferenceResolution(reference=semantic_reference)

    provider_reference = metadata.get("provider_figure_reference")
    if not isinstance(provider_reference, dict):
        return _FigureReferenceResolution(reference=semantic_reference)
    if provider_reference.get("schema_version") != 1:
        return _FigureReferenceResolution(reference=None, blocked=True)
    if provider_reference.get("status") != "single":
        return _FigureReferenceResolution(reference=None, blocked=True)

    provider_canonical = _first_non_empty(
        provider_reference.get("canonical_reference")
    )
    if not provider_canonical:
        return _FigureReferenceResolution(reference=None, blocked=True)
    provider_range_overlap = _provider_semantic_range_overlap(
        provider_reference,
        span,
        chunk_text,
        provider_subsection=(
            _resolve_provider_figure_subsection(chunk)
            if semantic_reference is None
            else None
        ),
    )
    if provider_range_overlap is None:
        return _FigureReferenceResolution(reference=None, blocked=True)
    if semantic_reference is None:
        return _FigureReferenceResolution(
            reference=provider_canonical if provider_range_overlap else None
        )
    if not provider_range_overlap:
        return _FigureReferenceResolution(reference=None, blocked=True)
    if semantic_annotation is None or not _references_compatible(
        semantic_annotation,
        provider_reference,
    ):
        return _FigureReferenceResolution(reference=None, blocked=True)
    return _FigureReferenceResolution(reference=semantic_reference)


def _provider_semantic_range_overlap(
    provider: dict[str, Any],
    span: EvidenceSpan,
    chunk_text: str,
    *,
    provider_subsection: str | None,
) -> bool | None:
    raw_ranges = provider.get("semantic_ranges")
    if not isinstance(raw_ranges, list):
        return None
    overlaps = False
    for raw_range in raw_ranges:
        if not isinstance(raw_range, dict):
            return None
        start = raw_range.get("char_start")
        end = raw_range.get("char_end")
        if (
            not isinstance(start, int)
            or isinstance(start, bool)
            or not isinstance(end, int)
            or isinstance(end, bool)
            or start < 0
            or end <= start
            or end > len(chunk_text)
        ):
            return None
        overlaps = overlaps or (start < span.char_end and span.char_start < end)
    if provider_subsection:
        subsection_start = chunk_text.rfind(provider_subsection)
        if subsection_start >= 0 and span.char_start < subsection_start < span.char_end:
            return False
    return overlaps


def _references_compatible(
    semantic: dict[str, Any],
    provider: dict[str, Any],
) -> bool:
    semantic_kind = _first_non_empty(semantic.get("kind"))
    provider_kind = _first_non_empty(provider.get("kind"))
    semantic_number = _first_non_empty(semantic.get("number"))
    provider_number = _first_non_empty(provider.get("number"))
    if (
        not semantic_kind
        or not provider_kind
        or not semantic_number
        or not provider_number
        or semantic_kind.casefold() != provider_kind.casefold()
        or semantic_number.casefold() != provider_number.casefold()
    ):
        return False

    semantic_supplemental = bool(semantic.get("supplemental")) or semantic_number.upper().startswith("S")
    provider_supplemental = bool(provider.get("supplemental")) or provider_number.upper().startswith("S")
    if semantic_supplemental != provider_supplemental:
        return False

    semantic_panels = _normalized_panels(semantic.get("panels"))
    provider_panels = _normalized_panels(provider.get("panels"))
    return not provider_panels or semantic_panels == provider_panels


def _normalized_panels(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list):
        return ()
    return tuple(str(panel).strip().casefold() for panel in value if str(panel).strip())


def _is_provider_figure_metadata_chunk(chunk: dict[str, Any]) -> bool:
    section = _resolve_chunk_section(chunk)
    subsection = _resolve_chunk_subsection(chunk)
    metadata = _metadata_dict(chunk)
    section_path = chunk.get("section_path") or metadata.get("section_path")
    path_values = section_path if isinstance(section_path, list) else []
    return (
        section == PROVIDER_FIGURE_METADATA_SECTION
        or subsection == PROVIDER_FIGURE_METADATA_SECTION
        or is_provider_figure_subsection(subsection)
        or any(
            title == PROVIDER_FIGURE_METADATA_SECTION
            or is_provider_figure_subsection(title)
            for title in path_values
        )
    )


def _resolve_provider_figure_subsection(chunk: dict[str, Any]) -> str | None:
    subsection = _resolve_chunk_subsection(chunk)
    if is_provider_figure_subsection(subsection):
        return subsection
    metadata = _metadata_dict(chunk)
    section_path = chunk.get("section_path") or metadata.get("section_path")
    path_values = section_path if isinstance(section_path, list) else []
    return next(
        (
            str(title)
            for title in reversed(path_values)
            if is_provider_figure_subsection(title)
        ),
        None,
    )


def _optional_output_string(value: Any) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _build_envelope_target_fields(
    *,
    object_id: Any = None,
    pending_ref_id: Any = None,
    object_type: Any = None,
    field_path: Any = None,
    validation_finding_id: Any = None,
) -> dict[str, Any]:
    target: dict[str, Any] = {}
    normalized_object_id = _optional_output_string(object_id)
    normalized_pending_ref_id = _optional_output_string(pending_ref_id)
    normalized_object_type = _optional_output_string(object_type)
    normalized_field_path = _optional_output_string(field_path)
    normalized_validation_finding_id = _optional_output_string(validation_finding_id)

    if (
        normalized_object_id
        or normalized_pending_ref_id
        or normalized_object_type
        or normalized_validation_finding_id
    ) and not normalized_field_path:
        raise ValueError(
            "field_path is required when evidence target identity is supplied"
        )

    if normalized_object_id:
        target["object_id"] = normalized_object_id
    elif normalized_pending_ref_id:
        target["pending_ref_id"] = normalized_pending_ref_id
    if normalized_object_type:
        target["object_type"] = normalized_object_type
    if normalized_field_path:
        target["field_path"] = validate_field_path_syntax(normalized_field_path)
    if normalized_validation_finding_id:
        target["validation_finding_id"] = normalized_validation_finding_id

    return {"envelope_target": target} if target else {}


def _merge_extra_fields(*field_groups: dict[str, Any]) -> dict[str, Any] | None:
    merged: dict[str, Any] = {}
    for fields in field_groups:
        merged.update(fields)
    return merged or None


def _copy_existing_record_fields(
    payload: dict[str, Any],
    existing_record: dict[str, Any],
    fields: tuple[str, ...],
) -> None:
    for key in fields:
        value = existing_record.get(key)
        if value not in (None, "", []):
            payload[key] = deepcopy(value)


def _project_primary_target_fields(payload: dict[str, Any]) -> None:
    raw_target = payload.get("envelope_target")
    if not isinstance(raw_target, dict) or not raw_target:
        return

    target = {
        key: normalized
        for key in (
            "object_id",
            "pending_ref_id",
            "object_type",
            "field_path",
            "validation_finding_id",
        )
        for normalized in [_optional_output_string(raw_target.get(key))]
        if normalized
    }
    if not target:
        return

    payload["envelope_target"] = target
    payload["envelope_targets"] = [dict(target)]
    if target.get("object_id"):
        payload["object_id"] = target["object_id"]
    if target.get("pending_ref_id"):
        payload["pending_ref_id"] = target["pending_ref_id"]
    if target.get("object_id") or target.get("pending_ref_id"):
        payload["object_ref"] = {
            key: target[key]
            for key in ("object_id", "pending_ref_id")
            if target.get(key)
        }
    if target.get("field_path"):
        payload["field_path"] = target["field_path"]
        payload["field_paths"] = [target["field_path"]]


def _previous_source_snapshot(record: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for key in _SOURCE_REVISION_FIELDS:
        value = record.get(key)
        if value not in (None, "", []):
            snapshot[key] = deepcopy(value)
    return snapshot


def _revision_history_with_previous_source(
    existing_record: dict[str, Any],
) -> list[dict[str, Any]] | None:
    raw_history = existing_record.get("evidence_revision_history")
    history = [
        deepcopy(item)
        for item in raw_history
        if isinstance(item, dict)
    ] if isinstance(raw_history, list) else []

    previous_source = _previous_source_snapshot(existing_record)
    if not previous_source:
        return history or None

    history.append(
        {
            "revision": len(history) + 1,
            "replaced_at": _now_iso(),
            "previous_source": previous_source,
        }
    )
    return history


def _strip_hidden_revision_history(payload: dict[str, Any]) -> dict[str, Any]:
    visible_payload = dict(payload)
    visible_payload.pop("evidence_revision_history", None)
    return visible_payload


def _normalize_span_ids(span_ids: Any) -> tuple[list[str], dict[str, Any] | None]:
    if not isinstance(span_ids, list):
        return [], {
            "failed_span_id": None,
            "failed_span_error": "span_ids must be a non-empty list of span ID strings",
        }

    normalized_span_ids: list[str] = []
    for index, span_id in enumerate(span_ids):
        if not isinstance(span_id, str):
            return [], {
                "failed_span_id": None,
                "failed_span_index": index,
                "failed_span_error": "span_ids must contain only strings",
            }
        normalized = span_id.strip()
        if not normalized:
            return [], {
                "failed_span_id": span_id,
                "failed_span_index": index,
                "failed_span_error": "span_ids must not contain blank values",
            }
        normalized_span_ids.append(normalized)

    if not normalized_span_ids:
        return [], {
            "failed_span_id": None,
            "failed_span_error": "span_ids must contain at least one span ID",
        }
    return normalized_span_ids, None


def _build_span_resolution_error_result(
    *,
    entity: str,
    span_ids: list[str],
    failed_span_id: str | None,
    failed_span_error: str,
    resolution_failure: str,
    failed_span_index: int | None = None,
    chunk_id: str | None = None,
    chunk_text: str | None = None,
    extra_fields: dict[str, Any] | None = None,
    retry_instructions: str | None = _SPAN_RETRY_INSTRUCTIONS,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "span_id": failed_span_id,
        "message": failed_span_error,
        "resolution_failure": resolution_failure,
    }
    if failed_span_index is not None:
        error["span_index"] = failed_span_index
    if chunk_id:
        error["chunk_id"] = chunk_id

    payload: dict[str, Any] = {
        "status": "not_found",
        "entity": entity,
        "span_ids": span_ids,
        "failed_span_id": failed_span_id,
        "failed_span_error": failed_span_error,
        "resolution_failure": resolution_failure,
        "span_resolution_errors": [error],
        "message": (
            f"Evidence span could not be resolved: {failed_span_error}. "
            "The evidence record was not created."
        ),
    }
    if retry_instructions is not None:
        payload["retry_instructions"] = retry_instructions
    if failed_span_index is not None:
        payload["failed_span_index"] = failed_span_index
    if chunk_id:
        payload["chunk_id"] = chunk_id
    if chunk_text:
        payload["chunk_content_preview"] = _build_preview(chunk_text)
    if extra_fields:
        payload.update(extra_fields)
    return payload


def _unique_non_empty(values: list[str | None]) -> list[str]:
    unique: list[str] = []
    seen: set[str] = set()
    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique.append(normalized)
    return unique


def _log_record_evidence_result(
    result: dict[str, Any],
    *,
    document_id: str,
    verification_method: str,
) -> dict[str, Any]:
    logger.info(
        "record_evidence result status=%s method=%s entity=%r chunk_id=%s document=%s "
        "evidence_record_id=%s page=%r section=%r message=%r span_ids=%r "
        "verified_quote_preview=%r chunk_preview=%r",
        result.get("status"),
        verification_method,
        result.get("entity"),
        result.get("chunk_id"),
        document_id[:8],
        result.get("evidence_record_id"),
        result.get("page"),
        result.get("section"),
        result.get("message"),
        result.get("span_ids"),
        _preview_for_log(result.get("verified_quote")),
        _preview_for_log(result.get("chunk_content_preview")),
    )
    return result


def _preview_for_log(value: Any, *, limit: int = 180) -> str:
    text = str(value or "").strip().replace("\n", "\\n")
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "..."


def _create_canonical_evidence_recorder(
    document_id: str,
    user_id: str,
    tracker: Optional["ToolCallTracker"] = None,
    *,
    defer_source_updates: bool = False,
    workspace_records: list[dict[str, Any]] | None = None,
):
    """Verify internal canonical span identities for one document and user."""




    def _target_argument_error(
        *,
        object_id: Any = None,
        pending_ref_id: Any = None,
        object_type: Any = None,
        field_path: Any = None,
        validation_finding_id: Any = None,
    ) -> dict[str, Any] | None:
        normalized_field_path = _optional_output_string(field_path)
        supplied_target = {
            key: value
            for key, value in (
                ("object_id", _optional_output_string(object_id)),
                ("pending_ref_id", _optional_output_string(pending_ref_id)),
                ("object_type", _optional_output_string(object_type)),
                (
                    "validation_finding_id",
                    _optional_output_string(validation_finding_id),
                ),
            )
            if value
        }
        if supplied_target and not normalized_field_path:
            return {
                "status": "forbidden",
                "message": (
                    "record_evidence target arguments require field_path. "
                    "Omit object/pending target arguments to create unattached "
                    "source evidence, or provide field_path to attach the "
                    "evidence to a concrete curatable field."
                ),
                "target_requires_field_path": True,
                "supplied_target": supplied_target,
            }
        if normalized_field_path:
            try:
                validate_field_path_syntax(normalized_field_path)
            except ValueError as exc:
                return {
                    "status": "invalid_arguments",
                    "error_code": "invalid_tool_arguments",
                    "saved": False,
                    "argument_errors": [
                        {
                            "field": "field_path",
                            "message": str(exc),
                        }
                    ],
                    "message": (
                        f"Nothing was saved. Invalid field_path: {exc}. "
                        "Provide a valid dotted/indexed field path or omit field_path."
                    ),
                }
        return None

    async def record_evidence(
        entity: str,
        span_ids: list[str],
        evidence_record_id: str | None = None,
        object_id: str | None = None,
        pending_ref_id: str | None = None,
        field_path: str | None = None,
        object_type: str | None = None,
        validation_finding_id: str | None = None,
    ) -> dict[str, Any]:
        """Internal recorder for already resolved canonical source spans.

        The public adapter resolves issued selections first. This recorder copies exact source text into
        verified_quote, and preserves span provenance. Multiple canonical spans in one
        call form one evidence unit and one evidence record; use separate calls
        for truly disjoint support. Supplying evidence_record_id replaces the
        source quote/provenance on that active-run record while preserving its
        object/field attachments unless new target args are supplied.

        Args:
            entity: Entity or object label this evidence supports.
            span_ids: Canonical span IDs resolved by the public local-selection adapter.
            evidence_record_id: Existing active-run evidence record ID to update in place.
            object_id: Optional stable curatable object ID to attach this evidence to.
            pending_ref_id: Optional pending object/reference ID to attach this evidence to.
            field_path: Concrete domain payload field path supported by this evidence when attaching it at record time.
            object_type: Optional curatable object type.
            validation_finding_id: Optional validation finding this evidence addresses.
        """
        if tracker:
            tracker.record_call("record_evidence")

        normalized_entity = str(entity or "").strip()
        normalized_evidence_record_id = _optional_output_string(evidence_record_id)
        if not normalized_entity:
            return _log_record_evidence_result(
                {
                    "status": "invalid_arguments",
                    "error_code": "invalid_tool_arguments",
                    "saved": False,
                    "entity": normalized_entity,
                    **(
                        {"evidence_record_id": normalized_evidence_record_id}
                        if normalized_evidence_record_id
                        else {}
                    ),
                    "argument_errors": [
                        {
                            "field": "entity",
                            "message": "entity must be a non-empty string.",
                        }
                    ],
                    "message": (
                        "Nothing was saved. Call record_evidence again with a non-empty "
                        "entity label and selections as chunk_index/span_index pairs."
                    ),
                },
                document_id=document_id,
                verification_method="invalid_entity",
            )
        target_argument_error = _target_argument_error(
            object_id=object_id,
            pending_ref_id=pending_ref_id,
            object_type=object_type,
            field_path=field_path,
            validation_finding_id=validation_finding_id,
        )
        if target_argument_error is not None:
            return _log_record_evidence_result(
                {
                    "entity": normalized_entity,
                    **(
                        {"evidence_record_id": normalized_evidence_record_id}
                        if normalized_evidence_record_id
                        else {}
                    ),
                    **target_argument_error,
                },
                document_id=document_id,
                verification_method="evidence_target_arguments",
            )
        normalized_span_ids, span_ids_error = _normalize_span_ids(span_ids)
        envelope_target_fields = _build_envelope_target_fields(
            object_id=object_id,
            pending_ref_id=pending_ref_id,
            object_type=object_type,
            field_path=field_path,
            validation_finding_id=validation_finding_id,
        )
        error_extra_fields = _merge_extra_fields(
            envelope_target_fields,
            (
                {"evidence_record_id": normalized_evidence_record_id}
                if normalized_evidence_record_id
                else {}
            ),
        )
        existing_record: dict[str, Any] | None = None

        if normalized_evidence_record_id:
            if workspace_records is not None:
                existing_record = find_evidence_record_in_records(
                    workspace_records,
                    normalized_evidence_record_id,
                    document_id=document_id,
                )
            else:
                try:
                    existing_record = find_active_evidence_record(
                        normalized_evidence_record_id,
                        document_id=document_id,
                    )
                except RuntimeError:
                    return _log_record_evidence_result(
                        {
                            "status": "forbidden",
                            "entity": normalized_entity,
                            "evidence_record_id": normalized_evidence_record_id,
                            "message": (
                                "Existing evidence updates require an active evidence workspace. "
                                "The evidence record was not updated."
                            ),
                        },
                        document_id=document_id,
                        verification_method="missing_active_workspace",
                    )

            if existing_record is None:
                return _log_record_evidence_result(
                    {
                        "status": "not_found",
                        "entity": normalized_entity,
                        "evidence_record_id": normalized_evidence_record_id,
                        "message": (
                            "Evidence record was not found in the active run workspace. "
                            "The evidence record was not updated."
                        ),
                    },
                    document_id=document_id,
                    verification_method="unknown_evidence_record_id",
                )

            if evidence_record_status(existing_record) == "discarded":
                return _log_record_evidence_result(
                    {
                        "status": "discarded",
                        "entity": normalized_entity,
                        "evidence_record_id": normalized_evidence_record_id,
                        "message": "Discarded evidence cannot be source-updated.",
                    },
                    document_id=document_id,
                    verification_method="discarded_evidence_record_id",
                )

        if span_ids_error is not None:
            return _log_record_evidence_result(
                _build_span_resolution_error_result(
                    entity=normalized_entity,
                    span_ids=normalized_span_ids,
                    resolution_failure="invalid_span_ids",
                    extra_fields=error_extra_fields,
                    **span_ids_error,
                ),
                document_id=document_id,
                verification_method="invalid_span_ids",
            )

        logger.info(
            "Resolving evidence spans for entity '%s' for document %s",
            normalized_entity,
            document_id[:8],
        )

        chunk_ids_by_span_id: dict[str, str] = {}
        for index, span_id in enumerate(normalized_span_ids):
            try:
                parsed = parse_evidence_span_id(span_id)
            except (TypeError, EvidenceSpanResolutionError) as exc:
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=span_id,
                        failed_span_index=index,
                        failed_span_error=f"{exc}. Call read_chunk again for current span IDs.",
                        resolution_failure="invalid_span_id",
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="invalid_span_id",
                )
            try:
                UUID(parsed.chunk_id)
            except (AttributeError, ValueError):
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=span_id,
                        failed_span_index=index,
                        failed_span_error=(
                            "Evidence span chunk ID must be a UUID. "
                            "Call read_chunk again for current span IDs."
                        ),
                        resolution_failure="invalid_chunk_id",
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="invalid_chunk_id",
                )
            chunk_ids_by_span_id[span_id] = parsed.chunk_id

        chunks_by_id: dict[str, dict[str, Any]] = {}
        for chunk_id in dict.fromkeys(chunk_ids_by_span_id.values()):
            try:
                chunk = await get_chunk_by_id(
                    chunk_id=chunk_id,
                    user_id=user_id,
                    document_id=document_id,
                )
            except Exception as exc:
                from agr_ai_curation_runtime.document_errors import DocumentReadError
                raise DocumentReadError("record_evidence") from exc

            if chunk is None:
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=next(
                            span_id
                            for span_id, span_chunk_id in chunk_ids_by_span_id.items()
                            if span_chunk_id == chunk_id
                        ),
                        failed_span_error=(
                            "Chunk referenced by this span ID was not found in the active document"
                        ),
                        resolution_failure="missing_chunk",
                        chunk_id=chunk_id,
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="missing_chunk",
                )

            # A piece is used only while its file is readable in this run.
            if not current_readable_files().contains(chunk.get("chunk_index")):
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=next(
                            span_id
                            for span_id, span_chunk_id in chunk_ids_by_span_id.items()
                            if span_chunk_id == chunk_id
                        ),
                        failed_span_error=(
                            "Chunk referenced by this span ID is not part of a readable file"
                        ),
                        resolution_failure="unreadable_chunk",
                        chunk_id=chunk_id,
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="unreadable_chunk",
                )

            chunks_by_id[chunk_id] = chunk

        fragments: list[_ResolvedSpanFragment] = []
        for index, span_id in enumerate(normalized_span_ids):
            chunk_id = chunk_ids_by_span_id[span_id]
            chunk = chunks_by_id[chunk_id]
            chunk_text = _resolve_exact_chunk_text(chunk)
            if chunk_text is None:
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=span_id,
                        failed_span_index=index,
                        failed_span_error=(
                            "Chunk referenced by this span ID has no exact raw text content"
                        ),
                        resolution_failure="missing_chunk_text",
                        chunk_id=chunk_id,
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="missing_chunk_text",
                )

            # A stored page counts only for a file with real pages (ALL-1460): pieces of
            # provider-converted text keep whatever page they were indexed with.
            page = current_readable_files().file_for(chunk["chunk_index"]).page_of(_resolve_chunk_page(chunk))
            section = _resolve_chunk_section(chunk)
            subsection = _resolve_chunk_subsection(chunk)
            try:
                span = resolve_evidence_span_id(
                    span_id=span_id,
                    chunk_text=chunk_text,
                    expected_chunk_id=chunk_id,
                    page_number=page,
                    section_title=section,
                    table_segments=chunk_table_segments(chunk.get("metadata")),
                )
            except EvidenceSpanResolutionError as exc:
                return _log_record_evidence_result(
                    _build_span_resolution_error_result(
                        entity=normalized_entity,
                        span_ids=normalized_span_ids,
                        failed_span_id=span_id,
                        failed_span_index=index,
                        failed_span_error=f"{exc}. Call read_chunk again for current span IDs.",
                        resolution_failure="stale_span_id",
                        chunk_id=chunk_id,
                        chunk_text=chunk_text,
                        extra_fields=error_extra_fields,
                    ),
                    document_id=document_id,
                    verification_method="stale_span_id",
                )

            figure_resolution = _resolve_stored_figure_reference(chunk, span)
            # The readable file whose piece range holds this piece (checked above).
            source_file = current_readable_files().file_for(chunk["chunk_index"])
            fragments.append(
                _ResolvedSpanFragment(
                    span=span,
                    chunk=chunk,
                    chunk_id=chunk_id,
                    document_id=document_id,
                    file_id=source_file.file_id,
                    file_name=source_file.display_name,
                    page=page,
                    section=section,
                    subsection=subsection,
                    figure_reference=figure_resolution.reference,
                    figure_reference_blocked=figure_resolution.blocked,
                )
            )

        first_fragment = fragments[0]
        other_file_fragment = next(
            (fragment for fragment in fragments if fragment.file_id != first_fragment.file_id),
            None,
        )
        if other_file_fragment is not None:
            # One evidence record names one file. This is a choice the model can
            # correct (one call per file), so it is a refusal returned to the model,
            # not a resolution failure (those end the run in the public tool).
            # The outline's labels: the names the model uses with ``file=`` (two files
            # with the same display name are told apart there as "name (2)").
            readable = current_readable_files()
            labels_by_file_id = {file.file_id: readable.label_of(file) for file in readable.files}
            file_names = [
                labels_by_file_id[file_id]
                for file_id in dict.fromkeys(fragment.file_id for fragment in fragments)
            ]
            return _log_record_evidence_result(
                {
                    "status": "invalid_request",
                    "error_code": "selections_in_several_files",
                    "saved": False,
                    "entity": normalized_entity,
                    "file_names": file_names,
                    "message": (
                        "Nothing was saved. The selected sentences come from more than one "
                        f"file: {', '.join(file_names)}. Record the sentences of each file "
                        "in a separate record_evidence call."
                    ),
                    **(error_extra_fields or {}),
                },
                document_id=document_id,
                verification_method="selections_in_several_files",
            )
        verified_quote = "\n\n".join(fragment.span.text for fragment in fragments)
        chunk_ids = _unique_non_empty([fragment.chunk_id for fragment in fragments])
        figure_references = _unique_non_empty(
            [fragment.figure_reference for fragment in fragments]
        )

        payload: dict[str, Any] = {
            "status": "verified",
            "entity": normalized_entity,
            "span_ids": normalized_span_ids,
            "source_span_ids": normalized_span_ids,
            "verified_quote": verified_quote,
            "document_id": document_id,
            "file_id": first_fragment.file_id,
            "file_name": first_fragment.file_name,
            "chunk_id": first_fragment.chunk_id,
            "chunk_ids": chunk_ids,
            "source_fragments": [
                fragment.to_source_fragment()
                for fragment in fragments
            ],
        }
        payload.update(envelope_target_fields)
        if first_fragment.page is not None:
            payload["page"] = first_fragment.page
        if first_fragment.section:
            payload["section"] = first_fragment.section
        if first_fragment.subsection:
            payload["subsection"] = first_fragment.subsection
        if (
            len(figure_references) == 1
            and not any(fragment.figure_reference_blocked for fragment in fragments)
        ):
            payload["figure_reference"] = figure_references[0]

        _, invalid_summary_fields = validate_evidence_summary_fields(payload)
        if invalid_summary_fields:
            invalid_fields_csv = ",".join(invalid_summary_fields)
            logger.error(
                "Refusing to emit verified record_evidence payload failing summary validation: "
                "invalid_fields=%s has_file_id=%s document=%s",
                invalid_fields_csv,
                bool(str(payload.get("file_id") or "").strip()),
                document_id[:8],
                extra={"sentry_skip_event": True},
            )
            raise EvidenceIntegrityError(
                "Verified record_evidence payload failed summary validation: "
                + invalid_fields_csv
            )

        payload["evidence_record_id"] = (
            normalized_evidence_record_id
            or build_evidence_record_id(
                evidence_record={
                    "entity": normalized_entity,
                    "verified_quote": verified_quote,
                    "page": first_fragment.page,
                    "section": first_fragment.section,
                    "chunk_id": first_fragment.chunk_id,
                    "subsection": first_fragment.subsection,
                    "figure_reference": payload.get("figure_reference"),
                    "source_span_ids": normalized_span_ids,
                }
            )
        )

        if existing_record is not None:
            revision_history = _revision_history_with_previous_source(existing_record)
            if envelope_target_fields:
                _project_primary_target_fields(payload)
            else:
                _copy_existing_record_fields(
                    payload,
                    existing_record,
                    _ATTACHMENT_METADATA_FIELDS,
                )
            _copy_existing_record_fields(
                payload,
                existing_record,
                _PRESERVED_METADATA_FIELDS,
            )
            if revision_history:
                payload["evidence_revision_history"] = revision_history
            payload["updated_at"] = _now_iso()

        canonical_projection_detail: str | None = None
        try:
            project_to_provenance(payload, strict=True)
        except EvidenceIntegrityError as exc:
            cause = exc.__cause__
            if exc.unknown_fields:
                canonical_projection_detail = "unknown_fields"
            elif isinstance(cause, ValidationError):
                failed_fields = sorted(
                    {
                        str(err["loc"][0])
                        for err in cause.errors(include_url=False, include_input=False)
                        if err.get("loc")
                    }
                )
                canonical_projection_detail = ",".join(failed_fields) or "schema_validation"
            else:
                canonical_projection_detail = "canonical_projection"
        if canonical_projection_detail is not None:
            logger.error(
                "Refusing to emit verified record_evidence payload failing canonical projection: "
                "detail=%s document=%s",
                canonical_projection_detail,
                document_id[:8],
                extra={"sentry_skip_event": True},
            )
            raise EvidenceIntegrityError(
                "Verified record_evidence payload failed canonical projection: "
                + canonical_projection_detail
            )

        if existing_record is not None:
            if defer_source_updates:
                from src.lib.openai_agents.document_references import stage_evidence_update
                stage_evidence_update(existing_record, payload)
            else:
                existing_record.clear()
                existing_record.update(payload)

        return _log_record_evidence_result(
            _strip_hidden_revision_history(payload),
            document_id=document_id,
            verification_method="span_ids",
        )

    return record_evidence


def _argument_error_result(context: Any, error: Exception) -> str | None:
    """Return malformed arguments to the model; re-raise every other failure.

    The tool is non-strict, so the model may send arguments its schema rejects.
    That saves nothing and is reported back for a corrected call. Returning
    None makes the SDK re-raise the original exception unchanged, so source-read
    failures (DocumentReadError), cancellation and unexpected errors stay terminal.
    """
    if not isinstance(error, ModelBehaviorError):
        return None
    cause = error.__cause__
    if isinstance(cause, ValidationError):
        problems = [
            {
                "field": ".".join(str(part) for part in issue["loc"]),
                "message": issue["msg"],
            }
            for issue in cause.errors(include_url=False, include_input=False)
        ]
    else:
        problems = [{"field": None, "message": "Arguments must be one JSON object."}]
    return _invalid_arguments_result(problems)


def _invalid_arguments_result(problems: list[dict[str, Any]]) -> str:
    return json.dumps(
        {
            "status": "invalid_arguments",
            "error_code": "invalid_tool_arguments",
            "saved": False,
            "argument_errors": problems,
            "message": (
                "Nothing was saved. Call record_evidence again with entity and "
                "selections as chunk_index/span_index pairs from read_chunk, "
                "read_section or read_subsection."
            ),
        },
        ensure_ascii=False,
    )


def _reject_unknown_arguments(tool: Any) -> Any:
    """Report undeclared top-level arguments instead of ignoring them.

    The non-strict argument model ignores extra keys, so a misspelled
    evidence_record_id would create a second record and a misspelled target
    would save evidence attached to nothing. Nothing runs, including the source
    binding, when a key is unknown. Unparseable JSON goes on to the SDK, whose
    error the failure function reports the same way.
    """
    tool.params_json_schema["additionalProperties"] = False
    declared = frozenset(tool.params_json_schema["properties"])
    invoke = tool.on_invoke_tool

    async def checked(context: Any, arguments: str) -> Any:
        try:
            parsed = json.loads(arguments) if arguments else {}
        except ValueError:
            parsed = None
        unknown = sorted(set(parsed) - declared) if isinstance(parsed, dict) else []
        if unknown:
            return _invalid_arguments_result(
                [{"field": key, "message": "Unknown argument; use only the declared arguments."}
                 for key in unknown]
            )
        return await invoke(context, arguments)

    tool.on_invoke_tool = checked
    return tool


def create_record_evidence_tool(
    document_id: str, user_id: str, tracker=None, *, workspace_records=None,
):
    """The public tool accepts only local selections; canonical IDs stay internal."""
    recorder = _create_canonical_evidence_recorder(
        document_id, user_id, tracker, workspace_records=workspace_records, defer_source_updates=True,
    )

    # Non-strict lets the model omit unused optional targets instead of writing
    # six nulls on every call.
    @function_tool(strict_mode=False, failure_error_function=_argument_error_result)
    async def record_evidence(
        entity: str,
        selections: list[DocumentSelection],
        evidence_record_id: str | None = None,
        object_id: str | None = None,
        pending_ref_id: str | None = None,
        field_path: str | None = None,
        object_type: str | None = None,
        validation_finding_id: str | None = None,
    ) -> dict[str, Any]:
        """Record exact evidence selected from previously read passages.

        Backend verification copies exact source text; do not supply quote text.
        Multiple selections form one evidence record, in the supplied order.
        All selections in one call must come from one file; record each file's sentences in a separate call.
        A needs_source_read response saves nothing: explicitly read the selected
        chunk/span window with read_chunk, then submit issued selections again.
        Supplying evidence_record_id replaces that active record's source while
        retaining attachments unless new target arguments are supplied.

        Args:
            entity: Entity or object label supported by the evidence.
            selections: Non-empty list of chunk_index/span_index pairs from read_chunk, read_section or read_subsection.
            evidence_record_id: Existing active-run record to update in place.
            object_id: Optional curatable object to attach to; requires field_path.
            pending_ref_id: Optional pending target; requires field_path.
            field_path: Field supported by this evidence.
            object_type: Optional target object type.
            validation_finding_id: Optional validation finding being corrected.
        """
        from src.lib.openai_agents.document_references import (
            UnissuedDocumentSelectionError,
            UnreadableDocumentSelectionError,
        )
        try:
            span_ids = await resolve_selections(selections)
        except UnreadableDocumentSelectionError as exc:
            guidance = (
                f"This document has chunks {exc.readable.ranges_text()}. "
                "Read a passage from them and call record_evidence again."
                if exc.readable.files else "The current file selection has no readable files."
            )
            return _log_record_evidence_result(
                {
                    "status": "needs_source_read",
                    "error_code": "unreadable_document_selection",
                    "saved": False,
                    "selection": exc.selection.model_dump(),
                    "message": (
                        f"Nothing was saved. chunk_index {exc.selection.chunk_index} is not part of "
                        f"a file you can read now. {guidance}"
                    ),
                },
                document_id=document_id,
                verification_method="local_selection",
            )
        except UnissuedDocumentSelectionError as exc:
            return _log_record_evidence_result(
                {
                    "status": "needs_source_read",
                    "error_code": "unissued_document_selection",
                    "saved": False,
                    "selection": exc.selection.model_dump(),
                    "message": (
                        "Nothing was saved. Call read_chunk for the selected chunk_index "
                        "and read the window containing the selected span_index. "
                        "Then explicitly call record_evidence again with issued selections."
                    ),
                },
                document_id=document_id,
                verification_method="local_selection",
            )
        result = await recorder(
            entity=entity, span_ids=span_ids, evidence_record_id=evidence_record_id,
            object_id=object_id, pending_ref_id=pending_ref_id, field_path=field_path,
            object_type=object_type, validation_finding_id=validation_finding_id,
        )
        if result.get("resolution_failure"):
            from agr_ai_curation_runtime.document_errors import DocumentReadError
            from src.lib.openai_agents.document_references import DocumentReferenceError
            raise DocumentReadError("record_evidence") from DocumentReferenceError(result["resolution_failure"])
        if result.get("status") == "verified":
            result["selections"] = [selection.model_dump() for selection in selections]
            # The verified quote shows the model this file's text, even when another
            # agent of the conversation read the span (ALL-1460). Written before the
            # evidence takes effect: a new record is kept only from this returned
            # result, and an update is committed only after the call
            # (SourceBinding.commit_updates), so a failed write saves no evidence.
            await record_files_shown([selection.chunk_index for selection in selections])
        return result

    return _reject_unknown_arguments(
        scoped_document_tool(record_evidence, document_id=document_id, user_id=user_id)
    )


__all__ = [
    "create_record_evidence_tool",
]
