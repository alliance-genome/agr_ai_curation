"""Integration tests for curation workspace review-session endpoints."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import os
from threading import Event, Lock
from uuid import UUID, uuid4

import pytest
from tests.pdf_document_test_support import new_paper
from fastapi.testclient import TestClient

from conftest import MOCK_USERS


def _hash(char: str) -> str:
    return char * 64


def _patch_submission_transport_adapter(monkeypatch, adapter_factory):
    from src.lib.curation_workspace import session_service, session_submission_service

    # The public facade re-exports functions owned by session_submission_service.
    # Patch the owning module deliberately so endpoint tests still exercise the
    # real facade import path.
    assert session_service.retry_submission is session_submission_service.retry_submission
    monkeypatch.setattr(
        session_submission_service,
        "_resolve_submission_transport_adapter",
        adapter_factory,
    )


def _patch_export_adapter(monkeypatch, adapter):
    from src.lib.curation_workspace import session_submission_service
    from src.lib.curation_workspace.export_adapters import ExportAdapterRegistry

    registry = ExportAdapterRegistry(adapters=(adapter,))
    monkeypatch.setattr(
        session_submission_service,
        "_export_adapter_registry",
        lambda: registry,
    )


def _seed_submission_record(
    test_db,
    *,
    session_id: str,
    adapter_key: str,
    candidate_id: str,
    status,
    mode="direct_submit",
    target_key: str = "review_export_bundle",
) -> str:
    from src.lib.curation_workspace import session_service
    from src.lib.curation_workspace.models import CurationSubmissionRecord
    from src.schemas.curation_workspace import SubmissionMode, SubmissionPayloadContract
    from src.schemas.curation_workspace import CurationSubmissionAttemptState

    normalized_mode = SubmissionMode(mode)

    requested_at = datetime(2026, 3, 5, 15, 10, tzinfo=timezone.utc)
    record = CurationSubmissionRecord(
        id=uuid4(),
        session_id=UUID(session_id),
        adapter_key=adapter_key,
        mode=normalized_mode,
        target_key=target_key,
        status=status,
        idempotency_key=str(uuid4()) if normalized_mode == SubmissionMode.DIRECT_SUBMIT else None,
        attempt_state=(
            CurationSubmissionAttemptState.FAILED
            if normalized_mode == SubmissionMode.DIRECT_SUBMIT
            else None
        ),
        attempt_state_history=[],
        readiness=[
            {
                "candidate_id": candidate_id,
                "ready": True,
                "blocking_reasons": [],
                "warnings": [],
            }
        ],
        payload=session_service._serialize_submission_payload_contract(
            SubmissionPayloadContract(
                mode=normalized_mode,
                target_key=target_key,
                adapter_key=adapter_key,
                candidate_ids=[candidate_id],
                payload_json={"candidate_count": 1},
                payload_text='{"candidate_count": 1}',
                content_type="application/json",
                filename="submission.json",
            )
        ),
        response_message="Initial submission failed.",
        requested_at=requested_at,
        completed_at=requested_at,
    )
    test_db.add(record)
    test_db.commit()
    return str(record.id)


@pytest.fixture
def client(test_db, get_auth_mock, monkeypatch):
    """Create isolated app client with auth and database overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY", "test-key"))
    monkeypatch.setenv("GROQ_API_KEY", os.getenv("GROQ_API_KEY", "test-key"))
    monkeypatch.setenv("LLM_PROVIDER_STRICT_MODE", "false")

    get_auth_mock.set_user("curator1")

    from main import create_app
    from src.api.auth import _get_user_from_cookie_impl
    from src.models.sql.database import get_db

    app = create_app()

    def override_get_db():
        yield test_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[_get_user_from_cookie_impl] = get_auth_mock.get_user
    try:
        test_client = TestClient(app)
        test_client.current_user_auth_sub = MOCK_USERS["curator1"]["sub"]
        test_client.other_user_auth_sub = MOCK_USERS["curator2"]["sub"]
        yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def seeded_review_sessions(client: TestClient, test_db):
    """Seed curation workspace records used by the session endpoint tests."""
    from src.lib.curation_workspace.models import (
        CurationActionLogEntry as SessionActionLogModel,
        CurationCandidate,
        CurationDraft,
        CurationEvidenceRecord,
        CurationExtractionResultRecord,
        CurationReviewSession,
        CurationSavedView,
        CurationSubmissionRecord,
        CurationValidationSnapshot,
        DomainEnvelopeModel,
    )
    from src.models.sql.database import Base
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
    from src.models.sql.pdf_document import PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.user import User
    from src.schemas.curation_workspace import (
        CurationCandidateSource,
        CurationCandidateStatus,
        CurationEvidenceSource,
        CurationExtractionSourceKind,
        CurationSessionStatus,
        CurationSubmissionStatus,
        CurationValidationScope,
        CurationValidationSnapshotState,
        SubmissionMode,
    )

    now = datetime.now(timezone.utc)
    inventory_tag = "inventory-fixture-" + uuid4().hex
    creator_auth_sub = "test_cw_creator"
    current_user_auth_sub = client.current_user_auth_sub
    other_user_auth_sub = client.other_user_auth_sub

    Base.metadata.create_all(
        bind=test_db.get_bind(),
        tables=[
            User.__table__,
            PDFDocument.__table__,
            PDFDocumentFile.__table__,
            PdfProcessingJob.__table__,
            DocumentReferenceLink.__table__,
            CurationReviewSession.__table__,
            CurationExtractionResultRecord.__table__,
            DomainEnvelopeModel.__table__,
            CurationCandidate.__table__,
            CurationEvidenceRecord.__table__,
            CurationDraft.__table__,
            CurationValidationSnapshot.__table__,
            CurationSubmissionRecord.__table__,
            SessionActionLogModel.__table__,
            CurationSavedView.__table__,
        ],
    )

    users = [
        User(
            auth_sub=current_user_auth_sub,
            email="curator1@alliancegenome.org",
            display_name="Curator One",
            is_active=True,
        ),
        User(
            auth_sub=other_user_auth_sub,
            email="curator2@alliancegenome.org",
            display_name="Curator Two",
            is_active=True,
        ),
        User(
            auth_sub=creator_auth_sub,
            email="creator@alliancegenome.org",
            display_name="Creator User",
            is_active=True,
        ),
    ]
    test_db.add_all(users)
    test_db.flush()

    document_alpha_id = uuid4()
    document_beta_id = uuid4()
    document_gamma_id = uuid4()

    documents = [
        new_paper(
            id=document_alpha_id,
            user_id=users[0].id,
            filename="test_cw_alpha.pdf",
            title="Alpha 100% curation paper",
            file_path=f"{document_alpha_id}/alpha.pdf",
            file_hash=_hash("a"),
            file_size=4096,
            page_count=3,
        ),
        new_paper(
            id=document_beta_id,
            user_id=users[1].id,
            filename="test_cw_beta.pdf",
            title="Beta_gene paper",
            file_path=f"{document_beta_id}/beta.pdf",
            file_hash=_hash("b"),
            file_size=4096,
            page_count=4,
        ),
        new_paper(
            id=document_gamma_id,
            user_id=users[2].id,
            filename="test_cw_gamma.pdf",
            title="BetaXgene submission paper",
            file_path=f"{document_gamma_id}/gamma.pdf",
            file_hash=_hash("c"),
            file_size=4096,
            page_count=5,
        ),
    ]
    test_db.add_all(documents)
    test_db.commit()

    session_alpha_id = uuid4()
    session_beta_id = uuid4()
    session_gamma_id = uuid4()
    session_delta_id = uuid4()
    candidate_alpha_id = uuid4()
    candidate_beta_id = uuid4()
    candidate_gamma_id = uuid4()
    candidate_delta_id = uuid4()
    extraction_alpha_id = uuid4()
    extraction_beta_id = uuid4()
    extraction_gamma_id = uuid4()

    extraction_results = [
        CurationExtractionResultRecord(
            id=extraction_alpha_id,
            document_id=document_alpha_id,
            adapter_key="disease",
            agent_key="curation_prep",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id="flow-alpha",
            candidate_count=1,
            payload_json={"source": "alpha"},
            extraction_metadata={"batch": "alpha"},
            created_at=datetime(2026, 3, 1, 9, 30, tzinfo=timezone.utc),
        ),
        CurationExtractionResultRecord(
            id=extraction_beta_id,
            document_id=document_beta_id,
            adapter_key="gene",
            agent_key="curation_prep",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id="flow-alpha",
            candidate_count=1,
            payload_json={"source": "beta"},
            extraction_metadata={"batch": "beta"},
            created_at=datetime(2026, 3, 5, 11, 30, tzinfo=timezone.utc),
        ),
        CurationExtractionResultRecord(
            id=extraction_gamma_id,
            document_id=document_gamma_id,
            adapter_key="disease",
            agent_key="curation_prep",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id="flow-beta",
            candidate_count=1,
            payload_json={"source": "gamma"},
            extraction_metadata={"batch": "gamma"},
            created_at=datetime(2026, 3, 10, 8, 30, tzinfo=timezone.utc),
        ),
    ]
    test_db.add_all(extraction_results)

    sessions = [
        CurationReviewSession(
            id=session_alpha_id,
            status=CurationSessionStatus.NEW,
            adapter_key="disease",
            profile_key="primary",
            document_id=document_alpha_id,
            flow_run_id="flow-alpha",
            current_candidate_id=candidate_alpha_id,
            created_by_id=current_user_auth_sub,
            session_version=1,
            notes="Alpha notes",
            tags=["priority", inventory_tag],
            total_candidates=1,
            reviewed_candidates=0,
            pending_candidates=1,
            accepted_candidates=0,
            rejected_candidates=0,
            manual_candidates=0,
            warnings=[],
            prepared_at=datetime(2026, 3, 1, 10, 0, tzinfo=timezone.utc),
            last_worked_at=datetime(2026, 3, 1, 11, 0, tzinfo=timezone.utc),
        ),
        CurationReviewSession(
            id=session_beta_id,
            status=CurationSessionStatus.IN_PROGRESS,
            adapter_key="gene",
            profile_key="secondary",
            document_id=document_beta_id,
            flow_run_id="flow-alpha",
            current_candidate_id=candidate_beta_id,
            created_by_id=current_user_auth_sub,
            session_version=3,
            notes="Beta notes",
            tags=["triage", inventory_tag],
            total_candidates=1,
            reviewed_candidates=1,
            pending_candidates=0,
            accepted_candidates=1,
            rejected_candidates=0,
            manual_candidates=0,
            warnings=[],
            prepared_at=datetime(2026, 3, 5, 12, 0, tzinfo=timezone.utc),
            last_worked_at=datetime(2026, 3, 5, 15, 0, tzinfo=timezone.utc),
        ),
        CurationReviewSession(
            id=session_gamma_id,
            status=CurationSessionStatus.SUBMITTED,
            adapter_key="disease",
            profile_key="primary",
            document_id=document_gamma_id,
            flow_run_id="flow-beta",
            current_candidate_id=candidate_gamma_id,
            created_by_id=current_user_auth_sub,
            session_version=2,
            notes="Gamma notes",
            tags=["complete", inventory_tag],
            total_candidates=1,
            reviewed_candidates=1,
            pending_candidates=0,
            accepted_candidates=1,
            rejected_candidates=0,
            manual_candidates=0,
            warnings=[],
            prepared_at=datetime(2026, 3, 10, 9, 0, tzinfo=timezone.utc),
            last_worked_at=datetime(2026, 3, 11, 9, 0, tzinfo=timezone.utc),
            submitted_at=now - timedelta(days=2),
        ),
        # Created by another curator and assigned to the current user: under
        # ALL-1547 assignment grants nothing, so the current user never sees it.
        CurationReviewSession(
            id=session_delta_id,
            status=CurationSessionStatus.NEW,
            adapter_key="disease",
            profile_key="primary",
            document_id=document_gamma_id,
            flow_run_id="flow-alpha",
            created_by_id=creator_auth_sub,
            session_version=1,
            notes="Delta notes",
            tags=["priority", inventory_tag],
            total_candidates=1,
            reviewed_candidates=0,
            pending_candidates=1,
            accepted_candidates=0,
            rejected_candidates=0,
            manual_candidates=0,
            warnings=[],
            prepared_at=datetime(2026, 3, 2, 10, 0, tzinfo=timezone.utc),
            last_worked_at=datetime(2026, 3, 2, 11, 0, tzinfo=timezone.utc),
        ),
    ]
    test_db.add_all(sessions)
    test_db.commit()

    candidates = [
        CurationCandidate(
            id=candidate_alpha_id,
            session_id=session_alpha_id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="disease",
            profile_key="primary",
            display_label="Alpha disease candidate",
            secondary_label="ALPHA",
            extraction_result_id=extraction_alpha_id,
            candidate_metadata={"ticket": "ALL-105"},
            created_at=datetime(2026, 3, 1, 10, 5, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 1, 10, 5, tzinfo=timezone.utc),
        ),
        CurationCandidate(
            id=candidate_beta_id,
            session_id=session_beta_id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.ACCEPTED,
            order=0,
            adapter_key="gene",
            profile_key="secondary",
            display_label="Beta gene candidate",
            secondary_label="BETA",
            extraction_result_id=extraction_beta_id,
            candidate_metadata={"ticket": "ALL-105"},
            created_at=datetime(2026, 3, 5, 12, 5, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 5, 14, 5, tzinfo=timezone.utc),
            last_reviewed_at=datetime(2026, 3, 5, 14, 0, tzinfo=timezone.utc),
        ),
        CurationCandidate(
            id=candidate_gamma_id,
            session_id=session_gamma_id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.ACCEPTED,
            order=0,
            adapter_key="disease",
            profile_key="primary",
            display_label="Gamma disease candidate",
            secondary_label="GAMMA",
            extraction_result_id=extraction_gamma_id,
            candidate_metadata={"ticket": "ALL-105"},
            created_at=datetime(2026, 3, 10, 9, 5, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 10, 10, 5, tzinfo=timezone.utc),
            last_reviewed_at=datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc),
        ),
        CurationCandidate(
            id=candidate_delta_id,
            session_id=session_delta_id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="disease",
            profile_key="primary",
            display_label="Delta disease candidate",
            secondary_label="DELTA",
            extraction_result_id=extraction_gamma_id,
            candidate_metadata={},
            created_at=datetime(2026, 3, 2, 10, 5, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 2, 10, 5, tzinfo=timezone.utc),
        ),
    ]
    test_db.add_all(candidates)

    drafts = [
        CurationDraft(
            candidate_id=candidate_alpha_id,
            adapter_key="disease",
            version=1,
            title="Alpha draft",
            summary="Alpha summary",
            fields=[
                {
                    "field_key": "disease_term",
                    "label": "Disease term",
                    "value": "Alpha disease",
                    "seed_value": "Alpha disease",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                }
            ],
            notes="Alpha draft notes",
            created_at=datetime(2026, 3, 1, 10, 6, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 1, 10, 7, tzinfo=timezone.utc),
            draft_metadata={},
        ),
        CurationDraft(
            candidate_id=candidate_beta_id,
            adapter_key="gene",
            version=2,
            title="Beta draft",
            summary="Beta summary",
            fields=[
                {
                    "field_key": "gene_symbol",
                    "label": "Gene symbol",
                    "value": "BETA1",
                    "seed_value": "BETA1",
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
                                "label": "BETA1",
                                "identifier": "HGNC:beta1",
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
                    "metadata": {},
                }
            ],
            notes="Beta draft notes",
            created_at=datetime(2026, 3, 5, 12, 6, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 5, 14, 6, tzinfo=timezone.utc),
            last_saved_at=datetime(2026, 3, 5, 14, 10, tzinfo=timezone.utc),
            draft_metadata={
                "source": "fixture",
                "entity_tag": {
                    "entity_field_key": "gene_symbol",
                    "entity_type_field_key": "entity_type",
                },
            },
        ),
        CurationDraft(
            candidate_id=candidate_gamma_id,
            adapter_key="disease",
            version=2,
            title="Gamma draft",
            summary="Gamma summary",
            fields=[
                {
                    "field_key": "disease_term",
                    "label": "Disease term",
                    "value": "Gamma disease",
                    "seed_value": "Gamma disease",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {},
                }
            ],
            notes="Gamma draft notes",
            created_at=datetime(2026, 3, 10, 9, 6, tzinfo=timezone.utc),
            updated_at=datetime(2026, 3, 10, 10, 6, tzinfo=timezone.utc),
            last_saved_at=datetime(2026, 3, 10, 10, 10, tzinfo=timezone.utc),
            draft_metadata={},
        ),
    ]
    test_db.add_all(drafts)

    evidence_records = [
        CurationEvidenceRecord(
            candidate_id=candidate_alpha_id,
            source=CurationEvidenceSource.EXTRACTED,
            field_keys=["disease_term"],
            field_group_keys=["primary"],
            is_primary=True,
            anchor={
                "anchor_kind": "snippet",
                "locator_quality": "exact_quote",
                "supports_decision": "supports",
            },
            warnings=[],
        ),
        CurationEvidenceRecord(
            candidate_id=candidate_beta_id,
            source=CurationEvidenceSource.EXTRACTED,
            field_keys=["gene_symbol"],
            field_group_keys=["primary"],
            is_primary=True,
            anchor={
                "anchor_kind": "sentence",
                "locator_quality": "normalized_quote",
                "supports_decision": "supports",
                "sentence_text": "BETA1 was highlighted in the reported assay.",
                "snippet_text": "BETA1 was highlighted in the reported assay.",
                "page_number": 2,
                "section_title": "Results",
                "chunk_ids": ["beta-chunk-1"],
            },
            warnings=[],
        ),
        CurationEvidenceRecord(
            candidate_id=candidate_gamma_id,
            source=CurationEvidenceSource.EXTRACTED,
            field_keys=["disease_term"],
            field_group_keys=["primary"],
            is_primary=True,
            anchor={
                "anchor_kind": "page",
                "locator_quality": "page_only",
                "supports_decision": "supports",
            },
            warnings=[],
        ),
    ]
    test_db.add_all(evidence_records)

    validation_snapshots = [
        CurationValidationSnapshot(
            scope=CurationValidationScope.SESSION,
            session_id=session_alpha_id,
            adapter_key="disease",
            state=CurationValidationSnapshotState.PENDING,
            field_results={},
            summary={
                "state": "pending",
                "counts": {
                    "validated": 0,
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
            requested_at=datetime(2026, 3, 1, 10, 30, tzinfo=timezone.utc),
        ),
        CurationValidationSnapshot(
            scope=CurationValidationScope.SESSION,
            session_id=session_beta_id,
            adapter_key="gene",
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
                "last_validated_at": "2026-03-05T14:30:00Z",
            },
            warnings=[],
            requested_at=datetime(2026, 3, 5, 14, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 3, 5, 14, 30, tzinfo=timezone.utc),
        ),
        CurationValidationSnapshot(
            scope=CurationValidationScope.SESSION,
            session_id=session_gamma_id,
            adapter_key="disease",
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
                "last_validated_at": "2026-03-10T10:30:00Z",
            },
            warnings=[],
            requested_at=datetime(2026, 3, 10, 10, 0, tzinfo=timezone.utc),
            completed_at=datetime(2026, 3, 10, 10, 30, tzinfo=timezone.utc),
        ),
    ]
    test_db.add_all(validation_snapshots)

    submissions = [
        CurationSubmissionRecord(
            session_id=session_beta_id,
            adapter_key="gene",
            mode=SubmissionMode.PREVIEW,
            target_key="review_export_bundle",
            status=CurationSubmissionStatus.PREVIEW_READY,
            readiness=[
                {
                    "candidate_id": str(candidate_beta_id),
                    "ready": True,
                    "blocking_reasons": [],
                    "warnings": [],
                }
            ],
            payload={"ok": True},
            requested_at=datetime(2026, 3, 5, 15, 5, tzinfo=timezone.utc),
            completed_at=datetime(2026, 3, 5, 15, 6, tzinfo=timezone.utc),
        )
    ]
    test_db.add_all(submissions)
    test_db.commit()

    yield {
        "inventory_tag": inventory_tag,
        "session_alpha_id": str(session_alpha_id),
        "session_beta_id": str(session_beta_id),
        "session_gamma_id": str(session_gamma_id),
        "session_delta_id": str(session_delta_id),
        "candidate_alpha_id": str(candidate_alpha_id),
        "candidate_beta_id": str(candidate_beta_id),
        "candidate_gamma_id": str(candidate_gamma_id),
        "candidate_delta_id": str(candidate_delta_id),
        "draft_alpha_id": str(drafts[0].id),
        "draft_beta_id": str(drafts[1].id),
        "draft_gamma_id": str(drafts[2].id),
        "current_user_auth_sub": current_user_auth_sub,
        "other_user_auth_sub": other_user_auth_sub,
    }

    test_db.query(SessionActionLogModel).filter(
        SessionActionLogModel.session_id.in_([session_alpha_id, session_beta_id, session_gamma_id, session_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationSubmissionRecord).filter(
        CurationSubmissionRecord.session_id.in_([session_alpha_id, session_beta_id, session_gamma_id, session_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationValidationSnapshot).filter(
        CurationValidationSnapshot.session_id.in_([session_alpha_id, session_beta_id, session_gamma_id, session_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationEvidenceRecord).filter(
        CurationEvidenceRecord.candidate_id.in_([candidate_alpha_id, candidate_beta_id, candidate_gamma_id, candidate_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationDraft).filter(
        CurationDraft.candidate_id.in_([candidate_alpha_id, candidate_beta_id, candidate_gamma_id, candidate_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationCandidate).filter(
        CurationCandidate.id.in_([candidate_alpha_id, candidate_beta_id, candidate_gamma_id, candidate_delta_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationExtractionResultRecord).filter(
        CurationExtractionResultRecord.id.in_([extraction_alpha_id, extraction_beta_id, extraction_gamma_id])
    ).delete(synchronize_session=False)
    test_db.query(CurationReviewSession).filter(
        CurationReviewSession.id.in_([session_alpha_id, session_beta_id, session_gamma_id, session_delta_id])
    ).delete(synchronize_session=False)
    test_db.commit()


def test_list_review_sessions_supports_filters_sorting_and_pagination(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        "/api/curation-workspace/sessions",
        params={
            "prepared_from": "2026-03-01T00:00:00Z",
            "prepared_to": "2026-03-15T00:00:00Z",
            "sort_by": "prepared_at",
            "sort_direction": "asc",
            "page": 1,
            "page_size": 1,
            "group_by_flow_run": "true",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert [session["session_id"] for session in payload["sessions"]] == [
        seeded_review_sessions["session_alpha_id"]
    ]
    # The list is the caller's own sessions only.
    assert payload["page_info"] == {
        "page": 1,
        "page_size": 1,
        "total_items": 3,
        "total_pages": 3,
        "has_next_page": True,
        "has_previous_page": False,
    }
    assert {group["flow_run_id"] for group in payload["flow_run_groups"]} == {
        "flow-alpha",
        "flow-beta",
    }

    filtered_response = client.get(
        "/api/curation-workspace/sessions",
        params={
            "status": "in_progress",
            "adapter_key": "gene",
            "flow_run_id": "flow-alpha",
            "sort_by": "last_worked_at",
            "sort_direction": "desc",
        },
    )
    assert filtered_response.status_code == 200, filtered_response.text
    filtered_payload = filtered_response.json()
    assert [session["session_id"] for session in filtered_payload["sessions"]] == [
        seeded_review_sessions["session_beta_id"]
    ]


def test_list_review_sessions_returns_only_sessions_the_caller_created(
    client: TestClient,
    seeded_review_sessions,
):
    # Scope the exact inventory while retaining other tests' immutable history.
    params = {
        "tag": seeded_review_sessions["inventory_tag"],
        "sort_by": "prepared_at",
        "sort_direction": "asc",
    }
    response = client.get("/api/curation-workspace/sessions", params=params)
    assert response.status_code == 200, response.text
    payload = response.json()

    assert "inventory_scope" not in payload["applied_filters"]
    # Delta was created by another curator.
    assert [session["session_id"] for session in payload["sessions"]] == [
        seeded_review_sessions["session_alpha_id"],
        seeded_review_sessions["session_beta_id"],
        seeded_review_sessions["session_gamma_id"],
    ]
    assert payload["page_info"]["total_items"] == 3


def test_another_curators_session_is_hidden_on_every_kind_of_route(
    client: TestClient,
    seeded_review_sessions,
):
    hidden_session_id = seeded_review_sessions["session_delta_id"]
    hidden_candidate_id = seeded_review_sessions["candidate_delta_id"]
    responses = [
        client.get(f"/api/curation-workspace/sessions/{hidden_session_id}"),
        client.get(
            f"/api/curation-workspace/sessions/{hidden_session_id}",
            params={"include_workspace": "true"},
        ),
        client.patch(
            f"/api/curation-workspace/sessions/{hidden_session_id}",
            json={"session_id": hidden_session_id, "notes": "taken over"},
        ),
        client.post(
            f"/api/curation-workspace/candidates/{hidden_candidate_id}/decision",
            json={
                "session_id": hidden_session_id,
                "candidate_id": hidden_candidate_id,
                "action": "accept",
            },
        ),
        client.post(f"/api/curation-workspace/sessions/{hidden_session_id}/bulk-accept",
                    json={"expected_updated_at": {hidden_candidate_id: "2026-03-02T10:05:00Z"}}),
        client.get(f"/api/curation-workspace/candidates/{hidden_candidate_id}/review-operation"),
        client.get(
            "/api/curation-workspace/sessions/next",
            params={"current_session_id": hidden_session_id},
        ),
    ]
    for response in responses:
        assert response.status_code == 404, response.text
        assert "test_cw_creator" not in response.text

    unknown_id = str(uuid4())
    unknown = client.get(f"/api/curation-workspace/sessions/{unknown_id}")
    assert unknown.json() == {"detail": f"Curation review session {unknown_id} not found"}
    assert responses[0].json() == {"detail": f"Curation review session {hidden_session_id} not found"}


def test_session_patch_rejects_curator_reassignment(
    client: TestClient,
    seeded_review_sessions,
):
    session_id = seeded_review_sessions["session_alpha_id"]
    response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "curator_id": seeded_review_sessions["other_user_auth_sub"],
        },
    )

    assert response.status_code == 422, response.text
    assert client.get(f"/api/curation-workspace/sessions/{session_id}").status_code == 200


def test_get_review_flow_runs_returns_filtered_group_summaries(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        "/api/curation-workspace/flow-runs",
        params={
            "status": "submitted",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["applied_filters"]["statuses"] == ["submitted"]
    assert payload["flow_runs"] == [
        {
            "flow_run_id": "flow-beta",
            "display_label": "flow-beta",
            "session_count": 1,
            "reviewed_count": 1,
            "pending_count": 0,
            "submitted_count": 1,
            "last_activity_at": "2026-03-11T09:00:00Z",
        }
    ]


def test_get_review_flow_run_sessions_returns_paginated_group_members(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        "/api/curation-workspace/flow-runs/flow-alpha/sessions",
        params={
            "page": 1,
            "page_size": 1,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["flow_run"] == {
        "flow_run_id": "flow-alpha",
        "display_label": "flow-alpha",
        "session_count": 2,
        "reviewed_count": 1,
        "pending_count": 1,
        "submitted_count": 0,
        "last_activity_at": "2026-03-05T15:00:00Z",
    }
    assert [session["session_id"] for session in payload["sessions"]] == [
        seeded_review_sessions["session_beta_id"]
    ]
    assert payload["page_info"] == {
        "page": 1,
        "page_size": 1,
        "total_items": 2,
        "total_pages": 2,
        "has_next_page": True,
        "has_previous_page": False,
    }


def test_get_review_session_returns_detail_payload(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        f"/api/curation-workspace/sessions/{seeded_review_sessions['session_beta_id']}"
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["session_id"] == seeded_review_sessions["session_beta_id"]
    assert payload["document"]["title"] == "Beta_gene paper"
    assert payload["document"]["page_count"] == 4
    assert payload["created_by"]["actor_id"] == seeded_review_sessions["current_user_auth_sub"]
    assert "assigned_curator" not in payload
    assert payload["extraction_results"][0]["adapter_key"] == "gene"
    assert payload["latest_submission"]["status"] == "preview_ready"
    assert payload["latest_submission"]["payload"]["payload_json"] == {"ok": True}


def test_get_review_session_include_workspace_returns_hydrated_workspace_payload(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        f"/api/curation-workspace/sessions/{seeded_review_sessions['session_beta_id']}",
        params={"include_workspace": "true"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["workspace"]["session"]["session_id"] == seeded_review_sessions["session_beta_id"]
    assert payload["workspace"]["session"]["document"]["title"] == "Beta_gene paper"
    assert payload["workspace"]["session"]["document"]["page_count"] == 4
    assert payload["workspace"]["active_candidate_id"] is not None
    assert payload["workspace"]["queue_context"] is None
    assert payload["workspace"]["saved_view_context"] is None
    assert payload["workspace"]["action_log"] == []
    assert payload["workspace"]["submission_history"][0]["status"] == "preview_ready"
    assert payload["workspace"]["entity_tags"][0]["tag_id"] == payload["workspace"]["active_candidate_id"]
    assert payload["workspace"]["entity_tags"][0]["entity_name"] == "BETA1"
    assert payload["workspace"]["entity_tags"][0]["entity_type"] == "ATP:0000005"
    assert payload["workspace"]["entity_tags"][0]["source"] == "ai"

    candidate = payload["workspace"]["candidates"][0]
    assert candidate["candidate_id"] == payload["workspace"]["active_candidate_id"]
    assert candidate["display_label"] == "Beta gene candidate"
    assert candidate["draft"]["title"] == "Beta draft"
    assert candidate["draft"]["fields"][0]["field_key"] == "gene_symbol"
    assert candidate["evidence_anchors"][0]["anchor"]["locator_quality"] == "normalized_quote"
    assert candidate["evidence_summary"]["quality_counts"]["normalized_quote"] == 1


def test_list_review_sessions_search_escapes_like_wildcards(
    client: TestClient,
    seeded_review_sessions,
):
    percent_response = client.get(
        "/api/curation-workspace/sessions",
        params={"search": "100%"},
    )
    assert percent_response.status_code == 200, percent_response.text
    assert [session["session_id"] for session in percent_response.json()["sessions"]] == [
        seeded_review_sessions["session_alpha_id"]
    ]

    underscore_response = client.get(
        "/api/curation-workspace/sessions",
        params={"search": "Beta_gene"},
    )
    assert underscore_response.status_code == 200, underscore_response.text
    assert [session["session_id"] for session in underscore_response.json()["sessions"]] == [
        seeded_review_sessions["session_beta_id"]
    ]


def test_list_review_sessions_supports_adapter_sorting(
    client: TestClient,
    seeded_review_sessions,
):
    ascending_response = client.get(
        "/api/curation-workspace/sessions",
        params={
            "tag": seeded_review_sessions["inventory_tag"],
            "sort_by": "adapter",
            "sort_direction": "asc",
        },
    )
    assert ascending_response.status_code == 200, ascending_response.text
    assert [session["session_id"] for session in ascending_response.json()["sessions"]] == [
        seeded_review_sessions["session_gamma_id"],
        seeded_review_sessions["session_alpha_id"],
        seeded_review_sessions["session_beta_id"],
    ]

    descending_response = client.get(
        "/api/curation-workspace/sessions",
        params={
            "tag": seeded_review_sessions["inventory_tag"],
            "sort_by": "adapter",
            "sort_direction": "desc",
        },
    )
    assert descending_response.status_code == 200, descending_response.text
    assert [session["session_id"] for session in descending_response.json()["sessions"]] == [
        seeded_review_sessions["session_beta_id"],
        seeded_review_sessions["session_gamma_id"],
        seeded_review_sessions["session_alpha_id"],
    ]


def test_patch_review_session_updates_status_and_notes(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import CurationReviewSession
    from src.schemas.curation_workspace import CurationSessionStatus

    response = client.patch(
        f"/api/curation-workspace/sessions/{seeded_review_sessions['session_alpha_id']}",
        json={
            "session_id": seeded_review_sessions["session_alpha_id"],
            "status": "paused",
            "notes": "Paused for curator follow-up",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["session"]["status"] == "paused"
    assert payload["session"]["notes"] == "Paused for curator follow-up"
    assert payload["session"]["session_version"] == 2
    assert payload["session"]["paused_at"] is not None
    assert payload["action_log_entry"]["action_type"] == "session_status_updated"
    assert payload["action_log_entry"]["new_session_status"] == "paused"

    refreshed = test_db.get(
        CurationReviewSession,
        UUID(seeded_review_sessions["session_alpha_id"]),
    )
    assert refreshed is not None
    assert refreshed.status == CurationSessionStatus.PAUSED
    assert refreshed.notes == "Paused for curator follow-up"


def test_patch_review_session_rejects_stale_expected_session_version(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import CurationReviewSession

    session_id = seeded_review_sessions["session_alpha_id"]
    latest_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "intent_owner": "browser-a",
            "intent_generation": 2,
            "current_candidate_id": seeded_review_sessions["candidate_alpha_id"],
        },
    )
    assert latest_response.status_code == 200, latest_response.text
    assert latest_response.json()["session"]["session_version"] == 2

    response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "notes": "This stale mutation must not commit",
        },
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "Session version mismatch: expected 1, found 2"
    test_db.expire_all()
    refreshed = test_db.get(CurationReviewSession, UUID(session_id))
    assert refreshed is not None
    assert refreshed.notes != "This stale mutation must not commit"


def test_patch_review_session_rejects_late_older_candidate_intent(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import CurationReviewSession

    session_id = seeded_review_sessions["session_alpha_id"]
    older_generation = 1_780_000_000_000_001
    latest_generation = older_generation + 1
    latest_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "intent_owner": "browser-a",
            "intent_generation": latest_generation,
            "current_candidate_id": seeded_review_sessions["candidate_alpha_id"],
        },
    )
    assert latest_response.status_code == 200, latest_response.text

    stale_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "intent_owner": "browser-a",
            "intent_generation": older_generation,
            "current_candidate_id": None,
        },
    )
    assert stale_response.status_code == 409

    test_db.expire_all()
    refreshed = test_db.get(CurationReviewSession, UUID(session_id))
    assert refreshed is not None
    assert str(refreshed.current_candidate_id) == seeded_review_sessions["candidate_alpha_id"]
    assert refreshed.current_candidate_intent_owner == "browser-a"
    assert refreshed.current_candidate_intent_generation == latest_generation


def test_newer_candidate_intent_supersedes_first_server_commit(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import CurationReviewSession

    session_id = seeded_review_sessions["session_alpha_id"]
    first_generation = 1_780_000_000_000_001
    latest_generation = first_generation + 1
    first_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "intent_owner": "browser-a",
            "intent_generation": first_generation,
            "current_candidate_id": None,
        },
    )
    assert first_response.status_code == 200, first_response.text
    assert first_response.json()["session"]["session_version"] == 2

    latest_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}",
        json={
            "session_id": session_id,
            "expected_session_version": 1,
            "intent_owner": "browser-a",
            "intent_generation": latest_generation,
            "current_candidate_id": seeded_review_sessions["candidate_alpha_id"],
        },
    )
    assert latest_response.status_code == 200, latest_response.text
    assert latest_response.json()["session"]["session_version"] == 3

    test_db.expire_all()
    refreshed = test_db.get(CurationReviewSession, UUID(session_id))
    assert refreshed is not None
    assert str(refreshed.current_candidate_id) == seeded_review_sessions["candidate_alpha_id"]
    assert refreshed.current_candidate_intent_generation == latest_generation


def test_post_candidate_decision_updates_status_and_writes_action_log(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import (
        CurationActionLogEntry as SessionActionLogModel,
        CurationCandidate,
    )
    from src.schemas.curation_workspace import CurationCandidateStatus

    response = client.post(
        f"/api/curation-workspace/candidates/{seeded_review_sessions['candidate_alpha_id']}/decision",
        json={
            "session_id": seeded_review_sessions["session_alpha_id"],
            "candidate_id": seeded_review_sessions["candidate_alpha_id"],
            "action": "accept",
            "advance_queue": True,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["candidate"]["status"] == "accepted"
    assert payload["session"]["status"] == "in_progress"
    assert payload["next_candidate_id"] is None
    assert payload["action_log_entry"]["action_type"] == "candidate_accepted"
    assert payload["action_log_entry"]["previous_candidate_status"] == "pending"
    assert payload["action_log_entry"]["new_candidate_status"] == "accepted"

    refreshed_candidate = test_db.get(
        CurationCandidate,
        UUID(seeded_review_sessions["candidate_alpha_id"]),
    )
    assert refreshed_candidate is not None
    assert refreshed_candidate.status == CurationCandidateStatus.ACCEPTED

    action_logs = (
        test_db.query(SessionActionLogModel)
        .filter(SessionActionLogModel.session_id == UUID(seeded_review_sessions["session_alpha_id"]))
        .order_by(SessionActionLogModel.occurred_at.asc())
        .all()
    )

    assert len(action_logs) == 1
    assert action_logs[0].action_type.value == "candidate_accepted"


def test_bulk_accept_conflict_rolls_back_then_confirmed_batch_matches_reload(
    client, seeded_review_sessions, test_db, monkeypatch,
):
    from unittest.mock import Mock
    from src.lib.curation_workspace import session_mutation_service
    from src.lib.curation_workspace.models import CurationCandidate
    from src.schemas.curation_workspace import CurationCandidateStatus

    session_id = seeded_review_sessions["session_beta_id"]
    first = test_db.get(CurationCandidate, UUID(seeded_review_sessions["candidate_beta_id"]))
    second = test_db.get(CurationCandidate, UUID(seeded_review_sessions["candidate_alpha_id"]))
    first.status = CurationCandidateStatus.PENDING
    second.session_id = first.session_id
    second.order = 1
    test_db.commit()

    path = f"/api/curation-workspace/sessions/{session_id}"

    def workspace():
        response = client.get(path, params={"include_workspace": "true"})
        assert response.status_code == 200, response.text
        return response.json()["workspace"]

    before = workspace()
    timestamps = {item["candidate_id"]: item["updated_at"] for item in before["candidates"]}
    second_id = str(second.id)
    for conflict_id in (second_id, str(uuid4())):
        response = client.post(path + "/bulk-accept", json={"expected_updated_at": {
            str(first.id): timestamps[str(first.id)], conflict_id: "2020-01-01T00:00:00Z",
        }})
        assert response.status_code == 409, response.text
        assert conflict_id in response.json()["detail"]
        assert workspace() == before

    load = Mock(wraps=session_mutation_service._load_sessions_by_ids)
    monkeypatch.setattr(session_mutation_service, "_load_sessions_by_ids", load)
    response = client.post(path + "/bulk-accept", json={"expected_updated_at": timestamps})
    assert response.status_code == 200, response.text
    load.assert_called_once()
    saved = response.json()
    assert saved["session"]["session_version"] == before["session"]["session_version"] + 1
    assert saved["session"]["progress"]["accepted_candidates"] == 2
    assert [row["candidate_id"] for row in saved["action_log"]] == list(timestamps)
    assert [tag["decision"] for tag in saved["entity_tags"]] == ["accepted"]
    assert workspace() == {**before, **saved, "action_log": before["action_log"] + saved["action_log"]}

    before = workspace()
    first_id = str(first.id)
    decision = client.post(f"/api/curation-workspace/candidates/{first_id}/decision", json={
        "session_id": session_id, "candidate_id": first_id, "action": "reject", "advance_queue": False,
    })
    assert decision.status_code == 200, decision.text
    saved = decision.json()
    assert saved["entity_tag"]["decision"] == "rejected"
    assert workspace() == {
        **before, "session": saved["session"], "active_candidate_id": first_id,
        "candidates": [saved["candidate"], before["candidates"][1]],
        "entity_tags": [saved["entity_tag"]],
        "action_log": [*before["action_log"], saved["action_log_entry"]],
    }


def test_delete_review_candidate_removes_candidate_children_and_invalidates_session_validation(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import (
        CurationActionLogEntry as SessionActionLogModel,
        CurationCandidate,
        CurationDraft,
        CurationEvidenceRecord,
        CurationReviewSession,
        CurationValidationSnapshot,
    )
    from src.schemas.curation_workspace import (
        CurationActionType,
        CurationActorType,
        CurationValidationScope,
        CurationValidationSnapshotState,
    )

    candidate_alpha_uuid = UUID(seeded_review_sessions["candidate_alpha_id"])
    session_alpha_uuid = UUID(seeded_review_sessions["session_alpha_id"])
    draft_alpha_uuid = UUID(seeded_review_sessions["draft_alpha_id"])
    now = datetime(2026, 3, 1, 11, 30, tzinfo=timezone.utc)

    test_db.add_all([
        CurationValidationSnapshot(
            scope=CurationValidationScope.CANDIDATE,
            session_id=session_alpha_uuid,
            candidate_id=candidate_alpha_uuid,
            adapter_key="disease",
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
        SessionActionLogModel(
            session_id=session_alpha_uuid,
            candidate_id=candidate_alpha_uuid,
            draft_id=draft_alpha_uuid,
            action_type=CurationActionType.CANDIDATE_UPDATED,
            actor_type=CurationActorType.USER,
            actor={"actor_id": client.current_user_auth_sub, "display_name": "Curator One"},
            occurred_at=now,
            changed_field_keys=["disease_term"],
            message="Fixture candidate update",
        ),
    ])
    test_db.commit()

    response = client.delete(
        f"/api/curation-workspace/sessions/{seeded_review_sessions['session_alpha_id']}/candidates/{seeded_review_sessions['candidate_alpha_id']}",
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["deleted_candidate_id"] == seeded_review_sessions["candidate_alpha_id"]
    assert payload["session"]["current_candidate_id"] is None
    assert payload["session"]["progress"] == {
        "total_candidates": 0,
        "reviewed_candidates": 0,
        "pending_candidates": 0,
        "accepted_candidates": 0,
        "rejected_candidates": 0,
        "manual_candidates": 0,
        "hidden_candidates": 0,
    }
    assert payload["session"]["validation"] is None
    assert payload["action_log_entry"]["action_type"] == "candidate_deleted"
    assert payload["action_log_entry"]["candidate_id"] is None
    assert payload["action_log_entry"]["metadata"]["deleted_candidate_id"] == (
        seeded_review_sessions["candidate_alpha_id"]
    )

    assert test_db.get(CurationCandidate, candidate_alpha_uuid) is None
    assert test_db.get(CurationDraft, draft_alpha_uuid) is None

    evidence_rows = (
        test_db.query(CurationEvidenceRecord)
        .filter(CurationEvidenceRecord.candidate_id == candidate_alpha_uuid)
        .all()
    )
    assert evidence_rows == []

    validation_rows = (
        test_db.query(CurationValidationSnapshot)
        .filter(CurationValidationSnapshot.session_id == session_alpha_uuid)
        .all()
    )
    assert validation_rows == []

    action_logs = (
        test_db.query(SessionActionLogModel)
        .filter(SessionActionLogModel.session_id == session_alpha_uuid)
        .order_by(SessionActionLogModel.occurred_at.asc())
        .all()
    )
    assert len(action_logs) == 1
    assert action_logs[0].action_type.value == "candidate_deleted"

    refreshed_session = test_db.get(CurationReviewSession, session_alpha_uuid)
    assert refreshed_session is not None
    assert refreshed_session.current_candidate_id is None
    assert refreshed_session.total_candidates == 0


def test_get_review_session_stats_returns_aggregate_counts(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get("/api/curation-workspace/sessions/stats",
        params={"tag": seeded_review_sessions["inventory_tag"]})
    assert response.status_code == 200, response.text
    payload = response.json()
    stats = payload["stats"]

    assert "inventory_scope" not in payload["applied_filters"]
    assert stats["total_sessions"] == 3
    assert stats["adapter_count"] == 2
    assert stats["new_sessions"] == 1
    assert stats["in_progress_sessions"] == 1
    assert stats["ready_for_submission_sessions"] == 0
    assert stats["paused_sessions"] == 0
    assert stats["submitted_sessions"] == 1
    assert stats["rejected_sessions"] == 0
    assert "assigned_to_current_user" not in stats and "assigned_to_others" not in stats
    assert stats["submitted_last_7_days"] == 1


def test_get_next_review_session_returns_queue_navigation_context(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.get(
        "/api/curation-workspace/sessions/next",
        params={
            "current_session_id": seeded_review_sessions["session_alpha_id"],
            "sort_by": "prepared_at",
            "sort_direction": "asc",
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["session"]["session_id"] == seeded_review_sessions["session_beta_id"]
    assert payload["queue_context"] == {
        "filters": {
            "statuses": [],
            "adapter_keys": [],
            "tags": [],
            "flow_run_id": None,
            "origin_session_id": None,
            "document_id": None,
            "search": None,
            "prepared_between": None,
            "last_worked_between": None,
            "saved_view_id": None,
        },
        "sort_by": "prepared_at",
        "sort_direction": "asc",
        "position": 2,
        "total_sessions": 3,
        "previous_session_id": seeded_review_sessions["session_alpha_id"],
        "next_session_id": seeded_review_sessions["session_gamma_id"],
    }


def test_patch_review_candidate_draft_revalidates_changed_fields(
    client: TestClient,
    seeded_review_sessions,
):
    response = client.patch(
        (
            "/api/curation-workspace/sessions/"
            f"{seeded_review_sessions['session_beta_id']}/candidates/"
            f"{seeded_review_sessions['candidate_beta_id']}/draft"
        ),
        json={
            "session_id": seeded_review_sessions["session_beta_id"],
            "candidate_id": seeded_review_sessions["candidate_beta_id"],
            "draft_id": seeded_review_sessions["draft_beta_id"],
            "expected_version": 2,
            "field_changes": [
                {
                    "field_key": "gene_symbol",
                    "value": "BETA2",
                }
            ],
            "autosave": True,
        },
    )
    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["draft"]["version"] == 3
    assert payload["draft"]["fields"][0]["value"] == "BETA2"
    assert payload["draft"]["fields"][0]["dirty"] is True
    assert payload["draft"]["fields"][0]["stale_validation"] is False
    assert payload["draft"]["fields"][0]["validation_result"]["status"] == "overridden"
    assert payload["validation_snapshot"]["scope"] == "candidate"
    assert payload["validation_snapshot"]["field_results"]["gene_symbol"]["status"] == "overridden"
    assert payload["candidate"]["validation"]["counts"]["overridden"] == 1
    assert payload["action_log_entry"]["action_type"] == "candidate_updated"








def test_post_submission_retry_reuses_original_submission_attempt(
    client: TestClient,
    seeded_review_sessions,
    test_db,
    monkeypatch,
):
    from src.lib.curation_workspace import session_service
    from src.lib.curation_workspace.export_adapters import JsonBundleExportAdapter
    from src.lib.curation_workspace.models import CurationSubmissionRecord
    from src.lib.curation_workspace.submission_adapters import NoOpSubmissionAdapter
    from src.schemas.curation_workspace import (
        CurationActionType,
        CurationSubmissionStatus,
        SubmissionMode,
    )

    original_submission_id = _seed_submission_record(
        test_db,
        session_id=seeded_review_sessions["session_beta_id"],
        adapter_key="gene",
        candidate_id=seeded_review_sessions["candidate_beta_id"],
        status=CurationSubmissionStatus.FAILED,
    )
    _patch_submission_transport_adapter(
        monkeypatch,
        lambda _target_key: NoOpSubmissionAdapter(target_key="review_export_bundle"),
    )
    _patch_export_adapter(
        monkeypatch,
        JsonBundleExportAdapter(adapter_key="gene"),
    )

    response = client.post(
        (
            "/api/curation-workspace/sessions/"
            f"{seeded_review_sessions['session_beta_id']}/submissions/{original_submission_id}/retry"
        ),
        json={
            "submission_id": original_submission_id,
            "reason": "Retry after transient submission transport failure.",
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["submission"]["submission_id"] == original_submission_id
    assert payload["submission"]["status"] == "accepted"
    assert payload["submission"]["target_key"] == "review_export_bundle"
    assert payload["submission"]["payload"]["candidate_ids"] == [
        seeded_review_sessions["candidate_beta_id"]
    ]
    assert payload["action_log_entry"]["action_type"] == "submission_retried"
    assert payload["action_log_entry"]["metadata"]["original_submission_id"] == original_submission_id

    original_record = test_db.get(CurationSubmissionRecord, UUID(original_submission_id))
    assert original_record is not None
    assert original_record.status == CurationSubmissionStatus.ACCEPTED

    retried_record = test_db.get(
        CurationSubmissionRecord,
        UUID(payload["submission"]["submission_id"]),
    )
    assert retried_record is not None
    assert retried_record.status == CurationSubmissionStatus.ACCEPTED
    assert retried_record.adapter_key == "gene"

    direct_submit_rows = (
        test_db.query(CurationSubmissionRecord)
        .filter(CurationSubmissionRecord.session_id == UUID(seeded_review_sessions["session_beta_id"]))
        .filter(CurationSubmissionRecord.mode == SubmissionMode.DIRECT_SUBMIT)
        .order_by(CurationSubmissionRecord.requested_at.asc())
        .all()
    )
    assert len(direct_submit_rows) == 1
    assert str(direct_submit_rows[0].id) == original_submission_id
    assert direct_submit_rows[0].status == CurationSubmissionStatus.ACCEPTED

    action_log_rows = (
        test_db.query(session_service.SessionActionLogModel)
        .filter(
            session_service.SessionActionLogModel.session_id
            == UUID(seeded_review_sessions["session_beta_id"])
        )
        .filter(
            session_service.SessionActionLogModel.action_type
            == CurationActionType.SUBMISSION_RETRIED
        )
        .all()
    )
    assert len(action_log_rows) == 1


def test_reused_submission_key_rejects_changed_draft_intent(
    client: TestClient,
    seeded_review_sessions,
    test_db,
    monkeypatch,
):
    from src.lib.curation_workspace.export_adapters import JsonBundleExportAdapter
    from src.lib.curation_workspace.models import CurationDraft, CurationSubmissionRecord
    from src.lib.curation_workspace.submission_adapters import SubmissionTransportAdapter

    class CountingAdapter(SubmissionTransportAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="counting_submission",
                supported_target_keys=("review_export_bundle",),
            )
            self.submit_calls = 0

        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            self.submit_calls += 1
            return {"status": "accepted", "external_reference": "target:one"}

        def _reconcile(self, *, payload, idempotency_key, auth_context=None):
            raise AssertionError("A terminal accepted submission is not reconciled")

    adapter = CountingAdapter()
    _patch_submission_transport_adapter(monkeypatch, lambda _target_key: adapter)
    _patch_export_adapter(monkeypatch, JsonBundleExportAdapter(adapter_key="gene"))
    session_id = seeded_review_sessions["session_beta_id"]
    request_json = {
        "session_id": session_id,
        "idempotency_key": str(uuid4()),
        "candidate_ids": [seeded_review_sessions["candidate_beta_id"]],
        "target_key": "review_export_bundle",
    }

    first_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submit",
        json=request_json,
    )
    assert first_response.status_code == 200, first_response.text
    persisted_attempt = (
        test_db.query(CurationSubmissionRecord)
        .filter(CurationSubmissionRecord.idempotency_key == request_json["idempotency_key"])
        .one()
    )
    assert persisted_attempt.payload is not None
    assert len(persisted_attempt.payload["intent_fingerprint"]) == 64

    draft = test_db.get(CurationDraft, UUID(seeded_review_sessions["draft_beta_id"]))
    assert draft is not None
    changed_fields = [dict(field) for field in draft.fields]
    changed_fields[0]["value"] = "BETA2"
    draft.fields = changed_fields
    draft.version += 1
    test_db.add(draft)
    test_db.commit()

    second_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submit",
        json=request_json,
    )

    assert second_response.status_code == 409, second_response.text
    assert second_response.json()["detail"] == (
        "Idempotency key is already bound to a different submission intent"
    )
    assert adapter.submit_calls == 1
    assert (
        test_db.query(CurationSubmissionRecord)
        .filter(CurationSubmissionRecord.idempotency_key == request_json["idempotency_key"])
        .count()
        == 1
    )


def test_concurrent_duplicate_submission_requests_invoke_mutation_once(
    client: TestClient,
    seeded_review_sessions,
    monkeypatch,
):
    from src.lib.curation_workspace.export_adapters import JsonBundleExportAdapter
    from src.lib.curation_workspace.submission_adapters import SubmissionTransportAdapter
    from src.models.sql.database import SessionLocal, get_db

    class CoordinatedAdapter(SubmissionTransportAdapter):
        def __init__(self) -> None:
            super().__init__(
                transport_key="coordinated_submission",
                supported_target_keys=("review_export_bundle",),
            )
            self.submit_calls = 0
            self.reconcile_calls = 0
            self._lock = Lock()
            self._reconcile_started = Event()

        def _submit(self, *, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
            with self._lock:
                self.submit_calls += 1
            self._reconcile_started.wait(timeout=5)
            return {"status": "accepted", "external_reference": "target:one"}

        def _reconcile(self, *, payload, idempotency_key, auth_context=None):
            with self._lock:
                self.reconcile_calls += 1
            self._reconcile_started.set()
            return {"status": "accepted", "external_reference": "target:one"}

    adapter = CoordinatedAdapter()
    _patch_submission_transport_adapter(monkeypatch, lambda _target_key: adapter)
    _patch_export_adapter(monkeypatch, JsonBundleExportAdapter(adapter_key="gene"))

    app = client.app
    previous_override = app.dependency_overrides[get_db]

    def _independent_db_session():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _independent_db_session
    session_id = seeded_review_sessions["session_beta_id"]
    request_json = {
        "session_id": session_id,
        "idempotency_key": str(uuid4()),
        "candidate_ids": [seeded_review_sessions["candidate_beta_id"]],
        "target_key": "review_export_bundle",
    }

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = list(
                executor.map(
                    lambda _index: client.post(
                        f"/api/curation-workspace/sessions/{session_id}/submit",
                        json=request_json,
                    ),
                    range(2),
                )
            )
    finally:
        app.dependency_overrides[get_db] = previous_override

    assert [response.status_code for response in responses] == [200, 200]
    submission_ids = {
        response.json()["submission"]["submission_id"] for response in responses
    }
    assert len(submission_ids) == 1
    assert all(
        [event["state"] for event in response.json()["submission"]["attempt_state_history"]]
        == ["pending", "sending", "succeeded"]
        for response in responses
    )
    assert adapter.submit_calls == 1
    assert adapter.reconcile_calls == 1


def test_get_submission_history_returns_single_submission_record(
    client: TestClient,
    seeded_review_sessions,
    test_db,
):
    from src.lib.curation_workspace.models import CurationSubmissionRecord
    from src.schemas.curation_workspace import CurationSubmissionStatus

    submission_id = _seed_submission_record(
        test_db,
        session_id=seeded_review_sessions["session_beta_id"],
        adapter_key="gene",
        candidate_id=seeded_review_sessions["candidate_beta_id"],
        status=CurationSubmissionStatus.FAILED,
    )

    response = client.get(
        (
            "/api/curation-workspace/sessions/"
            f"{seeded_review_sessions['session_beta_id']}/submissions/{submission_id}"
        )
    )

    assert response.status_code == 200, response.text
    payload = response.json()

    assert payload["submission"]["submission_id"] == submission_id
    assert payload["submission"]["session_id"] == seeded_review_sessions["session_beta_id"]
    assert payload["submission"]["status"] == "failed"
    assert payload["submission"]["payload"]["candidate_ids"] == [
        seeded_review_sessions["candidate_beta_id"]
    ]
    assert payload["submission"]["response_message"] == "Initial submission failed."

    persisted_submission = test_db.get(CurationSubmissionRecord, UUID(submission_id))
    assert persisted_submission is not None
