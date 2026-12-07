"""Additional runtime branch tests for Weaviate document helpers."""

import asyncio
import importlib
import json
import threading
from contextlib import contextmanager, nullcontext
from datetime import datetime
from types import SimpleNamespace
from uuid import UUID
from unittest.mock import MagicMock, patch

import pytest
from click.testing import CliRunner


class _DocumentsModuleProxy:
    """Resolve documents module lazily to avoid stale imports in full-suite runs."""

    @staticmethod
    def _module():
        return importlib.import_module("src.lib.weaviate_client.documents")

    def __getattr__(self, name):
        return getattr(self._module(), name)

    def __setattr__(self, name, value):
        setattr(self._module(), name, value)


documents = _DocumentsModuleProxy()


@pytest.mark.asyncio
async def test_detailed_library_read_rejects_benchmark_before_vector_access(monkeypatch):
    session = MagicMock()
    session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=42)
    session.scalar.return_value = "benchmark_frozen"

    def database():
        yield session

    connection = MagicMock()
    monkeypatch.setattr(documents._module(), "get_db", database)
    monkeypatch.setattr(documents._module(), "get_connection", connection)
    with pytest.raises(ValueError, match="curator library"):
        await documents.get_document("synthetic-curator", "00000000-0000-0000-0000-000000000123")
    connection.assert_not_called()
    params = session.scalar.call_args.args[0].compile().params.values()
    assert 42 in params


@pytest.mark.parametrize(
    ("sql_status", "weaviate_status", "expected"),
    [
        ("failed", "pending", "failed"),
        ("failed", "processing", "failed"),
        ("completed", "processing", "processing"),
        ("processing", "completed", "processing"),
        ("processing", "pending", "processing"),
        ("pending", "processing", "processing"),
    ],
)
def test_effective_list_processing_status_prefers_terminal_state(
    sql_status,
    weaviate_status,
    expected,
):
    assert documents._effective_list_processing_status(sql_status, weaviate_status) == expected


def _event_loop_with_sync_executor():
    loop = MagicMock()
    loop.run_in_executor.side_effect = lambda _executor, func: asyncio.sleep(0, result=func())
    return loop


def _connection_with_client(client):
    @contextmanager
    def _session(*, caller_reports_failure=False):
        yield client

    connection = MagicMock()
    connection.session.side_effect = _session
    return connection


@pytest.mark.asyncio
async def test_update_document_status_requires_user_id():
    with pytest.raises(ValueError):
        await documents.update_document_status("doc-1", "", "processing")


@pytest.mark.asyncio
async def test_update_document_status_requires_connection(monkeypatch):
    monkeypatch.setattr(documents, "get_connection", lambda: None)
    with pytest.raises(RuntimeError):
        await documents.update_document_status("doc-1", "user-1", "processing")


@pytest.mark.asyncio
async def test_update_document_status_success():
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    client = MagicMock()
    connection = _connection_with_client(client)

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.update_document_status("doc-1", "user-1", "processing")

    assert result["success"] is True
    pdf_collection.data.update.assert_called_once()


@pytest.mark.asyncio
async def test_update_document_status_failure_returns_error():
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    pdf_collection.data.update.side_effect = RuntimeError("write failed")
    client = MagicMock()
    connection = _connection_with_client(client)

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.update_document_status("doc-1", "user-1", "processing")

    assert result["success"] is False
    assert "write failed" in result["message"]


@pytest.mark.asyncio
async def test_search_similar_requires_user_id():
    with pytest.raises(ValueError):
        await documents.search_similar("doc-1", "", limit=5)


@pytest.mark.asyncio
async def test_search_similar_requires_connection(monkeypatch):
    monkeypatch.setattr(documents, "get_connection", lambda: None)
    with pytest.raises(RuntimeError):
        await documents.search_similar("doc-1", "user-1", limit=5)


@pytest.mark.asyncio
async def test_search_similar_returns_empty_for_missing_vector():
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = SimpleNamespace(vector=None)
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.search_similar("doc-1", "user-1", limit=5)

    assert result == []


@pytest.mark.asyncio
async def test_search_similar_raises_when_source_document_missing():
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = None
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        with pytest.raises(ValueError):
            await documents.search_similar("doc-1", "user-1", limit=5)


@pytest.mark.asyncio
async def test_search_similar_filters_self_and_applies_limit():
    source_doc = SimpleNamespace(vector=[0.1, 0.2])
    self_obj = SimpleNamespace(
        uuid="doc-1",
        properties={"filename": "self.pdf", "fileSize": 1, "creationDate": "2026", "embeddingStatus": "done", "vectorCount": 1},
        metadata=SimpleNamespace(distance=0.01),
    )
    other_1 = SimpleNamespace(
        uuid="doc-2",
        properties={"filename": "a.pdf", "fileSize": 2, "creationDate": "2026", "embeddingStatus": "done", "vectorCount": 2},
        metadata=SimpleNamespace(distance=0.12),
    )
    other_2 = SimpleNamespace(
        uuid="doc-3",
        properties={"filename": "b.pdf", "fileSize": 3, "creationDate": "2026", "embeddingStatus": "done", "vectorCount": 3},
        metadata=SimpleNamespace(distance=0.20),
    )

    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = source_doc
    pdf_collection.query.near_vector.return_value = SimpleNamespace(objects=[self_obj, other_1, other_2])
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.search_similar("doc-1", "user-1", limit=1)

    assert len(result) == 1
    assert result[0]["id"] == "doc-2"
    assert result[0]["_additional"]["distance"] == 0.12


@pytest.mark.asyncio
async def test_re_embed_document_success():
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())
    # The paper's readable pieces: its ready files' ranges (a leftover range is not counted).
    readable = SimpleNamespace(files=(SimpleNamespace(chunk_count=3), SimpleNamespace(chunk_count=1)))

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.document_files.readable.resolve_readable_files", return_value=readable) as resolve, \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.re_embed_document("doc-1", "user-1")

    assert result["success"] is True
    assert result["total_chunks"] == 4
    resolve.assert_called_once_with("doc-1", "user-1")
    chunk_collection.query.fetch_objects.assert_not_called()
    pdf_collection.data.update.assert_called_once()


@pytest.mark.asyncio
async def test_re_embed_document_failure_returns_error():
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.document_files.readable.resolve_readable_files", side_effect=RuntimeError("query failed")), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.re_embed_document("doc-1", "user-1")

    assert result["success"] is False
    assert result["error"]["code"] == "REEMBED_FAILED"


@pytest.mark.asyncio
async def test_create_document_success():
    pdf_collection = MagicMock()
    pdf_collection.data.insert.return_value = "doc-123"
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    metadata = SimpleNamespace(model_dump_json=lambda: '{"species":"WB"}')
    document = SimpleNamespace(
        id="doc-123",
        filename="paper.pdf",
        file_size=1024,
        creation_date=datetime(2026, 2, 1, 0, 0, 0),
        last_accessed_date=None,
        processing_status="pending",
        embedding_status="pending",
        chunk_count=0,
        vector_count=0,
        metadata=metadata,
    )

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.create_document("user-1", document)

    assert result["success"] is True
    assert result["document_id"] == "doc-123"
    pdf_collection.data.insert.assert_called_once()
    properties = pdf_collection.data.insert.call_args.kwargs["properties"]
    assert properties["metadata"] == '{"species": "WB"}'


@pytest.mark.asyncio
async def test_create_document_includes_source_provenance_metadata():
    pdf_collection = MagicMock()
    pdf_collection.data.insert.return_value = "doc-123"
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    document = SimpleNamespace(
        id="doc-123",
        filename="paper.md",
        file_size=1024,
        creation_date=datetime(2026, 2, 1, 0, 0, 0),
        last_accessed_date=None,
        processing_status="pending",
        embedding_status="pending",
        chunk_count=0,
        vector_count=0,
        metadata={"document_type": "provider_text"},
        source_provenance={
            "provider": "abc_literature",
            "reference_curie": "AGRKB:101",
            "converted_artifact_id": "converted-file-1",
            "access_scope": "restricted",
            "access_group_ids": ["FB", {"secret": "drop"}],
            "source_payload_path": "/internal/raw.json",
            "curator_token": "secret-token",
            "full_markdown": "# Full content",
        },
    )

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.create_document("user-1", document)

    assert result["success"] is True
    properties = pdf_collection.data.insert.call_args.kwargs["properties"]
    metadata = json.loads(properties["metadata"])
    assert metadata["document_type"] == "provider_text"
    assert metadata["source_provenance"] == {
        "provider": "abc_literature",
        "reference_curie": "AGRKB:101",
        "converted_artifact_id": "converted-file-1",
        "access_scope": "restricted",
        "access_group_ids": ["FB"],
    }
    assert "curator_token" not in metadata["source_provenance"]
    assert "source_payload_path" not in metadata["source_provenance"]
    assert "full_markdown" not in metadata["source_provenance"]


