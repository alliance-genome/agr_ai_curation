"""Serialization helpers for curation workspace session payloads."""

from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence
from uuid import UUID

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from src.lib.curation_adapters.entity_tag_bridge import (
    ENTITY_FIELD_KEYS,
    ENTITY_TYPE_FIELD_KEYS,
    SPECIES_FIELD_KEYS,
    TOPIC_FIELD_KEYS,
)
from src.lib.curation_workspace.evidence_quality import summarize_evidence_records
from src.lib.document_files.historical_evidence import (
    display_evidence_record,
    has_historical_page_one,
    historical_text_paper,
)
from src.lib.domain_packs.materialization import (
    evidence_page_record_id,
    project_evidence_anchor_projections,
    project_validation_summary_projections,
    stable_object_id,
)
from src.lib.curation_workspace.models import (
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate,
    CurationDraft as DraftModel,
    CurationEvidenceRecord as EvidenceRecordModel,
    CurationReviewSession as ReviewSessionModel,
    CurationSubmissionRecord as SubmissionModel,
    CurationValidationSnapshot as ValidationSnapshotModel,
)
from src.lib.curation_workspace.session_common import _latest_snapshot_record
from src.models.sql.pdf_document import DISPLAY_MODE_TEXT, PDFDocument
from src.models.sql.user import User
from src.schemas.curation_workspace import (
    CurationActionLogEntry,
    CurationActorRef,
    CurationAdapterRef,
    CurationCandidate as CurationCandidatePayload,
    CurationCandidateSource,
    CurationDraft as CurationDraftPayload,
    CurationDraftField as CurationDraftFieldSchema,
    CurationDocumentRef,
    CurationDocumentReferenceSource,
    CurationSessionDocumentRef,
    CurationEntityTag as CurationEntityTagPayload,
    CurationEntityTagDbValidationStatus,
    CurationEntityTagEvidence as CurationEntityTagEvidencePayload,
    CurationEntityTagSource,
    CurationEntityTypeCode,
    CurationEvidenceRecord as CurationEvidenceRecordPayload,
    CurationEvidenceSummary,
    CurationEnvelopeFieldPatchOperation,
    CurationEnvelopeFieldPatchResponse,
    CurationExtractionResultRecord,
    CurationReviewSession,
    CurationSessionProgress,
    CurationSessionSummary,
    CurationSubmissionRecord,
    CurationValidationSnapshot as CurationValidationSnapshotSchema,
    CurationValidationSummary,
    CurationWorkspaceLayout,
    DomainEnvelopeProjectionRef,
    DomainEnvelopeEvidenceAnchorProjection,
    DomainEnvelopeValidationSummaryProjection,
    EvidenceAnchor,
    FieldValidationResult,
    FieldValidationStatus,
    SubmissionMode,
    SubmissionPayloadContract,
)
from src.schemas.domain_envelope import DomainEnvelope
from src.lib.pdf_viewer.files import viewer_file_refs
from src.services.document_access import protected_pdf_url


def _load_documents(db: Session, document_ids: Iterable[UUID]) -> dict[UUID, PDFDocument]:
    ids = list({document_id for document_id in document_ids})
    if not ids:
        return {}
    documents = db.scalars(
        select(PDFDocument)
        .where(PDFDocument.id.in_(ids))
        .options(selectinload(PDFDocument.reference_link))
    ).all()
    return {document.id: document for document in documents}


def _load_users(db: Session, actor_ids: Iterable[str | None]) -> dict[str, User]:
    ids = sorted({actor_id for actor_id in actor_ids if actor_id})
    if not ids:
        return {}
    users = db.scalars(select(User).where(User.auth_sub.in_(ids))).all()
    return {user.auth_sub: user for user in users}


def _actor_ref(user_map: dict[str, User], actor_id: str | None) -> CurationActorRef | None:
    if not actor_id:
        return None
    user = user_map.get(actor_id)
    if user is None:
        return CurationActorRef(actor_id=actor_id)
    return CurationActorRef(
        actor_id=user.auth_sub,
        display_name=user.display_name or user.email or user.auth_sub,
        email=user.email,
    )


def _adapter_supports_direct_submit(adapter_key: str) -> bool:
    """Return True iff the adapter declares direct-submit targets backed by a transport."""

    from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry

    registry = load_curation_adapter_registry()
    export_adapter = registry.get_export_adapter(adapter_key)
    if export_adapter is None:
        return False

    supported_modes = getattr(export_adapter, "supported_submission_modes", ())
    if SubmissionMode.DIRECT_SUBMIT not in supported_modes:
        return False

    raw_targets = getattr(export_adapter, "direct_submit_target_keys", None)
    if not raw_targets or isinstance(raw_targets, (str, bytes)):
        return False

    declared_targets = {
        target.strip()
        for target in raw_targets
        if isinstance(target, str) and target.strip()
    }
    if not declared_targets:
        return False

    transport_targets = {
        target.strip()
        for transport_adapter in registry.submission_transport_adapters()
        for target in getattr(transport_adapter, "supported_target_keys", ())
        if isinstance(target, str) and target.strip()
    }
    return bool(declared_targets & transport_targets)


def _adapter_ref(
    session: ReviewSessionModel,
    *,
    metadata: Mapping[str, Any] | None = None,
) -> CurationAdapterRef:
    display_label = session.adapter_key.replace("_", " ").title()
    return CurationAdapterRef(
        adapter_key=session.adapter_key,
        display_label=display_label,
        direct_submit_supported=_adapter_supports_direct_submit(session.adapter_key),
        metadata=dict(metadata or {}),
    )


