"""Unit tests for curation workspace session-service helpers."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import pytest
from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.lib.curation_adapters.reference import REFERENCE_ADAPTER_KEY
from src.lib.curation_workspace.export_adapters import (
    DEFAULT_JSON_BUNDLE_TARGET_KEY,
    ExportAdapterRegistry,
    ExportBundleArtifact,
    JsonBundleExportAdapter,
)
from src.lib.curation_workspace import session_queries as query_module
from src.lib.curation_workspace import session_serializers as serializer_module
from src.lib.curation_workspace.submission_adapters import (
    NoOpSubmissionAdapter,
    SubmissionAdapterRegistry,
    SubmissionReadinessResult,
    SubmissionTransportAdapter,
    SubmissionTransportError,
)
from src.lib.curation_workspace import session_service as module
from src.lib.curation_workspace import session_submission_service as submission_module
from src.lib.curation_workspace import session_validation_service as validation_module
from src.lib.curation_workspace.models import (
    CurationSessionAgentRevision,
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate,
    CurationDraft as DraftModel,
    CurationEvidenceRecord as EvidenceRecordModel,
    CurationExtractionResultRecord as ExtractionResultModel,
    CurationReviewSession as ReviewSessionModel,
    CurationSubmissionRecord as SubmissionModel,
    CurationValidationSnapshot as ValidationSnapshotModel,
    DomainEnvelopeHistory,
    DomainEnvelopeModel,
    DomainEnvelopeObject,
    DomainEnvelopeProjectionIndex,
    DomainValidationFinding,
)
from src.lib.domain_packs.loader import load_domain_pack_metadata
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.validation_findings import append_validation_findings_to_envelope
from src.models.sql.validation_history import ValidationBody, ValidationCheckpoint
from src.models.sql.batch import Batch as BatchModel
from src.models.sql.curation_flow import CurationFlow as CurationFlowModel
from src.models.sql.database import Base
from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
from src.models.sql.pdf_document import PDFDocumentFile
from src.models.sql.pdf_processing_job import PdfProcessingJob
from src.models.sql.user import User
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationActorType,
    CurationCandidateAction,
    CurationCandidateSubmissionReadiness,
    CurationCandidateValidationRequest,
    CurationCandidateDecisionRequest,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationEvidenceSource,
    CurationExtractionSourceKind,
    CurationFlowRunListRequest,
    CurationFlowRunSessionsRequest,
    CurationManualCandidateCreateRequest,
    CurationSessionFilters,
    CurationSessionListRequest,
    CurationSessionSortField,
    CurationSessionStatus,
    CurationSortDirection,
    CurationSubmissionExecuteRequest,
    CurationSubmissionPreviewRequest,
    CurationSubmissionReadinessBlocker,
    CurationSubmissionRetryRequest,
    CurationSubmissionStatus,
    CurationValidationFindingWaiveRequest,
    CurationValidationScope,
    CurationValidationSnapshotState,
    FieldValidationResult,
    FieldValidationStatus,
    SubmissionMode,
    SubmissionPayloadContract,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    CuratableObjectStatus,
    DefinitionState,
    DomainEnvelope,
    DomainEnvelopeStatus,
    FieldRef,
    HistoryEventKind,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
)
from src.schemas.domain_pack_metadata import DomainPackObjectDefinition
from tests.pdf_document_test_support import new_paper

pytestmark = pytest.mark.usefixtures("isolated_validation_history")

# Every fixture session is created by this curator, the actor most tests use;
# sessions are private to their creator (ALL-1547).
SESSION_OWNER = "user-1"




@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"



TEST_TABLES = [
    ValidationBody.__table__,
    ValidationCheckpoint.__table__,
    User.__table__,
    PDFDocument.__table__,
    PDFDocumentFile.__table__,
    PdfProcessingJob.__table__,
    DocumentReferenceLink.__table__,
    ReviewSessionModel.__table__,
    CurationSessionAgentRevision.__table__,
    ExtractionResultModel.__table__,
    DomainEnvelopeModel.__table__,
    DomainEnvelopeObject.__table__,
    DomainValidationFinding.__table__,
    DomainEnvelopeHistory.__table__,
    DomainEnvelopeProjectionIndex.__table__,
    CurationCandidate.__table__,
    EvidenceRecordModel.__table__,
    DraftModel.__table__,
    SubmissionModel.__table__,
    ValidationSnapshotModel.__table__,
    SessionActionLogModel.__table__,
    CurationFlowModel.__table__,
    BatchModel.__table__,
]


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    restored_defaults = []
    restored_indexes = []
    for table in TEST_TABLES:
        restored_indexes.append((table, set(table.indexes)))
        table.indexes.clear()
        for column in table.columns:
            restored_defaults.append((column, column.server_default))
            if table.name == "validation_checkpoints" and column.name == "created_at":
                continue
            column.server_default = None

    Base.metadata.create_all(bind=engine, tables=TEST_TABLES)
    session_local = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    session = session_local()

    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine, tables=TEST_TABLES)
        for table, indexes in restored_indexes:
            table.indexes.update(indexes)
        for column, server_default in restored_defaults:
            column.server_default = server_default


@pytest.fixture(autouse=True)
def authenticated_submission_preview_actor(monkeypatch):
    preview = module.submission_preview

    def _authenticated_preview(db, session_id, request):
        return preview(
            db,
            session_id,
            request,
            actor_claims={
                "sub": SESSION_OWNER,
                "cognito:groups": ["zfin-curators"],
            },
        )

    monkeypatch.setattr(module, "submission_preview", _authenticated_preview)


def _now() -> datetime:
    return datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc)


def test_document_ref_uses_protected_document_id_url():
    document_id = uuid4()
    document = SimpleNamespace(
        id=document_id,
        title=None,
        filename="paper.pdf",
        source_provider_reference_id=None,
        source_provider_reference_curie=None,
        reference_link=None,
        source_external_ids=None,
        main_file_or_none=SimpleNamespace(page_count=5, display_mode="local_pdf"),
    )

    reference = serializer_module._document_ref(document)

    protected_url = f"/api/pdf-viewer/documents/{document_id}/content"
    assert reference.pdf_url == protected_url
    assert reference.viewer_url == protected_url


def test_document_ref_omits_pdf_url_for_text_document():
    document = SimpleNamespace(
        id=uuid4(),
        title="Imported article",
        filename="article.md",
        source_provider_reference_id=None,
        source_provider_reference_curie=None,
        reference_link=None,
        source_external_ids=None,
        main_file_or_none=SimpleNamespace(page_count=None, display_mode="text"),
    )

    reference = serializer_module._document_ref(document)

    assert reference.pdf_url is None
    assert reference.viewer_url is None
    assert reference.page_count is None


def test_document_ref_of_a_paper_without_a_main_file_has_no_viewer_or_pages():
    from tests.pdf_document_test_support import new_supplements_only_paper

    document = new_supplements_only_paper(
        id=uuid4(), user_id=1, filename="supplements-only-paper", title="Imported article"
    )

    reference = serializer_module._document_ref(document)

    assert (reference.pdf_url, reference.viewer_url, reference.page_count) == (None, None, None)
    assert reference.filename == "supplements-only-paper"


def _imported_document(source_external_ids):
    return SimpleNamespace(
        id=UUID("6f0c1f4e-3a0f-4c39-9a51-6f0b2d1c0a11"),
        title="Imported article",
        filename="article.pdf",
        source_provider_reference_id=None,
        source_provider_reference_curie=None,
        reference_link=None,
        source_external_ids=source_external_ids,
        main_file_or_none=SimpleNamespace(page_count=3, display_mode="local_pdf"),
    )


def test_document_ref_shows_stored_pmid_and_doi():
    document = _imported_document(
        {
            "pmid": "41902664",
            "doi": "10.1016/j.cell.2020.01.001",
            "pmcid": "PMC7000001",
            "cross_references": ["PMID:41902664", "DOI:10.1016/j.cell.2020.01.001"],
        }
    )

    reference = serializer_module._document_ref(document)

    assert reference.pmid == "41902664"
    assert reference.doi == "10.1016/j.cell.2020.01.001"


def test_document_ref_leaves_pmid_and_doi_empty_without_stored_ids():
    reference = serializer_module._document_ref(_imported_document(None))

    assert reference.pmid is None
    assert reference.doi is None


def test_document_intent_payload_ignores_display_only_pmid_and_doi():
    without_ids = submission_module._document_intent_payload(_imported_document(None))
    with_ids = submission_module._document_intent_payload(
        _imported_document({"pmid": "41902664", "doi": "10.1016/j.cell.2020.01.001"})
    )

    assert with_ids == without_ids
    # Same payload shape as before pmid/doi were filled, so stored fingerprints hold.
    assert with_ids["pmid"] is None
    assert with_ids["doi"] is None
    assert set(with_ids) == {
        "document_id",
        "title",
        "pmid",
        "doi",
        "citation_label",
        "pdf_url",
        "viewer_url",
        "page_count",
        "publication_year",
    }


def _create_document(db_session):
    now = _now()
    document = new_paper(
        id=uuid4(),
        user_id=1,
        filename="paper.pdf",
        title="Paper Title",
        file_path="/tmp/paper.pdf",
        file_hash="a" * 64,
        file_size=1024,
        page_count=5,
        upload_timestamp=now,
        last_accessed=now,
        status="processed",
    )
    db_session.add(document)
    db_session.commit()
    return document


def _create_extraction_result(
    db_session,
    *,
    document_id: str,
    label: str,
    origin_session_id: str = "chat-session-1",
    flow_run_id: str = "flow-1",
    candidate_count: int = 1,
    metadata: dict | None = None,
) -> ExtractionResultModel:
    record = ExtractionResultModel(
        id=uuid4(),
        document_id=UUID(document_id),
        adapter_key="reference_adapter",
        agent_key="curation_prep",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id=origin_session_id,
        trace_id=f"trace-{label}",
        flow_run_id=flow_run_id,
        user_id="user-1",
        candidate_count=candidate_count,
        conversation_summary=f"Prep summary for {label}.",
        payload_json={
            "candidates": [],
            "run_metadata": {
                "model_name": "placeholder",
                "token_usage": {
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "total_tokens": 0,
                },
                "processing_notes": [],
                "warnings": [],
            },
        },
        extraction_metadata=metadata or {"final_run_metadata": {"model_name": "gpt-5.4-mini"}},
        created_at=_now(),
    )
    db_session.add(record)
    db_session.commit()
    return record


def _create_session_for_extraction(
    db_session,
    *,
    document_id: str,
    extraction_result_id: UUID,
    flow_run_id: str | None = "flow-1",
) -> ReviewSessionModel:
    now = _now()
    session_row = ReviewSessionModel(
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=UUID(document_id),
        flow_run_id=flow_run_id,
        created_by_id=SESSION_OWNER,
        session_version=1,
        notes="Prepared session.",
        tags=["triage"],
        total_candidates=1,
        reviewed_candidates=0,
        pending_candidates=1,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_row)
    db_session.flush()
    db_session.add(
        CurationCandidate(
            id=uuid4(),
            session_id=session_row.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="reference_adapter",
            profile_key="primary",
            display_label="Candidate",
            extraction_result_id=extraction_result_id,
            candidate_metadata={},
            normalized_payload={"entity": {"label": "Example"}},
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()
    return session_row


def _create_review_session(
    db_session,
    *,
    document_id: str,
    flow_run_id: str | None,
    status: CurationSessionStatus,
    prepared_at: datetime,
    last_worked_at: datetime | None,
    reviewed_candidates: int,
    pending_candidates: int,
    created_by_id: str | None = SESSION_OWNER,
) -> ReviewSessionModel:
    session_row = ReviewSessionModel(
        id=uuid4(),
        status=status,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=UUID(document_id),
        flow_run_id=flow_run_id,
        created_by_id=created_by_id,
        session_version=1,
        notes="Prepared session.",
        tags=["triage"],
        total_candidates=max(reviewed_candidates + pending_candidates, 1),
        reviewed_candidates=reviewed_candidates,
        pending_candidates=pending_candidates,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=prepared_at,
        last_worked_at=last_worked_at,
        submitted_at=last_worked_at if status == CurationSessionStatus.SUBMITTED else None,
        created_at=prepared_at,
        updated_at=prepared_at,
    )
    db_session.add(session_row)
    db_session.commit()
    return session_row


def _ready_main_file_id(db_session, document) -> str:
    """The main file's id once it is ready (only a ready file can be quoted)."""

    document.main_file.status = "ready"
    db_session.commit()
    return str(document.main_file.id)


def _build_manual_candidate_request(
    *,
    session_id: str,
    file_id: str | None,
    source: CurationCandidateSource = CurationCandidateSource.MANUAL,
) -> CurationManualCandidateCreateRequest:
    timestamp = _now()

    return CurationManualCandidateCreateRequest(
        session_id=session_id,
        adapter_key="reference_adapter",
        source=source,
        display_label="Manual candidate",
        draft={
            "draft_id": "draft-temp-1",
            "candidate_id": "candidate-temp-1",
            "adapter_key": "reference_adapter",
            "version": 1,
            "title": "Manual candidate",
            "fields": [
                {
                    "field_key": "field_a",
                    "label": "Field A",
                    "value": "value alpha",
                    "seed_value": None,
                    "field_type": "string",
                    "group_key": "group_one",
                    "group_label": "Group One",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                },
                {
                    "field_key": "field_b",
                    "label": "Field B",
                    "value": None,
                    "seed_value": None,
                    "field_type": "string",
                    "group_key": "group_two",
                    "group_label": "Group Two",
                    "order": 1,
                    "required": False,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                },
            ],
            "created_at": timestamp,
            "updated_at": timestamp,
            "metadata": {},
        },
        evidence_anchors=[
            {
                "anchor_id": "anchor-temp-1",
                "candidate_id": "candidate-temp-1",
                "source": "manual",
                "field_keys": ["field_a"],
                "field_group_keys": ["group_one"],
                "is_primary": False,
                "anchor": {
                    "anchor_kind": "snippet",
                    "locator_quality": "exact_quote",
                    "supports_decision": "supports",
                    "snippet_text": "Quoted support text",
                    "sentence_text": "Quoted support text",
                    "normalized_text": None,
                    "viewer_search_text": "Quoted support text",
                    "viewer_highlightable": True,
                    "page_number": 4,
                    "page_label": None,
                    "section_title": "Results",
                    "subsection_title": None,
                    "figure_reference": None,
                    "table_reference": None,
                    "chunk_ids": [],
                },
                "file_id": file_id,
                "created_at": timestamp,
                "updated_at": timestamp,
                "warnings": [],
            }
        ],
    )


def _create_decision_session(
    db_session,
    *,
    first_candidate_status: CurationCandidateStatus = CurationCandidateStatus.PENDING,
    with_manual_evidence: bool = False,
    with_existing_action_log: bool = False,
):
    document = _create_document(db_session)
    now = _now()
    session_row = ReviewSessionModel(
        created_by_id=SESSION_OWNER,
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=document.id,
        session_version=1,
        total_candidates=2,
        reviewed_candidates=0 if first_candidate_status == CurationCandidateStatus.PENDING else 1,
        pending_candidates=2 if first_candidate_status == CurationCandidateStatus.PENDING else 1,
        accepted_candidates=1 if first_candidate_status == CurationCandidateStatus.ACCEPTED else 0,
        rejected_candidates=1 if first_candidate_status == CurationCandidateStatus.REJECTED else 0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_row)
    db_session.flush()

    first_candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=first_candidate_status,
        order=0,
        adapter_key="reference_adapter",
        profile_key="primary",
        display_label="Candidate one",
        candidate_metadata={},
        normalized_payload={"field_a": "seed-1"},
        created_at=now,
        updated_at=now,
    )
    second_candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=1,
        adapter_key="reference_adapter",
        profile_key="primary",
        display_label="Candidate two",
        candidate_metadata={},
        normalized_payload={"field_a": "seed-2"},
        created_at=now,
        updated_at=now,
    )
    db_session.add_all([first_candidate, second_candidate])
    db_session.flush()

    first_draft = DraftModel(
        id=uuid4(),
        candidate_id=first_candidate.id,
        adapter_key="reference_adapter",
        version=2,
        title="Candidate one draft",
        fields=[
            {
                "field_key": "field_a",
                "label": "Field A",
                "value": "edited-value",
                "seed_value": "seed-1",
                "order": 0,
                "required": True,
                "read_only": False,
                "dirty": True,
                "stale_validation": True,
                "evidence_anchor_ids": [],
                "metadata": {},
            }
        ],
        notes="Curator note",
        created_at=now,
        updated_at=now,
        last_saved_at=now,
        draft_metadata={},
    )
    second_draft = DraftModel(
        id=uuid4(),
        candidate_id=second_candidate.id,
        adapter_key="reference_adapter",
        version=1,
        title="Candidate two draft",
        fields=[
            {
                "field_key": "field_a",
                "label": "Field A",
                "value": "seed-2",
                "seed_value": "seed-2",
                "order": 0,
                "required": True,
                "read_only": False,
                "dirty": False,
                "stale_validation": False,
                "evidence_anchor_ids": [],
                "metadata": {},
            }
        ],
        notes=None,
        created_at=now,
        updated_at=now,
        draft_metadata={},
    )
    db_session.add_all([first_draft, second_draft])

    manual_evidence = None
    if with_manual_evidence:
        manual_evidence = EvidenceRecordModel(
            id=uuid4(),
            candidate_id=first_candidate.id,
            source=CurationEvidenceSource.MANUAL,
            field_keys=["field_a"],
            field_group_keys=["group_a"],
            is_primary=True,
            anchor={"snippet_text": "Manual evidence"},
            warnings=[],
            created_at=now,
            updated_at=now,
        )
        db_session.add(manual_evidence)
        first_draft.fields[0]["evidence_anchor_ids"] = [str(manual_evidence.id)]

    existing_action_log = None
    if with_existing_action_log:
        existing_action_log = SessionActionLogModel(
            id=uuid4(),
            session_id=session_row.id,
            candidate_id=first_candidate.id,
            draft_id=first_draft.id,
            action_type=CurationActionType.CANDIDATE_UPDATED,
            actor_type=CurationActorType.USER,
            occurred_at=now.replace(minute=25),
            message="Existing edit log",
        )
        db_session.add(existing_action_log)

    session_row.current_candidate_id = first_candidate.id
    db_session.commit()

    return {
        "session_id": str(session_row.id),
        "first_candidate_id": str(first_candidate.id),
        "second_candidate_id": str(second_candidate.id),
        "first_draft_id": str(first_draft.id),
        "manual_evidence_id": str(manual_evidence.id) if manual_evidence is not None else None,
        "existing_action_log_id": str(existing_action_log.id) if existing_action_log is not None else None,
    }


def _museum_pack_text(
    *,
    allow_title_override: bool = False,
    title_binding_allows_opt_out: bool = False,
) -> str:
    title_metadata = (
        """
          editable: true
          curator_override:
            allowed: true"""
        if allow_title_override
        else " {}"
    )
    validator_metadata = (
        """
metadata:
  validator_bindings:
    active:
      - binding_id: museum.title_catalog_check
        validator_agent:
          package_id: museum.catalog
          agent_id: title_catalog_validator
        applies_to:
          domain_pack_id: museum.catalog
          object_types:
            - MuseumArtifact
          field_paths:
            - artifact.title
          field_types:
            - string
        required: true
        blocking: true
        curator_override:
          allowed: true"""
        if title_binding_allows_opt_out
        else ""
    )
    return f"""pack_id: museum.catalog
display_name: Museum Catalog
version: 0.1.0
metadata_api_version: 1.0.0
status: active
object_definitions:
  - object_type: MuseumArtifact
    display_name: Museum artifact
    fields:
      - field_path: artifact.accession_id
        field_type: string
        display_name: Accession ID
        required: true
      - field_path: artifact.title
        field_type: string
        display_name: Title
        required: true
        metadata:{title_metadata}
      - field_path: condition.status
        field_type: string
{validator_metadata}
"""


def _loaded_museum_pack(
    tmp_path,
    *,
    allow_title_override: bool = False,
    title_binding_allows_opt_out: bool = False,
) -> LoadedDomainPack:
    pack_dir = tmp_path / "museum.catalog"
    pack_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = pack_dir / "domain_pack.yaml"
    metadata_path.write_text(
        _museum_pack_text(
            allow_title_override=allow_title_override,
            title_binding_allows_opt_out=title_binding_allows_opt_out,
        ),
        encoding="utf-8",
    )
    metadata = load_domain_pack_metadata(metadata_path)
    return LoadedDomainPack(
        pack_id=metadata.pack_id,
        display_name=metadata.display_name,
        version=metadata.version,
        pack_path=pack_dir,
        metadata_path=metadata_path,
        metadata=metadata,
    )