@pytest.mark.asyncio
async def test_create_document_strips_raw_metadata_source_provenance():
    pdf_collection = MagicMock()
    pdf_collection.data.insert.return_value = "doc-123"
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    document = SimpleNamespace(
        id="doc-123",
        filename="paper.pdf",
        file_size=1024,
        creation_date=datetime(2026, 2, 1, 0, 0, 0),
        last_accessed_date=None,
        processing_status="pending",
        embedding_status="pending",
        chunk_count=0,
        vector_count=0,
        metadata={
            "document_type": "general",
            "source_provenance": {
                "provider": "abc_literature",
                "client_secret": "secret-client",
                "full_markdown": "# Full content",
            },
        },
        source_provenance=None,
    )

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        result = await documents.create_document("user-1", document)

    assert result["success"] is True
    properties = pdf_collection.data.insert.call_args.kwargs["properties"]
    metadata = json.loads(properties["metadata"])
    assert metadata == {"document_type": "general"}


@pytest.mark.asyncio
async def test_create_document_raises_on_insert_error():
    pdf_collection = MagicMock()
    pdf_collection.data.insert.side_effect = RuntimeError("insert failed")
    chunk_collection = MagicMock()
    connection = _connection_with_client(MagicMock())
    document = SimpleNamespace(
        id="doc-123",
        filename="paper.pdf",
        file_size=1024,
        creation_date=None,
        last_accessed_date=None,
        processing_status="pending",
        embedding_status="pending",
        chunk_count=0,
        vector_count=0,
        metadata={},
    )

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()):
        with pytest.raises(RuntimeError):
            await documents.create_document("user-1", document)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("successful", "failed", "reporter_raises"),
    [
        pytest.param(2, 1, False, id="partial-wipe"),
        pytest.param(2, 0, False, id="unaccounted-match"),
        pytest.param(3, 1, False, id="reported-failure-with-equal-counts"),
        pytest.param(2, 1, True, id="reporter-failure"),
    ],
)
async def test_delete_document_preserves_owners_until_chunk_wipe_completes(
    monkeypatch, successful, failed, reporter_raises,
):
    user_id = "fake-sensitive-curator"
    document_id = "dddddddd-0000-0000-0000-000000000123"
    private_detail = "fake-sensitive-provider-detail"
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.side_effect = [
        SimpleNamespace(successful=successful, matches=3, failed=failed, objects=[private_detail]),
        SimpleNamespace(successful=1, matches=1, failed=0),
    ]
    pdf_collection = MagicMock()
    pdf_collection.data.delete_by_id.return_value = True
    client = MagicMock()
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(client))
    collections = MagicMock(return_value=(chunk_collection, pdf_collection))
    monkeypatch.setattr(documents, "get_user_collections", collections)
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=42)
    paper = SimpleNamespace(id=UUID(document_id), user_id=42)
    db.get.return_value = paper
    get_db = MagicMock(side_effect=lambda: iter([db]))
    monkeypatch.setattr(documents, "get_db", get_db)
    cleanup = MagicMock()
    monkeypatch.setattr(documents, "cleanup_document_curation_dependencies", cleanup)
    report = MagicMock(side_effect=RuntimeError(private_detail) if reporter_raises else None)
    monkeypatch.setattr(documents.runtime, "report_runtime_exception", report)

    result = await documents.delete_document(user_id, document_id)
    counts = {"chunks_deleted": successful, "chunks_matched": 3, "chunks_failed": failed}
    assert result == {
        "success": False,
        "message": "Document deletion reported as unsuccessful",
        "documentId": document_id,
        **counts,
        "postgres_deleted": False,
    }
    collections.assert_called_once_with(client, user_id)
    pdf_collection.data.delete_by_id.assert_not_called()
    get_db.assert_not_called()
    report.assert_called_once()
    (error,) = report.call_args.args
    assert str(error) == "Paper chunk deletion was incomplete"
    assert error.__cause__ is None and error.__context__ is None
    assert report.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_chunk_wipe_incomplete",
        "context": counts,
        "include_request": False,
    }
    for sensitive in (user_id, document_id, private_detail):
        assert sensitive not in repr(report.call_args)

    retry = await documents.delete_document(user_id, document_id)
    assert retry == {
        "success": True,
        "message": "Document and chunks deleted successfully",
        "documentId": document_id,
        "chunks_deleted": 1,
        "chunks_matched": 1,
        "postgres_deleted": True,
    }
    pdf_collection.data.delete_by_id.assert_called_once_with(document_id)
    cleanup.assert_called_once_with(db, paper.id)
    db.delete.assert_called_once_with(paper)
    db.commit.assert_called_once_with()
    report.assert_called_once()


@pytest.mark.asyncio
async def test_delete_document_without_chunks_keeps_success_when_sql_unavailable(monkeypatch):
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=0, matches=0, failed=0)
    papers.data.delete_by_id.return_value = True
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    monkeypatch.setattr(documents, "get_db", MagicMock(side_effect=RuntimeError("db unavailable")))

    result = await documents.delete_document("user-1", "doc-1")

    assert result["success"] is True
    assert result["chunks_deleted"] == result["chunks_matched"] == 0
    assert result["postgres_deleted"] is False
    papers.data.delete_by_id.assert_called_once_with("doc-1")


@pytest.mark.asyncio
async def test_delete_document_cleans_sql_when_index_object_is_already_absent(monkeypatch):
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=0, matches=0, failed=0)
    papers.data.delete_by_id.return_value = False
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    delete_sql_row = MagicMock(return_value=True)
    monkeypatch.setattr(documents, "_delete_sql_row", delete_sql_row)

    result = await documents.delete_document("user-1", "doc-1")

    assert result["success"] is False
    assert result["postgres_deleted"] is True
    delete_sql_row.assert_called_once_with("user-1", "doc-1", connection=None)


@pytest.mark.asyncio
async def test_delete_paper_chunks_wipes_tenant_chunks_without_deleting_parent(monkeypatch):
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=2, matches=2, failed=0)
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))

    result = await documents.delete_paper_chunks("user-1", "doc-1")

    assert result == {
        "success": True,
        "message": "Document chunks deleted successfully",
        "documentId": "doc-1",
        "chunks_deleted": 2,
        "chunks_matched": 2,
    }
    papers.data.delete_by_id.assert_not_called()


@pytest.mark.asyncio
async def test_delete_paper_chunks_reports_incomplete_wipe(monkeypatch):
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=1, matches=2, failed=1)
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    report = MagicMock()
    monkeypatch.setattr(documents.runtime, "report_runtime_exception", report)

    result = await documents.delete_paper_chunks("user-1", "doc-1")

    assert result["success"] is False
    assert result["chunks_failed"] == 1
    papers.data.delete_by_id.assert_not_called()
    report.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("deleted", "allow_missing", "expected_success"),
    [
        (True, False, True),
        (False, False, False),
        (False, True, True),
    ],
)
async def test_delete_paper_object_respects_allow_missing(
    monkeypatch, deleted, allow_missing, expected_success,
):
    chunks, papers = MagicMock(), MagicMock()
    papers.data.delete_by_id.return_value = deleted
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))

    result = await documents.delete_paper_object("user-1", "doc-1", allow_missing=allow_missing)

    assert result["success"] is expected_success
    assert result["deleted"] is deleted
    chunks.data.delete_many.assert_not_called()
    papers.data.delete_by_id.assert_called_once_with("doc-1")


