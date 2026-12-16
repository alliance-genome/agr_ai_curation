"""Chunk operations library for Weaviate."""

import asyncio
import errno
import hashlib
import json
import logging
import os
import time
from typing import List, Dict, Any, Optional, Sequence
from uuid import uuid4

from grpc import StatusCode
from weaviate.classes.query import Filter, HybridFusion, MetadataQuery
from weaviate.exceptions import WeaviateQueryError

from ..bedrock_reranker import get_effective_rerank_provider, rerank_chunks
from ..gemini_reranker import GEMINI_RERANK_PROVIDER, rerank_chunks_with_gemini_async
from ..document_files.readable import ReadableFiles
from ..openai_agents.config import (
    get_weaviate_chunk_fetch_page_size,
    get_weaviate_search_hybrid_alpha,
    get_weaviate_search_initial_limit,
    get_weaviate_search_mmr_enabled,
    get_weaviate_search_mmr_lambda,
    get_weaviate_search_transient_retry_count,
)
from .connection import get_connection

logger = logging.getLogger(__name__)


def _effective_search_alpha(alpha: float, alpha_override: Optional[float]) -> float:
    """Preserve explicit zero, which selects pure BM25 lexical search."""
    return alpha if alpha_override is None else alpha_override


def _retrieval_ranking_snapshot(chunks: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Return content-free ranking evidence suitable for structured logs."""

    snapshot: List[Dict[str, Any]] = []
    for rank, chunk in enumerate(chunks, start=1):
        metadata = chunk.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = {}

        def _score(value: Any) -> float | None:
            if value is None:
                return None
            try:
                return round(float(value), 8)
            except (TypeError, ValueError):
                return None

        snapshot.append(
            {
                "rank": rank,
                "chunk_id": chunk.get("id") or metadata.get("chunk_id"),
                "chunk_index": metadata.get("chunk_index"),
                "page_number": metadata.get("page_number"),
                "score": _score(chunk.get("score")),
                "retrieval_score": _score(metadata.get("retrieval_score")),
                "rerank_score": _score(metadata.get("rerank_score")),
            }
        )
    return snapshot


class SearchChunkList(list):
    """List of returned chunks carrying search and reranking metadata."""

    def __init__(
        self,
        items: Sequence[Dict[str, Any]] = (),
        *,
        search_metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(items)
        self.search_metadata: Dict[str, Any] = dict(search_metadata or {})


def _weaviate_object_uuid(obj: Any) -> str | None:
    """Return a Weaviate object's UUID when the response shape exposes one."""
    raw_uuid = getattr(obj, "uuid", None)
    if raw_uuid is None:
        return None

    normalized = str(raw_uuid).strip()
    return normalized or None


def _require_readable(document_id: str, readable: ReadableFiles) -> ReadableFiles:
    if not isinstance(readable, ReadableFiles):
        raise TypeError("readable must be the run's ReadableFiles")
    if readable.document_id != document_id:
        raise ValueError("Readable files belong to another document")
    return readable


def readable_pieces_filter(document_id: str, readable: ReadableFiles) -> Any | None:
    """The paper's pieces inside its readable ranges; None when no file is readable."""

    _require_readable(document_id, readable)
    if not readable.files:
        return None
    ranges = [
        Filter.by_property("chunkIndex").greater_or_equal(file.chunk_index_start)
        & Filter.by_property("chunkIndex").less_or_equal(file.chunk_index_end)
        for file in readable.files
    ]
    in_ranges = ranges[0] if len(ranges) == 1 else Filter.any_of(ranges)
    return Filter.by_property("documentId").equal(document_id) & in_ranges


def _run_sync_in_package_tool_subprocess() -> bool:
    """Package tool workers can execute blocking Weaviate calls inline."""
    return os.getenv("AGR_AI_CURATION_PACKAGE_TOOL_SUBPROCESS") == "1"


def _should_fallback_to_sync(exc: BaseException) -> bool:
    """Recognize async-runtime failures where synchronous Weaviate calls are safer."""

    if isinstance(exc, OSError) and exc.errno == errno.EAGAIN:
        return True

    if not isinstance(exc, RuntimeError):
        return False

    message = str(exc).lower()
    return (
        "no running event loop" in message
        or "can't start new thread" in message
        or "cannot start new thread" in message
    )


def store_chunks(document_id: str, chunks: List[Dict[str, Any]], user_id: str) -> Dict[str, Any]:
    """Store document chunks in Weaviate.

    Args:
        document_id: Parent document UUID
        chunks: List of chunk dictionaries with content and metadata
        user_id: User identifier for tenant scoping (required, FR-011, FR-014)

    Returns:
        Operation result dictionary with stored chunk count

    Raises:
        ValueError: If user_id is None (required for tenant scoping)
    """
    # T038: Validate user_id is provided (required for tenant scoping)
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk storage (FR-011, FR-014)")

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")
    operation_start = time.monotonic()

    with connection.session() as client:
        try:
            # T038: Get tenant-scoped collection (FR-011: user-specific data isolation)
            from ..weaviate_helpers import get_user_collections
            chunk_collection, pdf_collection = get_user_collections(client, user_id)
            collection = chunk_collection

            # Prepare batch data for v4 insert_many
            batch_data = []
            chunk_ids = []

            for i, chunk in enumerate(chunks):
                chunk_id = str(uuid4())
                chunk_ids.append(chunk_id)

                raw_content = chunk.get("content", "")
                metadata = chunk.get("metadata", {}) or {}
                doc_items = chunk.get("doc_items") or metadata.get("doc_items") or []

                base_metadata = {
                    "characterCount": len(raw_content),
                    "wordCount": len(raw_content.split()),
                    "hasTable": chunk.get("has_table", False),
                    "hasImage": chunk.get("has_image", False),
                }
                if isinstance(metadata, dict):
                    base_metadata.update(metadata)
                if doc_items:
                    base_metadata.setdefault("doc_items", doc_items)

                content_preview = chunk.get("contentPreview")
                if not content_preview and raw_content:
                    MAX_PREVIEW_CHARS = 1600
                    content_preview = raw_content[:MAX_PREVIEW_CHARS]
                    if len(raw_content) > MAX_PREVIEW_CHARS:
                        content_preview = content_preview.rsplit(' ', 1)[0] + '...'

                chunk_properties = {
                    "documentId": document_id,
                    "chunkIndex": i,
                    "content": raw_content,
                    "contentPreview": content_preview,
                    "elementType": chunk.get("element_type", "NarrativeText"),
                    "pageNumber": chunk.get("page_number"),
                    "sectionTitle": chunk.get("section_title"),
                    "metadata": json.dumps(base_metadata),  # Serialize metadata to JSON string
                }

                if doc_items:
                    # Serialize doc_items to JSON string for storage in TEXT field
                    chunk_properties["docItemProvenance"] = json.dumps(doc_items, default=str)

                # Add to batch data for v4 insert_many
                from weaviate.classes.data import DataObject
                batch_data.append(DataObject(
                    properties=chunk_properties,
                    uuid=chunk_id
                ))

            # Execute batch insertion using v4 API
            if batch_data:
                result = collection.data.insert_many(batch_data)

                # Check for any errors in the batch result
                if hasattr(result, 'errors') and result.errors:
                    logger.error("Batch insertion had errors: %s", result.errors)

            # T038: Update document chunk count using tenant-scoped collection
            try:
                # pdf_collection is already tenant-scoped from get_user_collections above
                pdf_collection.data.update(
                    uuid=document_id,
                    properties={
                        "chunkCount": len(chunks)
                    }
                )
            except Exception as e:
                logger.warning("Failed to update document chunk count: %s", e)

            duration_ms = (time.monotonic() - operation_start) * 1000
            logger.info(
                "Stored %s chunks for document %s",
                len(chunks),
                document_id,
                extra={"duration_ms": round(duration_ms, 1), "operation": "weaviate_store_chunks"},
            )

            return {
                "success": True,
                "message": f"Stored {len(chunks)} chunks successfully",
                "documentId": document_id,
                "chunkCount": len(chunks),
                "chunkIds": chunk_ids
            }

        except Exception as e:
            logger.error("Failed to store chunks: %s", e)
            return {
                "success": False,
                "message": f"Failed to store chunks: {e}",
                "documentId": document_id,
                "error": {
                    "code": "CHUNK_STORE_FAILED",
                    "details": str(e)
                }
            }


def fetch_document_chunks_for_resolution(
    document_id: str,
    user_id: str,
    *,
    page_size: int = 250,
) -> List[Dict[str, Any]]:
    """Fetch every chunk of the document's ready files for deterministic evidence resolution.

    Pieces of files being added, failed or removed are never returned, so evidence
    cannot be anchored to them. Narrowing to the evidence's own file is the
    resolver's job (P8b).
    """

    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk retrieval (FR-011, FR-014)")
    from ..document_files.readable import ReadingScope, readable_files_in_session
    from src.models.sql.database import SessionLocal

    with SessionLocal() as session:
        readable = readable_files_in_session(
            session, document_id, user_id, scope=ReadingScope.ALL_READY_FILES,
        )
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return []

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    from weaviate.classes.query import Sort

    chunks: List[Dict[str, Any]] = []
    with connection.session() as client:
        from ..weaviate_helpers import get_user_collections

        chunk_collection, _ = get_user_collections(client, user_id)
        offset = 0

        while True:
            # Offset paging needs a total order: the object id breaks chunkIndex ties.
            response = chunk_collection.query.fetch_objects(
                filters=readable_filter,
                sort=Sort.by_property("chunkIndex", ascending=True).by_id(ascending=True),
                limit=page_size,
                offset=offset,
                include_vector=False,
                return_properties=[
                    "chunkIndex",
                    "content",
                    "pageNumber",
                    "sectionTitle",
                    "parentSection",
                    "subsection",
                    "metadata",
                    "docItemProvenance",
                ],
            )

            if not response.objects:
                break

            for obj in response.objects:
                props = obj.properties
                metadata = props.get("metadata") or {}
                if isinstance(metadata, str):
                    try:
                        metadata = json.loads(metadata)
                    except json.JSONDecodeError:
                        metadata = {}
                elif not isinstance(metadata, dict):
                    metadata = {}

                doc_items = []
                doc_items_str = props.get("docItemProvenance")
                if doc_items_str:
                    try:
                        doc_items = (
                            json.loads(doc_items_str)
                            if isinstance(doc_items_str, str)
                            else doc_items_str
                        )
                    except json.JSONDecodeError:
                        logger.warning(
                            "Failed to parse docItemProvenance for resolution chunk %s",
                            obj.uuid,
                        )

                chunks.append(
                    {
                        "id": str(obj.uuid),
                        "chunk_index": props.get("chunkIndex"),
                        "content": props.get("content"),
                        "page_number": props.get("pageNumber"),
                        "section_title": props.get("sectionTitle"),
                        "parent_section": props.get("parentSection"),
                        "subsection": props.get("subsection"),
                        "metadata": metadata,
                        "doc_items": doc_items,
                    }
                )

            if len(response.objects) < page_size:
                break
            offset += page_size

    return chunks


async def get_chunk_by_id(
    chunk_id: str,
    user_id: str,
    *,
    document_id: str | None = None,
) -> Dict[str, Any] | None:
    """Fetch one tenant-scoped chunk by Weaviate object ID."""

    if not chunk_id:
        raise ValueError("chunk_id is required for tenant-scoped chunk retrieval")
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk retrieval")

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    def _fetch() -> Dict[str, Any] | None:
        with connection.session() as client:
            from ..weaviate_helpers import get_user_collections

            chunk_collection, _ = get_user_collections(client, user_id)
            obj = chunk_collection.query.fetch_object_by_id(chunk_id)
            if not obj:
                return None

            props = obj.properties or {}
            if document_id and props.get("documentId") != document_id:
                logger.warning(
                    "Chunk %s belongs to document %s, expected %s",
                    chunk_id,
                    props.get("documentId"),
                    document_id,
                )
                return None

            metadata = props.get("metadata") or {}
            if isinstance(metadata, str):
                try:
                    metadata = json.loads(metadata)
                except json.JSONDecodeError:
                    metadata = {}
            elif not isinstance(metadata, dict):
                metadata = {}

            doc_items = []
            doc_items_str = props.get("docItemProvenance")
            if doc_items_str:
                try:
                    doc_items = (
                        json.loads(doc_items_str)
                        if isinstance(doc_items_str, str)
                        else doc_items_str
                    )
                except json.JSONDecodeError:
                    logger.warning("Failed to parse docItemProvenance for chunk %s", chunk_id)

            return {
                "id": str(getattr(obj, "uuid", chunk_id) or chunk_id),
                "document_id": props.get("documentId"),
                "text": props.get("content"),
                "content_preview": props.get("contentPreview"),
                "chunk_index": props.get("chunkIndex"),
                "section_title": props.get("sectionTitle"),
                "parent_section": props.get("parentSection"),
                "subsection": props.get("subsection"),
                "page_number": props.get("pageNumber"),
                "metadata": metadata,
                "doc_items": doc_items,
            }

    if _run_sync_in_package_tool_subprocess():
        return _fetch()

    try:
        return await asyncio.to_thread(_fetch)
    except (RuntimeError, OSError) as e:
        if _should_fallback_to_sync(e):
            logger.warning(
                "Falling back to synchronous chunk fetch for %s: %s",
                chunk_id,
                e,
            )
            return _fetch()
        raise


async def get_chunk_by_index(
    *, chunk_index: int, user_id: str, document_id: str, readable: ReadableFiles,
) -> Dict[str, Any] | None:
    """Resolve exactly one stored index within the authenticated document's readable files.

    An index outside every readable range is None without a query.
    Storage UUIDs remain internal (see pipeline.store.generate_deterministic_uuid).
    Two matches prove ambiguity; this is a uniqueness check, not a retrieval cap.
    """
    if type(chunk_index) is not int or chunk_index < 0:
        raise ValueError("chunk_index must be a non-negative integer")
    if not document_id or not user_id:
        raise ValueError("Document and user scope are required")
    if not _require_readable(document_id, readable).contains(chunk_index):
        return None
    connection = get_connection()

    def resolve():
        with connection.session() as client:
            from ..weaviate_helpers import get_user_collections
            collection, _ = get_user_collections(client, user_id)
            response = collection.query.fetch_objects(
                filters=(Filter.by_property("documentId").equal(document_id)
                         & Filter.by_property("chunkIndex").equal(chunk_index)),
                limit=2, include_vector=False, return_properties=["documentId", "chunkIndex"],
            )
            matches = response.objects
            if matches is None:
                raise TypeError("Chunk index query omitted objects")
            if len(matches) > 1:
                raise ValueError("Stored document chunk index is ambiguous")
            if not matches:
                return None
            obj = matches[0]
            if obj.properties.get("documentId") != document_id or obj.properties.get("chunkIndex") != chunk_index:
                raise ValueError("Chunk index query returned an inconsistent source")
            return _weaviate_object_uuid(obj)

    chunk_id = resolve() if _run_sync_in_package_tool_subprocess() else await asyncio.to_thread(resolve)
    if chunk_id is None:
        return None
    chunk = await get_chunk_by_id(chunk_id=chunk_id, user_id=user_id, document_id=document_id)
    if chunk is None or type(chunk.get("chunk_index")) is not int or chunk["chunk_index"] != chunk_index:
        raise ValueError("Selected document chunk changed during retrieval")
    return chunk


async def get_existing_chunk_indexes(
    *, chunk_indexes: List[int], user_id: str, document_id: str, readable: ReadableFiles,
) -> set[int]:
    """Return which of ``chunk_indexes`` exist in the authenticated document's readable files.

    A structural reference check in one tenant-scoped query: no chunk text is read.
    Indexes outside every readable range are never looked up. Query failures
    raise; an empty result means the indexes do not exist.
    """
    wanted = sorted(set(chunk_indexes))
    if any(type(index) is not int or index < 0 for index in wanted):
        raise ValueError("chunk_index values must be non-negative integers")
    if not document_id or not user_id:
        raise ValueError("Document and user scope are required")
    _require_readable(document_id, readable)
    wanted = [index for index in wanted if readable.contains(index)]
    if not wanted:
        return set()
    connection = get_connection()

    def query() -> set[int]:
        with connection.session() as client:
            from ..weaviate_helpers import get_user_collections
            collection, _ = get_user_collections(client, user_id)
            response = collection.query.fetch_objects(
                filters=Filter.all_of([
                    Filter.by_property("documentId").equal(document_id),
                    Filter.any_of([Filter.by_property("chunkIndex").equal(index) for index in wanted]),
                ]),
                # Duplicated indexes would return more; read_chunk rejects those itself.
                limit=2 * len(wanted), include_vector=False,
                return_properties=["documentId", "chunkIndex"],
            )
            if response.objects is None:
                raise TypeError("Chunk index query omitted objects")
            found = set()
            for obj in response.objects:
                index = obj.properties.get("chunkIndex")
                if obj.properties.get("documentId") != document_id or index not in wanted:
                    raise ValueError("Chunk index query returned an inconsistent source")
                found.add(index)
            return found

    return query() if _run_sync_in_package_tool_subprocess() else await asyncio.to_thread(query)


async def get_chunk_neighbor_ids(
    *,
    document_id: str,
    user_id: str,
    chunk_index: int | None,
    readable: ReadableFiles,
) -> Dict[str, str | None]:
    """Fetch adjacent tenant-scoped chunk IDs by chunk index, within the index's own file.

    A file's first piece has no previous piece and its last no next one, even
    when another file's pieces follow; an index in no readable file has neither.
    """

    if not document_id:
        raise ValueError("document_id is required for tenant-scoped chunk navigation")
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk navigation")
    _require_readable(document_id, readable)
    if chunk_index is None:
        return {"previous_chunk_id": None, "next_chunk_id": None}
    if not isinstance(chunk_index, int):
        raise TypeError("chunk_index must be an int or None")
    own_file = readable.file_for(chunk_index)

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    previous_index, next_index = chunk_index - 1, chunk_index + 1
    wanted = [index for index in (previous_index, next_index) if own_file and own_file.contains(index)]
    if not wanted:
        return {"previous_chunk_id": None, "next_chunk_id": None}

    def _fetch() -> Dict[str, str | None]:
        from ..weaviate_helpers import get_user_collections

        with connection.session() as client:
            chunk_collection, _ = get_user_collections(client, user_id)
            response = chunk_collection.query.fetch_objects(
                filters=Filter.by_property("documentId").equal(document_id) & Filter.any_of([
                    Filter.by_property("chunkIndex").equal(index) for index in wanted
                ]),
                limit=len(wanted),
                include_vector=False,
                return_properties=["chunkIndex"],
            )
            if response.objects is None:
                raise TypeError("Weaviate neighbor query response.objects is required")
            ids = {obj.properties["chunkIndex"]: _weaviate_object_uuid(obj) for obj in response.objects}
            return {
                "previous_chunk_id": ids.get(previous_index),
                "next_chunk_id": ids.get(next_index),
            }

    if _run_sync_in_package_tool_subprocess():
        return _fetch()

    return await asyncio.to_thread(_fetch)


def _is_retryable_weaviate_query_error(error: BaseException) -> bool:
    """Recognize deadlines and server-side embedding connection resets.

    weaviate-client raises WeaviateQueryError inside its RpcError handler, so the
    gRPC error is only on ``__context__``. Its status code decides when present;
    the "Deadline Exceeded" message is used when no status is available.
    UNKNOWN is retryable only for the observed connection-reset signature.
    UNAVAILABLE retries belong to weaviate-client.
    """

    if not isinstance(error, WeaviateQueryError):
        return False
    grpc_error = error.__cause__ or error.__context__
    status_code = getattr(grpc_error, "code", None)
    if callable(status_code):
        try:
            status = status_code()
        except Exception:
            status = None
        if isinstance(status, StatusCode):
            return status == StatusCode.DEADLINE_EXCEEDED or (
                status == StatusCode.UNKNOWN
                and "connection reset by peer" in str(error).lower()
            )
    return "deadline exceeded" in str(error).lower()


async def hybrid_search_chunks(
    document_id: str,
    query: str,
    user_id: str,                   # T038: Required for tenant scoping (FR-011, FR-014)
    limit: int = 10,                # V5: Final results after all processing
    initial_limit: Optional[int] = None,
    alpha: Optional[float] = None,
    apply_reranking: bool = True,
    apply_mmr: Optional[bool] = None,
    mmr_lambda: Optional[float] = None,
    use_bm25_boost: bool = False,   # V5: Boost exact matches/acronyms
    section_keywords: Optional[List[str]] = None,  # Section filtering
    strategy: str = "hybrid",       # NEW: hybrid | lexical | hybrid_lexical_first
    intent: Optional[str] = None,   # Relevance intent for Gemini Decisions reranking
    *,
    readable: ReadableFiles,
) -> List[Dict[str, Any]]:
    """
    Production-ready hybrid search with server-side embeddings (V5).

    Args:
        document_id: Document UUID to search within
        query: Search query text
        user_id: User identifier for tenant scoping (required, FR-011, FR-014)
        readable: The run's readable files; only their pieces are searched
        limit: Final number of results after all processing
        initial_limit: Number of candidates for reranker
        alpha: Hybrid search weight (0-1, higher = more vector emphasis)
        apply_reranking: Enable cross-encoder reranking
        apply_mmr: Enable MMR diversification
        mmr_lambda: MMR diversity parameter
        use_bm25_boost: Boost exact matches/acronyms

    Flow:
    1. Weaviate embeds query server-side (no manual vectors)
    2. Hybrid search gets 25 candidates
    3. Reranker scores them (if enabled)
    4. MMR diversifies candidate pool → final limit (if enabled)

    Raises:
        ValueError: If user_id is None (required for tenant scoping)
    """

    # T038: Validate user_id is provided (required for tenant scoping)
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk search (FR-011, FR-014)")
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return SearchChunkList([], search_metadata={"candidate_count": 0, "filtered_out_count": 0})

    initial_limit = (
        get_weaviate_search_initial_limit()
        if initial_limit is None
        else initial_limit
    )
    alpha = get_weaviate_search_hybrid_alpha() if alpha is None else alpha
    apply_mmr = (
        get_weaviate_search_mmr_enabled() if apply_mmr is None else apply_mmr
    )
    mmr_lambda = (
        get_weaviate_search_mmr_lambda()
        if mmr_lambda is None
        else mmr_lambda
    )

    # Environment-based configuration
    explain_scores = os.getenv("RETRIEVAL_EXPLAIN", "false").lower() == "true"
    weaviate_version = os.getenv("WEAVIATE_VERSION", "1.30")  # For feature gates

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    # Normalize query for short tokens (helps BM25 exact match)
    norm_query = query.strip()
    short_token = len(norm_query.split()) <= 3 or len(norm_query) < 15
    if short_token:
        # Push lexical matching for short/symbol-like inputs, but keep rerank
        # and MMR available. Evidence search needs recall plus final ranking,
        # including for terse biomedical symbols and IDs.
        logger.info("Detected short/symbol-like query; enabling BM25 boost while preserving rerank/MMR")
        use_bm25_boost = True

    # Transient retries per logical search, shared by every attempt the
    # lexical-first retry adapter makes. UNAVAILABLE is already retried inside
    # weaviate-client, and other errors are not retried.
    transient_retry_count = get_weaviate_search_transient_retry_count()
    transient_retries_remaining = transient_retry_count
    effective_rerank_provider = get_effective_rerank_provider()
    query_fingerprint = hashlib.sha256(norm_query.encode("utf-8")).hexdigest()[:16]
    last_retrieval: Dict[str, Any] = {
        "search_start": time.monotonic(),
        "search_id": uuid4().hex,
        "effective_alpha": alpha,
        "should_rerank": apply_reranking,
        "effective_mmr": apply_mmr,
        "weaviate_duration_ms": 0.0,
        "validated_section_keywords": [],
    }

    def _retrieve_candidates(alpha_override: Optional[float] = None,
                             rerank_override: Optional[bool] = None,
                             mmr_override: Optional[bool] = None) -> List[Dict[str, Any]]:
        nonlocal transient_retries_remaining
        try:
            search_start = time.monotonic()
            search_id = uuid4().hex
            effective_alpha = _effective_search_alpha(alpha, alpha_override)
            should_rerank = (
                rerank_override if rerank_override is not None else apply_reranking
            )
            effective_mmr = mmr_override if mmr_override is not None else apply_mmr
            validated_keywords: List[str] = []
            # V5: Log search parameters
            logger.info(
                "V5 Hybrid Search Starting - document_id=%s query_fingerprint=%s alpha=%s initial_limit=%s final_limit=%s reranking=%s MMR=%s MMR_lambda=%s",
                document_id,
                query_fingerprint,
                effective_alpha,
                initial_limit,
                limit,
                should_rerank,
                effective_mmr,
                mmr_lambda,
                extra={"retrieval_search_id": search_id},
            )

            with connection.session() as client:
                # T038: Get tenant-scoped collection (FR-011: user-specific data isolation)
                from ..weaviate_helpers import get_user_collections
                chunk_collection, pdf_collection = get_user_collections(client, user_id)
                collection = chunk_collection

                # Build query params - NO manual vector! (V5 change)
                # Base filter: the document's pieces inside its readable files
                base_filter = readable_filter

                # Add section filtering if keywords provided (Option A: active filtering)
                if section_keywords:
                    # Input validation: handle string input (LLM might pass "method" instead of ["method"])
                    raw_keywords = section_keywords
                    if isinstance(raw_keywords, str):
                        logger.warning(
                            "section_keywords received as string, converting to list: %s",
                            raw_keywords,
                        )
                        raw_keywords = [raw_keywords]

                    # Filter out empty strings and strip whitespace
                    validated_keywords = [kw.strip() for kw in raw_keywords if kw and kw.strip()]

                    if not validated_keywords:
                        logger.warning("section_keywords was empty after validation, skipping section filtering")
                        combined_filter = base_filter
                    else:
                        # Build OR filter for section title matching
                        # Searches for any chunk where sectionTitle contains ANY of the keywords
                        section_filter = None
                        for keyword in validated_keywords:
                            keyword_filter = Filter.by_property("sectionTitle").like(f"*{keyword}*")
                            if section_filter is None:
                                section_filter = keyword_filter
                            else:
                                section_filter = section_filter | keyword_filter

                        # Combine document filter AND section filter
                        combined_filter = base_filter & section_filter
                        logger.info("Section filtering active: %s", validated_keywords)
                else:
                    combined_filter = base_filter

                query_params = {
                    "query": norm_query,
                    "alpha": effective_alpha,
                    "limit": initial_limit,  # Get candidates for reranker
                    "fusion_type": HybridFusion.RELATIVE_SCORE,
                    # BM25F searches every searchable text property by default.
                    # Chunk UUIDs, serialized provenance, previews, and hierarchy
                    # metadata are not retrieval evidence and distort lexical ranks.
                    "query_properties": ["content"],
                    "return_properties": [
                        "contentPreview",
                        "content",
                        "pageNumber",
                        "chunkIndex",
                        "sectionTitle",
                        "elementType",
                        "documentId",
                        "metadata",
                        "docItemProvenance",
                    ],
                    "filters": combined_filter,  # Use combined filter (document + optional section)
                    "return_metadata": MetadataQuery(
                        score=True,
                        explain_score=explain_scores  # Gated by env
                    ),
                    "include_vector": effective_mmr,  # Only if needed for MMR
                }
                logger.info(
                    "V5: AutoCut disabled for evidence recall; requesting initial_limit=%s final_limit=%s",
                    initial_limit,
                    limit,
                )

                # BM25 operator for acronyms (requires Weaviate 1.31+)
                if use_bm25_boost:
                    try:
                        # Parse semantic version properly
                        version_parts = weaviate_version.split('.')
                        major = int(version_parts[0]) if len(version_parts) > 0 else 1
                        minor = int(version_parts[1]) if len(version_parts) > 1 else 0
                        # Check if version >= 1.31
                        if major > 1 or (major == 1 and minor >= 31):
                            from weaviate.classes.query import BM25Operator
                            # Prefer exact/term precision: at least 2 terms must match
                            query_params["bm25_operator"] = BM25Operator.or_(
                                minimum_match=min(2, len(norm_query.split()))
                            )
                            # (or strict: BM25Operator.and_() for all terms to match)
                    except Exception as e:
                        logger.debug("BM25 boost not available (v%s): %s", weaviate_version, e)

                if should_rerank and effective_rerank_provider != "none":
                    logger.info(
                        "V5: Post-search reranking enabled via provider=%s",
                        effective_rerank_provider,
                    )
                else:
                    logger.info("V5: Reranking disabled")

                # Execute query
                weaviate_start = time.monotonic()
                while True:
                    try:
                        response = collection.query.hybrid(**query_params)
                        break
                    except WeaviateQueryError as query_error:
                        if not (
                            transient_retries_remaining > 0
                            and _is_retryable_weaviate_query_error(query_error)
                        ):
                            raise
                        transient_retries_remaining -= 1
                        logger.warning(
                            "Weaviate hybrid query failed transiently; retrying search_id=%s",
                            search_id,
                            extra={
                                "operation": "weaviate_hybrid_search_transient_retry",
                                "sentry_skip_event": True,
                                "attempt": transient_retry_count - transient_retries_remaining,
                                "duration_ms": round(
                                    (time.monotonic() - weaviate_start) * 1000, 1
                                ),
                                "retrieval_search_id": search_id,
                                "retrieval_query_fingerprint": query_fingerprint,
                            },
                        )
                weaviate_duration_ms = (time.monotonic() - weaviate_start) * 1000

                # V5: Log retrieval results
                logger.info(
                    "V5: Retrieved %s candidate chunks from Weaviate (requested_initial_limit=%s, final_limit=%s)",
                    len(response.objects),
                    initial_limit,
                    limit,
                )

                # Process results with correct format
                chunks = []
                for obj in response.objects:
                    chunk_uuid = str(obj.uuid) if hasattr(obj, "uuid") else None
                    metadata_dict = {
                        "page_number": obj.properties.get("pageNumber"),
                        "chunk_index": obj.properties.get("chunkIndex"),
                        "section_title": obj.properties.get("sectionTitle"),
                        "element_type": obj.properties.get("elementType"),
                        "document_id": document_id,
                    }

                    raw_metadata = obj.properties.get("metadata")
                    if isinstance(raw_metadata, dict):
                        metadata_dict.update(raw_metadata)
                    elif isinstance(raw_metadata, str):
                        try:
                            import json as _json
                            metadata_dict.update(_json.loads(raw_metadata))
                        except _json.JSONDecodeError:
                            logger.debug("Failed to decode chunk metadata JSON from Weaviate")

                    # Parse docItemProvenance (stored as JSON string in Weaviate)
                    doc_items = []
                    doc_items_str = obj.properties.get("docItemProvenance")
                    if doc_items_str:
                        try:
                            # docItemProvenance is stored as JSON string, need to parse it
                            import json as _json
                            doc_items = _json.loads(doc_items_str) if isinstance(doc_items_str, str) else doc_items_str
                            metadata_dict.setdefault("doc_items", doc_items)
                        except (_json.JSONDecodeError, TypeError):
                            doc_items = []

                    if chunk_uuid:
                        metadata_dict.setdefault("chunk_id", chunk_uuid)

                    full_content = obj.properties.get("content") if obj.properties else None
                    content_preview = (
                        obj.properties.get("contentPreview") if obj.properties else None
                    )

                    chunk = {
                        "id": chunk_uuid,
                        "chunk_index": obj.properties.get("chunkIndex"),
                        # ✅ CRITICAL: Use 'text' to match chat.py
                        "text": full_content,
                        "content_preview": content_preview,
                        "metadata": metadata_dict,
                        "score": obj.metadata.score if obj.metadata else 0.0,
                        # Reranking must see the full chunk, not contentPreview.
                        # Evidence-bearing sentences often occur after the preview,
                        # so preview-only reranking can demote the exact chunk before
                        # the agent has a chance to call read_chunk/select spans.
                        "_rerank_text": full_content or "",
                    }

                    # Include vector only if needed for MMR
                    if effective_mmr and hasattr(obj, 'vector') and obj.vector:
                        chunk["_vector"] = obj.vector  # Prefix with _ for internal use

                    # Log score explanation in debug mode
                    if explain_scores and obj.metadata and hasattr(obj.metadata, 'explain_score'):
                        logger.debug("Score breakdown: %s", obj.metadata.explain_score)

                    chunks.append(chunk)

                last_retrieval.update({
                    "search_start": search_start,
                    "search_id": search_id,
                    "effective_alpha": effective_alpha,
                    "should_rerank": should_rerank,
                    "effective_mmr": effective_mmr,
                    "weaviate_duration_ms": weaviate_duration_ms,
                    "validated_section_keywords": validated_keywords,
                })
                return chunks

        except Exception as e:
            # The calling document tool owns the Sentry event for a failed
            # search; keep this record as a log line only.
            logger.error(
                "Search failed: %s",
                e,
                exc_info=True,
                extra={"sentry_skip_event": True},
            )
            raise

    # Retry strategy: lexical-first fallbacks apply ONLY when Weaviate returns
    # zero candidate passages; post-retrieval reranking/filtering runs once on
    # the retrieved candidate pool so an intentional 0-hit relevance filter
    # never triggers redundant retrieval + reranker retries.
    candidates = await hybrid_search_chunks_retry_adapter(
        _retrieve_candidates, strategy=strategy, short_token=short_token
    )

    search_start = last_retrieval["search_start"]
    search_id = last_retrieval["search_id"]
    effective_alpha = last_retrieval["effective_alpha"]
    should_rerank = last_retrieval["should_rerank"]
    effective_mmr = last_retrieval["effective_mmr"]
    weaviate_duration_ms = last_retrieval["weaviate_duration_ms"]
    validated_section_keywords = last_retrieval["validated_section_keywords"]

    chunks = list(candidates)
    retrieval_candidates = _retrieval_ranking_snapshot(chunks)
    rerank_duration_ms = None
    search_metadata: Dict[str, Any] = {
        "candidate_count": len(chunks),
        "scored_count": 0,
        "filtered_out_count": 0,
        "min_relevance": None,
        "screened_top": [],
        "rerank_provider": effective_rerank_provider if should_rerank else "none",
        "rerank_usage": None,
        "rerank_rubric_version": None,
        "rerank_request_id": None,
        "section_keywords_applied": validated_section_keywords,
    }

    try:
        if should_rerank and effective_rerank_provider != "none":
            logger.info(
                "V5: Applying post-search reranking via provider=%s to %s chunks",
                effective_rerank_provider,
                len(chunks),
            )
            rerank_start = time.monotonic()
            pre_rerank_count = len(chunks)
            if effective_rerank_provider == GEMINI_RERANK_PROVIDER:
                # Always invoke the Gemini reranker so ALL-822 config/credential
                # validation runs even when Weaviate returned 0 candidates (no HTTP
                # call is issued when chunks is empty).
                apply_relevance_filter = strategy != "lexical"
                outcome = await rerank_chunks_with_gemini_async(
                    norm_query,
                    chunks,
                    intent=intent,
                    top_n=len(chunks),
                    apply_relevance_filter=apply_relevance_filter,
                )
                chunks = outcome.chunks
                search_metadata.update({
                    "candidate_count": outcome.candidate_count,
                    "scored_count": outcome.scored_count,
                    "filtered_out_count": outcome.filtered_out_count,
                    "min_relevance": outcome.min_relevance,
                    "screened_top": [
                        {
                            "chunk_index": item.chunk_index,
                            "section_title": item.section_title,
                            "score": item.score,
                        }
                        for item in outcome.screened_top
                    ],
                    "rerank_usage": outcome.usage,
                    "rerank_rubric_version": outcome.rubric_version,
                    "rerank_request_id": outcome.request_id,
                })
            else:
                chunks = await asyncio.to_thread(
                    rerank_chunks,
                    query,
                    chunks,
                    top_n=len(chunks),
                )
            rerank_duration_ms = (time.monotonic() - rerank_start) * 1000
            logger.info(
                "V5: Rerank stage complete provider=%s candidates=%s returned=%s duration_ms=%.1f",
                effective_rerank_provider,
                pre_rerank_count,
                len(chunks),
                rerank_duration_ms,
            )
        else:
            for chunk in chunks:
                chunk.pop("_rerank_text", None)

        reranked_candidates = _retrieval_ranking_snapshot(chunks)
        mmr_duration_ms = None

        # Apply MMR if enabled and we have enough results
        if effective_mmr and len(chunks) > limit:
            logger.info(
                "V5: Applying MMR diversification (lambda=%s, candidates=%s, target=%s)",
                mmr_lambda,
                len(chunks),
                limit,
            )
            from .mmr_diversifier import mmr_diversify
            pre_mmr_count = len(chunks)
            mmr_start = time.monotonic()
            chunks = mmr_diversify(
                chunks,
                lambda_param=mmr_lambda,
                top_k=limit,
                vector_field="_vector"  # Tell MMR where vectors are
            )
            mmr_duration_ms = (time.monotonic() - mmr_start) * 1000
            logger.info(
                "V5: MMR reduced %s chunks to %s diverse results",
                pre_mmr_count,
                len(chunks),
            )
            # Clean up vectors after MMR
            for chunk in chunks:
                chunk.pop("_vector", None)
        else:
            if not effective_mmr:
                logger.info("V5: MMR disabled, returning top %s chunks", limit)
            else:
                logger.info("V5: Not enough chunks for MMR (%s <= %s)", len(chunks), limit)
            chunks = chunks[:limit]

        for chunk in chunks:
            chunk.pop("_rerank_text", None)
            chunk.pop("_vector", None)

        search_duration_ms = (time.monotonic() - search_start) * 1000
        final_results = _retrieval_ranking_snapshot(chunks)
        rerank_usage = search_metadata.get("rerank_usage") or {}
        logger.info(
            "Retrieval ranking audit search_id=%s candidates=%s final_results=%s",
            search_id,
            len(retrieval_candidates),
            len(final_results),
            extra={
                "operation": "weaviate_retrieval_ranking_audit",
                "duration_ms": round(search_duration_ms, 1),
                "retrieval_search_id": search_id,
                "retrieval_query_fingerprint": query_fingerprint,
                "retrieval_strategy": strategy,
                "retrieval_alpha": effective_alpha,
                "retrieval_query_properties": ["content"],
                "retrieval_initial_limit": initial_limit,
                "retrieval_final_limit": limit,
                "retrieval_rerank_provider": effective_rerank_provider,
                "retrieval_rerank_enabled": (
                    should_rerank
                    and effective_rerank_provider != "none"
                ),
                "retrieval_rerank_scored_count": (
                    search_metadata["scored_count"]
                    if effective_rerank_provider == GEMINI_RERANK_PROVIDER and should_rerank
                    else sum(
                        row["rerank_score"] is not None
                        for row in reranked_candidates
                    )
                ),
                "retrieval_rerank_candidate_count": search_metadata["candidate_count"],
                "retrieval_rerank_filtered_out_count": search_metadata["filtered_out_count"],
                "retrieval_rerank_min_relevance": search_metadata["min_relevance"],
                "retrieval_rerank_rubric_version": search_metadata["rerank_rubric_version"],
                "retrieval_rerank_request_id": search_metadata["rerank_request_id"],
                "retrieval_rerank_input_tokens": rerank_usage.get("input"),
                "retrieval_rerank_cached_input_tokens": rerank_usage.get("cached_input"),
                "retrieval_rerank_output_tokens": rerank_usage.get("output"),
                "retrieval_mmr_enabled": effective_mmr,
                "retrieval_mmr_applied": mmr_duration_ms is not None,
                "retrieval_mmr_lambda": mmr_lambda,
                "weaviate_duration_ms": round(weaviate_duration_ms, 1),
                "rerank_duration_ms": (
                    round(rerank_duration_ms, 1)
                    if rerank_duration_ms is not None
                    else None
                ),
                "mmr_duration_ms": (
                    round(mmr_duration_ms, 1)
                    if mmr_duration_ms is not None
                    else None
                ),
                "retrieval_candidates": retrieval_candidates,
                "reranked_candidates": reranked_candidates,
                "final_results": final_results,
            },
        )
        logger.info(
            "V5 Search Complete: Final %s results (alpha=%s, rerank=%s, mmr=%s)",
            len(chunks),
            effective_alpha,
            should_rerank,
            effective_mmr,
            extra={
                "duration_ms": round(search_duration_ms, 1),
                "operation": "weaviate_hybrid_search",
            },
        )
        return SearchChunkList(chunks, search_metadata=search_metadata)

    except Exception as e:
        logger.error(
            "Search failed: %s",
            e,
            exc_info=True,
            extra={"sentry_skip_event": True},
        )
        raise


async def hybrid_search_chunks_retry_adapter(
    search_fn,
    strategy: str,
    short_token: bool,
) -> List[Dict[str, Any]]:
    """
    Retry wrapper to avoid false negatives:
    - If strategy == 'lexical': force alpha=0.0 while preserving rerank/MMR
    - If strategy == 'hybrid_lexical_first': try with given alpha, then alpha=0.0, then alpha=0.3
    - If short_token: automatically apply the lexical-first sequence
    """
    # normalize strategy
    strategy = strategy or "hybrid"

    async def run(alpha_override=None, rerank=None, mmr=None):
        return await asyncio.to_thread(search_fn, alpha_override, rerank, mmr)

    # For short tokens, treat as hybrid_lexical_first regardless of requested strategy
    effective_strategy = "hybrid_lexical_first" if short_token and strategy == "hybrid" else strategy

    if effective_strategy == "lexical":
        results = await run(alpha_override=0.0)
        return results

    if effective_strategy == "hybrid_lexical_first":
        results = await run(alpha_override=None, rerank=None, mmr=None)
        if not results:
            results = await run(alpha_override=0.0)
        if not results:
            results = await run(alpha_override=0.3)
        return results

    # default: original behavior
    return await run(alpha_override=None, rerank=None, mmr=None)


async def get_document_hierarchy(
    document_id: str,
    user_id: str
) -> Optional[Dict[str, Any]]:
    """
    Get the LLM-resolved document hierarchy from the PostgreSQL database.

    This retrieves the hierarchy_metadata column which contains:
    - sections: List of all headers with parent_section, subsection, is_top_level
    - top_level_sections: List of top-level section names in order
    - created_at: When hierarchy was resolved
    - model_used: LLM model used for resolution
    - llm_raw_response: Raw LLM response for debugging

    Args:
        document_id: Document UUID
        user_id: User identifier (for logging/validation)

    Returns:
        Hierarchy metadata dict or None if not available
    """
    from src.models.sql.database import SessionLocal
    from src.models.sql.pdf_document import PDFDocument
    from uuid import UUID

    def _fetch():
        session = SessionLocal()
        try:
            doc = session.query(PDFDocument).filter(
                PDFDocument.id == UUID(document_id)
            ).first()

            # The structure model describes the main file only; a paper of
            # supplements only has no main-file hierarchy.
            main_file = doc.main_file_or_none if doc else None
            if main_file is not None and main_file.hierarchy_metadata:
                logger.info("Retrieved hierarchy metadata for document %s", document_id)
                return main_file.hierarchy_metadata
            else:
                logger.info("No hierarchy metadata found for document %s", document_id)
                return None
        except Exception as e:
            logger.error("Error retrieving hierarchy metadata: %s", e)
            return None
        finally:
            session.close()

    try:
        if hasattr(asyncio, 'to_thread'):
            return await asyncio.to_thread(_fetch)
        else:
            loop = asyncio.get_event_loop()
            return await loop.run_in_executor(None, _fetch)
    except (RuntimeError, OSError) as e:
        if _should_fallback_to_sync(e):
            return _fetch()
        raise


_SECTION_CHUNK_PROPERTIES = [
    "content",
    "chunkIndex",
    "sectionTitle",
    "parentSection",
    "subsection",
    "isTopLevel",
    "pageNumber",
    "metadata",
    "docItemProvenance",
]


def _fetch_every_object(collection: Any, *, filters: Any, return_properties: List[str]) -> List[Any]:
    """Page through the store in chunk order until every matching object is read.

    Offset paging needs a total order: two stored objects can share a chunkIndex,
    so the object id breaks ties and no object moves across a page boundary.
    The page size (WEAVIATE_CHUNK_FETCH_PAGE_SIZE) is transport granularity only.
    """
    from weaviate.classes.query import Sort

    page_size = get_weaviate_chunk_fetch_page_size()
    objects: List[Any] = []
    while True:
        response = collection.query.fetch_objects(
            filters=filters,
            sort=Sort.by_property("chunkIndex", ascending=True).by_id(ascending=True),
            limit=page_size,
            offset=len(objects),
            include_vector=False,
            return_properties=return_properties,
        )
        objects.extend(response.objects)
        if len(response.objects) < page_size:
            return objects


def _section_chunk(obj: Any) -> Dict[str, Any]:
    props = obj.properties
    doc_items = []
    doc_items_str = props.get("docItemProvenance")
    if doc_items_str:
        try:
            doc_items = json.loads(doc_items_str) if isinstance(doc_items_str, str) else doc_items_str
        except json.JSONDecodeError:
            pass
    return {
        "id": _weaviate_object_uuid(obj),
        "text": props.get("content"),
        "chunk_index": props.get("chunkIndex"),
        "section_title": props.get("sectionTitle"),
        "parent_section": props.get("parentSection"),
        "subsection": props.get("subsection"),
        "is_top_level": props.get("isTopLevel"),
        "page_number": props.get("pageNumber"),
        "metadata": props.get("metadata"),
        "doc_items": doc_items,
    }


def _fetch_section_chunks(user_id: str, filters_for: Any) -> List[Dict[str, Any]]:
    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")
    with connection.session() as client:
        from ..weaviate_helpers import get_user_collections
        from weaviate.classes.query import Filter

        chunk_collection, _ = get_user_collections(client, user_id)
        objects = _fetch_every_object(
            chunk_collection,
            filters=filters_for(Filter),
            return_properties=_SECTION_CHUNK_PROPERTIES,
        )
        return [_section_chunk(obj) for obj in objects]


def _index_runs(indexes: List[int]) -> List[tuple[int, int]]:
    """Consecutive piece numbers as (first, last) runs."""
    runs: List[tuple[int, int]] = []
    for index in indexes:
        if runs and index == runs[-1][1] + 1:
            runs[-1] = (runs[-1][0], index)
        else:
            runs.append((index, index))
    return runs


def _exact_section_chunks(
    document_id: str,
    user_id: str,
    readable_filter: Any,
    parent_section: str,
    subsection: Optional[str],
) -> List[Dict[str, Any]]:
    """The readable pieces whose stored names equal the requested ones, in chunk order.

    Section names are compared in code over a names-only listing of the readable
    pieces (Q9: an identifier copied from the outline, compared exactly). The
    search index is never asked to match a name: it tokenizes names by word, so
    its equal filter would also return "Materials and Methods" for "Methods", and
    it refuses a name made only of stopwords or punctuation ("a", "(", "").
    Only the selected pieces' text is then read.
    """
    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")
    with connection.session() as client:
        from ..weaviate_helpers import get_user_collections

        chunk_collection, _ = get_user_collections(client, user_id)
        listed = _fetch_every_object(
            chunk_collection,
            filters=readable_filter,
            return_properties=["chunkIndex", "parentSection", "subsection"],
        )
    wanted = sorted({
        obj.properties.get("chunkIndex") for obj in listed
        if obj.properties.get("parentSection") == parent_section
        and (subsection is None or obj.properties.get("subsection") == subsection)
    })
    if not wanted:
        return []
    if any(type(index) is not int for index in wanted):
        raise ValueError("A stored section piece has no integer chunkIndex")
    runs = [
        Filter.by_property("chunkIndex").greater_or_equal(first)
        & Filter.by_property("chunkIndex").less_or_equal(last)
        for first, last in _index_runs(wanted)
    ]
    selected = readable_filter & (runs[0] if len(runs) == 1 else Filter.any_of(runs))
    chunks = _fetch_section_chunks(user_id, lambda _Filter: selected)
    if [chunk["chunk_index"] for chunk in chunks] != wanted or any(
        chunk["parent_section"] != parent_section
        or (subsection is not None and chunk["subsection"] != subsection)
        for chunk in chunks
    ):
        raise ValueError("Section pieces changed between listing and reading")
    return chunks


async def get_chunks_by_parent_section(
    document_id: str,
    parent_section: str,
    user_id: str,
    *,
    readable: ReadableFiles,
) -> List[Dict[str, Any]]:
    """
    Retrieve every readable chunk whose top-level section name is exactly ``parent_section``.

    Uses the LLM-resolved parentSection field for section boundaries. The name
    must equal the stored name (Q9): "Methods" does not match "Materials and
    Methods". Returns every match in chunk order, however many there are,
    inside ``readable`` only; pass one file's ``ReadableFiles`` to read one file.

    Args:
        document_id: Document UUID
        parent_section: The paper's own top-level section heading (e.g., "Materials and Methods", "Results")
        user_id: User identifier for tenant scoping
        readable: The run's readable files

    Returns:
        List of chunks sorted by index
    """
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk retrieval")
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return []

    chunks = await asyncio.to_thread(
        _exact_section_chunks, document_id, user_id, readable_filter, parent_section, None,
    )
    logger.info("Found %s chunks for one parent section", len(chunks))
    return chunks


async def get_chunks_by_subsection(
    document_id: str,
    parent_section: str,
    subsection: str,
    user_id: str,
    *,
    readable: ReadableFiles,
) -> List[Dict[str, Any]]:
    """
    Retrieve every readable chunk of a subsection within a parent section.

    Uses the LLM-resolved parentSection and subsection fields, each equal to the
    stored name (Q9). Returns every match in chunk order, however many there
    are, inside ``readable`` only.
    Example: get_chunks_by_subsection(doc_id, "Methods", "Fly Strains", user_id, readable=readable)

    Args:
        document_id: Document UUID
        parent_section: Top-level section name (e.g., "Methods")
        subsection: Subsection name (e.g., "Fly Strains", "Cell Culture")
        user_id: User identifier for tenant scoping
        readable: The run's readable files

    Returns:
        List of chunks sorted by index
    """
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk retrieval")
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return []

    chunks = await asyncio.to_thread(
        _exact_section_chunks, document_id, user_id, readable_filter, parent_section, subsection,
    )
    logger.info(
        "Found %s chunks for subsection '%s' in '%s'", len(chunks), subsection, parent_section,
    )
    return chunks


def _outline(objects: List[Any], readable: ReadableFiles) -> tuple[List[Dict[str, Any]], List[str]]:
    """Sections in order of first appearance, each with its subsections, pages and chunk count.

    Pages count only for files with real pages (ALL-1460).
    """
    from collections import defaultdict

    sections = defaultdict(lambda: {
        "subsections": defaultdict(lambda: {"pages": set(), "chunks": 0, "first_index": float('inf')}),
        "pages": set(),
        "chunks": 0,
        "first_index": float('inf'),
        "is_top_level": True
    })

    top_level_order = []
    stored_names = set()

    for obj in objects:
        props = obj.properties
        if props.get("parentSection"):
            stored_names.add(props["parentSection"])
        parent = props.get("parentSection") or "Unknown"
        subsection = props.get("subsection")
        idx = props.get("chunkIndex")
        own_file = readable.file_for(idx)
        page = own_file.page_of(props.get("pageNumber")) if own_file is not None else None
        # Retain chunks without inventing page/index metadata. Stable
        # sorting places wholly unindexed subsections after known ones.
        if idx is None:
            idx = float('inf')

        # Track order of first occurrence
        if parent not in top_level_order:
            top_level_order.append(parent)

        if page is not None:
            sections[parent]["pages"].add(page)
        sections[parent]["chunks"] += 1
        sections[parent]["first_index"] = min(sections[parent]["first_index"], idx)

        if subsection:
            if page is not None:
                sections[parent]["subsections"][subsection]["pages"].add(page)
            sections[parent]["subsections"][subsection]["chunks"] += 1
            sections[parent]["subsections"][subsection]["first_index"] = min(
                sections[parent]["subsections"][subsection]["first_index"], idx
            )

    result = []
    for parent in top_level_order:
        info = sections[parent]
        subs = []
        for sub_name, sub_info in sorted(
            info["subsections"].items(),
            key=lambda x: x[1]["first_index"]
        ):
            subs.append({
                "name": sub_name,
                "page_numbers": sorted(sub_info["pages"]),
                "chunk_count": sub_info["chunks"]
            })

        result.append({
            "name": parent,
            # False for pieces with no stored section name, listed as "Unknown".
            "name_stored": parent in stored_names,
            "is_top_level": True,
            "page_numbers": sorted(info["pages"]),
            "chunk_count": info["chunks"],
            "subsections": subs
        })
    return result, top_level_order


async def get_document_sections_hierarchical(
    document_id: str,
    user_id: str,
    *,
    readable: ReadableFiles,
) -> Dict[str, Any]:
    """
    Get document sections organized hierarchically (top-level -> subsections).

    Returns a structured hierarchy useful for display and navigation:
    {
        "sections": [
            {
                "name": "Materials and Methods",
                "is_top_level": True,
                "page_numbers": [2, 3],
                "chunk_count": 15,
                "subsections": [
                    {"name": "Fly Strains", "page_numbers": [2], "chunk_count": 3},
                    {"name": "Cell Culture", "page_numbers": [2, 3], "chunk_count": 5}
                ]
            },
            ...
        ],
        "top_level_sections": ["<paper title>", "Abstract", "Introduction", "Materials and Methods", "Results", "Discussion", "References"],
        "files": [
            {
                "file_id": "...", "name": "paper.pdf", "role": "main", "kind": "PDF",
                "chunk_index_start": 0, "chunk_index_end": 41, "chunk_count": 42,
                "sections": [...], "top_level_sections": [...]
            },
            ...
        ]
    }

    ``sections`` and ``top_level_sections`` cover every readable file together;
    ``files`` lists each readable file in tab order with its own outline, under
    the name the model sees (``ReadableFiles.labelled``).

    Args:
        document_id: Document UUID
        user_id: User identifier for tenant scoping
        readable: The run's readable files; only their pieces are listed

    Returns:
        Hierarchical structure of document sections
    """
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped section listing")
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return {"sections": [], "top_level_sections": [], "files": []}

    def _fetch():
        connection = get_connection()
        if not connection:
            raise RuntimeError("No Weaviate connection established")
        with connection.session() as client:
            from ..weaviate_helpers import get_user_collections
            chunk_collection, _ = get_user_collections(client, user_id)

            from collections import defaultdict

            objects = _fetch_every_object(
                chunk_collection,
                filters=readable_filter,
                return_properties=[
                    "parentSection",
                    "subsection",
                    "isTopLevel",
                    "pageNumber",
                    "chunkIndex"
                ],
            )

            by_file: Dict[str, List[Any]] = defaultdict(list)
            for obj in objects:
                own_file = readable.file_for(obj.properties.get("chunkIndex"))
                if own_file is None:
                    raise ValueError("Section listing returned a piece outside the readable files")
                by_file[own_file.file_id].append(obj)

            sections, top_level_order = _outline(objects, readable)
            files = []
            for label, own_file in readable.labelled():
                file_sections, file_top_level = _outline(by_file.get(own_file.file_id, []), readable)
                files.append({
                    "file_id": own_file.file_id,
                    "name": label,
                    "role": own_file.role,
                    "kind": own_file.kind,
                    "chunk_index_start": own_file.chunk_index_start,
                    "chunk_index_end": own_file.chunk_index_end,
                    "chunk_count": own_file.chunk_count,
                    "sections": file_sections,
                    "top_level_sections": file_top_level,
                })
            return {
                "sections": sections,
                "top_level_sections": top_level_order,
                "files": files,
            }

    # Dispatch failures propagate to optional-context recovery; never run I/O on the loop.
    return await asyncio.to_thread(_fetch)


def _non_negative_int_count(delete_result: Any, field: str) -> int:
    value = getattr(delete_result, field)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"Weaviate chunk delete returned invalid {field} count")
    return int(value)