def _create_domain_envelope_submission_session(
    db_session,
    *,
    tmp_path,
    monkeypatch,
    payload: dict,
    validation_findings: list[ValidationFinding] | None = None,
    additional_objects: list[CuratableObjectEnvelope] | None = None,
    object_refs: list[ObjectRef] | None = None,
    object_metadata: dict | None = None,
    object_definition_state: DefinitionState = DefinitionState.STABLE,
    allow_title_override: bool = False,
    title_binding_allows_opt_out: bool = False,
    reviewed: bool = True,
    envelope_metadata: dict | None = None,
    object_evidence_record_ids: list[str] | None = None,
) -> dict[str, str]:
    loaded_pack = _loaded_museum_pack(
        tmp_path,
        allow_title_override=allow_title_override,
        title_binding_allows_opt_out=title_binding_allows_opt_out,
    )
    monkeypatch.setattr(
        submission_module,
        "_loaded_domain_pack_for_envelope",
        lambda _envelope: loaded_pack,
    )
    monkeypatch.setattr(
        validation_module,
        "resolve_curation_domain_pack_by_id",
        lambda pack_id: loaded_pack if pack_id == loaded_pack.pack_id else None,
    )

    document = _create_document(db_session)
    now = _now()
    session_row = ReviewSessionModel(
        created_by_id=SESSION_OWNER,
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key=REFERENCE_ADAPTER_KEY,
        profile_key="primary",
        document_id=document.id,
        session_version=1,
        total_candidates=1,
        reviewed_candidates=1,
        pending_candidates=0,
        accepted_candidates=1,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_row)
    db_session.flush()

    envelope = DomainEnvelope(
        envelope_id="museum-envelope-1",
        domain_pack_id="museum.catalog",
        status=DomainEnvelopeStatus.VALIDATED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="MuseumArtifact",
                object_id="artifact-1",
                payload=payload,
                object_refs=object_refs or [],
                metadata=object_metadata or {},
                definition_state=object_definition_state,
                evidence_record_ids=object_evidence_record_ids or [],
            ),
            *(additional_objects or []),
        ],
        validation_findings=validation_findings or [],
        metadata=dict(envelope_metadata or {}),
    )
    if reviewed:
        envelope.metadata.update(
            validation_history={"session_id": "unit-selected-session", "artifact_id": "unit-selected-artifact"},
            selected_projection={"fact_id": "unit-selected-publication"},
        )
        def selected_read(scope, reference, *, finalized=False, current=False):
            assert (finalized or current) and reference == {"fact_id": "unit-selected-publication"}
            assert scope.document_id == str(document.id)
            current = db_session.scalar(select(DomainEnvelopeModel).where(
                DomainEnvelopeModel.envelope_id == envelope.envelope_id,
            ))
            return DomainEnvelope.model_validate(current.envelope_json), {"ready": True}
        monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection", selected_read)
        monkeypatch.setattr("src.lib.validation_history.projection.read_published_projection_in_transaction",
                            lambda db, *args, **kwargs: selected_read(*args, **kwargs))
    envelope_revision = 1
    db_session.add(
        DomainEnvelopeModel(
            envelope_id=envelope.envelope_id,
            revision=envelope_revision,
            project_key="museum",
            domain_pack_key=envelope.domain_pack_id,
            domain_pack_version=envelope.domain_pack_version,
            adapter_key="museum",
            source_payload_hash="0" * 64,
            status=envelope.status,
            document_id=document.id,
            session_id=session_row.id,
            schema_ref_json={},
            object_model_ref_json={},
            model_field_ref_json={},
            envelope_json=envelope.model_dump(mode="json"),
            created_at=now,
            updated_at=now,
            checkpointed_at=now,
        )
    )
    from src.lib.validation_history.store import _body
    db_session.add(ValidationCheckpoint(
        envelope_id=envelope.envelope_id, revision=1,
        document_id=str(session_row.document_id),
        body_sha=_body(db_session, envelope.model_dump(mode="json")),
        provenance="test_known_checkpoint",
    ))
    db_session.add(
        DomainEnvelopeProjectionIndex(
            id=uuid4(),
            envelope_id=envelope.envelope_id,
            object_id="artifact-1",
            envelope_revision=envelope_revision,
            object_type="MuseumArtifact",
            projection_type="object_payload",
            projection_key="artifact-1",
            projection_status="validated",
            schema_ref_json={},
            object_model_ref_json={},
            model_field_ref_json={},
            projection_json=envelope.extracted_objects[0].model_dump(mode="json"),
            created_at=now,
            updated_at=now,
        )
    )
    db_session.flush()

    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.ACCEPTED,
        order=0,
        adapter_key=REFERENCE_ADAPTER_KEY,
        profile_key="primary",
        display_label="Artifact one",
        envelope_id=envelope.envelope_id,
        object_id="artifact-1",
        envelope_revision=envelope_revision,
        candidate_metadata={"semantic_source": "domain_envelope.extracted_objects"},
        normalized_payload={"artifact": {"title": "POISONED LEGACY NORMALIZED PAYLOAD"}},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key=REFERENCE_ADAPTER_KEY,
            version=1,
            title="Poisoned legacy draft",
            fields=[
                {
                    "field_key": "artifact.title",
                    "label": "Title",
                    "value": "POISONED LEGACY DRAFT",
                    "seed_value": "POISONED LEGACY DRAFT",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                }
            ],
            notes=None,
            created_at=now,
            updated_at=now,
            draft_metadata={},
        )
    )
    session_row.current_candidate_id = candidate.id
    db_session.add(session_row)
    db_session.commit()

    return {
        "session_id": str(session_row.id),
        "candidate_id": str(candidate.id),
        "envelope_id": envelope.envelope_id,
        "envelope_revision": str(envelope_revision),
    }


def test_loaded_domain_pack_for_envelope_propagates_registry_errors(monkeypatch):
    def raise_registry_error(domain_pack_id: str):
        assert domain_pack_id == "museum.catalog"
        raise RuntimeError("registry exploded")

    monkeypatch.setattr(
        submission_module,
        "resolve_curation_domain_pack_by_id",
        raise_registry_error,
    )
    envelope = DomainEnvelope(
        envelope_id="museum-envelope-1",
        domain_pack_id="museum.catalog",
    )

    with pytest.raises(RuntimeError, match="registry exploded"):
        submission_module._loaded_domain_pack_for_envelope(envelope)


def test_find_reusable_prepared_session_returns_only_matching_extraction_result(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)
    extraction_alpha = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="alpha",
    )
    extraction_beta = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="beta",
    )
    session_alpha = _create_session_for_extraction(
        db_session,
        document_id=document_id,
        extraction_result_id=extraction_alpha.id,
        flow_run_id=None,
    )

    reusable = module.find_reusable_prepared_session(
        db_session,
        document_id=document_id,
        adapter_key="reference_adapter",
        flow_run_id=None,
        prep_extraction_result_id=str(extraction_beta.id),
        owner_id=SESSION_OWNER,
    )

    assert reusable is None

    matching = module.find_reusable_prepared_session(
        db_session,
        document_id=document_id,
        adapter_key="reference_adapter",
        flow_run_id=None,
        prep_extraction_result_id=str(extraction_alpha.id),
        owner_id=SESSION_OWNER,
    )

    assert matching is not None
    assert matching.session_id == str(session_alpha.id)


def test_find_reusable_prepared_session_reuses_flow_run_session_for_newer_prep_result(
    db_session,
):
    document = _create_document(db_session)
    document_id = str(document.id)
    extraction_alpha = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="alpha",
        flow_run_id="flow-1",
    )
    extraction_beta = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="beta",
        flow_run_id="flow-1",
    )
    session_alpha = _create_session_for_extraction(
        db_session,
        document_id=document_id,
        extraction_result_id=extraction_alpha.id,
        flow_run_id="flow-1",
    )

    reusable = module.find_reusable_prepared_session(
        db_session,
        document_id=document_id,
        adapter_key="reference_adapter",
        flow_run_id="flow-1",
        prep_extraction_result_id=str(extraction_beta.id),
        owner_id=SESSION_OWNER,
    )

    assert reusable is not None
    assert reusable.session_id == str(session_alpha.id)


def test_create_manual_candidate_persists_candidate_updates_session_and_logs_action(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session,
        document_id=str(document.id),
        label="alpha",
    )
    session_row = _create_session_for_extraction(
        db_session,
        document_id=str(document.id),
        extraction_result_id=extraction_result.id,
    )

    response = module.create_manual_candidate(
        db_session,
        str(session_row.id),
        _build_manual_candidate_request(
            session_id=str(session_row.id), file_id=_ready_main_file_id(db_session, document)
        ),
        actor_claims={"sub": "user-1", "email": "user-1@example.org"},
    )

    assert response.candidate.source == CurationCandidateSource.MANUAL
    assert response.candidate.status == CurationCandidateStatus.PENDING
    assert response.candidate.order == 1
    assert response.candidate.display_label == "Manual candidate"
    assert response.candidate.draft.title == "Manual candidate"
    assert response.candidate.draft.fields[0].seed_value == "value alpha"
    assert response.candidate.draft.fields[0].dirty is False
    assert response.candidate.evidence_anchors[0].field_keys == ["field_a"]
    assert response.session.current_candidate_id == response.candidate.candidate_id
    assert response.session.progress.total_candidates == 2
    assert response.session.progress.pending_candidates == 2
    assert response.session.progress.manual_candidates == 1
    assert response.action_log_entry.action_type == CurationActionType.CANDIDATE_CREATED
    assert response.action_log_entry.candidate_id == response.candidate.candidate_id
    assert response.action_log_entry.draft_id == response.candidate.draft.draft_id
    assert response.action_log_entry.changed_field_keys == ["field_a", "field_b"]
    assert response.action_log_entry.evidence_anchor_ids == [
        response.candidate.evidence_anchors[0].anchor_id
    ]

    persisted_candidates = db_session.scalars(
        select(CurationCandidate)
        .where(CurationCandidate.session_id == session_row.id)
        .order_by(CurationCandidate.order)
    ).all()
    assert len(persisted_candidates) == 2
    assert persisted_candidates[-1].source == CurationCandidateSource.MANUAL

    refreshed_session = db_session.get(ReviewSessionModel, session_row.id)
    assert refreshed_session is not None
    assert refreshed_session.current_candidate_id == UUID(response.candidate.candidate_id)

    action_log_rows = db_session.scalars(
        select(SessionActionLogModel)
        .where(SessionActionLogModel.session_id == session_row.id)
        .where(SessionActionLogModel.action_type == CurationActionType.CANDIDATE_CREATED)
    ).all()
    assert len(action_log_rows) == 1
    assert action_log_rows[0].new_candidate_status == CurationCandidateStatus.PENDING


def test_manual_candidate_persists_and_serializes_selected_session_receipt(db_session):
    from src.schemas.agent_execution_revision import AgentExecutionReceipt
    document = _create_document(db_session)
    result = _create_extraction_result(db_session, document_id=str(document.id), label="alpha")
    session = _create_session_for_extraction(db_session, document_id=str(document.id), extraction_result_id=result.id)
    receipt = AgentExecutionReceipt(
        agent_id=uuid4(), agent_key="ca_fixture", agent_revision_id=uuid4(), revision=3,
        fingerprint="sha256:" + "a" * 64,
        output_contract={"output_state": "structured_extraction", "output_mode": "unprofiled_generic"},
    )
    db_session.add(CurationSessionAgentRevision(
        session_id=session.id, agent_revision_id=receipt.agent_revision_id,
        execution_receipt=receipt.model_dump(mode="json"),
    ))
    db_session.flush()
    db_session.expire(session, ["execution_revisions"])
    request = _build_manual_candidate_request(
        session_id=str(session.id), file_id=_ready_main_file_id(db_session, document)
    ).model_copy(
        update={"agent_revision_id": receipt.agent_revision_id},
    )
    response = module.create_manual_candidate(db_session, session.id, request, actor_claims={"sub": "user-1"})
    assert response.candidate.execution_receipt == receipt
    assert response.session.execution_receipts == [receipt]
    row = db_session.get(CurationCandidate, UUID(response.candidate.candidate_id))
    assert row.agent_revision_id == receipt.agent_revision_id
    assert row.execution_receipt == receipt.model_dump(mode="json")


def test_create_manual_candidate_rejects_non_manual_source(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session,
        document_id=str(document.id),
        label="alpha",
    )
    session_row = _create_session_for_extraction(
        db_session,
        document_id=str(document.id),
        extraction_result_id=extraction_result.id,
    )

    with pytest.raises(HTTPException) as exc:
        module.create_manual_candidate(
            db_session,
            str(session_row.id),
            _build_manual_candidate_request(
                session_id=str(session_row.id),
                file_id=_ready_main_file_id(db_session, document),
                source=CurationCandidateSource.IMPORTED,
            ),
            actor_claims={"sub": "user-1"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Manual candidate creation only supports source=manual"


def test_get_session_workspace_includes_backend_entity_tags(db_session):
    document = _create_document(db_session)
    now = _now()
    session_row = ReviewSessionModel(
        created_by_id=SESSION_OWNER,
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=document.id,
        session_version=1,
        total_candidates=1,
        reviewed_candidates=0,
        pending_candidates=1,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_row)
    db_session.flush()

    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="reference_adapter",
        profile_key="primary",
        display_label="Gene candidate",
        candidate_metadata={},
        normalized_payload={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()

    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="reference_adapter",
            version=1,
            title="Gene draft",
            fields=[
                {
                    "field_key": "gene_symbol",
                    "label": "Gene symbol",
                    "value": "APOE",
                    "seed_value": "APOE",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "validation_result": {
                        "status": "validated",
                        "resolver": "agr_db",
                        "candidate_matches": [
                            {
                                "label": "APOE",
                                "identifier": "HGNC:613",
                            }
                        ],
                        "warnings": [],
                    },
                    "metadata": {},
                },
                {
                    "field_key": "entity_type",
                    "label": "Entity type",
                    "value": "ATP:0000005",
                    "seed_value": "ATP:0000005",
                    "order": 1,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "validation_result": None,
                    "metadata": {},
                }
            ],
            notes="Gene note",
            created_at=now,
            updated_at=now,
            draft_metadata={
                "entity_tag": {
                    "entity_field_key": "gene_symbol",
                    "entity_type_field_key": "entity_type",
                },
            },
        )
    )
    db_session.add(
        EvidenceRecordModel(
            id=uuid4(),
            candidate_id=candidate.id,
            source=CurationEvidenceSource.EXTRACTED,
            field_keys=["gene_symbol"],
            field_group_keys=["primary"],
            is_primary=True,
            anchor={
                "anchor_kind": "snippet",
                "locator_quality": "exact_quote",
                "supports_decision": "supports",
                "sentence_text": "APOE evidence sentence",
                "snippet_text": "APOE evidence sentence",
                "page_number": 3,
                "section_title": "Results",
                "chunk_ids": ["chunk-1"],
            },
            warnings=[],
            created_at=now,
            updated_at=now,
        )
    )
    session_row.current_candidate_id = candidate.id
    db_session.commit()

    response = module.get_session_workspace(db_session, str(session_row.id), owner_sub=SESSION_OWNER)

    assert response.workspace.entity_tags[0].tag_id == str(candidate.id)
    assert response.workspace.entity_tags[0].entity_name == "APOE"
    assert response.workspace.entity_tags[0].entity_type == "ATP:0000005"
    assert response.workspace.entity_tags[0].db_status == "validated"
    assert response.workspace.entity_tags[0].db_entity_id == "HGNC:613"
    assert response.workspace.entity_tags[0].source == "ai"
    assert response.workspace.entity_tags[0].evidence is not None
    assert response.workspace.entity_tags[0].evidence.sentence_text == "APOE evidence sentence"


def test_get_session_workspace_rejects_entity_tag_candidates_missing_entity_type(db_session):
    document = _create_document(db_session)
    now = _now()
    session_row = ReviewSessionModel(
        created_by_id=SESSION_OWNER,
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=document.id,
        session_version=1,
        total_candidates=1,
        reviewed_candidates=0,
        pending_candidates=1,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_row)
    db_session.flush()

    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="reference_adapter",
        profile_key="primary",
        display_label="Gene candidate",
        candidate_metadata={},
        normalized_payload={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()

    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="reference_adapter",
            version=1,
            title="Gene draft",
            fields=[
                {
                    "field_key": "gene_symbol",
                    "label": "Gene symbol",
                    "value": "APOE",
                    "seed_value": "APOE",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "validation_result": {
                        "status": "validated",
                        "resolver": "agr_db",
                        "candidate_matches": [
                            {
                                "label": "APOE",
                                "identifier": "HGNC:613",
                            }
                        ],
                        "warnings": [],
                    },
                    "metadata": {},
                }
            ],
            notes="Gene note",
            created_at=now,
            updated_at=now,
            draft_metadata={
                "entity_tag": {
                    "entity_field_key": "gene_symbol",
                    "entity_type_field_key": "entity_type",
                },
            },
        )
    )
    session_row.current_candidate_id = candidate.id
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        module.get_session_workspace(db_session, str(session_row.id), owner_sub=SESSION_OWNER)

    assert exc.value.status_code == 500
    assert "missing an entity type" in exc.value.detail


def test_get_session_detail_returns_empty_adapter_metadata_for_zero_candidate_sessions(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session,
        document_id=str(document.id),
        label="alpha",
        candidate_count=0,
    )
    session_row = ReviewSessionModel(
        created_by_id=SESSION_OWNER,
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=UUID(str(document.id)),
        flow_run_id=extraction_result.flow_run_id,
        session_version=1,
        notes="Prepared empty session.",
        tags=[],
        total_candidates=0,
        reviewed_candidates=0,
        pending_candidates=0,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=_now(),
        created_at=_now(),
        updated_at=_now(),
    )
    db_session.add(session_row)
    db_session.commit()

    response = module.get_session_detail(db_session, str(session_row.id), owner_sub=SESSION_OWNER)

    assert response.progress.total_candidates == 0
    assert response.adapter.metadata == {}


def test_list_sessions_filters_by_origin_session_id_via_candidate_extractions(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)
    extraction_chat_one = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="alpha",
        origin_session_id="chat-session-1",
    )
    extraction_chat_two = _create_extraction_result(
        db_session,
        document_id=document_id,
        label="beta",
        origin_session_id="chat-session-2",
    )
    session_one = _create_session_for_extraction(
        db_session,
        document_id=document_id,
        extraction_result_id=extraction_chat_one.id,
    )
    _create_session_for_extraction(
        db_session,
        document_id=document_id,
        extraction_result_id=extraction_chat_two.id,
    )

    response = module.list_sessions(
        db_session,
        CurationSessionListRequest(
            filters=CurationSessionFilters(
                origin_session_id="chat-session-1",
            ),
            sort_by=CurationSessionSortField.PREPARED_AT,
            sort_direction=CurationSortDirection.DESC,
            page=1,
            page_size=25,
        ),
        current_user_id=SESSION_OWNER,
    )

    assert [session.session_id for session in response.sessions] == [str(session_one.id)]


def test_inventory_lists_only_sessions_the_caller_created_with_pagination(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)
    now = _now()
    current_user_id = "curator-1"
    other_user_id = "curator-2"

    db_session.add_all(
        [
            User(
                auth_sub=current_user_id,
                email="curator-1@example.org",
                display_name="Curator One",
                is_active=True,
                created_at=now,
                last_login=now,
            ),
            User(
                auth_sub=other_user_id,
                email="curator-2@example.org",
                display_name="Curator Two",
                is_active=True,
                created_at=now,
                last_login=now,
            ),
        ]
    )
    db_session.commit()

    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.NEW,
        prepared_at=now.replace(hour=10),
        last_worked_at=now.replace(hour=10),
        reviewed_candidates=0,
        pending_candidates=1,
        created_by_id=other_user_id,
    )
    first_created_by_current = _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=now.replace(hour=11),
        last_worked_at=now.replace(hour=11),
        reviewed_candidates=1,
        pending_candidates=0,
        created_by_id=current_user_id,
    )
    second_created_by_current = _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-beta",
        status=CurationSessionStatus.NEW,
        prepared_at=now.replace(hour=12),
        last_worked_at=now.replace(hour=12),
        reviewed_candidates=0,
        pending_candidates=1,
        created_by_id=current_user_id,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-beta",
        status=CurationSessionStatus.SUBMITTED,
        prepared_at=now.replace(hour=13),
        last_worked_at=now.replace(hour=13),
        reviewed_candidates=1,
        pending_candidates=0,
        created_by_id=other_user_id,
    )

    my_inventory_response = module.list_sessions(
        db_session,
        CurationSessionListRequest(page=1, page_size=1),
        current_user_id=current_user_id,
    )

    # Only the creator sees a session (ALL-1547).
    assert my_inventory_response.page_info.total_items == 2
    assert my_inventory_response.page_info.total_pages == 2
    assert [session.session_id for session in my_inventory_response.sessions] == [
        str(second_created_by_current.id)
    ]

    second_page = module.list_sessions(
        db_session,
        CurationSessionListRequest(page=2, page_size=1),
        current_user_id=current_user_id,
    )
    assert [session.session_id for session in second_page.sessions] == [
        str(first_created_by_current.id)
    ]


