import hashlib
import json
import logging
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Dict, List, Literal, Optional, Tuple, get_args, get_origin

from src.schemas.evidence_workspace import evidence_record_page, evidence_record_section

logger = logging.getLogger(__name__)

_NON_RETAINED_COLLECTION_DESCRIPTION_MARKERS = (
    "raw mention",
    "excluded",
    "ambiguous",
    "verified evidence registry",
    "normalization decisions",
)


def coerce_tool_event_dict(value: Any) -> Optional[Dict[str, Any]]:
    """Parse tool event payloads that may be dictionaries or JSON strings."""

    if isinstance(value, dict):
        return value

    if not isinstance(value, str):
        return None

    payload = value.strip()
    if not payload:
        return None

    try:
        parsed = json.loads(payload)
    except json.JSONDecodeError:
        return None

    return parsed if isinstance(parsed, dict) else None


def _coerce_evidence_record_dict(value: Any) -> Optional[Dict[str, Any]]:
    """Coerce evidence-record-like values into plain dictionaries."""

    if isinstance(value, dict):
        return value

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            dumped = model_dump(mode="json")
        except TypeError:
            dumped = model_dump()
        if isinstance(dumped, dict):
            return dumped

    return coerce_tool_event_dict(value)


def _normalize_optional_text(value: Any) -> Optional[str]:
    text = str(value or "").strip()
    return text or None


def evidence_record_status(record_dict: Dict[str, Any]) -> str:
    """Return the normalized active-run evidence workspace status."""

    status = _normalize_optional_text(
        record_dict.get("workspace_status") or record_dict.get("status")
    )
    return status.lower() if status else "active"


def _normalize_unique_string_list(value: Any) -> Optional[List[str]]:
    if not isinstance(value, list):
        return None

    normalized_values: List[str] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, str):
            continue
        normalized = item.strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        normalized_values.append(normalized)
    return normalized_values or None


def _normalize_non_negative_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _normalize_positive_int(value: Any) -> Optional[int]:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _text_hash_from_span_id(span_id: Any) -> Optional[str]:
    text = _normalize_optional_text(span_id)
    if not text:
        return None
    candidate = text.rsplit(":", 1)[-1]
    if len(candidate) == 8 and all(char in "0123456789abcdef" for char in candidate):
        return candidate
    return None


def _normalize_source_fragment(value: Any) -> Optional[Dict[str, Any]]:
    fragment_dict = _coerce_evidence_record_dict(value)
    if not isinstance(fragment_dict, dict):
        return None

    fragment: Dict[str, Any] = {}
    for key in (
        "span_id",
        "chunk_id",
        "document_id",
        "file_id",
        "file_name",
        "text",
        "section",
        "subsection",
        "figure_reference",
        "span_type",
        "spanizer_version",
    ):
        normalized = _normalize_optional_text(fragment_dict.get(key))
        if normalized:
            fragment[key] = normalized

    text_hash = _normalize_optional_text(fragment_dict.get("text_hash")) or _text_hash_from_span_id(
        fragment.get("span_id")
    )
    if text_hash:
        fragment["text_hash"] = text_hash

    for key in ("char_start", "char_end", "span_index"):
        normalized_int = _normalize_non_negative_int(fragment_dict.get(key))
        if normalized_int is not None:
            fragment[key] = normalized_int

    page = _normalize_positive_int(fragment_dict.get("page"))
    if page is not None:
        fragment["page"] = page

    for key in ("anchor", "bbox"):
        value = fragment_dict.get(key)
        if isinstance(value, dict):
            fragment[key] = dict(value)

    bounding_boxes = fragment_dict.get("bounding_boxes")
    if isinstance(bounding_boxes, list):
        normalized_boxes = [dict(item) for item in bounding_boxes if isinstance(item, dict)]
        if normalized_boxes:
            fragment["bounding_boxes"] = normalized_boxes

    return fragment or None


