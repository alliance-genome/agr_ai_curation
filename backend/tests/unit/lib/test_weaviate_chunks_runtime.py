"""Runtime branch tests for Weaviate chunk helpers."""

import asyncio
from contextlib import contextmanager
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import grpc
import pytest
from weaviate.exceptions import WeaviateQueryError

import src.lib.weaviate_client.chunks as chunks
from tests.readable_files_support import single_file


def _connection_with_client(client):
    @contextmanager
    def _session():
        yield client

    connection = MagicMock()
    connection.session.side_effect = _session
    return connection


def _sync_to_thread(monkeypatch):
    async def _immediate(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(asyncio, "to_thread", _immediate)


def test_store_chunks_requires_user_id():
    with pytest.raises(ValueError):
        chunks.store_chunks("doc-1", [], "")


def test_store_chunks_requires_connection(monkeypatch):
    monkeypatch.setattr(chunks, "get_connection", lambda: None)
    with pytest.raises(RuntimeError):
        chunks.store_chunks("doc-1", [], "user-1")


def test_store_chunks_success_with_preview_and_doc_items():
    chunk_collection = MagicMock()
    chunk_collection.data.insert_many.return_value = SimpleNamespace(errors=None)
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    payload = [
        {
            "content": "This is a long paragraph " * 120,
            "element_type": "NarrativeText",
            "page_number": 2,
            "section_title": "Results",
            "metadata": {"section_title": "Results"},
            "doc_items": [{"id": "bbox-1"}],
        },
        {
            "content": "Short second chunk",
            "has_table": True,
            "has_image": False,
        },
    ]

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.store_chunks("doc-1", payload, "user-1")

    assert result["success"] is True
    assert result["chunkCount"] == 2
    assert len(result["chunkIds"]) == 2
    chunk_collection.data.insert_many.assert_called_once()
    inserted_objects = chunk_collection.data.insert_many.call_args.args[0]
    assert len(inserted_objects) == 2
    assert inserted_objects[0].properties["contentPreview"].endswith("...")
    assert "docItemProvenance" in inserted_objects[0].properties
    assert inserted_objects[1].properties["elementType"] == "NarrativeText"
    assert inserted_objects[1].properties["pageNumber"] is None
    pdf_collection.data.update.assert_called_once()


def test_store_chunks_returns_error_payload_on_insert_failure():
    chunk_collection = MagicMock()
    chunk_collection.data.insert_many.side_effect = RuntimeError("insert failed")
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.store_chunks("doc-1", [{"content": "abc"}], "user-1")

    assert result["success"] is False
    assert result["error"]["code"] == "CHUNK_STORE_FAILED"
    assert "insert failed" in result["message"]


def test_delete_chunks_requires_user_id():
    with pytest.raises(ValueError):
        chunks.delete_chunks("doc-1", "")


def test_delete_chunks_success():
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.return_value = {"results": {"successful": 3}}
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.delete_chunks("doc-1", "user-1")

    assert result["success"] is True
    assert result["deletedCount"] == 3
    pdf_collection.data.update.assert_called_once()
    chunk_collection.data.delete_many.assert_called_once()


def test_delete_chunks_failure_returns_error_payload():
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.side_effect = RuntimeError("delete failed")
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.delete_chunks("doc-1", "user-1")

    assert result["success"] is False
    assert result["error"]["code"] == "CHUNK_DELETE_FAILED"


def test_update_chunk_embeddings_requires_user_id():
    with pytest.raises(ValueError):
        chunks.update_chunk_embeddings("chunk-1", [0.1], "")


def test_update_chunk_embeddings_success():
    chunk_collection = MagicMock()
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.update_chunk_embeddings("chunk-1", [0.1, 0.2], "user-1")

    assert result["success"] is True
    assert result["chunkId"] == "chunk-1"
    chunk_collection.data.update.assert_called_once_with(
        uuid="chunk-1",
        properties={},
        vector=[0.1, 0.2],
    )


def test_update_chunk_embeddings_failure_returns_error_payload():
    chunk_collection = MagicMock()
    chunk_collection.data.update.side_effect = RuntimeError("vector write failed")
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = chunks.update_chunk_embeddings("chunk-1", [0.1], "user-1")

    assert result["success"] is False
    assert result["error"]["code"] == "EMBEDDING_UPDATE_FAILED"


@pytest.mark.asyncio
async def test_get_chunks_requires_user_id():
    with pytest.raises(ValueError):
        await chunks.get_chunks("doc-1", {"page": 1, "page_size": 10}, "", readable=single_file("doc-1"))


@pytest.mark.asyncio
async def test_get_chunks_success_parses_metadata_and_doc_items(monkeypatch):
    _sync_to_thread(monkeypatch)

    page_response = SimpleNamespace(
        objects=[
            SimpleNamespace(
                uuid="chunk-uuid-1",
                properties={
                    "chunkIndex": 0,
                    "content": "Alpha beta",
                    "contentPreview": "Alpha",
                    "elementType": "NarrativeText",
                    "pageNumber": 1,
                    "sectionTitle": "Intro",
                    "metadata": '{"section_title":"Intro","word_count":2}',
                    "docItemProvenance": '[{"id":"bbox-1"}]',
                },
            ),
            SimpleNamespace(
                uuid="chunk-uuid-2",
                properties={
                    "chunkIndex": 1,
                    "content": "Second chunk content",
                    "contentPreview": "Second",
                    "elementType": "NarrativeText",
                    "pageNumber": 2,
                    "sectionTitle": "Methods",
                    "metadata": "{bad-json",
                    "docItemProvenance": "not-json",
                },
            ),
        ]
    )
    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = page_response
    chunk_collection.aggregate.over_all.return_value = SimpleNamespace(total_count=2)
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = await chunks.get_chunks(
            "doc-1",
            {"page": 1, "page_size": 10, "include_metadata": True},
            "user-1", readable=single_file("doc-1"),
        )

    assert result["total"] == 2
    assert len(result["chunks"]) == 2
    first = result["chunks"][0]
    second = result["chunks"][1]
    assert first["metadata"]["section_title"] == "Intro"
    assert first["doc_items"] == [{"id": "bbox-1"}]
    assert second["doc_items"] == []
    assert second["metadata"]["character_count"] == len("Second chunk content")
    assert second["metadata"]["word_count"] == 3


@pytest.mark.asyncio
async def test_get_chunks_total_counts_every_chunk_above_one_thousand(monkeypatch):
    _sync_to_thread(monkeypatch)

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[])
    chunk_collection.aggregate.over_all.return_value = SimpleNamespace(total_count=1500)
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        result = await chunks.get_chunks("doc-1", {"page": 30, "page_size": 50}, "user-1", readable=single_file("doc-1"))

    assert result["total"] == 1500
    count_call = chunk_collection.aggregate.over_all.call_args.kwargs
    assert count_call["total_count"] is True
    assert count_call["filters"] is not None
    # Only the requested page is fetched; the count never reads chunk rows.
    assert chunk_collection.query.fetch_objects.call_count == 1
    assert chunk_collection.query.fetch_objects.call_args.kwargs["offset"] == 29 * 50


