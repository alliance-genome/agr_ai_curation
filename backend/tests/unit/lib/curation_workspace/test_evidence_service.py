"""Unit tests for curation workspace evidence write services."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.api import curation_workspace as api
from src.api.auth import _get_user_from_cookie_impl
from src.lib.curation_workspace import evidence_service as module
from src.lib.curation_workspace.session_service import PreparedEvidenceRecordInput
from src.lib.curation_workspace.models import (
    CurationSessionAgentRevision,
    CurationActionLogEntry as SessionActionLogModel,
    CurationCandidate as CandidateModel,
    CurationDraft as DraftModel,
    CurationEvidenceRecord as EvidenceRecordModel,
    CurationExtractionResultRecord as ExtractionResultModel,
    CurationReviewSession as ReviewSessionModel,
    CurationSubmissionRecord as SubmissionModel,
    CurationValidationSnapshot as ValidationSnapshotModel,
)
from src.models.sql.database import Base, get_db
from src.models.sql.user import User
from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
from src.models.sql.pdf_document import PDFDocumentFile
from src.models.sql.pdf_processing_job import PdfProcessingJob
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationEvidenceRecomputeRequest,
    CurationEvidenceResolveRequest,
    CurationEvidenceSource,
    CurationExtractionSourceKind,
    CurationManualEvidenceCreateRequest,
    CurationSessionStatus,
    EvidenceAnchor,
    EvidenceAnchorKind,
    EvidenceLocatorQuality,
    EvidenceSupportsDecision,
)
from tests.pdf_document_test_support import new_paper


@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


TEST_TABLES = [
    User.__table__,
    PDFDocument.__table__,
    PDFDocumentFile.__table__,
    PdfProcessingJob.__table__,
    DocumentReferenceLink.__table__,
    ReviewSessionModel.__table__,
    CurationSessionAgentRevision.__table__,
    ExtractionResultModel.__table__,
    CandidateModel.__table__,
    EvidenceRecordModel.__table__,
    DraftModel.__table__,
    SubmissionModel.__table__,
    ValidationSnapshotModel.__table__,
    SessionActionLogModel.__table__,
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


def _now() -> datetime:
    return datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc)


def _anchor(
    *,
    snippet_text: str = "Example quote.",
    locator_quality: EvidenceLocatorQuality = EvidenceLocatorQuality.EXACT_QUOTE,
    page_number: int | None = 2,
) -> EvidenceAnchor:
    return EvidenceAnchor(
        anchor_kind=EvidenceAnchorKind.SNIPPET,
        locator_quality=locator_quality,
        supports_decision=EvidenceSupportsDecision.SUPPORTS,
        snippet_text=snippet_text,
        sentence_text=snippet_text,
        normalized_text=None,
        viewer_search_text=None,
        page_number=page_number,
        page_label=None,
        section_title="Results" if page_number is not None else None,
        subsection_title=None,
        figure_reference=None,
        table_reference=None,
        chunk_ids=[],
    )


def _create_document(db_session) -> PDFDocument:
    now = _now()
    document = new_paper(
        id=uuid4(),
        user_id=1,
        filename="paper.pdf",
        title="Paper Title",
        file_path=f"/tmp/{uuid4()}.pdf",
        file_hash=uuid4().hex * 2,
        file_size=1024,
        page_count=5,
        upload_timestamp=now,
        last_accessed=now,
        status="completed",
        chunk_index_start=0,
        chunk_index_end=9,
        chunk_count=10,
    )
    db_session.add(document)
    db_session.commit()
    return document


def _create_extraction_result(
    db_session,
    *,
    document_id: UUID,
    user_id: str = "owner-1",
) -> ExtractionResultModel:
    record = ExtractionResultModel(
        id=uuid4(),
        document_id=document_id,
        adapter_key="reference_adapter",
        agent_key="curation_prep",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id="chat-session-1",
        trace_id="trace-1",
        flow_run_id="flow-1",
        user_id=user_id,
        candidate_count=1,
        conversation_summary="Prep summary.",
        payload_json={"candidates": []},
        extraction_metadata={},
        created_at=_now(),
    )
    db_session.add(record)
    db_session.commit()
    return record


def _create_session(
    db_session,
    *,
    document_id: UUID,
    total_candidates: int,
) -> ReviewSessionModel:
    now = _now()
    session = ReviewSessionModel(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="reference_adapter",
        profile_key="primary",
        document_id=document_id,
        flow_run_id="flow-1",
        created_by_id="curator-1",
        session_version=1,
        notes="Evidence review in progress.",
        tags=[],
        total_candidates=total_candidates,
        reviewed_candidates=0,
        pending_candidates=total_candidates,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session)
    db_session.commit()
    return session


def _create_candidate(
    db_session,
    *,
    session: ReviewSessionModel,
    extraction_result_id: UUID | None,
    source: CurationCandidateSource,
    order: int,
    field_key: str = "gene.symbol",
) -> tuple[CandidateModel, DraftModel]:
    now = _now()
    candidate = CandidateModel(
        id=uuid4(),
        session_id=session.id,
        source=source,
        status=CurationCandidateStatus.PENDING,
        order=order,
        adapter_key="reference_adapter",
        profile_key="primary",
        display_label=f"Candidate {order + 1}",
        secondary_label=None,
        conversation_summary="Candidate summary.",
        extraction_result_id=extraction_result_id,
        normalized_payload={"gene": {"symbol": f"GENE{order + 1}"}},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()

    draft = DraftModel(
        id=uuid4(),
        candidate_id=candidate.id,
        adapter_key=candidate.adapter_key,
        version=1,
        title=f"Draft {order + 1}",
        summary=None,
        fields=[
            {
                "field_key": field_key,
                "label": "Gene Symbol",
                "value": f"GENE{order + 1}",
                "seed_value": f"GENE{order + 1}",
                "field_type": "string",
                "group_key": "gene",
                "group_label": "Gene",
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
    db_session.add(draft)
    db_session.commit()
    return candidate, draft


def _add_evidence(
    db_session,
    *,
    candidate: CandidateModel,
    draft: DraftModel,
    source: CurationEvidenceSource,
    field_key: str = "gene.symbol",
    is_primary: bool = True,
    anchor: EvidenceAnchor | None = None,
    source_file_id: UUID | None,
) -> EvidenceRecordModel:
    now = _now()
    evidence = EvidenceRecordModel(
        id=uuid4(),
        candidate_id=candidate.id,
        source=source,
        field_keys=[field_key],
        field_group_keys=[],
        is_primary=is_primary,
        anchor=(anchor or _anchor()).model_dump(mode="json"),
        source_file_id=source_file_id,
        warnings=[],
        created_at=now,
        updated_at=now,
    )
    db_session.add(evidence)
    db_session.flush()

    draft.fields = [
        {
            **field_payload,
            "evidence_anchor_ids": [str(evidence.id)]
            if field_payload.get("field_key") == field_key
            else list(field_payload.get("evidence_anchor_ids") or []),
        }
        for field_payload in draft.fields
    ]
    draft.updated_at = now
    db_session.add(draft)
    db_session.commit()
    return evidence


def test_create_manual_evidence_flushes_record_updates_draft_and_logs_action(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, _draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=extraction_result.id,
        source=CurationCandidateSource.EXTRACTED,
        order=0,
    )

    commit_calls = 0

    def _commit_spy():
        nonlocal commit_calls
        commit_calls += 1

    monkeypatch.setattr(db_session, "commit", _commit_spy)

    response = module.create_manual_evidence(
        CurationManualEvidenceCreateRequest(
            session_id=str(session.id),
            candidate_id=str(candidate.id),
            field_keys=["gene.symbol"],
            field_group_keys=["gene"],
            anchor=_anchor(snippet_text="Manual curator quote."),
            file_id=str(document.main_file.id),
            is_primary=True,
        ),
        actor_claims={"sub": "curator-1", "email": "curator-1@example.org"},
        db=db_session,
    )

    assert response.evidence_record.source is CurationEvidenceSource.MANUAL
    assert response.candidate.candidate_id == str(candidate.id)
    assert response.candidate.evidence_summary is not None
    assert response.candidate.evidence_summary.total_anchor_count == 1
    assert response.candidate.draft.fields[0].evidence_anchor_ids == [
        response.evidence_record.anchor_id
    ]
    assert response.action_log_entry.action_type is CurationActionType.EVIDENCE_MANUAL_ADDED
    assert response.action_log_entry.evidence_anchor_ids == [response.evidence_record.anchor_id]

    stored_evidence = db_session.scalars(select(EvidenceRecordModel)).one()
    assert stored_evidence.source is CurationEvidenceSource.MANUAL
    assert stored_evidence.source_file_id == document.main_file.id
    assert response.evidence_record.file_id == str(document.main_file.id)
    stored_action = db_session.scalars(select(SessionActionLogModel)).one()
    assert stored_action.action_type is CurationActionType.EVIDENCE_MANUAL_ADDED
    assert commit_calls == 0


@pytest.fixture
def shared_evidence(db_session, monkeypatch):
    document = _create_document(db_session)
    supplement = PDFDocumentFile(
        role="supplement", display_name="Table.pdf", status="ready", tab_order=1,
        display_mode="local_pdf", page_count=2, file_path="owner/Table.pdf",
        file_hash=uuid4().hex * 2, file_size=1024, added_at=_now(),
        chunk_index_start=10, chunk_index_end=11, chunk_count=2,
    )
    document.files.append(supplement)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, draft = _create_candidate(
        db_session, session=session, extraction_result_id=None,
        source=CurationCandidateSource.MANUAL, order=0,
    )
    independent = _add_evidence(
        db_session, candidate=candidate, draft=draft, source=CurationEvidenceSource.MANUAL,
        source_file_id=document.main_file.id, is_primary=False,
    )
    shared = _add_evidence(
        db_session, candidate=candidate, draft=draft, source=CurationEvidenceSource.MANUAL,
        source_file_id=document.main_file.id, anchor=_anchor(snippet_text="Shared quote."),
    )
    shared.created_at = _now() + timedelta(seconds=1)
    shared.field_keys = ["gene.symbol", "gene.name"]
    shared.field_group_keys = ["gene"]
    shared.warnings = ["Original warning"]
    symbol = draft.fields[0]
    draft.fields = [
        {**symbol, "evidence_anchor_ids": [str(shared.id), str(independent.id)]},
        {
            **symbol,
            "field_key": "gene.name",
            "label": "Name",
            "order": 1,
            "evidence_anchor_ids": [str(shared.id)],
        },
    ]
    db_session.commit()
    monkeypatch.setattr(
        module, "_resolve_anchor_against_document",
        lambda *args, **kwargs: (kwargs["anchor"], ["Replacement warning"]),
    )
    request = CurationEvidenceResolveRequest(
        session_id=str(session.id), candidate_id=str(candidate.id), field_key="gene.symbol",
        file_id=str(supplement.id), anchor=_anchor(snippet_text="Replacement quote."),
        replace_existing=True,
    )
    return request, shared, independent, draft


def _stored_evidence_state(db_session):
    # Read all columns directly from SQLite, including timestamps and JSON links.
    return {
        model: {row.id: row for row in db_session.execute(select(model.__table__))}
        for model in (ReviewSessionModel, CandidateModel, DraftModel, EvidenceRecordModel)
    }


@pytest.mark.parametrize("link", ["all", "field", "draft", "group"])
def test_resolve_rejects_shared_replacement_without_writes(db_session, shared_evidence, link):
    request, shared, independent, draft = shared_evidence
    if link in ("draft", "group"):
        shared.field_keys = ["gene.symbol"]
    if link in ("field", "draft"):
        shared.field_group_keys = []
    if link in ("field", "group"):
        draft.fields = [draft.fields[0], {**draft.fields[1], "evidence_anchor_ids": []}]
    if link == "field":
        # Without a primary, the oldest matching record is the replacement target.
        shared.is_primary = False
        shared.created_at = independent.created_at - timedelta(seconds=1)
    db_session.commit()
    db_session.expire_all()
    before = _stored_evidence_state(db_session)
    for _ in range(2):
        with pytest.raises(HTTPException) as exc:
            module.resolve_evidence(request, current_user_id="curator-1", db=db_session)
        assert exc.value.status_code == 409
        # Commit deliberately so a route rollback cannot hide partial service writes.
        db_session.commit()
        db_session.expire_all()
        assert _stored_evidence_state(db_session) == before


def test_resolve_replaces_only_selected_single_field_match(db_session, shared_evidence):
    request, shared, independent, draft = shared_evidence
    shared.is_primary = False
    independent.is_primary = True
    independent.field_group_keys = ["symbol_only"]
    draft.fields = [{**draft.fields[0], "group_key": "symbol_only"}, draft.fields[1]]
    db_session.commit()
    db_session.expire_all()
    before = _stored_evidence_state(db_session)

    result = module.resolve_evidence(request, current_user_id="curator-1", db=db_session)
    db_session.commit()
    db_session.expire_all()

    assert result.evidence_record.anchor_id == str(independent.id)
    assert independent.anchor["snippet_text"] == "Replacement quote."
    assert str(independent.source_file_id) == request.file_id
    after = _stored_evidence_state(db_session)
    assert after[DraftModel] == before[DraftModel]
    assert after[EvidenceRecordModel][shared.id] == before[EvidenceRecordModel][shared.id]


@pytest.mark.parametrize("missing_match", [False, True], ids=["default-add", "replace-no-match"])
def test_resolve_adds_without_overwriting_shared_evidence(db_session, shared_evidence, missing_match):
    request, shared, independent, draft = shared_evidence
    payload = request.model_dump(exclude={"replace_existing"})
    if missing_match:
        draft.fields = [
            *draft.fields,
            {**draft.fields[0], "field_key": "other", "order": 2, "evidence_anchor_ids": []},
        ]
        payload.update(field_key="other", replace_existing=True)
    db_session.commit()
    # Keep the seed timestamps in UTC alongside the new row until the write.
    # SQLite drops timezone information on reload.
    before = _stored_evidence_state(db_session)[EvidenceRecordModel]
    sibling = draft.fields[1]
    result = module.resolve_evidence(
        CurationEvidenceResolveRequest(**payload), current_user_id="curator-1", db=db_session,
    )
    db_session.commit()
    db_session.expire_all()
    added = result.evidence_record
    rows = _stored_evidence_state(db_session)[EvidenceRecordModel]
    new_row = rows.pop(UUID(added.anchor_id))
    assert new_row.anchor["snippet_text"] == "Replacement quote."
    assert rows == before
    assert added.is_primary is missing_match
    previous_ids = [] if missing_match else [str(shared.id), str(independent.id)]
    assert draft.fields[2 if missing_match else 0]["evidence_anchor_ids"] == [*previous_ids, added.anchor_id]
    assert draft.fields[1] == sibling


def test_resolve_route_rejects_shared_replacement_only_after_access_and_validation(
    db_session, shared_evidence, monkeypatch,
):
    request, *_ = shared_evidence
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[_get_user_from_cookie_impl] = lambda: {"sub": "curator-1"}
    monkeypatch.setattr(api, "provision_user_async", AsyncMock())
    url = "/api/curation-workspace/evidence/resolve"
    payload = request.model_dump(mode="json")
    before = _stored_evidence_state(db_session)
    with TestClient(app) as client:
        for invalid in ({"field_key": None}, {"field_key": "unknown"}, {"file_id": str(uuid4())}):
            assert client.post(url, json={**payload, **invalid}).status_code == 400
        response = client.post(url, json=payload)
        assert response.status_code == 409
        assert response.json()["detail"] == {
            "code": "shared_evidence",
            "message": "Another field uses this evidence. Set replace_existing to false to add evidence separately.",
        }
        app.dependency_overrides[_get_user_from_cookie_impl] = lambda: {"sub": "curator-2"}
        hidden = client.post(url, json=payload)
        assert hidden.status_code == 404
        assert hidden.json() == {"detail": f"Curation review session {request.session_id} not found"}
    assert _stored_evidence_state(db_session) == before


def test_resolve_evidence_replaces_matching_record_in_place(db_session, monkeypatch):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=extraction_result.id,
        source=CurationCandidateSource.EXTRACTED,
        order=0,
    )
    existing_evidence = _add_evidence(
        db_session,
        candidate=candidate,
        draft=draft,
        source=CurationEvidenceSource.EXTRACTED,
        anchor=_anchor(snippet_text="Original extracted quote."),
        source_file_id=document.main_file.id,
    )

    monkeypatch.setattr(
        module,
        "_resolve_anchor_against_document",
        lambda *_args, **_kwargs: (
            _anchor(
                snippet_text="Resolved replacement quote.",
                locator_quality=EvidenceLocatorQuality.NORMALIZED_QUOTE,
            ),
            ["resolved against refreshed PDFX markdown"],
        ),
    )

    response = module.resolve_evidence(
        CurationEvidenceResolveRequest(
            session_id=str(session.id),
            candidate_id=str(candidate.id),
            field_key="gene.symbol",
            anchor=_anchor(snippet_text="Resolve me."),
            file_id=str(document.main_file.id),
            replace_existing=True,
        ),
        current_user_id="curator-1",
        db=db_session,
    )

    assert response.evidence_record.anchor_id == str(existing_evidence.id)
    assert response.evidence_record.source is CurationEvidenceSource.RECOMPUTED
    assert response.evidence_record.anchor.locator_quality is EvidenceLocatorQuality.NORMALIZED_QUOTE
    assert response.evidence_record.warnings == ["resolved against refreshed PDFX markdown"]
    assert response.candidate.draft.fields[0].evidence_anchor_ids == [str(existing_evidence.id)]
    assert db_session.scalars(select(SessionActionLogModel)).all() == []

    stored_evidence = db_session.get(EvidenceRecordModel, existing_evidence.id)
    assert stored_evidence is not None
    assert stored_evidence.source is CurationEvidenceSource.RECOMPUTED


def test_resolve_anchor_against_document_uses_public_resolver_surface(db_session, monkeypatch):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)

    def _resolve(self, candidate, *, normalized_candidate, context):
        assert candidate.adapter_key == "reference_adapter"
        assert set(candidate.model_dump(mode="json").keys()) == {
            "adapter_key",
            "envelope_id",
            "object_id",
            "envelope_revision",
            "payload",
            "evidence_records",
            "conversation_context_summary",
        }
        assert candidate.envelope_id is None
        assert candidate.object_id is None
        assert candidate.envelope_revision is None
        assert normalized_candidate.normalized_payload["gene"]["symbol"] == "Example quote."
        assert context.document_id == str(document.id)
        assert context.prep_extraction_result_id == str(extraction_result.id)
        return [
            PreparedEvidenceRecordInput(
                source=CurationEvidenceSource.RECOMPUTED,
                source_file_id=document.main_file.id,
                field_keys=["gene.symbol"],
                anchor=_anchor(
                    snippet_text="Resolved via public resolver API.",
                    locator_quality=EvidenceLocatorQuality.NORMALIZED_QUOTE,
                ).model_dump(mode="json"),
                warnings=["resolved via public resolver API"],
            )
        ]

    monkeypatch.setattr(module.DeterministicEvidenceAnchorResolver, "resolve", _resolve)

    resolved_anchor, warnings = module._resolve_anchor_against_document(
        db_session,
        document_id=str(document.id),
        file_row=document.main_file,
        anchor=_anchor(snippet_text="Example quote."),
        adapter_key="reference_adapter",
        field_path="gene.symbol",
        current_user_id="curator-1",
        prep_extraction_result_id=str(extraction_result.id),
    )

    assert resolved_anchor.locator_quality is EvidenceLocatorQuality.NORMALIZED_QUOTE
    assert resolved_anchor.snippet_text == "Resolved via public resolver API."
    assert warnings == ["resolved via public resolver API"]


def test_resolve_anchor_against_document_enriches_anchor_from_matching_chunk(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    resolver_cls = module.DeterministicEvidenceAnchorResolver

    class _ChunkBackedResolver(resolver_cls):
        def __init__(self, *args, **kwargs):
            assert kwargs.get("resolve_against_document") is True
            kwargs["chunk_loader"] = lambda _document_id, _user_id: [
                {
                    "id": "chunk-1",
                    "chunk_index": 0,
                    "content": "Introductory text. Example quote. Closing text.",
                    "page_number": 3,
                    "section_title": "Results",
                    "subsection": "Association",
                    "metadata": {},
                }
            ]
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(module, "DeterministicEvidenceAnchorResolver", _ChunkBackedResolver)

    resolved_anchor, warnings = module._resolve_anchor_against_document(
        db_session,
        document_id=str(document.id),
        file_row=document.main_file,
        anchor=_anchor(snippet_text="Example quote.", page_number=None),
        adapter_key="reference_adapter",
        field_path="gene.symbol",
        current_user_id="curator-1",
        prep_extraction_result_id=str(extraction_result.id),
    )

    assert resolved_anchor.locator_quality is EvidenceLocatorQuality.EXACT_QUOTE
    assert resolved_anchor.snippet_text == "Example quote."
    assert resolved_anchor.page_number == 3
    assert resolved_anchor.section_title == "Results"
    assert resolved_anchor.subsection_title == "Association"
    assert resolved_anchor.viewer_search_text == "Example quote."
    assert resolved_anchor.chunk_ids == ["chunk-1"]
    assert warnings == []


def test_recompute_evidence_updates_all_selected_records_including_manual(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    session = _create_session(db_session, document_id=document.id, total_candidates=2)
    extracted_candidate, extracted_draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=extraction_result.id,
        source=CurationCandidateSource.EXTRACTED,
        order=0,
    )
    manual_candidate, manual_draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=None,
        source=CurationCandidateSource.MANUAL,
        order=1,
    )
    extracted_evidence = _add_evidence(
        db_session,
        candidate=extracted_candidate,
        draft=extracted_draft,
        source=CurationEvidenceSource.EXTRACTED,
        anchor=_anchor(snippet_text="Extracted quote."),
        source_file_id=document.main_file.id,
    )
    manual_evidence = _add_evidence(
        db_session,
        candidate=manual_candidate,
        draft=manual_draft,
        source=CurationEvidenceSource.MANUAL,
        anchor=_anchor(snippet_text="Manual quote."),
        source_file_id=document.main_file.id,
    )

    monkeypatch.setattr(
        module,
        "_resolve_anchor_against_document",
        lambda *_args, **_kwargs: (
            _anchor(
                snippet_text="Recomputed quote.",
                locator_quality=EvidenceLocatorQuality.NORMALIZED_QUOTE,
            ),
            ["recomputed"],
        ),
    )

    response = module.recompute_evidence(
        CurationEvidenceRecomputeRequest(
            session_id=str(session.id),
            candidate_ids=[str(extracted_candidate.id), str(manual_candidate.id)],
            force=False,
        ),
        current_user_id="curator-1",
        actor_claims={"sub": "curator-1", "email": "curator-1@example.org"},
        db=db_session,
    )

    assert [record.anchor_id for record in response.updated_evidence_records] == [
        str(extracted_evidence.id),
        str(manual_evidence.id),
    ]
    assert all(
        record.source is CurationEvidenceSource.RECOMPUTED
        for record in response.updated_evidence_records
    )
    assert response.action_log_entry.action_type is CurationActionType.EVIDENCE_RECOMPUTED
    assert response.action_log_entry.metadata["updated_count"] == 2

    refreshed_extracted = db_session.get(EvidenceRecordModel, extracted_evidence.id)
    refreshed_manual = db_session.get(EvidenceRecordModel, manual_evidence.id)
    assert refreshed_extracted is not None
    assert refreshed_manual is not None
    assert refreshed_extracted.source is CurationEvidenceSource.RECOMPUTED
    assert refreshed_manual.source is CurationEvidenceSource.RECOMPUTED


def test_recompute_leaves_evidence_saved_before_files_were_recorded_unchanged(
    db_session,
    monkeypatch,
):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=extraction_result.id,
        source=CurationCandidateSource.EXTRACTED,
        order=0,
    )
    old_evidence = _add_evidence(
        db_session,
        candidate=candidate,
        draft=draft,
        source=CurationEvidenceSource.EXTRACTED,
        anchor=_anchor(snippet_text="Saved before 0.12.0."),
        source_file_id=None,
    )
    stored_before = dict(old_evidence.anchor)

    def _never_called(*_args, **_kwargs):
        raise AssertionError("evidence without a file is never resolved")

    monkeypatch.setattr(module, "_resolve_anchor_against_document", _never_called)

    response = module.recompute_evidence(
        CurationEvidenceRecomputeRequest(session_id=str(session.id), candidate_ids=[str(candidate.id)]),
        current_user_id="curator-1",
        actor_claims={"sub": "curator-1"},
        db=db_session,
    )

    assert response.updated_evidence_records == []
    assert [(item.anchor_id, item.code) for item in response.not_recomputed] == [
        (str(old_evidence.id), "saved_before_files_were_recorded")
    ]
    refreshed = db_session.get(EvidenceRecordModel, old_evidence.id)
    assert refreshed.source is CurationEvidenceSource.EXTRACTED
    assert refreshed.anchor == stored_before
    assert refreshed.source_file_id is None


def test_manual_evidence_refuses_a_file_of_another_paper(db_session):
    document = _create_document(db_session)
    other_document = _create_document(db_session)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, _draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=None,
        source=CurationCandidateSource.MANUAL,
        order=0,
    )

    for file_id in (str(other_document.main_file.id), "not-a-uuid"):
        with pytest.raises(HTTPException) as exc:
            module.create_manual_evidence(
                CurationManualEvidenceCreateRequest(
                    session_id=str(session.id),
                    candidate_id=str(candidate.id),
                    field_keys=["gene.symbol"],
                    anchor=_anchor(snippet_text="Manual curator quote."),
                    file_id=file_id,
                ),
                actor_claims={"sub": "curator-1"},
                db=db_session,
            )
        assert (exc.value.status_code, exc.value.detail) == (
            400,
            {"code": "file_not_in_paper", "message": "file_id is not a file of this paper"},
        )
    assert db_session.scalars(select(EvidenceRecordModel)).all() == []


def test_resolve_refuses_a_file_without_pieces_yet(db_session):
    document = _create_document(db_session)
    document.main_file.chunk_index_start = None
    document.main_file.chunk_index_end = None
    document.main_file.chunk_count = None
    db_session.commit()
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, _draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=None,
        source=CurationCandidateSource.MANUAL,
        order=0,
    )

    with pytest.raises(HTTPException) as exc:
        module.resolve_evidence(
            CurationEvidenceResolveRequest(
                session_id=str(session.id),
                candidate_id=str(candidate.id),
                field_key="gene.symbol",
                anchor=_anchor(snippet_text="Resolve me."),
                file_id=str(document.main_file.id),
            ),
            current_user_id="curator-1",
            db=db_session,
        )

    assert (exc.value.status_code, exc.value.detail) == (
        409,
        {"code": "file_has_no_text", "message": "This file has no text to search yet"},
    )


@pytest.mark.parametrize("file_status", ["pending", "failed"])
def test_evidence_refuses_a_file_that_is_not_ready(db_session, file_status):
    document = _create_document(db_session)
    document.main_file.status = file_status
    db_session.commit()
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, _draft = _create_candidate(
        db_session,
        session=session,
        extraction_result_id=None,
        source=CurationCandidateSource.MANUAL,
        order=0,
    )

    with pytest.raises(HTTPException) as exc:
        module.create_manual_evidence(
            CurationManualEvidenceCreateRequest(
                session_id=str(session.id),
                candidate_id=str(candidate.id),
                field_keys=["gene.symbol"],
                anchor=_anchor(snippet_text="Manual curator quote."),
                file_id=str(document.main_file.id),
            ),
            actor_claims={"sub": "curator-1"},
            db=db_session,
        )

    assert (exc.value.status_code, exc.value.detail) == (
        409,
        {"code": "file_not_ready", "message": "This file is not ready"},
    )
    assert db_session.scalars(select(EvidenceRecordModel)).all() == []


@pytest.mark.parametrize("source_markdown_path, page", [(None, 3), ("owner/source_markdown/paper.md", None)],
                         ids=["upload read by the extraction service", "main paper imported from converted text"])
def test_resolve_and_recompute_take_a_stored_page_only_from_a_file_with_real_pages(
    db_session, monkeypatch, source_markdown_path, page,
):
    # ALL-1460: through the service of POST /curation-workspace/evidence/resolve and
    # /recompute with the real resolver; only the stored pieces are a stand-in.
    from src.lib.curation_workspace import evidence_resolver

    document = _create_document(db_session)
    document.main_file.source_markdown_path = source_markdown_path
    db_session.commit()
    extraction_result = _create_extraction_result(db_session, document_id=document.id)
    session = _create_session(db_session, document_id=document.id, total_candidates=1)
    candidate, draft = _create_candidate(
        db_session, session=session, extraction_result_id=extraction_result.id,
        source=CurationCandidateSource.EXTRACTED, order=0,
    )
    existing = _add_evidence(
        db_session, candidate=candidate, draft=draft, source=CurationEvidenceSource.EXTRACTED,
        anchor=_anchor(snippet_text="Example quote.", page_number=None),
        source_file_id=document.main_file.id,
    )
    monkeypatch.setattr(evidence_resolver, "_default_chunk_loader", lambda _document_id, _user_id: [{
        "id": "chunk-1", "chunk_index": 0, "content": "Introductory text. Example quote. Closing text.",
        "page_number": 3, "section_title": "Results", "metadata": {},
    }])

    resolved = module.resolve_evidence(
        CurationEvidenceResolveRequest(
            session_id=str(session.id), candidate_id=str(candidate.id), field_key="gene.symbol",
            anchor=_anchor(snippet_text="Example quote.", page_number=None),
            file_id=str(document.main_file.id), replace_existing=True,
        ),
        current_user_id="curator-1", db=db_session,
    )
    recomputed = module.recompute_evidence(
        CurationEvidenceRecomputeRequest(session_id=str(session.id), candidate_ids=[str(candidate.id)], force=True),
        current_user_id="curator-1", actor_claims={"sub": "curator-1"}, db=db_session,
    )

    assert resolved.evidence_record.anchor_id == str(existing.id)
    assert resolved.evidence_record.anchor.page_number == page
    assert [record.anchor.page_number for record in recomputed.updated_evidence_records] == [page]