def test_list_flow_runs_returns_aggregated_summaries(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)
    now = _now()

    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.NEW,
        prepared_at=now,
        last_worked_at=now,
        reviewed_candidates=0,
        pending_candidates=2,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.SUBMITTED,
        prepared_at=now.replace(hour=14),
        last_worked_at=now.replace(hour=16),
        reviewed_candidates=2,
        pending_candidates=0,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-beta",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=now.replace(day=20),
        last_worked_at=now.replace(day=20, hour=13),
        reviewed_candidates=1,
        pending_candidates=1,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id=None,
        status=CurationSessionStatus.NEW,
        prepared_at=now.replace(day=19),
        last_worked_at=None,
        reviewed_candidates=0,
        pending_candidates=1,
    )

    response = module.list_flow_runs(
        db_session,
        CurationFlowRunListRequest(filters=CurationSessionFilters()),
        current_user_id=SESSION_OWNER,
    )

    assert [flow_run.flow_run_id for flow_run in response.flow_runs] == [
        "flow-alpha",
        "flow-beta",
    ]
    assert response.flow_runs[0].session_count == 2
    assert response.flow_runs[0].reviewed_count == 1
    assert response.flow_runs[0].pending_count == 1
    assert response.flow_runs[0].submitted_count == 1
    assert response.flow_runs[0].last_activity_at == now.replace(hour=16).replace(tzinfo=None)
    assert response.flow_runs[1].session_count == 1


def test_list_flow_run_sessions_returns_paginated_summaries(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)
    now = _now()
    newest_session = _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=now.replace(hour=18),
        last_worked_at=now.replace(hour=19),
        reviewed_candidates=1,
        pending_candidates=1,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.NEW,
        prepared_at=now.replace(hour=14),
        last_worked_at=now.replace(hour=15),
        reviewed_candidates=0,
        pending_candidates=2,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-beta",
        status=CurationSessionStatus.SUBMITTED,
        prepared_at=now.replace(day=20),
        last_worked_at=now.replace(day=20, hour=13),
        reviewed_candidates=2,
        pending_candidates=0,
    )

    response = module.list_flow_run_sessions(
        db_session,
        CurationFlowRunSessionsRequest(
            flow_run_id="flow-alpha",
            filters=CurationSessionFilters(),
            page=1,
            page_size=1,
        ),
        current_user_id=SESSION_OWNER,
    )

    assert response.flow_run.flow_run_id == "flow-alpha"
    assert response.flow_run.session_count == 2
    assert response.flow_run.reviewed_count == 1
    assert response.flow_run.pending_count == 2
    assert response.page_info.model_dump() == {
        "page": 1,
        "page_size": 1,
        "total_items": 2,
        "total_pages": 2,
        "has_next_page": True,
        "has_previous_page": False,
    }
    assert [session.session_id for session in response.sessions] == [str(newest_session.id)]


def test_list_flow_run_sessions_reuses_flow_run_summary_count_for_page_info(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    document_id = str(document.id)
    now = _now()
    newest_session = _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=now.replace(hour=18),
        last_worked_at=now.replace(hour=19),
        reviewed_candidates=1,
        pending_candidates=1,
    )
    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.NEW,
        prepared_at=now.replace(hour=14),
        last_worked_at=now.replace(hour=15),
        reviewed_candidates=0,
        pending_candidates=2,
    )

    captured_total_items: list[int | None] = []
    original_list_session_summaries = query_module._list_session_summaries

    def wrapped_list_session_summaries(*args, **kwargs):
        captured_total_items.append(kwargs.get("total_items"))
        return original_list_session_summaries(*args, **kwargs)

    monkeypatch.setattr(query_module, "_list_session_summaries", wrapped_list_session_summaries)

    response = module.list_flow_run_sessions(
        db_session,
        CurationFlowRunSessionsRequest(
            flow_run_id="flow-alpha",
            filters=CurationSessionFilters(),
            page=1,
            page_size=1,
        ),
        current_user_id=SESSION_OWNER,
    )

    assert captured_total_items == [response.flow_run.session_count]
    assert response.flow_run.session_count == 2
    assert response.page_info.total_items == 2
    assert [session.session_id for session in response.sessions] == [str(newest_session.id)]


def test_list_flow_run_sessions_raises_not_found_for_unknown_group(db_session):
    document = _create_document(db_session)
    document_id = str(document.id)

    _create_review_session(
        db_session,
        document_id=document_id,
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.NEW,
        prepared_at=_now(),
        last_worked_at=_now(),
        reviewed_candidates=0,
        pending_candidates=1,
    )

    with pytest.raises(HTTPException) as exc:
        module.list_flow_run_sessions(
            db_session,
            CurationFlowRunSessionsRequest(
                flow_run_id="flow-missing",
                filters=CurationSessionFilters(),
            ),
            current_user_id=SESSION_OWNER,
        )

    assert exc.value.status_code == 404
    assert exc.value.detail == "Flow run flow-missing not found"


def test_decide_candidate_accepts_and_advances_to_next_pending(db_session):
    seeded = _create_decision_session(db_session)

    response = module.decide_candidate(
        db_session,
        seeded["first_candidate_id"],
        CurationCandidateDecisionRequest(
            session_id=seeded["session_id"],
            candidate_id=seeded["first_candidate_id"],
            action=CurationCandidateAction.ACCEPT,
            advance_queue=True,
        ),
        {
            "sub": "user-1",
            "email": "user-1@example.org",
            "name": "Curator One",
        },
    )

    assert response.candidate.status == CurationCandidateStatus.ACCEPTED
    assert response.session.status == CurationSessionStatus.IN_PROGRESS
    assert response.session.current_candidate_id == seeded["second_candidate_id"]
    assert response.next_candidate_id == seeded["second_candidate_id"]
    assert response.session.progress.model_dump() == {
        "total_candidates": 2,
        "reviewed_candidates": 1,
        "pending_candidates": 1,
        "accepted_candidates": 1,
        "rejected_candidates": 0,
        "manual_candidates": 0,
        "hidden_candidates": 0,
    }
    assert response.action_log_entry.action_type == CurationActionType.CANDIDATE_ACCEPTED
    assert response.action_log_entry.previous_candidate_status == CurationCandidateStatus.PENDING
    assert response.action_log_entry.new_candidate_status == CurationCandidateStatus.ACCEPTED


def test_delete_candidate_removes_candidate_children_and_updates_session(db_session):
    seeded = _create_decision_session(
        db_session,
        with_manual_evidence=True,
        with_existing_action_log=True,
    )
    now = _now()

    db_session.add_all([
        ValidationSnapshotModel(
            id=uuid4(),
            scope=CurationValidationScope.SESSION,
            session_id=UUID(seeded["session_id"]),
            candidate_id=None,
            adapter_key="reference_adapter",
            state=CurationValidationSnapshotState.COMPLETED,
            field_results={},
            summary={
                "state": "completed",
                "counts": {
                    "validated": 1,
                    "ambiguous": 0,
                    "not_found": 0,
                    "invalid_format": 0,
                    "conflict": 0,
                    "skipped": 0,
                    "overridden": 0,
                },
                "warnings": [],
                "stale_field_keys": [],
            },
            warnings=[],
            requested_at=now,
            completed_at=now,
        ),
        ValidationSnapshotModel(
            id=uuid4(),
            scope=CurationValidationScope.CANDIDATE,
            session_id=UUID(seeded["session_id"]),
            candidate_id=UUID(seeded["first_candidate_id"]),
            adapter_key="reference_adapter",
            state=CurationValidationSnapshotState.COMPLETED,
            field_results={},
            summary={
                "state": "completed",
                "counts": {
                    "validated": 1,
                    "ambiguous": 0,
                    "not_found": 0,
                    "invalid_format": 0,
                    "conflict": 0,
                    "skipped": 0,
                    "overridden": 0,
                },
                "warnings": [],
                "stale_field_keys": [],
            },
            warnings=[],
            requested_at=now,
            completed_at=now,
        ),
    ])
    db_session.commit()

    response = module.delete_candidate(
        db_session,
        seeded["session_id"],
        seeded["first_candidate_id"],
        actor_claims={
            "sub": "user-1",
            "email": "user-1@example.org",
            "name": "Curator One",
        },
    )

    assert response.deleted_candidate_id == seeded["first_candidate_id"]
    assert response.session.current_candidate_id == seeded["second_candidate_id"]
    assert response.session.progress.model_dump() == {
        "total_candidates": 1,
        "reviewed_candidates": 0,
        "pending_candidates": 1,
        "accepted_candidates": 0,
        "rejected_candidates": 0,
        "manual_candidates": 0,
        "hidden_candidates": 0,
    }
    assert response.action_log_entry.action_type == CurationActionType.CANDIDATE_DELETED
    assert response.action_log_entry.previous_candidate_status == CurationCandidateStatus.PENDING
    assert response.action_log_entry.candidate_id is None
    assert response.action_log_entry.draft_id is None
    assert response.action_log_entry.metadata["deleted_candidate_id"] == seeded["first_candidate_id"]
    assert response.action_log_entry.metadata["next_candidate_id"] == seeded["second_candidate_id"]

    assert db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"])) is None
    assert db_session.get(DraftModel, UUID(seeded["first_draft_id"])) is None

    remaining_evidence = db_session.scalars(select(EvidenceRecordModel)).all()
    assert remaining_evidence == []

    remaining_snapshots = db_session.scalars(select(ValidationSnapshotModel)).all()
    assert remaining_snapshots == []

    action_logs = (
        db_session.query(SessionActionLogModel)
        .filter(SessionActionLogModel.session_id == UUID(seeded["session_id"]))
        .order_by(SessionActionLogModel.occurred_at.asc(), SessionActionLogModel.id.asc())
        .all()
    )

    assert len(action_logs) == 1
    assert action_logs[0].action_type == CurationActionType.CANDIDATE_DELETED
    assert action_logs[0].candidate_id is None


def test_decide_candidate_reset_reverts_draft_and_keeps_existing_audit_entries(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
        with_manual_evidence=True,
        with_existing_action_log=True,
    )

    response = module.decide_candidate(
        db_session,
        seeded["first_candidate_id"],
        CurationCandidateDecisionRequest(
            session_id=seeded["session_id"],
            candidate_id=seeded["first_candidate_id"],
            action=CurationCandidateAction.RESET,
            advance_queue=False,
        ),
        {
            "sub": "user-1",
            "email": "user-1@example.org",
        },
    )

    assert response.candidate.status == CurationCandidateStatus.PENDING
    assert response.session.current_candidate_id == seeded["first_candidate_id"]
    assert response.next_candidate_id is None
    assert response.candidate.draft.fields[0].value == "seed-1"
    assert response.candidate.draft.fields[0].dirty is False
    assert response.candidate.draft.fields[0].stale_validation is False
    assert response.candidate.draft.fields[0].evidence_anchor_ids == []
    assert response.candidate.draft.notes is None
    assert response.candidate.evidence_anchors == []
    assert response.action_log_entry.action_type == CurationActionType.CANDIDATE_RESET
    assert response.action_log_entry.previous_candidate_status == CurationCandidateStatus.ACCEPTED
    assert response.action_log_entry.new_candidate_status == CurationCandidateStatus.PENDING
    assert response.action_log_entry.evidence_anchor_ids == [seeded["manual_evidence_id"]]

    action_logs = (
        db_session.query(SessionActionLogModel)
        .filter(SessionActionLogModel.session_id == UUID(seeded["session_id"]))
        .order_by(SessionActionLogModel.occurred_at.asc(), SessionActionLogModel.id.asc())
        .all()
    )

    assert len(action_logs) == 2
    assert str(action_logs[0].id) == seeded["existing_action_log_id"]
    assert action_logs[0].action_type == CurationActionType.CANDIDATE_UPDATED
    assert action_logs[1].action_type == CurationActionType.CANDIDATE_RESET


def test_validate_candidate_only_refreshes_requested_field_subset(db_session, monkeypatch):
    document = _create_document(db_session)
    session_row = _create_review_session(
        db_session,
        document_id=str(document.id),
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=_now(),
        last_worked_at=_now(),
        reviewed_candidates=0,
        pending_candidates=1,
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="test",
        profile_key="primary",
        display_label="Candidate",
        normalized_payload={},
        candidate_metadata={},
        created_at=_now(),
        updated_at=_now(),
    )
    db_session.add(candidate)
    db_session.flush()
    draft = DraftModel(
        id=uuid4(),
        candidate_id=candidate.id,
        adapter_key="test",
        version=1,
        title="Candidate draft",
        summary="Candidate summary",
        fields=[
            {
                "field_key": "field_a",
                "label": "Field A",
                "value": "Alpha",
                "seed_value": "Alpha",
                "order": 0,
                "required": True,
                "read_only": False,
                "dirty": False,
                "stale_validation": True,
                "evidence_anchor_ids": [],
                "metadata": {},
            },
            {
                "field_key": "field_b",
                "label": "Field B",
                "value": "Beta",
                "seed_value": "Beta",
                "order": 1,
                "required": False,
                "read_only": False,
                "dirty": False,
                "stale_validation": True,
                "evidence_anchor_ids": [],
                "validation_result": {
                    "status": "ambiguous",
                    "resolver": "fixture",
                    "candidate_matches": [],
                    "warnings": ["Needs follow-up"],
                },
                "metadata": {},
            },
        ],
        notes="Test draft",
        created_at=_now(),
        updated_at=_now(),
        draft_metadata={},
    )
    db_session.add(draft)
    db_session.commit()

    commit_calls = 0

    def _commit_spy():
        nonlocal commit_calls
        commit_calls += 1

    monkeypatch.setattr(db_session, "commit", _commit_spy)

    response = module.validate_candidate(
        db_session,
        candidate.id,
        CurationCandidateValidationRequest(
            session_id=str(session_row.id),
            candidate_id=str(candidate.id),
            field_keys=["field_a"],
        ),
        user_id=SESSION_OWNER,
    )

    fields_by_key = {
        field.field_key: field
        for field in response.candidate.draft.fields
    }
    assert fields_by_key["field_a"].stale_validation is False
    assert fields_by_key["field_a"].validation_result is not None
    assert fields_by_key["field_a"].validation_result.status == "skipped"
    assert fields_by_key["field_b"].stale_validation is True
    assert fields_by_key["field_b"].validation_result is not None
    assert fields_by_key["field_b"].validation_result.status == "ambiguous"
    assert response.validation_snapshot.summary.stale_field_keys == ["field_b"]
    assert response.validation_snapshot.summary.counts.skipped == 1
    assert response.validation_snapshot.summary.counts.ambiguous == 1
    assert response.validation_snapshot.field_results["field_b"].status == "ambiguous"
    assert response.candidate.validation is not None
    assert response.candidate.validation.stale_field_keys == ["field_b"]
    assert commit_calls == 0


def test_validate_candidate_uses_envelope_findings_instead_of_dirty_draft_state(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    session_row = _create_review_session(
        db_session,
        document_id=str(document.id),
        flow_run_id="flow-alpha",
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=_now(),
        last_worked_at=_now(),
        reviewed_candidates=0,
        pending_candidates=1,
    )
    object_ref = ObjectRef(pending_ref_id="object-1", object_type="GeneAssertion")
    envelope = DomainEnvelope(
        envelope_id="env-validation-on-demand",
        domain_pack_id="fixture.pack",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                pending_ref_id="object-1",
                payload={
                    "gene": {
                        "symbol": "ABC-1",
                        "identifier": "AGR:0001",
                    }
                },
            )
        ],
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.INFO,
                status=ValidationFindingStatus.RESOLVED,
                code="domain_pack.validator_lookup_resolved",
                message="Gene symbol resolved through AGR lookup.",
                field_ref=FieldRef(object_ref=object_ref, field_path="gene.symbol"),
                details={
                    "lookup_status": "success",
                    "lookup_attempts": [
                        {
                            "lookup_status": "success",
                            "resolved_id": "AGR:0001",
                            "resolved_label": "ABC-1",
                        }
                    ],
                },
            )
        ],
    )
    db_session.add(
        DomainEnvelopeModel(
            envelope_id=envelope.envelope_id,
            revision=1,
            project_key="fixture",
            domain_pack_key="fixture.pack",
            adapter_key="test",
            source_payload_hash="0" * 64,
            status=envelope.status,
            document_id=session_row.document_id,
            session_id=session_row.id,
            envelope_json=envelope.model_dump(mode="json"),
            created_at=_now(),
            updated_at=_now(),
            checkpointed_at=_now(),
        )
    )
    from src.lib.validation_history.store import _body
    db_session.add(ValidationCheckpoint(
        envelope_id=envelope.envelope_id, revision=1,
        document_id=str(session_row.document_id),
        body_sha=_body(db_session, envelope.model_dump(mode="json")),
        provenance="test_known_checkpoint",
    ))
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="test",
        profile_key="primary",
        display_label="Candidate",
        envelope_id=envelope.envelope_id,
        object_id="object-1",
        envelope_revision=1,
        normalized_payload={},
        candidate_metadata={"semantic_source": "domain_envelope.extracted_objects"},
        created_at=_now(),
        updated_at=_now(),
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="test",
            version=1,
            title="Candidate draft",
            fields=[
                {
                    "field_key": "gene.symbol",
                    "label": "Gene symbol",
                    "value": "ABC-1",
                    "seed_value": "ABC-1",
                    "order": 0,
                    "dirty": False,
                    "stale_validation": True,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                },
                {
                    "field_key": "gene.identifier",
                    "label": "Gene ID",
                    "value": "AGR:0002",
                    "seed_value": "AGR:0001",
                    "order": 1,
                    "dirty": True,
                    "stale_validation": True,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                },
            ],
            created_at=_now(),
            updated_at=_now(),
            draft_metadata={"semantic_source": "domain_envelope.extracted_objects"},
        )
    )
    db_session.commit()
    loaded_pack = SimpleNamespace(pack_id="fixture.pack")
    monkeypatch.setattr(
        validation_module,
        "resolve_curation_domain_pack_by_id",
        lambda pack_id: loaded_pack if pack_id == "fixture.pack" else None,
    )

    response = module.validate_candidate(
        db_session,
        candidate.id,
        CurationCandidateValidationRequest(
            session_id=str(session_row.id),
            candidate_id=str(candidate.id),
            force=True,
        ),
        user_id=SESSION_OWNER,
    )

    fields_by_key = {field.field_key: field for field in response.candidate.draft.fields}
    assert fields_by_key["gene.symbol"].validation_result.status == "validated"
    assert fields_by_key["gene.symbol"].validation_result.resolver == (
        "domain_envelope_validation_findings"
    )
    assert fields_by_key["gene.identifier"].validation_result.status == "skipped"
    assert fields_by_key["gene.identifier"].validation_result.resolver == (
        "domain_envelope_validation_findings"
    )
    assert (
        "validation status was not inferred from the populated draft value"
        in fields_by_key["gene.identifier"].validation_result.warnings[0]
    )
    assert response.validation_snapshot.summary.counts.validated == 1
    assert response.validation_snapshot.summary.counts.overridden == 0
    assert response.validation_snapshot.summary.counts.skipped == 1




