def _require_session_document(document: PDFDocument | None) -> PDFDocument:
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Session document metadata is missing",
        )
    return document


def _curator_link_visible_to_viewer(
    document: PDFDocument,
    viewer_user_id: int | None,
) -> bool:
    """Hide another curator's private reference link on a foreign document."""

    document_owner_id = getattr(document, "user_id", None)
    if viewer_user_id is None or document_owner_id is None:
        return True
    return document_owner_id == viewer_user_id


def _document_ref(
    document: PDFDocument | None,
    *,
    include_curator_link: bool = True,
) -> CurationDocumentRef:
    document = _require_session_document(document)

    # No viewer URL or page count for a text main file or a paper of supplements only.
    main_file = document.main_file_or_none
    viewer_url = (
        None
        if main_file is None or main_file.display_mode == DISPLAY_MODE_TEXT
        else protected_pdf_url(document.id)
    )
    from src.lib.curation_workspace.document_reference import effective_document_reference

    reference = effective_document_reference(document)
    if (
        not include_curator_link
        and reference is not None
        and reference.source is CurationDocumentReferenceSource.CURATOR_LINK
    ):
        reference = None
    reference_link = getattr(document, "reference_link", None) if include_curator_link else None
    external_ids = document.source_external_ids or (
        getattr(reference_link, "external_ids", None) or {}
    )
    return CurationDocumentRef(
        document_id=str(document.id),
        title=document.title or document.filename,
        filename=document.filename,
        pmid=_external_id(external_ids, "pmid"),
        doi=_external_id(external_ids, "doi"),
        pdf_url=viewer_url,
        viewer_url=viewer_url,
        page_count=main_file.page_count if main_file is not None else None,
        reference_curie=reference.curie if reference is not None else None,
        reference_source=reference.source if reference is not None else None,
    )


def _session_document_ref(
    document: PDFDocument | None,
    *,
    viewer_user_id: int | None = None,
    pending_supplements: Sequence[Any] | None = None,
) -> CurationSessionDocumentRef:
    """The session's document with its files, as the viewer's files route lists them."""

    from src.lib.curation_workspace.document_reference import provider_supplement_count

    document = _require_session_document(document)
    include_curator_link = _curator_link_visible_to_viewer(document, viewer_user_id)
    base_ref = _document_ref(document, include_curator_link=include_curator_link)
    reference_link = getattr(document, "reference_link", None) if include_curator_link else None
    file_refs = viewer_file_refs(document)
    if not include_curator_link:
        file_refs = [
            file_ref
            for file_ref in file_refs
            if not (file_ref.role == "supplement" and file_ref.status == "pending")
        ]
    return CurationSessionDocumentRef(
        **base_ref.model_dump(),
        files=file_refs,
        reference_title=(
            getattr(reference_link, "reference_title", None)
            if base_ref.reference_source is CurationDocumentReferenceSource.CURATOR_LINK
            else None
        ),
        provider_supplement_count=(
            provider_supplement_count(document) if include_curator_link else 0
        ),
        pending_supplements=list(pending_supplements or ()) if include_curator_link else [],
    )


def _external_id(external_ids: Mapping[str, Any], key: str) -> str | None:
    """Return one stored single-valued source identifier (e.g. ``pmid``)."""

    value = external_ids.get(key)
    return value if isinstance(value, str) else None


def _session_progress(session: ReviewSessionModel) -> CurationSessionProgress:
    return CurationSessionProgress(
        total_candidates=session.total_candidates,
        reviewed_candidates=session.reviewed_candidates,
        pending_candidates=session.pending_candidates,
        accepted_candidates=session.accepted_candidates,
        rejected_candidates=session.rejected_candidates,
        manual_candidates=session.manual_candidates,
        hidden_candidates=getattr(session, "hidden_candidates", 0) or 0,
    )


def _validation_summary(
    snapshots: Sequence[ValidationSnapshotModel],
) -> CurationValidationSummary | None:
    snapshot = _latest_snapshot_record(snapshots)
    if snapshot is None:
        return None

    summary_payload = dict(snapshot.summary or {})
    summary_payload.setdefault("state", snapshot.state)
    summary_payload.setdefault("counts", {})
    summary_payload.setdefault("warnings", list(snapshot.warnings or []))
    summary_payload.setdefault("stale_field_keys", [])
    summary_payload.setdefault("last_validated_at", snapshot.completed_at)
    try:
        return CurationValidationSummary.model_validate(summary_payload)
    except Exception:
        return None


def _latest_validation_summary(session: ReviewSessionModel) -> CurationValidationSummary | None:
    session_level_snapshots = [
        snapshot
        for snapshot in session.validation_snapshots
        if snapshot.candidate_id is None
    ]
    return _validation_summary(session_level_snapshots or list(session.validation_snapshots))


def _evidence_summary_from_records(
    records: Sequence[EvidenceRecordModel],
) -> CurationEvidenceSummary | None:
    return summarize_evidence_records(records)
def _evidence_summary(session: ReviewSessionModel) -> CurationEvidenceSummary | None:
    return _evidence_summary_from_records(
        [
            evidence_anchor
            for candidate in session.candidates
            for evidence_anchor in candidate.evidence_anchors
        ]
    )


