"""Unit tests for Documents API reference find/link/unlink, Sentry redaction, and reference_link serialization (KANBAN-2241)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from src.api import curation_workspace, documents
from src.lib import http_errors
from src.lib.weaviate_client import documents as weaviate_documents
from src.schemas.curation_workspace import (
    CurationDocumentReferenceRequest,
    CurationDocumentReferenceResult,
    CurationDocumentReferenceStatus,
)


USER_CLAIMS = {"sub": "owner-sub", "email": "owner@example.invalid"}


class _FakeDb:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0
        self.closed = False
        self._in_tx = True

    def commit(self):
        self.commits += 1
        self._in_tx = False

    def rollback(self):
        self.rollbacks += 1
        self._in_tx = False

    def in_transaction(self):
        return self._in_tx

    def close(self):
        self.closed = True


def _wire_common(monkeypatch, *, import_enabled=True, db_user_id=42, sessions=None):
    monkeypatch.setattr(documents, "external_document_source_import_enabled", lambda: import_enabled)
    monkeypatch.setattr(
        documents,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=db_user_id, auth_sub=USER_CLAIMS["sub"])),
    )
    if sessions is not None:
        queue = list(sessions)
        monkeypatch.setattr(documents, "SessionLocal", lambda: queue.pop(0))


@pytest.mark.asyncio
async def test_find_document_reference_endpoint_checks_ownership_in_thread_and_finds(monkeypatch):
    db = _FakeDb()
    _wire_common(monkeypatch, sessions=[db])
    doc_id = uuid4()
    checked = []
    expected = CurationDocumentReferenceResult(
        status=CurationDocumentReferenceStatus.FOUND,
        message="Found",
        reference_curie="AGR:AGR-Reference-000010",
        reference_title="Found Title",
        provider="abc",
        external_ids={"pmid": "12345", "doi": "10.1000/abc"},
    )
    monkeypatch.setattr(
        documents,
        "require_owned_document_can_be_linked",
        lambda session, did, *, owner_user_id: checked.append((session, did, owner_user_id)),
    )
    monkeypatch.setattr(documents, "find_document_reference", AsyncMock(return_value=expected))

    result = await documents.find_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:12345"),
        request=None,
        document_id=str(doc_id),
        user=USER_CLAIMS,
    )

    assert result == expected
    assert checked == [(db, doc_id, 42)]
    assert db.rollbacks == 1
    assert db.commits == 0
    assert db.closed is True


@pytest.mark.asyncio
async def test_link_document_reference_endpoint_commits_when_found_and_skips_when_not_found(monkeypatch):
    doc_id = uuid4()
    monkeypatch.setattr(documents, "require_owned_document_can_be_linked", lambda *_a, **_kw: None)

    not_found = CurationDocumentReferenceResult(
        status=CurationDocumentReferenceStatus.NOT_FOUND,
        message="Not found",
    )
    monkeypatch.setattr(documents, "find_document_reference", AsyncMock(return_value=not_found))
    link_spy = MagicMock()
    monkeypatch.setattr(documents, "link_owned_document_reference", link_spy)

    db_miss = _FakeDb()
    _wire_common(monkeypatch, sessions=[db_miss])
    miss_result = await documents.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:999"),
        request=None,
        document_id=str(doc_id),
        user=USER_CLAIMS,
    )
    assert miss_result.status is CurationDocumentReferenceStatus.NOT_FOUND
    link_spy.assert_not_called()
    assert db_miss.commits == 0
    assert db_miss.closed is True

    found = CurationDocumentReferenceResult(
        status=CurationDocumentReferenceStatus.FOUND,
        message="Found",
        reference_curie="AGR:AGR-Reference-000011",
        reference_title="Linked Paper",
        provider="abc",
        external_ids={"pmid": "54321"},
    )
    linked = found.model_copy(update={"status": CurationDocumentReferenceStatus.LINKED})
    monkeypatch.setattr(documents, "find_document_reference", AsyncMock(return_value=found))
    monkeypatch.setattr(documents, "link_owned_document_reference", MagicMock(return_value=linked))

    db_precheck = _FakeDb()
    db_save = _FakeDb()
    _wire_common(monkeypatch, sessions=[db_precheck, db_save])
    hit_result = await documents.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:54321"),
        request=None,
        document_id=str(doc_id),
        user=USER_CLAIMS,
    )
    assert hit_result.status is CurationDocumentReferenceStatus.LINKED
    assert hit_result.external_ids == {"pmid": "54321"}
    assert db_precheck.rollbacks == 1
    assert db_precheck.closed is True
    assert db_save.commits == 1
    assert db_save.closed is True


@pytest.mark.asyncio
async def test_link_and_unlink_endpoints_rollback_on_conflict_and_reject_non_owner_403(monkeypatch):
    doc_id = uuid4()

    def raise_403(*_args, **_kwargs):
        raise HTTPException(status_code=403, detail="Forbidden")

    monkeypatch.setattr(documents, "require_owned_document_can_be_linked", raise_403)
    monkeypatch.setattr(documents, "unlink_owned_document_reference", raise_403)
    find_spy = AsyncMock()
    monkeypatch.setattr(documents, "find_document_reference", find_spy)

    for coro in (
        documents.find_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(doc_id),
            user=USER_CLAIMS,
        ),
        documents.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(doc_id),
            user=USER_CLAIMS,
        ),
        documents.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user=USER_CLAIMS,
        ),
    ):
        db = _FakeDb()
        _wire_common(monkeypatch, sessions=[db])
        with pytest.raises(HTTPException) as exc_info:
            await coro
        assert exc_info.value.status_code == 403
        assert db.closed is True
    find_spy.assert_not_awaited()

    db_err = _FakeDb()
    _wire_common(monkeypatch, sessions=[db_err])
    monkeypatch.setattr(
        documents,
        "unlink_owned_document_reference",
        lambda *_a, **_kw: (_ for _ in ()).throw(HTTPException(status_code=409, detail="Imported")),
    )
    with pytest.raises(HTTPException) as exc_409:
        await documents.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user=USER_CLAIMS,
        )
    assert exc_409.value.status_code == 409
    assert db_err.rollbacks == 1
    assert db_err.commits == 0
    assert db_err.closed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["find", "link", "unlink"])
async def test_reference_persistence_failures_are_sanitized_before_sentry_and_logs(
    monkeypatch, caplog, operation
):
    doc_id = uuid4()
    private_title = "curator-private-title"
    private_pmid = "99142"
    private_actor = "curator-private-sub"
    private_orig = "pg-private-bound-param"

    reports = []
    monkeypatch.setattr(
        http_errors,
        "report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    raw_db_error = IntegrityError(
        statement="INSERT INTO document_reference_audit_log ...",
        params={"reference_title": private_title, "pmid": private_pmid, "actor": private_actor},
        orig=RuntimeError(private_orig),
    )

    if operation == "find":
        db_mut = _FakeDb()
        _wire_common(monkeypatch, sessions=[db_mut])
        monkeypatch.setattr(
            documents,
            "require_owned_document_can_be_linked",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = documents.find_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier=f"PMID:{private_pmid}"),
            request=None,
            document_id=str(doc_id),
            user={"sub": private_actor},
        )
        expected_detail = "Failed to verify document reference state"
    elif operation == "link":
        db_pre = _FakeDb()
        db_mut = _FakeDb()
        _wire_common(monkeypatch, sessions=[db_pre, db_mut])
        monkeypatch.setattr(documents, "require_owned_document_can_be_linked", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            documents,
            "find_document_reference",
            AsyncMock(
                return_value=CurationDocumentReferenceResult(
                    status=CurationDocumentReferenceStatus.FOUND,
                    message="Found",
                    reference_curie="AGR:AGR-Reference-000012",
                    reference_title=private_title,
                    provider="abc",
                    external_ids={"pmid": private_pmid},
                )
            ),
        )
        monkeypatch.setattr(
            documents,
            "link_owned_document_reference",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = documents.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier=f"PMID:{private_pmid}"),
            request=None,
            document_id=str(doc_id),
            user={"sub": private_actor},
        )
        expected_detail = "Failed to link document reference"
    else:
        db_mut = _FakeDb()
        _wire_common(monkeypatch, sessions=[db_mut])
        monkeypatch.setattr(
            documents,
            "unlink_owned_document_reference",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = documents.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user={"sub": private_actor},
        )
        expected_detail = "Failed to unlink document reference"

    with pytest.raises(HTTPException) as exc_info:
        await coro

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == expected_detail
    assert exc_info.value.__context__ is None
    assert db_mut.rollbacks == 1
    assert db_mut.commits == 0
    assert db_mut.closed is True

    (reported_exc, report_kwargs), = reports
    assert type(reported_exc) is documents._DocumentReferencePersistenceError
    assert reported_exc.__traceback__ is not None
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert "RuntimeError" in str(reported_exc)
    assert report_kwargs["component"] == "api"
    for private_value in (private_title, private_pmid, private_actor, private_orig):
        assert private_value not in str(reported_exc)
        assert private_value not in repr(report_kwargs)
        assert private_value not in str(exc_info.value.detail)
        assert private_value not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["find", "link", "unlink"])
async def test_session_reference_persistence_failures_are_sanitized_before_sentry_and_logs(
    monkeypatch, caplog, operation
):
    session_id = uuid4()
    private_title = "session-private-title"
    private_pmid = "88142"
    private_actor = "session-private-sub"
    private_orig = "pg-session-bound-param"

    reports = []
    monkeypatch.setattr(
        http_errors,
        "report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )
    monkeypatch.setattr(curation_workspace, "external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(
        curation_workspace,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=42, auth_sub=private_actor)),
    )

    raw_db_error = IntegrityError(
        statement="INSERT INTO document_reference_audit_log ...",
        params={"reference_title": private_title, "pmid": private_pmid, "actor": private_actor},
        orig=RuntimeError(private_orig),
    )
    db = _FakeDb()

    if operation == "find":
        monkeypatch.setattr(
            curation_workspace,
            "require_document_can_be_linked",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = curation_workspace.find_session_document_reference(
            session_id=session_id,
            payload=CurationDocumentReferenceRequest(identifier=f"PMID:{private_pmid}"),
            request=None,
            user={"sub": private_actor},
            db=db,
        )
        expected_detail = "Failed to verify document reference state"
    elif operation == "link":
        monkeypatch.setattr(
            curation_workspace,
            "require_document_can_be_linked",
            lambda *_a, **_kw: None,
        )
        monkeypatch.setattr(
            curation_workspace,
            "find_document_reference",
            AsyncMock(
                return_value=CurationDocumentReferenceResult(
                    status=CurationDocumentReferenceStatus.FOUND,
                    message="Found",
                    reference_curie="AGR:AGR-Reference-000013",
                    reference_title=private_title,
                    provider="abc",
                    external_ids={"pmid": private_pmid},
                )
            ),
        )
        monkeypatch.setattr(
            curation_workspace,
            "link_document_reference",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = curation_workspace.link_session_document_reference(
            session_id=session_id,
            payload=CurationDocumentReferenceRequest(identifier=f"PMID:{private_pmid}"),
            request=None,
            user={"sub": private_actor},
            db=db,
        )
        expected_detail = "Failed to link document reference"
    else:
        monkeypatch.setattr(
            curation_workspace,
            "unlink_document_reference",
            lambda *_a, **_kw: (_ for _ in ()).throw(raw_db_error),
        )
        coro = curation_workspace.unlink_session_document_reference(
            session_id=session_id,
            user={"sub": private_actor},
            db=db,
        )
        expected_detail = "Failed to unlink document reference"

    with pytest.raises(HTTPException) as exc_info:
        await coro

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == expected_detail
    assert exc_info.value.__context__ is None
    assert db.rollbacks >= 1
    assert db.commits == 0

    (reported_exc, report_kwargs), = reports
    assert type(reported_exc) is curation_workspace._DocumentReferencePersistenceError
    assert reported_exc.__traceback__ is not None
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert "RuntimeError" in str(reported_exc)
    assert report_kwargs["component"] == "api"
    for private_value in (private_title, private_pmid, private_actor, private_orig):
        assert private_value not in str(reported_exc)
        assert private_value not in repr(report_kwargs)
        assert private_value not in str(exc_info.value.detail)
        assert private_value not in caplog.text


@pytest.mark.asyncio
async def test_reference_endpoints_reject_when_import_disabled_503_and_invalid_uuid_400(monkeypatch):
    _wire_common(monkeypatch, import_enabled=False)
    for coro in (
        documents.find_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(uuid4()),
            user=USER_CLAIMS,
        ),
        documents.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(uuid4()),
            user=USER_CLAIMS,
        ),
        documents.unlink_document_reference_endpoint(
            document_id=str(uuid4()),
            user=USER_CLAIMS,
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await coro
        assert exc_info.value.status_code == 503

    _wire_common(monkeypatch, import_enabled=True)
    with pytest.raises(HTTPException) as exc_400:
        await documents.unlink_document_reference_endpoint(
            document_id="not-a-uuid",
            user=USER_CLAIMS,
        )
    assert exc_400.value.status_code == 400


@pytest.mark.asyncio
async def test_get_document_endpoint_eager_loads_and_exposes_reference_link_without_polluting_provenance(
    monkeypatch,
):
    doc_id = str(uuid4())
    now = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    main_file = SimpleNamespace(
        role="main",
        status="ready",
        display_mode="local_pdf",
        file_size=2048,
        source_provider_source_file_id=None,
        source_provider_pdf_artifact_id=None,
        source_provider_converted_artifact_id=None,
        source_converted_artifact_sha256=None,
        source_md5=None,
        source_file_class=None,
        source_file_extension=None,
        source_artifact_status=None,
        source_import_status=None,
        source_imported_at=None,
        source_access_scope=None,
        source_access_group_ids=None,
    )
    pg_doc = SimpleNamespace(
        id=doc_id,
        user_id=42,
        filename="paper.pdf",
        title="Uploaded Title",
        status="completed",
        upload_timestamp=now,
        processing_started_at=now,
        processing_completed_at=now,
        error_message=None,
        files=[main_file],
        main_file_or_none=main_file,
        source_provider=None,
        source_provider_reference_id=None,
        source_provider_reference_curie=None,
        source_external_ids=None,
        reference_link=SimpleNamespace(
            provider="abc",
            reference_curie="AGR:AGR-Reference-000099",
            reference_title="ABC Paper Title",
            external_ids={"pmid": "77777", "doi": "10.1234/abc99"},
            linked_at=now,
        ),
    )

    ownership_calls = []

    def fake_verify(session, document_id, auth_user, **kwargs):
        ownership_calls.append(kwargs)
        return pg_doc

    monkeypatch.setattr(documents, "SessionLocal", lambda: SimpleNamespace(close=lambda: None))
    monkeypatch.setattr(
        documents,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=42, auth_sub=USER_CLAIMS["sub"])),
    )
    monkeypatch.setattr(documents, "verify_document_ownership", fake_verify)
    monkeypatch.setattr(
        documents,
        "get_document",
        AsyncMock(return_value={"document": {"processing_status": "completed", "chunk_count": 12}}),
    )
    monkeypatch.setattr(
        documents.pdf_job_service,
        "get_latest_paper_job_for_document",
        lambda **_kw: None,
    )

    response = await documents.get_document_endpoint(document_id=doc_id, user=USER_CLAIMS)

    assert ownership_calls == [{"provisioned_user_id": 42, "include_reference_link": True}]
    assert response.source_provenance is None
    assert response.reference_link is not None
    assert response.reference_link.provider == "abc"
    assert response.reference_link.reference_curie == "AGR:AGR-Reference-000099"
    assert response.reference_link.reference_source == "curator_link"
    assert response.reference_link.reference_title == "ABC Paper Title"
    assert response.reference_link.external_ids == {"pmid": "77777", "doi": "10.1234/abc99"}
    assert response.reference_link.linked_at == now


def test_list_documents_sync_eager_loads_reference_link_and_preserves_origin_purity(monkeypatch):
    doc_id = uuid4()
    now = datetime(2026, 12, 4, 4, 0, tzinfo=timezone.utc)
    main_file = SimpleNamespace(
        role="main",
        status="ready",
        display_mode="local_pdf",
        file_size=1024,
        source_provider_source_file_id=None,
        source_provider_pdf_artifact_id=None,
        source_provider_converted_artifact_id=None,
        source_converted_artifact_sha256=None,
        source_md5=None,
        source_file_class=None,
        source_file_extension=None,
        source_artifact_status=None,
        source_import_status=None,
        source_imported_at=None,
        source_access_scope=None,
        source_access_group_ids=None,
    )
    pg_doc = SimpleNamespace(
        id=doc_id,
        user_id=42,
        filename="uploaded.pdf",
        title="Uploaded Paper",
        status="completed",
        upload_timestamp=now,
        processing_started_at=None,
        processing_completed_at=now,
        error_message=None,
        files=[main_file],
        main_file_or_none=main_file,
        source_provider=None,
        source_provider_reference_id=None,
        source_provider_reference_curie=None,
        source_external_ids=None,
        reference_link=SimpleNamespace(
            provider="abc",
            reference_curie="AGR:AGR-Reference-000100",
            reference_title="Matched ABC Title",
            external_ids={"pmid": "88888", "doi": "10.1234/abc100"},
            linked_at=now,
        ),
    )

    executed_statements = []

    class _FakeDbSession:
        def __init__(self, first_call: bool):
            self._first_call = first_call

        def execute(self, statement):
            executed_statements.append(statement)
            if self._first_call:
                return SimpleNamespace(scalar_one_or_none=lambda: SimpleNamespace(id=42))
            return SimpleNamespace(scalars=lambda: SimpleNamespace(all=lambda: [pg_doc]))

        def scalars(self, _statement):
            return []

    sessions = iter([_FakeDbSession(True), _FakeDbSession(False)])

    def fake_get_db():
        db = next(sessions)
        yield db

    fake_obj = SimpleNamespace(
        uuid=doc_id,
        properties={
            "filename": "uploaded.pdf",
            "processingStatus": "completed",
            "embeddingStatus": "completed",
            "chunkCount": 5,
            "vectorCount": 5,
        },
    )
    fake_collection = SimpleNamespace(
        query=SimpleNamespace(fetch_objects=lambda **_kw: SimpleNamespace(objects=[fake_obj])),
        aggregate=SimpleNamespace(over_all=lambda **_kw: SimpleNamespace(total_count=1)),
    )

    class _FakeConn:
        def session(self):
            class _Ctx:
                def __enter__(self_inner):
                    return object()

                def __exit__(self_inner, *_a):
                    return False

            return _Ctx()

    monkeypatch.setattr(weaviate_documents, "get_connection", lambda: _FakeConn())
    monkeypatch.setattr(weaviate_documents, "get_db", fake_get_db)
    monkeypatch.setattr(
        weaviate_documents,
        "get_user_collections",
        lambda _client, _user_id: (None, fake_collection),
    )

    result = weaviate_documents._list_documents_sync(
        USER_CLAIMS["sub"],
        None,
        {"page": 1, "page_size": 20, "sort_by": "creationDate", "sort_order": "desc"},
    )

    assert len(result["documents"]) == 1
    doc_item = result["documents"][0]
    assert doc_item["source_provenance"] is None
    assert doc_item["reference_link"] == {
        "provider": "abc",
        "reference_curie": "AGR:AGR-Reference-000100",
        "reference_source": "curator_link",
        "reference_title": "Matched ABC Title",
        "external_ids": {"pmid": "88888", "doi": "10.1234/abc100"},
        "linked_at": now.isoformat(),
        "provider_supplement_count": 0,
    }
    # Second SQL execute is the PDFDocument listing query and must attach joinedload(reference_link).
    listing_stmt = executed_statements[1]
    assert any(
        "reference_link" in repr(getattr(opt, "path", opt))
        for opt in listing_stmt._with_options
    )