def chunk_wipe_counts(delete_result: Any) -> tuple[int, int, int]:
    """Return validated non-negative (successful, matches, failed) counts from delete_many."""
    return (
        _non_negative_int_count(delete_result, "successful"),
        _non_negative_int_count(delete_result, "matches"),
        _non_negative_int_count(delete_result, "failed"),
    )


def chunk_wipe_is_complete(chunks_deleted: int, chunks_matched: int, chunks_failed: int) -> bool:
    """A bulk chunk wipe is complete only when zero failed and every matched chunk was deleted."""
    return chunks_failed == 0 and chunks_deleted == chunks_matched


def _require_complete_chunk_wipe(delete_result: Any, *, scope: str) -> int:
    chunks_deleted, chunks_matched, chunks_failed = chunk_wipe_counts(delete_result)
    if not chunk_wipe_is_complete(chunks_deleted, chunks_matched, chunks_failed):
        raise RuntimeError(
            f"Incomplete chunk deletion for {scope} "
            f"(deleted={chunks_deleted}, matched={chunks_matched}, failed={chunks_failed})"
        )
    return chunks_deleted


def delete_chunk_range(
    document_id: str,
    user_id: str,
    *,
    start: int,
    end: int,
    caller_reports_failure: bool = False,
) -> int:
    """Delete one file's pieces: ``documentId`` and ``start <= chunkIndex <= end``, in the owner's tenant.

    Only that range is touched, so another file's pieces of the same paper stay.
    Returns the number deleted.
    """

    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk deletion")
    if type(start) is not int or type(end) is not int or start < 0 or end < start:
        raise ValueError("A piece range needs 0 <= start <= end")
    connection = (
        get_connection(caller_reports_failure=True)
        if caller_reports_failure
        else get_connection()
    )
    if not connection:
        raise RuntimeError("No Weaviate connection established")
    from weaviate.classes.query import Filter

    from ..weaviate_helpers import get_user_collections

    with connection.session(caller_reports_failure=caller_reports_failure) as client:
        chunk_collection, _ = get_user_collections(client, user_id)
        result = chunk_collection.data.delete_many(
            where=(
                Filter.by_property("documentId").equal(document_id)
                & Filter.by_property("chunkIndex").greater_or_equal(start)
                & Filter.by_property("chunkIndex").less_or_equal(end)
            )
        )
    return _require_complete_chunk_wipe(result, scope="a range")