def _draft_detail(record: DraftModel | None) -> CurationDraftPayload | None:
    if record is None:
        return None

    return CurationDraftPayload(
        draft_id=str(record.id),
        candidate_id=str(record.candidate_id),
        adapter_key=record.adapter_key,
        version=record.version,
        title=record.title,
        summary=record.summary,
        fields=[
            CurationDraftFieldSchema.model_validate(field_payload)
            for field_payload in (record.fields or [])
        ],
        notes=record.notes,
        created_at=record.created_at,
        updated_at=record.updated_at,
        last_saved_at=record.last_saved_at,
        metadata=dict(record.draft_metadata or {}),
    )


def _served_file_id(record: EvidenceRecordModel) -> str | None:
    """The quoted file's id; None only for anchors saved before files were recorded."""

    return None if record.source_file_id is None else str(record.source_file_id)


def _evidence_record(record: EvidenceRecordModel) -> CurationEvidenceRecordPayload:
    return CurationEvidenceRecordPayload(
        anchor_id=str(record.id),
        candidate_id=str(record.candidate_id),
        source=record.source,
        field_keys=list(record.field_keys or []),
        field_group_keys=list(record.field_group_keys or []),
        is_primary=record.is_primary,
        anchor=EvidenceAnchor.model_validate(record.anchor or {}),
        file_id=_served_file_id(record),
        created_at=record.created_at,
        updated_at=record.updated_at,
        warnings=list(record.warnings or []),
    )

def build_evidence_record(record: EvidenceRecordModel) -> CurationEvidenceRecordPayload:
    """Public evidence-record serializer shared across curation workspace services."""

    return _evidence_record(record)


def _validation_snapshot(record: ValidationSnapshotModel) -> CurationValidationSnapshotSchema:
    summary_payload = dict(record.summary or {})
    summary_payload.setdefault("state", record.state)
    summary_payload.setdefault("counts", {})
    summary_payload.setdefault("warnings", list(record.warnings or []))
    summary_payload.setdefault("stale_field_keys", [])
    summary_payload.setdefault("last_validated_at", record.completed_at)

    return CurationValidationSnapshotSchema(
        snapshot_id=str(record.id),
        scope=record.scope,
        session_id=str(record.session_id),
        candidate_id=str(record.candidate_id) if record.candidate_id else None,
        adapter_key=record.adapter_key,
        envelope_id=record.envelope_id,
        envelope_revision=record.envelope_revision,
        state=record.state,
        field_results={
            field_key: FieldValidationResult.model_validate(result_payload)
            for field_key, result_payload in (record.field_results or {}).items()
        },
        summary=CurationValidationSummary.model_validate(summary_payload),
        requested_at=record.requested_at,
        completed_at=record.completed_at,
        warnings=list(record.warnings or []),
    )


def _domain_envelope_projection_ref(
    candidate: CurationCandidate,
) -> DomainEnvelopeProjectionRef | None:
    if (
        candidate.envelope_id is None
        and candidate.object_id is None
        and candidate.envelope_revision is None
    ):
        return None
    if (
        candidate.envelope_id is None
        or candidate.object_id is None
        or candidate.envelope_revision is None
    ):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {candidate.id} has an incomplete envelope projection ref",
        )
    return DomainEnvelopeProjectionRef(
        envelope_id=candidate.envelope_id,
        object_id=candidate.object_id,
        envelope_revision=candidate.envelope_revision,
    )


class CurationCandidateEnvelopeMissingError(Exception):
    code = "domain_envelope.not_found"

    def __init__(self, candidate_id: UUID) -> None:
        super().__init__(
            "This record's prepared details are missing and cannot be opened or updated. "
            "Refresh the page; if this persists, please report it via Curator Feedback."
        )
        self.candidate_id = candidate_id


def _candidate_domain_envelope(candidate: CurationCandidate) -> DomainEnvelope | None:
    projection_ref = _domain_envelope_projection_ref(candidate)
    if projection_ref is None:
        return None

    envelope_row = candidate.domain_envelope
    if envelope_row is None:
        raise CurationCandidateEnvelopeMissingError(candidate.id)
    return DomainEnvelope.model_validate(envelope_row.envelope_json)


def _candidate_envelope_revision(candidate: CurationCandidate) -> int:
    envelope_row = candidate.domain_envelope
    if envelope_row is not None:
        if (
            candidate.envelope_revision is not None
            and candidate.envelope_revision != envelope_row.revision
        ):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    f"Curation candidate {candidate.id} envelope revision "
                    f"{candidate.envelope_revision} does not match domain envelope "
                    f"revision {envelope_row.revision}"
                ),
            )
        return envelope_row.revision
    if candidate.envelope_revision is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {candidate.id} is missing envelope revision",
        )
    return candidate.envelope_revision


def _domain_evidence_anchor_projections(
    candidate: CurationCandidate,
) -> list[DomainEnvelopeEvidenceAnchorProjection]:
    envelope = _candidate_domain_envelope(candidate)
    if envelope is None or candidate.object_id is None:
        return []
    document_id = None
    if candidate.domain_envelope is not None and candidate.domain_envelope.document_id is not None:
        document_id = str(candidate.domain_envelope.document_id)
    return project_evidence_anchor_projections(
        envelope,
        envelope_revision=_candidate_envelope_revision(candidate),
        document_id=document_id,
        object_id=candidate.object_id,
    )