def test_workspace_validation_skips_envelope_dispatch_for_non_envelope_candidates(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    session_row = _create_review_session(
        db_session,
        document_id=str(document.id),
        flow_run_id=None,
        status=CurationSessionStatus.IN_PROGRESS,
        prepared_at=_now(),
        last_worked_at=_now(),
        reviewed_candidates=0,
        pending_candidates=1,
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session_row.id,
        source=CurationCandidateSource.MANUAL,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="test",
        display_label="Manual candidate",
        normalized_payload={},
        candidate_metadata={},
        created_at=_now(),
        updated_at=_now(),
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="test",
            version=1,
            title="Manual candidate",
            fields=[
                {
                    "field_key": "field_a",
                    "label": "Field A",
                    "value": "",
                    "seed_value": "",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": True,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                }
            ],
            created_at=_now(),
            updated_at=_now(),
            draft_metadata={},
        )
    )
    db_session.commit()

    def _unexpected_dispatch(*_args, **_kwargs):
        raise AssertionError("domain-pack dispatch should not run for generic candidates")


    response = module.validate_candidate(
        db_session,
        candidate.id,
        CurationCandidateValidationRequest(
            session_id=str(session_row.id),
            candidate_id=str(candidate.id),
            force=True,
        ),
        user_id=SESSION_OWNER,
    )

    assert response.validation_snapshot.envelope_id is None
    assert response.validation_snapshot.field_results[
        "field_a"
    ].status is FieldValidationStatus.INVALID_FORMAT


def test_submission_preview_builds_preview_payload_and_candidate_readiness(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    captured_context: dict[str, object] = {}
    validate = submission_module.validate_session

    def _validate_with_actor_context(db, session_id, request, **kwargs):
        captured_context.update(kwargs)
        return validate(db, session_id, request, **kwargs)

    monkeypatch.setattr(
        submission_module,
        "validate_session",
        _validate_with_actor_context,
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.PREVIEW,
        ),
    )

    readiness_by_candidate = {
        readiness.candidate_id: readiness
        for readiness in response.submission.readiness
    }

    assert response.submission.status == CurationSubmissionStatus.PREVIEW_READY
    assert response.submission.target_key == "reference_adapter.default"
    assert response.session_validation is not None
    assert readiness_by_candidate[seeded["first_candidate_id"]].ready is True
    assert readiness_by_candidate[seeded["first_candidate_id"]].blocking_reasons == []
    assert readiness_by_candidate[seeded["second_candidate_id"]].ready is False
    assert readiness_by_candidate[seeded["second_candidate_id"]].blocking_reasons == [
        "Candidate is still pending curator review."
    ]
    assert response.submission.payload is not None
    assert response.submission.payload.target_key == "reference_adapter.default"
    assert response.submission.payload.payload_json is not None
    assert response.submission.payload.payload_json["candidate_count"] == 1
    assert response.submission.payload.payload_json["candidates"][0]["candidate_id"] == (
        seeded["first_candidate_id"]
    )
    assert captured_context == {
        "user_id": SESSION_OWNER,
        "active_groups": ["ZFIN"],
    }
    assert response.submission.payload.candidate_ids == [seeded["first_candidate_id"]]
    assert response.submission.payload.payload_text is None


def test_direct_submission_preview_defaults_when_one_transport_target_is_configured(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )

    class StubSubmissionAdapterRegistry:
        def target_keys(self):
            return (DEFAULT_JSON_BUNDLE_TARGET_KEY,)

        def require(self, target_key):
            # The optional transport is unavailable after target selection.
            raise KeyError(target_key)

    overlapping_payload = {"tags": ["reviewed"], "reference_curie": "catalog-1"}

    class CatalogExportAdapter(JsonBundleExportAdapter):
        def build_export_bundle(self, *, mode, target_key, export_context):
            return ExportBundleArtifact(payload_json=overlapping_payload)

    catalog_adapter = CatalogExportAdapter(adapter_key=REFERENCE_ADAPTER_KEY)
    monkeypatch.setattr(
        submission_module,
        "_export_adapter_registry",
        lambda: ExportAdapterRegistry((catalog_adapter,)),
    )
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: StubSubmissionAdapterRegistry(),
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
    )

    assert response.submission.status == CurationSubmissionStatus.PREVIEW_READY
    assert response.submission.target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY
    assert response.submission.payload is not None
    assert response.submission.payload.mode == SubmissionMode.DIRECT_SUBMIT
    assert response.submission.payload.target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY
    assert response.submission.payload.candidate_ids == [seeded["first_candidate_id"]]

    assert response.submission.payload.payload_json == overlapping_payload
    assert response.confirmation_summary is None


def test_direct_submission_preview_checks_readiness_when_payload_is_omitted(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    adapter = NoOpSubmissionAdapter()
    monkeypatch.setattr(
        adapter,
        "_check_readiness",
        lambda **kwargs: SubmissionReadinessResult(ready=False, validation_errors=("Unavailable",)),
    )
    registry = SubmissionAdapterRegistry((adapter,))
    monkeypatch.setattr(submission_module, "_submission_adapter_registry", lambda: registry)

    response = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            include_payload=False,
        ),
        actor_claims={"sub": SESSION_OWNER},
    )

    assert response.submission.payload is None
    assert response.submission.status == CurationSubmissionStatus.VALIDATION_ERRORS
    assert response.submission.validation_errors == ["Unavailable"]


def test_direct_submission_preview_requires_target_when_multiple_transports_are_configured(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )

    class StubSubmissionAdapterRegistry:
        def target_keys(self):
            return (DEFAULT_JSON_BUNDLE_TARGET_KEY, "verified_downstream_target")

    class StubExportAdapterRegistry:
        def get(self, adapter_key):
            return SimpleNamespace(
                supported_target_keys=(
                    DEFAULT_JSON_BUNDLE_TARGET_KEY,
                    "verified_downstream_target",
                )
            )

    monkeypatch.setattr(
        submission_module,
        "_export_adapter_registry",
        lambda: StubExportAdapterRegistry(),
    )
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: StubSubmissionAdapterRegistry(),
    )

    with pytest.raises(HTTPException) as exc:
        module.submission_preview(
            db_session,
            seeded["session_id"],
            CurationSubmissionPreviewRequest(
                session_id=seeded["session_id"],
                mode=SubmissionMode.DIRECT_SUBMIT,
            ),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == (
        "Submission target is required when multiple direct-submit transports are configured"
    )


def test_default_direct_submission_target_requires_supported_adapter_target(monkeypatch):
    class StubExportRegistry:
        def get(self, adapter_key):
            return SimpleNamespace(supported_target_keys=())

    class StubSubmissionRegistry:
        def target_keys(self):
            return ("unowned_target",)

    monkeypatch.setattr(
        submission_module,
        "_export_adapter_registry",
        lambda: StubExportRegistry(),
    )
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: StubSubmissionRegistry(),
    )

    with pytest.raises(HTTPException) as exc:
        submission_module._default_direct_submission_target_key(
            adapter_key="adapter_without_targets",
            supported_target_keys=(),
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Submission target is not configured"


def test_default_direct_submission_target_selects_registered_allele_transport():
    submission_module._export_adapter_registry.cache_clear()
    submission_module._submission_adapter_registry.cache_clear()

    try:
        target_key = submission_module._default_direct_submission_target_key(
            adapter_key="allele",
            supported_target_keys=(),
        )
    finally:
        submission_module._export_adapter_registry.cache_clear()
        submission_module._submission_adapter_registry.cache_clear()

    assert target_key == "allele_verified_association_targets"


def test_submission_preview_routes_payload_generation_through_submission_adapter(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    captured: dict[str, object] = {}

    class StubSubmissionAdapter:
        adapter_key = "reference_adapter"
        supported_submission_modes = (SubmissionMode.PREVIEW,)
        supported_target_keys = ("adapter_owned_preview_target",)

        def build_submission_payload(self, *, mode, target_key, payload_context):
            captured["mode"] = mode
            captured["target_key"] = target_key
            captured["payload_context"] = payload_context
            return SubmissionPayloadContract(
                mode=mode,
                target_key=target_key,
                adapter_key=self.adapter_key,
                candidate_ids=list(payload_context["candidate_ids"]),
                payload_json={"adapter_owned": True},
            )

    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_domain_adapter",
        lambda adapter_key: StubSubmissionAdapter(),
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.PREVIEW,
        ),
    )

    assert captured["mode"] == SubmissionMode.PREVIEW
    assert captured["target_key"] == "adapter_owned_preview_target"
    assert captured["payload_context"]["candidate_ids"] == [seeded["first_candidate_id"]]
    assert captured["payload_context"]["candidate_count"] == 1
    assert response.submission.payload is not None
    assert response.submission.payload.payload_json == {"adapter_owned": True}


def test_submission_validation_blocking_reason_ignores_warning_only_fields():
    field = module.CurationDraftFieldSchema.model_validate(
        {
            "field_key": "identifiers.pmid",
            "label": "PMID",
            "value": None,
            "seed_value": None,
            "order": 0,
            "required": False,
            "read_only": False,
            "dirty": False,
            "stale_validation": False,
            "evidence_anchor_ids": [],
            "metadata": {
                "validation": {
                    "rules": ["pmid_format"],
                    "severity": "warning",
                }
            },
        }
    )
    validation_result = FieldValidationResult(
        status=FieldValidationStatus.INVALID_FORMAT,
        warnings=["PMID is optional."],
    )

    assert module._submission_validation_blocking_reason(field, validation_result) is None


def test_submission_preview_handles_candidates_without_matching_validation_snapshots(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )

    monkeypatch.setattr(
        submission_module,
        "validate_session",
        lambda *_args, **_kwargs: SimpleNamespace(
            candidate_validations=[],
            session_validation=None,
        ),
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.PREVIEW,
            target_key="review_export_bundle",
            include_payload=False,
        ),
    )

    readiness_by_candidate = {
        readiness.candidate_id: readiness
        for readiness in response.submission.readiness
    }

    assert readiness_by_candidate[seeded["first_candidate_id"]].ready is True
    assert readiness_by_candidate[seeded["first_candidate_id"]].blocking_reasons == []
    assert readiness_by_candidate[seeded["second_candidate_id"]].ready is False
    assert readiness_by_candidate[seeded["second_candidate_id"]].blocking_reasons == [
        "Candidate is still pending curator review."
    ]
    assert response.submission.payload is None
    assert response.session_validation is None


def test_submission_preview_builds_export_payload_when_ready_candidates_are_filtered(
    db_session,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    first_candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert first_candidate is not None
    assert first_candidate.draft is not None

    first_candidate.draft.fields = [
        {
            "field_key": "field_a",
            "label": "Field A",
            "value": None,
            "seed_value": None,
            "order": 0,
            "required": True,
            "read_only": False,
            "dirty": False,
            "stale_validation": True,
            "evidence_anchor_ids": [],
            "metadata": {},
        }
    ]
    db_session.add(first_candidate.draft)
    db_session.commit()

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key="review_export_bundle",
        ),
    )

    readiness_by_candidate = {
        readiness.candidate_id: readiness
        for readiness in response.submission.readiness
    }

    assert response.submission.status == CurationSubmissionStatus.EXPORT_READY
    assert readiness_by_candidate[seeded["first_candidate_id"]].ready is False
    assert readiness_by_candidate[seeded["first_candidate_id"]].blocking_reasons == [
        "Field A is empty or invalid."
    ]
    assert response.submission.payload is not None
    assert response.submission.payload.candidate_ids == []
    assert response.submission.payload.payload_json is not None
    assert response.submission.payload.payload_json["candidate_count"] == 0
    assert response.submission.payload.payload_text is not None
    assert response.submission.payload.content_type == "application/json"
    assert (
        response.submission.payload.filename
        == f"reference_adapter-{seeded['session_id']}-export-bundle.json"
    )
    assert response.submission.payload.warnings == [
        "No accepted candidates are ready for submission."
    ]


def test_submission_export_reads_domain_envelope_at_expected_revision(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            },
            "condition": {"status": "stable"},
        },
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            expected_envelope_revisions={
                seeded["envelope_id"]: int(seeded["envelope_revision"]),
            },
        ),
    )

    assert response.submission.payload is not None
    payload = response.submission.payload.payload_json
    assert payload is not None
    assert response.submission.readiness[0].ready is True
    assert response.submission.readiness[0].blockers == []
    assert payload["candidate_count"] == 1
    assert payload["candidates"] == []
    envelope_candidate = payload["domain_envelope_candidates"][0]
    assert envelope_candidate["candidate_id"] == seeded["candidate_id"]
    assert envelope_candidate["semantic_source"] == "domain_envelope.extracted_objects"
    assert envelope_candidate["payload"]["artifact"]["title"] == "Bronze astrolabe"
    assert "POISONED" not in json.dumps(payload)


def test_domain_envelope_snapshot_includes_selected_object_reference_closure():
    envelope = DomainEnvelope(
        envelope_id="museum-envelope-1",
        domain_pack_id="museum.catalog",
        status=DomainEnvelopeStatus.VALIDATED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="MuseumSource",
                object_id="source-1",
                payload={"accession_id": "S-1"},
            ),
            CuratableObjectEnvelope(
                object_type="EvidenceQuote",
                object_id="quote-1",
                payload={"quote": "The astrolabe was catalogued."},
            ),
            CuratableObjectEnvelope(
                object_type="MuseumArtifact",
                object_id="artifact-1",
                payload={"title": "Bronze astrolabe"},
                object_refs=[
                    ObjectRef(object_id="source-1", object_type="MuseumSource"),
                ],
                field_refs=[
                    FieldRef(
                        object_ref=ObjectRef(
                            object_id="quote-1",
                            object_type="EvidenceQuote",
                        ),
                        field_path="quote",
                    )
                ],
            ),
        ],
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.INFO,
                status=ValidationFindingStatus.RESOLVED,
                code="museum.artifact.checked",
                message="Artifact was reviewed.",
                object_ref=ObjectRef(
                    object_id="artifact-1",
                    object_type="MuseumArtifact",
                ),
            ),
            ValidationFinding(
                severity=ValidationFindingSeverity.INFO,
                status=ValidationFindingStatus.RESOLVED,
                code="museum.source.checked",
                message="Source was reviewed.",
                object_ref=ObjectRef(
                    object_id="source-1",
                    object_type="MuseumSource",
                ),
            ),
            ValidationFinding(
                severity=ValidationFindingSeverity.WARNING,
                status=ValidationFindingStatus.WAIVED,
                code="museum.envelope.checked",
                message="Envelope was reviewed.",
            ),
        ],
    )

    snapshot = submission_module._domain_envelope_snapshot(
        envelope_row=SimpleNamespace(
            revision=2,
            schema_provider="test",
            schema_ref_json={"schema_id": "museum.schema"},
            object_model_ref_json={},
            model_field_ref_json={},
        ),
        envelope=envelope,
        selected_object_ids=["artifact-1"],
    )

    assert snapshot["selected_object_ids"] == ["artifact-1"]
    assert [item["object_id"] for item in snapshot["extracted_objects"]] == [
        "source-1",
        "quote-1",
        "artifact-1",
    ]
    assert [finding["code"] for finding in snapshot["validation_findings"]] == [
        "museum.artifact.checked",
        "museum.envelope.checked",
    ]
    assert snapshot["validation_findings"][1]["object_ref"] is None
    assert snapshot["validation_findings"][1]["field_ref"] is None
    validation_payload = {
        key: snapshot[key]
        for key in (
            "envelope_id",
            "domain_pack_id",
            "domain_pack_version",
            "status",
            "schema_ref",
            "extracted_objects",
            "validation_findings",
            "metadata",
        )
    }
    DomainEnvelope.model_validate(validation_payload)


def test_session_serializer_preserves_materialized_validator_findings_and_refs(
    db_session,
    tmp_path,
    monkeypatch,
):
    reference_ref = ObjectRef(object_id="gene-reference-1", object_type="Gene")
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"title": "Gene mention"}},
        additional_objects=[
            CuratableObjectEnvelope(
                object_type="Gene",
                object_id="gene-reference-1",
                status=CuratableObjectStatus.VALIDATED,
                payload={"primary_external_id": "AGR:0001", "gene_symbol": "abc-1"},
                metadata={
                    "object_role": "validated_reference",
                    "validator_materialization": {
                        "source": "domain_validator_result",
                        "validator_binding_id": "fixture.gene_lookup",
                    },
                },
            )
        ],
        object_refs=[reference_ref],
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.INFO,
                status=ValidationFindingStatus.RESOLVED,
                code="domain_pack.validator_resolved",
                message="Gene reference resolved.",
                object_ref=ObjectRef(
                    object_id="artifact-1",
                    object_type="MuseumArtifact",
                ),
                details={
                    "validation_result": {
                        "status": "resolved",
                        "resolved_objects": [
                            {
                                "object_type": "Gene",
                                "canonical_id": "AGR:0001",
                                "payload": {"primary_external_id": "AGR:0001"},
                            }
                        ],
                    }
                },
            )
        ],
    )
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))

    envelope = serializer_module._candidate_domain_envelope(candidate)

    assert envelope is not None
    assert envelope.extracted_objects[0].object_refs == [reference_ref]
    assert envelope.extracted_objects[1].metadata["validator_materialization"] == {
        "source": "domain_validator_result",
        "validator_binding_id": "fixture.gene_lookup",
    }
    assert envelope.validation_findings[0].details["validation_result"][
        "resolved_objects"
    ][0]["canonical_id"] == "AGR:0001"


def test_submission_export_reports_stale_explicit_domain_envelope_revision_blocker(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            },
            "condition": {"status": "stable"},
        },
    )
    envelope_row = db_session.get(DomainEnvelopeModel, seeded["envelope_id"])
    assert envelope_row is not None
    envelope_row.revision = 2
    db_session.add(envelope_row)
    db_session.commit()

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            expected_envelope_revisions={
                seeded["envelope_id"]: int(seeded["envelope_revision"]),
            },
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is False
    assert readiness.blockers[0].envelope_id == seeded["envelope_id"]
    assert readiness.blockers[0].object_id == "artifact-1"
    assert readiness.blockers[0].field_path is None
    assert readiness.blockers[0].severity == "blocker"
    assert readiness.blockers[0].status == "stale_revision"
    assert readiness.blockers[0].code == "domain_envelope.stale_revision"
    assert response.submission.payload is not None
    assert response.submission.payload.payload_json is not None
    assert response.submission.payload.payload_json["candidate_count"] == 0


def test_submission_export_blocks_missing_required_domain_field_without_allowed_override(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1"}},
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is False
    assert response.submission.payload is not None
    assert response.submission.payload.payload_json is not None
    assert response.submission.payload.payload_json["candidate_count"] == 0
    assert response.submission.payload.payload_json["domain_envelope_candidates"] == []
    blocker = readiness.blockers[0]
    assert blocker.envelope_id == seeded["envelope_id"]
    assert blocker.object_id == "artifact-1"
    assert blocker.field_path == "artifact.title"
    assert blocker.severity == "blocker"
    assert blocker.status == "open"
    assert blocker.code == "domain_envelope.required_field_missing"


def test_submission_export_blocks_missing_required_host_context(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Bronze astrolabe"}},
        object_metadata={
            "export_behavior": {
                "required_export_context_fields": ["condition.status"],
            }
        },
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    blocker = response.submission.readiness[0].blockers[0]
    assert blocker.envelope_id == seeded["envelope_id"]
    assert blocker.object_id == "artifact-1"
    assert blocker.field_path == "condition.status"
    assert blocker.severity == "blocker"
    assert blocker.status == "missing_host_context"
    assert blocker.code == "domain_envelope.missing_export_context"


def test_submission_export_blocks_unstable_definition_state(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        object_definition_state=DefinitionState.DRAFT,
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    blocker = response.submission.readiness[0].blockers[0]
    assert blocker.envelope_id == seeded["envelope_id"]
    assert blocker.object_id == "artifact-1"
    assert blocker.field_path is None
    assert blocker.severity == "blocker"
    assert blocker.status == "definition_state"
    assert blocker.code == "domain_envelope.definition_state_blocked"
    assert blocker.details["definition_state"] == "draft"


def test_definition_state_gate_accepts_validated_promoted_builder_object():
    promoted_object = CuratableObjectEnvelope(
        object_type="FixtureMention",
        pending_ref_id="fixture-mention-1",
        status=CuratableObjectStatus.VALIDATED,
        definition_state=DefinitionState.STABLE,
    )
    envelope = DomainEnvelope(
        envelope_id="builder-envelope",
        domain_pack_id="fixture.pack",
        extracted_objects=[promoted_object],
    )
    object_definition = DomainPackObjectDefinition(
        object_type="FixtureMention",
        display_name="Fixture mention",
        definition_state=DefinitionState.STABLE,
    )

    assert submission_module._definition_state_blockers(
        envelope=envelope,
        object_id="fixture-mention-1",
        domain_object=promoted_object,
        object_definition=object_definition,
        projection_ref={},
    ) == []


def test_execute_submission_rejects_domain_envelope_readiness_blockers(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1"}},
    )

    with pytest.raises(HTTPException) as exc:
        module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ),
            actor_claims={"sub": "user-1"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == (
        "Domain-envelope readiness blockers prevent direct submission"
    )
    assert exc.value.detail["blockers"][0]["field_path"] == "artifact.title"
    assert exc.value.detail["blockers"][0]["code"] == (
        "domain_envelope.required_field_missing"
    )


def test_execute_submission_rejects_adapter_domain_envelope_readiness_blockers(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Catalog title",
                "shape": {"qualifier": "present"},
            }
        },
    )

    class AdapterBlockerExportAdapter:
        def domain_envelope_readiness_blockers(self, *, candidate):
            assert candidate["payload"]["artifact"]["title"] == "Catalog title"
            assert "normalized_payload" not in candidate
            return (
                CurationSubmissionReadinessBlocker(
                    envelope_id=candidate["envelope_id"],
                    object_id=candidate["object_id"],
                    field_path="artifact.shape",
                    severity="blocker",
                    status="open",
                    code="museum.catalog.shape_required",
                    message="Artifact shape cannot be submitted yet.",
                    projection_ref=candidate["projection_ref"],
                ),
            )

    fake_registry = SimpleNamespace(
        get=lambda adapter_key: (
            AdapterBlockerExportAdapter()
            if adapter_key == REFERENCE_ADAPTER_KEY
            else None
        )
    )
    monkeypatch.setattr(
        submission_module,
        "_export_adapter_registry",
        lambda: fake_registry,
    )

    with pytest.raises(HTTPException) as exc:
        module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ),
            actor_claims={"sub": "user-1"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == (
        "Domain-envelope readiness blockers prevent direct submission"
    )
    assert exc.value.detail["blockers"][0]["envelope_id"] == seeded["envelope_id"]
    assert exc.value.detail["blockers"][0]["object_id"] == "artifact-1"
    assert exc.value.detail["blockers"][0]["field_path"] == "artifact.shape"
    assert exc.value.detail["blockers"][0]["code"] == "museum.catalog.shape_required"


def test_execute_submission_records_domain_envelope_submission_history(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
    )

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )

    history_rows = db_session.scalars(
        select(DomainEnvelopeHistory).where(
            DomainEnvelopeHistory.envelope_id == seeded["envelope_id"]
        )
    ).all()

    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    assert len(history_rows) == 1
    history = history_rows[0]
    assert history.event_type == HistoryEventKind.SUBMITTED
    assert history.object_id == "artifact-1"
    assert history.event_json["details"]["submission_id"] == (
        response.submission.submission_id
    )
    assert history.event_json["details"]["status"] == "accepted"
    assert history.event_json["details"]["target_key"] == DEFAULT_JSON_BUNDLE_TARGET_KEY