def delete_pieces_of_deleted_paper(
    document_id: str,
    user_id: str,
    *,
    caller_reports_failure: bool = False,
) -> int:
    """Delete every piece filed under a paper id whose paper row no longer exists, in the owner's tenant.

    Only for a paper that is already gone (no file of any other paper has its id).
    Returns the number deleted.
    """

    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk deletion")
    connection = (
        get_connection(caller_reports_failure=True)
        if caller_reports_failure
        else get_connection()
    )
    if not connection:
        raise RuntimeError("No Weaviate connection established")
    from weaviate.classes.query import Filter

    from ..weaviate_helpers import get_user_collections

    with connection.session(caller_reports_failure=caller_reports_failure) as client:
        chunk_collection, _ = get_user_collections(client, user_id)
        result = chunk_collection.data.delete_many(where=Filter.by_property("documentId").equal(document_id))
    return _require_complete_chunk_wipe(result, scope="a deleted paper")


def delete_chunks(document_id: str, user_id: str) -> Dict[str, Any]:
    """Delete all chunks for a document.

    Args:
        document_id: Parent document UUID
        user_id: User identifier for tenant scoping (required, FR-011, FR-014)

    Returns:
        Operation result dictionary

    Raises:
        ValueError: If user_id is None (required for tenant scoping)
    """
    # T038: Validate user_id is provided (required for tenant scoping)
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk deletion (FR-011, FR-014)")

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    with connection.session() as client:
        try:
            # T038: Get tenant-scoped collections (FR-011: user-specific data isolation)
            from ..weaviate_helpers import get_user_collections
            chunk_collection, pdf_collection = get_user_collections(client, user_id)

            # Delete all chunks for this document using v4 API
            from weaviate.classes.query import Filter
            result = chunk_collection.data.delete_many(
                where=Filter.by_property("documentId").equal(document_id)
            )

            # Update document chunk count using v4 API
            pdf_collection.data.update(
                uuid=document_id,
                properties={
                    "chunkCount": 0,
                    "vectorCount": 0
                }
            )

            deleted_count = result.get("results", {}).get("successful", 0)
            logger.info("Deleted %s chunks for document %s", deleted_count, document_id)

            return {
                "success": True,
                "message": f"Deleted {deleted_count} chunks successfully",
                "documentId": document_id,
                "deletedCount": deleted_count
            }

        except Exception as e:
            logger.error("Failed to delete chunks: %s", e)
            return {
                "success": False,
                "message": f"Failed to delete chunks: {e}",
                "documentId": document_id,
                "error": {
                    "code": "CHUNK_DELETE_FAILED",
                    "details": str(e)
                }
            }