def _candidate_has_active_validators(candidate: CurationCandidate) -> bool:
    """Tell the workspace when a record has no validator result to wait for.

    Profile-bound output takes its validators from the profile rather than the
    pack, so only an ordinary pack-backed object can report that it has none.
    """

    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_packs.profile_validation import envelope_is_profile_bound
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry

    envelope = _candidate_domain_envelope(candidate)
    if envelope is None or envelope_is_profile_bound(envelope):
        return True
    domain_pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    domain_object = next(
        (
            item
            for item in envelope.extracted_objects
            if stable_object_id(item) == candidate.object_id
        ),
        None,
    )
    if domain_pack is None or domain_object is None:
        return True
    return DomainPackValidationRegistry.from_domain_pack(
        domain_pack
    ).has_active_validators_for_object(domain_object.object_type)


def _domain_validation_summary_projections(
    candidate: CurationCandidate,
    *,
    object_id: str | None,
) -> list[DomainEnvelopeValidationSummaryProjection]:
    envelope = _candidate_domain_envelope(candidate)
    if envelope is None:
        return []
    return project_validation_summary_projections(
        envelope,
        envelope_revision=_candidate_envelope_revision(candidate),
        object_id=object_id,
    )


def _display_candidate_evidence(
    payload: CurationCandidatePayload, candidate: CurationCandidate,
) -> CurationCandidatePayload:
    """Project the saved locators on the response, including the viewer's nested anchor."""
    text_document_id = historical_text_paper(candidate.session.document)
    if text_document_id is None:
        return payload
    suppressed = set()
    for projection in payload.evidence_anchor_projections:
        source = projection.metadata["source_record"]
        if projection.document_id != text_document_id:
            continue
        projection.metadata["source_record"] = display_evidence_record(source, text_document_id)
        if not has_historical_page_one(source, text_document_id):
            continue
        suppressed.add(projection.evidence_record_id)
        projection.page_number = projection.anchor.page_number = None
        projection.page_label = projection.anchor.page_label = None
    for record in payload.evidence_anchors:
        if record.file_id is None and record.anchor.page_number == 1:
            record.anchor.page_number = record.anchor.page_label = None
    if suppressed:
        envelope = _candidate_domain_envelope(candidate)
        if envelope is None:
            return payload
        domain_object = next(obj for obj in envelope.extracted_objects if stable_object_id(obj) == candidate.object_id)
        for field in payload.draft.fields:
            metadata = field.metadata.get("field_metadata", {})
            if not field.read_only:
                continue
            if metadata.get("evidence_locator_field") is True:
                if evidence_page_record_id(domain_object.payload, field.field_key) in suppressed:
                    if field.value == 1:
                        field.value = None
                    if field.seed_value == 1:
                        field.seed_value = None
            if metadata.get("render_as") == "evidence-locator":
                for attr in ("value", "seed_value"):
                    value = getattr(field, attr)
                    if isinstance(value, dict) and value.get("evidence_record_id") in suppressed:
                        setattr(field, attr, display_evidence_record(value, text_document_id))
    return payload


def _candidate_detail(candidate: CurationCandidate) -> CurationCandidatePayload:
    draft = _draft_detail(candidate.draft)
    if draft is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Candidate {candidate.id} draft is missing",
        )

    ordered_evidence = sorted(
        candidate.evidence_anchors,
        key=lambda evidence_record: (
            evidence_record.created_at,
            evidence_record.updated_at,
            evidence_record.id,
        ),
    )

    payload = CurationCandidatePayload(
        candidate_id=str(candidate.id),
        execution_receipt=getattr(candidate, "execution_receipt", None),
        session_id=str(candidate.session_id),
        source=candidate.source,
        status=candidate.status,
        order=candidate.order,
        adapter_key=candidate.adapter_key,
        display_label=candidate.display_label,
        secondary_label=candidate.secondary_label,
        conversation_summary=candidate.conversation_summary,
        extraction_result_id=(
            str(candidate.extraction_result_id) if candidate.extraction_result_id else None
        ),
        projection_ref=_domain_envelope_projection_ref(candidate),
        normalized_payload=dict(candidate.normalized_payload or {}),
        draft=draft,
        evidence_anchors=[_evidence_record(record) for record in ordered_evidence],
        evidence_anchor_projections=_domain_evidence_anchor_projections(candidate),
        validation=_validation_summary(candidate.validation_snapshots),
        has_active_validators=_candidate_has_active_validators(candidate),
        validation_summary_projections=_domain_validation_summary_projections(
            candidate,
            object_id=candidate.object_id,
        ),
        evidence_summary=_evidence_summary_from_records(candidate.evidence_anchors),
        created_at=candidate.created_at,
        updated_at=candidate.updated_at,
        last_reviewed_at=candidate.last_reviewed_at,
        metadata=dict(candidate.candidate_metadata or {}),
    )
    return _display_candidate_evidence(payload, candidate)