def test_submission_export_allows_missing_required_field_with_curator_override_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1"}},
        allow_title_override=True,
        object_metadata={
            "curator_overrides": [
                {
                    "field_path": "artifact.title",
                    "reason": "Artifact title is intentionally absent in the source.",
                }
            ]
        },
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []
    assert "Curator override accepted for blocking field artifact.title." in (
        readiness.warnings
    )


def test_submission_export_allows_binding_policy_curator_override(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1"}},
        title_binding_allows_opt_out=True,
        object_metadata={
            "curator_overrides": [
                {
                    "field_path": "artifact.title",
                    "reason": "External catalog title is intentionally unavailable.",
                }
            ]
        },
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []
    assert "Curator override accepted for blocking field artifact.title." in (
        readiness.warnings
    )


def test_submission_export_allows_binding_policy_curator_override_without_reason(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1"}},
        title_binding_allows_opt_out=True,
        object_metadata={
            "curator_overrides": [
                {
                    "field_path": "artifact.title",
                }
            ]
        },
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []
    assert "Curator override accepted for blocking field artifact.title." in (
        readiness.warnings
    )


def test_submission_export_blocks_open_blocking_validation_findings(
    db_session,
    tmp_path,
    monkeypatch,
):
    blocking_finding = ValidationFinding(
        severity=ValidationFindingSeverity.BLOCKER,
        message="Title requires external catalog verification.",
        code="museum.catalog.title_unverified",
        field_ref=FieldRef(
            object_ref=ObjectRef(
                object_id="artifact-1",
                object_type="MuseumArtifact",
            ),
            field_path="artifact.title",
        ),
        details={
            "provider_refs": {
                "catalog_schema": {"class": "Artifact", "field": "title"}
            },
            "validation_metadata": {
                "validator_binding_id": "museum.title_catalog_check",
                "binding_state": "active",
                "required": True,
                "blocking": True,
            },
        },
    )
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            },
        },
        validation_findings=[blocking_finding],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    blocker = response.submission.readiness[0].blockers[0]
    assert blocker.envelope_id == seeded["envelope_id"]
    assert blocker.object_id == "artifact-1"
    assert blocker.field_path == "artifact.title"
    assert blocker.severity == "blocker"
    assert blocker.status == "open"
    assert blocker.code == "museum.catalog.title_unverified"
    assert blocker.provider_refs == {
        "catalog_schema": {"class": "Artifact", "field": "title"}
    }
    assert "curator_override" not in blocker.details

    with pytest.raises(HTTPException) as exc:
        module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ),
            actor_claims={"sub": SESSION_OWNER},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail["message"] == (
        "Domain-envelope readiness blockers prevent direct submission"
    )
    assert exc.value.detail["blockers"][0]["code"] == "museum.catalog.title_unverified"


def test_submission_export_blocks_envelope_scoped_finding_with_null_targets(
    db_session,
    tmp_path,
    monkeypatch,
):
    blocking_finding = ValidationFinding(
        finding_id="finding-envelope-provider",
        severity=ValidationFindingSeverity.BLOCKER,
        message="Required envelope validation could not be completed.",
        code="museum.catalog.provider_unavailable",
        details={
            "validation_metadata": {
                "validator_binding_id": "museum.required_provider",
                "binding_state": "active",
                "required": True,
                "blocking": True,
            },
        },
    )
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            },
        },
        validation_findings=[blocking_finding],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is False
    assert len(readiness.blockers) == 1
    blocker = readiness.blockers[0]
    assert blocker.envelope_id == seeded["envelope_id"]
    assert blocker.object_id is None
    assert blocker.field_path is None
    assert blocker.code == "museum.catalog.provider_unavailable"
    assert blocker.projection_ref == {
        "envelope_id": seeded["envelope_id"],
        "envelope_revision": int(seeded["envelope_revision"]),
    }


def test_envelope_readiness_emits_one_blocker_and_keeps_each_object_blocked():
    blocker = CurationSubmissionReadinessBlocker(
        envelope_id="museum-envelope-1",
        object_id=None,
        field_path=None,
        severity="blocker",
        status="open",
        code="museum.catalog.provider_unavailable",
        message="Required envelope validation could not be completed.",
        details={"finding_index": 0},
    )
    second_finding_blocker = blocker.model_copy(
        update={
            "message": "A second required envelope check could not be completed.",
            "details": {"finding_index": 1},
        }
    )
    unrelated_blocker = blocker.model_copy(
        update={
            "envelope_id": "museum-envelope-2",
            "details": {"finding_index": 0},
        }
    )

    readiness = submission_module._dedupe_envelope_scoped_readiness(
        [
            CurationCandidateSubmissionReadiness(
                candidate_id="candidate-1",
                ready=False,
                blockers=[blocker, second_finding_blocker],
            ),
            CurationCandidateSubmissionReadiness(
                candidate_id="candidate-2",
                ready=False,
                blockers=[blocker, second_finding_blocker],
            ),
            CurationCandidateSubmissionReadiness(
                candidate_id="candidate-3",
                ready=False,
                blockers=[unrelated_blocker],
            ),
        ]
    )

    assert readiness[0].blockers == [blocker, second_finding_blocker]
    assert readiness[1].blockers == []
    assert readiness[2].blockers == [unrelated_blocker]
    assert readiness[0].ready is False
    assert readiness[1].ready is False
    assert readiness[1].blocking_reasons == [
        "Envelope-level validation blocks objects from museum-envelope-1."
    ]
    assert submission_module._readiness_blocker_payloads(readiness) == [
        blocker.model_dump(mode="json"),
        second_finding_blocker.model_dump(mode="json"),
        unrelated_blocker.model_dump(mode="json"),
    ]


def test_submission_export_keeps_envelope_non_blocking_findings_visible_without_blocking(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                message="Envelope still needs reviewer completeness confirmation.",
                code="museum.catalog.envelope_review_required",
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": True,
                        "blocking": False,
                    }
                },
            )
        ],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []
    assert response.submission.payload is not None
    assert response.submission.payload.payload_json is not None
    envelope_snapshot = next(
        item
        for item in response.submission.payload.payload_json["domain_envelopes"]
        if item["envelope_id"] == seeded["envelope_id"]
    )
    assert envelope_snapshot["validation_findings"][0]["code"] == (
        "museum.catalog.envelope_review_required"
    )
    assert envelope_snapshot["validation_findings"][0]["object_ref"] is None
    assert envelope_snapshot["validation_findings"][0]["field_ref"] is None


def test_submission_export_ignores_under_development_validation_metadata(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                message="Future title validator is not active yet.",
                code="museum.catalog.future_title_check",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.future_title_check",
                        "binding_state": "under_development",
                        "required": True,
                        "blocking": True,
                    }
                },
            )
        ],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []


def test_submission_export_rejects_blocking_finding_metadata_without_required(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                message="Title policy is malformed.",
                code="museum.catalog.malformed_title_policy",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": False,
                        "blocking": True,
                    }
                },
            )
        ],
    )

    with pytest.raises(HTTPException) as exc_info:
        module.submission_preview(
            db_session,
            seeded["session_id"],
            CurationSubmissionPreviewRequest(
                session_id=seeded["session_id"],
                mode=SubmissionMode.EXPORT,
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ),
        )

    assert exc_info.value.status_code == 500
    assert "blocking: true unless required: true" in exc_info.value.detail


def test_submission_export_blocks_waived_finding_with_only_field_override_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        allow_title_override=True,
        object_metadata={
            "curator_overrides": [
                {
                    "field_path": "artifact.title",
                    "reason": "Curator verified the source exception.",
                }
            ]
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.WAIVED,
                message="Title requires external catalog verification.",
                code="museum.catalog.title_unverified",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": True,
                        "blocking": True,
                    }
                },
            )
        ],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is False
    assert readiness.blockers[0].code == "museum.catalog.title_unverified"
    assert readiness.blockers[0].status == "waived"


def test_submission_export_blocks_waived_finding_with_noncanonical_override_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.WAIVED,
                message="Title requires external catalog verification.",
                code="museum.catalog.title_unverified",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": True,
                        "blocking": True,
                        "allow_opt_out": True,
                        "field_policy": {
                            "curator_override": {"allowed": True},
                        },
                    }
                },
            )
        ],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is False
    assert readiness.blockers[0].code == "museum.catalog.title_unverified"
    assert readiness.blockers[0].status == "waived"
    assert "curator_override" not in readiness.blockers[0].details


def test_submission_export_allows_waived_finding_with_curator_override_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.WAIVED,
                message="Title requires external catalog verification.",
                code="museum.catalog.title_unverified",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": True,
                        "blocking": True,
                        "curator_override": {"allowed": True},
                    }
                },
            )
        ],
    )

    response = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )

    readiness = response.submission.readiness[0]
    assert readiness.ready is True
    assert readiness.blockers == []


def test_waive_validation_finding_records_audit_action(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        additional_objects=[
            CuratableObjectEnvelope(
                object_type="MuseumArtifact",
                object_id="artifact-2",
                payload={
                    "artifact": {
                        "accession_id": "A-2",
                        "title": "Silver astrolabe",
                    }
                },
            )
        ],
        validation_findings=[
            ValidationFinding(
                finding_id="finding-envelope",
                severity=ValidationFindingSeverity.BLOCKER,
                message="Envelope requires external catalog verification.",
                code="museum.catalog.envelope_unverified",
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "validator_agent": {
                            "package_id": "museum.catalog",
                            "agent_id": "title_catalog_validator",
                        },
                        "curator_override": {"allowed": True},
                    },
                    "validation_request": {
                        "request_id": "validation-run-1",
                        "validator_binding_id": "museum.title_catalog_check",
                        "selected_inputs": {"title": "Bronze astrolabe"},
                    },
                },
            ),
            ValidationFinding(
                finding_id="finding-other",
                severity=ValidationFindingSeverity.BLOCKER,
                message="Accession requires review.",
                code="museum.catalog.accession_unverified",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.accession_id",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.accession_check",
                        "curator_override": {"allowed": True},
                    }
                },
            ),
        ],
    )
    primary_candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    assert primary_candidate is not None
    second_candidate = CurationCandidate(
        id=uuid4(),
        session_id=primary_candidate.session_id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.ACCEPTED,
        order=1,
        adapter_key=REFERENCE_ADAPTER_KEY,
        profile_key="primary",
        display_label="Artifact two",
        envelope_id=seeded["envelope_id"],
        object_id="artifact-2",
        envelope_revision=1,
        candidate_metadata={"semantic_source": "domain_envelope.extracted_objects"},
        normalized_payload={},
        created_at=_now(),
        updated_at=_now(),
    )
    db_session.add(second_candidate)
    db_session.flush()
    db_session.add(
        DraftModel(
            id=uuid4(),
            candidate_id=second_candidate.id,
            adapter_key=REFERENCE_ADAPTER_KEY,
            version=1,
            fields=[],
            created_at=_now(),
            updated_at=_now(),
            draft_metadata={},
        )
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.total_candidates = 2
    session_row.accepted_candidates = 2
    db_session.commit()

    response = module.waive_validation_finding(
        db_session,
        seeded["session_id"],
        CurationValidationFindingWaiveRequest(
            session_id=seeded["session_id"],
            envelope_id=seeded["envelope_id"],
            expected_revision=1,
            finding_id="finding-envelope",
        ),
        {"sub": SESSION_OWNER, "email": "curator@example.org"},
    )

    envelope_row = db_session.get(DomainEnvelopeModel, seeded["envelope_id"])
    stored_envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    stored_action = db_session.scalars(
        select(SessionActionLogModel).where(
            SessionActionLogModel.action_type
            == CurationActionType.CURATOR_VALIDATION_OVERRIDE
        )
    ).one()
    review_action = stored_action.action_metadata["curator_validation_override"]

    assert response.previous_revision == 1
    assert response.envelope_revision == 2
    assert response.previous_status == "open"
    assert response.new_status == "waived"
    assert stored_envelope.extracted_objects[0].payload == {
        "artifact": {
            "accession_id": "A-1",
            "title": "Bronze astrolabe",
        }
    }
    assert [finding.status for finding in stored_envelope.validation_findings] == [
        ValidationFindingStatus.WAIVED,
        ValidationFindingStatus.OPEN,
    ]
    assert primary_candidate.envelope_revision == 2
    assert second_candidate.envelope_revision == 2
    assert review_action["action"] == "waive_validation_finding"
    assert review_action["finding_id"] == "finding-envelope"
    assert review_action["validator_binding_id"] == "museum.title_catalog_check"
    assert review_action["validator_run_id"] == "validation-run-1"
    assert review_action["envelope_revision"] == 1
    assert review_action["checkpoint_envelope_revision"] == 2
    assert set(review_action["projection_candidate_ids"]) == {
        str(primary_candidate.id),
        str(second_candidate.id),
    }
    assert review_action["target"] == {
        "object_id": None,
        "object_type": None,
        "field_path": None,
    }
    assert review_action["actor"] == {
        "actor_type": "human",
        "actor_id": SESSION_OWNER,
    }
    assert review_action["comment"] is None
    assert review_action["input_fingerprint"].startswith("sha256:")
    assert stored_action.reason is None
    history_seed = {
        "envelope_id": seeded["envelope_id"],
        "envelope_revision": 1,
        "finding_id": "finding-envelope",
        "event_type": "curator_validation_override",
        "new_status": "waived",
    }
    history_digest = sha256(
        json.dumps(history_seed, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    assert stored_envelope.history[-1].event_id == (
        f"curator-validation-override:{history_digest}"
    )




def test_waive_validation_finding_accepts_projected_id_for_idless_finding(
    db_session,
    tmp_path,
    monkeypatch,
):
    # This test supplies a synthetic publication and has no durable ledger.
    monkeypatch.setattr("src.lib.curation_workspace.record_retirement_service.listing", lambda *args: [])
    monkeypatch.setattr("src.lib.curation_workspace.record_retirement_service.retirable_listing", lambda *args: [])
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Bronze astrolabe"}},
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.BLOCKER,
                message="Envelope requires external catalog verification.",
                code="museum.catalog.envelope_unverified",
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "binding_state": "active",
                        "required": True,
                        "blocking": True,
                        "curator_override": {"allowed": True},
                    }
                },
            )
        ],
    )
    from src.lib.domain_packs.materialization import DomainPackMetadataReviewRowMaterializer
    materializer = DomainPackMetadataReviewRowMaterializer(_loaded_museum_pack(tmp_path).metadata)
    monkeypatch.setattr("src.lib.domain_packs.materialization._registered_materializer_for", lambda _: materializer)
    workspace = module.get_session_workspace(db_session, seeded["session_id"], owner_sub=SESSION_OWNER).workspace
    envelope_summary = next(
        summary
        for summary in workspace.validation_summary_projections
        if summary.object_id is None
    )
    projected_finding_id = envelope_summary.findings[0].finding_id

    response = module.waive_validation_finding(
        db_session,
        seeded["session_id"],
        CurationValidationFindingWaiveRequest(
            session_id=seeded["session_id"],
            envelope_id=seeded["envelope_id"],
            expected_revision=1,
            finding_id=projected_finding_id,
        ),
        {"sub": SESSION_OWNER},
    )

    envelope_row = db_session.get(DomainEnvelopeModel, seeded["envelope_id"])
    stored_envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    assert response.finding_id == projected_finding_id
    assert response.new_status == ValidationFindingStatus.WAIVED.value
    assert stored_envelope.validation_findings[0].status is ValidationFindingStatus.WAIVED


def test_waive_validation_finding_rejects_top_level_override_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Bronze astrolabe"}},
        validation_findings=[
            ValidationFinding(
                finding_id="finding-envelope",
                severity=ValidationFindingSeverity.BLOCKER,
                message="Envelope requires external catalog verification.",
                code="museum.catalog.envelope_unverified",
                details={
                    "curator_override": {"allowed": True},
                    "validation_metadata": {
                        "binding_state": "active",
                        "required": True,
                        "blocking": True,
                    },
                },
            )
        ],
    )

    preview = module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.EXPORT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
    )
    assert "curator_override" not in preview.submission.readiness[0].blockers[0].details

    with pytest.raises(HTTPException) as exc:
        module.waive_validation_finding(
            db_session,
            seeded["session_id"],
            CurationValidationFindingWaiveRequest(
                session_id=seeded["session_id"],
                envelope_id=seeded["envelope_id"],
                expected_revision=1,
                finding_id="finding-envelope",
            ),
            {"sub": SESSION_OWNER},
        )

    assert exc.value.status_code == 403


def test_waive_validation_finding_rejects_alias_policy(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
        validation_findings=[
            ValidationFinding(
                finding_id="finding-title",
                severity=ValidationFindingSeverity.BLOCKER,
                message="Title requires external catalog verification.",
                code="museum.catalog.title_unverified",
                field_ref=FieldRef(
                    object_ref=ObjectRef(
                        object_id="artifact-1",
                        object_type="MuseumArtifact",
                    ),
                    field_path="artifact.title",
                ),
                details={
                    "validation_metadata": {
                        "validator_binding_id": "museum.title_catalog_check",
                        "allow_override": True,
                        "allow_curator_override": True,
                        "allow_opt_out": True,
                        "reason_required": True,
                    },
                    "opt_out_reason": "legacy alias",
                },
            )
        ],
    )

    with pytest.raises(HTTPException) as exc:
        module.waive_validation_finding(
            db_session,
            seeded["session_id"],
            CurationValidationFindingWaiveRequest(
                session_id=seeded["session_id"],
                envelope_id=seeded["envelope_id"],
                expected_revision=1,
                finding_id="finding-title",
            ),
            {"sub": SESSION_OWNER},
        )

    envelope_row = db_session.get(DomainEnvelopeModel, seeded["envelope_id"])
    stored_envelope = DomainEnvelope.model_validate(envelope_row.envelope_json)
    assert exc.value.status_code == 403
    assert stored_envelope.validation_findings[0].status is ValidationFindingStatus.OPEN