def _normalize_source_fragments(value: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(value, list):
        return None

    fragments = [
        fragment
        for item in value
        for fragment in [_normalize_source_fragment(item)]
        if fragment is not None
    ]
    return fragments or None


def _normalize_evidence_revision_history(value: Any) -> Optional[List[Dict[str, Any]]]:
    if not isinstance(value, list):
        return None

    history = [deepcopy(item) for item in value if isinstance(item, dict)]
    return history or None


def _copy_span_provenance_fields(
    evidence_record: Dict[str, Any],
    record_dict: Dict[str, Any],
) -> None:
    for key in ("document_id", "file_id", "file_name"):
        normalized = _normalize_optional_text(record_dict.get(key))
        if normalized:
            evidence_record[key] = normalized

    chunk_ids = _normalize_unique_string_list(record_dict.get("chunk_ids"))
    if chunk_ids:
        evidence_record["chunk_ids"] = chunk_ids

    source_span_ids = _normalize_unique_string_list(record_dict.get("source_span_ids"))
    if source_span_ids:
        evidence_record["source_span_ids"] = source_span_ids

    source_fragments = _normalize_source_fragments(record_dict.get("source_fragments"))
    if source_fragments:
        evidence_record["source_fragments"] = source_fragments


def _normalize_required_text(value: Any) -> Optional[str]:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def validate_evidence_summary_fields(
    record: Mapping[str, Any],
    *,
    entity_fallback: Optional[str] = None,
    chunk_id_fallback: Optional[str] = None,
) -> tuple[Optional[Dict[str, Any]], tuple[str, ...]]:
    """Validate and extract the core fields shared by record_evidence and summaries.

    Returns ``(core_fields, invalid_field_names)``. ``invalid_field_names`` carries
    only fixed field names so callers can log and report mismatches without leaking
    document or curator content.
    """

    entity_source = record.get("entity")
    if entity_source is None or (isinstance(entity_source, str) and not entity_source.strip()):
        entity_source = entity_fallback
    entity = _normalize_required_text(entity_source)

    chunk_id_source = record.get("chunk_id")
    if chunk_id_source is None or (isinstance(chunk_id_source, str) and not chunk_id_source.strip()):
        chunk_id_source = chunk_id_fallback
    chunk_id = _normalize_required_text(chunk_id_source)

    verified_quote = _normalize_required_text(record.get("verified_quote"))
    section_valid, section = evidence_record_section(record)
    page_valid, page = evidence_record_page(record)

    invalid_fields: List[str] = []
    if not entity:
        invalid_fields.append("entity")
    if not verified_quote:
        invalid_fields.append("verified_quote")
    if not section_valid:
        invalid_fields.append("section")
    if not chunk_id:
        invalid_fields.append("chunk_id")
    if not page_valid:
        invalid_fields.append("page")

    if invalid_fields:
        return None, tuple(invalid_fields)

    return (
        {
            "entity": entity,
            "verified_quote": verified_quote,
            "page": page,
            "section": section,
            "chunk_id": chunk_id,
        },
        (),
    )


def _report_dropped_verified_evidence(
    *,
    source: Literal["tool_summary", "recorded_registry"],
    invalid_fields: tuple[str, ...],
    record: Mapping[str, Any],
    has_input_payload: Optional[bool] = None,
) -> None:
    """Log and report a verified record_evidence payload that failed summary validation.

    Reports only fixed field-status booleans and safe step labels so paper quotes,
    entity names, section titles, and raw identifiers never reach Sentry.
    """

    invalid_fields_csv = ",".join(invalid_fields) or "unknown"
    has_file_id = bool(_normalize_optional_text(record.get("file_id")))
    has_evidence_record_id = bool(_normalize_optional_text(record.get("evidence_record_id")))

    context: Dict[str, Any] = {
        "step": source,
        "invalid_field_count": len(invalid_fields),
        "invalid_entity": "entity" in invalid_fields,
        "invalid_quote": "verified_quote" in invalid_fields,
        "invalid_section": "section" in invalid_fields,
        "invalid_locator_id": "chunk_id" in invalid_fields,
        "invalid_page": "page" in invalid_fields,
        "has_file_id": has_file_id,
        "has_evidence_record_id": has_evidence_record_id,
    }
    if has_input_payload is not None:
        context["has_input_payload"] = has_input_payload

    try:
        from src.lib.observability.runtime import (
            report_runtime_exception,
            sanitized_runtime_error,
        )

        report_runtime_exception(
            sanitized_runtime_error(
                "Verified record_evidence payload failed evidence summary validation"
            ),
            component="evidence_summary",
            operation="verified_evidence_dropped",
            level="error",
            tags={
                "tool_name": "record_evidence",
                "failure_type": "invalid_verified_summary_fields",
            },
            context=context,
            fingerprint=[
                "evidence_summary",
                "verified_evidence_dropped",
                source,
                invalid_fields_csv,
            ],
            include_request=False,
        )
    except Exception:
        pass  # Best-effort diagnostics must not break summary processing.

    logger.error(
        "Dropped verified record_evidence payload failing summary validation: "
        "source=%s invalid_fields=%s has_file_id=%s has_evidence_record_id=%s",
        source,
        invalid_fields_csv,
        has_file_id,
        has_evidence_record_id,
        extra={"sentry_skip_event": True},
    )


def _normalize_evidence_record(
    value: Any,
    *,
    entity_fallback: Optional[str] = None,
    report_recorded_drops: bool = False,
    reported_drop_ids: Optional[set[str]] = None,
) -> Optional[Dict[str, Any]]:
    """Normalize one evidence record and guarantee a stable evidence_record_id."""

    record_dict = _coerce_evidence_record_dict(value)
    if not isinstance(record_dict, dict):
        logger.debug(
            "Dropping evidence record that could not be coerced into a dictionary: value_type=%s",
            type(value).__name__,
        )
        return None

    if evidence_record_status(record_dict) == "discarded":
        return None

    core_fields, invalid_fields = validate_evidence_summary_fields(
        record_dict,
        entity_fallback=entity_fallback,
    )
    if core_fields is None:
        raw_status = str(record_dict.get("status") or "").strip().lower()
        if report_recorded_drops and raw_status in ("", "verified", "active"):
            record_key = _normalize_optional_text(record_dict.get("evidence_record_id"))
            if reported_drop_ids is None or record_key is None or record_key not in reported_drop_ids:
                if reported_drop_ids is not None and record_key is not None:
                    reported_drop_ids.add(record_key)
                _report_dropped_verified_evidence(
                    source="recorded_registry",
                    invalid_fields=invalid_fields,
                    record=record_dict,
                )
        else:
            logger.debug(
                "Dropping malformed evidence record with invalid fields %s",
                ",".join(invalid_fields),
            )
        return None

    evidence_record: Dict[str, Any] = dict(core_fields)

    subsection = str(record_dict.get("subsection") or "").strip()
    if subsection:
        evidence_record["subsection"] = subsection

    figure_reference = str(record_dict.get("figure_reference") or "").strip()
    if figure_reference:
        evidence_record["figure_reference"] = figure_reference

    _copy_span_provenance_fields(evidence_record, record_dict)
    _copy_workspace_metadata_fields(evidence_record, record_dict)

    evidence_record["evidence_record_id"] = build_evidence_record_id(
        record_dict.get("evidence_record_id"),
        evidence_record=evidence_record,
    )

    return evidence_record


def _copy_workspace_metadata_fields(
    evidence_record: Dict[str, Any],
    record_dict: Dict[str, Any],
) -> None:
    for key in ("object_id", "pending_ref_id", "field_path", "agent_note"):
        normalized = _normalize_optional_text(record_dict.get(key))
        if normalized:
            evidence_record[key] = normalized

    object_ref = record_dict.get("object_ref")
    if isinstance(object_ref, dict):
        normalized_object_ref = {
            key: normalized
            for key in ("object_id", "pending_ref_id")
            for normalized in [_normalize_optional_text(object_ref.get(key))]
            if normalized
        }
        if normalized_object_ref:
            evidence_record["object_ref"] = normalized_object_ref

    envelope_targets = _normalize_evidence_targets(record_dict)
    if envelope_targets:
        evidence_record["envelope_target"] = envelope_targets[0]
        evidence_record["envelope_targets"] = envelope_targets
        for key in ("object_id", "pending_ref_id", "field_path"):
            if key not in evidence_record:
                normalized = _normalize_optional_text(envelope_targets[0].get(key))
                if normalized:
                    evidence_record[key] = normalized

    field_paths = _normalize_unique_string_list(record_dict.get("field_paths"))
    if field_paths:
        evidence_record["field_paths"] = field_paths
    elif evidence_record.get("field_path"):
        evidence_record["field_paths"] = [evidence_record["field_path"]]

    revision_history = _normalize_evidence_revision_history(
        record_dict.get("evidence_revision_history")
    )
    if revision_history:
        evidence_record["evidence_revision_history"] = revision_history

    # KANBAN-1775 note: do NOT copy lifecycle state (status, workspace_status,
    # discard_reason, discarded_at, updated_at, created_at) here. The record
    # this builds is canonical output: it flows through
    # canonicalize_structured_result_payload into DomainEnvelopeExtractionResult,
    # which forbids exactly those keys. Adding them reintroduces the KANBAN-1773
    # leak from the other side. Lifecycle state has to live on a workspace
    # wrapper that canonical output projects away, which is the typed-workspace
    # work, not a wider whitelist here.


def _normalize_evidence_targets(record_dict: Dict[str, Any]) -> list[dict[str, str]]:
    targets: list[dict[str, str]] = []

    def append_target(raw_target: Any) -> None:
        if not isinstance(raw_target, dict):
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
            for normalized in [_normalize_optional_text(raw_target.get(key))]
            if normalized
        }
        if target and target not in targets:
            targets.append(target)

    append_target(record_dict.get("envelope_target"))
    raw_targets = record_dict.get("envelope_targets")
    if isinstance(raw_targets, list):
        for raw_target in raw_targets:
            append_target(raw_target)
    return targets


