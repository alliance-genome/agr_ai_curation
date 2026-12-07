"""Shared helpers for evidence pipeline integration tests."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient

from conftest import MOCK_USERS
from src.lib.openai_agents.event_types import INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
from tests.chat_api_test_support import patch_chat_impl
from tests.fixtures.evidence.harness import (
    DEFAULT_FIXTURE_NAME,
    build_domain_envelope_extraction_payload,
    build_expected_sse_records,
    load_evidence_fixture,
)
from tests.pdf_document_test_support import new_paper


def _hash(document_id: UUID) -> str:
    hex_value = document_id.hex
    return f"{hex_value}{hex_value}"


@pytest.fixture
def evidence_fixture(request) -> dict[str, object]:
    fixture_name = getattr(request, "param", DEFAULT_FIXTURE_NAME)
    return load_evidence_fixture(str(fixture_name))


@pytest.fixture
def client(test_db, get_auth_mock, monkeypatch):
    """Create an isolated app client with auth and DB overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY", "test-key"))
    monkeypatch.setenv("GROQ_API_KEY", os.getenv("GROQ_API_KEY", "test-key"))
    monkeypatch.setenv("LLM_PROVIDER_STRICT_MODE", "false")

    get_auth_mock.set_user("curator1")

    from main import create_app
    from src.api.auth import _get_user_from_cookie_impl
    from src.models.sql.chat_message import ChatMessage
    from src.models.sql.chat_session import ChatSession
    from src.models.sql.database import Base
    from src.models.sql.database import get_db
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument, PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.user import User

    app = create_app()

    def override_get_db():
        yield test_db

    Base.metadata.create_all(
        bind=test_db.get_bind(),
        tables=[
            User.__table__,
            PDFDocument.__table__,
            PDFDocumentFile.__table__,
            PdfProcessingJob.__table__,
            DocumentReferenceLink.__table__,
            ChatSession.__table__,
            ChatMessage.__table__,
        ],
    )
    test_db.query(ChatMessage).delete(synchronize_session=False)
    test_db.query(ChatSession).delete(synchronize_session=False)
    test_db.commit()

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[_get_user_from_cookie_impl] = get_auth_mock.get_user
    try:
        test_client = TestClient(app)
        test_client.current_user_auth_sub = MOCK_USERS["curator1"]["sub"]
        yield test_client
    finally:
        test_db.query(ChatMessage).delete(synchronize_session=False)
        test_db.query(ChatSession).delete(synchronize_session=False)
        test_db.commit()
        app.dependency_overrides.clear()