def test_validation_rerun_keeps_waiver_only_for_identical_finding_identity():
    object_ref = ObjectRef(object_id="artifact-1", object_type="MuseumArtifact")
    envelope = DomainEnvelope(
        envelope_id="museum-envelope-1",
        domain_pack_id="museum.catalog",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="MuseumArtifact",
                object_id="artifact-1",
                payload={"artifact": {"title": "Bronze astrolabe"}},
            )
        ],
    )
    original_finding = ValidationFinding(
        finding_id="museum-title-finding",
        severity=ValidationFindingSeverity.BLOCKER,
        message="Title requires external catalog verification.",
        code="museum.catalog.title_unverified",
        field_ref=FieldRef(object_ref=object_ref, field_path="artifact.title"),
        details={
            "validation_request": {
                "request_id": "validation-run-1",
                "selected_inputs": {"title": "Bronze astrolabe"},
            },
            "validation_metadata": {
                "validator_binding_id": "museum.title_catalog_check",
                "curator_override": {"allowed": True},
            },
        },
    )
    envelope, appended = append_validation_findings_to_envelope(
        envelope,
        [original_finding],
    )
    waived_finding = appended[0].model_copy(
        update={"status": ValidationFindingStatus.WAIVED}
    )
    envelope = envelope.model_copy(update={"validation_findings": [waived_finding]})

    same_input_envelope, same_input_appended = append_validation_findings_to_envelope(
        envelope,
        [
            original_finding.model_copy(
                update={
                    "details": {
                        **original_finding.details,
                        "validation_request": {
                            "request_id": "validation-run-2",
                            "selected_inputs": {"title": "Bronze astrolabe"},
                        },
                    }
                }
            )
        ],
    )
    changed_input_envelope, changed_input_appended = append_validation_findings_to_envelope(
        same_input_envelope,
        [
            original_finding.model_copy(
                update={
                    "details": {
                        **original_finding.details,
                        "validation_request": {
                            "request_id": "validation-run-3",
                            "selected_inputs": {"title": "Silver astrolabe"},
                        },
                    }
                }
            )
        ],
    )

    assert same_input_appended == ()
    assert same_input_envelope.validation_findings == [waived_finding]
    assert len(changed_input_appended) == 1
    assert len(changed_input_envelope.validation_findings) == 2
    assert changed_input_envelope.validation_findings[0].status is ValidationFindingStatus.WAIVED
    assert changed_input_envelope.validation_findings[1].status is ValidationFindingStatus.OPEN
    assert changed_input_envelope.validation_findings[1].finding_id != "museum-title-finding"


def test_submission_preview_rejects_unknown_candidate_ids(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )

    with pytest.raises(HTTPException) as exc:
        module.submission_preview(
            db_session,
            seeded["session_id"],
            CurationSubmissionPreviewRequest(
                session_id=seeded["session_id"],
                mode=SubmissionMode.PREVIEW,
                target_key="review_export_bundle",
                candidate_ids=[str(uuid4())],
            ),
        )

    assert exc.value.status_code == 400
    assert "Unknown candidate(s) for session" in exc.value.detail


def test_submission_adapter_registry_is_built_lazily_and_cached(monkeypatch):
    submission_module._submission_adapter_registry.cache_clear()

    build_calls = []

    adapter = NoOpSubmissionAdapter(target_key="reference_target")

    def _build_registry():
        build_calls.append("built")
        return SubmissionAdapterRegistry((adapter,))

    monkeypatch.setattr(submission_module, "build_default_submission_adapter_registry", _build_registry)

    try:
        first = submission_module._resolve_submission_transport_adapter("reference_target")
        second = submission_module._resolve_submission_transport_adapter("reference_target")
    finally:
        submission_module._submission_adapter_registry.cache_clear()

    assert first is second is adapter
    assert build_calls == ["built"]


def test_resolve_submission_transport_adapter_sanitizes_missing_target(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=submission_module.logger.name)
    submission_module._submission_adapter_registry.cache_clear()

    class StubRegistry:
        def require(self, target_key):
            raise KeyError(f"Submission target '{target_key}' is missing")

    monkeypatch.setattr(
        submission_module,
        "build_default_submission_adapter_registry",
        lambda: StubRegistry(),
    )

    try:
        with pytest.raises(HTTPException) as exc:
            submission_module._resolve_submission_transport_adapter("missing_target")
    finally:
        submission_module._submission_adapter_registry.cache_clear()

    assert exc.value.status_code == 400
    assert exc.value.detail == "Submission target is not configured"
    assert "missing_target" not in str(exc.value.detail)
    assert "missing_target" in caplog.text


def test_build_submission_execute_payload_sanitizes_adapter_errors(caplog, monkeypatch):
    caplog.set_level(logging.WARNING, logger=submission_module.logger.name)

    class StubExportAdapter:
        def build_submission_payload(self, *, mode, target_key, payload_context):
            raise ValueError("Payload builder exploded while preparing submission output.")

    db = SimpleNamespace(get=lambda *_args, **_kwargs: None)
    session_row = SimpleNamespace(
        id=uuid4(),
        document_id="document-1",
        adapter_key=REFERENCE_ADAPTER_KEY,
    )

    monkeypatch.setattr(submission_module, "_resolve_export_adapter", lambda _adapter_key: StubExportAdapter())

    with pytest.raises(HTTPException) as exc:
        submission_module._build_submission_execute_payload(
            db=db,
            session_row=session_row,
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key="target-1",
            ready_candidates=[],
            session_validation=None,
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Submission payload could not be built"
    assert "payload builder exploded" not in str(exc.value.detail).lower()
    assert "payload builder exploded" in caplog.text.lower()


def test_execute_submission_stages_submission_updates_session_and_logs_action(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.commit()
    captured_context: dict[str, object] = {}
    validate = submission_module.validate_session

    def _validate_with_actor_context(db, session_id, request, **kwargs):
        captured_context.update(kwargs)
        return validate(db, session_id, request, **kwargs)

    monkeypatch.setattr(
        submission_module,
        "validate_session",
        _validate_with_actor_context,
    )

    commit_spy = Mock(wraps=db_session.commit)
    monkeypatch.setattr(db_session, "commit", commit_spy)

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={
            "sub": "user-1",
            "email": "user-1@example.org",
            "cognito:groups": ["rgd-curators"],
        },
    )

    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    assert response.submission.target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY
    assert response.submission.external_reference == f"noop:{DEFAULT_JSON_BUNDLE_TARGET_KEY}:1"
    assert response.submission.payload is not None
    assert response.submission.payload.mode == SubmissionMode.DIRECT_SUBMIT
    assert response.submission.payload.target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY
    assert response.submission.payload.candidate_ids == [seeded["first_candidate_id"]]
    assert response.submission.payload.payload_json is not None
    assert response.submission.payload.payload_json["candidate_count"] == 1
    assert response.submission.payload.payload_text is not None
    assert response.submission.payload.content_type == "application/json"
    assert response.submission.payload.filename is not None
    assert response.session.status == CurationSessionStatus.SUBMITTED
    assert response.session.submitted_at is not None
    assert response.session.latest_submission is not None
    assert response.session.latest_submission.status == CurationSubmissionStatus.ACCEPTED
    assert response.action_log_entry.action_type == CurationActionType.SUBMISSION_EXECUTED
    assert response.action_log_entry.new_session_status == CurationSessionStatus.SUBMITTED
    assert response.action_log_entry.metadata["submitted_candidate_count"] == 1
    assert captured_context == {
        "user_id": "user-1",
        "active_groups": ["RGD"],
    }
    assert commit_spy.call_count == 2

    persisted_submission = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    assert persisted_submission.status == CurationSubmissionStatus.ACCEPTED
    assert [event["state"] for event in persisted_submission.attempt_state_history] == [
        "pending",
        "sending",
        "succeeded",
    ]
    assert persisted_submission.external_reference == f"noop:{DEFAULT_JSON_BUNDLE_TARGET_KEY}:1"
    assert persisted_submission.payload is not None
    assert persisted_submission.payload["candidate_ids"] == [seeded["first_candidate_id"]]
    assert persisted_submission.payload["payload_json"]["candidate_count"] == 1
    assert persisted_submission.payload["payload_text"] is not None
    assert persisted_submission.payload["content_type"] == "application/json"
    assert persisted_submission.payload["filename"] is not None

    reloaded_submission = module._submission_record(persisted_submission)
    assert reloaded_submission.payload is not None
    assert reloaded_submission.payload.candidate_ids == [seeded["first_candidate_id"]]
    assert reloaded_submission.payload.payload_json is not None
    assert reloaded_submission.payload.payload_json["candidate_count"] == 1
    assert reloaded_submission.payload.payload_text is not None
    assert reloaded_submission.payload.content_type == "application/json"
    assert reloaded_submission.payload.filename == persisted_submission.payload["filename"]

    refreshed_session = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert refreshed_session is not None
    assert refreshed_session.status == CurationSessionStatus.SUBMITTED
    assert refreshed_session.submitted_at is not None

    session_detail = module.get_session_detail(db_session, seeded["session_id"], owner_sub=SESSION_OWNER)
    assert session_detail.latest_submission is not None
    assert session_detail.latest_submission.payload is not None
    assert session_detail.latest_submission.payload.candidate_ids == [seeded["first_candidate_id"]]
    assert session_detail.latest_submission.payload.payload_text is not None
    assert session_detail.latest_submission.payload.content_type == "application/json"
    assert session_detail.latest_submission.payload.filename is not None


def test_submission_retry_reconciles_after_local_finalization_rollback_without_resend(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()

    class ReconciliableAdapter(SubmissionTransportAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="reconciliable",
                supported_target_keys=(DEFAULT_JSON_BUNDLE_TARGET_KEY,),
            )
            self.submit_calls = 0
            self.reconcile_calls = 0

        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            self.submit_calls += 1
            persisted = db_session.scalar(
                select(SubmissionModel).where(
                    SubmissionModel.idempotency_key == idempotency_key
                )
            )
            assert persisted is not None
            assert persisted.attempt_state == "sending"
            return {"status": "accepted", "external_reference": "target:accepted"}

        def _reconcile(self, *, payload, idempotency_key, auth_context=None):
            self.reconcile_calls += 1
            return {"status": "accepted", "external_reference": "target:accepted"}

    adapter = ReconciliableAdapter()
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    idempotency_key = str(uuid4())
    request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=idempotency_key,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )

    first_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )
    db_session.rollback()  # Inject failure of the caller-owned finalization commit.

    durable_attempt = db_session.scalar(
        select(SubmissionModel).where(SubmissionModel.idempotency_key == idempotency_key)
    )
    assert durable_attempt is not None
    assert durable_attempt.attempt_state == "sending"

    retried_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )

    assert retried_response.submission.submission_id == first_response.submission.submission_id
    assert retried_response.submission.attempt_state == "succeeded"
    assert adapter.submit_calls == 1
    assert adapter.reconcile_calls == 1


def test_submission_intent_fingerprint_uses_authored_content_not_derived_state(
    db_session,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert session_row is not None
    assert candidate is not None
    assert candidate.draft is not None

    fields = [dict(field) for field in candidate.draft.fields]
    fields[0]["value"] = {"created_at": "1980-01-01"}
    candidate.draft.fields = fields
    db_session.add(candidate.draft)
    db_session.commit()

    def fingerprint() -> str:
        return submission_module._submission_intent_fingerprint(
            db=db_session,
            session_row=session_row,
            adapter_key=REFERENCE_ADAPTER_KEY,
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ready_candidates=[candidate],
            domain_context=None,
        )

    initial = fingerprint()
    later = _now() + timedelta(minutes=5)
    candidate.updated_at = later
    candidate.last_reviewed_at = later
    candidate.draft.updated_at = later
    candidate.draft.last_saved_at = later
    refreshed_fields = [dict(field) for field in candidate.draft.fields]
    refreshed_fields[0]["stale_validation"] = False
    refreshed_fields[0]["validation_result"] = {
        "status": "validated",
        "resolver": "fixture",
        "candidate_matches": [],
        "warnings": [],
    }
    candidate.draft.fields = refreshed_fields
    assert fingerprint() == initial

    changed_fields = [dict(field) for field in candidate.draft.fields]
    changed_fields[0]["value"] = {"created_at": "1981-01-01"}
    candidate.draft.fields = changed_fields
    assert fingerprint() != initial


class _CountingAdapter(SubmissionTransportAdapter):
    def __init__(self) -> None:
        super().__init__(
            transport_key="counting",
            supported_target_keys=(DEFAULT_JSON_BUNDLE_TARGET_KEY,),
        )
        self.submit_calls = 0

    def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
        self.submit_calls += 1
        return {"status": "accepted"}

    def _reconcile(self, *, payload, idempotency_key, auth_context=None):
        raise AssertionError("A terminal accepted submission is not reconciled")


def test_reused_submission_key_replays_unchanged_non_envelope_intent(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()

    adapter = _CountingAdapter()
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=str(uuid4()),
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )

    first_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )
    db_session.commit()
    second_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )

    assert second_response.submission.submission_id == first_response.submission.submission_id
    assert adapter.submit_calls == 1


def test_reused_submission_key_replays_unchanged_domain_envelope_intent(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
    )

    adapter = _CountingAdapter()
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=str(uuid4()),
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )

    first_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )
    db_session.commit()
    second_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )

    assert second_response.submission.submission_id == first_response.submission.submission_id
    assert adapter.submit_calls == 1


def test_reused_submission_key_rejects_changed_domain_envelope_revision(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={
            "artifact": {
                "accession_id": "A-1",
                "title": "Bronze astrolabe",
            }
        },
    )

    adapter = _CountingAdapter()
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=str(uuid4()),
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )

    module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )
    db_session.commit()

    envelope_row = db_session.get(DomainEnvelopeModel, seeded["envelope_id"])
    assert envelope_row is not None
    envelope_row.revision = 2
    db_session.add(envelope_row)
    db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims={"sub": "user-1"},
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail == (
        "Idempotency key is already bound to a different submission intent"
    )
    assert adapter.submit_calls == 1


def test_unknown_submission_outcome_is_not_blindly_resent(db_session, monkeypatch):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()

    class UnknownOutcomeAdapter(SubmissionTransportAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="unknown_outcome",
                supported_target_keys=(DEFAULT_JSON_BUNDLE_TARGET_KEY,),
            )
            self.submit_calls = 0
            self.reconcile_calls = 0

        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            self.submit_calls += 1
            raise TimeoutError("outcome unavailable")

        def _reconcile(self, *, payload, idempotency_key, auth_context=None):
            self.reconcile_calls += 1
            return None

    adapter = UnknownOutcomeAdapter()
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=str(uuid4()),
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )

    first_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )
    db_session.commit()
    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert candidate is not None
    assert candidate.draft is not None
    changed_fields = [dict(field) for field in candidate.draft.fields]
    changed_fields[0]["value"] = "changed-after-unknown-outcome"
    candidate.draft.fields = changed_fields
    candidate.draft.version += 1
    db_session.add(candidate.draft)
    db_session.commit()
    second_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims={"sub": "user-1"},
    )

    assert first_response.submission.attempt_state == "unknown"
    assert second_response.submission.submission_id == first_response.submission.submission_id
    assert second_response.submission.attempt_state == "unknown"
    assert adapter.submit_calls == 1
    assert adapter.reconcile_calls == 1


def test_confirmed_failure_retry_reuses_attempt_and_idempotency_key(db_session, monkeypatch):
    reporter = Mock()
    monkeypatch.setattr(submission_module, "report_runtime_exception", reporter)
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()

    class FailThenAcceptAdapter(SubmissionTransportAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="fail_then_accept",
                supported_target_keys=(DEFAULT_JSON_BUNDLE_TARGET_KEY,),
            )
            self.keys = []
            self.field_values = []

        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            self.keys.append(idempotency_key)
            payload_json = payload.payload_json
            assert isinstance(payload_json, dict)
            self.field_values.append(
                payload_json["candidates"][0]["draft"]["fields"][0]["value"]
            )
            if len(self.keys) == 1:
                raise SubmissionTransportError("Confirmed rejection")
            return {"status": "accepted"}

        def _reconcile(self, *, payload, idempotency_key, auth_context=None):
            raise AssertionError("Confirmed failures are safe to retry directly")

    adapter = FailThenAcceptAdapter()
    check_readiness = Mock(wraps=adapter.check_readiness)
    monkeypatch.setattr(adapter, "check_readiness", check_readiness)
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: adapter,
    )
    idempotency_key = str(uuid4())
    execute_response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=idempotency_key,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )
    db_session.commit()
    check_readiness.assert_called_once()
    assert check_readiness.call_args.kwargs["payload"] == execute_response.submission.payload
    check_readiness.reset_mock()

    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert candidate is not None
    assert candidate.draft is not None
    changed_fields = [dict(field) for field in candidate.draft.fields]
    changed_fields[0]["value"] = "newer-draft-value"
    candidate.draft.fields = changed_fields
    candidate.draft.version += 1
    db_session.add(candidate.draft)
    db_session.commit()

    retry_response = module.retry_submission(
        db_session,
        seeded["session_id"],
        execute_response.submission.submission_id,
        CurationSubmissionRetryRequest(
            submission_id=execute_response.submission.submission_id,
        ),
        actor_claims={"sub": "user-1"},
    )

    assert retry_response.submission.submission_id == execute_response.submission.submission_id
    assert retry_response.submission.attempt_state == "succeeded"
    check_readiness.assert_called_once()
    assert check_readiness.call_args.kwargs["payload"] == execute_response.submission.payload
    assert adapter.keys == [idempotency_key, idempotency_key]
    assert adapter.field_values == ["edited-value", "edited-value"]
    reporter.assert_not_called()


def test_submission_attempt_idempotency_key_is_database_unique(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    duplicate_key = str(uuid4())

    def _attempt() -> SubmissionModel:
        return SubmissionModel(
            id=uuid4(),
            session_id=UUID(seeded["session_id"]),
            adapter_key=REFERENCE_ADAPTER_KEY,
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            status=CurationSubmissionStatus.PENDING,
            idempotency_key=duplicate_key,
            attempt_state="pending",
            attempt_state_history=[],
            readiness=[],
            payload={"candidate_ids": [seeded["first_candidate_id"]]},
            validation_errors=[],
            warnings=[],
            submission_state={},
            target_result_history=[],
            requested_at=_now(),
        )

    db_session.add(_attempt())
    db_session.commit()
    db_session.add(_attempt())

    with pytest.raises(IntegrityError):
        db_session.flush()


def test_submission_attempt_cleanup_deletes_only_expired_terminal_rows(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    now = _now()

    def _attempt(*, state: str, retention_expires_at: datetime) -> SubmissionModel:
        return SubmissionModel(
            id=uuid4(),
            session_id=UUID(seeded["session_id"]),
            adapter_key=REFERENCE_ADAPTER_KEY,
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            status=(
                CurationSubmissionStatus.ACCEPTED
                if state == "succeeded"
                else CurationSubmissionStatus.PENDING
            ),
            idempotency_key=str(uuid4()),
            attempt_state=state,
            attempt_state_history=[],
            retention_expires_at=retention_expires_at,
            readiness=[],
            payload={"candidate_ids": [seeded["first_candidate_id"]]},
            validation_errors=[],
            warnings=[],
            submission_state={},
            target_result_history=[],
            requested_at=now,
        )

    db_session.add(_attempt(state="succeeded", retention_expires_at=now - timedelta(days=1)))
    unresolved = _attempt(state="unknown", retention_expires_at=now - timedelta(days=1))
    db_session.add(unresolved)
    db_session.commit()

    deleted_count = submission_module.purge_expired_submission_attempts(
        db_session,
        before=now,
    )

    assert deleted_count == 1
    assert db_session.get(SubmissionModel, unresolved.id) is not None


def test_execute_submission_preserves_payload_warnings_across_reload(db_session, monkeypatch):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.commit()

    payload_warning = "Payload warning"
    transport_warning = "Transport warning"

    monkeypatch.setattr(
        submission_module,
        "_build_submission_execute_payload",
        lambda **_kwargs: SubmissionPayloadContract(
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            adapter_key=REFERENCE_ADAPTER_KEY,
            candidate_ids=[seeded["first_candidate_id"]],
            payload_json={"candidate_count": 1},
            payload_text='{"candidate_count": 1}',
            content_type="application/json",
            filename="submission.json",
            warnings=[payload_warning],
        ),
    )
    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda _target_key: NoOpSubmissionAdapter(
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            warnings=[transport_warning],
        ),
    )

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1", "email": "user-1@example.org"},
    )

    assert response.submission.payload is not None
    assert response.submission.payload.warnings == [payload_warning]
    assert response.submission.warnings == [payload_warning, transport_warning]

    persisted_submission = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    assert persisted_submission.payload is not None
    assert persisted_submission.payload["warnings"] == [payload_warning]
    assert persisted_submission.warnings == [payload_warning, transport_warning]

    reloaded_submission = module._submission_record(persisted_submission)
    assert reloaded_submission.payload is not None
    assert reloaded_submission.payload.warnings == [payload_warning]
    assert reloaded_submission.warnings == [payload_warning, transport_warning]

    session_detail = module.get_session_detail(db_session, seeded["session_id"], owner_sub=SESSION_OWNER)
    assert session_detail.latest_submission is not None
    assert session_detail.latest_submission.payload is not None
    assert session_detail.latest_submission.payload.warnings == [payload_warning]
    assert session_detail.latest_submission.warnings == [payload_warning, transport_warning]