def _submission_payload(record: SubmissionModel) -> SubmissionPayloadContract | None:
    if record.payload is None:
        return None

    if _stored_submission_payload_contract(record.payload):
        payload_json = record.payload.get("payload_json")
        payload_text = record.payload.get("payload_text")
        candidate_ids = [
            candidate_id
            for candidate_id in record.payload.get("candidate_ids", [])
            if isinstance(candidate_id, str) and candidate_id
        ]
        content_type = record.payload.get("content_type")
        filename = record.payload.get("filename")
        payload_warnings = [
            warning
            for warning in record.payload.get("warnings", [])
            if isinstance(warning, str) and warning
        ]
    else:
        payload_json = record.payload if not isinstance(record.payload, str) else None
        payload_text = record.payload if isinstance(record.payload, str) else None
        candidate_ids = [
            readiness.get("candidate_id")
            for readiness in record.readiness or []
            if isinstance(readiness, dict) and readiness.get("candidate_id")
        ]
        content_type = None
        filename = None
        payload_warnings = list(record.warnings or [])

    return SubmissionPayloadContract(
        mode=record.mode,
        target_key=record.target_key,
        adapter_key=record.adapter_key,
        candidate_ids=candidate_ids,
        payload_json=payload_json,
        payload_text=payload_text,
        content_type=content_type,
        filename=filename,
        warnings=payload_warnings,
    )


def _stored_submission_payload_contract(payload: object) -> bool:
    return isinstance(payload, dict) and payload.get("storage_kind") == "submission_payload_contract"


def _serialize_submission_payload_contract(payload: SubmissionPayloadContract) -> dict[str, Any]:
    return {
        "storage_kind": "submission_payload_contract",
        "candidate_ids": list(payload.candidate_ids),
        "payload_json": payload.payload_json,
        "payload_text": payload.payload_text,
        "content_type": payload.content_type,
        "filename": payload.filename,
        "warnings": list(payload.warnings),
    }


def _submission_payload_model_input(
    payload: SubmissionPayloadContract | None,
) -> dict[str, Any] | None:
    """Normalize nested payload models before embedding them in larger response schemas."""

    if payload is None:
        return None
    return payload.model_dump()


def _submission_record(record: SubmissionModel) -> CurationSubmissionRecord:
    return CurationSubmissionRecord(
        submission_id=str(record.id),
        session_id=str(record.session_id),
        adapter_key=record.adapter_key,
        mode=record.mode,
        target_key=record.target_key,
        status=record.status,
        idempotency_key=record.idempotency_key,
        attempt_state=record.attempt_state,
        attempt_state_history=[dict(item) for item in (record.attempt_state_history or [])],
        retention_expires_at=record.retention_expires_at,
        readiness=list(record.readiness or []),
        payload=_submission_payload_model_input(_submission_payload(record)),
        requested_at=record.requested_at,
        completed_at=record.completed_at,
        external_reference=record.external_reference,
        response_message=record.response_message,
        validation_errors=list(record.validation_errors or []),
        warnings=list(record.warnings or []),
        submission_state=dict(record.submission_state or {}),
        target_result_history=[
            dict(item)
            for item in (record.target_result_history or [])
        ],
    )


def _extraction_records(session: ReviewSessionModel) -> list[CurationExtractionResultRecord]:
    extraction_results: list[CurationExtractionResultRecord] = []
    seen_ids: set[UUID] = set()

    for candidate in session.candidates:
        extraction_result = candidate.extraction_result
        if extraction_result is None or extraction_result.id in seen_ids:
            continue
        seen_ids.add(extraction_result.id)
        extraction_results.append(
            CurationExtractionResultRecord(
                extraction_result_id=str(extraction_result.id),
                execution_receipt=getattr(extraction_result, "execution_receipt", None),
                document_id=str(extraction_result.document_id),
                adapter_key=extraction_result.adapter_key,
                agent_key=extraction_result.agent_key,
                source_kind=extraction_result.source_kind,
                origin_session_id=extraction_result.origin_session_id,
                trace_id=extraction_result.trace_id,
                flow_run_id=extraction_result.flow_run_id,
                user_id=extraction_result.user_id,
                candidate_count=extraction_result.candidate_count,
                conversation_summary=extraction_result.conversation_summary,
                payload_json=extraction_result.payload_json,
                created_at=extraction_result.created_at,
                metadata=dict(extraction_result.extraction_metadata or {}),
                files_read=extraction_result.files_read,
            )
        )

    return extraction_results


def _session_summary(
    session: ReviewSessionModel,
    document_map: dict[UUID, PDFDocument],
    user_map: dict[str, User],
    *,
    pending_supplements_by_doc: Mapping[UUID, Sequence[Any]] | None = None,
) -> CurationSessionSummary:
    session_owner = user_map.get(session.created_by_id) if session.created_by_id else None
    viewer_user_id = session_owner.id if session_owner is not None else None
    return CurationSessionSummary(
        session_id=str(session.id),
        status=session.status,
        adapter=_adapter_ref(session),
        document=_session_document_ref(
            document_map.get(session.document_id),
            viewer_user_id=viewer_user_id,
            pending_supplements=(
                pending_supplements_by_doc.get(session.document_id)
                if pending_supplements_by_doc is not None
                else None
            ),
        ),
        flow_run_id=session.flow_run_id,
        progress=_session_progress(session),
        validation=_latest_validation_summary(session),
        evidence=_evidence_summary(session),
        current_candidate_id=str(session.current_candidate_id) if session.current_candidate_id else None,
        created_by=_actor_ref(user_map, session.created_by_id),
        prepared_at=session.prepared_at,
        last_worked_at=session.last_worked_at,
        notes=session.notes,
        warnings=list(session.warnings or []),
        tags=list(session.tags or []),
    )


