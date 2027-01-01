"""Unit tests for curation workspace bootstrap selection helpers."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.lib.curation_workspace import bootstrap_service as module
from src.lib.curation_workspace.models import CurationExtractionResultRecord as ExtractionResultModel
from src.models.sql.database import Base
from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
from src.models.sql.pdf_document import PDFDocumentFile
from src.models.sql.pdf_processing_job import PdfProcessingJob
from src.schemas.curation_prep import CurationPrepChatRunResponse
from src.schemas.curation_workspace import (
    CurationDocumentBootstrapRequest,
    CurationExtractionSourceKind,
)
from tests.pdf_document_test_support import new_paper


@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


TEST_TABLES = [
    PDFDocument.__table__,
    PDFDocumentFile.__table__,
    PdfProcessingJob.__table__,
    DocumentReferenceLink.__table__,
    ExtractionResultModel.__table__,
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


def _create_document(db_session) -> PDFDocument:
    now = datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc)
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
    flow_run_id: str | None,
    origin_session_id: str | None,
    created_at: datetime,
    adapter_key: str = "reference_adapter",
) -> ExtractionResultModel:
    record = ExtractionResultModel(
        id=uuid4(),
        document_id=document_id,
        adapter_key=adapter_key,
        agent_key="curation_prep",
        source_kind=CurationExtractionSourceKind.CHAT,
        origin_session_id=origin_session_id,
        trace_id=f"trace-{flow_run_id or origin_session_id or 'none'}",
        flow_run_id=flow_run_id,
        user_id="user-1",
        candidate_count=1,
        conversation_summary="Prep summary.",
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
        extraction_metadata={"final_run_metadata": {"model_name": "gpt-5.4-mini"}},
        created_at=created_at,
    )
    db_session.add(record)
    db_session.commit()
    return record


def test_select_bootstrap_extraction_result_honors_flow_run_id(db_session):
    document = _create_document(db_session)
    older_matching = _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-2",
        origin_session_id="chat-session-2",
        created_at=datetime(2026, 3, 21, 15, 31, tzinfo=timezone.utc),
    )

    selected = module._select_bootstrap_extraction_result(
        db_session,
        document_id=str(document.id),
        request=CurationDocumentBootstrapRequest(flow_run_id="flow-1"),
        current_user_id="user-1",
    )

    assert selected.id == older_matching.id


def test_select_bootstrap_extraction_result_honors_origin_session_id(db_session):
    document = _create_document(db_session)
    older_matching = _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-2",
        created_at=datetime(2026, 3, 21, 15, 31, tzinfo=timezone.utc),
    )

    selected = module._select_bootstrap_extraction_result(
        db_session,
        document_id=str(document.id),
        request=CurationDocumentBootstrapRequest(origin_session_id="chat-session-1"),
        current_user_id="user-1",
    )

    assert selected.id == older_matching.id


def test_select_bootstrap_extraction_result_rejects_ambiguous_multi_adapter_scope(db_session):
    document = _create_document(db_session)
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id=None,
        origin_session_id=None,
        adapter_key="gene",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id=None,
        origin_session_id=None,
        adapter_key="disease",
        created_at=datetime(2026, 3, 21, 15, 31, tzinfo=timezone.utc),
    )

    with pytest.raises(module.HTTPException) as exc:
        module._select_bootstrap_extraction_result(
            db_session,
            document_id=str(document.id),
            request=CurationDocumentBootstrapRequest(),
            current_user_id="user-1",
        )

    assert exc.value.status_code == 409
    assert "Multiple prepared curation sessions are available" in exc.value.detail


def test_get_document_bootstrap_availability_returns_true_when_matching_result_exists(db_session):
    document = _create_document(db_session)
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )

    availability = module.get_document_bootstrap_availability(
        str(document.id),
        CurationDocumentBootstrapRequest(flow_run_id="flow-1"),
        current_user_id="user-1",
        db=db_session,
    )

    assert availability.eligible is True


def test_get_document_bootstrap_availability_returns_false_when_no_matching_result_exists(db_session):
    document = _create_document(db_session)
    _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )

    availability = module.get_document_bootstrap_availability(
        str(document.id),
        CurationDocumentBootstrapRequest(flow_run_id="flow-missing"),
        current_user_id="user-1",
        db=db_session,
    )

    assert availability.eligible is False


def test_get_document_bootstrap_availability_returns_true_for_scoped_flow_result(monkeypatch):
    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "_list_flow_bootstrap_extraction_results",
        lambda *args, **kwargs: [SimpleNamespace(adapter_key="allele")],
    )

    availability = module.get_document_bootstrap_availability(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            flow_run_id="flow-1",
            adapter_key="allele",
        ),
        current_user_id="user-1",
        db=object(),
    )

    assert availability.eligible is True


def test_get_document_bootstrap_availability_returns_true_when_chat_prep_can_run(monkeypatch):
    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())

    def _fake_select_bootstrap_extraction_result(db, *, document_id, request, current_user_id):
        raise module.HTTPException(status_code=404, detail="missing")

    captured: dict[str, object] = {}

    def _fake_validate_chat_curation_prep_request(*, session_id, user_id, db, requested_adapter_keys):
        captured["session_id"] = session_id
        captured["user_id"] = user_id
        captured["db"] = db
        captured["requested_adapter_keys"] = list(requested_adapter_keys)
        return (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="document-1", flow_run_id="flow-1"),
                ]
            ),
            ["gene"],
        )

    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        _fake_select_bootstrap_extraction_result,
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        _fake_validate_chat_curation_prep_request,
    )

    availability = module.get_document_bootstrap_availability(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            adapter_key="gene",
        ),
        current_user_id="user-1",
        db=object(),
    )

    assert availability.eligible is True
    assert captured == {
        "session_id": "chat-session-1",
        "user_id": "user-1",
        "db": captured["db"],
        "requested_adapter_keys": ["gene"],
    }


def test_get_document_bootstrap_availability_returns_false_when_chat_prep_document_mismatches(monkeypatch):
    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="different-document", flow_run_id="flow-1"),
                ]
            ),
            ["gene"],
        ),
    )

    availability = module.get_document_bootstrap_availability(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            adapter_key="gene",
        ),
        current_user_id="user-1",
        db=object(),
    )

    assert availability.eligible is False


def test_get_document_bootstrap_availability_returns_false_when_chat_prep_flow_run_mismatches(monkeypatch):
    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="document-1", flow_run_id="flow-1"),
                ]
            ),
            ["gene"],
        ),
    )

    availability = module.get_document_bootstrap_availability(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            adapter_key="gene",
            flow_run_id="flow-missing",
        ),
        current_user_id="user-1",
        db=object(),
    )

    assert availability.eligible is False


def test_replayable_prep_output_uses_persisted_final_run_metadata(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
    )
    extraction_result.payload_json = {
        "envelope_refs": [
            {
                "envelope_id": "env-review-1",
                "envelope_revision": 2,
                "source_extraction_result_id": "extract-1",
                "domain_pack_id": "fixture.pack",
                "review_row_count": 1,
            }
        ],
        "review_row_count": 1,
        "run_metadata": {
            "model_name": "stale-model-name",
            "token_usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
            "processing_notes": [],
            "warnings": [],
        },
    }
    extraction_result.extraction_metadata = {
        "final_run_metadata": {
            "model_name": "deterministic_programmatic_mapper_v1",
            "token_usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
            "processing_notes": ["Persisted prep metadata should win during replay."],
            "warnings": [],
        }
    }
    db_session.add(extraction_result)
    db_session.commit()

    prep_output = module._replayable_prep_output(extraction_result)

    assert prep_output.candidates == []
    assert prep_output.envelope_refs[0].envelope_id == "env-review-1"
    assert prep_output.run_metadata.model_name == "deterministic_programmatic_mapper_v1"
    assert prep_output.run_metadata.processing_notes == [
        "Persisted prep metadata should win during replay."
    ]


def test_replayable_prep_output_preserves_persisted_envelope_refs(db_session):
    document = _create_document(db_session)
    extraction_result = _create_extraction_result(
        db_session,
        document_id=document.id,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        created_at=datetime(2026, 3, 21, 15, 30, tzinfo=timezone.utc),
        adapter_key="gene",
    )
    extraction_result.payload_json = {
        "envelope_refs": [
            {
                "envelope_id": "env-gene-1",
                "envelope_revision": 4,
                "source_extraction_result_id": "extract-domain-1",
                "domain_pack_id": "fixture.alliance.gene",
                "review_row_count": 2,
            }
        ],
        "review_row_count": 2,
        "candidates": [],
        "run_metadata": {
            "model_name": "deterministic_programmatic_mapper_v1",
            "token_usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
            "processing_notes": ["Envelope refs selected."],
            "warnings": [],
        },
    }
    extraction_result.extraction_metadata = {
        "final_run_metadata": extraction_result.payload_json["run_metadata"],
    }
    db_session.add(extraction_result)
    db_session.commit()

    prep_output = module._replayable_prep_output(extraction_result)

    assert prep_output.candidates == []
    assert prep_output.review_row_count == 2
    assert len(prep_output.envelope_refs) == 1
    envelope_ref = prep_output.envelope_refs[0]
    assert envelope_ref.envelope_id == "env-gene-1"
    assert envelope_ref.envelope_revision == 4
    assert envelope_ref.source_extraction_result_id == "extract-domain-1"
    assert envelope_ref.domain_pack_id == "fixture.alliance.gene"
    assert envelope_ref.review_row_count == 2


@pytest.mark.asyncio
async def test_bootstrap_document_session_commits_persisted_session(monkeypatch):
    class FakeDb:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0
            self._in_transaction = True

        def commit(self):
            self.commit_calls += 1
            self._in_transaction = False

        def rollback(self):
            self.rollback_calls += 1
            self._in_transaction = False

        def in_transaction(self):
            return self._in_transaction

    fake_db = FakeDb()
    extraction_result = SimpleNamespace(
        id=uuid4(),
        source_kind=CurationExtractionSourceKind.CHAT,
        flow_run_id=None,
        origin_session_id="chat-session-1",
        trace_id="trace-1",
    )
    reusable_session = None
    pipeline_request: dict[str, object] = {}
    detail_request: dict[str, object] = {}

    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: extraction_result,
    )
    monkeypatch.setattr(module, "_replayable_prep_output", lambda extraction_result: object())
    monkeypatch.setattr(module, "_resolved_adapter_key", lambda extraction_result: "reference_adapter")
    monkeypatch.setattr(module, "find_reusable_prepared_session", lambda *args, **kwargs: reusable_session)

    async def _run_post_curation_pipeline(request, *, db):
        pipeline_request["request"] = request
        pipeline_request["db"] = db
        return SimpleNamespace(session_id="session-123", created=True)

    import src.lib.curation_workspace.workspace_layout as workspace_layout

    monkeypatch.setattr(module, "run_post_curation_pipeline", _run_post_curation_pipeline)
    monkeypatch.setattr(
        workspace_layout,
        "apply_default_supporting_row_layout_to_session",
        lambda db, *, session_id: False,
    )

    session_payload = {"session_id": "session-123"}

    def _get_session_detail(db, session_id, *, owner_sub):
        assert owner_sub == "user-1"
        detail_request["db"] = db
        detail_request["session_id"] = session_id
        return session_payload

    monkeypatch.setattr(module, "get_session_detail", _get_session_detail)
    monkeypatch.setattr(
        module,
        "CurationDocumentBootstrapResponse",
        lambda *, created, session: SimpleNamespace(created=created, session=session),
    )

    response = await module.bootstrap_document_session(
        "document-1",
        CurationDocumentBootstrapRequest(origin_session_id="chat-session-1"),
        current_user_id="user-1",
        db=fake_db,
    )

    assert response.created is True
    assert response.session == session_payload
    # The caller is the session owner (ALL-1547).
    assert pipeline_request["request"].created_by_id == "user-1"
    assert pipeline_request["db"] is fake_db
    assert detail_request == {"db": fake_db, "session_id": "session-123"}
    assert fake_db.commit_calls == 1
    assert fake_db.rollback_calls == 0


@pytest.mark.asyncio
async def test_bootstrap_document_session_replays_envelope_refs_into_pipeline(monkeypatch):
    class FakeDb:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0
            self._in_transaction = True

        def commit(self):
            self.commit_calls += 1
            self._in_transaction = False

        def rollback(self):
            self.rollback_calls += 1
            self._in_transaction = False

        def in_transaction(self):
            return self._in_transaction

    payload_json = {
        "envelope_refs": [
            {
                "envelope_id": "env-gene-1",
                "envelope_revision": 4,
                "source_extraction_result_id": "extract-domain-1",
                "domain_pack_id": "fixture.alliance.gene",
                "review_row_count": 2,
            }
        ],
        "review_row_count": 2,
        "candidates": [],
        "run_metadata": {
            "model_name": "deterministic_programmatic_mapper_v1",
            "token_usage": {
                "input_tokens": 0,
                "output_tokens": 0,
                "total_tokens": 0,
            },
            "processing_notes": ["Envelope refs selected."],
            "warnings": [],
        },
    }
    fake_db = FakeDb()
    extraction_result = SimpleNamespace(
        id=uuid4(),
        adapter_key="gene",
        source_kind=CurationExtractionSourceKind.CHAT,
        flow_run_id="flow-1",
        origin_session_id="chat-session-1",
        trace_id="trace-1",
        payload_json=payload_json,
        extraction_metadata={"final_run_metadata": payload_json["run_metadata"]},
    )
    pipeline_request: dict[str, object] = {}

    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: extraction_result,
    )
    monkeypatch.setattr(module, "find_reusable_prepared_session", lambda *args, **kwargs: None)

    async def _run_post_curation_pipeline(request, *, db):
        pipeline_request["request"] = request
        pipeline_request["db"] = db
        return SimpleNamespace(session_id="session-env", created=True)

    import src.lib.curation_workspace.workspace_layout as workspace_layout

    monkeypatch.setattr(module, "run_post_curation_pipeline", _run_post_curation_pipeline)
    monkeypatch.setattr(
        workspace_layout,
        "apply_default_supporting_row_layout_to_session",
        lambda db, *, session_id: False,
    )
    monkeypatch.setattr(module, "get_session_detail", lambda db, session_id, *, owner_sub: {"session_id": session_id})
    monkeypatch.setattr(
        module,
        "CurationDocumentBootstrapResponse",
        lambda *, created, session: SimpleNamespace(created=created, session=session),
    )

    response = await module.bootstrap_document_session(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            adapter_key="gene",
        ),
        current_user_id="user-1",
        db=fake_db,
    )

    assert response.created is True
    assert response.session == {"session_id": "session-env"}
    assert pipeline_request["db"] is fake_db
    request = pipeline_request["request"]
    assert request.prep_output.candidates == []
    assert request.prep_output.review_row_count == 2
    assert request.prep_output.envelope_refs[0].envelope_id == "env-gene-1"
    assert request.prep_output.envelope_refs[0].envelope_revision == 4
    assert request.prep_output.envelope_refs[0].review_row_count == 2
    assert request.prep_extraction_result_id == str(extraction_result.id)
    assert fake_db.commit_calls == 1
    assert fake_db.rollback_calls == 0


@pytest.mark.asyncio
async def test_prepare_chat_curation_sessions_bootstraps_each_adapter(monkeypatch):
    bootstrap_calls: list[tuple[str, str | None]] = []
    manage_transaction_calls: list[bool] = []

    class FakeDb:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0
            self._in_transaction = True

        def commit(self):
            self.commit_calls += 1
            self._in_transaction = False

        def rollback(self):
            self.rollback_calls += 1
            self._in_transaction = False

        def in_transaction(self):
            return self._in_transaction

    async def _fake_run_chat_curation_prep(request, *, user_id, db):
        assert request.session_id == "chat-session-1"
        assert user_id == "user-1"
        assert db is fake_db
        return CurationPrepChatRunResponse(
            summary_text="Prepared 3 candidate annotations for curation review across gene and disease adapters.",
            document_id="document-1",
            candidate_count=3,
            warnings=[],
            processing_notes=[],
            adapter_keys=["gene", "disease"],
        )

    async def _fake_bootstrap_document_session(
        document_id,
        request,
        *,
        current_user_id,
        active_groups,
        db,
        manage_transaction,
    ):
        bootstrap_calls.append((document_id, request.adapter_key))
        manage_transaction_calls.append(manage_transaction)
        assert request.origin_session_id == "chat-session-1"
        assert current_user_id == "user-1"
        assert active_groups == ("ZFIN",)
        assert db is fake_db
        return SimpleNamespace(
            created=request.adapter_key == "gene",
            session=SimpleNamespace(
                session_id=f"session-{request.adapter_key}",
                progress=SimpleNamespace(
                    total_candidates=1 if request.adapter_key == "gene" else 2
                ),
            ),
        )

    fake_db = FakeDb()
    monkeypatch.setattr(module, "run_chat_curation_prep", _fake_run_chat_curation_prep)
    monkeypatch.setattr(module, "bootstrap_document_session", _fake_bootstrap_document_session)

    response = await module.prepare_chat_curation_sessions(
        module.CurationPrepChatRunRequest(session_id="chat-session-1"),
        current_user_id="user-1",
        active_groups=("ZFIN",),
        db=fake_db,
    )

    assert bootstrap_calls == [
        ("document-1", "gene"),
        ("document-1", "disease"),
    ]
    assert manage_transaction_calls == [False, False]
    assert [session.session_id for session in response.prepared_sessions] == [
        "session-gene",
        "session-disease",
    ]
    assert [session.adapter_key for session in response.prepared_sessions] == [
        "gene",
        "disease",
    ]
    assert [session.created for session in response.prepared_sessions] == [True, False]
    assert fake_db.commit_calls == 1
    assert fake_db.rollback_calls == 0


@pytest.mark.asyncio
async def test_prepare_chat_curation_sessions_rolls_back_when_a_later_adapter_fails(monkeypatch):
    bootstrap_calls: list[str | None] = []

    class FakeDb:
        def __init__(self):
            self.commit_calls = 0
            self.rollback_calls = 0
            self._in_transaction = True

        def commit(self):
            self.commit_calls += 1
            self._in_transaction = False

        def rollback(self):
            self.rollback_calls += 1
            self._in_transaction = False

        def in_transaction(self):
            return self._in_transaction

    async def _fake_run_chat_curation_prep(request, *, user_id, db):
        return CurationPrepChatRunResponse(
            summary_text="Prepared 3 candidate annotations for curation review across gene and disease adapters.",
            document_id="document-1",
            candidate_count=3,
            warnings=[],
            processing_notes=[],
            adapter_keys=["gene", "disease"],
        )

    async def _fake_bootstrap_document_session(
        document_id,
        request,
        *,
        current_user_id,
        active_groups,
        db,
        manage_transaction,
    ):
        bootstrap_calls.append(request.adapter_key)
        assert active_groups == ("ZFIN",)
        if request.adapter_key == "disease":
            raise RuntimeError("pipeline failed")
        return SimpleNamespace(
            created=True,
            session=SimpleNamespace(
                session_id=f"session-{request.adapter_key}",
                progress=SimpleNamespace(total_candidates=1),
            ),
        )

    fake_db = FakeDb()
    monkeypatch.setattr(module, "run_chat_curation_prep", _fake_run_chat_curation_prep)
    monkeypatch.setattr(module, "bootstrap_document_session", _fake_bootstrap_document_session)

    with pytest.raises(RuntimeError, match="pipeline failed"):
        await module.prepare_chat_curation_sessions(
            module.CurationPrepChatRunRequest(session_id="chat-session-1"),
            current_user_id="user-1",
            active_groups=("ZFIN",),
            db=fake_db,
        )

    assert bootstrap_calls == ["gene", "disease"]
    assert fake_db.commit_calls == 0
    assert fake_db.rollback_calls == 1


@pytest.mark.asyncio
async def test_ensure_bootstrap_extraction_result_runs_chat_prep_when_missing(monkeypatch):
    selection_calls = {"count": 0}
    prepared_record = SimpleNamespace(id=uuid4(), adapter_key="gene")
    captured: dict[str, object] = {}

    def _fake_select_bootstrap_extraction_result(db, *, document_id, request, current_user_id):
        selection_calls["count"] += 1
        if selection_calls["count"] == 1:
            raise module.HTTPException(status_code=404, detail="missing")
        return prepared_record

    async def _fake_run_chat_curation_prep(request, *, user_id, db):
        captured["request"] = request
        captured["user_id"] = user_id
        captured["db"] = db
        return SimpleNamespace(document_id="document-1")

    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        _fake_select_bootstrap_extraction_result,
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="document-1", flow_run_id=None),
                ]
            ),
            ["gene"],
        ),
    )
    monkeypatch.setattr(module, "run_chat_curation_prep", _fake_run_chat_curation_prep)

    result = await module._ensure_bootstrap_extraction_result(
        object(),
        document_id="document-1",
        request=CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            adapter_key="gene",
        ),
        current_user_id="user-1",
    )

    assert result is prepared_record
    assert selection_calls["count"] == 2
    assert captured["request"].session_id == "chat-session-1"
    assert captured["request"].adapter_keys == ["gene"]
    assert captured["user_id"] == "user-1"


@pytest.mark.asyncio
async def test_ensure_bootstrap_extraction_result_prepares_scoped_flow_result(monkeypatch):
    selection_calls = {"count": 0}
    prepared_record = SimpleNamespace(id=uuid4(), adapter_key="allele")
    flow_result = SimpleNamespace(
        adapter_key="allele",
        trace_id="trace-flow-1",
        conversation_summary="Flow extracted five alleles.",
    )
    captured: dict[str, object] = {}

    def _fake_select_bootstrap_extraction_result(db, *, document_id, request, current_user_id):
        selection_calls["count"] += 1
        if selection_calls["count"] == 1:
            raise module.HTTPException(status_code=404, detail="missing")
        return prepared_record

    def _fake_list_extraction_results(**kwargs):
        captured["list_kwargs"] = kwargs
        return [flow_result]

    async def _fake_run_curation_prep(results, *, scope_confirmation, persistence_context, db):
        captured["results"] = results
        captured["scope_confirmation"] = scope_confirmation
        captured["persistence_context"] = persistence_context
        captured["db"] = db

    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        _fake_select_bootstrap_extraction_result,
    )
    monkeypatch.setattr(module, "list_extraction_results", _fake_list_extraction_results)
    monkeypatch.setattr(module, "run_curation_prep", _fake_run_curation_prep)
    monkeypatch.setattr(
        module,
        "build_flow_scope_confirmation",
        lambda results, *, flow_name: (results, flow_name),
    )

    db = object()
    result = await module._ensure_bootstrap_extraction_result(
        db,
        document_id="document-1",
        request=CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            flow_run_id="flow-1",
            adapter_key="allele",
        ),
        current_user_id="user-1",
    )

    assert result is prepared_record
    assert selection_calls["count"] == 2
    assert captured["list_kwargs"] == {
        "db": db,
        "document_id": "document-1",
        "flow_run_id": "flow-1",
        "origin_session_id": "chat-session-1",
        "user_id": "user-1",
        "source_kind": CurationExtractionSourceKind.FLOW,
        "exclude_agent_keys": [module.CURATION_PREP_AGENT_ID],
    }
    assert captured["results"] == [flow_result]
    assert captured["scope_confirmation"] == ([flow_result], "Review & Curate")
    persistence_context = captured["persistence_context"]
    assert isinstance(persistence_context, module.CurationPrepPersistenceContext)
    assert persistence_context.source_kind == CurationExtractionSourceKind.FLOW
    assert persistence_context.origin_session_id == "chat-session-1"
    assert persistence_context.flow_run_id == "flow-1"
    assert persistence_context.trace_id == "trace-flow-1"
    assert persistence_context.user_id == "user-1"
    assert persistence_context.workflow == "curation_bootstrap_flow"


@pytest.mark.asyncio
async def test_ensure_bootstrap_extraction_result_sanitizes_validation_errors(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=module.logger.name)

    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (_ for _ in ()).throw(
            ValueError("Adapter scope confirmation is missing for this chat.")
        ),
    )

    with pytest.raises(module.HTTPException) as exc:
        await module._ensure_bootstrap_extraction_result(
            object(),
            document_id="document-1",
            request=CurationDocumentBootstrapRequest(
                origin_session_id="chat-session-1",
                adapter_key="gene",
            ),
            current_user_id="user-1",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Bootstrap origin session could not be validated"
    assert "scope confirmation" not in str(exc.value.detail).lower()
    assert "scope confirmation" in caplog.text.lower()


@pytest.mark.asyncio
async def test_ensure_bootstrap_extraction_result_sanitizes_chat_prep_errors(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=module.logger.name)

    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="document-1", flow_run_id=None),
                ]
            ),
            ["gene"],
        ),
    )

    async def _raise_value_error(*_args, **_kwargs):
        raise ValueError("Downstream curation prep execution failed.")

    monkeypatch.setattr(module, "run_chat_curation_prep", _raise_value_error)

    with pytest.raises(module.HTTPException) as exc:
        await module._ensure_bootstrap_extraction_result(
            object(),
            document_id="document-1",
            request=CurationDocumentBootstrapRequest(
                origin_session_id="chat-session-1",
                adapter_key="gene",
            ),
            current_user_id="user-1",
        )

    assert exc.value.status_code == 422
    assert exc.value.detail == "Bootstrap curation prep could not be prepared"
    assert "downstream curation prep execution failed" not in str(exc.value.detail).lower()
    assert "downstream curation prep execution failed" in caplog.text.lower()


@pytest.mark.asyncio
async def test_ensure_bootstrap_extraction_result_does_not_run_chat_prep_when_selectors_mismatch(
    monkeypatch,
):
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: (_ for _ in ()).throw(
            module.HTTPException(status_code=404, detail="missing")
        ),
    )
    monkeypatch.setattr(
        module,
        "validate_chat_curation_prep_request",
        lambda **_kwargs: (
            SimpleNamespace(
                extraction_results=[
                    SimpleNamespace(document_id="document-1", flow_run_id="flow-1"),
                ]
            ),
            ["gene"],
        ),
    )
    monkeypatch.setattr(
        module,
        "run_chat_curation_prep",
        lambda *args, **kwargs: pytest.fail("chat prep should not run for mismatched selectors"),
    )

    with pytest.raises(module.HTTPException) as exc:
        await module._ensure_bootstrap_extraction_result(
            object(),
            document_id="document-1",
            request=CurationDocumentBootstrapRequest(
                origin_session_id="chat-session-1",
                adapter_key="gene",
                flow_run_id="flow-missing",
            ),
            current_user_id="user-1",
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_kind", "flow_run_id", "adapter_key", "apply_default", "expected_called"),
    [
        (CurationExtractionSourceKind.CHAT, None, "allele", True, True),
        (CurationExtractionSourceKind.CHAT, "flow-run-1", "allele", True, True),
        (CurationExtractionSourceKind.FLOW, "flow-run-1", "allele", True, True),
        (CurationExtractionSourceKind.FLOW, "flow-run-1", "generic", True, False),
        (CurationExtractionSourceKind.CHAT, None, "generic", True, False),
        (CurationExtractionSourceKind.FLOW, "flow-run-1", "allele", False, False),
    ],
)
async def test_bootstrap_document_session_applies_default_supporting_layout_for_builtin_packs(
    monkeypatch, source_kind, flow_run_id, adapter_key, apply_default, expected_called
):
    import src.lib.curation_workspace.workspace_layout as workspace_layout

    class FakeDb:
        def commit(self):
            pass

        def flush(self):
            pass

        def rollback(self):
            pass

        def in_transaction(self):
            return False

    extraction_result = SimpleNamespace(
        id=uuid4(),
        source_kind=source_kind,
        flow_run_id=flow_run_id,
        origin_session_id="chat-session-1",
        trace_id="trace-1",
    )
    layout_calls: list[str] = []

    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: extraction_result,
    )
    monkeypatch.setattr(module, "_replayable_prep_output", lambda extraction_result: object())
    monkeypatch.setattr(module, "_resolved_adapter_key", lambda extraction_result: adapter_key)
    monkeypatch.setattr(module, "find_reusable_prepared_session", lambda *args, **kwargs: None)

    async def _run_post_curation_pipeline(request, *, db):
        return SimpleNamespace(session_id="session-allele", created=True)

    monkeypatch.setattr(module, "run_post_curation_pipeline", _run_post_curation_pipeline)
    monkeypatch.setattr(
        workspace_layout,
        "apply_default_supporting_row_layout_to_session",
        lambda db, *, session_id: layout_calls.append(str(session_id)) or True,
    )
    monkeypatch.setattr(
        module,
        "get_session_detail",
        lambda db, session_id, *, owner_sub: {"session_id": session_id},
    )
    monkeypatch.setattr(
        module,
        "CurationDocumentBootstrapResponse",
        lambda *, created, session: SimpleNamespace(created=created, session=session),
    )

    await module.bootstrap_document_session(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-session-1",
            flow_run_id=flow_run_id,
        ),
        current_user_id="user-1",
        db=FakeDb(),
        apply_default_supporting_layout=apply_default,
    )

    assert layout_calls == (["session-allele"] if expected_called else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_kind", "flow_run_id", "created", "expected_called"),
    [
        (CurationExtractionSourceKind.FLOW, "flow-run-1", False, False),
        (CurationExtractionSourceKind.FLOW, "flow-run-1", True, True),
        (CurationExtractionSourceKind.CHAT, "flow-run-1", False, False),
        (CurationExtractionSourceKind.CHAT, None, False, True),
    ],
)
async def test_bootstrap_document_session_preserves_existing_flow_session_layout_on_replay(
    monkeypatch, source_kind, flow_run_id, created, expected_called
):
    import src.lib.curation_workspace.workspace_layout as workspace_layout

    class FakeDb:
        def commit(self):
            pass

        def flush(self):
            pass

        def rollback(self):
            pass

        def in_transaction(self):
            return False

    extraction_result = SimpleNamespace(
        id=uuid4(),
        source_kind=source_kind,
        flow_run_id=flow_run_id,
        origin_session_id="chat-1" if flow_run_id is None else None,
        trace_id="trace-1",
    )
    layout_calls: list[str] = []

    monkeypatch.setattr(module, "_require_document", lambda db, document_id: object())
    monkeypatch.setattr(
        module,
        "_select_bootstrap_extraction_result",
        lambda db, *, document_id, request, current_user_id: extraction_result,
    )
    monkeypatch.setattr(module, "_replayable_prep_output", lambda extraction_result: object())
    monkeypatch.setattr(module, "_resolved_adapter_key", lambda extraction_result: "allele")
    monkeypatch.setattr(module, "find_reusable_prepared_session", lambda *args, **kwargs: None)

    async def _run_post_curation_pipeline(request, *, db):
        return SimpleNamespace(session_id="session-allele", created=created)

    monkeypatch.setattr(module, "run_post_curation_pipeline", _run_post_curation_pipeline)
    monkeypatch.setattr(
        workspace_layout,
        "apply_default_supporting_row_layout_to_session",
        lambda db, *, session_id: layout_calls.append(str(session_id)) or True,
    )
    monkeypatch.setattr(
        module,
        "get_session_detail",
        lambda db, session_id, *, owner_sub: {"session_id": session_id},
    )
    monkeypatch.setattr(
        module,
        "CurationDocumentBootstrapResponse",
        lambda *, created, session: SimpleNamespace(created=created, session=session),
    )

    await module.bootstrap_document_session(
        "document-1",
        CurationDocumentBootstrapRequest(
            origin_session_id="chat-1" if flow_run_id is None else None,
            flow_run_id=flow_run_id,
        ),
        current_user_id="user-1",
        db=FakeDb(),
    )

    assert layout_calls == (["session-allele"] if expected_called else [])


@pytest.mark.asyncio
async def test_prepare_chat_curation_sessions_reconciles_visible_candidate_count_and_summary(
    monkeypatch,
):
    class FakeDb:
        def __init__(self):
            self.commit_calls = 0

        def commit(self):
            self.commit_calls += 1

        def rollback(self):
            pass

        def in_transaction(self):
            return False

    async def _fake_run_chat_curation_prep(request, *, user_id, db):
        return CurationPrepChatRunResponse(
            summary_text="Prepared 6 candidate annotations for curation review in allele adapter.",
            document_id="document-1",
            candidate_count=6,
            warnings=[],
            processing_notes=[],
            adapter_keys=["allele"],
        )

    async def _fake_bootstrap_document_session(
        document_id,
        request,
        *,
        current_user_id,
        active_groups,
        db,
        manage_transaction,
    ):
        return SimpleNamespace(
            created=True,
            session=SimpleNamespace(
                session_id="session-allele-1",
                progress=SimpleNamespace(total_candidates=3, hidden_candidates=3),
            ),
        )

    fake_db = FakeDb()
    monkeypatch.setattr(module, "run_chat_curation_prep", _fake_run_chat_curation_prep)
    monkeypatch.setattr(module, "bootstrap_document_session", _fake_bootstrap_document_session)

    response = await module.prepare_chat_curation_sessions(
        module.CurationPrepChatRunRequest(session_id="chat-session-1"),
        current_user_id="user-1",
        db=fake_db,
    )

    assert response.candidate_count == 3
    assert (
        response.summary_text
        == "Prepared 3 candidate annotations for curation review in allele adapter."
    )
    assert fake_db.commit_calls == 1