@pytest.mark.asyncio
@pytest.mark.parametrize(("helper", "step"), [
    ("delete_paper_chunks", "chunk_wipe"),
    ("delete_paper_object", "parent_object"),
    ("delete_document", "search_entries"),
])
@pytest.mark.parametrize("failure_site", ["connect", "session", "worker", "reporter"])
async def test_index_delete_failure_has_one_sanitized_owner(
    monkeypatch, caplog, helper, step, failure_site,
):
    from src.lib.observability.sentry import hash_sentry_identifier

    doc_id = "dddddddd-1111-2222-3333-444444444444"
    private = "fake-private-index-detail"
    exc = RuntimeError(f"{doc_id} {private}")
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.side_effect = exc
    papers.data.delete_by_id.side_effect = exc
    connection = _connection_with_client(MagicMock())
    get_connection = MagicMock(return_value=connection)
    if failure_site == "connect":
        get_connection.side_effect = exc
    elif failure_site == "session":
        connection.session.return_value.__enter__.side_effect = exc
        connection.session.side_effect = None
    report = MagicMock(side_effect=RuntimeError(private) if failure_site == "reporter" else None)
    monkeypatch.setattr(documents, "get_connection", get_connection)
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    monkeypatch.setattr(documents.runtime, "report_runtime_exception", report)
    sql = MagicMock()
    monkeypatch.setattr(documents, "_delete_sql_row", sql)

    result = await getattr(documents, helper)("fake-private-curator", doc_id)

    assert result["success"] is False
    assert result["error"]["code"] == "DELETE_FAILED"
    assert result["message"] == "The paper could not be deleted. Please try again."
    assert private not in repr(result)
    if step == "parent_object":
        assert result["deleted"] is False
    else:
        assert result["chunks_deleted"] == 0
    sql.assert_not_called()
    get_connection.assert_called_once_with(caller_reports_failure=True)
    if failure_site != "connect":
        connection.session.assert_called_once_with(caller_reports_failure=True)
    report.assert_called_once()
    (error,) = report.call_args.args
    assert error.__context__ is None and error.__cause__ is None
    assert report.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_index_failed",
        "context": {
            "document_id_hash": hash_sentry_identifier(doc_id), "step": step, "exception_type": "RuntimeError",
        },
        "fingerprint": ["paper_delete_index_failed", step, "RuntimeError"],
        "include_request": False,
    }
    assert caplog.records and all(record.sentry_skip_event for record in caplog.records)
    for sensitive in (doc_id, private, "fake-private-curator"):
        assert sensitive not in repr(report.call_args)
        assert sensitive not in repr([vars(record) for record in caplog.records])


@pytest.mark.asyncio
async def test_delete_document_cancel_during_chunk_wipe_drains_index_and_sql(monkeypatch):
    wipe_entered = threading.Event()
    resume_wipe = threading.Event()
    sql_entered = threading.Event()
    resume_sql = threading.Event()
    events: list[str] = []
    session_open = False

    @contextmanager
    def _tracked_session(*, caller_reports_failure):
        assert caller_reports_failure is True
        nonlocal session_open
        session_open = True
        try:
            yield MagicMock()
        finally:
            session_open = False
            events.append("session_closed")

    connection = MagicMock()
    connection.session.side_effect = _tracked_session

    def _delete_many(**_kwargs):
        wipe_entered.set()
        assert resume_wipe.wait(timeout=5)
        assert session_open is True
        events.append("chunks")
        return SimpleNamespace(successful=2, matches=2, failed=0)

    def _delete_by_id(_document_id):
        assert session_open is True
        events.append("parent")
        return True

    def _delete_sql(_user_id, _document_id, **_kwargs):
        sql_entered.set()
        assert resume_sql.wait(timeout=5)
        events.append("sql")
        return True

    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.side_effect = _delete_many
    papers.data.delete_by_id.side_effect = _delete_by_id
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: connection)
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    monkeypatch.setattr(documents, "_delete_sql_row", _delete_sql)

    task = asyncio.create_task(documents.delete_document("user-1", "doc-1"))
    try:
        assert await asyncio.to_thread(wipe_entered.wait, 5)
        task.cancel("first cancel")
        await asyncio.sleep(0.02)
        task.cancel("second cancel")
        await asyncio.sleep(0.02)
        assert not task.done()
        assert session_open is True

        resume_wipe.set()
        assert await asyncio.to_thread(sql_entered.wait, 5)
        task.cancel("third cancel during sql")
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        resume_wipe.set()
        resume_sql.set()

    with pytest.raises(asyncio.CancelledError, match="first cancel"):
        await asyncio.wait_for(task, timeout=5)

    assert events == ["chunks", "parent", "session_closed", "sql"]


@pytest.mark.asyncio
async def test_delete_document_cancel_during_incomplete_chunk_wipe_retains_owners(monkeypatch):
    wipe_entered = threading.Event()
    resume_wipe = threading.Event()

    def _delete_many(**_kwargs):
        wipe_entered.set()
        assert resume_wipe.wait(timeout=5)
        return SimpleNamespace(successful=1, matches=2, failed=1)

    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.side_effect = _delete_many
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    delete_sql_row = MagicMock()
    monkeypatch.setattr(documents, "_delete_sql_row", delete_sql_row)
    report = MagicMock()
    monkeypatch.setattr(documents.runtime, "report_runtime_exception", report)

    task = asyncio.create_task(documents.delete_document("user-1", "doc-1"))
    try:
        assert await asyncio.to_thread(wipe_entered.wait, 5)
        task.cancel("cancel during incomplete wipe")
        await asyncio.sleep(0.02)
        assert not task.done()
    finally:
        resume_wipe.set()

    with pytest.raises(asyncio.CancelledError, match="cancel during incomplete wipe"):
        await asyncio.wait_for(task, timeout=5)

    report.assert_called_once()
    papers.data.delete_by_id.assert_not_called()
    delete_sql_row.assert_not_called()


@pytest.mark.asyncio
async def test_delete_paper_chunks_cancel_drains_worker_before_closing_session(monkeypatch):
    wipe_entered = threading.Event()
    resume_wipe = threading.Event()
    session_open = False
    wipe_finished_while_open = False

    @contextmanager
    def _tracked_session(*, caller_reports_failure):
        assert caller_reports_failure is True
        nonlocal session_open
        session_open = True
        try:
            yield MagicMock()
        finally:
            session_open = False

    connection = MagicMock()
    connection.session.side_effect = _tracked_session

    def _delete_many(**_kwargs):
        nonlocal wipe_finished_while_open
        wipe_entered.set()
        assert resume_wipe.wait(timeout=5)
        wipe_finished_while_open = session_open
        return SimpleNamespace(successful=2, matches=2, failed=0)

    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.side_effect = _delete_many
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: connection)
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))

    task = asyncio.create_task(documents.delete_paper_chunks("user-1", "doc-1"))
    try:
        assert await asyncio.to_thread(wipe_entered.wait, 5)
        task.cancel("stop wipe")
        await asyncio.sleep(0.02)
        task.cancel("stop wipe again")
        await asyncio.sleep(0.02)
        assert not task.done()
        assert session_open is True
    finally:
        resume_wipe.set()

    with pytest.raises(asyncio.CancelledError, match="stop wipe"):
        await asyncio.wait_for(task, timeout=5)

    assert wipe_finished_while_open is True
    assert session_open is False
    papers.data.delete_by_id.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("helper_name", ["delete_document", "delete_paper_chunks"])
async def test_delete_helpers_cancelled_before_submission_do_not_start_destructive_work(
    monkeypatch, helper_name,
):
    chunks, papers = MagicMock(), MagicMock()
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    delete_sql_row = MagicMock()
    monkeypatch.setattr(documents, "_delete_sql_row", delete_sql_row)

    helper = getattr(documents, helper_name)
    task = asyncio.create_task(helper("user-1", "doc-1"))
    task.cancel("cancelled before submission")
    with pytest.raises(asyncio.CancelledError, match="cancelled before submission"):
        await task

    chunks.data.delete_many.assert_not_called()
    papers.data.delete_by_id.assert_not_called()
    delete_sql_row.assert_not_called()


@pytest.mark.asyncio
async def test_drain_shielded_preserves_cancellation_when_on_cancelled_error_fails():
    from src.lib.document_cleanup import drain_shielded

    entered = asyncio.Event()
    resume = asyncio.Event()
    callback_called = False

    async def _failing_cleanup():
        entered.set()
        await resume.wait()
        raise RuntimeError("cleanup boom")

    def _failing_observer(_exc: Exception) -> None:
        nonlocal callback_called
        callback_called = True
        raise RuntimeError("observer boom")

    task = asyncio.create_task(
        drain_shielded(_failing_cleanup(), on_cancelled_error=_failing_observer)
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel("original cancel")
    await asyncio.sleep(0)
    assert not task.done()

    resume.set()
    with pytest.raises(asyncio.CancelledError, match="original cancel"):
        await asyncio.wait_for(task, timeout=2)

    assert callback_called is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "helper_name",
    ["delete_paper_chunks", "delete_paper_object", "delete_document"],
)
async def test_delete_helpers_cancel_before_submission_when_caller_already_cancelling(
    monkeypatch, helper_name,
):
    chunks, papers = MagicMock(), MagicMock()
    connection = _connection_with_client(MagicMock())
    get_conn = MagicMock(return_value=connection)
    monkeypatch.setattr(documents, "get_connection", get_conn)
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    delete_sql_row = MagicMock()
    monkeypatch.setattr(documents, "_delete_sql_row", delete_sql_row)

    helper = getattr(documents, helper_name)

    async def _run_with_pending_cancel():
        current = asyncio.current_task()
        assert current is not None
        current.cancel("before helper")
        return await helper("user-1", "doc-1")

    with pytest.raises(asyncio.CancelledError, match="before helper"):
        await asyncio.create_task(_run_with_pending_cancel())

    get_conn.assert_not_called()
    connection.session.assert_not_called()
    chunks.data.delete_many.assert_not_called()
    papers.data.delete_by_id.assert_not_called()
    delete_sql_row.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failing_callback", ["on_cancel", "on_cancelled_error"])
