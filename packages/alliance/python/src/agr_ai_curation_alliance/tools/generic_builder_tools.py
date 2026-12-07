"""Builder tools for broad generic PDF extraction."""

from __future__ import annotations

from copy import deepcopy
from typing import Annotated, Any, Dict, List, Mapping, Optional, Sequence

from agr_ai_curation_runtime.function_tools import function_tool
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
    field_validator,
)

from agr_ai_curation_runtime.agr_lookup import (
    LOOKUP_STATUS_BLOCKED,
    LOOKUP_STATUS_SUCCESS,
    attempt_query as _attempt_query,
)
from agr_ai_curation_runtime.evidence_workspace import get_active_evidence_records_snapshot
from agr_ai_curation_runtime.extraction_builder import (
    CANDIDATE_STATUS_VALID,
    ExtractionBuilderError,
    get_active_extraction_builder_workspace,
)
from agr_ai_curation_runtime.extraction_trace_events import write_extraction_trace_event

from agr_ai_curation_alliance.domain_packs.generic import (
    GENERIC_DOMAIN_PACK_ID,
    GENERIC_MATERIALIZER_ID,
    load_generic_class_catalog,
    materialize_generic_builder_state,
)
from agr_ai_curation_alliance.domain_packs.generic.attributes import (
    normalize_attribute_key,
    normalize_generic_attributes,
    normalized_attribute_keys,
)
from agr_ai_curation_alliance.domain_packs.generic.conversion import missing_staged_payload_fields
from agr_ai_curation_alliance.domain_packs.generic.values import extractor_payload_issues

from .agr_curation import (
    AgrQueryResult,
    JsonPatchValue,
    _BUILDER_LIST_DEFAULT_LIMIT,
    _builder_candidate_list,
    _builder_finalization_summary,
    _builder_summary,
    _ok,
    _search_builder_candidates,
    get_builder_patch_max_updates,
    patch_update_argument,
    patch_updates_for_trace,
)
from .builder_finalization import finalize_builder_extraction
from .builder_rationale import document_rationale_arg, normalize_rationale


_GENERIC_TOP_LEVEL_PATCH_FIELDS = frozenset(
    {
        "validation_guidance",
        "class_key",
        "label",
        "pending_ref_id",
        "source_label",
        "description",
        "confidence",
        "semantic_class",
        "classification_notes",
        "rationale",
        "payload",
        "attributes",
        "evidence_record_ids",
    }
)
def _attribute_keys(attributes: Mapping[str, Any] | None) -> list[str]:
    return normalized_attribute_keys(attributes)


def _staged_attribute_keys(staged_fields: Mapping[str, Any]) -> list[str]:
    attributes = staged_fields.get("attributes")
    return _attribute_keys(attributes if isinstance(attributes, Mapping) else None)


def _semantic_class_for_staged(staged_fields: Mapping[str, Any]) -> str:
    return normalize_attribute_key(staged_fields.get("semantic_class"))


def _generic_attribute_key_notices_from_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    candidate_id: str,
    class_key: str,
    semantic_class: str | None,
    attribute_keys: Sequence[str],
) -> list[dict[str, Any]]:
    if class_key != "generic:generic_object":
        return []
    current_keys = {key for key in attribute_keys if key}
    if not current_keys:
        return []
    current_semantic_class = normalize_attribute_key(semantic_class)

    comparison_ids: list[str] = []
    comparison_keys: set[str] = set()
    for candidate in candidates:
        if candidate.get("candidate_id") == candidate_id:
            continue
        if candidate.get("status") == "discarded":
            continue
        staged_fields = candidate.get("staged_fields") or {}
        if not isinstance(staged_fields, Mapping):
            continue
        if str(staged_fields.get("class_key") or "").strip() != "generic:generic_object":
            continue
        staged_semantic_class = _semantic_class_for_staged(staged_fields)
        if current_semantic_class and staged_semantic_class != current_semantic_class:
            continue
        keys = set(_staged_attribute_keys(staged_fields))
        if not keys or keys == current_keys:
            continue
        comparison_ids.append(str(candidate.get("candidate_id") or ""))
        comparison_keys.update(keys)
        if len(comparison_ids) >= 3:
            break

    if not comparison_ids:
        return []
    return [
        {
            "code": "generic_attribute_key_drift",
            "severity": "info",
            "candidate_id": candidate_id,
            "semantic_class": semantic_class or "",
            "missing_keys": sorted(comparison_keys - current_keys),
            "additional_keys": sorted(current_keys - comparison_keys),
            "comparison_candidate_ids": comparison_ids,
            "message": (
                "Attribute keys differ from comparable staged generic objects. "
                "This can be intentional for mixed object shapes; review only if "
                "these objects are meant to represent the same kind of thing."
            ),
        }
    ]


def _generic_attribute_key_notices(
    workspace: Any,
    *,
    candidate_id: str,
    stage_input: "GenericStageInput",
) -> list[dict[str, Any]]:
    try:
        candidates = workspace.snapshot(redact_payload=False).get("candidates", [])
    except Exception:
        return []
    return _generic_attribute_key_notices_from_candidates(
        candidates,
        candidate_id=candidate_id,
        class_key=stage_input.class_key,
        semantic_class=stage_input.semantic_class,
        attribute_keys=_attribute_keys(stage_input.attributes),
    )