def _session_detail(
    db: Session,
    session: ReviewSessionModel,
    document_map: dict[UUID, PDFDocument],
    user_map: dict[str, User],
) -> CurationReviewSession:
    from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
    from src.lib.document_files.pending_supplements import (
        collect_extraction_pending_supplements,
        collect_read_supplement_pending_keys,
        filter_pending_supplements_read_in_files,
        pending_supplements_for_documents,
    )

    adapter = load_curation_adapter_registry().get_export_adapter(session.adapter_key)
    session_owner = user_map.get(session.created_by_id) if session.created_by_id else None
    viewer_user_id = session_owner.id if session_owner is not None else None
    doc = document_map.get(session.document_id)
    pending_by_doc = (
        pending_supplements_for_documents(db, (session.document_id,))
        if doc is not None and _curator_link_visible_to_viewer(doc, viewer_user_id)
        else {}
    )
    summary = _session_summary(
        session,
        document_map,
        user_map,
        pending_supplements_by_doc=pending_by_doc,
    )
    latest_submission = _submission_record(session.submissions[-1]) if session.submissions else None
    summary_payload = summary.model_dump()
    summary_payload["adapter"] = _adapter_ref(session)

    raw_layout = getattr(session, "workspace_layout", None)
    workspace_layout = (
        CurationWorkspaceLayout.model_validate(raw_layout)
        if raw_layout is not None
        else None
    )
    extraction_records = _extraction_records(session)
    extraction_pending = collect_extraction_pending_supplements(
        record.metadata for record in extraction_records
    )
    persisted_read_keys = collect_read_supplement_pending_keys(
        record.metadata for record in extraction_records
    )
    all_read_files = [
        entry
        for record in extraction_records
        for entry in (record.files_read or ())
    ]
    extraction_pending = filter_pending_supplements_read_in_files(
        db,
        session.document_id,
        extraction_pending,
        all_read_files,
        document_files=getattr(doc, "files", None) if doc is not None else None,
        extra_read_keys=persisted_read_keys,
    )

    return CurationReviewSession(
        **summary_payload,
        workspace_download_formats=getattr(adapter, "workspace_download_formats", {}),
        session_version=session.session_version,
        workspace_layout=workspace_layout,
        execution_receipts=[row.execution_receipt for row in getattr(session, "execution_revisions", [])],
        extraction_results=extraction_records,
        extraction_pending_supplements=extraction_pending,
        latest_submission=latest_submission,
        submitted_at=session.submitted_at,
        paused_at=session.paused_at,
        rejection_reason=session.rejection_reason,
    )


def _action_log_entry(record: SessionActionLogModel | None) -> CurationActionLogEntry | None:
    if record is None:
        return None

    actor = None
    if record.actor:
        try:
            actor = CurationActorRef.model_validate(record.actor)
        except Exception:
            actor = CurationActorRef(actor_id=record.actor.get("actor_id"))

    return CurationActionLogEntry(
        action_id=str(record.id),
        session_id=str(record.session_id),
        candidate_id=str(record.candidate_id) if record.candidate_id else None,
        draft_id=str(record.draft_id) if record.draft_id else None,
        action_type=record.action_type,
        actor_type=record.actor_type,
        actor=actor,
        occurred_at=record.occurred_at,
        previous_session_status=record.previous_session_status,
        new_session_status=record.new_session_status,
        previous_candidate_status=record.previous_candidate_status,
        new_candidate_status=record.new_candidate_status,
        changed_field_keys=list(record.changed_field_keys or []),
        evidence_anchor_ids=[str(anchor_id) for anchor_id in record.evidence_anchor_ids or []],
        reason=record.reason,
        message=record.message,
        metadata=dict(record.action_metadata or {}),
    )


def build_action_log_entry(
    record: SessionActionLogModel | None,
) -> CurationActionLogEntry | None:
    """Public action-log serializer shared across curation workspace services."""

    return _action_log_entry(record)


def build_envelope_field_patch_response(
    *,
    db: Session,
    accepted: bool,
    envelope_id: str,
    previous_revision: int,
    envelope_revision: int,
    object_id: str,
    object_type: str | None,
    field_path: str,
    operation: CurationEnvelopeFieldPatchOperation,
    before: Any,
    value: Any,
    candidates: Sequence[CurationCandidate],
    history_event_ids: Sequence[str],
    session: ReviewSessionModel | None,
    action_log_entry: SessionActionLogModel | None,
    document_map: dict[UUID, PDFDocument] | None = None,
    user_map: dict[str, User] | None = None,
) -> CurationEnvelopeFieldPatchResponse:
    """Build the accepted field-patch response from current workspace rows."""

    response_session = None
    if session is not None:
        response_session = _session_detail(
            db=db,
            session=session,
            document_map=document_map or {},
            user_map=user_map or {},
        )
    from src.lib.curation_workspace.workspace_layout import is_visible_candidate

    return CurationEnvelopeFieldPatchResponse(
        accepted=accepted,
        envelope_id=envelope_id,
        previous_revision=previous_revision,
        envelope_revision=envelope_revision,
        object_id=object_id,
        object_type=object_type,
        field_path=field_path,
        operation=operation,
        before=before,
        value=value,
        projection_ref=DomainEnvelopeProjectionRef(
            envelope_id=envelope_id,
            object_id=object_id,
            envelope_revision=envelope_revision,
        ),
        candidates=[
            _candidate_payload(row)
            for row in candidates
            if is_visible_candidate(row)
        ],
        session=response_session,
        action_log_entry=_action_log_entry(action_log_entry),
        history_event_ids=[event_id for event_id in history_event_ids if event_id],
    )