async def test_drain_shielded_preserves_cancellation_when_callbacks_raise_cancelled_error(
    failing_callback,
):
    from src.lib.document_cleanup import drain_shielded

    entered = asyncio.Event()
    resume = asyncio.Event()
    cleanup_finished = False

    async def _cleanup():
        nonlocal cleanup_finished
        entered.set()
        await resume.wait()
        cleanup_finished = True
        if failing_callback == "on_cancelled_error":
            raise RuntimeError("cleanup boom")

    def _bad_on_cancel() -> None:
        raise asyncio.CancelledError("bogus on_cancel")

    def _bad_on_error(_exc: Exception) -> None:
        raise asyncio.CancelledError("bogus on_cancelled_error")

    task = asyncio.create_task(
        drain_shielded(
            _cleanup(),
            on_cancel=_bad_on_cancel if failing_callback == "on_cancel" else None,
            on_cancelled_error=_bad_on_error if failing_callback == "on_cancelled_error" else None,
        )
    )
    await asyncio.wait_for(entered.wait(), timeout=2)
    task.cancel("original cancel")
    await asyncio.sleep(0)
    # Even when on_cancel raises CancelledError, drain_shielded keeps draining the worker.
    assert not task.done()
    assert cleanup_finished is False

    resume.set()
    with pytest.raises(asyncio.CancelledError, match="original cancel"):
        await asyncio.wait_for(task, timeout=2)

    assert cleanup_finished is True


@pytest.mark.asyncio
async def test_drain_shielded_closes_coro_when_child_cancelled_before_start(monkeypatch):
    import gc
    import warnings
    from src.lib import document_cleanup

    coro_started = False

    async def _never_started():
        nonlocal coro_started
        coro_started = True
        return "done"

    real_create_task = document_cleanup.asyncio.create_task
    task_holder: list[asyncio.Task] = []

    def _cancel_immediately_after_create(coro, *args, **kwargs):
        child = real_create_task(coro, *args, **kwargs)
        if getattr(getattr(coro, "cr_code", None), "co_name", None) == "_guarded":
            child.cancel("child cancelled before first step")
            if task_holder:
                task_holder[0].cancel("owner cancelled after create_task")
        return child

    monkeypatch.setattr(document_cleanup.asyncio, "create_task", _cancel_immediately_after_create)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        task = real_create_task(
            document_cleanup.drain_shielded(_never_started(), started=lambda: False)
        )
        task_holder.append(task)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=2)
        gc.collect()

    assert coro_started is False
    unawaited = [
        w for w in caught
        if issubclass(w.category, RuntimeWarning) and "was never awaited" in str(w.message)
    ]
    assert unawaited == []


@pytest.mark.asyncio
async def test_delete_document_sanitizes_postgres_cleanup_warning(monkeypatch, caplog):
    import logging
    from src.lib.document_cleanup import runtime as cleanup_runtime
    from src.lib.observability.sentry import hash_sentry_identifier

    doc_id = "dddddddd-1111-2222-3333-444444444444"
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=0, matches=0, failed=0)
    papers.data.delete_by_id.return_value = True
    monkeypatch.setattr(documents, "get_connection", lambda *, caller_reports_failure: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    secret_sql_detail = "private-sql-param-value-for-curator"
    monkeypatch.setattr(
        documents,
        "_delete_sql_row",
        MagicMock(side_effect=RuntimeError(secret_sql_detail)),
    )
    report_mock = MagicMock()
    monkeypatch.setattr(cleanup_runtime, "report_runtime_exception", report_mock)

    with caplog.at_level(logging.WARNING, logger="src.lib.document_cleanup"):
        result = await documents.delete_document("user-1", doc_id)

    assert result["success"] is True
    assert result["postgres_deleted"] is False
    assert secret_sql_detail not in caplog.text
    assert doc_id not in caplog.text
    pg_warnings = [
        record for record in caplog.records
        if "Failed to delete document from PostgreSQL" in record.getMessage()
    ]
    assert len(pg_warnings) == 1
    assert "RuntimeError" in pg_warnings[0].getMessage()
    assert getattr(pg_warnings[0], "sentry_skip_event", False) is True
    report_mock.assert_called_once()
    (err,) = report_mock.call_args.args
    assert err.__cause__ is None and err.__context__ is None
    assert report_mock.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_sql_cleanup_failed",
        "context": {
            "document_id_hash": hash_sentry_identifier(doc_id),
            "exception_type": "RuntimeError",
        },
        "fingerprint": ["paper_delete_sql_cleanup_failed", "weaviate_client", "RuntimeError"],
        "include_request": False,
    }
    assert doc_id not in repr(report_mock.call_args)
    assert secret_sql_detail not in repr(report_mock.call_args)


@pytest.mark.asyncio
async def test_cli_delete_enforces_lock_active_job_and_files_before_owner(monkeypatch, tmp_path):
    from uuid import uuid4
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_id = str(uuid4())
    user_id = "user-cli-1"
    pdf_dir = tmp_path / user_id / doc_id
    pdf_dir.mkdir(parents=True)
    pdf_file = pdf_dir / "paper.pdf"
    pdf_file.write_bytes(b"%PDF-1.7\n")

    held: set[int] = set()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(f"unexpected sql {sql}")

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    main_file = SimpleNamespace(
        role="main",
        display_mode="local_pdf",
        file_path=f"{user_id}/{doc_id}/paper.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path=None,
    )
    pdf_doc = SimpleNamespace(id=UUID(doc_id), user_id=42, files=[main_file])
    db_user = SimpleNamespace(id=42, auth_sub=user_id)

    class _FakeDb:
        def get(self, _model, _pk):
            return pdf_doc

        def execute(self, statement):
            sql = str(statement)
            if "pdf_documents" in sql:
                return SimpleNamespace(scalar_one_or_none=lambda: pdf_doc)
            return SimpleNamespace(scalar_one_or_none=lambda: db_user)

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.models.sql.database.get_db", lambda: iter([_FakeDb()]))
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        lambda conn=None: _FakeDb() if conn is not None else None,
    )

    events: list[str] = []

    async def _fake_chunks(_uid, _did):
        assert held, "CLI delete must hold paper_operation_lock during chunk wipe"
        events.append("chunks")
        return {"success": True, "chunks_deleted": 2, "chunks_matched": 2}

    async def _fake_parent(_uid, _did, *, allow_missing=False):
        assert allow_missing is True
        assert not pdf_file.exists(), "Stored PDF must be removed before deleting Weaviate parent"
        events.append("parent")
        return {"success": True, "deleted": True}

    def _fake_sql(_uid, _did, *, connection=None):
        assert connection is not None
        assert not pdf_file.exists(), "Stored PDF must be removed before deleting SQL owner"
        events.append("sql")
        return True

    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", _fake_chunks)
    monkeypatch.setattr(weaviate_cli, "delete_paper_object", _fake_parent)
    monkeypatch.setattr(weaviate_cli, "_delete_sql_row", _fake_sql)

    # 1. Active job refuses CLI delete before touching Weaviate, files, or SQL.
    monkeypatch.setattr(
        "src.lib.pdf_jobs.service.get_active_job_for_document",
        lambda **_kwargs: SimpleNamespace(status="running"),
    )
    active_result = await weaviate_cli._delete_document_for_cli(user_id, doc_id)
    assert active_result["success"] is False
    assert "active" in active_result["message"].lower()
    assert pdf_file.exists()
    assert events == []
    assert held == set()

    # 2. Persistent unlink failure retains Weaviate parent and SQL owner for retry.
    monkeypatch.setattr(
        "src.lib.pdf_jobs.service.get_active_job_for_document",
        lambda **_kwargs: None,
    )
    from src.lib.document_files import service as doc_files_service
    orig_rmtree = doc_files_service.shutil.rmtree
    monkeypatch.setattr(
        doc_files_service.shutil,
        "rmtree",
        lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("locked")),
    )
    unlink_fail_result = await weaviate_cli._delete_document_for_cli(user_id, doc_id)
    assert unlink_fail_result["success"] is False
    assert unlink_fail_result["postgres_deleted"] is False
    assert pdf_file.exists()
    assert events == ["chunks"]
    assert held == set()

    # 3. Normal CLI delete completes chunks -> files -> parent -> SQL and releases lock.
    monkeypatch.setattr(doc_files_service.shutil, "rmtree", orig_rmtree)
    events.clear()
    ok_result = await weaviate_cli._delete_document_for_cli(user_id, doc_id)
    assert ok_result["success"] is True
    assert ok_result["postgres_deleted"] is True
    assert events == ["chunks", "parent", "sql"]
    assert not pdf_file.exists()
    assert held == set()