def test_submission_record_rejects_malformed_persisted_target_history():
    now = _now()
    record = SubmissionModel(
        id=uuid4(),
        session_id=uuid4(),
        adapter_key=REFERENCE_ADAPTER_KEY,
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        status=CurationSubmissionStatus.ACCEPTED,
        readiness=[],
        payload=None,
        validation_errors=[],
        warnings=[],
        submission_state={},
        target_result_history=[1],
        requested_at=now,
        completed_at=now,
    )

    with pytest.raises(TypeError):
        serializer_module._submission_record(record)


def test_execute_submission_records_target_submission_state_and_history(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.commit()

    class StatefulSubmissionAdapter(SubmissionTransportAdapter):
        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            assert idempotency_key
            assert payload.mode == SubmissionMode.DIRECT_SUBMIT
            return {
                "status": CurationSubmissionStatus.ACCEPTED,
                "external_reference": "target:submission-1",
                "response_message": "Accepted by target.",
                "submission_state": {
                    "target_status": "accepted",
                    "target_reference": "target:submission-1",
                },
                "target_result_history": [
                    {
                        "status": "accepted",
                        "external_reference": "target:submission-1",
                    }
                ],
            }

    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda target_key: StatefulSubmissionAdapter(
            transport_key="stateful_submission", supported_target_keys=(target_key,),
        ),
    )

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )

    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    assert response.submission.submission_state == {
        "target_status": "accepted",
        "target_reference": "target:submission-1",
    }
    assert response.submission.target_result_history == [
        {
            "status": "accepted",
            "external_reference": "target:submission-1",
        }
    ]
    assert response.action_log_entry.metadata["submission_state"] == {
        "target_status": "accepted",
        "target_reference": "target:submission-1",
    }
    assert response.action_log_entry.metadata["target_result_history_count"] == 1

    persisted_submission = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    assert persisted_submission.submission_state == response.submission.submission_state
    assert persisted_submission.target_result_history == (
        response.submission.target_result_history
    )


def test_execute_submission_persists_validation_errors_without_marking_session_submitted(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.commit()

    class StubSubmissionAdapter(SubmissionTransportAdapter):
        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            assert idempotency_key
            assert payload.mode == SubmissionMode.DIRECT_SUBMIT
            return {
                "status": CurationSubmissionStatus.VALIDATION_ERRORS,
                "response_message": "Downstream validation rejected the payload.",
                "validation_errors": ["Field A is empty."],
            }

    monkeypatch.setattr(
        submission_module,
        "_resolve_submission_transport_adapter",
        lambda target_key: StubSubmissionAdapter(
            transport_key="stub_submission", supported_target_keys=(target_key,),
        ),
    )

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )

    assert response.submission.status == CurationSubmissionStatus.VALIDATION_ERRORS
    assert response.submission.validation_errors == ["Field A is empty."]
    assert response.session.status == CurationSessionStatus.NEW
    assert response.session.submitted_at is None
    assert response.action_log_entry.new_session_status is None

    persisted_submission = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    assert persisted_submission.status == CurationSubmissionStatus.VALIDATION_ERRORS
    assert persisted_submission.validation_errors == ["Field A is empty."]


@pytest.fixture
def submission_sentry_events(monkeypatch):
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.transport import Transport
    from src.lib.observability.sentry import before_send

    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "false")
    with sentry_sdk.Client(
        dsn="https://public@example.invalid/1",
        transport=MemoryTransport,
        default_integrations=False,
        integrations=[LoggingIntegration(event_level=logging.WARNING)],
        before_send=before_send,
        include_local_variables=False,
    ) as client, sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        scope.add_event_processor(lambda event, hint: {**event, "request": {"url": "/private-session"}})
        yield events


@pytest.mark.parametrize("reporter_fails", [False, True])
def test_execute_submission_records_untyped_transport_errors_as_unknown(
    db_session, monkeypatch, caplog, submission_sentry_events, reporter_fails,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_id = seeded["session_id"]
    session_row = db_session.get(ReviewSessionModel, UUID(session_id))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()

    sensitive = "fake-private-downstream-token"
    reporter_secret = "fake-private-reporter-detail"
    adapter = NoOpSubmissionAdapter()
    adapter.transport_key = "private-transport"
    submit = Mock(side_effect=RuntimeError(sensitive))
    reconcile = Mock(side_effect=RuntimeError(sensitive))
    monkeypatch.setattr(adapter, "_submit", submit)
    monkeypatch.setattr(adapter, "_reconcile", reconcile)
    monkeypatch.setattr(submission_module, "_resolve_submission_transport_adapter", lambda _: adapter)
    reporter = Mock(wraps=submission_module.report_runtime_exception)
    if reporter_fails:
        reporter.side_effect = RuntimeError(reporter_secret)
    monkeypatch.setattr(submission_module, "report_runtime_exception", reporter)

    caplog.set_level(logging.WARNING, logger=submission_module.logger.name)
    request = CurationSubmissionExecuteRequest(
        session_id=session_id, idempotency_key=str(uuid4()), target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )
    for phase in ("submit", "reconcile"):
        caplog.clear()
        submission_sentry_events.clear()
        response = module.execute_submission(
            db_session, session_id, request, actor_claims={"sub": SESSION_OWNER},
        )
        db_session.commit()

        assert response.submission.status == CurationSubmissionStatus.PENDING
        assert response.submission.attempt_state == "unknown"
        assert response.submission.response_message == (
            "The downstream submission outcome is unknown; retry will reconcile "
            "this attempt without issuing a new mutation."
        )
        assert response.session.status == CurationSessionStatus.NEW
        assert response.session.submitted_at is None
        assert sensitive not in response.model_dump_json()
        assert reporter_secret not in response.model_dump_json()

        reporter.assert_called_once()
        reporter.reset_mock()
        if reporter_fails:
            assert submission_sentry_events == []
        else:
            (event,) = submission_sentry_events
            assert event["tags"]["phase"] == phase
            assert event["tags"]["operation"] == "submission_transport_failure"
            assert event["fingerprint"] == ["submission_transport_failure", phase]
            assert "request" not in event
            (error,) = event["exception"]["values"]
            assert error["value"] == "Unexpected submission transport failure."

        records = [record for record in caplog.records if record.name == submission_module.logger.name]
        assert any(record.levelno == logging.WARNING and phase in record.getMessage() for record in records)
        assert all(record.exc_info is None and record.sentry_skip_event for record in records)
        for private_value in (
            sensitive, reporter_secret, session_id, request.idempotency_key,
            adapter.transport_key, request.target_key,
        ):
            assert private_value not in json.dumps(submission_sentry_events)
            assert private_value not in caplog.text
            assert all(private_value not in str(vars(record)) for record in records)

    submit.assert_called_once()
    reconcile.assert_called_once()
    persisted_submission = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(session_id))
    ).one()
    assert persisted_submission.status == CurationSubmissionStatus.PENDING
    assert persisted_submission.attempt_state == "unknown"
    assert persisted_submission.response_message == response.submission.response_message


def test_retry_submission_reuses_submission_row_and_logs_retry_action(
    db_session,
    monkeypatch,
):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.flush()

    original_submission = SubmissionModel(
        id=uuid4(),
        session_id=session_row.id,
        adapter_key=REFERENCE_ADAPTER_KEY,
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        status=CurationSubmissionStatus.FAILED,
        idempotency_key=str(uuid4()),
        attempt_state="failed",
        attempt_state_history=[],
        readiness=[
            {
                "candidate_id": seeded["first_candidate_id"],
                "ready": True,
                "blocking_reasons": [],
                "warnings": [],
            }
        ],
        payload=module._serialize_submission_payload_contract(
            SubmissionPayloadContract(
                mode=SubmissionMode.DIRECT_SUBMIT,
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
                adapter_key=REFERENCE_ADAPTER_KEY,
                candidate_ids=[seeded["first_candidate_id"]],
                payload_json={"candidate_count": 1},
                payload_text='{"candidate_count": 1}',
                content_type="application/json",
                filename="submission.json",
            )
        ),
        response_message="Initial submit failed.",
        requested_at=_now(),
        completed_at=_now(),
    )
    db_session.add(original_submission)
    db_session.commit()
    captured_context: dict[str, object] = {}
    validate = submission_module.validate_session

    def _validate_with_actor_context(db, session_id, request, **kwargs):
        captured_context.update(kwargs)
        return validate(db, session_id, request, **kwargs)

    monkeypatch.setattr(
        submission_module,
        "validate_session",
        _validate_with_actor_context,
    )

    commit_spy = Mock(wraps=db_session.commit)
    monkeypatch.setattr(db_session, "commit", commit_spy)

    response = module.retry_submission(
        db_session,
        seeded["session_id"],
        str(original_submission.id),
        CurationSubmissionRetryRequest(
            submission_id=str(original_submission.id),
            reason="Retry after transient downstream failure.",
        ),
        actor_claims={
            "sub": "user-1",
            "email": "user-1@example.org",
            "cognito:groups": ["rgd-curators"],
        },
    )

    assert response.submission.submission_id == str(original_submission.id)
    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    assert response.submission.adapter_key == REFERENCE_ADAPTER_KEY
    assert response.submission.target_key == DEFAULT_JSON_BUNDLE_TARGET_KEY
    assert response.submission.external_reference == f"noop:{DEFAULT_JSON_BUNDLE_TARGET_KEY}:1"
    assert response.submission.payload is not None
    assert response.submission.payload.candidate_ids == [seeded["first_candidate_id"]]
    assert response.action_log_entry.action_type == CurationActionType.SUBMISSION_RETRIED
    assert response.action_log_entry.new_session_status == CurationSessionStatus.SUBMITTED
    assert response.action_log_entry.metadata["original_submission_id"] == str(original_submission.id)
    assert response.action_log_entry.metadata["retry_reason"] == (
        "Retry after transient downstream failure."
    )
    assert captured_context == {
        "user_id": "user-1",
        "active_groups": ["RGD"],
    }
    commit_spy.assert_called_once_with()

    persisted_submissions = db_session.scalars(
        select(SubmissionModel)
        .where(SubmissionModel.session_id == UUID(seeded["session_id"]))
        .order_by(SubmissionModel.requested_at.asc(), SubmissionModel.id.asc())
    ).all()
    assert len(persisted_submissions) == 1
    assert persisted_submissions[0].id == original_submission.id
    assert persisted_submissions[0].status == CurationSubmissionStatus.ACCEPTED
    assert [event["state"] for event in persisted_submissions[0].attempt_state_history] == [
        "sending",
        "succeeded",
    ]
    assert persisted_submissions[0].adapter_key == REFERENCE_ADAPTER_KEY

    action_log_rows = db_session.scalars(
        select(SessionActionLogModel)
        .where(SessionActionLogModel.session_id == UUID(seeded["session_id"]))
        .where(SessionActionLogModel.action_type == CurationActionType.SUBMISSION_RETRIED)
    ).all()
    assert len(action_log_rows) == 1
    assert action_log_rows[0].action_metadata["original_submission_id"] == str(original_submission.id)


def test_retry_submission_rejects_non_failed_original_submission(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.add(session_row)
    db_session.flush()

    original_submission = SubmissionModel(
        id=uuid4(),
        session_id=session_row.id,
        adapter_key=REFERENCE_ADAPTER_KEY,
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        status=CurationSubmissionStatus.ACCEPTED,
        readiness=[
            {
                "candidate_id": seeded["first_candidate_id"],
                "ready": True,
                "blocking_reasons": [],
                "warnings": [],
            }
        ],
        payload=module._serialize_submission_payload_contract(
            SubmissionPayloadContract(
                mode=SubmissionMode.DIRECT_SUBMIT,
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
                adapter_key=REFERENCE_ADAPTER_KEY,
                candidate_ids=[seeded["first_candidate_id"]],
                payload_json={"candidate_count": 1},
                payload_text='{"candidate_count": 1}',
                content_type="application/json",
                filename="submission.json",
            )
        ),
        response_message="Initial submit succeeded.",
        requested_at=_now(),
        completed_at=_now(),
    )
    db_session.add(original_submission)
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        module.retry_submission(
            db_session,
            seeded["session_id"],
            str(original_submission.id),
            CurationSubmissionRetryRequest(
                submission_id=str(original_submission.id),
                reason="Retry should be rejected for accepted submissions.",
            ),
            actor_claims={"sub": "user-1", "email": "user-1@example.org"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Only failed or unresolved submission attempts may be retried"

    persisted_submissions = db_session.scalars(
        select(SubmissionModel)
        .where(SubmissionModel.session_id == UUID(seeded["session_id"]))
        .order_by(SubmissionModel.requested_at.asc(), SubmissionModel.id.asc())
    ).all()
    assert len(persisted_submissions) == 1
    assert persisted_submissions[0].id == original_submission.id
    assert persisted_submissions[0].status == CurationSubmissionStatus.ACCEPTED

    action_log_rows = db_session.scalars(
        select(SessionActionLogModel)
        .where(SessionActionLogModel.session_id == UUID(seeded["session_id"]))
        .where(SessionActionLogModel.action_type == CurationActionType.SUBMISSION_RETRIED)
    ).all()
    assert action_log_rows == []


def test_get_submission_returns_single_submission_history_record(db_session):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    submission_row = SubmissionModel(
        id=uuid4(),
        session_id=UUID(seeded["session_id"]),
        adapter_key="reference_adapter",
        mode=SubmissionMode.PREVIEW,
        target_key="reference_adapter.default",
        status=CurationSubmissionStatus.PREVIEW_READY,
        readiness=[
            {
                "candidate_id": seeded["first_candidate_id"],
                "ready": True,
                "blocking_reasons": [],
                "warnings": [],
            }
        ],
        payload={"ok": True},
        response_message="Preview available.",
        requested_at=_now(),
        completed_at=_now(),
    )
    db_session.add(submission_row)
    db_session.commit()

    response = module.get_submission(
        db_session,
        seeded["session_id"],
        str(submission_row.id),
        owner_sub=SESSION_OWNER,
    )

    assert response.submission.submission_id == str(submission_row.id)
    assert response.submission.session_id == seeded["session_id"]
    assert response.submission.status == CurationSubmissionStatus.PREVIEW_READY
    assert response.submission.payload is not None
    assert response.submission.payload.payload_json == {"ok": True}
    assert response.submission.response_message == "Preview available."


def test_submission_does_not_invent_approval_for_historical_envelope(db_session, tmp_path, monkeypatch):
    seeded = _create_domain_envelope_submission_session(db_session, tmp_path=tmp_path,
        monkeypatch=monkeypatch, reviewed=False,
        payload={"artifact": {"accession_id": "A-1", "title": "Historical extraction"}, "condition": {"status": "stable"}})
    response = module.submission_preview(db_session, seeded["session_id"], CurationSubmissionPreviewRequest(
        session_id=seeded["session_id"], mode=SubmissionMode.EXPORT, target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY))
    readiness = response.submission.readiness[0]
    assert not readiness.ready
    assert any(blocker.code == "domain_envelope.machine_review_pending" for blocker in readiness.blockers)


# Table-row evidence is served with a read-time search_text (PR #1096). The submission
# intent fingerprint and the persisted submission payload must be built from the stored
# record only. Made-up row.
_TABLE_ROW_QUOTE = "| XS1 | 3 | 5 | 4.0 |"


def _table_row_envelope_session(db_session, *, tmp_path, monkeypatch, reviewed: bool):
    return _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Bronze astrolabe"}},
        reviewed=reviewed,
        object_evidence_record_ids=["E1"],
        envelope_metadata={
            "evidence_records": [
                {
                    "evidence_record_id": "E1",
                    "verified_quote": _TABLE_ROW_QUOTE,
                    "page": 3,
                    "source_span_ids": ["s1"],
                    "source_fragments": [
                        {"text": _TABLE_ROW_QUOTE, "span_type": "table_row"},
                    ],
                }
            ]
        },
    )


def _intent_fingerprint(db_session, session_row, candidate, domain_context) -> str:
    return submission_module._submission_intent_fingerprint(
        db=db_session,
        session_row=session_row,
        adapter_key=REFERENCE_ADAPTER_KEY,
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ready_candidates=[candidate],
        domain_context=domain_context,
    )


def _serve_stored_records_only(monkeypatch) -> None:
    """Switch off the read-time decoration, so payloads hold the stored record alone."""
    from copy import deepcopy

    from src.lib.domain_packs import materialization as materialization_module

    monkeypatch.setattr(
        materialization_module,
        "with_fragment_search_texts",
        lambda value: deepcopy(value),
    )


def _served_fragments(candidate) -> list[dict]:
    served = serializer_module._candidate_payload(candidate).model_dump(mode="json")
    return [
        fragment
        for projection in served["evidence_anchor_projections"]
        for fragment in projection["metadata"]["source_record"].get("source_fragments", [])
    ]


def test_blocked_envelope_candidate_fingerprint_is_the_same_with_or_without_served_search_text(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _table_row_envelope_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch, reviewed=False
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    domain_context = submission_module._build_domain_envelope_submission_context(
        db=db_session,
        candidates={seeded["candidate_id"]: candidate},
        target_candidate_ids=[seeded["candidate_id"]],
        user_id="user-1",
    )
    # The blocker sends this candidate down the non-envelope intent.
    assert domain_context.object_contexts[seeded["candidate_id"]].blockers
    assert (
        submission_module._domain_envelope_object_context_for_submission(candidate, domain_context)
        is None
    )
    assert [fragment.get("search_text") for fragment in _served_fragments(candidate)] == [
        "XS1 3 5 4.0"
    ]

    with_served_search_text = _intent_fingerprint(
        db_session, session_row, candidate, domain_context
    )
    material = submission_module._non_envelope_candidate_submission_intent(candidate)
    stored_record = db_session.get(DomainEnvelopeModel, seeded["envelope_id"]).envelope_json[
        "metadata"
    ]["evidence_records"][0]
    assert material["evidence_anchor_projections"][0]["metadata"]["source_record"] == stored_record

    _serve_stored_records_only(monkeypatch)
    assert all("search_text" not in fragment for fragment in _served_fragments(candidate))
    from_stored_record = _intent_fingerprint(db_session, session_row, candidate, domain_context)

    assert with_served_search_text == from_stored_record


def test_envelope_candidate_without_its_envelope_row_gets_no_fingerprint(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _table_row_envelope_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch, reviewed=True
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    # The candidate points at an envelope that has no stored row.
    candidate.envelope_id = "museum-envelope-missing"
    db_session.commit()
    db_session.expire(candidate)
    domain_context = submission_module._build_domain_envelope_submission_context(
        db=db_session,
        candidates={seeded["candidate_id"]: candidate},
        target_candidate_ids=[seeded["candidate_id"]],
        user_id="user-1",
    )
    context = domain_context.object_contexts[seeded["candidate_id"]]
    assert context.envelope_row is None
    assert [blocker.code for blocker in context.blockers] == ["domain_envelope.not_found"]

    # The non-envelope fallback refuses a candidate whose envelope row is gone: no
    # fingerprint is computed over a partial payload, with or without search text.
    with pytest.raises(serializer_module.CurationCandidateEnvelopeMissingError) as exc:
        _intent_fingerprint(db_session, session_row, candidate, domain_context)
    assert exc.value.candidate_id == candidate.id
    assert exc.value.code == context.blockers[0].code


def test_persisted_submission_payload_holds_no_served_search_text(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _table_row_envelope_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch, reviewed=True
    )
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    assert [fragment.get("search_text") for fragment in _served_fragments(candidate)] == [
        "XS1 3 5 4.0"
    ]

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )
    assert response.submission.status == CurationSubmissionStatus.ACCEPTED

    persisted = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    persisted_text = json.dumps(persisted.payload)
    assert json.dumps(_TABLE_ROW_QUOTE)[1:-1] in persisted_text
    assert "search_text" not in persisted_text


# ALL-1460 P8b: evidence saved before 0.12.0 has no file id. The served file id
# (beside an anchor, on a projection) must not change the submission intent
# fingerprint or the persisted submission payload of such evidence. The golden
# values below were computed on origin/main a88e06413, before P8b.
_PRE_RELEASE_FINGERPRINT_NON_ENVELOPE = "d80752a134185f784a862db204a0dd3e70fb9cd0ceb4d2d0a1a3296a6997d2ca"
_PRE_RELEASE_FINGERPRINT_PROJECTION = "db814879d91ade7aa9a5eb2a35309fdf2ca076bfffe89cca9cc774b3a25de300"
_PRE_RELEASE_PAYLOAD_SHA256 = "8ef972eec82182155db8f6e6c394bd7f3c7243eceb14a7e32159ad5a443c5913"


def _deterministic_uuids(monkeypatch) -> None:
    import sys

    counter = iter(range(1, 10_000))
    monkeypatch.setattr(
        sys.modules[__name__], "uuid4", lambda: UUID(int=next(counter))
    )


def _persisted_payload_without_volatile_keys(db_session, session_id: str) -> str:
    persisted = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(session_id))
    ).one()
    # Times stamped by this run (validation, autosave) and the new validation
    # snapshot's random id are the only volatile values.
    import re

    text = re.sub(
        r"\d{4}-\d\d-\d\dT[0-9:.]+Z?",
        "<time>",
        json.dumps(persisted.payload, sort_keys=True),
    )
    return re.sub(r'(snapshot_id\\*"\s*:\s*\\*")[0-9a-f-]{36}', r"\1<id>", text)


def test_pre_release_anchor_keeps_its_submission_fingerprint_and_payload(
    db_session,
    monkeypatch,
):
    _deterministic_uuids(monkeypatch)
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
        with_manual_evidence=True,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    db_session.commit()
    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert len(candidate.evidence_anchors) == 1
    # A full anchor as the evidence routes store it; made-up text and ids.
    from src.schemas.curation_workspace import (
        EvidenceAnchor,
        EvidenceAnchorKind,
        EvidenceLocatorQuality,
        EvidenceSupportsDecision,
    )

    candidate.evidence_anchors[0].anchor = EvidenceAnchor(
        anchor_kind=EvidenceAnchorKind.SNIPPET,
        locator_quality=EvidenceLocatorQuality.EXACT_QUOTE,
        supports_decision=EvidenceSupportsDecision.SUPPORTS,
        snippet_text="The bronze astrolabe was catalogued in 1901.",
        sentence_text="The bronze astrolabe was catalogued in 1901.",
        viewer_search_text="The bronze astrolabe was catalogued in 1901.",
        viewer_highlightable=True,
        page_number=3,
        section_title="Results",
        chunk_ids=[str(UUID(int=4_242))],
    ).model_dump(mode="json")
    db_session.commit()

    fingerprint = submission_module._submission_intent_fingerprint(
        db=db_session,
        session_row=session_row,
        adapter_key=REFERENCE_ADAPTER_KEY,
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ready_candidates=[candidate],
        domain_context=None,
    )
    assert fingerprint == _PRE_RELEASE_FINGERPRINT_NON_ENVELOPE

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(UUID(int=9_999)),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )
    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    persisted_text = _persisted_payload_without_volatile_keys(db_session, seeded["session_id"])
    assert "file_id" not in persisted_text
    assert sha256(persisted_text.encode()).hexdigest() == _PRE_RELEASE_PAYLOAD_SHA256