def _draft_payload(candidate: CurationCandidate) -> CurationDraftPayload:
    if candidate.draft is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Curation candidate {candidate.id} is missing its draft payload",
        )

    return CurationDraftPayload(
        draft_id=str(candidate.draft.id),
        candidate_id=str(candidate.draft.candidate_id),
        adapter_key=candidate.draft.adapter_key,
        version=candidate.draft.version,
        title=candidate.draft.title,
        summary=candidate.draft.summary,
        fields=list(candidate.draft.fields or []),
        notes=candidate.draft.notes,
        created_at=candidate.draft.created_at,
        updated_at=candidate.draft.updated_at,
        last_saved_at=candidate.draft.last_saved_at,
        metadata=dict(candidate.draft.draft_metadata or {}),
    )


def _candidate_validation_summary(candidate: CurationCandidate) -> CurationValidationSummary | None:
    return _validation_summary(candidate.validation_snapshots)


def _candidate_evidence_record(record: EvidenceRecordModel) -> CurationEvidenceRecordPayload:
    return CurationEvidenceRecordPayload(
        anchor_id=str(record.id),
        candidate_id=str(record.candidate_id),
        source=record.source,
        field_keys=list(record.field_keys or []),
        field_group_keys=list(record.field_group_keys or []),
        is_primary=record.is_primary,
        anchor=dict(record.anchor or {}),
        file_id=_served_file_id(record),
        created_at=record.created_at,
        updated_at=record.updated_at,
        warnings=list(record.warnings or []),
    )


def _normalize_entity_field_key(value: str) -> str:
    return value.strip().lower()


def _matches_entity_field(
    draft_field: CurationDraftFieldSchema,
    accepted_keys: Sequence[str],
) -> bool:
    field_key = _normalize_entity_field_key(draft_field.field_key)
    field_label = _normalize_entity_field_key(draft_field.label)
    return any(
        field_key == _normalize_entity_field_key(accepted_key)
        or field_label == _normalize_entity_field_key(accepted_key)
        for accepted_key in accepted_keys
    )


def _find_entity_field(
    fields: Sequence[CurationDraftFieldSchema],
    accepted_keys: Sequence[str],
) -> CurationDraftFieldSchema | None:
    for draft_field in fields:
        if _matches_entity_field(draft_field, accepted_keys):
            return draft_field
    return None


def _read_required_entity_string(
    field: CurationDraftFieldSchema,
    candidate_id: str,
) -> str:
    if not isinstance(field.value, str) or not field.value.strip():
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate_id} is missing a required string value "
                f"for {field.field_key} in the entity-tag payload"
            ),
        )

    return field.value.strip()


def _read_optional_entity_string(
    field: CurationDraftFieldSchema | None,
    candidate_id: str,
) -> str:
    if field is None or field.value is None:
        return ""

    if not isinstance(field.value, str):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate_id} has a non-string value "
                f"for {field.field_key} in the entity-tag payload"
            ),
        )

    return field.value.strip()


def _resolve_entity_name_field(candidate: CurationCandidatePayload) -> CurationDraftFieldSchema:
    entity_field = _find_entity_field(candidate.draft.fields, ENTITY_FIELD_KEYS)
    if entity_field is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate.candidate_id} is missing an entity-name field "
                "required for the entity-tag payload"
            ),
        )

    return entity_field


def _entity_type_code(
    candidate: CurationCandidatePayload,
) -> CurationEntityTypeCode:
    type_field = _find_entity_field(candidate.draft.fields, ENTITY_TYPE_FIELD_KEYS)
    if type_field is not None and type_field.value is not None:
        if not isinstance(type_field.value, str):
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    f"Curation candidate {candidate.candidate_id} has a non-string entity type "
                    "value in the entity-tag payload"
                ),
            )

        normalized_type = type_field.value.strip()
        if not normalized_type:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=(
                    f"Curation candidate {candidate.candidate_id} has a blank entity type "
                    "identifier in the entity-tag payload"
                ),
            )

        return normalized_type

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=(
            f"Curation candidate {candidate.candidate_id} is missing an entity type "
            "required for the entity-tag payload"
        ),
    )


def _entity_db_status(
    candidate: CurationCandidatePayload,
    entity_field: CurationDraftFieldSchema,
) -> CurationEntityTagDbValidationStatus:
    field_status = entity_field.validation_result.status if entity_field.validation_result else None
    if field_status is FieldValidationStatus.VALIDATED:
        return CurationEntityTagDbValidationStatus.VALIDATED
    if field_status is FieldValidationStatus.AMBIGUOUS:
        return CurationEntityTagDbValidationStatus.AMBIGUOUS
    if field_status is FieldValidationStatus.NOT_FOUND:
        return CurationEntityTagDbValidationStatus.NOT_FOUND
    if field_status is FieldValidationStatus.SKIPPED:
        return CurationEntityTagDbValidationStatus.NOT_FOUND
    if field_status is not None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate.candidate_id} has unsupported validation status "
                f"{field_status.value!r} for the entity-tag payload"
            ),
        )

    summary = candidate.validation
    if summary is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate.candidate_id} is missing validation data "
                "required for the entity-tag payload"
            ),
        )

    if summary.counts.not_found > 0 or summary.counts.invalid_format > 0:
        return CurationEntityTagDbValidationStatus.NOT_FOUND
    if summary.counts.ambiguous > 0 or summary.counts.conflict > 0 or summary.counts.unresolved > 0:
        return CurationEntityTagDbValidationStatus.AMBIGUOUS
    if summary.counts.validated > 0:
        return CurationEntityTagDbValidationStatus.VALIDATED
    if summary.counts.skipped > 0:
        return CurationEntityTagDbValidationStatus.NOT_FOUND

    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail=(
            f"Curation candidate {candidate.candidate_id} does not have a usable validation "
            "status for the entity-tag payload"
        ),
    )