@pytest.mark.asyncio
async def test_cli_delete_ownership_preflight_runs_before_active_job_reconciliation(monkeypatch, tmp_path):
    from uuid import uuid4
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_id = str(uuid4())
    held: set[int] = set()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(sql)

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    # Document belongs to user_id=99, caller is wrong user (user_id=42).
    pdf_doc = SimpleNamespace(id=UUID(doc_id), user_id=99, files=[])
    wrong_user = SimpleNamespace(id=42, auth_sub="wrong-user")

    class _FakeDb:
        def get(self, _model, _pk):
            return pdf_doc

        def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: wrong_user)

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.models.sql.database.get_db", lambda: iter([_FakeDb()]))
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        lambda conn=None: _FakeDb() if conn is not None else None,
    )
    active_job_spy = MagicMock(side_effect=AssertionError("must not query/reconcile another owner's jobs"))
    monkeypatch.setattr("src.lib.pdf_jobs.service.get_active_job_for_document", active_job_spy)
    chunks_spy = MagicMock()
    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", chunks_spy)

    result = await weaviate_cli._delete_document_for_cli("wrong-user", doc_id)
    assert result["success"] is False
    assert "ownership mismatch" in result["message"].lower()
    active_job_spy.assert_not_called()
    chunks_spy.assert_not_called()
    assert held == set()


@pytest.mark.asyncio
async def test_cli_delete_refuses_orphan_weaviate_delete_when_tenant_dir_has_artifacts(monkeypatch, tmp_path):
    from uuid import uuid4
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_id = str(uuid4())
    user_id = "user-orphan-1"
    pdf_dir = tmp_path / user_id / doc_id
    pdf_dir.mkdir(parents=True)
    pdf_file = pdf_dir / "stranded.pdf"
    pdf_file.write_bytes(b"%PDF-1.7\n")

    held: set[int] = set()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(sql)

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    # No SQL row exists (e.g., after a pre-commit unlink failure retained Weaviate + PDF).
    class _FakeDb:
        def get(self, _model, _pk):
            return None

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.models.sql.database.get_db", lambda: iter([_FakeDb()]))
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        lambda conn=None: _FakeDb() if conn is not None else None,
    )
    chunks_spy = MagicMock()
    parent_spy = MagicMock()
    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", chunks_spy)
    monkeypatch.setattr(weaviate_cli, "delete_paper_object", parent_spy)

    result = await weaviate_cli._delete_document_for_cli(user_id, doc_id)
    assert result["success"] is False
    assert "stored files" in result["message"].lower()
    assert pdf_file.exists()
    chunks_spy.assert_not_called()
    parent_spy.assert_not_called()
    assert held == set()


@pytest.fixture
def cli_delete_storage(monkeypatch):
    """Run the CLI delete workflow with an owned paper and isolated storage."""
    from src.lib.weaviate_client import cli as weaviate_cli

    monkeypatch.setattr("src.lib.document_files.paper_lock.paper_operation_lock", lambda _: nullcontext(object()))
    monkeypatch.setattr(weaviate_cli, "_inspect_cli_sql_owner", lambda *args, **kwargs: (None, True))
    monkeypatch.setattr("src.lib.pdf_jobs.service.get_active_job_for_document", lambda **kwargs: None)
    chunks, papers = MagicMock(), MagicMock()
    chunks.data.delete_many.return_value = SimpleNamespace(successful=2, matches=2, failed=0)
    monkeypatch.setattr(documents, "get_connection", lambda **kwargs: _connection_with_client(MagicMock()))
    monkeypatch.setattr(documents, "get_user_collections", lambda *_: (chunks, papers))
    remove_files, delete_sql, report = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(weaviate_cli, "_remove_cli_owned_paper_files", remove_files)
    monkeypatch.setattr(weaviate_cli, "_delete_sql_row", delete_sql)
    monkeypatch.setattr(documents.runtime, "report_runtime_exception", report)
    return SimpleNamespace(
        chunks=chunks, papers=papers, remove_files=remove_files, delete_sql=delete_sql, report=report,
    )


@pytest.mark.parametrize("reporter_fails", [False, True])
def test_cli_delete_cmd_stored_file_failure(cli_delete_storage, reporter_fails, caplog):
    from src.lib.weaviate_client import cli as weaviate_cli

    storage = cli_delete_storage
    doc_id = "dddddddd-1111-2222-3333-444444444444"
    user_id = "fake-private-curator"
    path = f"/private/{user_id}/{doc_id}/secret.pdf"
    storage.remove_files.side_effect = PermissionError(path)
    if reporter_fails:
        storage.report.side_effect = RuntimeError("fake-private-reporter-detail")

    result = CliRunner().invoke(weaviate_cli.delete_document_cmd, [doc_id, "--user-id", user_id, "--yes"])

    assert result.exit_code == 1
    assert result.output.splitlines() == ["✗ Failed to remove stored files (PermissionError)"]
    storage.chunks.data.delete_many.assert_called_once()
    storage.remove_files.assert_called_once()
    storage.papers.data.delete_by_id.assert_not_called()
    storage.delete_sql.assert_not_called()
    storage.report.assert_called_once()
    (error,) = storage.report.call_args.args
    assert str(error) == "CLI delete failed to remove stored files"
    assert error.__cause__ is None and error.__context__ is None
    assert storage.report.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_stored_file_cleanup_failed",
        "context": {"exception_type": "PermissionError"},
        "fingerprint": ["paper_delete_stored_file_cleanup_failed", "PermissionError"],
        "include_request": False,
    }
    warnings = [record for record in caplog.records if record.name == weaviate_cli.__name__]
    assert warnings and all(record.sentry_skip_event for record in warnings)
    for private in (path, user_id, doc_id, "fake-private-reporter-detail"):
        assert private not in repr(storage.report.call_args)
        assert private not in repr([vars(record) for record in warnings])


@pytest.mark.asyncio
async def test_cli_delete_cancel_during_stored_file_failure(cli_delete_storage):
    from src.lib.weaviate_client.cli import _delete_document_for_cli

    storage = cli_delete_storage
    loop = asyncio.get_running_loop()

    def cancel_then_fail(*args, **kwargs):
        loop.call_soon_threadsafe(task.cancel, "cancel during unlink")
        raise PermissionError("fake-private-path")

    storage.remove_files.side_effect = cancel_then_fail
    storage.report.side_effect = RuntimeError("fake-private-reporter-detail")
    task = asyncio.create_task(_delete_document_for_cli("user-1", "dddddddd-1111-2222-3333-444444444444"))
    with pytest.raises(asyncio.CancelledError, match="cancel during unlink"):
        await task
    storage.report.assert_called_once()
    storage.papers.data.delete_by_id.assert_not_called()
    storage.delete_sql.assert_not_called()


def test_cli_delete_cmd_index_rejection(cli_delete_storage):
    from src.lib.weaviate_client.cli import delete_document_cmd

    storage = cli_delete_storage
    storage.chunks.data.delete_many.side_effect = RuntimeError("fake-private-index-detail")
    result = CliRunner().invoke(
        delete_document_cmd, ["dddddddd-1111-2222-3333-444444444444", "--user-id", "user-1", "--yes"],
    )
    assert result.exit_code == 1
    assert result.output.splitlines() == [f"✗ {documents.PAPER_DELETE_FAILURE_DETAIL}", "  Error: DELETE_FAILED"]
    storage.report.assert_called_once()
    assert storage.report.call_args.kwargs["operation"] == "paper_delete_index_failed"
    storage.remove_files.assert_not_called()
    storage.papers.data.delete_by_id.assert_not_called()
    storage.delete_sql.assert_not_called()


@pytest.fixture
def cli_sentry(monkeypatch):
    from functools import partial

    import sentry_sdk
    from sentry_sdk.transport import Transport

    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    sdk_init = MagicMock(wraps=partial(sentry_sdk.init, transport=MemoryTransport))
    monkeypatch.setattr(sentry_sdk, "init", sdk_init)
    return SimpleNamespace(events=events, init=sdk_init)