def _sort_keys(call):
    return [(sort.prop, sort.ascending) for sort in call.kwargs["sort"].sorts]


@pytest.mark.asyncio
async def test_get_chunks_pages_in_a_total_order(monkeypatch):
    """Offset pages are only exact when two objects sharing a chunkIndex keep one order."""
    _sync_to_thread(monkeypatch)

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[])
    chunk_collection.aggregate.over_all.return_value = SimpleNamespace(total_count=0)
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        await chunks.get_chunks("doc-1", {"page": 2, "page_size": 50}, "user-1", readable=single_file("doc-1"))

    assert _sort_keys(chunk_collection.query.fetch_objects.call_args) == [("chunkIndex", True), ("_id", True)]


@contextmanager
def _ready_files(document_id, readable, seen=None):
    """The paper's ready files as the resolution fetch resolves them (no database)."""
    def resolve(_session, doc, user, *, scope):
        if seen is not None:
            seen.append((doc, user, scope))
        return readable

    with patch("src.models.sql.database.SessionLocal", MagicMock()), \
         patch("src.lib.document_files.readable.readable_files_in_session", resolve):
        yield


def test_resolution_fetch_reads_only_ready_files_even_inside_a_batch():
    """Evidence is never anchored to a file being added; batches do not narrow review."""
    from weaviate.collections.classes.filters import _FilterOr
    from src.lib.document_files.readable import ReadingScope, reading_scope
    from tests.readable_files_support import files

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[])
    seen = []
    readable = files("doc-1", ("paper.pdf", 0, 41), ("Table S1.xlsx", 42, 60))
    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=_connection_with_client(MagicMock())), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())), \
         _ready_files("doc-1", readable, seen), reading_scope(ReadingScope.MAIN_FILE_ONLY):
        chunks.fetch_document_chunks_for_resolution("doc-1", "user-1")

    assert seen == [("doc-1", "user-1", ReadingScope.ALL_READY_FILES)]
    _, in_ranges = chunk_collection.query.fetch_objects.call_args.kwargs["filters"].filters
    assert isinstance(in_ranges, _FilterOr)
    assert [tuple(bound.value for bound in each.filters) for each in in_ranges.filters] == [(0, 41), (42, 60)]