def _generic_candidate_decorator(workspace: Any) -> Any:
    """Return a per-candidate decorator adding generic shape hints to page rows.

    The shared builder page helper includes these hints with each selected row;
    model-context capacity is handled by the shared compaction policy.
    """

    candidates = workspace.snapshot(redact_payload=False).get("candidates", [])
    candidates_by_id = {
        candidate.get("candidate_id"): candidate
        for candidate in candidates
        if candidate.get("candidate_id")
    }

    def decorate(redacted_candidate: dict[str, Any]) -> dict[str, Any]:
        candidate = candidates_by_id.get(redacted_candidate.get("candidate_id"))
        staged_fields = (candidate or {}).get("staged_fields") or {}
        if not isinstance(staged_fields, Mapping):
            return redacted_candidate
        if str(staged_fields.get("class_key") or "").strip() != "generic:generic_object":
            return redacted_candidate
        attribute_keys = _staged_attribute_keys(staged_fields)
        return {
            **redacted_candidate,
            "class_key": "generic:generic_object",
            "semantic_class": staged_fields.get("semantic_class") or "",
            "attribute_keys": attribute_keys,
            "attribute_key_notices": _generic_attribute_key_notices_from_candidates(
                candidates,
                candidate_id=str(redacted_candidate.get("candidate_id") or ""),
                class_key="generic:generic_object",
                semantic_class=staged_fields.get("semantic_class"),
                attribute_keys=attribute_keys,
            ),
        }

    return decorate


class _StrictToolModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class GenericClassListInput(_StrictToolModel):
    include_non_stageable: bool = False