@pytest.mark.parametrize("failure_type", ["ConnectionError", "WeaviateEngineVersionMismatch"])
def test_cli_startup_failure_reports_once(monkeypatch, cli_sentry, caplog, failure_type):
    from src.lib.weaviate_client import cli as weaviate_cli, connection

    private_detail = "synthetic-private-weaviate-detail"
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "ERROR")
    monkeypatch.setenv("WEAVIATE_EXPECTED_VERSION", "1.31.18")
    monkeypatch.setattr(connection.WeaviateConnection, "_instance", None)
    connect = MagicMock()
    if failure_type == "ConnectionError":
        connect.side_effect = ConnectionError(private_detail)
    else:
        connect.return_value.get_meta.return_value = {"version": private_detail}
    monkeypatch.setattr(connection.weaviate, "connect_to_local", connect)

    result = CliRunner().invoke(weaviate_cli.cli, ["list-documents", "--user-id", "user-1"])

    connect.assert_called_once()
    assert result.exit_code == 1
    assert "Error: Not connected to Weaviate" in result.output
    event, = cli_sentry.events
    assert event["contexts"]["log_event"]["logger_name"] == weaviate_cli.__name__
    assert f"Failed to connect to Weaviate: {failure_type}" in caplog.messages
    assert private_detail not in json.dumps(event) + caplog.text + result.output


@pytest.mark.parametrize("reporting", ["configured", "disabled", "init_failure", "capture_failure"])
def test_cli_delete_cmd_exits_nonzero_when_sql_owner_delete_fails(monkeypatch, tmp_path, reporting, caplog, cli_sentry):
    from uuid import uuid4

    import sentry_sdk
    from src.lib.observability.sentry import hash_sentry_identifier
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_id = str(uuid4())
    user_id = "user-sqlfail-1"
    private_detail = "synthetic-private-postgres-detail"
    held: set[int] = set()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(sql)

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    pdf_doc = SimpleNamespace(id=UUID(doc_id), user_id=42, files=[])
    db_user = SimpleNamespace(id=42, auth_sub=user_id)

    class _FakeDb:
        def get(self, _model, _pk):
            return pdf_doc

        def execute(self, statement):
            if "pdf_documents" in str(statement):
                return SimpleNamespace(scalar_one_or_none=lambda: pdf_doc)
            return SimpleNamespace(scalar_one_or_none=lambda: db_user)

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.models.sql.database.get_db", lambda: iter([_FakeDb()]))
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        lambda conn=None: _FakeDb() if conn is not None else None,
    )
    monkeypatch.setattr("src.lib.pdf_jobs.service.get_active_job_for_document", lambda **_kw: None)

    async def _ok_chunks(_uid, _did):
        return {"success": True, "chunks_deleted": 0, "chunks_matched": 0}

    async def _ok_parent(_uid, _did, *, allow_missing=False):
        return {"success": True, "deleted": True}

    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", _ok_chunks)
    monkeypatch.setattr(weaviate_cli, "delete_paper_object", _ok_parent)
    monkeypatch.setattr(
        weaviate_cli,
        "_delete_sql_row",
        MagicMock(side_effect=RuntimeError(f"{private_detail} {doc_id} {user_id}")),
    )

    if reporting == "disabled":
        monkeypatch.setenv("SENTRY_DSN", "")
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "WARNING")
    if reporting == "init_failure":
        cli_sentry.init.side_effect = RuntimeError("synthetic-private-init-detail")
    capture = MagicMock(side_effect=RuntimeError("synthetic-private-capture-detail"))
    if reporting == "capture_failure":
        monkeypatch.setattr(sentry_sdk, "capture_exception", capture)

    private_key = "synthetic-private-weaviate-key"
    args = ["--api-key", private_key, "delete-document", doc_id, "--user-id", user_id, "--yes"]
    # A standalone process exposes these arguments to SDK integrations as well as to Click.
    monkeypatch.setattr("sys.argv", ["weaviate", *args])
    monkeypatch.setattr(weaviate_cli, "connect_to_weaviate", lambda *_, caller_reports_failure: None)
    cli_result = CliRunner().invoke(weaviate_cli.cli, args)
    assert cli_result.exit_code == 1
    assert "Failed to delete document record from PostgreSQL" in cli_result.output
    assert held == set()
    assert cli_sentry.init.call_count == (0 if reporting == "disabled" else 1)
    if reporting == "capture_failure":
        capture.assert_called_once()
    assert "synthetic-private" not in caplog.text + cli_result.output
    if reporting == "configured":
        event, = cli_sentry.events
        assert event["fingerprint"] == ["paper_delete_sql_cleanup_failed", "weaviate_client", "RuntimeError"]
        assert event["contexts"]["runtime_exception"]["document_id_hash"] == hash_sentry_identifier(doc_id)
        assert "sys.argv" not in event.get("extra", {})
        serialized = json.dumps(event)
        assert all(detail not in serialized for detail in (private_detail, private_key, doc_id, user_id))
    else:
        assert cli_sentry.events == []


@pytest.mark.asyncio
async def test_cli_delete_cancel_during_preflight_worker_drains_before_lock_release(monkeypatch, tmp_path):
    from uuid import uuid4
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_id = str(uuid4())
    held: set[int] = set()
    events: list[str] = []
    worker_entered = threading.Event()
    resume_worker = threading.Event()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                events.append("unlock")
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(sql)

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    def _blocking_inspect(_user_id, _doc_uuid, *, connection=None):
        worker_entered.set()
        assert resume_worker.wait(timeout=5)
        events.append("preflight_done")
        return None, False

    chunks_spy = MagicMock()
    monkeypatch.setattr(weaviate_cli, "_inspect_cli_sql_owner", _blocking_inspect)
    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", chunks_spy)

    task = asyncio.create_task(weaviate_cli._delete_document_for_cli("user-1", doc_id))
    try:
        assert await asyncio.to_thread(worker_entered.wait, 5)
        task.cancel("cancel during cli preflight")
        await asyncio.sleep(0.02)
        assert not task.done()
        assert events == []
    finally:
        resume_worker.set()

    with pytest.raises(asyncio.CancelledError, match="cancel during cli preflight"):
        await asyncio.wait_for(task, timeout=5)

    assert events == ["preflight_done", "unlock"]
    chunks_spy.assert_not_called()
    assert held == set()