def test_resolution_fetch_of_a_paper_without_ready_files_reads_nothing():
    from tests.readable_files_support import files

    with patch("src.lib.weaviate_client.chunks.get_connection", side_effect=AssertionError("no query")), \
         _ready_files("doc-1", files("doc-1")):
        assert chunks.fetch_document_chunks_for_resolution("doc-1", "user-1") == []


def test_resolution_fetch_pages_every_chunk_in_a_total_order():
    stored = [
        SimpleNamespace(uuid=f"uuid-{index}", properties={"chunkIndex": index // 2, "content": f"P{index}"})
        for index in range(5)
    ]

    def _fetch_objects(**kwargs):
        return SimpleNamespace(objects=stored[kwargs["offset"]:kwargs["offset"] + kwargs["limit"]])

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.side_effect = _fetch_objects
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())), \
         _ready_files("doc-1", single_file("doc-1")):
        rows = chunks.fetch_document_chunks_for_resolution("doc-1", "user-1", page_size=2)

    assert [row["id"] for row in rows] == [f"uuid-{index}" for index in range(5)]
    calls = chunk_collection.query.fetch_objects.call_args_list
    assert [call.kwargs["offset"] for call in calls] == [0, 2, 4]
    assert all(_sort_keys(call) == [("chunkIndex", True), ("_id", True)] for call in calls)