def test_pre_release_projection_keeps_its_submission_fingerprint(
    db_session,
    tmp_path,
    monkeypatch,
):
    _deterministic_uuids(monkeypatch)
    seeded = _table_row_envelope_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch, reviewed=False
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    domain_context = submission_module._build_domain_envelope_submission_context(
        db=db_session,
        candidates={seeded["candidate_id"]: candidate},
        target_candidate_ids=[seeded["candidate_id"]],
        user_id="user-1",
    )
    material = submission_module._non_envelope_candidate_submission_intent(candidate)
    assert material["evidence_anchor_projections"]
    assert "file_id" not in json.dumps(material)
    assert (
        _intent_fingerprint(db_session, session_row, candidate, domain_context)
        == _PRE_RELEASE_FINGERPRINT_PROJECTION
    )


def _seed_anchor_with_file(db_session, *, quoted_file: bool):
    seeded = _create_decision_session(
        db_session,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
        with_manual_evidence=True,
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    session_row.adapter_key = REFERENCE_ADAPTER_KEY
    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    document = db_session.get(PDFDocument, session_row.document_id)
    anchor_row = candidate.evidence_anchors[0]
    from src.schemas.curation_workspace import (
        EvidenceAnchor,
        EvidenceAnchorKind,
        EvidenceLocatorQuality,
        EvidenceSupportsDecision,
    )

    anchor_row.anchor = EvidenceAnchor(
        anchor_kind=EvidenceAnchorKind.SNIPPET,
        locator_quality=EvidenceLocatorQuality.EXACT_QUOTE,
        supports_decision=EvidenceSupportsDecision.SUPPORTS,
        snippet_text="The bronze astrolabe was catalogued in 1901.",
        viewer_highlightable=True,
        chunk_ids=[str(uuid4())],
    ).model_dump(mode="json")
    if quoted_file:
        anchor_row.source_file_id = document.main_file.id
    db_session.commit()
    return seeded, session_row, candidate, document


def test_served_evidence_anchor_names_its_file_beside_the_anchor(db_session):
    _, _, candidate, document = _seed_anchor_with_file(db_session, quoted_file=True)

    served = serializer_module._candidate_payload(candidate).model_dump(mode="json")

    assert served["evidence_anchors"][0]["file_id"] == str(document.main_file.id)
    assert "file_id" not in served["evidence_anchors"][0]["anchor"]


def test_served_pre_release_evidence_anchor_has_no_file(db_session):
    _, _, candidate, _ = _seed_anchor_with_file(db_session, quoted_file=False)

    served = serializer_module._candidate_payload(candidate).model_dump(mode="json")

    assert "file_id" not in served["evidence_anchors"][0]


def test_submission_of_evidence_that_names_its_file_carries_the_file(db_session):
    seeded, session_row, candidate, document = _seed_anchor_with_file(db_session, quoted_file=True)
    file_id = str(document.main_file.id)

    material = submission_module._non_envelope_candidate_submission_intent(candidate)
    assert material["evidence_anchors"][0]["file_id"] == file_id

    response = module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            idempotency_key=str(uuid4()),
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        ),
        actor_claims={"sub": "user-1"},
    )
    assert response.submission.status == CurationSubmissionStatus.ACCEPTED
    persisted = db_session.scalars(
        select(SubmissionModel).where(SubmissionModel.session_id == UUID(seeded["session_id"]))
    ).one()
    assert persisted.payload["payload_json"]["candidates"][0]["evidence_anchors"][0]["file_id"] == file_id


def test_fingerprint_of_evidence_that_names_its_file_is_stable_across_a_reload(db_session):
    _, session_row, candidate, _ = _seed_anchor_with_file(db_session, quoted_file=True)

    def fingerprint(current_candidate) -> str:
        return submission_module._submission_intent_fingerprint(
            db=db_session,
            session_row=session_row,
            adapter_key=REFERENCE_ADAPTER_KEY,
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
            ready_candidates=[current_candidate],
            domain_context=None,
        )

    before = fingerprint(candidate)
    candidate_id = candidate.id
    db_session.expunge_all()
    reloaded = db_session.get(CurationCandidate, candidate_id)
    session_row = db_session.get(ReviewSessionModel, session_row.id)

    assert reloaded is not candidate
    assert fingerprint(reloaded) == before


def test_fingerprint_of_a_projection_that_names_its_file_is_stable_across_a_reload(
    db_session,
    tmp_path,
    monkeypatch,
):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Bronze astrolabe"}},
        reviewed=False,
        object_evidence_record_ids=["E1"],
        envelope_metadata={
            "evidence_records": [
                {
                    "evidence_record_id": "E1",
                    "verified_quote": _TABLE_ROW_QUOTE,
                    "page": None,
                    "file_id": "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
                    "file_name": "Supplementary Table 2",
                    "source_span_ids": ["s1"],
                    "source_fragments": [
                        {
                            "text": _TABLE_ROW_QUOTE,
                            "span_type": "table_row",
                            "file_id": "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c",
                            "file_name": "Supplementary Table 2",
                        },
                    ],
                }
            ]
        },
    )
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    domain_context = submission_module._build_domain_envelope_submission_context(
        db=db_session,
        candidates={seeded["candidate_id"]: candidate},
        target_candidate_ids=[seeded["candidate_id"]],
        user_id="user-1",
    )
    material = submission_module._non_envelope_candidate_submission_intent(candidate)
    assert material["evidence_anchor_projections"][0]["file_id"] == (
        "6f1c2a9e-5b4d-4c3e-9a8b-7d6e5f4a3b2c"
    )
    before = _intent_fingerprint(db_session, session_row, candidate, domain_context)

    db_session.expunge_all()
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    reloaded = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    reloaded_context = submission_module._build_domain_envelope_submission_context(
        db=db_session,
        candidates={seeded["candidate_id"]: reloaded},
        target_candidate_ids=[seeded["candidate_id"]],
        user_id="user-1",
    )

    assert _intent_fingerprint(db_session, session_row, reloaded, reloaded_context) == before



def test_manual_candidate_evidence_must_name_a_file_of_the_paper(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session, document_id=str(document.id), label="alpha"
    )
    session_row = _create_session_for_extraction(
        db_session,
        document_id=str(document.id),
        extraction_result_id=extraction_result.id,
    )

    with pytest.raises(HTTPException) as exc:
        module.create_manual_candidate(
            db_session,
            str(session_row.id),
            _build_manual_candidate_request(session_id=str(session_row.id), file_id=None),
            actor_claims={"sub": "user-1"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == {
        "code": "file_id_required",
        "message": "file_id is required: evidence names the paper file it quotes",
    }


def test_manual_candidate_evidence_stores_its_file(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session, document_id=str(document.id), label="alpha"
    )
    session_row = _create_session_for_extraction(
        db_session,
        document_id=str(document.id),
        extraction_result_id=extraction_result.id,
    )

    response = module.create_manual_candidate(
        db_session,
        str(session_row.id),
        _build_manual_candidate_request(
            session_id=str(session_row.id), file_id=_ready_main_file_id(db_session, document)
        ),
        actor_claims={"sub": "user-1"},
    )

    stored = db_session.scalars(select(EvidenceRecordModel)).one()
    assert stored.source_file_id == document.main_file.id
    assert response.candidate.evidence_anchors[0].file_id == str(document.main_file.id)


def test_historical_text_paper_workspace_projects_page_and_preserves_the_draft(db_session, tmp_path, monkeypatch):
    seeded = _create_domain_envelope_submission_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch,
        payload={"artifact": {"title": "Example"}, "evidence_record_id": "E1", "page": 1},
        object_evidence_record_ids=["E1"],
        envelope_metadata={"evidence_records": [{
            "evidence_record_id": "E1", "verified_quote": "Original quote.", "page": 1,
            "section": "Results", "source_fragments": [{"text": "Original quote.", "page": 1}],
        }]},
    )
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    paper = candidate.session.document
    paper.source_provider = "abc_literature"
    paper.main_file.source_markdown_path = "text/source.md"
    candidate.draft.fields = [{
        "field_key": "page", "value": 1, "seed_value": 1, "label": "Page", "read_only": True,
        "metadata": {"field_metadata": {"evidence_locator_field": True}},
    }]
    db_session.commit()
    for serialize in (serializer_module._candidate_payload, serializer_module._candidate_detail):
        served = serialize(candidate)
        projection, = served.evidence_anchor_projections
        assert (projection.page_number, projection.anchor.page_number, projection.page_label) == (None, None, None)
        assert projection.quote == "Original quote."
        assert "page" not in projection.metadata["source_record"]["source_fragments"][0]
        assert served.draft.fields[0].value is None
    assert candidate.draft.fields[0]["value"] == 1
    assert candidate.domain_envelope.envelope_json["metadata"]["evidence_records"][0]["page"] == 1


def test_historical_text_paper_lookup_requires_the_owner_and_abc_text_import(db_session):
    from src.lib.document_files.historical_evidence import owned_historical_text_papers

    db_session.add(User(id=1, auth_sub="owner", email="owner@example.org", display_name="Owner",
                        is_active=True, created_at=_now(), last_login=_now()))
    paper = _create_document(db_session)
    paper.source_provider = "abc_literature"
    doc_id = str(paper.id)
    assert owned_historical_text_papers(db_session, [doc_id], "owner") == set()

    paper.main_file.source_markdown_path = "source.md"
    db_session.commit()
    assert owned_historical_text_papers(db_session, [doc_id], "owner") == {doc_id}
    assert owned_historical_text_papers(db_session, [doc_id], "another-owner") == set()

    paper.source_provider = "another-provider"
    db_session.commit()
    assert owned_historical_text_papers(db_session, [doc_id], "owner") == set()


@pytest.mark.parametrize("source", list(CurationEvidenceSource))
@pytest.mark.parametrize("quoted_file", [False, True])
def test_workspace_anchor_page_hint_uses_file_provenance_for_every_origin(db_session, source, quoted_file):
    _, _, candidate, document = _seed_anchor_with_file(db_session, quoted_file=quoted_file)
    document.source_provider = "abc_literature"
    document.main_file.source_markdown_path = "text/source.md"
    record, = candidate.evidence_anchors
    record.source = source
    record.anchor = {**record.anchor, "page_number": 1, "page_label": "1"}
    db_session.commit()

    for serialize in (serializer_module._candidate_payload, serializer_module._candidate_detail):
        served, = serialize(candidate).evidence_anchors
        assert served.source == source
        assert served.anchor.page_number == (1 if quoted_file else None)
        assert served.anchor.page_label == ("1" if quoted_file else None)
    assert record.anchor["page_number"] == 1


def test_new_review_bundle_projects_envelope_and_candidate_copies(db_session, tmp_path, monkeypatch):
    copies = [{"evidence_record_id": f"E{i}", "verified_quote": f"Quote {i}.", "page": 1} for i in range(3)]
    sources = [*copies[:2], {**copies[2], "file_id": str(uuid4())}]
    seeded = _create_domain_envelope_submission_session(
        db_session, tmp_path=tmp_path, monkeypatch=monkeypatch,
        payload={"artifact": {"accession_id": "A-1", "title": "Example"}, "evidence_records": copies},
        object_evidence_record_ids=[r["evidence_record_id"] for r in copies],
        envelope_metadata={"evidence_records": sources},
    )
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    session = candidate.session
    context = submission_module._build_domain_envelope_submission_context(
        db=db_session, candidates={seeded["candidate_id"]: candidate},
        target_candidate_ids=[seeded["candidate_id"]], user_id=SESSION_OWNER,
    )
    fingerprint = _intent_fingerprint(db_session, session, candidate, context)
    session.document.source_provider = "abc_literature"
    session.document.main_file.source_markdown_path = "text/source.md"
    db_session.commit()
    response = module.submission_preview(db_session, seeded["session_id"], CurationSubmissionPreviewRequest(
        session_id=seeded["session_id"], mode=SubmissionMode.EXPORT, target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
    ))
    bundle = json.loads(response.submission.payload.payload_text)
    envelope, = bundle["domain_envelopes"]
    exported, = bundle["domain_envelope_candidates"]
    expected = [{**copies[0], "page": None}, {**copies[1], "page": None}, copies[2]]
    assert envelope["metadata"]["evidence_records"] == [*expected[:2], sources[2]]
    assert envelope["extracted_objects"][0]["payload"]["evidence_records"] == expected
    assert exported["payload"]["evidence_records"] == expected
    assert exported["object"]["payload"]["evidence_records"] == expected
    assert candidate.domain_envelope.envelope_json["metadata"]["evidence_records"] == sources
    assert _intent_fingerprint(db_session, session, candidate, context) == fingerprint


def test_flow_run_summaries_enrich_batch_display_label_and_preserve_non_batch_fallback(db_session):
    from src.models.sql.batch import BatchStatus

    now = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
    owner_user = User(
        auth_sub=SESSION_OWNER,
        email="curator@example.org",
        display_name="Curator",
        created_at=now,
        is_active=True,
    )
    db_session.add(owner_user)
    db_session.flush()

    flow = CurationFlowModel(
        id=uuid4(),
        user_id=owner_user.id,
        name="Gene Expression Extraction",
        flow_definition={"nodes": [], "edges": []},
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    batch = BatchModel(
        id=uuid4(),
        user_id=owner_user.id,
        flow_id=flow.id,
        status=BatchStatus.COMPLETED,
        total_documents=1,
        completed_documents=1,
        failed_documents=0,
        skipped_documents=0,
        review_pending_documents=0,
        review_exhausted_documents=0,
        interrupted_documents=0,
        active_group_ids=[],
        send_to_curation=False,
        created_at=now,
    )
    doc = _create_document(db_session)
    db_session.add_all([flow, batch])
    db_session.flush()

    batch_session = ReviewSessionModel(
        id=uuid4(),
        document_id=doc.id,
        adapter_key=REFERENCE_ADAPTER_KEY,
        status=CurationSessionStatus.NEW,
        flow_run_id=str(batch.id),
        created_by_id=SESSION_OWNER,
        prepared_at=datetime(2026, 12, 8, 15, 5, tzinfo=timezone.utc),
        created_at=now,
        updated_at=now,
    )
    chat_session = ReviewSessionModel(
        id=uuid4(),
        document_id=doc.id,
        adapter_key=REFERENCE_ADAPTER_KEY,
        status=CurationSessionStatus.NEW,
        flow_run_id="chat-flow-run-42",
        created_by_id=SESSION_OWNER,
        prepared_at=datetime(2026, 12, 8, 14, 5, tzinfo=timezone.utc),
        created_at=now,
        updated_at=now,
    )
    db_session.add_all([batch_session, chat_session])
    db_session.commit()

    flow_runs_response = query_module.list_flow_runs(
        db_session,
        CurationFlowRunListRequest(),
        current_user_id=SESSION_OWNER,
    )
    labels = {item.flow_run_id: item.display_label for item in flow_runs_response.flow_runs}
    assert labels[str(batch.id)] == "Gene Expression Extraction · Dec 8, 2026"
    assert labels["chat-flow-run-42"] == "chat-flow-run-42"

    single_run_response = query_module.list_flow_run_sessions(
        db_session,
        CurationFlowRunSessionsRequest(flow_run_id=str(batch.id)),
        current_user_id=SESSION_OWNER,
    )
    assert single_run_response.flow_run.display_label == "Gene Expression Extraction · Dec 8, 2026"

    # Cross-user defense in depth: a batch owned by another user does not leak its flow name.
    other_user = User(
        auth_sub="other-curator-sub",
        email="other@example.org",
        display_name="Other",
        created_at=now,
        is_active=True,
    )
    db_session.add(other_user)
    db_session.flush()
    other_flow = CurationFlowModel(
        id=uuid4(),
        user_id=other_user.id,
        name="Private Secret Flow",
        flow_definition={"nodes": [], "edges": []},
        is_active=True,
        created_at=now,
        updated_at=now,
    )
    other_batch = BatchModel(
        id=uuid4(),
        user_id=other_user.id,
        flow_id=other_flow.id,
        status=BatchStatus.COMPLETED,
        total_documents=1,
        completed_documents=1,
        failed_documents=0,
        skipped_documents=0,
        review_pending_documents=0,
        review_exhausted_documents=0,
        interrupted_documents=0,
        active_group_ids=[],
        send_to_curation=False,
        created_at=now,
    )
    db_session.add_all([other_flow, other_batch])
    db_session.flush()
    db_session.add(
        ReviewSessionModel(
            id=uuid4(),
            document_id=doc.id,
            adapter_key=REFERENCE_ADAPTER_KEY,
            status=CurationSessionStatus.NEW,
            flow_run_id=str(other_batch.id),
            created_by_id=SESSION_OWNER,
            prepared_at=datetime(2026, 12, 8, 13, 5, tzinfo=timezone.utc),
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    refreshed = query_module.list_flow_runs(
        db_session,
        CurationFlowRunListRequest(),
        current_user_id=SESSION_OWNER,
    )
    refreshed_labels = {item.flow_run_id: item.display_label for item in refreshed.flow_runs}
    assert refreshed_labels[str(other_batch.id)] == str(other_batch.id)