@pytest.mark.asyncio
async def test_cli_delete_normalizes_undashed_uuid_for_weaviate_calls(monkeypatch, tmp_path):
    from uuid import uuid4
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_uuid = uuid4()
    undashed_id = doc_uuid.hex
    canonical_id = str(doc_uuid)
    user_id = "user-uuid-norm"
    held: set[int] = set()

    class _FakeLockConn:
        def execute(self, statement, params):
            sql = str(statement)
            key = params["key"]
            if "pg_try_advisory_lock" in sql:
                taken = key not in held
                held.add(key)
                return SimpleNamespace(scalar_one=lambda: taken)
            if "pg_advisory_unlock" in sql:
                held.discard(key)
                return SimpleNamespace(scalar_one=lambda: True)
            raise AssertionError(sql)

        def commit(self):
            pass

        def close(self):
            pass

        def invalidate(self):
            pass

    monkeypatch.setattr(
        "src.models.sql.database.engine",
        SimpleNamespace(connect=lambda: _FakeLockConn()),
        raising=False,
    )
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))

    pdf_doc = SimpleNamespace(id=doc_uuid, user_id=42, files=[])
    db_user = SimpleNamespace(id=42, auth_sub=user_id)

    class _FakeDb:
        def get(self, _model, _pk):
            return pdf_doc

        def execute(self, statement):
            if "pdf_documents" in str(statement):
                return SimpleNamespace(scalar_one_or_none=lambda: pdf_doc)
            return SimpleNamespace(scalar_one_or_none=lambda: db_user)

        def rollback(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr("src.models.sql.database.get_db", lambda: iter([_FakeDb()]))
    monkeypatch.setattr(
        "src.lib.document_files.paper_lock.open_paper_lock_session",
        lambda conn=None: _FakeDb() if conn is not None else None,
    )
    monkeypatch.setattr("src.lib.pdf_jobs.service.get_active_job_for_document", lambda **_kw: None)

    seen_ids: dict[str, str] = {}

    async def _fake_chunks(_uid, did):
        seen_ids["chunks"] = did
        return {"success": True, "chunks_deleted": 1, "chunks_matched": 1}

    async def _fake_parent(_uid, did, *, allow_missing=False):
        seen_ids["parent"] = did
        return {"success": True, "deleted": True}

    def _fake_sql(_uid, did, *, connection=None):
        assert connection is not None
        seen_ids["sql"] = did
        return True

    monkeypatch.setattr(weaviate_cli, "delete_paper_chunks", _fake_chunks)
    monkeypatch.setattr(weaviate_cli, "delete_paper_object", _fake_parent)
    monkeypatch.setattr(weaviate_cli, "_delete_sql_row", _fake_sql)

    result = await weaviate_cli._delete_document_for_cli(user_id, undashed_id)
    assert result["success"] is True
    assert result["documentId"] == canonical_id
    assert seen_ids == {
        "chunks": canonical_id,
        "parent": canonical_id,
        "sql": canonical_id,
    }
    assert held == set()


def _readable_file(start: int, end: int, *, file_id: str = "file-1", role: str = "main"):
    from src.lib.document_files.readable import ReadableFile

    return ReadableFile(
        file_id=file_id,
        display_name=f"{file_id}.pdf",
        role=role,
        chunk_index_start=start,
        chunk_index_end=end,
        kind="PDF",
        label=f"{file_id}.pdf",
        pages_trusted=True,
        converted_artifact_id=None,
        converted_artifact_sha256=None,
    )


def _flatten_filter_leaves(flt):
    leaves = getattr(flt, "filters", None)
    if leaves is None:
        return [(flt.target, flt.operator, flt.value)]
    result = []
    for child in leaves:
        result.extend(_flatten_filter_leaves(child))
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("include_chunks", [True, False])
async def test_get_document_only_queries_requested_previews(include_chunks):
    from src.lib.document_files.readable import ReadableFiles, ReadingScope

    doc_uuid = "00000000-0000-0000-0000-000000000999"
    doc_response = SimpleNamespace(
        uuid=doc_uuid,
        properties={
            "filename": "paper.pdf",
            "chunkCount": 0,
            "vectorCount": 0,
            "metadata": {},
            "schemaVersion": "1.2.3",
        },
    )

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[])
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = doc_response
    connection = _connection_with_client(MagicMock())

    db_user = MagicMock()
    db_user.id = 101
    db_lookup = MagicMock()
    db_lookup.scalar_one_or_none.return_value = db_user
    db_session = MagicMock()
    db_session.execute.return_value = db_lookup
    db_session.scalar.return_value = "library"
    db_session.close = MagicMock()

    def _mock_get_db():
        yield db_session

    readable = ReadableFiles(doc_uuid, (_readable_file(0, 2),))
    readable_mock = MagicMock(return_value=readable)

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.readable_files_in_session", readable_mock), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()), \
         patch("src.lib.weaviate_helpers.get_tenant_name", return_value="tenant-1"):
        result = await documents.get_document("user-1", doc_uuid, include_chunks=include_chunks)

    if include_chunks:
        readable_mock.assert_called_once_with(
            db_session, doc_uuid, "user-1", scope=ReadingScope.ALL_READY_FILES,
        )
        chunk_collection.query.fetch_objects.assert_called_once()
        query = chunk_collection.query.fetch_objects.call_args.kwargs
        leaves = _flatten_filter_leaves(query["filters"])
        assert ("documentId", doc_uuid) in [(t, v) for t, _, v in leaves]
        assert ("chunkIndex", 0) in [(t, v) for t, _, v in leaves]
        assert ("chunkIndex", 2) in [(t, v) for t, _, v in leaves]
    else:
        readable_mock.assert_not_called()
        chunk_collection.query.fetch_objects.assert_not_called()
    assert result["document"]["id"] == doc_uuid
    assert result["chunks"] == []
    assert result["total_chunks"] == 0
    assert result["schema_version"] == "1.2.3"
    assert set(result) == {"document", "chunks", "total_chunks", "schema_version"}


@pytest.mark.asyncio
async def test_get_document_parses_chunk_metadata_without_retired_detail_fields():
    from src.lib.document_files.readable import ReadableFiles

    doc_uuid = "00000000-0000-0000-0000-000000000998"
    chunk_uuid_1 = "00000000-0000-0000-0000-000000000111"
    chunk_uuid_2 = "00000000-0000-0000-0000-000000000222"

    doc_response = SimpleNamespace(
        uuid=doc_uuid,
        properties={
            "filename": "paper.pdf",
            "chunkCount": 4,
            "vectorCount": 2,
            "metadata": '{"schema_version":"2.4.0","species":"WB"}',
            "schemaVersion": "1.0.0",
        },
    )
    chunks_response = SimpleNamespace(
        objects=[
            SimpleNamespace(
                uuid=chunk_uuid_1,
                properties={
                    "documentId": UUID(doc_uuid),
                    "chunkIndex": 0,
                    "content": "intro",
                    "elementType": "paragraph",
                    "pageNumber": 1,
                    "sectionTitle": "Intro",
                    "metadata": '{"section":"intro"}',
                    "embeddingModel": "text-embedding-3-large",
                    "embeddingTimestamp": "2026-02-01T00:00:00Z",
                },
            ),
            SimpleNamespace(
                uuid=chunk_uuid_2,
                properties={
                    "documentId": doc_uuid,
                    "chunkIndex": 1,
                    "content": "methods",
                    "elementType": "paragraph",
                    "pageNumber": 2,
                    "sectionTitle": "Methods",
                    "metadata": "not-json",
                    "embeddingModel": "text-embedding-3-small",
                    "embeddingTimestamp": "bad-timestamp",
                },
            ),
        ]
    )

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = chunks_response
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = doc_response
    connection = _connection_with_client(MagicMock())

    db_user = MagicMock()
    db_user.id = 202
    db_lookup = MagicMock()
    db_lookup.scalar_one_or_none.return_value = db_user
    db_session = MagicMock()
    db_session.execute.return_value = db_lookup
    db_session.scalar.return_value = "library"
    db_session.close = MagicMock()

    def _mock_get_db():
        yield db_session

    readable = ReadableFiles(doc_uuid, (_readable_file(0, 1),))

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.readable_files_in_session", return_value=readable), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()), \
         patch("src.lib.weaviate_helpers.get_tenant_name", return_value="tenant-2"):
        result = await documents.get_document("user-2", doc_uuid)

    assert result["document"]["metadata"]["schema_version"] == "2.4.0"
    assert result["chunks"][0]["document_id"] == doc_uuid
    assert result["chunks"][0]["metadata"] == {"section": "intro"}
    assert result["chunks"][1]["metadata"] is None
    assert result["schema_version"] == "2.4.0"
    assert set(result) == {"document", "chunks", "total_chunks", "schema_version"}


@pytest.mark.asyncio
async def test_get_document_preview_skips_chunk_query_when_no_files_are_readable():
    from src.lib.document_files.readable import ReadableFiles

    doc_uuid = "00000000-0000-0000-0000-000000000997"
    doc_response = SimpleNamespace(
        uuid=doc_uuid,
        properties={"filename": "paper.pdf", "chunkCount": 3, "vectorCount": 3, "metadata": {}},
    )
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = doc_response
    connection = _connection_with_client(MagicMock())

    db_session = MagicMock()
    db_session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=303)
    db_session.scalar.return_value = "library"

    def _mock_get_db():
        yield db_session

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.readable_files_in_session", return_value=ReadableFiles(doc_uuid, ())), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()), \
         patch("src.lib.weaviate_helpers.get_tenant_name", return_value="tenant-3"):
        result = await documents.get_document("user-3", doc_uuid, include_chunks=True)

    chunk_collection.query.fetch_objects.assert_not_called()
    assert result["chunks"] == []


@pytest.mark.asyncio
async def test_get_document_preview_fails_closed_when_sql_paper_missing():
    from src.lib.document_files.readable import ReadableFilesError

    doc_uuid = "00000000-0000-0000-0000-000000000996"
    doc_response = SimpleNamespace(
        uuid=doc_uuid,
        properties={"filename": "orphan.pdf", "chunkCount": 2, "vectorCount": 2, "metadata": {}},
    )
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = doc_response
    connection = _connection_with_client(MagicMock())

    db_session = MagicMock()
    db_session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=404)
    db_session.scalar.return_value = None

    def _mock_get_db():
        yield db_session

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()), \
         patch("src.lib.weaviate_helpers.get_tenant_name", return_value="tenant-4"):
        with pytest.raises(ReadableFilesError, match="not a paper of this user"):
            await documents.get_document("user-4", doc_uuid, include_chunks=True)

    chunk_collection.query.fetch_objects.assert_not_called()