@pytest.mark.asyncio
async def test_get_chunk_by_id_falls_back_when_thread_creation_is_unavailable(monkeypatch):
    obj = SimpleNamespace(
        uuid="chunk-uuid-1",
        properties={
            "documentId": "doc-1",
            "content": "Alpha beta",
            "contentPreview": "Alpha beta",
            "chunkIndex": 0,
            "sectionTitle": "Intro",
            "parentSection": "Intro",
            "subsection": "Overview",
            "pageNumber": 1,
            "metadata": '{"kind":"narrative"}',
            "docItemProvenance": '[{"id":"bbox-1"}]',
        },
    )
    chunk_collection = MagicMock()
    chunk_collection.query.fetch_object_by_id.return_value = obj
    connection = _connection_with_client(MagicMock())

    async def _broken_to_thread(_func, *args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(asyncio, "to_thread", _broken_to_thread)

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        result = await chunks.get_chunk_by_id("chunk-uuid-1", "user-1", document_id="doc-1")

    assert result == {
        "id": "chunk-uuid-1",
        "document_id": "doc-1",
        "text": "Alpha beta",
        "content_preview": "Alpha beta",
        "chunk_index": 0,
        "section_title": "Intro",
        "parent_section": "Intro",
        "subsection": "Overview",
        "page_number": 1,
        "metadata": {"kind": "narrative"},
        "doc_items": [{"id": "bbox-1"}],
    }


@pytest.mark.asyncio
async def test_get_chunks_raises_when_query_fails(monkeypatch):
    _sync_to_thread(monkeypatch)

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.side_effect = RuntimeError("fetch failed")
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        with pytest.raises(RuntimeError, match="fetch failed"):
            await chunks.get_chunks("doc-1", {"page": 1, "page_size": 5}, "user-1", readable=single_file("doc-1"))


@pytest.mark.asyncio
async def test_get_chunks_include_metadata_false_returns_minimal_required_metadata(monkeypatch):
    _sync_to_thread(monkeypatch)

    page_response = SimpleNamespace(
        objects=[
            SimpleNamespace(
                uuid="chunk-uuid-1",
                properties={
                    "chunkIndex": 0,
                    "content": "Alpha beta gamma",
                    "contentPreview": "Alpha beta gamma",
                    "elementType": "NarrativeText",
                    "pageNumber": 1,
                    "sectionTitle": "Intro",
                    "metadata": '{"section_title":"Intro","character_count":16,"word_count":3,"content_type":"text"}',
                    "docItemProvenance": "[]",
                },
            ),
        ]
    )
    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = page_response
    chunk_collection.aggregate.over_all.return_value = SimpleNamespace(total_count=1)
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        result = await chunks.get_chunks(
            "doc-1",
            {"page": 1, "page_size": 10, "include_metadata": False},
            "user-1", readable=single_file("doc-1"),
        )

    assert result["total"] == 1
    assert len(result["chunks"]) == 1
    assert result["chunks"][0]["metadata"] == {
        "character_count": 16,
        "word_count": 3,
    }


@pytest.mark.asyncio
async def test_get_chunks_include_metadata_false_repairs_null_required_metadata(monkeypatch):
    _sync_to_thread(monkeypatch)

    page_response = SimpleNamespace(
        objects=[
            SimpleNamespace(
                uuid="chunk-uuid-1",
                properties={
                    "chunkIndex": 0,
                    "content": "Alpha beta gamma",
                    "contentPreview": "Alpha beta gamma",
                    "elementType": "NarrativeText",
                    "pageNumber": 1,
                    "sectionTitle": "Intro",
                    "metadata": '{"character_count": null, "word_count": null}',
                    "docItemProvenance": "[]",
                },
            ),
        ]
    )
    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = page_response
    chunk_collection.aggregate.over_all.return_value = SimpleNamespace(total_count=1)
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        result = await chunks.get_chunks(
            "doc-1",
            {"page": 1, "page_size": 10, "include_metadata": False},
            "user-1", readable=single_file("doc-1"),
        )

    assert result["total"] == 1
    assert result["chunks"][0]["metadata"] == {
        "character_count": 16,
        "word_count": 3,
    }


@pytest.mark.asyncio
async def test_get_chunk_by_id_runs_inline_in_package_tool_subprocess(monkeypatch):
    monkeypatch.setenv("AGR_AI_CURATION_PACKAGE_TOOL_SUBPROCESS", "1")

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_object_by_id.return_value = SimpleNamespace(
        uuid="chunk-uuid-1",
        properties={
            "documentId": "doc-1",
            "content": "Inline chunk content",
            "contentPreview": "Inline chunk",
            "chunkIndex": 3,
            "sectionTitle": "Results",
            "parentSection": "Results",
            "subsection": "Evidence",
            "pageNumber": 5,
            "metadata": '{"word_count": 3}',
            "docItemProvenance": '[{"id":"bbox-1"}]',
        },
    )
    pdf_collection = MagicMock()
    connection = _connection_with_client(MagicMock())

    async def _explode_to_thread(*args, **kwargs):
        raise AssertionError("asyncio.to_thread should not run in package tool subprocesses")

    monkeypatch.setattr(asyncio, "to_thread", _explode_to_thread)

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, pdf_collection)):
        result = await chunks.get_chunk_by_id(
            "chunk-uuid-1",
            "user-1",
            document_id="doc-1",
        )

    assert result == {
        "id": "chunk-uuid-1",
        "document_id": "doc-1",
        "text": "Inline chunk content",
        "content_preview": "Inline chunk",
        "chunk_index": 3,
        "section_title": "Results",
        "parent_section": "Results",
        "subsection": "Evidence",
        "page_number": 5,
        "metadata": {"word_count": 3},
        "doc_items": [{"id": "bbox-1"}],
    }


@pytest.mark.asyncio
async def test_get_chunk_neighbor_ids_fetches_adjacent_chunk_ids(monkeypatch):
    _sync_to_thread(monkeypatch)

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace(objects=[
        SimpleNamespace(uuid="chunk-next", properties={"chunkIndex": 6}),
        SimpleNamespace(uuid="chunk-prev", properties={"chunkIndex": 4}),
    ])
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        result = await chunks.get_chunk_neighbor_ids(
            document_id="doc-1",
            user_id="user-1",
            chunk_index=5, readable=single_file("doc-1"),
        )

    assert result == {
        "previous_chunk_id": "chunk-prev",
        "next_chunk_id": "chunk-next",
    }
    connection.session.assert_called_once()
    chunk_collection.query.fetch_objects.assert_called_once()
    filters = chunk_collection.query.fetch_objects.call_args.kwargs["filters"]
    document, indexes = filters.filters
    assert (document.target, document.value) == ("documentId", "doc-1")
    assert indexes.operator.name == "OR"
    assert [(f.target, f.value) for f in indexes.filters] == [("chunkIndex", 4), ("chunkIndex", 6)]