def update_chunk_embeddings(chunk_id: str, vector: List[float], user_id: str) -> Dict[str, Any]:
    """Update the embedding vector for a chunk.

    Args:
        chunk_id: Chunk UUID
        vector: Embedding vector
        user_id: User identifier for tenant scoping (required, FR-011, FR-014)

    Returns:
        Operation result dictionary

    Raises:
        ValueError: If user_id is None (required for tenant scoping)
    """
    # T038: Validate user_id is provided (required for tenant scoping)
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk embedding updates (FR-011, FR-014)")

    connection = get_connection()
    if not connection:
        raise RuntimeError("No Weaviate connection established")

    with connection.session() as client:
        try:
            # T038: Get tenant-scoped collection (FR-011: user-specific data isolation)
            from ..weaviate_helpers import get_user_collections
            chunk_collection, pdf_collection = get_user_collections(client, user_id)
            collection = chunk_collection

            # Update chunk with vector using v4 API
            collection.data.update(
                uuid=chunk_id,
                properties={},  # Empty properties since we're only updating the vector
                vector=vector
            )

            logger.info("Updated embedding for chunk %s", chunk_id)

            return {
                "success": True,
                "message": "Chunk embedding updated successfully",
                "chunkId": chunk_id
            }

        except Exception as e:
            logger.error("Failed to update chunk embedding: %s", e)
            return {
                "success": False,
                "message": f"Failed to update chunk embedding: {e}",
                "chunkId": chunk_id,
                "error": {
                    "code": "EMBEDDING_UPDATE_FAILED",
                    "details": str(e)
                }
            }