def _entity_db_identifier(entity_field: CurationDraftFieldSchema) -> str | None:
    validation_result = entity_field.validation_result
    # Only a validated entity has a database identifier; a candidate match of an
    # unresolved or ambiguous lookup is not one (ALL-1283).
    if (
        validation_result is None
        or validation_result.status is not FieldValidationStatus.VALIDATED
        or not validation_result.candidate_matches
    ):
        return None

    matches = validation_result.candidate_matches
    if any(match.scientific_assessment is not None for match in matches):
        selected = {match.identifier for match in matches
                    if match.scientific_assessment and match.scientific_assessment.get("disposition") == "selected"}
        if len(selected) != 1:
            return None
        identifier = selected.pop()
    else:
        identifier = matches[0].identifier
    if not isinstance(identifier, str) or not identifier.strip():
        return None

    return identifier.strip()


def _entity_evidence(
    candidate: CurationCandidatePayload,
) -> CurationEntityTagEvidencePayload | None:
    primary_evidence = next(
        (anchor for anchor in candidate.evidence_anchors if anchor.is_primary),
        None,
    )
    evidence_record = primary_evidence or (candidate.evidence_anchors[0] if candidate.evidence_anchors else None)
    if evidence_record is None:
        return None

    anchor = evidence_record.anchor
    sentence_text = None
    if isinstance(anchor.sentence_text, str) and anchor.sentence_text.strip():
        sentence_text = anchor.sentence_text.strip()
    elif isinstance(anchor.snippet_text, str) and anchor.snippet_text.strip():
        sentence_text = anchor.snippet_text.strip()

    if sentence_text is None:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=(
                f"Curation candidate {candidate.candidate_id} has evidence without sentence or "
                "snippet text required for the entity-tag payload"
            ),
        )

    return CurationEntityTagEvidencePayload(
        sentence_text=sentence_text,
        page_number=anchor.page_number,
        section_title=anchor.section_title,
        chunk_ids=list(anchor.chunk_ids or []),
    )


def _entity_tag_payload(candidate: CurationCandidatePayload) -> CurationEntityTagPayload | None:
    if not isinstance(candidate.draft.metadata.get("entity_tag"), Mapping):
        return None
    entity_field = _resolve_entity_name_field(candidate)

    return CurationEntityTagPayload(
        tag_id=candidate.candidate_id,
        entity_name=_read_required_entity_string(entity_field, candidate.candidate_id),
        entity_type=_entity_type_code(candidate),
        species=_read_optional_entity_string(
            _find_entity_field(candidate.draft.fields, SPECIES_FIELD_KEYS),
            candidate.candidate_id,
        ),
        topic=_read_optional_entity_string(
            _find_entity_field(candidate.draft.fields, TOPIC_FIELD_KEYS),
            candidate.candidate_id,
        ),
        db_status=_entity_db_status(candidate, entity_field),
        db_entity_id=_entity_db_identifier(entity_field),
        source=(
            CurationEntityTagSource.MANUAL
            if candidate.source is CurationCandidateSource.MANUAL
            else CurationEntityTagSource.AI
        ),
        decision=candidate.status,
        evidence=_entity_evidence(candidate),
        notes=candidate.draft.notes,
        projection_ref=candidate.projection_ref,
    )


def _candidate_payload(candidate: CurationCandidate, *, display_pages: bool = True) -> CurationCandidatePayload:
    evidence_records = [
        _candidate_evidence_record(record)
        for record in candidate.evidence_anchors
    ]
    payload = CurationCandidatePayload(
        candidate_id=str(candidate.id),
        execution_receipt=getattr(candidate, "execution_receipt", None),
        session_id=str(candidate.session_id),
        source=candidate.source,
        status=candidate.status,
        order=candidate.order,
        adapter_key=candidate.adapter_key,
        display_label=candidate.display_label,
        secondary_label=candidate.secondary_label,
        conversation_summary=candidate.conversation_summary,
        extraction_result_id=(
            str(candidate.extraction_result_id)
            if candidate.extraction_result_id is not None
            else None
        ),
        projection_ref=_domain_envelope_projection_ref(candidate),
        normalized_payload=dict(candidate.normalized_payload or {}),
        draft=_draft_payload(candidate),
        evidence_anchors=evidence_records,
        evidence_anchor_projections=_domain_evidence_anchor_projections(candidate),
        validation=_candidate_validation_summary(candidate),
        has_active_validators=_candidate_has_active_validators(candidate),
        validation_summary_projections=_domain_validation_summary_projections(
            candidate,
            object_id=candidate.object_id,
        ),
        evidence_summary=_evidence_summary_from_records(candidate.evidence_anchors),
        created_at=candidate.created_at,
        updated_at=candidate.updated_at,
        last_reviewed_at=candidate.last_reviewed_at,
        metadata=dict(candidate.candidate_metadata or {}),
    )

    return _display_candidate_evidence(payload, candidate) if display_pages else payload


__all__ = [
    "CurationCandidateEnvelopeMissingError",
    "build_action_log_entry",
    "build_envelope_field_patch_response",
    "build_evidence_record",
]