@pytest.mark.asyncio
async def test_get_chunk_neighbor_ids_requires_weaviate_objects_response(monkeypatch):
    _sync_to_thread(monkeypatch)

    chunk_collection = MagicMock()
    chunk_collection.query.fetch_objects.return_value = SimpleNamespace()
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        with pytest.raises(AttributeError, match="objects"):
            await chunks.get_chunk_neighbor_ids(
                document_id="doc-1",
                user_id="user-1",
                chunk_index=5, readable=single_file("doc-1"),
            )


@pytest.mark.asyncio
async def test_get_chunk_neighbor_ids_returns_empty_when_index_missing():
    result = await chunks.get_chunk_neighbor_ids(
        document_id="doc-1",
        user_id="user-1",
        chunk_index=None, readable=single_file("doc-1"),
    )

    assert result == {
        "previous_chunk_id": None,
        "next_chunk_id": None,
    }


@pytest.mark.asyncio
async def test_get_chunk_neighbor_ids_rejects_invalid_chunk_index_type():
    with pytest.raises(TypeError, match="chunk_index must be an int or None"):
        await chunks.get_chunk_neighbor_ids(
            document_id="doc-1",
            user_id="user-1",
            chunk_index="5",  # type: ignore[arg-type]
            readable=single_file("doc-1"),
        )