@pytest.fixture
def evidence_integration_context(client: TestClient, evidence_fixture, test_db):
    """Seed a document and curation workspace tables for evidence integration tests."""
    from src.lib.curation_workspace.models import (
        CurationActionLogEntry as SessionActionLogModel,
        CurationCandidate,
        CurationDraft,
        CurationEvidenceRecord,
        CurationExtractionResultRecord,
        CurationReviewSession,
        CurationSubmissionRecord,
        CurationValidationSnapshot,
        DomainEnvelopeHistory,
        DomainEnvelopeModel,
        DomainEnvelopeObject,
        DomainEnvelopeProjectionIndex,
        DomainValidationFinding,
    )
    from src.models.sql.database import Base
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument, PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.user import User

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
            DomainEnvelopeObject.__table__,
            DomainValidationFinding.__table__,
            DomainEnvelopeHistory.__table__,
            DomainEnvelopeProjectionIndex.__table__,
            CurationCandidate.__table__,
            CurationEvidenceRecord.__table__,
            CurationDraft.__table__,
            CurationValidationSnapshot.__table__,
            CurationSubmissionRecord.__table__,
            SessionActionLogModel.__table__,
        ],
    )

    current_user_auth_sub = client.current_user_auth_sub
    document_id = uuid4()
    file_hash = _hash(document_id)
    paper = evidence_fixture["paper"]

    owner = User(
        auth_sub=current_user_auth_sub,
        email="curator1@alliancegenome.org",
        display_name="Curator One",
        is_active=True,
    )
    test_db.add(owner)
    test_db.flush()
    test_db.add(
        new_paper(
            id=document_id,
            user_id=owner.id,
            filename=str(paper["filename"]),
            title=str(paper["title"]),
            file_path=f"{document_id}/{paper['filename']}",
            file_hash=file_hash,
            file_size=4096,
            page_count=6,
            upload_timestamp=datetime.now(timezone.utc),
            last_accessed=datetime.now(timezone.utc),
            status="processed",
        )
    )
    test_db.commit()

    yield {
        "document_id": str(document_id),
        "current_user_auth_sub": current_user_auth_sub,
        "paper": paper,
    }

    session_ids = [
        row[0]
        for row in (
            test_db.query(CurationReviewSession.id)
            .filter(CurationReviewSession.document_id == document_id)
            .all()
        )
    ]
    candidate_ids = (
        [
            row[0]
            for row in (
                test_db.query(CurationCandidate.id)
                .filter(CurationCandidate.session_id.in_(session_ids))
                .all()
            )
        ]
        if session_ids
        else []
    )

    if session_ids:
        test_db.query(SessionActionLogModel).filter(
            SessionActionLogModel.session_id.in_(session_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationSubmissionRecord).filter(
            CurationSubmissionRecord.session_id.in_(session_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationValidationSnapshot).filter(
            CurationValidationSnapshot.session_id.in_(session_ids)
        ).delete(synchronize_session=False)

    if candidate_ids:
        test_db.query(CurationEvidenceRecord).filter(
            CurationEvidenceRecord.candidate_id.in_(candidate_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationDraft).filter(
            CurationDraft.candidate_id.in_(candidate_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationCandidate).filter(
            CurationCandidate.id.in_(candidate_ids)
        ).delete(synchronize_session=False)

    envelope_ids = [
        row[0]
        for row in (
            test_db.query(DomainEnvelopeModel.envelope_id)
            .filter(DomainEnvelopeModel.document_id == document_id)
            .all()
        )
    ]
    if envelope_ids:
        test_db.query(DomainEnvelopeProjectionIndex).filter(
            DomainEnvelopeProjectionIndex.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeHistory).filter(
            DomainEnvelopeHistory.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainValidationFinding).filter(
            DomainValidationFinding.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeObject).filter(
            DomainEnvelopeObject.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeModel).filter(
            DomainEnvelopeModel.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)

    if session_ids:
        test_db.query(CurationReviewSession).filter(
            CurationReviewSession.id.in_(session_ids)
        ).delete(synchronize_session=False)

    test_db.query(CurationExtractionResultRecord).filter(
        CurationExtractionResultRecord.document_id == document_id
    ).delete(synchronize_session=False)
    test_db.query(PDFDocument).filter(PDFDocument.id == document_id).delete(synchronize_session=False)
    test_db.query(User).filter(User.auth_sub == current_user_auth_sub).delete(synchronize_session=False)
    test_db.commit()


def collect_sse_events(response) -> list[dict[str, object]]:
    events: list[dict[str, object]] = []
    for line in response.iter_lines():
        if not line:
            continue
        if isinstance(line, bytes):
            line = line.decode("utf-8")
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def configure_chat_stream_mocks(
    monkeypatch,
    *,
    document_id: str,
    filename: str,
    tool_agent_map: dict[str, str],
    run_agent_streamed,
):
    from src.api import chat_common, chat_stream

    chat_modules = (chat_common, chat_stream)

    patch_chat_impl(monkeypatch, chat_modules, "set_current_session_id", lambda _session_id: None)
    patch_chat_impl(monkeypatch, chat_modules, "set_current_user_id", lambda _user_id: None)
    patch_chat_impl(
        monkeypatch,
        chat_modules,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": document_id, "filename": filename}),
    )
    patch_chat_impl(monkeypatch, chat_modules, "get_groups_from_provider_groups", lambda _groups: [])
    patch_chat_impl(monkeypatch, chat_modules, "get_supervisor_tool_agent_map", lambda _active_groups=None: dict(tool_agent_map))

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    patch_chat_impl(monkeypatch, chat_modules, "register_active_stream", _register_active_stream)
    patch_chat_impl(monkeypatch, chat_modules, "unregister_active_stream", _unregister_active_stream)
    patch_chat_impl(monkeypatch, chat_modules, "clear_cancel_signal", _clear_cancel_signal)
    patch_chat_impl(monkeypatch, chat_modules, "check_cancel_signal", _check_cancel_signal)
    patch_chat_impl(monkeypatch, chat_modules, "run_agent_streamed", run_agent_streamed)


def make_fixture_runner(evidence_fixture: dict[str, object]):
    extraction = evidence_fixture["extraction"]
    assert isinstance(extraction, dict)
    expected_sse_records = build_expected_sse_records(evidence_fixture)
    extraction_payload = build_domain_envelope_extraction_payload(evidence_fixture)

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-evidence-fixture"}}
        for evidence_record in expected_sse_records:
            tool_output = {
                "status": "verified",
                "verified_quote": evidence_record["verified_quote"],
                "chunk_id": evidence_record["chunk_id"],
                "page": evidence_record["page"],
                "section": evidence_record["section"],
            }
            subsection = evidence_record.get("subsection")
            if subsection:
                tool_output["subsection"] = subsection
            figure_reference = evidence_record.get("figure_reference")
            if figure_reference:
                tool_output["figure_reference"] = figure_reference
            evidence_record_id = evidence_record.get("evidence_record_id")
            if evidence_record_id:
                tool_output["evidence_record_id"] = evidence_record_id
            source_span_ids = evidence_record.get("source_span_ids")
            if source_span_ids:
                tool_output["source_span_ids"] = source_span_ids

            tool_input = {
                "entity": evidence_record["entity"],
            }
            if source_span_ids:
                chunk_indexes = {chunk["id"]: chunk["chunk_index"] for chunk in evidence_fixture["chunks"]}
                from agr_ai_curation_runtime.evidence_spans import parse_evidence_span_id
                tool_input["selections"] = [
                    {"chunk_index": chunk_indexes[parsed.chunk_id], "span_index": parsed.span_index}
                    for parsed in map(parse_evidence_span_id, source_span_ids)
                ]
                tool_output["selections"] = tool_input["selections"]

            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "record_evidence"},
                "internal": {
                    "tool_input": tool_input,
                    "tool_output": json.dumps(tool_output),
                },
            }

        yield {
            "type": INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": extraction["tool_name"]},
            "internal": {
                "tool_output": json.dumps(extraction_payload),
            },
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": extraction["tool_name"]},
            "internal": {
                "tool_output": json.dumps(extraction_payload),
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "fixture complete"}}

    return _run_agent_streamed