@pytest.mark.asyncio
async def test_get_document_preview_normalizes_undashed_uuid_and_applies_multi_range_filter():
    from src.lib.document_files.readable import ReadableFiles, ReadingScope, reading_scope

    doc_uuid = "00000000-0000-0000-0000-000000000995"
    undashed = UUID(doc_uuid).hex
    doc_response = SimpleNamespace(
        uuid=doc_uuid,
        properties={"filename": "paper.pdf", "chunkCount": 9, "vectorCount": 9, "metadata": {}},
    )
    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[])
    pdf_collection = MagicMock()
    pdf_collection.query.fetch_object_by_id.return_value = doc_response
    connection = _connection_with_client(MagicMock())

    db_session = MagicMock()
    db_session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=505)
    db_session.scalar.return_value = "library"

    def _mock_get_db():
        yield db_session

    readable = ReadableFiles(
        doc_uuid,
        (
            _readable_file(0, 2, file_id="main", role="main"),
            _readable_file(6, 8, file_id="supp", role="supplement"),
        ),
    )
    readable_mock = MagicMock(return_value=readable)

    with reading_scope(ReadingScope.MAIN_FILE_ONLY), \
         patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.readable_files_in_session", readable_mock), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(chunk_collection, pdf_collection)), \
         patch("src.lib.weaviate_client.documents.asyncio.get_event_loop", return_value=_event_loop_with_sync_executor()), \
         patch("src.lib.weaviate_helpers.get_tenant_name", return_value="tenant-5"):
        await documents.get_document("user-5", undashed, include_chunks=True)

    readable_mock.assert_called_once_with(
        db_session, doc_uuid, "user-5", scope=ReadingScope.ALL_READY_FILES,
    )
    query = chunk_collection.query.fetch_objects.call_args.kwargs
    leaves = _flatten_filter_leaves(query["filters"])
    assert [(t, v) for t, _, v in leaves] == [
        ("documentId", doc_uuid),
        ("chunkIndex", 0),
        ("chunkIndex", 2),
        ("chunkIndex", 6),
        ("chunkIndex", 8),
    ]


def test_cli_get_document_sanitizes_readable_lookup_sqlalchemy_error(monkeypatch, caplog):
    from sqlalchemy.exc import OperationalError
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_uuid = "00000000-0000-0000-0000-000000000994"
    user_id = "user-cli-db-error"
    private_driver_detail = "synthetic-private-db-driver-detail"

    db_session = MagicMock()
    db_session.execute.return_value.scalar_one_or_none.return_value = SimpleNamespace(id=606)
    db_session.scalar.return_value = "library"

    def _mock_get_db():
        yield db_session

    def _failing_readable(*_args, **_kwargs):
        raise OperationalError(
            "SELECT id FROM pdf_document_files WHERE document_id = :doc_id",
            {"doc_id": doc_uuid},
            RuntimeError(private_driver_detail),
        )

    connection_mock = MagicMock()
    report_mock = MagicMock(return_value=True)
    monkeypatch.setattr(weaviate_cli, "connect_to_weaviate", lambda *_, caller_reports_failure: None)
    monkeypatch.setattr(weaviate_cli.runtime, "report_runtime_exception", report_mock)

    with caplog.at_level("WARNING"), \
         patch("src.lib.weaviate_client.documents.get_db", _mock_get_db), \
         patch("src.lib.weaviate_client.documents.readable_files_in_session", side_effect=_failing_readable), \
         patch("src.lib.weaviate_client.documents.get_connection", connection_mock):
        result = CliRunner().invoke(
            weaviate_cli.cli,
            ["get-document", doc_uuid, "--user-id", user_id, "--show-chunks"],
        )

    assert result.exit_code == 1
    assert "Error getting document: database lookup failed (OperationalError)" in result.output
    connection_mock.assert_not_called()
    db_session.rollback.assert_called_once()
    db_session.close.assert_called_once()
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "cli_get_document_db_lookup_failed",
        "context": {"exception_type": "OperationalError"},
        "fingerprint": ["cli_get_document_db_lookup_failed", "OperationalError"],
        "include_request": False,
    }
    combined = f"{result.output}\n{caplog.text}\n{report_mock.call_args!r}"
    for leaked in ("SELECT", "pdf_document_files", doc_uuid, user_id, private_driver_detail):
        assert leaked not in combined


@pytest.mark.asyncio
async def test_cli_delete_sql_exception_reports_sanitized_sentry_event():
    """Post-Weaviate SQL failure in CLI delete emits one sanitized paper_delete_sql_cleanup_failed Sentry event."""
    from contextlib import asynccontextmanager
    from unittest.mock import AsyncMock
    from src.lib.observability.sentry import hash_sentry_identifier
    from src.lib.weaviate_client import cli as weaviate_cli

    doc_uuid = "55555555-6666-7777-8888-999999999999"
    secret_detail = "private-cli-postgres-detail"

    @asynccontextmanager
    async def _lock(_doc_id):
        yield object()

    def _boom_sql(*_args, **_kwargs):
        raise RuntimeError(f"{secret_detail} {doc_uuid}")

    report_mock = MagicMock(return_value=True)
    with patch("src.lib.document_files.paper_lock.paper_operation_lock", _lock), \
         patch.object(weaviate_cli, "_inspect_cli_sql_owner", return_value=(None, True)), \
         patch("src.lib.pdf_jobs.service.get_active_job_for_document", return_value=None), \
         patch.object(weaviate_cli, "delete_paper_chunks", AsyncMock(return_value={"success": True, "chunks_deleted": 2, "chunks_matched": 2})), \
         patch.object(weaviate_cli, "_remove_cli_owned_paper_files", return_value=None), \
         patch.object(weaviate_cli, "delete_paper_object", AsyncMock(return_value={"success": True, "deleted": True})), \
         patch.object(weaviate_cli, "_delete_sql_row", side_effect=_boom_sql), \
         patch("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock):
        result = await weaviate_cli._delete_document_for_cli("user-1", doc_uuid)

    assert result["success"] is False
    assert result["postgres_deleted"] is False
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs == {
        "component": "weaviate_client",
        "operation": "paper_delete_sql_cleanup_failed",
        "context": {
            "document_id_hash": hash_sentry_identifier(doc_uuid),
            "exception_type": "RuntimeError",
        },
        "fingerprint": ["paper_delete_sql_cleanup_failed", "weaviate_client", "RuntimeError"],
        "include_request": False,
    }
    assert doc_uuid not in repr(report_mock.call_args)
    assert secret_detail not in repr(report_mock.call_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("present", [True, False])
async def test_document_exists_checks_tenant_collection_without_opening_sql_session(present):
    doc_uuid = "00000000-0000-0000-0000-000000000997"
    pdf_collection = MagicMock()
    pdf_collection.data.exists.return_value = present
    client = MagicMock()
    connection = MagicMock()
    connection.session.return_value.__enter__.return_value = client
    connection.session.return_value.__exit__.return_value = False

    def _forbid_sql():
        raise AssertionError("document_exists must not open a SQL session")

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection) as get_conn, \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(MagicMock(), pdf_collection)) as get_cols, \
         patch("src.lib.weaviate_client.documents.get_db", _forbid_sql):
        result = await documents.document_exists("user-1", doc_uuid)

    assert result is present
    get_conn.assert_called_once_with(caller_reports_failure=True)
    connection.session.assert_called_once_with(caller_reports_failure=True)
    get_cols.assert_called_once_with(client, "user-1")
    pdf_collection.data.exists.assert_called_once_with(doc_uuid)


@pytest.mark.asyncio
async def test_document_exists_validates_inputs_connection_and_result_type(caplog):
    import logging

    doc_uuid = "00000000-0000-0000-0000-000000000998"

    with pytest.raises(ValueError, match="user_id"):
        await documents.document_exists("   ", doc_uuid)

    with pytest.raises(ValueError, match="document_id"):
        await documents.document_exists("user-1", "   ")

    with pytest.raises(ValueError):
        await documents.document_exists("user-1", "not-a-uuid")

    with patch("src.lib.weaviate_client.documents.get_connection", return_value=None):
        with pytest.raises(RuntimeError, match="No Weaviate connection"):
            await documents.document_exists("user-1", doc_uuid)

    pdf_collection = MagicMock()
    pdf_collection.data.exists.return_value = None
    connection = _connection_with_client(MagicMock())
    with patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(MagicMock(), pdf_collection)):
        with pytest.raises(TypeError, match="non-boolean"):
            await documents.document_exists("user-1", doc_uuid)

    secret_error = ConnectionError("private weaviate outage")
    pdf_collection.data.exists.side_effect = secret_error
    with caplog.at_level(logging.ERROR), \
         patch("src.lib.weaviate_client.documents.get_connection", return_value=connection), \
         patch("src.lib.weaviate_client.documents.get_user_collections", return_value=(MagicMock(), pdf_collection)):
        with pytest.raises(ConnectionError) as raised:
            await documents.document_exists("user-1", doc_uuid)

    assert raised.value is secret_error
    assert "private weaviate outage" not in caplog.text