def build_evidence_record_id(
    existing_id: Any = None,
    *,
    evidence_record: Optional[Dict[str, Any]] = None,
) -> str:
    """Return a stable evidence record ID, preferring an existing valid ID."""

    normalized_existing = str(existing_id or "").strip()
    if normalized_existing:
        return normalized_existing

    if not isinstance(evidence_record, dict):
        raise ValueError("evidence_record is required when existing_id is empty")

    canonical_blob = json.dumps(
        [
            str(evidence_record.get("entity") or "").strip(),
            str(evidence_record.get("verified_quote") or "").strip(),
            evidence_record.get("page"),
            str(evidence_record.get("section") or "").strip(),
            str(evidence_record.get("chunk_id") or "").strip(),
            str(evidence_record.get("subsection") or "").strip(),
            str(evidence_record.get("figure_reference") or "").strip(),
            [str(value).strip() for value in evidence_record.get("source_span_ids") or []],
        ],
        ensure_ascii=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha1(canonical_blob.encode("utf-8")).hexdigest()[:16]
    return f"evidence-{digest}"


def _merge_unique_strings(*values: Any) -> List[str]:
    """Merge string values/lists while preserving first-seen order."""

    merged: List[str] = []
    seen: set[str] = set()

    def _append(candidate: Any) -> None:
        text = str(candidate or "").strip()
        if not text:
            return
        key = text.casefold()
        if key in seen:
            return
        seen.add(key)
        merged.append(text)

    for value in values:
        if isinstance(value, list):
            for item in value:
                _append(item)
            continue
        _append(value)

    return merged


def _merge_unique_reference_ids(*values: Any) -> List[str]:
    """Merge evidence record IDs while preserving first-seen order."""

    merged: List[str] = []
    seen: set[str] = set()

    for value in values:
        if isinstance(value, list):
            candidates = value
        else:
            candidates = [value]

        for candidate in candidates:
            text = str(candidate or "").strip()
            if not text or text in seen:
                continue
            seen.add(text)
            merged.append(text)

    return merged


def _normalized_identity_key(
    record_dict: Dict[str, Any],
    *,
    allow_label_fallback: bool,
) -> Optional[str]:
    """Build a deterministic grouping key for retained normalized records."""

    normalized_id = str(record_dict.get("normalized_id") or "").strip()
    if normalized_id:
        return f"id:{normalized_id.casefold()}"

    if not allow_label_fallback:
        return None

    label = str(record_dict.get("label") or "").strip()
    if not label:
        return None

    entity_type = str(record_dict.get("entity_type") or "").strip().casefold()
    return f"label:{entity_type}:{label.casefold()}"


def _normalized_label_candidates(record_dict: Dict[str, Any]) -> List[str]:
    """Return preferred normalized labels exposed by a retained record."""

    candidates: List[str] = []

    for key, value in record_dict.items():
        if key == "normalized_id" or not key.startswith("normalized_"):
            continue
        text = str(value or "").strip()
        if text:
            candidates.append(text)

    label = str(record_dict.get("label") or "").strip()
    if label:
        candidates.append(label)

    mention = str(record_dict.get("mention") or "").strip()
    if mention:
        candidates.append(mention)

    return _merge_unique_strings(candidates)


def _collect_preferred_labels(payload: Dict[str, Any]) -> Dict[str, str]:
    """Collect stable display labels for normalized identities across the payload."""

    preferred_labels: Dict[str, str] = {}

    for value in payload.values():
        if not isinstance(value, list):
            continue

        for item in value:
            item_dict = _coerce_evidence_record_dict(item)
            if not isinstance(item_dict, dict):
                continue

            identity_key = _normalized_identity_key(
                item_dict,
                allow_label_fallback=False,
            )
            if not identity_key or identity_key in preferred_labels:
                continue

            label_candidates = _normalized_label_candidates(item_dict)
            if label_candidates:
                preferred_labels[identity_key] = label_candidates[0]

    return preferred_labels


def _metadata_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    metadata = payload.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def _extraction_metadata_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    metadata = _metadata_payload(payload).get("extraction_metadata")
    return metadata if isinstance(metadata, dict) else {}


def _evidence_record_key(record: Dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("entity"),
        record.get("verified_quote"),
        record.get("page"),
        record.get("section"),
        record.get("chunk_id"),
        record.get("subsection"),
        record.get("figure_reference"),
        tuple(record.get("source_span_ids") or ()),
    )


def _evidence_locator_key(record: Dict[str, Any]) -> tuple[Any, ...]:
    return (
        record.get("verified_quote"),
        record.get("page"),
        record.get("section"),
        record.get("chunk_id"),
        record.get("subsection"),
        record.get("figure_reference"),
    )


# Provenance only record_evidence writes (ALL-1460). A record in a model's
# structured output can never create or change these on a recorded record.
_RECORDED_PROVENANCE_FIELDS = (
    "verified_quote", "page", "section", "subsection", "figure_reference", "document_id",
    "file_id", "file_name", "chunk_id", "chunk_ids", "source_span_ids", "source_fragments",
)


def _model_copy_of_recorded(recorded: Dict[str, Any], copy: Dict[str, Any]) -> Dict[str, Any]:
    """A model-written copy of a recorded record: recorded provenance, the copy's other fields."""

    kept = {key: value for key, value in copy.items() if key not in _RECORDED_PROVENANCE_FIELDS}
    kept.update({key: recorded[key] for key in _RECORDED_PROVENANCE_FIELDS if key in recorded})
    return kept


def _names_a_file(record: Dict[str, Any]) -> bool:
    if record.get("file_id") or record.get("file_name"):
        return True
    return any(
        isinstance(fragment, dict) and (fragment.get("file_id") or fragment.get("file_name"))
        for fragment in record.get("source_fragments") or []
    )


class _EvidenceRegistry:
    """Canonical evidence registry keyed by stable tool-verified record IDs."""

    def __init__(self) -> None:
        self._records: List[Dict[str, Any]] = []
        self._records_by_id: Dict[str, Dict[str, Any]] = {}
        self._id_by_exact_key: Dict[tuple[Any, ...], str] = {}
        self._ids_by_locator_key: Dict[tuple[Any, ...], List[str]] = {}
        self._canonical_id_by_input_id: Dict[str, str] = {}
        self._recorded_ids: set[str] = set()
        # Model-written records dropped for naming a file they were never recorded in.
        self.dropped: List[Dict[str, Any]] = []

    def _forget_indexes_for_record(self, evidence_record_id: str, record: Dict[str, Any]) -> None:
        exact_key = _evidence_record_key(record)
        if self._id_by_exact_key.get(exact_key) == evidence_record_id:
            self._id_by_exact_key.pop(exact_key, None)

        locator_key = _evidence_locator_key(record)
        locator_ids = self._ids_by_locator_key.get(locator_key)
        if locator_ids:
            self._ids_by_locator_key[locator_key] = [
                locator_id for locator_id in locator_ids if locator_id != evidence_record_id
            ]
            if not self._ids_by_locator_key[locator_key]:
                self._ids_by_locator_key.pop(locator_key, None)

    def _index_record(self, evidence_record_id: str, record: Dict[str, Any]) -> None:
        exact_key = _evidence_record_key(record)
        locator_key = _evidence_locator_key(record)
        self._records_by_id[evidence_record_id] = record
        self._id_by_exact_key[exact_key] = evidence_record_id
        locator_ids = self._ids_by_locator_key.setdefault(locator_key, [])
        if evidence_record_id not in locator_ids:
            locator_ids.append(evidence_record_id)
        self._canonical_id_by_input_id[evidence_record_id] = evidence_record_id

    def _replace_record_by_id(
        self,
        evidence_record_id: str,
        normalized_record: Dict[str, Any],
    ) -> str:
        existing_record = self._records_by_id[evidence_record_id]
        if (
            "evidence_revision_history" not in normalized_record
            and existing_record.get("evidence_revision_history")
        ):
            normalized_record = dict(normalized_record)
            normalized_record["evidence_revision_history"] = deepcopy(
                existing_record["evidence_revision_history"]
            )

        self._forget_indexes_for_record(evidence_record_id, existing_record)
        for index, record in enumerate(self._records):
            if str(record.get("evidence_record_id") or "") == evidence_record_id:
                self._records[index] = normalized_record
                break
        else:
            self._records.append(normalized_record)
        self._index_record(evidence_record_id, normalized_record)
        return evidence_record_id

    def add_recorded(
        self,
        values: Any,
        *,
        report_recorded_drops: bool = True,
        reported_drop_ids: Optional[set[str]] = None,
    ) -> None:
        """Add record_evidence output; later recordings of an ID replace earlier ones."""

        for evidence_record_id in self.add_many(
            values,
            report_recorded_drops=report_recorded_drops,
            reported_drop_ids=reported_drop_ids,
        ):
            self._recorded_ids.add(evidence_record_id)

    def add_model_written(
        self,
        values: Any,
        *,
        entity_fallback: Optional[str] = None,
        allow_locator_fallback: bool = False,
    ) -> List[str]:
        """Add records a model wrote in its structured output (ALL-1460).

        A copy of a recorded record (same ID, or another ID whose quote and place
        match a recording exactly or, where allowed, by locator) keeps the recorded
        provenance. A record that matches no recording may not name a file: only
        record_evidence attributes evidence to a file, so it is dropped and listed
        in ``dropped`` (IDs and a code only).
        """

        if not isinstance(values, list):
            return []
        added_ids: List[str] = []
        for value in values:
            record = _coerce_evidence_record_dict(value)
            if not isinstance(record, dict):
                continue
            evidence_record_id = str(record.get("evidence_record_id") or "").strip()
            if evidence_record_id in self._recorded_ids:
                recorded = self._records_by_id[evidence_record_id]
                added_ids.append(
                    self._replace_record_by_id(
                        evidence_record_id, _model_copy_of_recorded(recorded, record),
                    )
                )
                continue
            recorded_id = self._recorded_match(
                record,
                entity_fallback=entity_fallback,
                allow_locator_fallback=allow_locator_fallback,
            )
            if recorded_id is not None:
                if evidence_record_id:
                    self._canonical_id_by_input_id[evidence_record_id] = recorded_id
                added_ids.append(recorded_id)
                continue
            if _names_a_file(record):
                self.dropped.append(
                    {"evidence_record_id": evidence_record_id or None, "code": "unrecorded_file_evidence"}
                )
                logger.warning(
                    "Dropped a model-written evidence record that names a file but was never "
                    "recorded: evidence_record_id=%s",
                    evidence_record_id or None,
                )
                continue
            added_id = self.add(
                value,
                entity_fallback=entity_fallback,
                allow_locator_fallback=allow_locator_fallback,
            )
            if added_id:
                added_ids.append(added_id)
        return added_ids

    def _recorded_match(
        self,
        record: Dict[str, Any],
        *,
        entity_fallback: Optional[str],
        allow_locator_fallback: bool,
    ) -> Optional[str]:
        """The recording this model-written record copies, by quote and place (never the file)."""

        normalized = _normalize_evidence_record(record, entity_fallback=entity_fallback)
        if normalized is None:
            return None
        exact_id = self._id_by_exact_key.get(_evidence_record_key(normalized))
        if exact_id in self._recorded_ids:
            return exact_id
        if allow_locator_fallback:
            locator_ids = [
                locator_id
                for locator_id in self._ids_by_locator_key.get(_evidence_locator_key(normalized), [])
                if locator_id in self._recorded_ids
            ]
            if len(locator_ids) == 1:
                return locator_ids[0]
        return None

    def add_many(
        self,
        values: Any,
        *,
        entity_fallback: Optional[str] = None,
        allow_locator_fallback: bool = False,
        report_recorded_drops: bool = False,
        reported_drop_ids: Optional[set[str]] = None,
    ) -> List[str]:
        if not isinstance(values, list):
            return []

        added_ids: List[str] = []
        for value in values:
            evidence_record_id = self.add(
                value,
                entity_fallback=entity_fallback,
                allow_locator_fallback=allow_locator_fallback,
                report_recorded_drops=report_recorded_drops,
                reported_drop_ids=reported_drop_ids,
            )
            if evidence_record_id:
                added_ids.append(evidence_record_id)
        return added_ids

    def add(
        self,
        value: Any,
        *,
        entity_fallback: Optional[str] = None,
        allow_locator_fallback: bool = False,
        report_recorded_drops: bool = False,
        reported_drop_ids: Optional[set[str]] = None,
    ) -> Optional[str]:
        normalized_record = _normalize_evidence_record(
            value,
            entity_fallback=entity_fallback,
            report_recorded_drops=report_recorded_drops,
            reported_drop_ids=reported_drop_ids,
        )
        if normalized_record is None:
            return None

        evidence_record_id = str(normalized_record["evidence_record_id"])
        if evidence_record_id in self._records_by_id:
            return self._replace_record_by_id(evidence_record_id, normalized_record)

        exact_key = _evidence_record_key(normalized_record)
        existing_id = self._id_by_exact_key.get(exact_key)
        if existing_id:
            self._canonical_id_by_input_id[str(normalized_record["evidence_record_id"])] = existing_id
            return existing_id

        locator_key = _evidence_locator_key(normalized_record)
        locator_ids = self._ids_by_locator_key.get(locator_key, [])
        if allow_locator_fallback and len(locator_ids) == 1:
            self._canonical_id_by_input_id[str(normalized_record["evidence_record_id"])] = locator_ids[0]
            return locator_ids[0]

        self._records.append(normalized_record)
        self._index_record(evidence_record_id, normalized_record)
        return evidence_record_id

    def records(self) -> List[Dict[str, Any]]:
        return list(self._records)

    def canonicalize_reference_ids(self, values: Any) -> List[str]:
        reference_ids = _merge_unique_reference_ids(values)
        return _merge_unique_reference_ids(
            [
                self._canonical_id_by_input_id.get(reference_id, reference_id)
                for reference_id in reference_ids
            ]
        )


def _consolidate_items(
    items: Any,
    *,
    preferred_labels: Dict[str, str],
) -> List[Dict[str, Any]]:
    """Collapse retained items that resolve to the same normalized identity."""

    if not isinstance(items, list):
        return []

    consolidated: List[Dict[str, Any]] = []
    grouped_indexes: Dict[str, int] = {}

    for item in items:
        item_dict = _coerce_evidence_record_dict(item)
        if not isinstance(item_dict, dict):
            continue

        identity_key = _normalized_identity_key(
            item_dict,
            allow_label_fallback=True,
        )
        if not identity_key:
            consolidated.append(item_dict)
            continue

        display_label = (
            preferred_labels.get(identity_key)
            or str(item_dict.get("label") or "").strip()
        )

        if identity_key not in grouped_indexes:
            merged_item = dict(item_dict)
            merged_item["label"] = display_label
            merged_item["source_mentions"] = _merge_unique_strings(
                item_dict.get("source_mentions"),
                item_dict.get("label"),
            )
            merged_item["evidence_record_ids"] = _merge_unique_reference_ids(
                item_dict.get("evidence_record_ids"),
            )
            grouped_indexes[identity_key] = len(consolidated)
            consolidated.append(merged_item)
            continue

        existing_index = grouped_indexes[identity_key]
        merged_item = dict(consolidated[existing_index])
        merged_item["label"] = display_label
        merged_item["source_mentions"] = _merge_unique_strings(
            merged_item.get("source_mentions"),
            item_dict.get("source_mentions"),
            item_dict.get("label"),
        )
        merged_item["evidence_record_ids"] = _merge_unique_reference_ids(
            merged_item.get("evidence_record_ids"),
            item_dict.get("evidence_record_ids"),
        )
        consolidated[existing_index] = merged_item

    return consolidated


def _merge_retained_record(
    existing_record: Dict[str, Any],
    incoming_record: Dict[str, Any],
    *,
    preferred_label: Optional[str],
) -> Dict[str, Any]:
    """Merge duplicate retained normalized records without guessing new identities."""

    merged_record = dict(existing_record)

    for key, incoming_value in incoming_record.items():
        if key == "evidence":
            continue
        if key == "confidence":
            ranking = {"low": 0, "medium": 1, "high": 2}
            current_value = str(merged_record.get(key) or "").strip().lower()
            candidate_value = str(incoming_value or "").strip().lower()
            if ranking.get(candidate_value, -1) > ranking.get(current_value, -1):
                merged_record[key] = incoming_value
            continue

        current_value = merged_record.get(key)
        if current_value in (None, "", []):
            merged_record[key] = incoming_value

    if isinstance(merged_record.get("source_mentions"), list) or isinstance(incoming_record.get("source_mentions"), list):
        merged_record["source_mentions"] = _merge_unique_strings(
            merged_record.get("source_mentions"),
            incoming_record.get("source_mentions"),
            merged_record.get("label"),
            incoming_record.get("label"),
        )

    merged_record["evidence_record_ids"] = _merge_unique_reference_ids(
        merged_record.get("evidence_record_ids"),
        incoming_record.get("evidence_record_ids"),
    )

    if preferred_label and "label" in merged_record:
        merged_record["label"] = preferred_label

    return merged_record


def _consolidate_retained_normalized_list(
    value: Any,
    *,
    preferred_labels: Dict[str, str],
) -> Optional[List[Dict[str, Any]]]:
    """Collapse duplicate retained records when they share a normalized identity."""

    if not isinstance(value, list):
        return None

    consolidated: List[Dict[str, Any]] = []
    grouped_indexes: Dict[str, int] = {}
    saw_normalized_identity = False

    for item in value:
        item_dict = _coerce_evidence_record_dict(item)
        if not isinstance(item_dict, dict):
            return None

        identity_key = _normalized_identity_key(
            item_dict,
            allow_label_fallback=False,
        )
        if not identity_key:
            consolidated.append(item_dict)
            continue

        saw_normalized_identity = True
        preferred_label = preferred_labels.get(identity_key)
        if identity_key not in grouped_indexes:
            merged_item = dict(item_dict)
            if preferred_label and "label" in merged_item:
                merged_item["label"] = preferred_label
            grouped_indexes[identity_key] = len(consolidated)
            consolidated.append(merged_item)
            continue

        existing_index = grouped_indexes[identity_key]
        consolidated[existing_index] = _merge_retained_record(
            consolidated[existing_index],
            item_dict,
            preferred_label=preferred_label,
        )

    if not saw_normalized_identity:
        return None

    return consolidated


def build_record_evidence_summary_record(
    *,
    tool_name: str,
    tool_input: Any,
    tool_output: Any,
    report_drops: bool = True,
) -> Optional[Dict[str, Any]]:
    """Build a normalized evidence summary record from a record_evidence tool event."""

    if tool_name != "record_evidence":
        return None

    output_payload = coerce_tool_event_dict(tool_output)
    input_payload = coerce_tool_event_dict(tool_input)

    if output_payload is None:
        logger.debug(
            "Skipping record_evidence summary event with non-mapping output payload: output_type=%s",
            type(tool_output).__name__,
        )
        return None

    if str(output_payload.get("status") or "").strip().lower() != "verified":
        return None

    core_fields, invalid_fields = validate_evidence_summary_fields(
        output_payload,
        entity_fallback=input_payload.get("entity") if input_payload is not None else None,
        chunk_id_fallback=input_payload.get("chunk_id") if input_payload is not None else None,
    )
    if core_fields is None:
        if report_drops:
            _report_dropped_verified_evidence(
                source="tool_summary",
                invalid_fields=invalid_fields,
                record=output_payload,
                has_input_payload=input_payload is not None,
            )
        else:
            logger.debug(
                "Skipping verified record_evidence summary projection with invalid fields %s "
                "(already owned by runner)",
                ",".join(invalid_fields),
            )
        return None

    evidence_record: Dict[str, Any] = dict(core_fields)

    subsection = str(output_payload.get("subsection") or "").strip()
    if subsection:
        evidence_record["subsection"] = subsection

    figure_reference = str(output_payload.get("figure_reference") or "").strip()
    if figure_reference:
        evidence_record["figure_reference"] = figure_reference

    _copy_span_provenance_fields(evidence_record, output_payload)
    _copy_workspace_metadata_fields(evidence_record, output_payload)

    evidence_record["evidence_record_id"] = build_evidence_record_id(
        output_payload.get("evidence_record_id"),
        evidence_record=evidence_record,
    )

    return evidence_record


def normalize_evidence_records(value: Any) -> List[Dict[str, Any]]:
    """Parse and normalize a value containing evidence records."""

    if not isinstance(value, list):
        return []

    evidence_records: List[Dict[str, Any]] = []

    for record in value:
        evidence_record = _normalize_evidence_record(record)
        if evidence_record is not None:
            evidence_records.append(evidence_record)

    return evidence_records


def _candidate_entity_fallback(record_dict: Dict[str, Any]) -> Optional[str]:
    for source in (record_dict, record_dict.get("payload")):
        if not isinstance(source, dict):
            continue
        for key in ("entity", "label", "mention", "normalized_symbol", "normalized_label"):
            candidate = str(source.get(key) or "").strip()
            if candidate:
                return candidate

        mention = source.get("mention")
        if isinstance(mention, dict):
            for key in ("text", "normalized_hint", "label"):
                candidate = str(mention.get(key) or "").strip()
                if candidate:
                    return candidate

    source_mentions = record_dict.get("source_mentions")
    if isinstance(source_mentions, list):
        for candidate in source_mentions:
            text = str(candidate or "").strip()
            if text:
                return text

    return None


def _payload_evidence_record_ids(record_dict: Dict[str, Any]) -> List[str]:
    """Return evidence IDs carried inside a curatable object's payload."""

    payload = record_dict.get("payload")
    if not isinstance(payload, dict):
        return []

    return _merge_unique_reference_ids(
        payload.get("evidence_record_ids"),
        payload.get("evidence_record_id"),
    )


def _is_curatable_object_like_record(record_dict: Dict[str, Any]) -> bool:
    return bool(
        record_dict.get("object_type")
        or record_dict.get("pending_ref_id")
        or record_dict.get("object_id")
        or record_dict.get("model_ref")
    )


def _canonicalize_nested_evidence_references(
    value: Any,
    *,
    registry: _EvidenceRegistry,
    payload_evidence: str,
    top_level: bool = False,
) -> Any:
    """Replace legacy inline evidence blobs with evidence_record_ids recursively."""

    if isinstance(value, list):
        return [
            _canonicalize_nested_evidence_references(
                item, registry=registry, payload_evidence=payload_evidence,
            )
            for item in value
        ]

    record_dict = _coerce_evidence_record_dict(value)
    if not isinstance(record_dict, dict):
        return value

    canonical_record: Dict[str, Any] = {}
    for key, nested_value in record_dict.items():
        if key in {"evidence", "evidence_record_ids"}:
            continue
        if top_level and key == "evidence_records":
            continue
        canonical_record[key] = _canonicalize_nested_evidence_references(
            nested_value,
            registry=registry,
            payload_evidence=payload_evidence,
        )

    evidence_record_ids = registry.canonicalize_reference_ids(record_dict.get("evidence_record_ids"))
    if _is_curatable_object_like_record(record_dict):
        evidence_record_ids = _merge_unique_reference_ids(
            evidence_record_ids,
            registry.canonicalize_reference_ids(_payload_evidence_record_ids(record_dict)),
        )
    legacy_evidence = record_dict.get("evidence")
    if isinstance(legacy_evidence, list):
        evidence_record_ids = _merge_unique_reference_ids(
            evidence_record_ids,
            (registry.add_model_written if payload_evidence == "model_written" else registry.add_many)(
                legacy_evidence,
                entity_fallback=_candidate_entity_fallback(record_dict),
                allow_locator_fallback=True,
            ),
        )

    if (
        "evidence_record_ids" in record_dict
        or isinstance(legacy_evidence, list)
        or (
            _is_curatable_object_like_record(record_dict)
            and _payload_evidence_record_ids(record_dict)
        )
    ):
        canonical_record["evidence_record_ids"] = evidence_record_ids

    return canonical_record


def _retained_evidence_record_ids(payload: Dict[str, Any]) -> List[str]:
    """Return evidence IDs referenced by retained extraction findings."""

    evidence_record_ids: List[str] = []
    for _, records in _structured_result_retained_collections(payload):
        for record in records:
            evidence_record_ids = _merge_unique_reference_ids(
                evidence_record_ids,
                record.get("evidence_record_ids"),
                _payload_evidence_record_ids(record),
            )
    return evidence_record_ids


def _should_prune_empty_retained_evidence(payload: Dict[str, Any]) -> bool:
    """Whether an empty retained evidence ID set should explicitly prune live evidence."""

    if isinstance(payload.get("extracted_objects"), list) or isinstance(
        payload.get("curatable_objects"), list
    ):
        return True

    items = payload.get("items")
    if isinstance(items, list):
        if not items:
            return True
        return any(
            isinstance(item, dict) and "evidence_record_ids" in item
            for item in items
        )
    return False


def _prune_unreferenced_evidence_records(
    payload: Dict[str, Any],
    *,
    prune_when_empty: bool | None = None,
) -> Dict[str, Any]:
    """Drop live evidence records that are not referenced by retained findings."""

    retained_ids = set(_retained_evidence_record_ids(payload))
    should_prune_empty = (
        _should_prune_empty_retained_evidence(payload)
        if prune_when_empty is None
        else prune_when_empty
    )
    if not retained_ids and not should_prune_empty:
        return payload

    def _filtered(records_value: Any) -> Any:
        evidence_records = normalize_evidence_records(records_value)
        if not evidence_records:
            return records_value
        return [
            record
            for record in evidence_records
            if str(record.get("evidence_record_id") or "") in retained_ids
        ]

    canonical_payload = dict(payload)
    if "evidence_records" in canonical_payload:
        canonical_payload["evidence_records"] = _filtered(
            canonical_payload.get("evidence_records")
        )

    metadata = canonical_payload.get("metadata")
    if isinstance(metadata, dict):
        metadata = dict(metadata)
        if "evidence_records" in metadata:
            metadata["evidence_records"] = _filtered(metadata.get("evidence_records"))

        extraction_metadata = metadata.get("extraction_metadata")
        if isinstance(extraction_metadata, dict):
            extraction_metadata = dict(extraction_metadata)
            if "evidence_records" in extraction_metadata:
                extraction_metadata["evidence_records"] = _filtered(
                    extraction_metadata.get("evidence_records")
                )
            metadata["extraction_metadata"] = extraction_metadata

        canonical_payload["metadata"] = metadata

    return canonical_payload


def _record_dropped_evidence(dropped: List[Dict[str, Any]]) -> None:
    """Record dropped model-written evidence as a trace event TraceReview shows (IDs and codes only)."""

    from src.lib.openai_agents.extraction_trace_events import write_extraction_trace_event

    write_extraction_trace_event(
        event_type=DROPPED_EVIDENCE_TRACE_EVENT,
        output_summary={"dropped_evidence_records": list(dropped), "count": len(dropped)},
    )


DROPPED_EVIDENCE_TRACE_EVENT = "evidence.unrecorded_records_dropped"


def canonicalize_structured_result_payload(
    value: Any,
    *,
    preferred_evidence_records: Any = None,
    payload_evidence: Literal["model_written", "persisted"],
    report_recorded_drops: bool = True,
    reported_drop_ids: Optional[set[str]] = None,
) -> Any:
    """Collapse duplicate retained normalized items in structured extraction payloads.

    ``preferred_evidence_records`` are record_evidence output. ``payload_evidence``
    says who wrote the payload's own evidence records: a model's structured output
    (``model_written``: they can never change recorded provenance or attribute a
    file) or a persisted, already canonical result (``persisted``).
    """

    payload = _coerce_evidence_record_dict(value)
    if not isinstance(payload, dict):
        return value

    preferred_labels = _collect_preferred_labels(payload)
    registry = _EvidenceRegistry()
    registry.add_recorded(
        preferred_evidence_records,
        report_recorded_drops=report_recorded_drops,
        reported_drop_ids=reported_drop_ids,
    )
    payload_record_lists = (
        payload.get("evidence_records"),
        _metadata_payload(payload).get("evidence_records"),
        _extraction_metadata_payload(payload).get("evidence_records"),
    )
    for records in payload_record_lists:
        if payload_evidence == "model_written":
            registry.add_model_written(records)
        else:
            registry.add_many(records)
    canonical_payload = _canonicalize_nested_evidence_references(
        payload,
        registry=registry,
        payload_evidence=payload_evidence,
        top_level=True,
    )
    if registry.dropped:
        _record_dropped_evidence(registry.dropped)

    original_items = canonical_payload.get("items")
    canonical_items = _consolidate_items(
        original_items,
        preferred_labels=preferred_labels,
    )
    if isinstance(original_items, list):
        canonical_payload["items"] = canonical_items
        canonical_payload["evidence_records"] = registry.records()

    if canonical_items:
        canonical_payload["items"] = canonical_items

        run_summary = canonical_payload.get("run_summary")
        if isinstance(run_summary, dict):
            canonical_run_summary = dict(run_summary)
            canonical_run_summary["kept_count"] = len(canonical_items)
            canonical_payload["run_summary"] = canonical_run_summary

        if isinstance(original_items, list) and len(canonical_items) < len(original_items):
            canonical_payload["summary"] = (
                f"Retained {len(canonical_items)} normalized items with verified evidence "
                "after consolidating duplicate identifiers."
            )
            canonical_payload["normalization_notes"] = _merge_unique_strings(
                canonical_payload.get("normalization_notes"),
                (
                    "Duplicate retained mentions were consolidated by normalized identity "
                    f"({len(original_items)} -> {len(canonical_items)} retained items)."
                ),
            )

    for key, field_value in payload.items():
        if key in {"items", "evidence_records"}:
            continue
        consolidated_field = _consolidate_retained_normalized_list(
            canonical_payload.get(key, field_value),
            preferred_labels=preferred_labels,
        )
        if consolidated_field is not None:
            canonical_payload[key] = consolidated_field

    if "evidence_records" in payload:
        canonical_payload["evidence_records"] = registry.records()
    elif registry.records():
        metadata = canonical_payload.get("metadata")
        metadata = dict(metadata) if isinstance(metadata, dict) else {}
        metadata["evidence_records"] = registry.records()
        canonical_payload["metadata"] = metadata

    return _prune_unreferenced_evidence_records(
        canonical_payload,
        prune_when_empty=_should_prune_empty_retained_evidence(payload),
    )


def _extract_object_payload_evidence_records(payload: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Extract evidence records embedded in domain-envelope object payloads."""

    registry = _EvidenceRegistry()
    objects = payload.get("extracted_objects")
    if not isinstance(objects, list):
        objects = payload.get("curatable_objects")
    if not isinstance(objects, list):
        return []

    for obj in objects:
        obj_dict = _coerce_evidence_record_dict(obj)
        if not isinstance(obj_dict, dict):
            continue

        payload_dict = obj_dict.get("payload")
        if not isinstance(payload_dict, dict):
            continue

        registry.add(
            payload_dict,
            entity_fallback=_candidate_entity_fallback(obj_dict),
        )

        payload_records = payload_dict.get("evidence_records")
        if isinstance(payload_records, list):
            registry.add_many(
                payload_records,
                entity_fallback=_candidate_entity_fallback(obj_dict),
            )

    return registry.records()


def extract_evidence_records_from_structured_result(
    value: Any,
    *,
    payload_evidence: Literal["model_written", "persisted"],
    preferred_evidence_records: Any = None,
) -> List[Dict[str, Any]]:
    """Extract normalized evidence records from a structured extraction result.

    ``payload_evidence`` as for ``canonicalize_structured_result_payload``: a
    model's raw structured output is ``model_written`` (with its run's recorded
    evidence as ``preferred_evidence_records``); a result already canonicalized
    or saved is ``persisted``.
    """

    payload = _coerce_evidence_record_dict(
        canonicalize_structured_result_payload(
            value,
            payload_evidence=payload_evidence,
            preferred_evidence_records=preferred_evidence_records,
            report_recorded_drops=False,
        )
    )
    if not isinstance(payload, dict):
        return []

    evidence_records = normalize_evidence_records(payload.get("evidence_records"))
    if evidence_records:
        return evidence_records

    top_metadata_records = normalize_evidence_records(
        _metadata_payload(payload).get("evidence_records")
    )
    extraction_metadata_records = normalize_evidence_records(
        _extraction_metadata_payload(payload).get("evidence_records")
    )
    if top_metadata_records or extraction_metadata_records:
        merged: List[Dict[str, Any]] = []
        seen_ids: set[str] = set()
        for record in (*extraction_metadata_records, *top_metadata_records):
            eid = str(record.get("evidence_record_id") or "").strip()
            if eid:
                if eid in seen_ids:
                    continue
                seen_ids.add(eid)
            merged.append(record)
        return merged

    return _extract_object_payload_evidence_records(payload)


def _coerce_dict_list(value: Any) -> List[Dict[str, Any]]:
    """Coerce a list of dict-like records into plain dictionaries."""

    if not isinstance(value, list):
        return []

    records: List[Dict[str, Any]] = []
    for item in value:
        item_dict = _coerce_evidence_record_dict(item)
        if not isinstance(item_dict, dict):
            return []
        records.append(item_dict)

    return records


def _annotation_item_model(annotation: Any) -> Any:
    """Return the inner model type for list-like annotations when available."""

    origin = get_origin(annotation)
    if origin not in {list, List}:
        return None

    args = get_args(annotation)
    if len(args) != 1:
        return None

    return args[0]


def _field_is_retained_evidence_collection(field_info: Any) -> bool:
    """Whether a schema field represents retained evidence-backed findings."""

    item_model = _annotation_item_model(getattr(field_info, "annotation", None))
    model_fields = getattr(item_model, "model_fields", None)
    if not isinstance(model_fields, dict) or "evidence_record_ids" not in model_fields:
        return False

    description = str(getattr(field_info, "description", "") or "").casefold()
    return not any(marker in description for marker in _NON_RETAINED_COLLECTION_DESCRIPTION_MARKERS)


def _structured_result_retained_collections(
    payload: Dict[str, Any],
    *,
    expected_output_type: Any = None,
) -> List[Tuple[str, List[Dict[str, Any]]]]:
    """Return evidence-backed retained collections for a structured result payload."""

    schema_fields = getattr(expected_output_type, "model_fields", None)
    if isinstance(schema_fields, dict):
        retained_collections: List[Tuple[str, List[Dict[str, Any]]]] = []
        for field_name, field_info in schema_fields.items():
            if not _field_is_retained_evidence_collection(field_info):
                continue

            field_records = _coerce_dict_list(payload.get(field_name))
            if field_name == "curatable_objects":
                field_records = [
                    record
                    for record in field_records
                    if _curatable_object_requires_evidence_refs(record)
                ]
            if field_records:
                retained_collections.append((field_name, field_records))

        if retained_collections:
            return retained_collections

    generic_collections: List[Tuple[str, List[Dict[str, Any]]]] = []
    for field_name in ("extracted_objects", "curatable_objects"):
        object_records = _coerce_dict_list(payload.get(field_name))
        if not object_records:
            continue
        evidence_backed_objects = [
            record
            for record in object_records
            if _curatable_object_requires_evidence_refs(record)
        ]
        if evidence_backed_objects:
            generic_collections.append((field_name, evidence_backed_objects))
    if generic_collections:
        return generic_collections

    item_records = _coerce_dict_list(payload.get("items"))
    return [("items", item_records)] if item_records else []


def _curatable_object_requires_evidence_refs(record: Dict[str, Any]) -> bool:
    """Return whether a curatable object represents an evidence-backed finding."""

    if _merge_unique_reference_ids(record.get("evidence_record_ids")):
        return True
    if _payload_evidence_record_ids(record):
        return True

    object_role = str(record.get("object_role") or "").strip()
    if object_role == "curatable_unit":
        return True
    if object_role in {"metadata_only", "supporting_reference", "validated_reference"}:
        return False

    metadata = record.get("metadata")
    if isinstance(metadata, dict):
        metadata_role = str(metadata.get("object_role") or "").strip()
        if metadata_role == "curatable_unit":
            return True
        if metadata_role in {"metadata_only", "supporting_reference", "validated_reference"}:
            return False

    return True


def structured_result_missing_evidence_record_refs(value: Any, *, expected_output_type: Any = None) -> bool:
    """Whether retained structured items are missing canonical evidence_record_ids."""

    payload = _coerce_evidence_record_dict(value)
    if not isinstance(payload, dict):
        return False

    if not structured_result_requires_evidence(payload, expected_output_type=expected_output_type):
        return False

    retained_collections = _structured_result_retained_collections(
        payload,
        expected_output_type=expected_output_type,
    )
    if not retained_collections:
        return True

    for _, records in retained_collections:
        for record in records:
            if not _merge_unique_reference_ids(record.get("evidence_record_ids")):
                return True

    return False


def _retained_record_value(record: Dict[str, Any], *keys: str) -> Optional[str]:
    for source in (record, record.get("payload")):
        if not isinstance(source, dict):
            continue
        for key in keys:
            text = str(source.get(key) or "").strip()
            if text:
                return text
    return None


def _retained_record_label(record: Dict[str, Any]) -> str:
    for key in (
        "label",
        "mention",
        "normalized_symbol",
        "normalized_label",
        "normalized_id",
        "object_id",
        "pending_ref_id",
        "object_type",
    ):
        text = _retained_record_value(record, key)
        if text:
            return text

    for source in (record, record.get("payload")):
        if not isinstance(source, dict):
            continue
        source_mentions = source.get("source_mentions")
        if isinstance(source_mentions, list):
            for source_mention in source_mentions:
                text = str(source_mention or "").strip()
                if text:
                    return text

    return "<unlabeled>"


def _retained_record_source_mentions(record: Dict[str, Any]) -> List[str]:
    return _merge_unique_strings(
        record.get("source_mentions"),
        record.get("payload", {}).get("source_mentions")
        if isinstance(record.get("payload"), dict)
        else None,
    )


def structured_result_evidence_reference_report(
    value: Any,
    *,
    expected_output_type: Any = None,
) -> Dict[str, Any]:
    """Return diagnostics for retained structured items and evidence references."""

    payload = _coerce_evidence_record_dict(value)
    if not isinstance(payload, dict):
        return {
            "payload_type": type(value).__name__,
            "retained_collection_count": 0,
            "retained_item_count": 0,
            "missing_record_refs": [],
        }

    retained_collections = _structured_result_retained_collections(
        payload,
        expected_output_type=expected_output_type,
    )
    missing_record_refs: List[Dict[str, Any]] = []
    retained_item_count = 0

    for collection_name, records in retained_collections:
        retained_item_count += len(records)
        for index, record in enumerate(records):
            evidence_record_ids = _merge_unique_reference_ids(record.get("evidence_record_ids"))
            if evidence_record_ids:
                continue
            missing_record_refs.append({
                "collection": collection_name,
                "index": index,
                "label": _retained_record_label(record),
                "normalized_id": _retained_record_value(record, "normalized_id"),
                "entity_type": _retained_record_value(record, "entity_type", "object_type"),
                "source_mentions": _retained_record_source_mentions(record),
            })

    run_summary = payload.get("run_summary")
    kept_count = None
    if isinstance(run_summary, dict):
        candidate_kept_count = run_summary.get("kept_count")
        if isinstance(candidate_kept_count, int) and not isinstance(candidate_kept_count, bool):
            kept_count = candidate_kept_count

    evidence_records = normalize_evidence_records(payload.get("evidence_records"))
    if not evidence_records:
        evidence_records = normalize_evidence_records(
            _metadata_payload(payload).get("evidence_records")
        )

    return {
        "payload_type": type(value).__name__,
        "retained_collection_count": len(retained_collections),
        "retained_item_count": retained_item_count,
        "missing_record_refs": missing_record_refs,
        "kept_count": kept_count,
        "evidence_record_count": len(evidence_records),
        "evidence_record_ids": [
            record["evidence_record_id"]
            for record in evidence_records
            if record.get("evidence_record_id")
        ],
    }


def structured_result_requires_evidence(value: Any, *, expected_output_type: Any = None) -> bool:
    """Whether a structured result represents retained extraction findings that require evidence."""

    payload = _coerce_evidence_record_dict(value)
    if not isinstance(payload, dict):
        return False

    if _structured_result_retained_collections(payload, expected_output_type=expected_output_type):
        return True

    run_summary = payload.get("run_summary")
    if isinstance(run_summary, dict):
        kept_count = run_summary.get("kept_count")
        if isinstance(kept_count, int) and not isinstance(kept_count, bool) and kept_count > 0:
            return True

    return False