# Async wrapper functions for FastAPI endpoints
async def get_chunks(
    document_id: str, pagination: Dict[str, Any], user_id: str, *, readable: ReadableFiles,
) -> Dict[str, Any]:
    """Get the chunks of a document's readable files using Weaviate v4 collections API.

    Args:
        document_id: Parent document UUID
        pagination: Dict with page, page_size, include_metadata
        user_id: User identifier for tenant scoping (required, FR-011, FR-014)
        readable: The document's readable files; only their pieces are listed and counted

    Returns:
        Dictionary with chunks and total count

    Raises:
        ValueError: If user_id is None (required for tenant scoping)
    """
    # T038: Validate user_id is provided (required for tenant scoping)
    if not user_id:
        raise ValueError("user_id is required for tenant-scoped chunk retrieval (FR-011, FR-014)")
    readable_filter = readable_pieces_filter(document_id, readable)
    if readable_filter is None:
        return {"chunks": [], "total": 0}
    import asyncio
    from weaviate.classes.query import Sort

    # Extract pagination parameters
    page = pagination.get("page", 1)
    page_size = pagination.get("page_size", 50)
    include_metadata = pagination.get("include_metadata", True)

    # Calculate offset for pagination
    offset = (page - 1) * page_size

    # Define the sync function to run in executor
    def _fetch_page():
        connection = get_connection()
        if not connection:
            raise RuntimeError("No Weaviate connection established")

        with connection.session() as client:
            try:
                # T038: Get tenant-scoped collection (FR-011: user-specific data isolation)
                from ..weaviate_helpers import get_user_collections
                chunk_collection, pdf_collection = get_user_collections(client, user_id)
                collection = chunk_collection

                # Main page query. Offset pages need a total order, so the
                # object id breaks chunkIndex ties.
                response = collection.query.fetch_objects(
                    filters=readable_filter,
                    sort=Sort.by_property("chunkIndex", ascending=True).by_id(ascending=True),
                    limit=page_size,
                    offset=offset,
                    include_vector=False,
                    return_properties=[
                        "chunkIndex",
                        "content",
                        "contentPreview",
                        "elementType",
                        "pageNumber",
                        "sectionTitle",
                        "metadata",
                        "documentId",
                        "docItemProvenance"  # Add provenance field
                    ]
                )

                # Extract chunks from response and map to expected field names
                chunks = []
                for obj in response.objects:
                    # Parse metadata if it's a string
                    metadata = obj.properties.get("metadata", {})
                    if isinstance(metadata, str):
                        try:
                            metadata = json.loads(metadata)
                        except (TypeError, json.JSONDecodeError):
                            metadata = {}

                    # Ensure required metadata fields exist
                    if not isinstance(metadata, dict):
                        metadata = {}

                    # Repair missing or null required fields before returning data
                    # through the strict Pydantic response model.
                    content = obj.properties.get("content", "")
                    character_count = metadata.get("character_count")
                    if not isinstance(character_count, int) or character_count < 0:
                        metadata["character_count"] = len(content)

                    word_count = metadata.get("word_count")
                    if not isinstance(word_count, int) or word_count < 0:
                        metadata["word_count"] = len(content.split())

                    # Convert UUID to string - Weaviate returns _WeaviateUUIDInt objects
                    chunk_id = str(obj.uuid) if hasattr(obj, 'uuid') else str(obj.properties.get("chunkIndex", 0))

                    # Parse docItemProvenance if it exists
                    doc_items = []
                    doc_items_str = obj.properties.get("docItemProvenance")
                    if doc_items_str:
                        try:
                            doc_items = (
                                json.loads(doc_items_str)
                                if isinstance(doc_items_str, str)
                                else doc_items_str
                            )
                        except (TypeError, json.JSONDecodeError):
                            logger.warning("Failed to parse docItemProvenance for chunk %s", chunk_id)
                            doc_items = []

                    minimal_metadata = {
                        "character_count": metadata["character_count"],
                        "word_count": metadata["word_count"],
                    }

                    chunk_data = {
                        "id": chunk_id,
                        "document_id": document_id,  # We know this from the filter
                        "chunk_index": obj.properties.get("chunkIndex"),
                        "content": content,
                        "contentPreview": obj.properties.get("contentPreview"),
                        "element_type": obj.properties.get("elementType"),
                        "page_number": obj.properties.get("pageNumber"),
                        "sectionTitle": obj.properties.get("sectionTitle"),
                        # The API schema always requires character/word counts even when
                        # callers opt out of the heavier metadata payload.
                        "metadata": metadata if include_metadata else minimal_metadata,
                        "doc_items": doc_items  # Include provenance data
                    }
                    chunks.append(chunk_data)

                # The store counts every readable chunk of the document, with no window.
                total = collection.aggregate.over_all(
                    filters=readable_filter,
                    total_count=True,
                ).total_count

                return {
                    "chunks": chunks,
                    "total": total
                }

            except Exception as e:
                logger.error("Failed to get chunks: %s", e, exc_info=True)
                raise

    # Use asyncio.to_thread for Python 3.9+ or fall back to run_in_executor
    try:
        if hasattr(asyncio, 'to_thread'):
            result = await asyncio.to_thread(_fetch_page)
        else:
            # Fallback for Python < 3.9
            loop = asyncio.get_event_loop()
            result = await loop.run_in_executor(None, _fetch_page)
    except Exception as e:
        logger.error("Error fetching chunks: %s", e)
        raise

    return result