@pytest.mark.asyncio
async def test_get_chunk_neighbor_ids_propagates_thread_creation_failure(monkeypatch):
    async def _broken_to_thread(_func, *args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(asyncio, "to_thread", _broken_to_thread)
    connection = _connection_with_client(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection):
        with pytest.raises(RuntimeError, match="can't start new thread"):
            await chunks.get_chunk_neighbor_ids(
                document_id="doc-1",
                user_id="user-1",
                chunk_index=5, readable=single_file("doc-1"),
            )


@pytest.mark.asyncio
async def test_hybrid_search_retry_adapter_branches(monkeypatch):
    _sync_to_thread(monkeypatch)

    calls = []

    def _search(alpha_override, rerank, mmr):
        calls.append((alpha_override, rerank, mmr))
        # no results through lexical and first fallback, then final fallback returns data
        return [] if len(calls) < 4 else [{"id": "chunk-1"}]

    # lexical mode
    lexical = await chunks.hybrid_search_chunks_retry_adapter(_search, strategy="lexical", short_token=False)
    assert lexical == []
    assert calls[0] == (0.0, None, None)

    # hybrid lexical-first retries through both fallback attempts
    fallback = await chunks.hybrid_search_chunks_retry_adapter(_search, strategy="hybrid_lexical_first", short_token=False)
    assert fallback == [{"id": "chunk-1"}]
    assert calls[1] == (None, None, None)
    assert calls[2] == (0.0, None, None)
    assert calls[3] == (0.3, None, None)

    # short token should force lexical-first sequence even when strategy is hybrid
    calls.clear()

    def _search_short(alpha_override, rerank, mmr):
        calls.append((alpha_override, rerank, mmr))
        return [{"id": "chunk-2"}]

    short = await chunks.hybrid_search_chunks_retry_adapter(_search_short, strategy="hybrid", short_token=True)
    assert short == [{"id": "chunk-2"}]
    assert calls == [(None, None, None)]


# --- Shared logical-search retry for deadlines and embedding resets ---

_SEARCH_QUERY_SENTINEL = "QUERY-TEXT-SENTINEL-91b2 allele mentions in methods"
_EMBEDDING_RESET = (
    'vectorize search vector: remote client vectorize: send POST request: '
    'Post "https://api.openai.com/v1/embeddings": read tcp: read: connection reset by peer'
)


class _FakeRpcError(grpc.RpcError):
    def __init__(self, status_code):
        super().__init__()
        self._status_code = status_code

    def code(self):
        return self._status_code

    def details(self):
        return "Deadline Exceeded" if self._status_code == grpc.StatusCode.DEADLINE_EXCEEDED else "unavailable"


def _weaviate_query_error(status_code=None, message="Deadline Exceeded"):
    """Raise and capture WeaviateQueryError the way weaviate-client 4.21 does."""
    try:
        try:
            if status_code is None:
                raise RuntimeError("no grpc context")
            raise _FakeRpcError(status_code)
        except Exception:
            raise WeaviateQueryError(message, "GRPC search")
    except WeaviateQueryError as error:
        if status_code is None:
            error.__context__ = None
        return error


def _hybrid_response(uuid="chunk-1"):
    return SimpleNamespace(objects=[
        SimpleNamespace(
            uuid=uuid,
            properties={
                "content": "Allele text", "contentPreview": "Allele", "pageNumber": 3,
                "chunkIndex": 1, "sectionTitle": "Methods", "elementType": "NarrativeText",
                "documentId": "doc-1", "metadata": None, "docItemProvenance": None,
            },
            metadata=SimpleNamespace(score=0.9),
            vector=None,
        )
    ])


async def _run_hybrid_search(monkeypatch, hybrid_side_effect, **kwargs):
    _sync_to_thread(monkeypatch)
    monkeypatch.setattr(chunks, "get_effective_rerank_provider", lambda: "none")
    chunk_collection = MagicMock()
    chunk_collection.query.hybrid.side_effect = hybrid_side_effect
    connection = _connection_with_client(MagicMock())
    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        try:
            return await chunks.hybrid_search_chunks(
                document_id="doc-1",
                query=kwargs.pop("query", _SEARCH_QUERY_SENTINEL),
                user_id="user-1",
                limit=5,
                apply_mmr=False,
                **kwargs, readable=single_file("doc-1"),
            ), chunk_collection
        except Exception as error:
            error.chunk_collection = chunk_collection
            raise


def _search_records(caplog, level):
    return [
        record for record in caplog.records
        if record.name == chunks.logger.name and record.levelno == level
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first_error",
    [
        _weaviate_query_error(grpc.StatusCode.DEADLINE_EXCEEDED),
        _weaviate_query_error(None, message="Deadline Exceeded"),
        _weaviate_query_error(grpc.StatusCode.UNKNOWN, message=_EMBEDDING_RESET),
    ],
    ids=["grpc-status", "message-fallback", "embedding-reset"],
)
async def test_hybrid_search_retries_once_after_transient_failure(monkeypatch, caplog, first_error):
    caplog.set_level(logging.INFO, logger=chunks.logger.name)

    results, collection = await _run_hybrid_search(
        monkeypatch, [first_error, _hybrid_response()],
    )

    assert [chunk["id"] for chunk in results] == ["chunk-1"]
    assert collection.query.hybrid.call_count == 2
    assert collection.query.hybrid.call_args_list[0] == collection.query.hybrid.call_args_list[1]
    assert _search_records(caplog, logging.ERROR) == []
    warnings = [
        record for record in _search_records(caplog, logging.WARNING)
        if getattr(record, "operation", None) == "weaviate_hybrid_search_transient_retry"
    ]
    assert len(warnings) == 1
    assert warnings[0].attempt == 1
    assert isinstance(warnings[0].duration_ms, float)
    assert warnings[0].exc_info is None
    assert warnings[0].sentry_skip_event is True
    assert "QUERY-TEXT-SENTINEL" not in warnings[0].getMessage()
    assert "QUERY-TEXT-SENTINEL" not in repr(vars(warnings[0]))


@pytest.mark.asyncio
@pytest.mark.parametrize("first_reset,second_reset", [(False, False), (True, True), (False, True), (True, False)])
async def test_hybrid_search_reports_second_transient_failure_without_sentry_event(
    monkeypatch, caplog, first_reset, second_reset,
):
    caplog.set_level(logging.INFO, logger=chunks.logger.name)
    deadline = grpc.StatusCode.DEADLINE_EXCEEDED

    with pytest.raises(WeaviateQueryError) as raised:
        await _run_hybrid_search(
            monkeypatch,
            [
                _weaviate_query_error(grpc.StatusCode.UNKNOWN, message=_EMBEDDING_RESET)
                if reset else _weaviate_query_error(deadline)
                for reset in (first_reset, second_reset)
            ],
        )

    assert raised.value.chunk_collection.query.hybrid.call_count == 2
    errors = _search_records(caplog, logging.ERROR)
    assert len(errors) == 1
    assert errors[0].sentry_skip_event is True
    assert errors[0].exc_info is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_count", [0, 2])
async def test_hybrid_search_honors_configured_transient_retry_count(monkeypatch, caplog, retry_count):
    monkeypatch.setenv("WEAVIATE_SEARCH_TRANSIENT_RETRY_COUNT", str(retry_count))
    caplog.set_level(logging.INFO, logger=chunks.logger.name)
    failures = [_weaviate_query_error(grpc.StatusCode.DEADLINE_EXCEEDED) for _ in range(2)]
    if retry_count == 0:
        with pytest.raises(WeaviateQueryError) as raised:
            await _run_hybrid_search(monkeypatch, failures + [_hybrid_response()])
        assert raised.value.chunk_collection.query.hybrid.call_count == 1
    else:
        results, collection = await _run_hybrid_search(monkeypatch, failures + [_hybrid_response()])
        assert [chunk["id"] for chunk in results] == ["chunk-1"]
        assert collection.query.hybrid.call_count == 3
    warnings = [record for record in caplog.records
                if getattr(record, "operation", None) == "weaviate_hybrid_search_transient_retry"]
    assert [record.attempt for record in warnings] == list(range(1, retry_count + 1))


@pytest.mark.asyncio
async def test_configured_transient_retries_are_shared_across_lexical_attempts(monkeypatch):
    monkeypatch.setenv("WEAVIATE_SEARCH_TRANSIENT_RETRY_COUNT", "2")

    def failure():
        return _weaviate_query_error(grpc.StatusCode.DEADLINE_EXCEEDED)

    with pytest.raises(WeaviateQueryError) as raised:
        await _run_hybrid_search(
            monkeypatch,
            [failure(), SimpleNamespace(objects=[]), failure(), failure(), _hybrid_response()],
            strategy="hybrid_lexical_first",
        )
    assert raised.value.chunk_collection.query.hybrid.call_count == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _weaviate_query_error(grpc.StatusCode.UNAVAILABLE, message="unavailable"),
        _weaviate_query_error(grpc.StatusCode.INTERNAL, message="Deadline Exceeded"),
        _weaviate_query_error(None, message="index not found"),
        RuntimeError("Deadline Exceeded"),
        _weaviate_query_error(grpc.StatusCode.UNKNOWN, message="vectorize: invalid API key"),
        _weaviate_query_error(grpc.StatusCode.UNKNOWN, message="Deadline Exceeded"),
        _weaviate_query_error(grpc.StatusCode.UNAVAILABLE, message=_EMBEDDING_RESET),
        _weaviate_query_error(grpc.StatusCode.INTERNAL, message=_EMBEDDING_RESET),
        _weaviate_query_error(None, message=_EMBEDDING_RESET),
        RuntimeError(_EMBEDDING_RESET),
    ],
    ids=[
        "unavailable", "grpc-status-wins-over-message", "other-query-error", "not-a-query-error",
        "unknown-non-transient", "unknown-deadline-text", "unavailable-reset", "internal-reset",
        "reset-without-status", "reset-not-a-query-error",
    ],
)
async def test_hybrid_search_does_not_retry_other_errors(monkeypatch, caplog, error):
    caplog.set_level(logging.INFO, logger=chunks.logger.name)

    with pytest.raises(type(error)) as raised:
        await _run_hybrid_search(monkeypatch, [error, _hybrid_response()])

    assert raised.value.chunk_collection.query.hybrid.call_count == 1
    assert not [
        record for record in caplog.records
        if getattr(record, "operation", None) == "weaviate_hybrid_search_transient_retry"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_reset,second_reset", [(False, False), (True, True), (False, True), (True, False)])
async def test_hybrid_search_transient_retry_budget_spans_lexical_first_attempts(
    monkeypatch, caplog, first_reset, second_reset,
):
    caplog.set_level(logging.INFO, logger=chunks.logger.name)
    deadline = grpc.StatusCode.DEADLINE_EXCEEDED

    # Attempt 1 fails transiently and its single retry returns no rows, so the
    # lexical-first adapter moves on; the adapter's next attempt must not get
    # a second transient retry.
    with pytest.raises(WeaviateQueryError) as raised:
        await _run_hybrid_search(
            monkeypatch,
            [
                _weaviate_query_error(grpc.StatusCode.UNKNOWN, message=_EMBEDDING_RESET)
                if first_reset else _weaviate_query_error(deadline),
                SimpleNamespace(objects=[]),
                _weaviate_query_error(grpc.StatusCode.UNKNOWN, message=_EMBEDDING_RESET)
                if second_reset else _weaviate_query_error(deadline),
                _hybrid_response(),
            ],
            strategy="hybrid_lexical_first",
        )

    assert raised.value.chunk_collection.query.hybrid.call_count == 3
    assert len([
        record for record in caplog.records
        if getattr(record, "operation", None) == "weaviate_hybrid_search_transient_retry"
    ]) == 1


def _call_wipe_helper(helper_name: str, document_id: str, user_id: str) -> int:
    if helper_name == "delete_chunk_range":
        return chunks.delete_chunk_range(document_id, user_id, start=3, end=5)
    assert helper_name == "delete_pieces_of_deleted_paper"
    return chunks.delete_pieces_of_deleted_paper(document_id, user_id)


def _connection_accepting_caller_reports(client):
    @contextmanager
    def _session(*, caller_reports_failure=False):
        yield client

    connection = MagicMock()
    connection.session.side_effect = _session
    return connection


@pytest.mark.parametrize("helper_name", ["delete_chunk_range", "delete_pieces_of_deleted_paper"])
@pytest.mark.parametrize(
    ("successful", "matches", "failed"),
    [
        pytest.param(3, 3, 0, id="complete-delete"),
        pytest.param(0, 0, 0, id="zero-match-retry"),
    ],
)
def test_chunk_wipe_helpers_succeed_on_complete_and_zero_match_deletes(
    helper_name, successful, matches, failed,
):
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.return_value = SimpleNamespace(
        successful=successful, matches=matches, failed=failed,
    )
    connection = _connection_accepting_caller_reports(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        deleted = _call_wipe_helper(helper_name, "doc-1", "user-1")

    assert deleted == successful
    chunk_collection.data.delete_many.assert_called_once()


@pytest.mark.parametrize("helper_name", ["delete_chunk_range", "delete_pieces_of_deleted_paper"])
@pytest.mark.parametrize(
    ("successful", "matches", "failed"),
    [
        pytest.param(2, 3, 0, id="unaccounted-match"),
        pytest.param(2, 3, 1, id="partial-failure"),
        pytest.param(3, 3, 1, id="reported-failure-with-equal-counts"),
        pytest.param(3, 2, 0, id="deleted-exceeds-matches"),
    ],
)
def test_chunk_wipe_helpers_reject_incomplete_counts(helper_name, successful, matches, failed):
    user_id = "fake-private-curator"
    document_id = "dddddddd-0000-0000-0000-000000001769"
    private_detail = "fake-private-object-detail"
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.return_value = SimpleNamespace(
        successful=successful, matches=matches, failed=failed, objects=[private_detail],
    )
    connection = _connection_accepting_caller_reports(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        with pytest.raises(RuntimeError, match="Incomplete chunk deletion") as raised:
            _call_wipe_helper(helper_name, document_id, user_id)

    for sensitive in (user_id, document_id, private_detail):
        assert sensitive not in str(raised.value)


@pytest.mark.parametrize("helper_name", ["delete_chunk_range", "delete_pieces_of_deleted_paper"])
@pytest.mark.parametrize(
    ("delete_result", "expected_exc"),
    [
        pytest.param(SimpleNamespace(successful=2, failed=0), AttributeError, id="missing-matches"),
        pytest.param(SimpleNamespace(successful=None, matches=0, failed=0), ValueError, id="none-count"),
        pytest.param(SimpleNamespace(successful=True, matches=1, failed=0), ValueError, id="bool-count"),
        pytest.param(SimpleNamespace(successful=-1, matches=-1, failed=0), ValueError, id="negative-counts"),
        pytest.param(SimpleNamespace(successful=0, matches=0, failed=-1), ValueError, id="negative-failed"),
        pytest.param(SimpleNamespace(successful="2", matches="2", failed="0"), ValueError, id="string-counts"),
    ],
)
def test_chunk_wipe_helpers_reject_missing_or_invalid_counts(helper_name, delete_result, expected_exc):
    chunk_collection = MagicMock()
    chunk_collection.data.delete_many.return_value = delete_result
    connection = _connection_accepting_caller_reports(MagicMock())

    with patch("src.lib.weaviate_client.chunks.get_connection", return_value=connection), \
         patch("src.lib.weaviate_helpers.get_user_collections", return_value=(chunk_collection, MagicMock())):
        with pytest.raises(expected_exc):
            _call_wipe_helper(helper_name, "doc-1", "user-1")