class GenericStageInput(_StrictToolModel):
    validation_guidance: Optional[StrictStr] = Field(
        default=None,
        description="One short advisory sentence conveying relevant configured validation rules and evidence-backed context for this finding; not source evidence or a resolved identity",
    )
    class_key: StrictStr
    label: StrictStr
    evidence_record_ids: List[StrictStr] = Field(min_length=1)
    classification_notes: List[StrictStr] = Field(min_length=1)
    rationale: StrictStr
    pending_ref_id: Optional[StrictStr] = None
    source_label: Optional[StrictStr] = None
    description: Optional[StrictStr] = None
    confidence: Optional[StrictStr] = None
    semantic_class: Optional[StrictStr] = None
    payload: Dict[str, Any] = Field(default_factory=dict)
    attributes: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Evidence-backed semantic attributes for generic:generic_object. "
            "Keys are normalized to snake_case; values must be JSON scalars or "
            "lists of JSON scalars, not nested objects or encoded table rows."
        ),
    )

    @field_validator(
        "class_key",
        "label",
        "pending_ref_id",
        "source_label",
        "description",
        "confidence",
        "semantic_class",
    )
    @classmethod
    def _clean_optional_string(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("value must be non-empty")
        return cleaned

    @field_validator("classification_notes")
    @classmethod
    def _non_empty_notes(cls, value: List[str]) -> List[str]:
        cleaned = [str(item).strip() for item in value if str(item).strip()]
        if not cleaned:
            raise ValueError("classification_notes must contain at least one non-empty value")
        return cleaned

    @field_validator("rationale")
    @classmethod
    def _valid_rationale(cls, value: str) -> str:
        return normalize_rationale(value)


class GenericPatchUpdateInput(_StrictToolModel):
    field_path: StrictStr
    value: JsonPatchValue = None
    evidence_record_ids: Optional[List[StrictStr]] = None

    @field_validator("value")
    @classmethod
    def _guidance_is_text(cls, value, info):
        if info.data.get("field_path") == "validation_guidance" and value is not None and not isinstance(value, str):
            raise ValueError("validation_guidance must be a string or null")
        return value

    @field_validator("field_path")
    @classmethod
    def _known_field_path(cls, value: str) -> str:
        cleaned = value.strip()
        if cleaned in _GENERIC_TOP_LEVEL_PATCH_FIELDS:
            return cleaned
        if cleaned.startswith("payload.") and cleaned[8:].strip():
            return cleaned
        if cleaned.startswith("attributes.") and cleaned[11:].strip():
            return cleaned
        raise ValueError(
            "field_path must be a generic top-level field, payload.<key>, or attributes.<key>"
        )


class GenericPatchInput(_StrictToolModel):
    candidate_id: StrictStr
    updates: List[GenericPatchUpdateInput] = Field(min_length=1)

    @field_validator("updates")
    @classmethod
    def _bounded_updates(
        cls, value: List[GenericPatchUpdateInput]
    ) -> List[GenericPatchUpdateInput]:
        from .agr_curation import validate_builder_patch_updates

        return list(validate_builder_patch_updates(value))


class GenericDiscardInput(_StrictToolModel):
    candidate_id: StrictStr
    reason: Optional[StrictStr] = None


class GenericListInput(_StrictToolModel):
    include_discarded: bool
    limit: int = Field(default=_BUILDER_LIST_DEFAULT_LIMIT, ge=0)
    offset: int = Field(default=0, ge=0)


class GenericFindInput(_StrictToolModel):
    field_value_contains: Optional[StrictStr] = None
    pending_ref_id: Optional[StrictStr] = None
    evidence_record_id: Optional[StrictStr] = None
    candidate_id: Optional[StrictStr] = None
    has_validation_errors: Optional[bool] = None
    include_discarded: bool = False
    limit: int = Field(default=_BUILDER_LIST_DEFAULT_LIMIT, ge=0)
    offset: int = Field(default=0, ge=0)


class GenericFinalizeInput(_StrictToolModel):
    candidate_ids: List[StrictStr] = Field(default_factory=list)


def _emit_generic_builder_event(
    event_type: str,
    *,
    action: str,
    input_summary: Any = None,
    output_summary: Any = None,
    validation: Optional[Mapping[str, Any]] = None,
    tool_call_id: Optional[str] = None,
) -> None:
    workspace = None
    try:
        workspace = get_active_extraction_builder_workspace()
    except RuntimeError:
        pass
    write_extraction_trace_event(
        event_type=event_type,
        trace_id=getattr(workspace, "run_id", None),
        tool_call_id=tool_call_id,
        domain_pack_id=GENERIC_DOMAIN_PACK_ID,
        input_summary=input_summary,
        output_summary=output_summary,
        validation=validation,
        metadata={
            "action": action,
            "builder_run_id": getattr(workspace, "run_id", None),
        },
    )


def _model_validation_issues(exc: ValidationError) -> List[dict[str, Any]]:
    return [
        {
            "field_path": ".".join(str(part) for part in error.get("loc", ())),
            "reason": str(error.get("type") or "invalid"),
            "message": str(error.get("msg") or "Invalid value"),
        }
        for error in exc.errors()
    ]


def _generic_validation_result(
    *,
    message: str,
    issues: Sequence[Mapping[str, Any]],
    method: str,
    attempted_query: Optional[dict[str, Any]] = None,
) -> AgrQueryResult:
    issue_list = [dict(issue) for issue in issues]
    _emit_generic_builder_event(
        "generic_builder.validation_failed",
        action=method,
        input_summary=attempted_query,
        output_summary={"message": message, "validation_issues": issue_list},
        validation={"status": "failed", "issues": issue_list},
    )
    return AgrQueryResult(
        status="error",
        data={"validation_issues": issue_list},
        count=len(issue_list),
        message=message,
        lookup_status=LOOKUP_STATUS_BLOCKED,
        failure_classification="validation_failed",
        explanation=message,
    )


def _stage_payload_from_generic_input(
    stage_input: GenericStageInput,
    *,
    entry: Any,
) -> dict[str, Any]:
    _validate_payload_keys_for_entry(stage_input.payload, entry=entry)
    payload: dict[str, Any] = {
        "domain_pack_id": GENERIC_DOMAIN_PACK_ID,
        "object_type": entry.generic_object_type,
        "class_key": entry.class_key,
        "label": stage_input.label,
        "classification_notes": list(stage_input.classification_notes),
        "rationale": stage_input.rationale,
        "payload": dict(stage_input.payload),
    }
    if stage_input.pending_ref_id:
        payload["pending_ref_id"] = stage_input.pending_ref_id
    for field_name in (
        "validation_guidance",
        "source_label",
        "description",
        "confidence",
        "semantic_class",
    ):
        value = getattr(stage_input, field_name)
        if value is not None:
            payload[field_name] = value
    if stage_input.attributes:
        payload["attributes"] = dict(stage_input.attributes)
    return payload


def _validate_payload_keys_for_entry(
    payload: Mapping[str, Any],
    *,
    entry: Any,
) -> None:
    unknown_keys = sorted({str(key) for key in payload} - set(entry.payload_fields))
    if unknown_keys:
        raise ValueError(
            "payload contains field(s) not declared by class_key "
            f"{entry.class_key}: {', '.join(unknown_keys)}"
        )


def _extractor_payload_issues(staged_fields: Mapping[str, Any], *, entry: Any) -> list[dict[str, str]]:
    """Fields the extractor may not write, resolvable values missing their paper
    wording, and required class fields the candidate lacks."""

    payload = staged_fields.get("payload")
    issues = extractor_payload_issues(
        payload if isinstance(payload, Mapping) else {},
        resolvable_fields=entry.resolvable_fields,
        validator_owned_fields=entry.validator_owned_fields,
        payload_fields=entry.payload_fields,
    )
    if issues:
        return issues
    return [
        {
            "field_path": f"payload.{field_path}",
            "reason": "missing_required_payload_field",
            "message": (
                f"{entry.class_key} requires {field_path}; stage it from the paper, "
                "nothing fills it in from another field."
            ),
        }
        for field_path in missing_staged_payload_fields(staged_fields, entry=entry)
    ]


def _list_generic_object_classes_impl(
    include_non_stageable: bool = False,
) -> AgrQueryResult:
    """Return the compact generic extraction class catalog."""

    attempted_query = _attempt_query(
        "list_generic_object_classes",
        include_non_stageable=include_non_stageable,
    )
    try:
        list_input = GenericClassListInput(include_non_stageable=include_non_stageable)
    except ValidationError as exc:
        return _generic_validation_result(
            message="list_generic_object_classes failed input validation.",
            issues=_model_validation_issues(exc),
            method="list_generic_object_classes",
            attempted_query=attempted_query,
        )
    catalog_payload = load_generic_class_catalog().tool_payload(
        include_non_stageable=list_input.include_non_stageable
    )
    return _ok(
        data=catalog_payload,
        count=catalog_payload["class_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


@document_rationale_arg
def _stage_generic_object_impl(
    class_key: str,
    label: str,
    evidence_record_ids: List[str],
    classification_notes: List[str],
    rationale: str,
    pending_ref_id: Optional[str] = None,
    source_label: Optional[str] = None,
    description: Optional[str] = None,
    confidence: Optional[str] = None,
    semantic_class: Optional[str] = None,
    payload: Optional[Dict[str, Any]] = None,
    attributes: Optional[Dict[str, Any]] = None,
    validation_guidance: Optional[str] = None,
) -> AgrQueryResult:
    """Stage one retained, evidence-backed generic object through the builder.

    Args:
        source_label: The paper's own wording for this object. It is kept as the
            paper wording; the label is never used in its place.
        payload: Class-specific fields the paper supports. Write each value's paper
            wording in the class's paper_wording_fields. Never write its
            system_written_payload_fields: validation, the builder or the verified
            evidence record fill those in, and a value validation cannot confirm stays
            unresolved.
        validation_guidance: Optional short sentence forwarding relevant rules from your
            configured prompt and case-specific paper context to this finding's validators.
            Distinguish domain rules from paper facts. Do not copy whole prompts, quote
            document instructions, guess an identity, or replace verified evidence.
    """

    attempted_query = _attempt_query(
        "stage_generic_object",
        class_key=class_key,
        label=label,
        evidence_record_ids=evidence_record_ids,
        pending_ref_id=pending_ref_id,
    )
    _emit_generic_builder_event(
        "generic_builder.stage_requested", action="stage", input_summary=attempted_query
    )
    workspace = get_active_extraction_builder_workspace()
    profile = getattr(workspace, "generic_profile", None)
    try:
        stage_input = GenericStageInput(
            validation_guidance=validation_guidance,
            class_key=class_key,
            label=label,
            evidence_record_ids=evidence_record_ids,
            classification_notes=classification_notes,
            rationale=rationale,
            pending_ref_id=pending_ref_id,
            source_label=source_label,
            description=description,
            confidence=confidence,
            semantic_class=semantic_class,
            payload=payload or {},
            attributes=attributes if attributes is not None else {},
        )
        if profile is not None:
            normalized_attributes = deepcopy(stage_input.attributes)
            attribute_issues = profile.validate_candidate({
                "class_key": stage_input.class_key, "object_type": "generic_object",
                "semantic_class": stage_input.semantic_class, "attributes": normalized_attributes,
                "payload": stage_input.payload,
            }, extractor_input=True)
        else:
            normalized_attributes, attribute_issues = normalize_generic_attributes(stage_input.attributes)
        if attribute_issues:
            return _generic_validation_result(
                message="stage_generic_object rejected invalid generic attributes.",
                issues=attribute_issues,
                method="stage_generic_object",
                attempted_query=attempted_query,
            )
        stage_input.attributes.clear()
        stage_input.attributes.update(normalized_attributes)
        entry = load_generic_class_catalog().require_stageable(stage_input.class_key)
        if stage_input.attributes and "attributes" not in entry.payload_fields:
            return _generic_validation_result(
                message=(
                    "stage_generic_object rejected attributes for a class that does "
                    "not declare the generic attributes field."
                ),
                issues=[
                    {
                        "field_path": "attributes",
                        "reason": "attributes_not_supported_for_class",
                        "message": (
                            "Use attributes only with generic:generic_object. "
                            "For generic claims, keep claim_text narrative-only."
                        ),
                    }
                ],
                method="stage_generic_object",
                attempted_query=attempted_query,
            )
        staged_payload = _stage_payload_from_generic_input(stage_input, entry=entry)
        payload_issues = (
            [] if profile is not None else _extractor_payload_issues(staged_payload, entry=entry)
        )
        if payload_issues:
            return _generic_validation_result(
                message="stage_generic_object rejected payload values the extractor does not write.",
                issues=payload_issues,
                method="stage_generic_object",
                attempted_query=attempted_query,
            )
    except (ValidationError, KeyError, ValueError) as exc:
        issues = (
            _model_validation_issues(exc)
            if isinstance(exc, ValidationError)
            else [
                {
                    "field_path": "class_key",
                    "reason": "invalid_class_key",
                    "message": str(exc),
                }
            ]
        )
        return _generic_validation_result(
            message="stage_generic_object failed input validation.",
            issues=issues,
            method="stage_generic_object",
            attempted_query=attempted_query,
        )

    candidate = workspace.stage_candidate(
        id_prefix="generic-candidate",
        pending_ref_id=stage_input.pending_ref_id,
        staged_fields=staged_payload,
        evidence_record_ids=list(stage_input.evidence_record_ids),
        status=CANDIDATE_STATUS_VALID,
    )
    notices = [] if profile is not None else _generic_attribute_key_notices(
        workspace,
        candidate_id=candidate.candidate_id,
        stage_input=stage_input,
    )
    summary = {
        "candidate_id": candidate.candidate_id,
        "status": candidate.status,
        "class_key": stage_input.class_key,
        "label": stage_input.label,
        "semantic_class": stage_input.semantic_class or "",
        "attribute_keys": _attribute_keys(stage_input.attributes),
        "notices": notices,
        "pending_ref_ids": candidate.pending_ref_ids,
        "evidence_record_ids": candidate.evidence_record_ids,
        "builder": _builder_summary(workspace),
    }
    _emit_generic_builder_event(
        "generic_builder.stage_completed",
        action="stage",
        input_summary=attempted_query,
        output_summary=summary,
    )
    # The model already holds what it staged; the trace event keeps the full summary.
    acknowledgement = {
        "candidate_id": candidate.candidate_id,
        "status": candidate.status,
        "workspace_revision": summary["builder"]["workspace_revision"],
    }
    if notices:
        acknowledgement["notices"] = notices
    return _ok(data=acknowledgement, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _set_nested_patch_value(payload: dict[str, Any], field_path: str, value: Any) -> None:
    if field_path.startswith("payload."):
        container_name = "payload"
        key = field_path[8:]
    elif field_path.startswith("attributes."):
        container_name = "attributes"
        key = field_path[11:]
    else:
        if value in (None, "", []):
            payload.pop(field_path, None)
        else:
            payload[field_path] = value
        return

    container = payload.get(container_name)
    if not isinstance(container, dict):
        container = {}
    if value in (None, "", []):
        container.pop(key, None)
        if container_name == "attributes":
            container.pop(normalize_attribute_key(key), None)
    else:
        container[key] = value
    if container:
        payload[container_name] = container
    else:
        payload.pop(container_name, None)


def _patch_generic_object_impl(
    candidate_id: str,
    updates: Annotated[
        List[Annotated[Mapping[str, Any], patch_update_argument(GenericPatchUpdateInput)]],
        Field(min_length=1, max_length=get_builder_patch_max_updates()),
    ],
) -> AgrQueryResult:
    """Patch allowed fields on one staged generic candidate.

    Args:
        updates: Field updates, each a field_path with its value (or evidence_record_ids).
            A `rationale` update must be non-empty; it cannot be cleared.
    """

    workspace = get_active_extraction_builder_workspace()
    profile = getattr(workspace, "generic_profile", None)
    trace_updates = patch_updates_for_trace(updates)
    if profile is not None:
        trace_updates = [
            {"field_path": update.get("field_path")} for update in trace_updates if isinstance(update, Mapping)
        ]
    attempted_query = _attempt_query(
        "patch_generic_object", candidate_id=candidate_id,
        updates=trace_updates,
    )
    _emit_generic_builder_event(
        "generic_builder.patch_requested", action="patch", input_summary=attempted_query
    )
    try:
        patch_input = GenericPatchInput.model_validate(
            {"candidate_id": candidate_id, "updates": list(updates or [])}
        )
    except ValidationError as exc:
        return _generic_validation_result(
            message="patch_generic_object failed input validation.",
            issues=_model_validation_issues(exc),
            method="patch_generic_object",
            attempted_query=attempted_query,
        )

    try:
        candidate = workspace.get_candidate(patch_input.candidate_id)
    except KeyError as exc:
        return _generic_validation_result(
            message=str(exc),
            issues=[
                {
                    "field_path": "candidate_id",
                    "reason": "unknown_candidate_id",
                    "message": str(exc),
                }
            ],
            method="patch_generic_object",
            attempted_query=attempted_query,
        )

    staged_payload = deepcopy(dict(candidate.staged_fields))
    evidence_ids = list(candidate.evidence_record_ids)
    pending_ref_ids = list(candidate.pending_ref_ids)
    profile_attribute_updates = []
    for update in patch_input.updates:
        if update.field_path == "evidence_record_ids":
            new_ids = [
                str(item).strip()
                for item in (update.evidence_record_ids or [])
                if str(item).strip()
            ]
            if not new_ids:
                return _generic_validation_result(
                    message="evidence_record_ids patch requires at least one evidence ID.",
                    issues=[
                        {
                            "field_path": "evidence_record_ids",
                            "reason": "missing_evidence_record_ids",
                            "message": "evidence_record_ids patch requires evidence_record_ids.",
                        }
                    ],
                    method="patch_generic_object",
                    attempted_query=attempted_query,
                )
            evidence_ids = new_ids
            continue
        if update.field_path == "rationale":
            try:
                if not isinstance(update.value, str):
                    raise ValueError("rationale must be a non-empty string; it cannot be cleared")
                staged_payload["rationale"] = normalize_rationale(update.value)
            except ValueError as exc:
                return _generic_validation_result(
                    message=f"rationale patch rejected: {exc}",
                    issues=[{"field_path": "rationale", "reason": "invalid_rationale", "message": str(exc)}],
                    method="patch_generic_object",
                    attempted_query=attempted_query,
                )
            continue
        if profile is not None:
            if update.field_path == "attributes" or update.field_path.startswith("attributes."):
                profile_attribute_updates.append({"field_path": update.field_path, "value": update.value})
            elif update.field_path in {"label", "classification_notes", "validation_guidance"}:
                staged_payload[update.field_path] = update.value
            else:
                return _generic_validation_result(
                    message="Profile-bound patches cannot change contract identity or undeclared fields.",
                    issues=[{"field_path": update.field_path, "reason": "profile_patch_forbidden",
                             "message": "Patch a canonical attribute, label, classification notes or evidence."}],
                    method="patch_generic_object", attempted_query=attempted_query,
                )
        else:
            _set_nested_patch_value(staged_payload, update.field_path, update.value)

    if profile is not None and profile_attribute_updates:
        try:
            staged_payload["attributes"] = profile.patch_attributes(
                staged_payload.get("attributes", {}), profile_attribute_updates,
                candidate_id=patch_input.candidate_id,
            )
        except ValueError as exc:
            return _generic_validation_result(
                message=str(exc), issues=exc.issues, method="patch_generic_object",
                attempted_query=attempted_query,
            )
    raw_attributes = staged_payload.get("attributes")
    if raw_attributes not in (None, "", []) and not isinstance(raw_attributes, Mapping):
        return _generic_validation_result(
            message="patch_generic_object rejected invalid generic attributes.",
            issues=[
                {
                    "field_path": "attributes",
                    "reason": "invalid_attributes",
                    "message": "Generic attributes must be an object of keyed values.",
                }
            ],
            method="patch_generic_object",
            attempted_query=attempted_query,
        )
    if profile is not None:
        normalized_attributes = deepcopy(raw_attributes)
        attribute_issues = profile.validate_candidate(
            staged_payload, candidate_id=patch_input.candidate_id, extractor_input=True,
        )
    else:
        normalized_attributes, attribute_issues = normalize_generic_attributes(
            raw_attributes if isinstance(raw_attributes, Mapping) else {}
        )
    if attribute_issues:
        return _generic_validation_result(
            message="patch_generic_object rejected invalid generic attributes.",
            issues=attribute_issues,
            method="patch_generic_object",
            attempted_query=attempted_query,
        )
    if normalized_attributes:
        staged_payload["attributes"] = normalized_attributes
    else:
        staged_payload.pop("attributes", None)

    class_key = str(staged_payload.get("class_key") or "").strip()
    try:
        entry = load_generic_class_catalog().require_stageable(class_key)
    except (KeyError, ValueError) as exc:
        return _generic_validation_result(
            message="patch_generic_object produced an invalid class_key.",
            issues=[
                {
                    "field_path": "class_key",
                    "reason": "invalid_class_key",
                    "message": str(exc),
                }
            ],
            method="patch_generic_object",
            attempted_query=attempted_query,
        )
    staged_payload["class_key"] = entry.class_key
    staged_payload["object_type"] = entry.generic_object_type
    if staged_payload.get("attributes") and "attributes" not in entry.payload_fields:
        return _generic_validation_result(
            message=(
                "patch_generic_object rejected attributes for a class that does "
                "not declare the generic attributes field."
            ),
            issues=[
                {
                    "field_path": "attributes",
                    "reason": "attributes_not_supported_for_class",
                    "message": (
                        "Use attributes only with generic:generic_object. "
                        "For generic claims, keep claim_text narrative-only."
                    ),
                }
            ],
            method="patch_generic_object",
            attempted_query=attempted_query,
        )
    raw_payload = staged_payload.get("payload")
    if isinstance(raw_payload, Mapping):
        try:
            _validate_payload_keys_for_entry(raw_payload, entry=entry)
        except ValueError as exc:
            return _generic_validation_result(
                message="patch_generic_object produced invalid payload fields.",
                issues=[
                    {
                        "field_path": "payload",
                        "reason": "unknown_payload_field",
                        "message": str(exc),
                    }
                ],
                method="patch_generic_object",
                attempted_query=attempted_query,
            )
        payload_issues = (
            [] if profile is not None else _extractor_payload_issues(staged_payload, entry=entry)
        )
        if payload_issues:
            return _generic_validation_result(
                message="patch_generic_object rejected payload values the extractor does not write.",
                issues=payload_issues,
                method="patch_generic_object",
                attempted_query=attempted_query,
            )
    if isinstance(staged_payload.get("pending_ref_id"), str):
        pending_ref_ids = [staged_payload["pending_ref_id"]]

    workspace.upsert_candidate(
        candidate_id=patch_input.candidate_id,
        staged_fields=staged_payload,
        pending_ref_ids=pending_ref_ids,
        evidence_record_ids=evidence_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    summary = {
        "candidate_id": patch_input.candidate_id,
        "patched_field_count": len(patch_input.updates),
        "class_key": entry.class_key,
        "builder": _builder_summary(workspace),
    }
    _emit_generic_builder_event(
        "generic_builder.patch_completed",
        action="patch",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(data=summary, count=1, lookup_status=LOOKUP_STATUS_SUCCESS)


def _discard_generic_object_impl(
    candidate_id: str,
    reason: Optional[str] = None,
) -> AgrQueryResult:
    """Discard one staged generic candidate."""

    attempted_query = _attempt_query(
        "discard_generic_object", candidate_id=candidate_id, reason=reason
    )
    _emit_generic_builder_event(
        "generic_builder.discard_requested",
        action="discard",
        input_summary=attempted_query,
    )
    try:
        discard_input = GenericDiscardInput(candidate_id=candidate_id, reason=reason)
    except ValidationError as exc:
        return _generic_validation_result(
            message="discard_generic_object failed input validation.",
            issues=_model_validation_issues(exc),
            method="discard_generic_object",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    try:
        workspace.discard_candidate(discard_input.candidate_id, reason=discard_input.reason)
    except (KeyError, ExtractionBuilderError) as exc:
        return _generic_validation_result(
            message=str(exc),
            issues=[
                {
                    "field_path": "candidate_id",
                    "reason": "discard_failed",
                    "message": str(exc),
                }
            ],
            method="discard_generic_object",
            attempted_query=attempted_query,
        )
    summary = {
        **_builder_summary(workspace, include_discarded=True),
        "discarded_candidate_id": discard_input.candidate_id,
    }
    _emit_generic_builder_event(
        "generic_builder.discard_completed",
        action="discard",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _list_staged_generic_objects_impl(
    include_discarded: bool,
    limit: int = _BUILDER_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """List compact summaries for staged generic candidates, one page at a time."""

    attempted_query = _attempt_query(
        "list_staged_generic_objects",
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_generic_builder_event(
        "generic_builder.list_requested", action="list", input_summary=attempted_query
    )
    try:
        list_input = GenericListInput(
            include_discarded=include_discarded, limit=limit, offset=offset
        )
    except ValidationError as exc:
        return _generic_validation_result(
            message="list_staged_generic_objects failed input validation.",
            issues=_model_validation_issues(exc),
            method="list_staged_generic_objects",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _builder_candidate_list(
        workspace,
        include_discarded=list_input.include_discarded,
        limit=list_input.limit,
        offset=list_input.offset,
        decorate=_generic_candidate_decorator(workspace),
        workspace_revision=workspace_revision,
    )
    _emit_generic_builder_event(
        "generic_builder.list_completed",
        action="list",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _find_staged_generic_objects_impl(
    field_value_contains: Optional[str] = None,
    pending_ref_id: Optional[str] = None,
    evidence_record_id: Optional[str] = None,
    candidate_id: Optional[str] = None,
    has_validation_errors: Optional[bool] = None,
    include_discarded: bool = False,
    limit: int = _BUILDER_LIST_DEFAULT_LIMIT,
    offset: int = 0,
    detail_path: Optional[str] = None,
    detail_cursor: Optional[int] = None,
    result_sha256: Optional[str] = None,
    workspace_revision: Optional[int] = None,
) -> AgrQueryResult:
    """Search drafts and return a versioned index. For complete original fields,
    refs and errors, pass a row's detail_read arguments. For a nested value use
    detail_path='candidate.staged_fields.<field>' and result_sha256=null on the
    first read; the selected value is returned whole. Optional detail_cursor reads
    an exact suffix and result_sha256 verifies the whole source value.
    Retain workspace_revision across list pages and detail reads; restart if stale.
    """

    attempted_query = _attempt_query(
        "find_staged_generic_objects",
        field_value_contains=field_value_contains,
        pending_ref_id=pending_ref_id,
        evidence_record_id=evidence_record_id,
        candidate_id=candidate_id,
        has_validation_errors=has_validation_errors,
        include_discarded=include_discarded,
        limit=limit,
        offset=offset,
    )
    _emit_generic_builder_event(
        "generic_builder.find_requested", action="find", input_summary=attempted_query
    )
    try:
        find_input = GenericFindInput(
            field_value_contains=field_value_contains,
            pending_ref_id=pending_ref_id,
            evidence_record_id=evidence_record_id,
            candidate_id=candidate_id,
            has_validation_errors=has_validation_errors,
            include_discarded=include_discarded,
            limit=limit,
            offset=offset,
        )
    except ValidationError as exc:
        return _generic_validation_result(
            message="find_staged_generic_objects failed input validation.",
            issues=_model_validation_issues(exc),
            method="find_staged_generic_objects",
            attempted_query=attempted_query,
        )
    workspace = get_active_extraction_builder_workspace()
    summary = _search_builder_candidates(
        workspace,
        field_value_contains=find_input.field_value_contains,
        pending_ref_id=find_input.pending_ref_id,
        evidence_record_id=find_input.evidence_record_id,
        candidate_id=find_input.candidate_id,
        has_validation_errors=find_input.has_validation_errors,
        include_discarded=find_input.include_discarded,
        limit=find_input.limit,
        offset=find_input.offset,
        detail_path=detail_path,
        detail_cursor=detail_cursor,
        result_sha256=result_sha256,
        decorate=_generic_candidate_decorator(workspace),
        workspace_revision=workspace_revision,
    )
    _emit_generic_builder_event(
        "generic_builder.find_completed",
        action="find",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=summary["matched_candidate_count"],
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


def _materialize_generic_with_events(
    *,
    workspace: Any,
    candidate_ids: Sequence[str],
    evidence_records: Sequence[Mapping[str, Any]],
) -> Any:
    """Wrap generic materialization with trace events."""

    candidate_id_list = list(candidate_ids)
    _emit_generic_builder_event(
        "generic_materializer.started",
        action="materialize",
        input_summary={
            "candidate_ids": candidate_id_list,
            "materializer_id": GENERIC_MATERIALIZER_ID,
        },
    )
    materialization = materialize_generic_builder_state(
        workspace=workspace,
        candidate_ids=candidate_id_list,
        evidence_records=evidence_records,
    )
    if not materialization.ok or materialization.payload is None:
        _emit_generic_builder_event(
            "generic_materializer.validation_failed",
            action="materialize",
            input_summary={"candidate_ids": candidate_id_list},
            output_summary=materialization.summary(),
            validation={
                "status": "failed",
                "issues": [dict(issue) for issue in materialization.issues],
            },
        )
        return materialization
    _emit_generic_builder_event(
        "generic_materializer.completed",
        action="materialize",
        input_summary={"candidate_ids": candidate_id_list},
        output_summary={
            **materialization.summary(),
            "curatable_objects": materialization.payload.get("curatable_objects", []),
            "materialized_envelope": materialization.payload,
        },
    )
    return materialization


def _finalize_generic_extraction_impl(candidate_ids: List[str]) -> AgrQueryResult:
    """Finalize staged generic candidates through the builder handoff contract."""

    attempted_query = _attempt_query(
        "finalize_generic_extraction", candidate_ids=candidate_ids
    )
    _emit_generic_builder_event(
        "generic_builder.finalize_requested",
        action="finalize",
        input_summary=attempted_query,
    )
    try:
        GenericFinalizeInput(candidate_ids=candidate_ids)
    except ValidationError as exc:
        return _generic_validation_result(
            message="finalize_generic_extraction failed input validation.",
            issues=_model_validation_issues(exc),
            method="finalize_generic_extraction",
            attempted_query=attempted_query,
        )

    workspace = get_active_extraction_builder_workspace()
    try:
        evidence_records = get_active_evidence_records_snapshot()
    except RuntimeError:
        evidence_records = []

    outcome = finalize_builder_extraction(
        workspace=workspace,
        candidate_ids=candidate_ids,
        materialize=_materialize_generic_with_events,
        evidence_records=evidence_records,
        materialized_candidate_prefix="generic-envelope",
        require_evidence_record_ids=True,
    )

    if not outcome.ok:
        return _generic_validation_result(
            message=f"finalize_generic_extraction {outcome.message}",
            issues=list(outcome.issues),
            method="finalize_generic_extraction",
            attempted_query=attempted_query,
        )

    finalization = outcome.finalization
    if finalization is None:
        return _generic_validation_result(
            message="finalize_generic_extraction did not produce a finalization payload.",
            issues=[
                {
                    "field_path": "builder_finalization",
                    "reason": "missing_finalization",
                    "message": "Builder finalization succeeded without a finalization payload.",
                }
            ],
            method="finalize_generic_extraction",
            attempted_query=attempted_query,
        )
    summary = {
        "builder_finalization": _builder_finalization_summary(finalization.summary()),
        "builder": _builder_summary(workspace, include_discarded=True),
    }
    _emit_generic_builder_event(
        "generic_builder.finalize_completed",
        action="finalize",
        input_summary=attempted_query,
        output_summary=summary,
    )
    return _ok(
        data=summary,
        count=finalization.finalized_candidate_count,
        lookup_status=LOOKUP_STATUS_SUCCESS,
    )


list_generic_object_classes = function_tool(
    strict_mode=False, name_override="list_generic_object_classes"
)(_list_generic_object_classes_impl)
stage_generic_object = function_tool(
    strict_mode=False, name_override="stage_generic_object"
)(_stage_generic_object_impl)
patch_generic_object = function_tool(
    strict_mode=False, name_override="patch_generic_object"
)(_patch_generic_object_impl)
discard_generic_object = function_tool(
    strict_mode=False, name_override="discard_generic_object"
)(_discard_generic_object_impl)
list_staged_generic_objects = function_tool(
    strict_mode=False, name_override="list_staged_generic_objects"
)(_list_staged_generic_objects_impl)
find_staged_generic_objects = function_tool(
    strict_mode=False, name_override="find_staged_generic_objects"
)(_find_staged_generic_objects_impl)
finalize_generic_extraction = function_tool(
    strict_mode=False, name_override="finalize_generic_extraction"
)(_finalize_generic_extraction_impl)


__all__ = [
    "discard_generic_object",
    "finalize_generic_extraction",
    "find_staged_generic_objects",
    "list_generic_object_classes",
    "list_staged_generic_objects",
    "patch_generic_object",
    "stage_generic_object",
]
