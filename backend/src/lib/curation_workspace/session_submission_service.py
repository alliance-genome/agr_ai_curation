"""Submission preview, execution, retry, and history service."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import Any, Literal, Mapping, Sequence
from uuid import UUID, uuid4

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.lib.http_errors import raise_sanitized_http_exception
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.openai_agents.config import get_submission_attempt_retention_days
from src.lib.curation_workspace.export_adapters import (
    DeterministicExportAdapter,
    build_default_export_adapter_registry,
)
from src.lib.curation_workspace.export_adapters.base import SubmissionConfirmationProvider
from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.cv_lookup_service import picker_targets
from src.lib.curation_workspace.typeahead_service import typeahead_targets
from src.lib.domain_packs.resolvable_values import LOOKUP_OUTCOME_KEY, OUTCOME_CURATOR_OVERRIDE
from src.lib.curation_workspace.extraction_results import (
    canonical_extraction_payload_hash,
)
from src.lib.curation_workspace.execution_contracts import require_candidate_conformance
from src.lib.curation_workspace.models import (
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate,
    CurationReviewSession as ReviewSessionModel,
    CurationSubmissionRecord as SubmissionModel,
    DomainEnvelopeHistory,
    DomainEnvelopeModel,
    DomainEnvelopeProjectionIndex,
)
from src.lib.curation_workspace.session_common import (
    _actor_claims_payload,
    _metadata_allows_curator_override,
    _normalize_uuid,
    _normalized_optional_string,
    active_groups_from_actor_claims,
    actor_user_id,
)
from src.lib.document_files.historical_evidence import historical_text_paper
from src.lib.evidence_search_text import without_fragment_search_texts
from src.lib.curation_workspace.session_queries import get_session_detail
from src.lib.curation_workspace.session_ownership import owned_by, submission_not_found
from src.lib.curation_workspace.session_serializers import (
    _action_log_entry,
    _candidate_payload,
    _document_ref,
    _draft_detail,
    _serialize_submission_payload_contract,
    _submission_payload,
    _submission_payload_model_input,
    _submission_record,
)
from src.lib.curation_workspace.session_validation_service import (
    _aggregate_session_validation_snapshot,
    _load_session_for_validation,
    _prepared_validation_snapshot_schema,
    validate_session,
)
from src.lib.curation_workspace.submission_adapters import (
    DIRECT_SUBMISSION_RESULT_STATUSES,
    SubmissionAuthContext,
    SubmissionPreviewConflictError,
    SubmissionReadinessResult,
    SubmissionTransportAdapter,
    SubmissionTransportError,
    SubmissionTransportResult,
    build_default_submission_adapter_registry,
    coerce_submission_transport_result,
    find_unconfirmed_submission_warnings,
    normalize_submission_transport_result,
)
from src.lib.curation_workspace.validation_runtime import dedupe
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    FieldValidationPolicy,
)
from src.models.sql.pdf_document import PDFDocument
from src.schemas.curation_workspace import (
    CurationActionLogEntry,
    CurationActionType,
    CurationActorType,
    CurationCandidateStatus,
    CurationCandidateSubmissionReadiness,
    CurationDraftField as CurationDraftFieldSchema,
    CurationSessionStatus,
    CurationSessionValidationRequest,
    CurationSubmissionExecuteRequest,
    CurationSubmissionExecuteResponse,
    CurationSubmissionHistoryResponse,
    CurationSubmissionPreviewRequest,
    CurationSubmissionPreviewResponse,
    CurationSubmissionRecord,
    CurationSubmissionAttemptState,
    CurationSubmissionRetryRequest,
    CurationSubmissionRetryResponse,
    CurationSubmissionStatus,
    CurationSubmissionReadinessBlocker,
    CurationValidationSnapshot as CurationValidationSnapshotSchema,
    FieldValidationResult,
    SubmissionDomainAdapter,
    SubmissionMode,
    SubmissionPayloadContract,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DefinitionState,
    DomainEnvelope,
    HistoryActorType,
    HistoryEvent,
    HistoryEventKind,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
    field_path_exists,
    parse_field_path,
)
from src.schemas.domain_pack_metadata import (
    DomainPackFieldDefinition,
    DomainPackObjectDefinition,
)

logger = logging.getLogger(__name__)

_BLOCKING_EXPORT_STATUSES = {"blocked", "not_supported", "unsupported"}
_NON_EXPORTABLE_FLAGS = ("exportable", "submit", "submittable")
_MISSING = object()
_SUBMISSION_INTENT_FINGERPRINT_KEY = "intent_fingerprint"
# Field validation is part of the submission format. Its workspace-only
# assessment and search details are projected separately for curators.
_WORKSPACE_VALIDATION_DETAILS = {
    "candidate_searches": True,
    "candidate_matches": {"__all__": {"scientific_assessment"}},
}
_DRAFT_FIELD_SUBMISSION_EXCLUDE = {"validation_result": _WORKSPACE_VALIDATION_DETAILS}


@lru_cache(maxsize=1)
def _export_adapter_registry():
    return build_default_export_adapter_registry()


@lru_cache(maxsize=1)
def _submission_adapter_registry():
    return build_default_submission_adapter_registry()


@dataclass(frozen=True)
class _DomainEnvelopeObjectContext:
    candidate_id: str
    envelope_row: DomainEnvelopeModel | None
    envelope: DomainEnvelope | None
    domain_object: CuratableObjectEnvelope | None
    object_definition: DomainPackObjectDefinition | None = None
    field_definitions: dict[str, DomainPackFieldDefinition] = field(default_factory=dict)
    field_policies: dict[str, FieldValidationPolicy] = field(default_factory=dict)
    projection_refs: tuple[dict[str, Any], ...] = ()
    blockers: tuple[CurationSubmissionReadinessBlocker, ...] = ()
    warnings: tuple[str, ...] = ()


@dataclass(frozen=True)
class _DomainEnvelopeSubmissionContext:
    object_contexts: dict[str, _DomainEnvelopeObjectContext] = field(default_factory=dict)
    envelope_snapshots: dict[str, dict[str, Any]] = field(default_factory=dict)

    def blockers_for(self, candidate_id: str) -> tuple[CurationSubmissionReadinessBlocker, ...]:
        context = self.object_contexts.get(candidate_id)
        return context.blockers if context is not None else ()

    def warnings_for(self, candidate_id: str) -> tuple[str, ...]:
        context = self.object_contexts.get(candidate_id)
        return context.warnings if context is not None else ()

    def has_domain_candidate(self, candidate_id: str) -> bool:
        return candidate_id in self.object_contexts


def _load_submission_record(
    db: Session,
    *,
    session_id: str | UUID,
    submission_id: str | UUID,
    owner_sub: str | None,
) -> SubmissionModel:
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    normalized_submission_id = _normalize_uuid(submission_id, field_name="submission_id")
    submission_row = db.scalars(
        select(SubmissionModel)
        .join(ReviewSessionModel, ReviewSessionModel.id == SubmissionModel.session_id)
        .where(SubmissionModel.id == normalized_submission_id)
        .where(SubmissionModel.session_id == normalized_session_id)
        .where(owned_by(owner_sub))
    ).first()
    if submission_row is None:
        raise submission_not_found(normalized_submission_id, normalized_session_id)
    return submission_row

def _submission_validation_blocking_reason(
    field: CurationDraftFieldSchema | None,
    validation_result: FieldValidationResult,
) -> str | None:
    if _field_validation_is_warning_only(field):
        return None

    field_label = field.label if field is not None else "A submission field"

    if validation_result.status == "invalid_format":
        return f"{field_label} is empty or invalid."
    if validation_result.status == "ambiguous":
        return f"{field_label} is still ambiguous."
    if validation_result.status == "not_found":
        return f"{field_label} could not be resolved."
    if validation_result.status == "conflict":
        return f"{field_label} has conflicting validation results."

    return None


def _field_validation_is_warning_only(
    field: CurationDraftFieldSchema | None,
) -> bool:
    if field is None:
        return False

    validation_config = field.metadata.get("validation")
    if not isinstance(validation_config, Mapping):
        return False

    severity = validation_config.get("severity")
    return isinstance(severity, str) and severity.strip().lower() == "warning"


def _domain_envelope_candidate(candidate: CurationCandidate) -> bool:
    return (
        candidate.envelope_id is not None
        and candidate.object_id is not None
        and candidate.envelope_revision is not None
    )


def _stable_object_id(domain_object: CuratableObjectEnvelope) -> str:
    if domain_object.object_id is not None:
        return domain_object.object_id
    if domain_object.pending_ref_id is not None:
        return domain_object.pending_ref_id
    raise ValueError("Domain envelope object is missing object_id and pending_ref_id")


def _payload_value(payload: Mapping[str, Any], field_path: str) -> Any:
    current: Any = payload
    for part in parse_field_path(field_path):
        if isinstance(part, str):
            if not isinstance(current, Mapping) or part not in current:
                return _MISSING
            current = current[part]
            continue
        if (
            not isinstance(current, Sequence)
            or isinstance(current, (str, bytes, bytearray))
            or part >= len(current)
        ):
            return _MISSING
        current = current[part]
    return current


def _value_missing_or_blank(value: Any) -> bool:
    if value is _MISSING or value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, set, dict)):
        return len(value) == 0
    return False


def _object_id_by_ref(envelope: DomainEnvelope) -> dict[tuple[str, str], str]:
    object_id_by_ref: dict[tuple[str, str], str] = {}
    for domain_object in envelope.extracted_objects:
        stable_object_id = _stable_object_id(domain_object)
        if domain_object.object_id is not None:
            object_id_by_ref[("object_id", domain_object.object_id)] = stable_object_id
        if domain_object.pending_ref_id is not None:
            object_id_by_ref[("pending_ref_id", domain_object.pending_ref_id)] = (
                stable_object_id
            )
    return object_id_by_ref


def _finding_target(
    finding: ValidationFinding,
    object_id_by_ref: Mapping[tuple[str, str], str],
) -> tuple[str | None, str | None]:
    if finding.field_ref is not None:
        return (
            object_id_by_ref.get(finding.field_ref.object_ref.ref_key()),
            finding.field_ref.field_path,
        )
    if finding.object_ref is not None:
        return object_id_by_ref.get(finding.object_ref.ref_key()), None
    return None, None


def _finding_is_envelope_scoped(finding: ValidationFinding) -> bool:
    return finding.object_ref is None and finding.field_ref is None


def _readiness_blocker(
    *,
    envelope_id: str,
    object_id: str | None,
    field_path: str | None,
    severity: str,
    status_value: str,
    code: str,
    message: str,
    provider_refs: Mapping[str, Any] | None = None,
    projection_ref: Mapping[str, Any] | None = None,
    details: Mapping[str, Any] | None = None,
    canonical_finding_override: bool = False,
) -> CurationSubmissionReadinessBlocker:
    return CurationSubmissionReadinessBlocker(
        envelope_id=envelope_id,
        object_id=object_id,
        field_path=field_path,
        severity=severity,
        status=status_value,
        code=code,
        message=message,
        provider_refs=dict(provider_refs or {}),
        projection_ref=dict(projection_ref or {}),
        details=_readiness_blocker_details(
            details,
            canonical_finding_override=canonical_finding_override,
        ),
    )


def _readiness_blocker_details(
    details: Mapping[str, Any] | None,
    *,
    canonical_finding_override: bool = False,
) -> dict[str, Any]:
    normalized = dict(details or {})
    if canonical_finding_override:
        normalized.pop("curator_override", None)
        raw_validation_metadata = normalized.get("validation_metadata")
        metadata_sources = (
            (raw_validation_metadata,)
            if isinstance(raw_validation_metadata, Mapping)
            else ()
        )
    else:
        metadata_sources = _readiness_blocker_policy_metadata_sources(normalized)
    if any(_metadata_allows_curator_override(metadata) for metadata in metadata_sources):
        normalized["curator_override"] = {"allowed": True}
    return normalized


def _readiness_blocker_policy_metadata_sources(
    details: Mapping[str, Any],
) -> tuple[Mapping[str, Any], ...]:
    metadata_sources: list[Mapping[str, Any]] = [details]
    raw_validation_metadata = details.get("validation_metadata")
    if isinstance(raw_validation_metadata, Mapping):
        metadata_sources.append(raw_validation_metadata)
        raw_field_policy = raw_validation_metadata.get("field_policy")
        if isinstance(raw_field_policy, Mapping):
            metadata_sources.append(raw_field_policy)
    return tuple(metadata_sources)


def _projection_ref_payload(row: DomainEnvelopeProjectionIndex) -> dict[str, Any]:
    return {
        "envelope_id": row.envelope_id,
        "object_id": row.object_id,
        "envelope_revision": row.envelope_revision,
        "projection_type": row.projection_type,
        "projection_key": row.projection_key,
        "projection_status": row.projection_status,
        "schema_provider": row.schema_provider,
        "schema_ref": dict(row.schema_ref_json or {}),
        "object_model_ref": dict(row.object_model_ref_json or {}),
        "model_field_ref": dict(row.model_field_ref_json or {}),
    }


def _projection_refs_by_object(
    db: Session,
    *,
    envelope_ids: Sequence[str],
) -> dict[tuple[str, str], tuple[dict[str, Any], ...]]:
    if not envelope_ids:
        return {}
    projection_rows = db.scalars(
        select(DomainEnvelopeProjectionIndex).where(
            DomainEnvelopeProjectionIndex.envelope_id.in_(list(dict.fromkeys(envelope_ids)))
        )
    ).all()
    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in projection_rows:
        grouped.setdefault((row.envelope_id, row.object_id), []).append(
            _projection_ref_payload(row)
        )
    return {
        key: tuple(
            sorted(
                values,
                key=lambda item: (
                    str(item.get("projection_type") or ""),
                    str(item.get("projection_key") or ""),
                ),
            )
        )
        for key, values in grouped.items()
    }


def _loaded_domain_pack_for_envelope(envelope: DomainEnvelope) -> LoadedDomainPack | None:
    return resolve_curation_domain_pack_by_id(envelope.domain_pack_id)


def _field_definitions_for(
    object_definition: DomainPackObjectDefinition | None,
) -> dict[str, DomainPackFieldDefinition]:
    if object_definition is None:
        return {}
    return {
        field_definition.field_path: field_definition
        for field_definition in object_definition.fields
    }


def _metadata_provider_refs(*metadata_items: Mapping[str, Any]) -> dict[str, Any]:
    provider_refs: dict[str, Any] = {}
    for metadata in metadata_items:
        raw_provider_refs = metadata.get("provider_refs")
        if isinstance(raw_provider_refs, Mapping):
            provider_refs.update(dict(raw_provider_refs))
    return provider_refs


def _export_behavior_for(
    domain_object: CuratableObjectEnvelope,
    object_definition: DomainPackObjectDefinition | None,
) -> dict[str, Any]:
    behavior: dict[str, Any] = {}
    for metadata in (
        object_definition.metadata if object_definition is not None else {},
        domain_object.metadata,
    ):
        raw_behavior = metadata.get("export_behavior")
        if isinstance(raw_behavior, Mapping):
            behavior.update(dict(raw_behavior))
    return behavior


def _field_allows_curator_override(
    field_definition: DomainPackFieldDefinition | None,
    field_policy: FieldValidationPolicy | None = None,
) -> bool:
    if (
        field_definition is not None
        and _metadata_allows_curator_override(field_definition.metadata)
    ):
        return True
    return field_policy is not None and field_policy.curator_override_allowed


def _curator_override_for_field(
    domain_object: CuratableObjectEnvelope,
    field_path: str,
) -> Mapping[str, Any] | None:
    raw_overrides = domain_object.metadata.get("curator_overrides")
    if isinstance(raw_overrides, Mapping):
        raw_override = raw_overrides.get(field_path)
        if isinstance(raw_override, Mapping):
            return raw_override
    if isinstance(raw_overrides, Sequence) and not isinstance(
        raw_overrides, (str, bytes, bytearray)
    ):
        for raw_override in raw_overrides:
            if (
                isinstance(raw_override, Mapping)
                and raw_override.get("field_path") == field_path
            ):
                return raw_override

    raw_override = domain_object.metadata.get("curator_override")
    if isinstance(raw_override, Mapping) and raw_override.get("field_path") == field_path:
        return raw_override
    return None


def _curator_override_satisfies_policy(
    *,
    domain_object: CuratableObjectEnvelope,
    field_definition: DomainPackFieldDefinition | None,
    field_policy: FieldValidationPolicy | None = None,
    field_path: str,
) -> bool:
    override = _curator_override_for_field(domain_object, field_path)
    if override is None or not _field_allows_curator_override(
        field_definition,
        field_policy,
    ):
        return False
    return True


def _definition_state_blockers(
    *,
    envelope: DomainEnvelope,
    object_id: str,
    domain_object: CuratableObjectEnvelope,
    object_definition: DomainPackObjectDefinition | None,
    projection_ref: Mapping[str, Any],
    export_object_states: Sequence[DefinitionState] = (DefinitionState.STABLE,),
) -> list[CurationSubmissionReadinessBlocker]:
    blockers: list[CurationSubmissionReadinessBlocker] = []
    targets: list[tuple[str, DefinitionState, str, Mapping[str, Any]]] = []
    if envelope.schema_ref is not None and envelope.schema_ref.definition_state is not DefinitionState.STABLE:
        targets.append(
            (
                "domain_envelope.schema_ref",
                envelope.schema_ref.definition_state,
                "Envelope schema definition is not stable for export.",
                envelope.schema_ref.metadata,
            )
        )
    if domain_object.definition_state not in export_object_states:
        targets.append(
            (
                "domain_envelope.object",
                domain_object.definition_state,
                "Domain envelope object definition is not stable for export.",
                domain_object.metadata,
            )
        )
    if object_definition is not None and object_definition.definition_state not in export_object_states:
        targets.append(
            (
                "domain_pack.object_definition",
                object_definition.definition_state,
                "Domain-pack object definition is not stable for export.",
                object_definition.metadata,
            )
        )

    for source, definition_state, message, metadata in targets:
        blockers.append(
            _readiness_blocker(
                envelope_id=envelope.envelope_id,
                object_id=object_id,
                field_path=None,
                severity=ValidationFindingSeverity.BLOCKER.value,
                status_value="definition_state",
                code="domain_envelope.definition_state_blocked",
                message=message,
                provider_refs=_metadata_provider_refs(metadata),
                projection_ref=projection_ref,
                details={
                    "definition_state": definition_state.value,
                    "source": source,
                },
            )
        )
    return blockers


def _export_behavior_blockers(
    *,
    envelope: DomainEnvelope,
    object_id: str,
    domain_object: CuratableObjectEnvelope,
    object_definition: DomainPackObjectDefinition | None,
    projection_ref: Mapping[str, Any],
) -> list[CurationSubmissionReadinessBlocker]:
    behavior = _export_behavior_for(domain_object, object_definition)
    if not behavior:
        return []

    blockers: list[CurationSubmissionReadinessBlocker] = []
    status_value = str(behavior.get("status") or behavior.get("mode") or "").strip().lower()
    flags_block_export = any(behavior.get(flag) is False for flag in _NON_EXPORTABLE_FLAGS)
    if status_value in _BLOCKING_EXPORT_STATUSES or flags_block_export:
        reason = str(behavior.get("reason") or "Domain-pack export policy blocks this object.")
        blockers.append(
            _readiness_blocker(
                envelope_id=envelope.envelope_id,
                object_id=object_id,
                field_path=None,
                severity=ValidationFindingSeverity.BLOCKER.value,
                status_value="blocked",
                code="domain_envelope.export_behavior_blocked",
                message=reason,
                provider_refs=_metadata_provider_refs(domain_object.metadata),
                projection_ref=projection_ref,
                details={"export_behavior": behavior},
            )
        )

    raw_required_context = behavior.get("required_export_context_fields") or ()
    if isinstance(raw_required_context, Sequence) and not isinstance(
        raw_required_context, (str, bytes, bytearray)
    ):
        for field_path in raw_required_context:
            if not isinstance(field_path, str) or not field_path.strip():
                continue
            normalized_field_path = field_path.strip()
            value = (
                _payload_value(domain_object.payload, normalized_field_path)
                if field_path_exists(domain_object.payload, normalized_field_path)
                else _MISSING
            )
            if _value_missing_or_blank(value):
                blockers.append(
                    _readiness_blocker(
                        envelope_id=envelope.envelope_id,
                        object_id=object_id,
                        field_path=normalized_field_path,
                        severity=ValidationFindingSeverity.BLOCKER.value,
                        status_value="missing_host_context",
                        code="domain_envelope.missing_export_context",
                        message=(
                            "Required export host context is missing: "
                            f"{normalized_field_path}."
                        ),
                        provider_refs=_metadata_provider_refs(domain_object.metadata),
                        projection_ref=projection_ref,
                        details={"export_behavior": behavior},
                    )
                )
    return blockers


def _pack_export_policy_blockers(
    *,
    domain_pack: LoadedDomainPack | None,
    envelope: DomainEnvelope,
    object_id: str,
    projection_ref: Mapping[str, Any],
) -> list[CurationSubmissionReadinessBlocker]:
    if domain_pack is None:
        return [
            _readiness_blocker(
                envelope_id=envelope.envelope_id,
                object_id=object_id,
                field_path=None,
                severity=ValidationFindingSeverity.BLOCKER.value,
                status_value="missing_domain_pack",
                code="domain_envelope.domain_pack_unavailable",
                message="Domain-pack metadata is not available for export readiness checks.",
                projection_ref=projection_ref,
                details={"domain_pack_id": envelope.domain_pack_id},
            )
        ]

    raw_policy = domain_pack.metadata.metadata.get("export_blocker_policy")
    if not isinstance(raw_policy, Mapping):
        return []
    if str(raw_policy.get("status") or "").strip().lower() not in _BLOCKING_EXPORT_STATUSES:
        return []
    return [
        _readiness_blocker(
            envelope_id=envelope.envelope_id,
            object_id=object_id,
            field_path=None,
            severity=ValidationFindingSeverity.BLOCKER.value,
            status_value="blocked",
            code="domain_envelope.pack_export_policy_blocked",
            message=str(
                raw_policy.get("reason")
                or "Domain-pack export policy blocks this envelope."
            ),
            projection_ref=projection_ref,
            details={"export_blocker_policy": dict(raw_policy)},
        )
    ]


def _field_policy_blockers(
    *,
    registry: DomainPackValidationRegistry | None,
    envelope: DomainEnvelope,
    object_id: str,
    domain_object: CuratableObjectEnvelope,
    field_definitions: Mapping[str, DomainPackFieldDefinition],
    field_policies: Mapping[str, FieldValidationPolicy],
    projection_ref: Mapping[str, Any],
) -> tuple[list[CurationSubmissionReadinessBlocker], list[str]]:
    blockers: list[CurationSubmissionReadinessBlocker] = []
    warnings: list[str] = []

    # A filled identity used to bypass the missing-field gate, even for an
    # unverified override. Check the current value and scope, never old audit entries.
    picker_fields: dict[str, list[str]] = {}
    if registry is not None:
        for target in (*picker_targets(registry, envelope, domain_object), *typeahead_targets(registry, envelope, domain_object)):
            match = target.match
            if (
                match.object_envelope is domain_object
                and match.field_definition is not None
                and match.field_path is not None
            ):
                picker_fields.setdefault(match.field_definition.field_path, []).append(match.field_path)
            value = domain_object.payload if target.value_path == "" else _payload_value(domain_object.payload, target.value_path)
            if not isinstance(value, Mapping) or value.get(LOOKUP_OUTCOME_KEY) != OUTCOME_CURATOR_OVERRIDE:
                continue
            if not match.binding.curator_override_allowed and not target.verified(value):
                blocker_path = match.field_path or (target.value_path or target.spec.identity_keys[0])
                blockers.append(_readiness_blocker(
                    envelope_id=envelope.envelope_id, object_id=object_id,
                    field_path=blocker_path, severity=ValidationFindingSeverity.BLOCKER.value,
                    status_value="open", code="domain_envelope.curator_override_not_allowed",
                    message=f"Select a verified option for {target.value_path or blocker_path}.",
                    projection_ref=projection_ref,
                ))

    for field_path, policy in sorted(field_policies.items()):
        field_definition = field_definitions.get(field_path)
        field_is_gate = policy.required or policy.blocking
        if not field_is_gate and policy.definition_state is DefinitionState.STABLE:
            continue

        provider_refs = dict(policy.provider_refs or {})
        if field_definition is not None:
            provider_refs.update(_metadata_provider_refs(field_definition.metadata))

        if field_is_gate and policy.definition_state is not DefinitionState.STABLE:
            blockers.append(
                _readiness_blocker(
                    envelope_id=envelope.envelope_id,
                    object_id=object_id,
                    field_path=field_path,
                    severity=ValidationFindingSeverity.BLOCKER.value,
                    status_value="definition_state",
                    code="domain_envelope.field_definition_state_blocked",
                    message=(
                        "Domain-pack field definition is not stable for "
                        "blocking validation: "
                        f"{field_path}."
                    ),
                    provider_refs=provider_refs,
                    projection_ref=projection_ref,
                    details=policy.identity_details(),
                )
            )

        if not field_is_gate:
            continue

        # A bare nested field cannot be walked through an array. The same
        # binding fan-out used for selection supplies its concrete paths.
        paths = picker_fields.get(field_path, [field_path])
        if all(not _value_missing_or_blank(_payload_value(domain_object.payload, path)) for path in paths):
            continue

        if _curator_override_satisfies_policy(
            domain_object=domain_object,
            field_definition=field_definition,
            field_policy=policy,
            field_path=field_path,
        ):
            warnings.append(
                f"Curator override accepted for blocking field {field_path}."
            )
            continue

        override_exists = _curator_override_for_field(domain_object, field_path) is not None
        code = (
            "domain_envelope.curator_override_not_allowed"
            if override_exists
            else "domain_envelope.required_field_missing"
        )
        message = (
            f"Curator override is not allowed for blocking field {field_path}."
            if override_exists
            else f"Required blocking field is missing: {field_path}."
        )
        blockers.append(
            _readiness_blocker(
                envelope_id=envelope.envelope_id,
                object_id=object_id,
                field_path=field_path,
                severity=ValidationFindingSeverity.BLOCKER.value,
                status_value="open",
                code=code,
                message=message,
                provider_refs=provider_refs,
                projection_ref=projection_ref,
                details=policy.identity_details(),
            )
        )

    return blockers, warnings


def _validation_finding_blockers(
    *,
    envelope: DomainEnvelope,
    object_id: str,
    object_id_by_ref: Mapping[tuple[str, str], str],
    projection_ref: Mapping[str, Any],
) -> list[CurationSubmissionReadinessBlocker]:
    blockers: list[CurationSubmissionReadinessBlocker] = []
    for finding_index, finding in enumerate(envelope.validation_findings):
        target_object_id, field_path = _finding_target(finding, object_id_by_ref)
        envelope_scoped = _finding_is_envelope_scoped(finding)
        if not envelope_scoped and target_object_id != object_id:
            continue
        if not _finding_blocks_readiness(finding):
            continue
        if finding.status is ValidationFindingStatus.RESOLVED:
            continue
        if finding.status is ValidationFindingStatus.WAIVED and _finding_waiver_allowed(
            finding
        ):
            continue
        code = finding.code or (
            "domain_envelope.validation_finding_waiver_not_allowed"
            if finding.status is ValidationFindingStatus.WAIVED
            else "domain_envelope.validation_finding_open"
        )
        blockers.append(
            _readiness_blocker(
                envelope_id=envelope.envelope_id,
                object_id=target_object_id,
                field_path=field_path,
                severity=finding.severity.value,
                status_value=finding.status.value,
                code=code,
                message=finding.message,
                provider_refs=_metadata_provider_refs(finding.details),
                projection_ref=(
                    projection_ref
                    if not envelope_scoped
                    else {
                        "envelope_id": envelope.envelope_id,
                        "envelope_revision": projection_ref["envelope_revision"],
                    }
                ),
                details={
                    **dict(finding.details or {}),
                    "finding_index": finding_index,
                    "finding_id": finding.finding_id,
                },
                canonical_finding_override=True,
            )
        )
    return blockers


def _finding_blocks_readiness(finding: ValidationFinding) -> bool:
    from src.lib.validation_history.assessments import FINDING_CODE
    if finding.code == FINDING_CODE:
        return True
    details = finding.details or {}
    validation_metadata = details.get("validation_metadata")
    if not isinstance(validation_metadata, Mapping):
        return False

    binding_state = _normalized_optional_string(
        validation_metadata.get("binding_state"),
        field_name="validation_metadata.binding_state",
    )
    if binding_state is not None and binding_state != "active":
        return False

    return _policy_metadata_blocks_readiness(validation_metadata)


def _policy_metadata_blocks_readiness(metadata: Mapping[str, Any]) -> bool:
    blocking = metadata.get("blocking") is True
    required = metadata.get("required") is True
    if blocking and not required:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                "Active validator binding policy cannot set blocking: true "
                "unless required: true"
            ),
        )
    if blocking and required:
        return True

    field_policy = metadata.get("field_policy")
    if isinstance(field_policy, Mapping):
        return _policy_metadata_blocks_readiness(field_policy)
    return False


def _finding_waiver_allowed(finding: ValidationFinding) -> bool:
    details = finding.details or {}
    raw_validation_metadata = details.get("validation_metadata")
    return (
        isinstance(raw_validation_metadata, Mapping)
        and _metadata_allows_curator_override(raw_validation_metadata)
    )


def _domain_object_for_id(
    envelope: DomainEnvelope,
    object_id: str,
) -> CuratableObjectEnvelope | None:
    for domain_object in envelope.extracted_objects:
        if object_id in {
            value
            for value in (domain_object.object_id, domain_object.pending_ref_id)
            if value is not None
        }:
            return domain_object
    return None


def _build_domain_envelope_object_context(
    *,
    candidate: CurationCandidate,
    envelope_row: DomainEnvelopeModel,
    envelope: DomainEnvelope,
    expected_revision: int,
    projection_refs: tuple[dict[str, Any], ...],
    db: Session | None = None,
    active_groups: Sequence[str] = (),
    user_id: str | int | None = None,
    export_object_states: Sequence[DefinitionState] = (DefinitionState.STABLE,),
) -> _DomainEnvelopeObjectContext:
    object_id = str(candidate.object_id)
    projection_ref = projection_refs[0] if projection_refs else {
        "envelope_id": envelope.envelope_id,
        "object_id": object_id,
        "envelope_revision": envelope_row.revision,
    }
    blockers: list[CurationSubmissionReadinessBlocker] = []
    warnings: list[str] = []

    if envelope_row.revision != expected_revision:
        return _DomainEnvelopeObjectContext(
            candidate_id=str(candidate.id),
            envelope_row=envelope_row,
            envelope=None,
            domain_object=None,
            projection_refs=projection_refs,
            blockers=(
                _readiness_blocker(
                    envelope_id=envelope_row.envelope_id,
                    object_id=object_id,
                    field_path=None,
                    severity=ValidationFindingSeverity.BLOCKER.value,
                    status_value="stale_revision",
                    code="domain_envelope.stale_revision",
                    message=(
                        f"Domain envelope {envelope_row.envelope_id} is at revision "
                        f"{envelope_row.revision}, not expected revision {expected_revision}."
                    ),
                    projection_ref=projection_ref,
                    details={
                        "expected_revision": expected_revision,
                        "actual_revision": envelope_row.revision,
                    },
                ),
            ),
        )

    domain_object = _domain_object_for_id(envelope, object_id)
    if domain_object is None:
        return _DomainEnvelopeObjectContext(
            candidate_id=str(candidate.id),
            envelope_row=envelope_row,
            envelope=envelope,
            domain_object=None,
            projection_refs=projection_refs,
            blockers=(
                _readiness_blocker(
                    envelope_id=envelope.envelope_id,
                    object_id=object_id,
                    field_path=None,
                    severity=ValidationFindingSeverity.BLOCKER.value,
                    status_value="missing_object",
                    code="domain_envelope.object_not_found",
                    message="Domain envelope object was not found at the expected revision.",
                    projection_ref=projection_ref,
                    details={"expected_revision": expected_revision},
                ),
            ),
        )

    domain_pack = _loaded_domain_pack_for_envelope(envelope)
    profile_context = None
    if domain_pack is not None:
        from src.lib.domain_packs.profile_validation import resolve_envelope_profile_validation, profile_dispatch_matches
        profile_context = resolve_envelope_profile_validation(envelope, domain_pack, db=db,
                                                              active_group_ids=active_groups, user_id=user_id)
        if profile_context is not None:
            domain_pack = profile_context.registry.domain_pack
            _, live_findings, _ = profile_dispatch_matches(envelope, profile_context,
                                                         authenticated_groups=active_groups)
            envelope = envelope.model_copy(update={"validation_findings": [*envelope.validation_findings, *live_findings]})
    registry = (
        profile_context.registry if profile_context is not None else DomainPackValidationRegistry.from_domain_pack(domain_pack)
        if domain_pack is not None
        else None
    )
    object_definition = (
        registry.object_definitions_by_type.get(domain_object.object_type)
        if registry is not None
        else None
    )
    field_definitions = _field_definitions_for(object_definition)
    field_policies = {
        policy.field_path: policy
        for policy in (registry.field_policies if registry is not None else ())
        if policy.object_type == domain_object.object_type
    }

    blockers.extend(
        _pack_export_policy_blockers(
            domain_pack=domain_pack,
            envelope=envelope,
            object_id=object_id,
            projection_ref=projection_ref,
        )
    )
    blockers.extend(
        _definition_state_blockers(
            export_object_states=export_object_states,
            envelope=envelope,
            object_id=object_id,
            domain_object=domain_object,
            object_definition=object_definition,
            projection_ref=projection_ref,
        )
    )
    blockers.extend(
        _export_behavior_blockers(
            envelope=envelope,
            object_id=object_id,
            domain_object=domain_object,
            object_definition=object_definition,
            projection_ref=projection_ref,
        )
    )
    # Closed profile conformance was checked above, including nested arrays.
    # The packaged flat field checker cannot express that recursive contract.
    field_blockers, field_warnings = ([], []) if profile_context is not None else _field_policy_blockers(
        registry=registry,
        envelope=envelope,
        object_id=object_id,
        domain_object=domain_object,
        field_definitions=field_definitions,
        field_policies=field_policies,
        projection_ref=projection_ref,
    )
    blockers.extend(field_blockers)
    warnings.extend(field_warnings)
    blockers.extend(
        _validation_finding_blockers(
            envelope=envelope,
            object_id=object_id,
            object_id_by_ref=_object_id_by_ref(envelope),
            projection_ref=projection_ref,
        )
    )

    context = _DomainEnvelopeObjectContext(
        candidate_id=str(candidate.id),
        envelope_row=envelope_row,
        envelope=envelope,
        domain_object=domain_object,
        object_definition=object_definition,
        field_definitions=field_definitions,
        field_policies=field_policies,
        projection_refs=projection_refs,
        blockers=tuple(blockers),
        warnings=tuple(dedupe(warnings)),
    )
    adapter_blockers = _adapter_domain_envelope_readiness_blockers(
        candidate=candidate,
        context=context,
    )
    if adapter_blockers:
        blockers.extend(adapter_blockers)
        return replace(context, blockers=tuple(blockers))

    return context


def _build_domain_envelope_submission_context(
    *,
    db: Session,
    candidates: Mapping[str, CurationCandidate],
    target_candidate_ids: Sequence[str],
    expected_envelope_revisions: Mapping[str, int] | None = None,
    active_groups: Sequence[str] = (),
    user_id: str | int | None = None,
    export_object_states: Sequence[DefinitionState] = (DefinitionState.STABLE,),
) -> _DomainEnvelopeSubmissionContext:
    expected_revisions = dict(expected_envelope_revisions or {})
    for envelope_id, revision in expected_revisions.items():
        if not envelope_id.strip() or revision < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Expected envelope revisions must be positive integers keyed by envelope_id",
            )

    domain_candidates = [
        candidates[candidate_id]
        for candidate_id in target_candidate_ids
        if candidate_id in candidates and _domain_envelope_candidate(candidates[candidate_id])
    ]
    domain_envelope_ids = [
        str(candidate.envelope_id)
        for candidate in domain_candidates
        if candidate.envelope_id is not None
    ]
    unknown_expected_envelopes = sorted(set(expected_revisions) - set(domain_envelope_ids))
    if unknown_expected_envelopes:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Expected envelope revision supplied for envelope(s) outside the "
                f"submission request: {', '.join(unknown_expected_envelopes)}"
            ),
        )
    if not domain_candidates:
        return _DomainEnvelopeSubmissionContext()

    envelope_rows = {
        row.envelope_id: row
        for row in db.scalars(
            select(DomainEnvelopeModel).where(
                DomainEnvelopeModel.envelope_id.in_(list(dict.fromkeys(domain_envelope_ids)))
            )
        ).all()
    }
    projection_refs = _projection_refs_by_object(db, envelope_ids=domain_envelope_ids)

    object_contexts: dict[str, _DomainEnvelopeObjectContext] = {}
    envelope_snapshots: dict[str, dict[str, Any]] = {}

    for candidate in domain_candidates:
        candidate_id = str(candidate.id)
        envelope_id = str(candidate.envelope_id)
        object_id = str(candidate.object_id)
        row = envelope_rows.get(envelope_id)
        expected_revision = expected_revisions.get(
            envelope_id,
            int(row.revision) if row is not None else int(candidate.envelope_revision or 0),
        )
        object_projection_refs = projection_refs.get((envelope_id, object_id), ())
        projection_ref = object_projection_refs[0] if object_projection_refs else {
            "envelope_id": envelope_id,
            "object_id": object_id,
            "envelope_revision": expected_revision,
        }
        if row is None:
            object_contexts[candidate_id] = _DomainEnvelopeObjectContext(
                candidate_id=candidate_id,
                envelope_row=None,
                envelope=None,
                domain_object=None,
                projection_refs=object_projection_refs,
                blockers=(
                    _readiness_blocker(
                        envelope_id=envelope_id,
                        object_id=object_id,
                        field_path=None,
                        severity=ValidationFindingSeverity.BLOCKER.value,
                        status_value="missing_envelope",
                        code="domain_envelope.not_found",
                        message="Domain envelope was not found for export/submission.",
                        projection_ref=projection_ref,
                    ),
                ),
            )
            continue

        envelope = DomainEnvelope.model_validate(row.envelope_json)
        review_problem = None
        reference = envelope.metadata.get("selected_projection")
        history_reference = envelope.metadata.get("validation_history") or {}
        if reference is None:
            review_problem = "Explicit review and selected-value publication are required."
        elif not user_id or not history_reference.get("session_id"):
            review_problem = "Authenticated selection scope is unavailable."
        else:
            from src.lib.validation_history.projection import read_published_projection_in_transaction
            from src.lib.validation_history.store import HistoryScope, HistoryConflict
            try:
                envelope, _ = read_published_projection_in_transaction(
                    db, HistoryScope(str(user_id), str(row.document_id), history_reference["session_id"]),
                    reference, finalized=True,
                )
            except HistoryConflict:
                review_problem = "The selected annotation is pending, stale, or structurally incomplete."
        context = _build_domain_envelope_object_context(
            export_object_states=export_object_states,
            db=db, user_id=user_id,
            active_groups=active_groups,
            candidate=candidate,
            envelope_row=row,
            envelope=envelope,
            expected_revision=expected_revision,
            projection_refs=object_projection_refs,
        )
        if review_problem is not None:
            from dataclasses import replace
            context = replace(context, blockers=(*context.blockers, _readiness_blocker(
                envelope_id=envelope_id, object_id=object_id, field_path=None,
                severity=ValidationFindingSeverity.BLOCKER.value,
                status_value="pending", code="domain_envelope.machine_review_pending",
                message=review_problem, projection_ref=projection_ref,
            )))
        object_contexts[candidate_id] = context
        if row.revision == expected_revision and envelope_id not in envelope_snapshots:
            from src.lib.curation_workspace.workspace_layout import (
                has_persisted_layout_hidden,
                is_supporting_layout_hidden,
                is_visible_candidate,
            )

            # Exclude rule-hidden records from reference pull-in, while preserving
            # clean hidden supporting reference rows so visible primary annotations
            # retain their linked supporting references on submit.
            hidden_object_ids = {
                str(item.object_id)
                for item in candidates.values()
                if item.envelope_id == envelope_id
                and item.object_id is not None
                and has_persisted_layout_hidden(item)
                and not is_supporting_layout_hidden(item)
            }
            envelope_snapshots[envelope_id] = _domain_envelope_snapshot(
                envelope_row=row,
                envelope=envelope,
                selected_object_ids=[
                    str(item.object_id)
                    for item in domain_candidates
                    if item.envelope_id == envelope_id
                    and item.object_id is not None
                    and is_visible_candidate(item)
                ],
                excluded_object_ids=hidden_object_ids,
            )

    return _DomainEnvelopeSubmissionContext(
        object_contexts=object_contexts,
        envelope_snapshots=envelope_snapshots,
    )


def _domain_envelope_snapshot(
    *,
    envelope_row: DomainEnvelopeModel,
    envelope: DomainEnvelope,
    selected_object_ids: Sequence[str],
    excluded_object_ids: Sequence[str] | set[str] | frozenset[str] = (),
) -> dict[str, Any]:
    excluded = set(excluded_object_ids)
    selected = set(selected_object_ids) - excluded
    object_id_by_ref = _object_id_by_ref(envelope)
    included_object_ids = _selected_object_ids_with_references(
        envelope,
        selected,
        object_id_by_ref,
        excluded_object_ids=excluded,
    )
    selected_objects = [
        domain_object.model_dump(mode="json")
        for domain_object in envelope.extracted_objects
        if _stable_object_id(domain_object) in included_object_ids
    ]
    return {
        "envelope_id": envelope.envelope_id,
        "envelope_revision": envelope_row.revision,
        "domain_pack_id": envelope.domain_pack_id,
        "domain_pack_version": envelope.domain_pack_version,
        "status": envelope.status.value,
        "schema_provider": envelope_row.schema_provider,
        "schema_ref": dict(envelope_row.schema_ref_json or {}),
        "object_model_ref": dict(envelope_row.object_model_ref_json or {}),
        "model_field_ref": dict(envelope_row.model_field_ref_json or {}),
        "selected_object_ids": sorted(selected),
        "extracted_objects": selected_objects,
        "validation_findings": [
            finding.model_dump(mode="json")
            for finding in envelope.validation_findings
            if _finding_is_envelope_scoped(finding)
            or _finding_target(finding, object_id_by_ref)[0] in selected
        ],
        "metadata": dict(envelope.metadata or {}),
    }


def _selected_object_ids_with_references(
    envelope: DomainEnvelope,
    selected_object_ids: set[str],
    object_id_by_ref: dict[tuple[str, str], str],
    *,
    excluded_object_ids: set[str] | frozenset[str] = frozenset(),
) -> set[str]:
    objects_by_id = {
        _stable_object_id(domain_object): domain_object
        for domain_object in envelope.extracted_objects
    }
    included = {
        object_id
        for object_id in selected_object_ids
        if object_id in objects_by_id and object_id not in excluded_object_ids
    }
    pending = list(included)

    while pending:
        object_id = pending.pop()
        domain_object = objects_by_id[object_id]
        referenced_ids = [
            object_id_by_ref.get(ref.ref_key()) for ref in domain_object.object_refs
        ]
        referenced_ids.extend(
            object_id_by_ref.get(field_ref.object_ref.ref_key())
            for field_ref in domain_object.field_refs
        )
        for referenced_id in referenced_ids:
            if (
                referenced_id is not None
                and referenced_id not in excluded_object_ids
                and referenced_id not in included
            ):
                included.add(referenced_id)
                pending.append(referenced_id)

    return included


def _candidate_submission_readiness(
    candidate: CurationCandidate,
    validation_snapshot: CurationValidationSnapshotSchema | None,
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
) -> CurationCandidateSubmissionReadiness:
    draft = _draft_detail(candidate.draft)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {candidate.id} is missing its draft payload",
        )

    from src.lib.curation_workspace.workspace_layout import (
        is_layout_hidden,
        is_supporting_layout_hidden,
    )

    blocking_reasons: list[str] = []
    warnings: list[str] = []
    if candidate.candidate_metadata.get("record_retired", False):
        blocking_reasons.append("Record is retired and excluded from current results.")
    if is_layout_hidden(candidate):
        if is_supporting_layout_hidden(candidate):
            blocking_reasons.append(
                "Supporting reference record is excluded from direct submission; "
                "it remains linked when visible primary records are submitted."
            )
        else:
            blocking_reasons.append(
                "Record is hidden by this flow's Curation window layout and excluded from submission."
            )

    receipt = candidate.execution_receipt
    if (receipt is not None
            and receipt["output_contract"]["output_mode"] == "profile_bound_generic"
            and not _domain_envelope_candidate(candidate)):
        blocking_reasons.append("Explicit review and selected-value publication are required.")

    if candidate.status == CurationCandidateStatus.PENDING:
        blocking_reasons.append("Candidate is still pending curator review.")
    elif candidate.status == CurationCandidateStatus.REJECTED:
        blocking_reasons.append("Candidate was rejected and is excluded from submission.")
    elif candidate.status != CurationCandidateStatus.ACCEPTED:
        blocking_reasons.append(
            f"Candidate status {candidate.status.value} is not eligible for submission."
        )

    field_map = {
        field.field_key: field
        for field in draft.fields
    }
    field_results = (
        validation_snapshot.field_results
        if validation_snapshot is not None
        else {}
    )
    domain_envelope_candidate = (
        domain_context is not None
        and domain_context.has_domain_candidate(str(candidate.id))
    )
    for field_key, validation_result in field_results.items():
        if not domain_envelope_candidate:
            blocking_reason = _submission_validation_blocking_reason(
                field_map.get(field_key),
                validation_result,
            )
            if blocking_reason is not None:
                blocking_reasons.append(blocking_reason)
        warnings.extend(validation_result.warnings)

    blockers = list(
        domain_context.blockers_for(str(candidate.id))
        if domain_context is not None
        else ()
    )
    blocking_reasons.extend(blocker.message for blocker in blockers)
    if domain_context is not None:
        warnings.extend(domain_context.warnings_for(str(candidate.id)))

    return CurationCandidateSubmissionReadiness(
        candidate_id=str(candidate.id),
        ready=candidate.status == CurationCandidateStatus.ACCEPTED and not blocking_reasons,
        blocking_reasons=dedupe(blocking_reasons),
        warnings=dedupe(warnings),
        blockers=blockers,
    )


def _submission_candidate_bundle(
    candidate: CurationCandidate,
) -> dict[str, Any]:
    draft = _draft_detail(candidate.draft)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {candidate.id} is missing its draft payload",
        )

    return {
        "candidate_id": str(candidate.id),
        "adapter_key": candidate.adapter_key,
        "display_label": candidate.display_label,
        "secondary_label": candidate.secondary_label,
        "fields": {
            field.field_key: field.value
            for field in draft.fields
        },
        "draft_fields": [
            field.model_dump(mode="json", exclude=_DRAFT_FIELD_SUBMISSION_EXCLUDE)
            for field in draft.fields
        ],
        "metadata": dict(candidate.candidate_metadata or {}),
        "normalized_payload": dict(candidate.normalized_payload or {}),
    }


def _domain_envelope_candidate_bundle(
    candidate: CurationCandidate,
    domain_context: _DomainEnvelopeSubmissionContext,
) -> dict[str, Any] | None:
    context = _domain_envelope_object_context_for_submission(
        candidate,
        domain_context,
    )
    if context is None:
        return None

    return _domain_envelope_candidate_payload(candidate, context)


def _domain_envelope_object_context_for_submission(
    candidate: CurationCandidate,
    domain_context: _DomainEnvelopeSubmissionContext,
) -> _DomainEnvelopeObjectContext | None:
    context = domain_context.object_contexts.get(str(candidate.id))
    if (
        context is None
        or context.envelope_row is None
        or context.envelope is None
        or context.domain_object is None
        or context.blockers
    ):
        return None
    return context


def _domain_envelope_candidate_payload(
    candidate: CurationCandidate,
    context: _DomainEnvelopeObjectContext,
) -> dict[str, Any]:
    domain_object = context.domain_object
    if (
        context.envelope_row is None
        or context.envelope is None
        or domain_object is None
    ):
        raise ValueError("Domain-envelope candidate context is incomplete")

    object_id = _stable_object_id(domain_object)
    object_definition = context.object_definition
    return {
        "candidate_id": str(candidate.id),
        "adapter_key": candidate.adapter_key,
        "display_label": candidate.display_label,
        "secondary_label": candidate.secondary_label,
        "semantic_source": "domain_envelope.extracted_objects",
        "projection_ref": {
            "envelope_id": context.envelope.envelope_id,
            "object_id": object_id,
            "envelope_revision": context.envelope_row.revision,
        },
        "envelope_id": context.envelope.envelope_id,
        "envelope_revision": context.envelope_row.revision,
        "domain_pack_id": context.envelope.domain_pack_id,
        "domain_pack_version": context.envelope.domain_pack_version,
        "object_id": object_id,
        "object_type": domain_object.object_type,
        "object_role": domain_object.object_role,
        "object_status": domain_object.status.value,
        "definition_state": domain_object.definition_state.value,
        "payload": dict(domain_object.payload),
        "object": domain_object.model_dump(mode="json"),
        "schema_ref": (
            domain_object.schema_ref.model_dump(mode="json")
            if domain_object.schema_ref is not None
            else {}
        ),
        "object_model_ref": {
            "envelope": dict(context.envelope_row.object_model_ref_json or {}),
            "definition": (
                object_definition.model_dump(mode="json")
                if object_definition is not None
                else None
            ),
        },
        "model_field_ref": dict(context.envelope_row.model_field_ref_json or {}),
        "projection_refs": list(context.projection_refs),
        "provider_refs": _metadata_provider_refs(domain_object.metadata),
        "metadata": {
            "semantic_source": "domain_envelope.extracted_objects",
            "candidate_metadata": dict(candidate.candidate_metadata or {}),
        },
    }


def _adapter_domain_envelope_readiness_blockers(
    *,
    candidate: CurationCandidate,
    context: _DomainEnvelopeObjectContext,
) -> tuple[CurationSubmissionReadinessBlocker, ...]:
    export_adapter = _export_adapter_registry().get(candidate.adapter_key)
    if export_adapter is None:
        return ()

    return tuple(
        _coerce_readiness_blocker(blocker)
        for blocker in export_adapter.domain_envelope_readiness_blockers(
            candidate=_domain_envelope_candidate_payload(candidate, context),
        )
    )


def _coerce_readiness_blocker(blocker: Any) -> CurationSubmissionReadinessBlocker:
    if isinstance(blocker, CurationSubmissionReadinessBlocker):
        return blocker
    if hasattr(blocker, "model_dump"):
        # Adapter packages can load an equivalent Pydantic model class from a
        # different module identity; normalize it at this boundary.
        return CurationSubmissionReadinessBlocker.model_validate(
            blocker.model_dump(mode="json")
        )
    return CurationSubmissionReadinessBlocker.model_validate(blocker)


def _non_envelope_ready_candidates(
    ready_candidates: Sequence[CurationCandidate],
    domain_context: _DomainEnvelopeSubmissionContext | None,
) -> list[CurationCandidate]:
    if domain_context is None:
        return list(ready_candidates)
    return [
        candidate
        for candidate in ready_candidates
        if not domain_context.has_domain_candidate(str(candidate.id))
    ]


def _domain_envelope_candidate_bundles(
    ready_candidates: Sequence[CurationCandidate],
    domain_context: _DomainEnvelopeSubmissionContext | None,
) -> list[dict[str, Any]]:
    if domain_context is None:
        return []
    bundles: list[dict[str, Any]] = []
    for candidate in ready_candidates:
        bundle = _domain_envelope_candidate_bundle(candidate, domain_context)
        if bundle is not None:
            bundles.append(bundle)
    return bundles


def _readiness_blocker_payloads(
    readiness: Sequence[CurationCandidateSubmissionReadiness],
) -> list[dict[str, Any]]:
    return [
        blocker.model_dump(mode="json")
        for item in readiness
        for blocker in item.blockers
    ]


def _dedupe_envelope_scoped_readiness(
    readiness: Sequence[CurationCandidateSubmissionReadiness],
) -> list[CurationCandidateSubmissionReadiness]:
    """Keep one structured envelope blocker while every affected object stays blocked."""

    seen: set[tuple[str, str | None, tuple[str, str]]] = set()
    normalized: list[CurationCandidateSubmissionReadiness] = []
    for item in readiness:
        blockers: list[CurationSubmissionReadinessBlocker] = []
        blocking_reasons = list(item.blocking_reasons)
        for blocker in item.blockers:
            if blocker.object_id is not None or blocker.field_path is not None:
                blockers.append(blocker)
                continue
            finding_id = blocker.details.get("finding_id")
            finding_index = blocker.details.get("finding_index")
            if finding_id is not None and str(finding_id):
                identity = ("finding_id", str(finding_id))
            elif isinstance(finding_index, int):
                identity = ("finding_index", str(finding_index))
            else:
                identity = (
                    "blocker",
                    f"{blocker.status}\0{blocker.severity}\0{blocker.message}",
                )
            key = (blocker.envelope_id, blocker.code, identity)
            if key in seen:
                reason = (
                    f"Envelope-level validation blocks objects from {blocker.envelope_id}."
                )
                if reason not in blocking_reasons:
                    blocking_reasons.append(reason)
                continue
            seen.add(key)
            blockers.append(blocker)
        normalized.append(
            item.model_copy(
                update={
                    "ready": item.ready and not blocking_reasons and not blockers,
                    "blocking_reasons": blocking_reasons,
                    "blockers": blockers,
                }
            )
        )
    return normalized


class _SharedSubmissionPreviewAdapter:
    """Default adapter-owned payload builder used when no custom builder is registered yet."""

    def __init__(self, adapter_key: str) -> None:
        self.adapter_key = adapter_key
        self.supported_submission_modes = tuple(SubmissionMode)
        self.supported_target_keys: tuple[str, ...] = ()

    def build_submission_payload(
        self,
        *,
        mode: SubmissionMode,
        target_key: str,
        payload_context: Mapping[str, Any],
    ) -> SubmissionPayloadContract:
        payload_json: dict[str, Any] = {
            "session_id": payload_context["session_id"],
            "adapter_key": self.adapter_key,
            "mode": mode.value,
            "target_key": target_key,
            "candidate_count": payload_context["candidate_count"],
            "candidates": payload_context["candidates"],
            "domain_envelope_candidates": payload_context["domain_envelope_candidates"],
            "domain_envelopes": payload_context["domain_envelopes"],
            "readiness_blockers": payload_context["readiness_blockers"],
        }
        document = payload_context.get("document")
        if document is not None:
            payload_json["document"] = document
        session_validation = payload_context.get("session_validation")
        if session_validation is not None:
            payload_json["session_validation"] = session_validation

        payload_kwargs: dict[str, Any] = {
            "mode": mode,
            "target_key": target_key,
            "adapter_key": self.adapter_key,
            "candidate_ids": payload_context["candidate_ids"],
            "payload_json": payload_json,
            "warnings": payload_context["warnings"],
        }

        return SubmissionPayloadContract(**payload_kwargs)


def _resolve_submission_domain_adapter(adapter_key: str) -> SubmissionDomainAdapter:
    return _SharedSubmissionPreviewAdapter(adapter_key)


def _default_submission_target_key(adapter_key: str) -> str:
    return f"{adapter_key}.default"


def _resolve_submission_preview_target_key(
    *,
    adapter_key: str,
    mode: SubmissionMode,
    requested_target_key: str | None,
) -> tuple[SubmissionDomainAdapter, str]:
    submission_adapter = _resolve_submission_domain_adapter(adapter_key)
    supported_target_keys = tuple(submission_adapter.supported_target_keys or ())

    if requested_target_key:
        if supported_target_keys and requested_target_key not in supported_target_keys:
            supported_targets = ", ".join(supported_target_keys)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Unsupported submission target '{requested_target_key}' for "
                    f"adapter '{adapter_key}'. Supported targets: {supported_targets}"
                ),
            )

        if mode == SubmissionMode.DIRECT_SUBMIT:
            _resolve_submission_transport_adapter(requested_target_key)

        return submission_adapter, requested_target_key

    if mode == SubmissionMode.DIRECT_SUBMIT:
        return submission_adapter, _default_direct_submission_target_key(
            adapter_key=adapter_key,
            supported_target_keys=supported_target_keys,
        )

    if supported_target_keys:
        return submission_adapter, supported_target_keys[0]

    # Keep the shared substrate target-agnostic even before adapters publish
    # explicit target identifiers for preview/export flows.
    return submission_adapter, _default_submission_target_key(adapter_key)


def _default_direct_submission_target_key(
    *,
    adapter_key: str,
    supported_target_keys: Sequence[str],
) -> str:
    if not supported_target_keys:
        export_adapter = _export_adapter_registry().get(adapter_key)
        if export_adapter is not None:
            direct_submit_targets = getattr(export_adapter, "direct_submit_target_keys", None)
            supported_target_keys = tuple(
                direct_submit_targets
                if direct_submit_targets is not None
                else export_adapter.supported_target_keys
            )

    if not supported_target_keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Submission target is not configured",
        )

    transport_target_keys = _submission_adapter_registry().target_keys()
    eligible_target_keys = tuple(
        target_key
        for target_key in transport_target_keys
        if target_key in supported_target_keys
    )

    if len(eligible_target_keys) == 1:
        return eligible_target_keys[0]

    if not eligible_target_keys:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Submission target is not configured",
        )

    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail=(
            "Submission target is required when multiple direct-submit transports "
            "are configured"
        ),
    )


def _resolve_export_preview_target_key(
    *,
    adapter_key: str,
    requested_target_key: str | None,
):
    export_adapter = _export_adapter_registry().get(adapter_key)
    supported_target_keys = tuple(export_adapter.supported_target_keys) if export_adapter is not None else ()

    if requested_target_key:
        if supported_target_keys and requested_target_key not in supported_target_keys:
            supported_targets = ", ".join(supported_target_keys)
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Unsupported export target '{requested_target_key}' for "
                    f"adapter '{adapter_key}'. Supported targets: {supported_targets}"
                ),
            )

        return export_adapter, requested_target_key

    if supported_target_keys:
        return export_adapter, supported_target_keys[0]

    return export_adapter, _default_submission_target_key(adapter_key)


def _resolve_export_adapter(adapter_key: str):
    export_adapter = _export_adapter_registry().get(adapter_key)
    if export_adapter is not None:
        return export_adapter

    # Keep direct-submit payload building aligned with the shared submission
    # contract while domain-specific export adapters continue to roll out.
    return _resolve_submission_domain_adapter(adapter_key)


def _resolve_submission_transport_adapter(target_key: str) -> SubmissionTransportAdapter:
    try:
        return _submission_adapter_registry().require(target_key)
    except KeyError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Submission target is not configured",
            log_message=f"Unknown submission target requested: {target_key}",
            exc=exc,
            level=logging.WARNING,
        )


def _optional_submission_transport_adapter(target_key: str) -> Any | None:
    try:
        return _resolve_submission_transport_adapter(target_key)
    except (AttributeError, HTTPException):
        return None


def _supported_object_states_for_target(target_key: str) -> Sequence[DefinitionState]:
    transport_adapter = _optional_submission_transport_adapter(target_key)
    if transport_adapter is None:
        return (DefinitionState.STABLE,)
    return getattr(transport_adapter, "supported_object_states", (DefinitionState.STABLE,))


def _direct_submit_export_adapter(adapter_key: str, target_key: str) -> DeterministicExportAdapter | None:
    export_adapter = _export_adapter_registry().get(adapter_key)
    if export_adapter is None:
        return None
    modes = getattr(export_adapter, "supported_submission_modes", ())
    targets = getattr(export_adapter, "supported_target_keys", ())
    if (
        SubmissionMode.DIRECT_SUBMIT in modes
        and (not targets or target_key in targets)
        and callable(getattr(export_adapter, "build_submission_payload", None))
    ):
        return export_adapter
    return None


def _effective_submission_auth_context(
    auth_context: SubmissionAuthContext | None,
    actor_claims: Mapping[str, Any],
) -> SubmissionAuthContext:
    if auth_context is not None and auth_context.authorized_group_ids:
        return auth_context
    resolved_groups = tuple(active_groups_from_actor_claims(actor_claims))
    return SubmissionAuthContext(
        bearer_token=auth_context.bearer_token if auth_context is not None else None,
        authorized_group_ids=resolved_groups,
    )


def _base_submission_payload_context(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    ready_candidates: Sequence[CurationCandidate],
    session_validation: CurationValidationSnapshotSchema | None,
) -> tuple[dict[str, Any], PDFDocument | None]:
    for candidate in ready_candidates:
        require_candidate_conformance(db, candidate)
    document = db.get(PDFDocument, session_row.document_id)
    warnings: list[str] = []
    if not ready_candidates:
        warnings.append("No accepted candidates are ready for submission.")

    return {
        "session_id": str(session_row.id),
        "document": (
            _document_ref(document).model_dump(mode="json")
            if document is not None
            else None
        ),
        "session_validation": (
            session_validation.model_dump(
                mode="json", exclude={"field_results": {"__all__": _WORKSPACE_VALIDATION_DETAILS}},
            )
            if session_validation is not None
            else None
        ),
        "warnings": dedupe(warnings),
    }, document


def _submission_payload_context(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    ready_candidates: Sequence[CurationCandidate],
    session_validation: CurationValidationSnapshotSchema | None,
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
    readiness: Sequence[CurationCandidateSubmissionReadiness] = (),
) -> dict[str, Any]:
    payload_context, _ = _base_submission_payload_context(
        db=db,
        session_row=session_row,
        ready_candidates=ready_candidates,
        session_validation=session_validation,
    )
    non_envelope_candidates = _non_envelope_ready_candidates(
        ready_candidates,
        domain_context,
    )
    domain_candidates = _domain_envelope_candidate_bundles(
        ready_candidates,
        domain_context,
    )
    candidate_ids = [
        str(candidate.id) for candidate in non_envelope_candidates
    ] + [
        str(item["candidate_id"]) for item in domain_candidates
    ]

    return {
        **payload_context,
        "candidate_ids": candidate_ids,
        "candidate_count": len(candidate_ids),
        "candidates": [
            _submission_candidate_bundle(candidate)
            for candidate in non_envelope_candidates
        ],
        "domain_envelope_candidates": domain_candidates,
        "domain_envelopes": (
            list(domain_context.envelope_snapshots.values())
            if domain_context is not None
            else []
        ),
        "readiness_blockers": _readiness_blocker_payloads(readiness),
    }


def _export_submission_payload_context(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    ready_candidates: Sequence[CurationCandidate],
    session_validation: CurationValidationSnapshotSchema | None,
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
    readiness: Sequence[CurationCandidateSubmissionReadiness] = (),
) -> dict[str, Any]:
    payload_context, document = _base_submission_payload_context(
        db=db,
        session_row=session_row,
        ready_candidates=ready_candidates,
        session_validation=session_validation,
    )
    non_envelope_candidates = _non_envelope_ready_candidates(
        ready_candidates,
        domain_context,
    )
    # Submission payloads are persisted and exported: never the served search text.
    export_candidates = [
        without_fragment_search_texts(
            _candidate_payload(candidate).model_dump(
                mode="json",
                exclude={"draft": {"fields": {"__all__": _DRAFT_FIELD_SUBMISSION_EXCLUDE}}},
            )
        )
        for candidate in non_envelope_candidates
    ]
    domain_candidates = _domain_envelope_candidate_bundles(
        ready_candidates,
        domain_context,
    )
    candidate_ids = [
        candidate["candidate_id"] for candidate in export_candidates
    ] + [
        str(item["candidate_id"]) for item in domain_candidates
    ]

    return {
        **payload_context,
        "historical_text_document_id": historical_text_paper(document),
        "candidate_ids": candidate_ids,
        "candidate_count": len(candidate_ids),
        "candidates": export_candidates,
        "domain_envelope_candidates": domain_candidates,
        "domain_envelopes": (
            list(domain_context.envelope_snapshots.values())
            if domain_context is not None
            else []
        ),
        "readiness_blockers": _readiness_blocker_payloads(readiness),
    }


def _build_submission_preview_payload(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    submission_adapter: SubmissionDomainAdapter,
    mode: SubmissionMode,
    target_key: str,
    ready_candidates: Sequence[CurationCandidate],
    session_validation: CurationValidationSnapshotSchema | None,
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
    readiness: Sequence[CurationCandidateSubmissionReadiness] = (),
) -> SubmissionPayloadContract:
    payload_context = _submission_payload_context(
        db=db,
        session_row=session_row,
        ready_candidates=ready_candidates,
        session_validation=session_validation,
        domain_context=domain_context,
        readiness=readiness,
    )
    return submission_adapter.build_submission_payload(
        mode=mode,
        target_key=target_key,
        payload_context=payload_context,
    )


def _build_submission_execute_payload(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    mode: SubmissionMode,
    target_key: str,
    ready_candidates: Sequence[CurationCandidate],
    session_validation: CurationValidationSnapshotSchema | None,
    export_adapter: SubmissionDomainAdapter | None = None,
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
    readiness: Sequence[CurationCandidateSubmissionReadiness] = (),
) -> SubmissionPayloadContract:
    if export_adapter is None:
        export_adapter = _resolve_export_adapter(session_row.adapter_key)
    payload_context = _export_submission_payload_context(
        db=db,
        session_row=session_row,
        ready_candidates=ready_candidates,
        session_validation=session_validation,
        domain_context=domain_context,
        readiness=readiness,
    )

    try:
        return export_adapter.build_submission_payload(
            mode=mode,
            target_key=target_key,
            payload_context=payload_context,
        )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Submission payload could not be built",
            log_message=f"Submission payload build failed for target {target_key}",
            exc=exc,
            level=logging.WARNING,
        )


def _report_submission_transport_failure(phase: Literal["submit", "reconcile"]) -> None:
    logger.warning("Unexpected submission transport failure during %s.", phase, extra={"sentry_skip_event": True})
    try:
        report_runtime_exception(
            sanitized_runtime_error("Unexpected submission transport failure."),
            component="curation_workspace",
            operation="submission_transport_failure",
            tags={"phase": phase},
            fingerprint=("submission_transport_failure", phase),
            include_request=False,
        )
    except Exception:
        logger.warning("Could not report submission transport failure.", extra={"sentry_skip_event": True})


def _submission_attempt_marks_session_submitted(status_value: CurationSubmissionStatus) -> bool:
    return status_value in {
        CurationSubmissionStatus.ACCEPTED,
        CurationSubmissionStatus.QUEUED,
        CurationSubmissionStatus.MANUAL_REVIEW_REQUIRED,
    }


def _attempt_state_for_result(
    result_status: CurationSubmissionStatus,
) -> CurationSubmissionAttemptState:
    if _submission_attempt_marks_session_submitted(result_status):
        return CurationSubmissionAttemptState.SUCCEEDED
    return CurationSubmissionAttemptState.FAILED


def _attempt_history_event(
    state: CurationSubmissionAttemptState,
    *,
    occurred_at: datetime,
    message: str,
) -> dict[str, str]:
    return {
        "state": state.value,
        "occurred_at": occurred_at.isoformat(),
        "message": message,
    }


def _set_attempt_state(
    submission_row: SubmissionModel,
    state: CurationSubmissionAttemptState,
    *,
    occurred_at: datetime,
    message: str,
) -> None:
    submission_row.attempt_state = state
    submission_row.attempt_state_history = [
        *(submission_row.attempt_state_history or []),
        _attempt_history_event(state, occurred_at=occurred_at, message=message),
    ]
    submission_row.retention_expires_at = (
        occurred_at + timedelta(days=get_submission_attempt_retention_days())
        if state in {
            CurationSubmissionAttemptState.SUCCEEDED,
            CurationSubmissionAttemptState.FAILED,
        }
        else None
    )


def _result_from_submission_row(submission_row: SubmissionModel) -> SubmissionTransportResult:
    return normalize_submission_transport_result(
        status=submission_row.status,
        external_reference=submission_row.external_reference,
        response_message=submission_row.response_message,
        validation_errors=submission_row.validation_errors or (),
        warnings=submission_row.warnings or (),
        completed_at=submission_row.completed_at,
        submission_state=submission_row.submission_state or {},
        target_result_history=submission_row.target_result_history or (),
    )


def purge_expired_submission_attempts(db: Session, *, before: datetime) -> int:
    """Delete only terminal attempts whose configured audit window has elapsed."""

    result = db.execute(
        delete(SubmissionModel)
        .where(SubmissionModel.retention_expires_at.is_not(None))
        .where(SubmissionModel.retention_expires_at <= before)
        .where(
            SubmissionModel.attempt_state.in_(
                (
                    CurationSubmissionAttemptState.SUCCEEDED,
                    CurationSubmissionAttemptState.FAILED,
                )
            )
        )
        .execution_options(synchronize_session=False)
    )
    return int(result.rowcount or 0)


def _submission_action_message(
    *,
    result_status: CurationSubmissionStatus,
    target_key: str,
) -> str:
    return (
        f"Submission to target '{target_key}' completed with status "
        f"'{result_status.value}'"
    )


def _submission_candidate_ids(record: SubmissionModel) -> list[str]:
    payload = _submission_payload(record)
    if payload is not None and payload.candidate_ids:
        return dedupe(payload.candidate_ids)

    return dedupe(
        [
            candidate_id
            for readiness_item in (record.readiness or [])
            if isinstance(readiness_item, dict)
            and readiness_item.get("ready") is True
            and isinstance(candidate_id := readiness_item.get("candidate_id"), str)
            and candidate_id
        ]
    )


def _non_envelope_candidate_submission_intent(
    candidate: CurationCandidate,
) -> dict[str, Any]:
    """Return core-owned curator content without derived validation/lifecycle state."""

    # The fingerprint hashes stored content only, never the served search text.
    material = without_fragment_search_texts(_candidate_payload(candidate, display_pages=False).model_dump(mode="json"))
    for key in ("created_at", "updated_at", "last_reviewed_at"):
        material.pop(key, None)
    material.pop("validation", None)
    material.pop("validation_summary_projections", None)

    draft = material["draft"]
    for key in ("created_at", "updated_at", "last_saved_at"):
        draft.pop(key, None)
    for field_payload in draft["fields"]:
        for key in ("dirty", "stale_validation", "validation_result"):
            field_payload.pop(key, None)
    for evidence_payload in material["evidence_anchors"]:
        evidence_payload.pop("created_at", None)
        evidence_payload.pop("updated_at", None)
    return material


def _submission_intent_fingerprint(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    adapter_key: str,
    mode: SubmissionMode,
    target_key: str,
    ready_candidates: Sequence[CurationCandidate],
    domain_context: _DomainEnvelopeSubmissionContext | None,
) -> str:
    """Hash curator-authored candidate content and bound envelope revisions."""

    document = db.get(PDFDocument, session_row.document_id)
    candidates: list[dict[str, Any]] = []
    for candidate in ready_candidates:
        context = (
            _domain_envelope_object_context_for_submission(candidate, domain_context)
            if domain_context is not None
            else None
        )
        if context is not None:
            envelope_row = context.envelope_row
            domain_object = context.domain_object
            assert envelope_row is not None
            assert domain_object is not None
            candidates.append(
                {
                    "candidate_id": str(candidate.id),
                    "envelope_id": envelope_row.envelope_id,
                    "object_id": _stable_object_id(domain_object),
                    "envelope_revision": envelope_row.revision,
                }
            )
            continue
        candidates.append(_non_envelope_candidate_submission_intent(candidate))

    return canonical_extraction_payload_hash(
        {
            "session_id": str(session_row.id),
            "document": _document_intent_payload(document) if document is not None else None,
            "adapter_key": adapter_key,
            "mode": mode.value,
            "target_key": target_key,
            "candidates": candidates,
        }
    )


def _document_intent_payload(document: PDFDocument) -> dict[str, Any]:
    """Describe the document for a retry fingerprint, without fields that may change later.

    ``pmid`` and ``doi`` are display-only source identifiers. They are held at
    ``None`` so the fingerprint does not depend on them.
    """

    return (
        _document_ref(document)
        .model_copy(update={"pmid": None, "doi": None})
        .model_dump(
            mode="json",
            exclude={"filename", "reference_curie", "reference_source"},
        )
    )


def _stored_submission_intent_fingerprint(record: SubmissionModel) -> str | None:
    payload = record.payload
    if not isinstance(payload, dict):
        return None
    value = payload.get(_SUBMISSION_INTENT_FINGERPRINT_KEY)
    return value if isinstance(value, str) and value else None


def _reject_direct_submit_with_domain_blockers(
    readiness: Sequence[CurationCandidateSubmissionReadiness],
) -> None:
    blockers = [
        blocker
        for readiness_item in readiness
        for blocker in readiness_item.blockers
    ]
    if not blockers:
        return
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "message": "Domain-envelope readiness blockers prevent direct submission",
            "blockers": [blocker.model_dump(mode="json") for blocker in blockers],
        },
    )


def _preview_conflict() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "error": "submission_preview_conflict",
            "message": "Refresh the submission preview and confirm the current details before sending.",
        },
    )


def _reviewed_payload_digest(payload: SubmissionPayloadContract) -> str:
    # The adapter owns the canonical body. Exclude transient readiness and warnings.
    return canonical_extraction_payload_hash(
        payload.model_dump(
            mode="json",
            include={"adapter_key", "mode", "target_key", "candidate_ids", "payload_json", "payload_text"},
        )
    )


@dataclass(frozen=True)
class _VerifiedPreviewProof:
    payload_digest: str
    transport_warnings: frozenset[str]


def _normalize_preview_warnings(raw: Any) -> frozenset[str]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes, bytearray)):
        return frozenset()
    return frozenset(
        item.strip() for item in raw if isinstance(item, str) and item.strip()
    )


def _load_verified_preview(
    db: Session,
    session_row: ReviewSessionModel,
    request: CurationSubmissionExecuteRequest,
    actor_claims: dict[str, Any],
) -> _VerifiedPreviewProof | None:
    if request.preview_proof is None:
        return None
    try:
        proof_id = UUID(request.preview_proof)
    except ValueError as exc:
        raise _preview_conflict() from exc
    preview = db.get(SessionActionLogModel, proof_id)
    if (
        str(proof_id) != request.preview_proof
        or preview is None
        or preview.action_type != CurationActionType.SUBMISSION_PREVIEWED
        or preview.session_id != session_row.id
        or preview.actor is None
        or preview.actor["actor_id"] != actor_user_id(actor_claims)
        or preview.action_metadata["idempotency_key"] != request.idempotency_key
        or preview.action_metadata["target_key"] != request.target_key
        or (request.candidate_ids and preview.action_metadata["candidate_ids"] != request.candidate_ids)
    ):
        raise _preview_conflict()
    return _VerifiedPreviewProof(
        payload_digest=preview.action_metadata["payload_digest"],
        transport_warnings=_normalize_preview_warnings(
            preview.action_metadata.get("transport_warnings")
        ),
    )


def _load_preview_transport_warnings(
    db: Session,
    *,
    session_id: UUID,
    idempotency_key: str,
    target_key: str,
) -> frozenset[str] | None:
    """Load confirmed transport warnings from the original preview, if one exists."""

    preview = db.scalar(
        select(SessionActionLogModel)
        .where(
            SessionActionLogModel.session_id == session_id,
            SessionActionLogModel.action_type == CurationActionType.SUBMISSION_PREVIEWED,
            SessionActionLogModel.action_metadata["idempotency_key"].as_string() == idempotency_key,
            SessionActionLogModel.action_metadata["target_key"].as_string() == target_key,
        )
        .order_by(SessionActionLogModel.occurred_at.desc())
        .limit(1)
    )
    if preview is None:
        return None
    return _normalize_preview_warnings(preview.action_metadata.get("transport_warnings"))


def _validate_existing_submission_intent(
    *,
    submission_row: SubmissionModel,
    session_row: ReviewSessionModel,
    adapter_key: str,
    mode: SubmissionMode,
    target_key: str,
    payload: SubmissionPayloadContract,
    intent_fingerprint: str | None,
    reconcile_only: bool,
) -> SubmissionPayloadContract:
    persisted_payload = _submission_payload(submission_row)
    if (
        submission_row.session_id != session_row.id
        or submission_row.adapter_key != adapter_key
        or submission_row.mode != mode
        or submission_row.target_key != target_key
        or persisted_payload is None
        or persisted_payload.candidate_ids != payload.candidate_ids
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Idempotency key is already bound to a different submission intent",
        )
    persisted_intent_fingerprint = _stored_submission_intent_fingerprint(submission_row)
    if intent_fingerprint is not None and not reconcile_only:
        if persisted_intent_fingerprint is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Idempotency key predates submission intent fingerprinting; "
                    "start a new submission"
                ),
            )
        if persisted_intent_fingerprint != intent_fingerprint:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Idempotency key is already bound to a different submission intent"
                ),
            )
    return persisted_payload


def _raise_for_unready_transport(readiness_result: SubmissionReadinessResult) -> None:
    if readiness_result.ready:
        return
    message = (
        readiness_result.response_message
        or (
            readiness_result.validation_errors[0]
            if readiness_result.validation_errors
            else "Submission pre-flight checks failed."
        )
    )
    raise HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail={
            "message": message,
            "validation_errors": list(readiness_result.validation_errors),
        },
    )


_PREVIEW_CONFLICT_BLOCKED_KEY = "preview_conflict_blocked"


def _is_preview_conflict_blocked(submission_row: SubmissionModel) -> bool:
    state = submission_row.submission_state
    return isinstance(state, Mapping) and state.get(_PREVIEW_CONFLICT_BLOCKED_KEY) is True


def _build_preview_conflict_result(
    *,
    idempotency_key: str,
    target_key: str,
    transport_key: str,
    readiness_result: SubmissionReadinessResult | None,
    unconfirmed_warnings: Sequence[str],
    occurred_at: datetime,
) -> SubmissionTransportResult:
    base_state = dict(readiness_result.submission_state) if readiness_result is not None else {}
    warnings = readiness_result.warnings if readiness_result is not None else ()
    return SubmissionPreviewConflictError(
        warnings=warnings,
        unconfirmed_warnings=unconfirmed_warnings,
        completed_at=occurred_at,
        submission_state={
            **base_state,
            "idempotency_key": idempotency_key,
            "target_key": target_key,
            "target_transport": transport_key,
            "target_status": CurationSubmissionStatus.CONFLICT.value,
            "unconfirmed_warnings": list(unconfirmed_warnings),
            _PREVIEW_CONFLICT_BLOCKED_KEY: True,
        },
        target_result_history=(
            {
                "status": CurationSubmissionStatus.CONFLICT.value,
                "target_key": target_key,
                "preflight_blocked": True,
                "unconfirmed_warning_count": len(unconfirmed_warnings),
            },
        ),
    ).to_result()


def _apply_preview_conflict_no_write(
    *,
    submission_row: SubmissionModel,
    payload: SubmissionPayloadContract,
    result: SubmissionTransportResult,
    occurred_at: datetime,
) -> tuple[SubmissionTransportResult, datetime]:
    completed_at = result.completed_at or occurred_at
    combined_warnings = dedupe([*payload.warnings, *result.warnings])
    response_message = (
        result.response_message
        or "Refresh the submission preview and confirm the current details before sending."
    )
    submission_state = {
        **dict(result.submission_state or {}),
        _PREVIEW_CONFLICT_BLOCKED_KEY: True,
    }
    target_result_history = [dict(item) for item in result.target_result_history]
    submission_row.status = CurationSubmissionStatus.CONFLICT
    submission_row.external_reference = None
    submission_row.response_message = response_message
    submission_row.validation_errors = list(result.validation_errors)
    submission_row.warnings = combined_warnings
    submission_row.submission_state = submission_state
    submission_row.target_result_history = target_result_history
    submission_row.completed_at = completed_at
    _set_attempt_state(
        submission_row,
        CurationSubmissionAttemptState.FAILED,
        occurred_at=completed_at,
        message=(
            "Blocked before external delivery because submission warnings changed "
            "after preview."
        ),
    )
    finalized_result = normalize_submission_transport_result(
        status=CurationSubmissionStatus.CONFLICT,
        external_reference=None,
        response_message=response_message,
        validation_errors=result.validation_errors,
        warnings=combined_warnings,
        completed_at=completed_at,
        submission_state=submission_state,
        target_result_history=target_result_history,
    )
    return finalized_result, completed_at


def _persist_submission_action_log(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    submission_row: SubmissionModel,
    payload: SubmissionPayloadContract,
    result: SubmissionTransportResult,
    completed_at: datetime,
    external_reference: str | None,
    idempotent_replay: bool,
    previous_session_status: CurationSessionStatus | None,
    new_session_status: CurationSessionStatus | None,
    actor_claims: dict[str, Any],
    action_type: CurationActionType,
    target_key: str,
    mode: SubmissionMode,
    idempotency_key: str,
    action_metadata: Mapping[str, Any] | None,
) -> SessionActionLogModel:
    action_log_payload = {
        "target_key": target_key,
        "mode": mode.value,
        "submission_status": result.status.value,
        "submitted_candidate_ids": list(payload.candidate_ids),
        "submitted_candidate_count": len(payload.candidate_ids),
        "external_reference": external_reference,
        "validation_error_count": len(result.validation_errors),
        "submission_state": dict(result.submission_state or {}),
        "target_result_history_count": len(result.target_result_history),
        "submission_id": str(submission_row.id),
        "idempotency_key": idempotency_key,
        "attempt_state": submission_row.attempt_state.value,
        "idempotent_replay": idempotent_replay,
    }
    if action_metadata:
        action_log_payload.update(dict(action_metadata))

    action_log_row = SessionActionLogModel(
        session_id=session_row.id,
        action_type=action_type,
        actor_type=CurationActorType.USER,
        actor=_actor_claims_payload(actor_claims),
        occurred_at=completed_at,
        previous_session_status=previous_session_status,
        new_session_status=new_session_status,
        message=_submission_action_message(
            result_status=result.status,
            target_key=target_key,
        ),
        action_metadata=action_log_payload,
    )

    db.add(session_row)
    db.add(submission_row)
    db.add(action_log_row)
    db.flush()
    return action_log_row


def _record_preview_conflict_audit_and_commit(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    submission_row: SubmissionModel,
    payload: SubmissionPayloadContract,
    finalized_result: SubmissionTransportResult,
    completed_at: datetime,
    domain_context: _DomainEnvelopeSubmissionContext | None,
    actor_claims: dict[str, Any],
    action_type: CurationActionType,
    target_key: str,
    mode: SubmissionMode,
    idempotency_key: str,
    action_metadata: Mapping[str, Any] | None,
) -> None:
    session_row.updated_at = completed_at
    session_row.last_worked_at = completed_at
    session_row.session_version += 1

    _persist_submission_action_log(
        db=db,
        session_row=session_row,
        submission_row=submission_row,
        payload=payload,
        result=finalized_result,
        completed_at=completed_at,
        external_reference=None,
        idempotent_replay=False,
        previous_session_status=None,
        new_session_status=None,
        actor_claims=actor_claims,
        action_type=action_type,
        target_key=target_key,
        mode=mode,
        idempotency_key=idempotency_key,
        action_metadata=action_metadata,
    )
    _append_domain_envelope_submission_history(
        db=db,
        domain_context=domain_context,
        submission_row=submission_row,
        payload=payload,
        result=finalized_result,
        completed_at=completed_at,
    )
    db.commit()


def _commit_preview_conflict_no_write(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    submission_row: SubmissionModel,
    payload: SubmissionPayloadContract,
    result: SubmissionTransportResult,
    domain_context: _DomainEnvelopeSubmissionContext | None,
    actor_claims: dict[str, Any],
    action_type: CurationActionType,
    target_key: str,
    mode: SubmissionMode,
    idempotency_key: str,
    action_metadata: Mapping[str, Any] | None,
    occurred_at: datetime,
) -> None:
    finalized_result, completed_at = _apply_preview_conflict_no_write(
        submission_row=submission_row,
        payload=payload,
        result=result,
        occurred_at=occurred_at,
    )
    _record_preview_conflict_audit_and_commit(
        db=db,
        session_row=session_row,
        submission_row=submission_row,
        payload=payload,
        finalized_result=finalized_result,
        completed_at=completed_at,
        domain_context=domain_context,
        actor_claims=actor_claims,
        action_type=action_type,
        target_key=target_key,
        mode=mode,
        idempotency_key=idempotency_key,
        action_metadata=action_metadata,
    )


def _finalize_pre_claim_preview_conflict(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    idempotency_key: str,
    expected_states: frozenset[CurationSubmissionAttemptState],
    payload: SubmissionPayloadContract,
    domain_context: _DomainEnvelopeSubmissionContext | None,
    actor_claims: dict[str, Any],
    action_type: CurationActionType,
    transport_key: str,
    target_key: str,
    mode: SubmissionMode,
    action_metadata: Mapping[str, Any] | None,
    readiness_result: SubmissionReadinessResult | None,
    unconfirmed_warnings: Sequence[str],
    occurred_at: datetime,
) -> bool:
    locked_row = db.scalar(
        select(SubmissionModel)
        .where(SubmissionModel.idempotency_key == idempotency_key)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if (
        locked_row is None
        or locked_row.attempt_state not in expected_states
        or _is_preview_conflict_blocked(locked_row)
    ):
        return False
    conflict_result = _build_preview_conflict_result(
        idempotency_key=idempotency_key,
        target_key=target_key,
        transport_key=transport_key,
        readiness_result=readiness_result,
        unconfirmed_warnings=unconfirmed_warnings,
        occurred_at=occurred_at,
    )
    _commit_preview_conflict_no_write(
        db=db,
        session_row=session_row,
        submission_row=locked_row,
        payload=payload,
        result=conflict_result,
        domain_context=domain_context,
        actor_claims=actor_claims,
        action_type=action_type,
        target_key=target_key,
        mode=mode,
        idempotency_key=idempotency_key,
        action_metadata=action_metadata,
        occurred_at=occurred_at,
    )
    return True


def _execute_direct_submission_attempt(
    *,
    db: Session,
    session_row: ReviewSessionModel,
    adapter_key: str,
    mode: SubmissionMode,
    target_key: str,
    payload: SubmissionPayloadContract,
    readiness: Sequence[CurationCandidateSubmissionReadiness],
    domain_context: _DomainEnvelopeSubmissionContext | None = None,
    actor_claims: dict[str, Any],
    action_type: CurationActionType,
    idempotency_key: str,
    intent_fingerprint: str | None,
    preview_digest: str | None = None,
    preview_transport_warnings: frozenset[str] | None = None,
    retry_confirmed_failure: bool = False,
    action_metadata: Mapping[str, Any] | None = None,
    auth_context: SubmissionAuthContext | None = None,
) -> tuple[CurationSubmissionRecord, CurationActionLogEntry]:
    """Durably stage, deliver, and reconcile one idempotent submission attempt."""

    transport_adapter = _resolve_submission_transport_adapter(target_key)
    requested_at = datetime.now(timezone.utc)
    serialized_payload = _serialize_submission_payload_contract(payload)
    if intent_fingerprint is not None:
        serialized_payload[_SUBMISSION_INTENT_FINGERPRINT_KEY] = intent_fingerprint
    submission_row = db.scalar(
        select(SubmissionModel).where(SubmissionModel.idempotency_key == idempotency_key)
    )
    created_attempt = submission_row is None
    replayed_terminal_attempt = False
    requires_preview_confirmation = preview_digest is not None or isinstance(
        _resolve_export_adapter(adapter_key), SubmissionConfirmationProvider
    )
    effective_confirmed_warnings = preview_transport_warnings

    if submission_row is None:
        initial_readiness_result: SubmissionReadinessResult | None = None
        initial_unconfirmed_warnings: tuple[str, ...] = ()
        if hasattr(transport_adapter, "check_readiness"):
            initial_readiness_result = transport_adapter.check_readiness(
                payload=payload,
                auth_context=auth_context,
            )
            _raise_for_unready_transport(initial_readiness_result)
            initial_unconfirmed_warnings = find_unconfirmed_submission_warnings(
                initial_readiness_result.warnings,
                effective_confirmed_warnings,
            )
        if requires_preview_confirmation:
            if preview_digest != _reviewed_payload_digest(payload):
                raise _preview_conflict()
            # The audit trail outlives terminal attempts removed by retention cleanup.
            # A concurrent insert still goes through the unique-key replay path below.
            attempt_exists = select(SubmissionModel.id).where(
                SubmissionModel.idempotency_key == idempotency_key
            ).exists()
            purged_attempt = select(SessionActionLogModel.id).where(
                SessionActionLogModel.session_id == session_row.id,
                SessionActionLogModel.action_type.in_([
                    CurationActionType.SUBMISSION_EXECUTED, CurationActionType.SUBMISSION_RETRIED,
                ]),
                SessionActionLogModel.action_metadata["idempotency_key"].as_string() == idempotency_key,
                ~attempt_exists,
            ).exists()
            if db.scalar(select(purged_attempt)):
                raise _preview_conflict()
        submission_row = SubmissionModel(
            session_id=session_row.id,
            adapter_key=adapter_key,
            mode=mode,
            target_key=target_key,
            status=CurationSubmissionStatus.PENDING,
            idempotency_key=idempotency_key,
            readiness=[item.model_dump(mode="json") for item in readiness],
            payload=serialized_payload,
            validation_errors=[],
            warnings=list(payload.warnings),
            submission_state={},
            target_result_history=[],
            requested_at=requested_at,
            completed_at=None,
        )
        if initial_unconfirmed_warnings:
            conflict_result = _build_preview_conflict_result(
                idempotency_key=idempotency_key,
                target_key=target_key,
                transport_key=transport_adapter.transport_key,
                readiness_result=initial_readiness_result,
                unconfirmed_warnings=initial_unconfirmed_warnings,
                occurred_at=requested_at,
            )
            finalized_result, completed_at = _apply_preview_conflict_no_write(
                submission_row=submission_row,
                payload=payload,
                result=conflict_result,
                occurred_at=requested_at,
            )
            db.add(submission_row)
            try:
                db.flush()
            except IntegrityError:
                db.rollback()
                created_attempt = False
                submission_row = db.scalar(
                    select(SubmissionModel).where(
                        SubmissionModel.idempotency_key == idempotency_key
                    )
                )
                if submission_row is None:
                    raise
            else:
                _record_preview_conflict_audit_and_commit(
                    db=db,
                    session_row=session_row,
                    submission_row=submission_row,
                    payload=payload,
                    finalized_result=finalized_result,
                    completed_at=completed_at,
                    domain_context=domain_context,
                    actor_claims=actor_claims,
                    action_type=action_type,
                    target_key=target_key,
                    mode=mode,
                    idempotency_key=idempotency_key,
                    action_metadata=action_metadata,
                )
                raise _preview_conflict()
        else:
            _set_attempt_state(
                submission_row,
                CurationSubmissionAttemptState.PENDING,
                occurred_at=requested_at,
                message="Submission intent committed before external delivery.",
            )
            db.add(submission_row)
            try:
                db.flush()
                db.commit()
            except IntegrityError:
                db.rollback()
                created_attempt = False
                submission_row = db.scalar(
                    select(SubmissionModel).where(
                        SubmissionModel.idempotency_key == idempotency_key
                    )
                )
                if submission_row is None:
                    raise

    if (
        not created_attempt
        and submission_row is not None
        and not _is_preview_conflict_blocked(submission_row)
        and (
            submission_row.attempt_state == CurationSubmissionAttemptState.PENDING
            or (
                retry_confirmed_failure
                and submission_row.attempt_state == CurationSubmissionAttemptState.FAILED
            )
        )
    ):
        existing_payload = _validate_existing_submission_intent(
            submission_row=submission_row,
            session_row=session_row,
            adapter_key=adapter_key,
            mode=mode,
            target_key=target_key,
            payload=payload,
            intent_fingerprint=intent_fingerprint,
            reconcile_only=False,
        )
        observed_pre_claim_state = submission_row.attempt_state
        expected_pre_claim_states = frozenset({observed_pre_claim_state})
        if effective_confirmed_warnings is None:
            effective_confirmed_warnings = _load_preview_transport_warnings(
                db,
                session_id=session_row.id,
                idempotency_key=idempotency_key,
                target_key=target_key,
            )
        if (
            observed_pre_claim_state == CurationSubmissionAttemptState.PENDING
            and preview_digest is not None
            and preview_digest != _reviewed_payload_digest(existing_payload)
        ):
            raise _preview_conflict()
        if effective_confirmed_warnings is None and requires_preview_confirmation:
            if _finalize_pre_claim_preview_conflict(
                db=db,
                session_row=session_row,
                idempotency_key=idempotency_key,
                expected_states=expected_pre_claim_states,
                payload=existing_payload,
                domain_context=domain_context,
                actor_claims=actor_claims,
                action_type=action_type,
                transport_key=transport_adapter.transport_key,
                target_key=target_key,
                mode=mode,
                action_metadata=action_metadata,
                readiness_result=None,
                unconfirmed_warnings=(),
                occurred_at=datetime.now(timezone.utc),
            ):
                raise _preview_conflict()
        elif hasattr(transport_adapter, "check_readiness") and (
            effective_confirmed_warnings is not None
            or observed_pre_claim_state == CurationSubmissionAttemptState.PENDING
        ):
            pre_claim_readiness = transport_adapter.check_readiness(
                payload=existing_payload,
                auth_context=auth_context,
            )
            if observed_pre_claim_state == CurationSubmissionAttemptState.FAILED:
                _raise_for_unready_transport(pre_claim_readiness)
            if pre_claim_readiness.ready:
                unconfirmed_warnings = find_unconfirmed_submission_warnings(
                    pre_claim_readiness.warnings,
                    effective_confirmed_warnings,
                )
                if unconfirmed_warnings:
                    if _finalize_pre_claim_preview_conflict(
                        db=db,
                        session_row=session_row,
                        idempotency_key=idempotency_key,
                        expected_states=expected_pre_claim_states,
                        payload=existing_payload,
                        domain_context=domain_context,
                        actor_claims=actor_claims,
                        action_type=action_type,
                        transport_key=transport_adapter.transport_key,
                        target_key=target_key,
                        mode=mode,
                        action_metadata=action_metadata,
                        readiness_result=pre_claim_readiness,
                        unconfirmed_warnings=unconfirmed_warnings,
                        occurred_at=datetime.now(timezone.utc),
                    ):
                        raise _preview_conflict()

    # Claim delivery while holding the database row lock. Concurrent requests
    # with the same key serialize here; only the request that observes pending
    # may transition to sending and invoke the external mutation.
    submission_row = db.scalar(
        select(SubmissionModel)
        .where(SubmissionModel.idempotency_key == idempotency_key)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if submission_row is None:
        raise RuntimeError("Durable submission attempt disappeared before delivery")

    reconcile_only = submission_row.attempt_state in {
        CurationSubmissionAttemptState.SENDING,
        CurationSubmissionAttemptState.UNKNOWN,
    }
    persisted_payload = _validate_existing_submission_intent(
        submission_row=submission_row,
        session_row=session_row,
        adapter_key=adapter_key,
        mode=mode,
        target_key=target_key,
        payload=payload,
        intent_fingerprint=intent_fingerprint,
        reconcile_only=reconcile_only,
    )
    if _is_preview_conflict_blocked(submission_row):
        raise _preview_conflict()
    if not created_attempt:
        # Reconciliation and retries must use the exact body durably bound to
        # the key, even if mutable session metadata changed after first send.
        payload = persisted_payload
        serialized_payload = submission_row.payload

    preview_conflict_exc: SubmissionPreviewConflictError | None = None
    if submission_row.attempt_state in {
        CurationSubmissionAttemptState.SUCCEEDED,
        CurationSubmissionAttemptState.FAILED,
    } and not (
        retry_confirmed_failure
        and submission_row.attempt_state == CurationSubmissionAttemptState.FAILED
    ):
        result = _result_from_submission_row(submission_row)
        replayed_terminal_attempt = True
    else:
        if reconcile_only:
            db.commit()
        if not reconcile_only:
            if requires_preview_confirmation and effective_confirmed_warnings is None:
                effective_confirmed_warnings = _load_preview_transport_warnings(
                    db,
                    session_id=session_row.id,
                    idempotency_key=idempotency_key,
                    target_key=target_key,
                )
                if effective_confirmed_warnings is None:
                    now = datetime.now(timezone.utc)
                    conflict_result = _build_preview_conflict_result(
                        idempotency_key=idempotency_key,
                        target_key=target_key,
                        transport_key=transport_adapter.transport_key,
                        readiness_result=None,
                        unconfirmed_warnings=(),
                        occurred_at=now,
                    )
                    _commit_preview_conflict_no_write(
                        db=db,
                        session_row=session_row,
                        submission_row=submission_row,
                        payload=payload,
                        result=conflict_result,
                        domain_context=domain_context,
                        actor_claims=actor_claims,
                        action_type=action_type,
                        target_key=target_key,
                        mode=mode,
                        idempotency_key=idempotency_key,
                        action_metadata=action_metadata,
                        occurred_at=now,
                    )
                    raise _preview_conflict()
            sending_at = datetime.now(timezone.utc)
            _set_attempt_state(
                submission_row,
                CurationSubmissionAttemptState.SENDING,
                occurred_at=sending_at,
                message="External delivery started.",
            )
            db.add(submission_row)
            db.commit()

        try:
            if reconcile_only:
                result = transport_adapter.reconcile(
                    payload=payload,
                    idempotency_key=idempotency_key,
                    auth_context=auth_context,
                )
                if result is None:
                    result = normalize_submission_transport_result(
                        status=CurationSubmissionStatus.PENDING,
                        response_message=(
                            "The downstream outcome is unknown and this transport cannot "
                            "reconcile it safely; no duplicate mutation was sent."
                        ),
                    )
                else:
                    result = coerce_submission_transport_result(result)
            else:
                result = coerce_submission_transport_result(
                    transport_adapter.submit(
                        payload=payload,
                        idempotency_key=idempotency_key,
                        auth_context=auth_context,
                        confirmed_warnings=effective_confirmed_warnings,
                    )
                )
        except SubmissionPreviewConflictError as exc:
            preview_conflict_exc = exc
            result = exc.to_result()
        except SubmissionTransportError as exc:
            result = exc.to_result()
        except Exception:
            _report_submission_transport_failure("reconcile" if reconcile_only else "submit")
            result = normalize_submission_transport_result(
                status=CurationSubmissionStatus.PENDING,
                response_message=(
                    "The downstream submission outcome is unknown; retry will reconcile "
                    "this attempt without issuing a new mutation."
                ),
            )

        # A concurrent duplicate may have reconciled and finalized while this
        # request was waiting on transport. Re-lock before local finalization
        # so only one request records the terminal outcome and audit history.
        locked_submission_row = db.scalar(
            select(SubmissionModel)
            .where(SubmissionModel.idempotency_key == idempotency_key)
            .execution_options(populate_existing=True)
            .with_for_update()
        )
        if locked_submission_row is None:
            raise RuntimeError("Durable submission attempt disappeared during delivery")
        submission_row = locked_submission_row
        if submission_row.attempt_state in {
            CurationSubmissionAttemptState.SUCCEEDED,
            CurationSubmissionAttemptState.FAILED,
        }:
            result = _result_from_submission_row(submission_row)
            replayed_terminal_attempt = True

    if preview_conflict_exc is not None:
        if not replayed_terminal_attempt:
            _commit_preview_conflict_no_write(
                db=db,
                session_row=session_row,
                submission_row=submission_row,
                payload=payload,
                result=result,
                domain_context=domain_context,
                actor_claims=actor_claims,
                action_type=action_type,
                target_key=target_key,
                mode=mode,
                idempotency_key=idempotency_key,
                action_metadata=action_metadata,
                occurred_at=datetime.now(timezone.utc),
            )
            raise _preview_conflict()
        if submission_row.attempt_state != CurationSubmissionAttemptState.SUCCEEDED:
            raise _preview_conflict()

    if replayed_terminal_attempt and _is_preview_conflict_blocked(submission_row):
        raise _preview_conflict()

    if result.status not in DIRECT_SUBMISSION_RESULT_STATUSES and result.status != CurationSubmissionStatus.PENDING:
        result = normalize_submission_transport_result(
            status=CurationSubmissionStatus.FAILED,
            response_message=(
                f"Submission adapter '{transport_adapter.transport_key}' returned "
                f"unsupported direct-submit status '{result.status.value}'"
            ),
            warnings=result.warnings,
            submission_state=result.submission_state,
            target_result_history=result.target_result_history,
        )

    completed_at = result.completed_at or requested_at
    combined_warnings = dedupe([*payload.warnings, *result.warnings])
    if not replayed_terminal_attempt:
        submission_row.status = result.status
        submission_row.external_reference = result.external_reference
        submission_row.response_message = result.response_message
        submission_row.validation_errors = list(result.validation_errors)
        submission_row.warnings = combined_warnings
        submission_row.submission_state = dict(result.submission_state or {})
        submission_row.target_result_history = [dict(item) for item in result.target_result_history]
        submission_row.completed_at = (
            None if result.status == CurationSubmissionStatus.PENDING else completed_at
        )
        _set_attempt_state(
            submission_row,
            (
                CurationSubmissionAttemptState.UNKNOWN
                if result.status == CurationSubmissionStatus.PENDING
                else _attempt_state_for_result(result.status)
            ),
            occurred_at=completed_at,
            message=(
                "Downstream outcome could not be confirmed."
                if result.status == CurationSubmissionStatus.PENDING
                else f"Downstream outcome confirmed as '{result.status.value}'."
            ),
        )

    previous_session_status = session_row.status
    if _submission_attempt_marks_session_submitted(result.status):
        session_row.status = CurationSessionStatus.SUBMITTED
        if session_row.submitted_at is None:
            session_row.submitted_at = completed_at
    if not replayed_terminal_attempt:
        session_row.updated_at = completed_at
        session_row.last_worked_at = completed_at
        session_row.session_version += 1

    status_changed = previous_session_status != session_row.status
    action_log_row = _persist_submission_action_log(
        db=db,
        session_row=session_row,
        submission_row=submission_row,
        payload=payload,
        result=result,
        completed_at=completed_at,
        external_reference=result.external_reference,
        idempotent_replay=replayed_terminal_attempt,
        previous_session_status=previous_session_status if status_changed else None,
        new_session_status=session_row.status if status_changed else None,
        actor_claims=actor_claims,
        action_type=action_type,
        target_key=target_key,
        mode=mode,
        idempotency_key=idempotency_key,
        action_metadata=action_metadata,
    )
    if not replayed_terminal_attempt and result.status != CurationSubmissionStatus.PENDING:
        _append_domain_envelope_submission_history(
            db=db,
            domain_context=domain_context,
            submission_row=submission_row,
            payload=payload,
            result=result,
            completed_at=completed_at,
        )

    response_submission = _submission_record(submission_row).model_copy(
        update={
            "payload": payload,
            "warnings": combined_warnings,
        }
    )

    action_log_entry = _action_log_entry(action_log_row)
    if action_log_entry is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Submission action log entry could not be serialized",
        )

    return response_submission, action_log_entry


def _resolve_submission_target_candidate_ids(
    session_row: ReviewSessionModel,
    requested_candidate_ids: Sequence[str] | None,
    *,
    workspace_download: bool = False,
) -> tuple[dict[str, CurationCandidate], list[str]]:
    """Resolve submission target candidates, rejecting explicit hidden IDs with 409."""

    from src.lib.curation_workspace.workspace_layout import (
        is_visible_candidate,
        require_visible_candidate_for_curator_write,
    )

    candidate_map = {str(candidate.id): candidate for candidate in session_row.candidates}
    if requested_candidate_ids:
        unknown_candidate_ids = [
            candidate_id
            for candidate_id in requested_candidate_ids
            if candidate_id not in candidate_map
        ]
        if unknown_candidate_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unknown candidate(s) for session: {', '.join(sorted(unknown_candidate_ids))}",
            )
        for candidate_id in requested_candidate_ids:
            require_visible_candidate_for_curator_write(candidate_map[candidate_id])
        return candidate_map, list(requested_candidate_ids)

    return candidate_map, [
        candidate_id
        for candidate_id, candidate in candidate_map.items()
        if is_visible_candidate(candidate)
        and (not workspace_download or candidate.status == CurationCandidateStatus.ACCEPTED)
    ]


def submission_preview(
    db: Session,
    session_id: str | UUID,
    request: CurationSubmissionPreviewRequest,
    actor_claims: dict[str, Any],
    *,
    auth_context: SubmissionAuthContext | None = None,
) -> CurationSubmissionPreviewResponse:
    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )

    session_row = _load_session_for_validation(
        db, session_id=normalized_session_id, owner_sub=actor_user_id(actor_claims)
    )
    submission_adapter = None
    workspace_download = False
    export_object_states: Sequence[DefinitionState] = (DefinitionState.STABLE,)
    if request.mode == SubmissionMode.EXPORT:
        export_adapter, target_key = _resolve_export_preview_target_key(
            adapter_key=session_row.adapter_key,
            requested_target_key=request.target_key,
        )
        if export_adapter is not None and target_key in getattr(export_adapter, "workspace_download_formats", {}):
            workspace_download = True
            export_object_states = export_adapter.export_object_states
    else:
        submission_adapter, target_key = _resolve_submission_preview_target_key(
            adapter_key=session_row.adapter_key,
            mode=request.mode,
            requested_target_key=request.target_key,
        )
        if request.mode == SubmissionMode.DIRECT_SUBMIT:
            export_object_states = _supported_object_states_for_target(target_key)
    candidate_map, target_candidate_ids = _resolve_submission_target_candidate_ids(
        session_row,
        request.candidate_ids,
        workspace_download=workspace_download,
    )
    if target_candidate_ids:
        validation_response = validate_session(
            db,
            normalized_session_id,
            CurationSessionValidationRequest(
                session_id=request.session_id,
                candidate_ids=target_candidate_ids,
                force=False,
            ),
            user_id=actor_user_id(actor_claims),
            active_groups=active_groups_from_actor_claims(actor_claims),
        )
        session_validation = validation_response.session_validation
        validations = {item.candidate_id: item for item in validation_response.candidate_validations}
        session_row = _load_session_for_validation(
            db, session_id=normalized_session_id, owner_sub=actor_user_id(actor_claims)
        )
        candidate_map, target_candidate_ids = _resolve_submission_target_candidate_ids(
            session_row,
            request.candidate_ids,
            workspace_download=workspace_download,
        )
    elif workspace_download:
        session_validation = None
        validations = {}
    else:
        empty_snapshot = _aggregate_session_validation_snapshot(
            session_row=session_row,
            candidate_validations=[],
            validated_at=datetime.now(timezone.utc),
        )
        session_validation = _prepared_validation_snapshot_schema(
            session_id=session_row.id,
            candidate_id=None,
            snapshot=empty_snapshot,
        )
        validations = {}
    domain_context = _build_domain_envelope_submission_context(
        db=db, user_id=actor_user_id(actor_claims),
        export_object_states=export_object_states,
        candidates=candidate_map,
        target_candidate_ids=target_candidate_ids,
        expected_envelope_revisions=request.expected_envelope_revisions,
        active_groups=active_groups_from_actor_claims(actor_claims),
    )
    readiness = _dedupe_envelope_scoped_readiness([
        _candidate_submission_readiness(
            candidate_map[candidate_id],
            validations.get(candidate_id),
            domain_context=domain_context,
        )
        for candidate_id in target_candidate_ids
    ])
    ready_candidates = [
        candidate_map[readiness_item.candidate_id]
        for readiness_item in readiness
        if readiness_item.ready
    ]

    complete_download = bool(ready_candidates) and len(ready_candidates) == len(readiness)
    transport_readiness: SubmissionReadinessResult | None = None
    confirmation_summary = None
    if request.mode == SubmissionMode.DIRECT_SUBMIT:
        export_adapter = _direct_submit_export_adapter(session_row.adapter_key, target_key)
        transport_adapter = _optional_submission_transport_adapter(target_key)
        should_build_direct_payload = request.include_payload or (
            transport_adapter is not None and hasattr(transport_adapter, "check_readiness")
        )
        direct_payload = (
            (
                _build_submission_execute_payload(
                    db=db,
                    session_row=session_row,
                    export_adapter=export_adapter,
                    mode=request.mode,
                    target_key=target_key,
                    ready_candidates=ready_candidates,
                    session_validation=session_validation,
                    domain_context=domain_context,
                    readiness=readiness,
                )
                if export_adapter is not None
                else _build_submission_preview_payload(
                    db=db,
                    session_row=session_row,
                    submission_adapter=submission_adapter,
                    mode=request.mode,
                    target_key=target_key,
                    ready_candidates=ready_candidates,
                    session_validation=session_validation,
                    domain_context=domain_context,
                    readiness=readiness,
                )
            )
            if should_build_direct_payload
            else None
        )
        if (
            direct_payload is not None
            and transport_adapter is not None
            and hasattr(transport_adapter, "check_readiness")
        ):
            effective_auth_context = _effective_submission_auth_context(
                auth_context, actor_claims
            )
            transport_readiness = transport_adapter.check_readiness(
                payload=direct_payload,
                auth_context=effective_auth_context,
            )
        payload = direct_payload if request.include_payload else None
        preview_adapter = export_adapter if export_adapter is not None else submission_adapter
        if payload is not None and isinstance(preview_adapter, SubmissionConfirmationProvider):
            confirmation_summary = preview_adapter.build_confirmation_summary(
                payload=payload,
                submission_state=transport_readiness.submission_state if transport_readiness else {},
            )
    else:
        payload = (
            (
                _build_submission_execute_payload(
                    db=db,
                    session_row=session_row,
                    mode=request.mode,
                    target_key=target_key,
                    ready_candidates=ready_candidates,
                    session_validation=session_validation,
                    domain_context=domain_context,
                    readiness=readiness,
                )
                if request.mode == SubmissionMode.EXPORT
                else _build_submission_preview_payload(
                    db=db,
                    session_row=session_row,
                    submission_adapter=submission_adapter,
                    mode=request.mode,
                    target_key=target_key,
                    ready_candidates=ready_candidates,
                    session_validation=session_validation,
                    domain_context=domain_context,
                    readiness=readiness,
                )
            )
            if request.include_payload and (not workspace_download or complete_download)
            else None
        )
    submission_warnings = dedupe(
        [
            *(payload.warnings if payload is not None else ()),
            *(transport_readiness.warnings if transport_readiness is not None else ()),
        ]
    )
    if request.mode == SubmissionMode.EXPORT:
        preview_status = CurationSubmissionStatus.EXPORT_READY
    elif transport_readiness is not None and not transport_readiness.ready:
        preview_status = CurationSubmissionStatus.VALIDATION_ERRORS
    else:
        preview_status = CurationSubmissionStatus.PREVIEW_READY

    preview_id = uuid4()
    preview_proof = None
    if (
        confirmation_summary is not None
        and payload is not None
        and preview_status == CurationSubmissionStatus.PREVIEW_READY
        and payload.candidate_ids
    ):
        proof_id = uuid4()
        db.add(SessionActionLogModel(
            id=proof_id,
            session_id=session_row.id,
            action_type=CurationActionType.SUBMISSION_PREVIEWED,
            actor_type=CurationActorType.USER,
            actor=_actor_claims_payload(actor_claims),
            occurred_at=datetime.now(timezone.utc),
            action_metadata={
                "idempotency_key": str(preview_id),
                "target_key": target_key,
                "candidate_ids": payload.candidate_ids,
                "payload_digest": _reviewed_payload_digest(payload),
                "transport_warnings": list(
                    transport_readiness.warnings if transport_readiness is not None else ()
                ),
            },
        ))
        db.flush()
        preview_proof = str(proof_id)

    return CurationSubmissionPreviewResponse(
        confirmation_summary=confirmation_summary,
        preview_proof=preview_proof,
        submission=CurationSubmissionRecord(
            submission_id=str(preview_id),
            session_id=str(session_row.id),
            adapter_key=session_row.adapter_key,
            mode=request.mode,
            target_key=target_key,
            status=preview_status,
            readiness=readiness,
            payload=_submission_payload_model_input(payload),
            requested_at=datetime.now(timezone.utc),
            completed_at=datetime.now(timezone.utc),
            response_message=(
                transport_readiness.response_message
                if transport_readiness is not None
                else None
            ),
            validation_errors=(
                list(transport_readiness.validation_errors)
                if transport_readiness is not None
                else []
            ),
            warnings=submission_warnings,
            submission_state=(
                dict(transport_readiness.submission_state)
                if transport_readiness is not None
                else {}
            ),
        ),
        session_validation=session_validation,
    )


def execute_submission(
    db: Session,
    session_id: str | UUID,
    request: CurationSubmissionExecuteRequest,
    actor_claims: dict[str, Any],
    *,
    auth_context: SubmissionAuthContext | None = None,
) -> CurationSubmissionExecuteResponse:
    """Execute a submission after committing its intent and sending state."""

    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    request_session_id = _normalize_uuid(request.session_id, field_name="session_id")
    if normalized_session_id != request_session_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path session_id does not match request body session_id",
        )
    if request.mode != SubmissionMode.DIRECT_SUBMIT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Submit endpoint only supports mode 'direct_submit'",
        )

    precheck_session = _load_session_for_validation(
        db, session_id=normalized_session_id, owner_sub=actor_user_id(actor_claims)
    )
    verified_preview = _load_verified_preview(db, precheck_session, request, actor_claims)
    _, resolved_target_candidate_ids = _resolve_submission_target_candidate_ids(
        precheck_session, request.candidate_ids
    )
    if not resolved_target_candidate_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No eligible candidates are ready for direct submission",
        )

    validation_response = validate_session(
        db,
        normalized_session_id,
        CurationSessionValidationRequest(
            session_id=request.session_id,
            candidate_ids=resolved_target_candidate_ids,
            force=False,
        ),
        user_id=actor_user_id(actor_claims),
        active_groups=active_groups_from_actor_claims(actor_claims),
    )

    session_row = _load_session_for_validation(
        db, session_id=normalized_session_id, owner_sub=actor_user_id(actor_claims)
    )
    candidate_map, target_candidate_ids = _resolve_submission_target_candidate_ids(
        session_row, request.candidate_ids
    )
    domain_context = _build_domain_envelope_submission_context(
        db=db, user_id=actor_user_id(actor_claims),
        candidates=candidate_map,
        target_candidate_ids=target_candidate_ids,
        expected_envelope_revisions=request.expected_envelope_revisions,
        active_groups=active_groups_from_actor_claims(actor_claims),
        export_object_states=_supported_object_states_for_target(request.target_key),
    )
    readiness = _dedupe_envelope_scoped_readiness([
        _candidate_submission_readiness(
            candidate_map[candidate_id],
            next(
                (
                    candidate_validation
                    for candidate_validation in validation_response.candidate_validations
                    if candidate_validation.candidate_id == candidate_id
                ),
                None,
            ),
            domain_context=domain_context,
        )
        for candidate_id in target_candidate_ids
    ])
    _reject_direct_submit_with_domain_blockers(readiness)
    ready_candidates = [
        candidate_map[readiness_item.candidate_id]
        for readiness_item in readiness
        if readiness_item.ready
    ]
    if not ready_candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No eligible candidates are ready for direct submission",
        )

    payload = _build_submission_execute_payload(
        db=db,
        session_row=session_row,
        mode=request.mode,
        target_key=request.target_key,
        ready_candidates=ready_candidates,
        session_validation=validation_response.session_validation,
        domain_context=domain_context,
        readiness=readiness,
    )
    intent_fingerprint = _submission_intent_fingerprint(
        db=db,
        session_row=session_row,
        adapter_key=payload.adapter_key,
        mode=request.mode,
        target_key=request.target_key,
        ready_candidates=ready_candidates,
        domain_context=domain_context,
    )
    effective_auth_context = _effective_submission_auth_context(auth_context, actor_claims)
    response_submission, action_log_entry = _execute_direct_submission_attempt(
        db=db,
        session_row=session_row,
        adapter_key=payload.adapter_key,
        mode=request.mode,
        target_key=request.target_key,
        payload=payload,
        readiness=readiness,
        domain_context=domain_context,
        actor_claims=actor_claims,
        action_type=CurationActionType.SUBMISSION_EXECUTED,
        idempotency_key=request.idempotency_key,
        intent_fingerprint=intent_fingerprint,
        preview_digest=(
            verified_preview.payload_digest if verified_preview is not None else None
        ),
        preview_transport_warnings=(
            verified_preview.transport_warnings if verified_preview is not None else None
        ),
        auth_context=effective_auth_context,
    )
    db.expire_all()

    response_session = get_session_detail(
        db, normalized_session_id, owner_sub=actor_user_id(actor_claims)
    )
    if (
        response_session.latest_submission is not None
        and response_session.latest_submission.submission_id == response_submission.submission_id
    ):
        response_session = response_session.model_copy(
            update={"latest_submission": response_submission}
        )

    return CurationSubmissionExecuteResponse(
        submission=response_submission,
        session=response_session,
        action_log_entry=action_log_entry,
    )


def retry_submission(
    db: Session,
    session_id: str | UUID,
    submission_id: str | UUID,
    request: CurationSubmissionRetryRequest,
    actor_claims: dict[str, Any],
    *,
    auth_context: SubmissionAuthContext | None = None,
) -> CurationSubmissionRetryResponse:
    """Safely retry a confirmed failure or reconcile an ambiguous attempt."""

    normalized_session_id = _normalize_uuid(session_id, field_name="session_id")
    normalized_submission_id = _normalize_uuid(submission_id, field_name="submission_id")
    request_submission_id = _normalize_uuid(request.submission_id, field_name="submission_id")
    if normalized_submission_id != request_submission_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Path submission_id does not match request body submission_id",
        )

    original_submission = _load_submission_record(
        db,
        session_id=normalized_session_id,
        submission_id=normalized_submission_id,
        owner_sub=actor_user_id(actor_claims),
    )
    if original_submission.mode != SubmissionMode.DIRECT_SUBMIT:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only direct-submit submissions may be retried",
        )
    if original_submission.attempt_state not in {
        CurationSubmissionAttemptState.FAILED,
        CurationSubmissionAttemptState.SENDING,
        CurationSubmissionAttemptState.UNKNOWN,
    } or not original_submission.idempotency_key:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Only failed or unresolved submission attempts may be retried",
        )
    if _is_preview_conflict_blocked(original_submission):
        raise _preview_conflict()

    target_candidate_ids = _submission_candidate_ids(original_submission)
    if not target_candidate_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Original submission does not include retriable candidate identifiers",
        )

    validation_response = validate_session(
        db,
        normalized_session_id,
        CurationSessionValidationRequest(
            session_id=str(normalized_session_id),
            candidate_ids=target_candidate_ids,
            force=False,
        ),
        user_id=actor_user_id(actor_claims),
        active_groups=active_groups_from_actor_claims(actor_claims),
    )

    session_row = _load_session_for_validation(
        db, session_id=normalized_session_id, owner_sub=actor_user_id(actor_claims)
    )
    candidate_map = {str(candidate.id): candidate for candidate in session_row.candidates}
    domain_context = _build_domain_envelope_submission_context(
        db=db, user_id=actor_user_id(actor_claims),
        candidates=candidate_map,
        target_candidate_ids=target_candidate_ids,
        expected_envelope_revisions=request.expected_envelope_revisions,
        active_groups=active_groups_from_actor_claims(actor_claims),
        export_object_states=_supported_object_states_for_target(original_submission.target_key),
    )
    readiness = _dedupe_envelope_scoped_readiness([
        _candidate_submission_readiness(
            candidate_map[candidate_id],
            next(
                (
                    candidate_validation
                    for candidate_validation in validation_response.candidate_validations
                    if candidate_validation.candidate_id == candidate_id
                ),
                None,
            ),
            domain_context=domain_context,
        )
        for candidate_id in target_candidate_ids
    ])
    _reject_direct_submit_with_domain_blockers(readiness)
    ready_candidates = [
        candidate_map[readiness_item.candidate_id]
        for readiness_item in readiness
        if readiness_item.ready
    ]
    if not ready_candidates:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No eligible candidates are ready for direct submission",
        )

    payload = _build_submission_execute_payload(
        db=db,
        session_row=session_row,
        export_adapter=_resolve_export_adapter(original_submission.adapter_key),
        mode=original_submission.mode,
        target_key=original_submission.target_key,
        ready_candidates=ready_candidates,
        session_validation=validation_response.session_validation,
        domain_context=domain_context,
        readiness=readiness,
    )
    retry_reason = _normalized_optional_string(request.reason, field_name="reason")
    effective_auth_context = _effective_submission_auth_context(auth_context, actor_claims)
    retry_preview_warnings = (
        _load_preview_transport_warnings(
            db,
            session_id=session_row.id,
            idempotency_key=original_submission.idempotency_key,
            target_key=original_submission.target_key,
        )
        if original_submission.attempt_state == CurationSubmissionAttemptState.FAILED
        else None
    )
    response_submission, action_log_entry = _execute_direct_submission_attempt(
        db=db,
        session_row=session_row,
        adapter_key=original_submission.adapter_key,
        mode=original_submission.mode,
        target_key=original_submission.target_key,
        payload=payload,
        readiness=readiness,
        domain_context=domain_context,
        actor_claims=actor_claims,
        action_type=CurationActionType.SUBMISSION_RETRIED,
        idempotency_key=original_submission.idempotency_key,
        intent_fingerprint=None,
        preview_transport_warnings=retry_preview_warnings,
        retry_confirmed_failure=(
            original_submission.attempt_state == CurationSubmissionAttemptState.FAILED
        ),
        action_metadata={
            "original_submission_id": str(original_submission.id),
            "retry_reason": retry_reason,
        },
        auth_context=effective_auth_context,
    )
    db.expire_all()

    return CurationSubmissionRetryResponse(
        submission=response_submission,
        action_log_entry=action_log_entry,
    )


def get_submission(
    db: Session,
    session_id: str | UUID,
    submission_id: str | UUID,
    *,
    owner_sub: str | None,
) -> CurationSubmissionHistoryResponse:
    submission_row = _load_submission_record(
        db,
        session_id=session_id,
        submission_id=submission_id,
        owner_sub=owner_sub,
    )
    return CurationSubmissionHistoryResponse(
        submission=_submission_record(submission_row),
    )


def _append_domain_envelope_submission_history(
    *,
    db: Session,
    domain_context: _DomainEnvelopeSubmissionContext | None,
    submission_row: SubmissionModel,
    payload: SubmissionPayloadContract,
    result: SubmissionTransportResult,
    completed_at: datetime,
) -> None:
    if domain_context is None or not payload.candidate_ids:
        return

    submitted_candidate_ids = set(payload.candidate_ids)
    event_indexes_by_envelope: dict[str, int] = {}
    for context in domain_context.object_contexts.values():
        if context.candidate_id not in submitted_candidate_ids:
            continue
        if (
            context.envelope is None
            or context.envelope_row is None
            or context.domain_object is None
        ):
            continue
        envelope_id = context.envelope.envelope_id
        event_indexes_by_envelope.setdefault(
            envelope_id,
            _next_domain_envelope_history_index(db, envelope_id),
        )
        event_index = event_indexes_by_envelope[envelope_id]
        event_indexes_by_envelope[envelope_id] = event_index + 1

        object_id = _stable_object_id(context.domain_object)
        event = HistoryEvent(
            event_id=(
                f"submission:{submission_row.id}:{len(submission_row.attempt_state_history)}:"
                f"{context.candidate_id}:{object_id}"
            ),
            event_type=HistoryEventKind.SUBMITTED,
            timestamp=completed_at,
            actor_type=HistoryActorType.TOOL,
            actor_id=payload.adapter_key,
            message=(
                f"Recorded submission result for target '{payload.target_key}' "
                f"with status '{result.status.value}'."
            ),
            object_ref=_history_object_ref(context.domain_object, object_id),
            details={
                "submission_id": str(submission_row.id),
                "candidate_id": context.candidate_id,
                "target_key": payload.target_key,
                "mode": payload.mode.value,
                "status": result.status.value,
                "external_reference": result.external_reference,
                "response_message": result.response_message,
                "validation_errors": list(result.validation_errors),
                "warnings": list(result.warnings),
                "submission_state": dict(result.submission_state or {}),
                "target_result_history": [
                    dict(item)
                    for item in result.target_result_history
                ],
                "payload_candidate_ids": list(payload.candidate_ids),
            },
        )
        db.add(
            DomainEnvelopeHistory(
                envelope_id=envelope_id,
                event_id=event.event_id,
                envelope_revision=context.envelope_row.revision,
                event_index=event_index,
                event_type=event.event_type,
                occurred_at=event.timestamp,
                actor_type=event.actor_type,
                actor_id=event.actor_id,
                object_id=object_id,
                field_path=None,
                model_field_ref_json={},
                event_json=event.model_dump(mode="json"),
                created_at=completed_at,
            )
        )
    db.flush()


def _next_domain_envelope_history_index(db: Session, envelope_id: str) -> int:
    current_max = db.scalar(
        select(func.max(DomainEnvelopeHistory.event_index)).where(
            DomainEnvelopeHistory.envelope_id == envelope_id
        )
    )
    return int(current_max if current_max is not None else -1) + 1


def _history_object_ref(
    domain_object: CuratableObjectEnvelope,
    object_id: str,
) -> ObjectRef:
    if domain_object.pending_ref_id == object_id:
        return ObjectRef(pending_ref_id=object_id, object_type=domain_object.object_type)
    return ObjectRef(object_id=object_id, object_type=domain_object.object_type)


__all__ = [
    "execute_submission",
    "get_submission",
    "purge_expired_submission_attempts",
    "retry_submission",
    "submission_preview",
]
