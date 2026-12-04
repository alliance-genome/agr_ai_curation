"""Unit tests for Documents API reference find/link/unlink and reference_link serialization (KANBAN-2241)."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api import documents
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
        self._in_tx = True

    def commit(self):
        self.commits += 1
        self._in_tx = False

    def rollback(self):
        self.rollbacks += 1
        self._in_tx = False

    def in_transaction(self):
        return self._in_tx


def _wire_common(monkeypatch, *, import_enabled=True, db_user_id=42):
    monkeypatch.setattr(documents, "external_document_source_import_enabled", lambda: import_enabled)
    monkeypatch.setattr(
        documents,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=db_user_id, auth_sub=USER_CLAIMS["sub"])),
    )


@pytest.mark.asyncio
async def test_find_document_reference_endpoint_checks_ownership_rolls_back_and_finds(monkeypatch):
    _wire_common(monkeypatch)
    doc_id = uuid4()
    db = _FakeDb()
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
        db=db,
    )

    assert result == expected
    assert checked == [(db, doc_id, 42)]
    assert db.rollbacks == 1
    assert db.commits == 0


@pytest.mark.asyncio
async def test_link_document_reference_endpoint_commits_when_found_and_skips_when_not_found(monkeypatch):
    _wire_common(monkeypatch)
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
    miss_result = await documents.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:999"),
        request=None,
        document_id=str(doc_id),
        user=USER_CLAIMS,
        db=db_miss,
    )
    assert miss_result.status is CurationDocumentReferenceStatus.NOT_FOUND
    link_spy.assert_not_called()
    assert db_miss.commits == 0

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

    db_hit = _FakeDb()
    hit_result = await documents.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:54321"),
        request=None,
        document_id=str(doc_id),
        user=USER_CLAIMS,
        db=db_hit,
    )
    assert hit_result.status is CurationDocumentReferenceStatus.LINKED
    assert hit_result.external_ids == {"pmid": "54321"}
    assert db_hit.rollbacks == 1
    assert db_hit.commits == 1


@pytest.mark.asyncio
async def test_link_and_unlink_endpoints_rollback_on_conflict_and_reject_non_owner_403(monkeypatch):
    _wire_common(monkeypatch)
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
            db=_FakeDb(),
        ),
        documents.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(doc_id),
            user=USER_CLAIMS,
            db=_FakeDb(),
        ),
        documents.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user=USER_CLAIMS,
            db=_FakeDb(),
        ),
    ):
        with pytest.raises(HTTPException) as exc_info:
            await coro
        assert exc_info.value.status_code == 403
    find_spy.assert_not_awaited()

    db_err = _FakeDb()
    monkeypatch.setattr(
        documents,
        "unlink_owned_document_reference",
        lambda *_a, **_kw: (_ for _ in ()).throw(HTTPException(status_code=409, detail="Imported")),
    )
    with pytest.raises(HTTPException) as exc_409:
        await documents.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user=USER_CLAIMS,
            db=db_err,
        )
    assert exc_409.value.status_code == 409
    assert db_err.rollbacks == 1
    assert db_err.commits == 0


@pytest.mark.asyncio
async def test_reference_endpoints_reject_when_import_disabled_503_and_invalid_uuid_400(monkeypatch):
    _wire_common(monkeypatch, import_enabled=False)
    for coro in (
        documents.find_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(uuid4()),
            user=USER_CLAIMS,
            db=_FakeDb(),
        ),
        documents.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(uuid4()),
            user=USER_CLAIMS,
            db=_FakeDb(),
        ),
        documents.unlink_document_reference_endpoint(
            document_id=str(uuid4()),
            user=USER_CLAIMS,
            db=_FakeDb(),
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
            db=_FakeDb(),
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
    }
    # Second SQL execute is the PDFDocument listing query and must attach selectinload(reference_link).
    listing_stmt = executed_statements[1]
    assert any(
        "reference_link" in repr(getattr(opt, "path", opt))
        for opt in listing_stmt._with_options
    )
