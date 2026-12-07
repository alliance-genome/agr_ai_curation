"""Tests for provider-backed Markdown ingestion."""

from __future__ import annotations

import json
import hashlib
import uuid
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock

import pytest

from src.lib.document_sources.ingestion import (
    DocumentSourceIngestionError,
    DocumentSourceMarkdownValidationError,
    DocumentSourceMarkdownValidatorUnavailable,
    MARKDOWN_VALIDATOR_UNAVAILABLE_MESSAGE,
    ProviderMarkdownIngestionRequest,
    ingest_provider_markdown_document,
)
from src.lib.document_sources.figure_metadata import (
    apply_provider_figure_page_provenance,
    append_provider_figure_metadata_markdown,
    normalize_provider_figure_metadata_sidecar,
    render_provider_figure_metadata_appendix,
)
from src.lib.openai_agents.evidence_spans import build_evidence_spans
import src.lib.openai_agents.tools.record_evidence as record_evidence
from src.lib.pipeline.chunk import chunk_parsed_document
from src.lib.pipeline import figure_locator_resolution as locator
from src.lib.pipeline.pdfx_parser import markdown_to_pipeline_elements
import src.lib.document_sources.ingestion as ingestion
from src.models.pipeline import ProcessingStage
from src.models.strategy import ChunkingStrategy


class _FakeMarkdownProvider:
    """Neutral document-source provider test double for Markdown validation."""

    provider_id = "example_source"

    def __init__(self, validate_fn=None):
        self._validate_fn = validate_fn
        self.validated: list[str] = []

    def validate_markdown(self, markdown: str):
        self.validated.append(markdown)
        if self._validate_fn is not None:
            return self._validate_fn(markdown)
        return ()


def test_provider_markdown_validation_delegates_to_provider_policy() -> None:
    provider = _FakeMarkdownProvider(
        validate_fn=lambda _md: ("CUSTOM-W1: advisory note",)
    )

    elements, warnings = ingestion.provider_markdown_to_pipeline_elements(
        "# Title\n\nBody text.\n",
        provider=provider,
    )

    assert provider.validated == ["# Title\n\nBody text.\n"]
    assert warnings == ["CUSTOM-W1: advisory note"]
    assert elements


def test_provider_markdown_content_error_propagates_as_validation_error() -> None:
    provider = _FakeMarkdownProvider(
        validate_fn=lambda _md: (_ for _ in ()).throw(
            DocumentSourceMarkdownValidationError("CUSTOM-E1: invalid syntax")
        )
    )

    with pytest.raises(
        DocumentSourceMarkdownValidationError,
        match="CUSTOM-E1: invalid syntax",
    ):
        ingestion.provider_markdown_to_pipeline_elements(
            "# Title\n",
            provider=provider,
        )


def test_provider_markdown_validator_crash_raises_chain_free_unavailable_error() -> None:
    provider = _FakeMarkdownProvider(
        validate_fn=lambda _md: (_ for _ in ()).throw(
            RuntimeError("sensitive raw manuscript snippet")
        )
    )

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as exc_info:
        ingestion.provider_markdown_to_pipeline_elements(
            "# Title\n",
            provider=provider,
        )

    assert not isinstance(exc_info.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(exc_info.value, DocumentSourceIngestionError)
    assert "RuntimeError" in str(exc_info.value)
    assert "sensitive raw manuscript snippet" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_provider_markdown_validator_unavailable_is_sanitized_at_core_boundary() -> None:
    def _raise_chained(_md: str):
        raise DocumentSourceMarkdownValidatorUnavailable(
            "secret provider diagnostic text"
        ) from RuntimeError("secret dependency exception text")

    provider = _FakeMarkdownProvider(validate_fn=_raise_chained)

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as exc_info:
        ingestion.provider_markdown_to_pipeline_elements("# Title\n", provider=provider)

    assert "secret provider diagnostic text" not in str(exc_info.value)
    assert "secret dependency exception text" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    "bad_return",
    [
        lambda _md: None,
        lambda _md: "bare warning string",
        lambda _md: b"bytes warning",
        lambda _md: ["valid warning", None],
        lambda _md: (item for item in (_ for _ in ()).throw(RuntimeError("iter boom"))),
    ],
)
def test_provider_markdown_malformed_warning_return_raises_validator_unavailable(
    bad_return,
) -> None:
    provider = _FakeMarkdownProvider(validate_fn=bad_return)

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as exc_info:
        ingestion.provider_markdown_to_pipeline_elements("# Title\n", provider=provider)

    assert not isinstance(exc_info.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(exc_info.value, DocumentSourceIngestionError)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def _source_provenance(*, markdown="# Results\n\nText.\n", **overrides):
    payload = {
        "provider": "abc_literature",
        "reference_id": "101",
        "reference_curie": "AGRKB:101",
        "source_file_id": "source-file-1",
        "converted_artifact_id": "converted-file-1",
        "converted_artifact_sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
        "source_md5": "abc123",
        "file_class": "converted_merged_main",
        "file_extension": "md",
        "access_scope": "restricted",
        "access_group_ids": ["FB"],
        "viewer_mode": "local_pdf",
    }
    payload.update(overrides)
    return payload


FILE_ID = "file-1"


def _patch_file_steps(monkeypatch, *, range_start=0, offset=False):
    """Stub the per-file steps; chunk dicts keep their indices unless ``offset`` is set."""
    steps = SimpleNamespace(
        main_file_id=Mock(return_value=FILE_ID),
        pending=Mock(),
        failed=Mock(),
        reserve=Mock(return_value=range_start),
        ready=Mock(),
    )
    monkeypatch.setattr(ingestion, "main_file_id", steps.main_file_id)
    monkeypatch.setattr(ingestion, "mark_file_pending", steps.pending)
    monkeypatch.setattr(ingestion, "mark_file_failed", steps.failed)
    monkeypatch.setattr("src.lib.document_files.service.reserve_file_chunk_range", steps.reserve)
    monkeypatch.setattr("src.lib.document_files.service.mark_file_ready", steps.ready)
    if not offset:
        monkeypatch.setattr("src.lib.pipeline.chunk.offset_chunk_indices", lambda chunks, _start: chunks)
    return steps


@pytest.mark.asyncio
@pytest.mark.parametrize("overrides", [
    {"converted_artifact_sha256": None},
    {"converted_artifact_sha256": "A" * 64},
    {"converted_artifact_sha256": "a" * 63},
    {"converted_artifact_sha256": "0" * 64},
    {"converted_artifact_id": None},
])
async def test_ingestion_rejects_missing_or_inconsistent_artifact_identity(monkeypatch, overrides):
    owned = AsyncMock()
    monkeypatch.setattr(ingestion, "_require_owned_document", owned)
    with pytest.raises(DocumentSourceIngestionError, match="Converted artifact identity"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1", user_id="user-1", document_owner_user_id=42,
                markdown="# Results\n\nText.\n", source_provenance=_source_provenance(**overrides),
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )
    owned.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("filename", [None, "renamed-paper.pdf"])
async def test_persist_ingestion_metadata_stores_digest_with_downloaded_artifact(monkeypatch, filename):
    document = SimpleNamespace(id="doc-1", filename="original.pdf")
    file_row = SimpleNamespace(document_id="doc-1", role="main", display_name="original.pdf")
    session = Mock()
    session.get.return_value = file_row
    monkeypatch.setattr("src.models.sql.database.SessionLocal", lambda: session)
    monkeypatch.setattr(ingestion, "_query_owned_document", lambda *args, **kwargs: document)
    provenance = _source_provenance()
    await ingestion._persist_ingestion_metadata(
        document_id="doc-1", file_id=FILE_ID, user_id="user-1", owner_user_id=42,
        source_provenance=provenance,
        source_markdown_path="user-1/source_markdown/doc-1.md",
        processed_json_path="user-1/processed_json/doc-1.json",
        filename=filename,
    )
    # Paper-level provenance stays on the paper; per-file values land on the file row.
    assert document.source_provider == "abc_literature"
    assert document.source_provider_reference_curie == "AGRKB:101"
    assert not hasattr(document, "source_provider_converted_artifact_id")
    assert file_row.source_provider_converted_artifact_id == provenance["converted_artifact_id"]
    assert file_row.source_converted_artifact_sha256 == provenance["converted_artifact_sha256"]
    assert file_row.processed_json_path == "user-1/processed_json/doc-1.json"
    assert file_row.source_markdown_path == "user-1/source_markdown/doc-1.md"
    assert file_row.source_import_status == "processing"
    expected_name = filename or "original.pdf"
    assert document.filename == expected_name
    assert file_row.display_name == expected_name
    session.commit.assert_called_once()


@pytest.mark.asyncio
async def test_original_source_file_preserves_utf8_and_crlf_bytes(monkeypatch, tmp_path):
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))
    original = "\ufeff # Résults\r\n\r\nβ cells.  \r\n".encode("utf-8")
    file_id = uuid.uuid4()
    relative = await ingestion._save_source_markdown(
        markdown=original.decode("utf-8"), file_id=file_id, user_id="user-1",
    )
    assert relative == f"user-1/source_markdown/{file_id}.md"
    assert (tmp_path / relative).read_bytes() == original


@pytest.mark.asyncio
async def test_each_file_of_a_paper_keeps_its_own_markdown_and_processed_elements(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: str(tmp_path))
    main_id, supplement_id = uuid.uuid4(), uuid.uuid4()

    paths = [
        await ingestion._save_source_markdown(markdown=f"# {name}\n", file_id=file_id, user_id="user-1")
        for name, file_id in (("Main", main_id), ("Table S1", supplement_id))
    ] + [
        await ingestion._save_processed_json(
            elements=[{"type": "Title", "text": name}], file_id=file_id, user_id="user-1"
        )
        for name, file_id in (("Main", main_id), ("Table S1", supplement_id))
    ]

    assert len(set(paths)) == 4
    assert (tmp_path / paths[0]).read_text(encoding="utf-8") == "# Main\n"
    assert (tmp_path / paths[1]).read_text(encoding="utf-8") == "# Table S1\n"
    assert json.loads((tmp_path / paths[3]).read_text(encoding="utf-8"))[0]["text"] == "Table S1"


@pytest.mark.asyncio
async def test_shared_indexing_checks_owner_before_any_model_or_storage_work(monkeypatch):
    monkeypatch.setattr(
        ingestion, "_require_owned_document",
        AsyncMock(side_effect=DocumentSourceIngestionError("Document owner mismatch")),
    )
    hierarchy = AsyncMock()
    store = AsyncMock()
    monkeypatch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy", hierarchy)
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", store)
    with pytest.raises(DocumentSourceIngestionError, match="owner mismatch"):
        await ingestion.index_owned_document_elements(
            [{"text": "Synthetic paper", "metadata": {}}],
            document_id="isolated-document",
            file_id=FILE_ID,
            user_id="owner-1",
            owner_user_id=42,
            weaviate_client=object(),
            strategy=ChunkingStrategy.get_research_strategy(),
            sectioning=ingestion.model_sections("isolated-document"),
        )
    hierarchy.assert_not_awaited()
    store.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stop_stage", ["hierarchy", "chunking", "figure_locators", "vector_storage"])
async def test_shared_indexing_checkpoint_failure_stops_next_stage(monkeypatch, stop_stage):
    reporter = Mock()
    monkeypatch.setattr(ingestion, "report_runtime_exception", reporter, raising=False)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", AsyncMock())
    steps = _patch_file_steps(monkeypatch)
    elements = [{"text": "Synthetic evidence", "metadata": {}}]
    operations = {
        "hierarchy": AsyncMock(return_value=(elements, {})),
        "chunking": AsyncMock(return_value=[{"chunk_index": 0, "content": "Synthetic evidence"}]),
        "figure_locators": AsyncMock(return_value=[]),
        "vector_storage": AsyncMock(),
    }
    monkeypatch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy", operations["hierarchy"])
    monkeypatch.setattr("src.lib.pipeline.chunk.chunk_parsed_document", operations["chunking"])
    monkeypatch.setattr("src.lib.pipeline.figure_locator_resolution.resolve_figure_locators", operations["figure_locators"])
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", operations["vector_storage"])

    async def checkpoint(stage):
        if stage == stop_stage:
            raise RuntimeError("synthetic lease lost")

    with pytest.raises(RuntimeError, match="lease lost"):
        await ingestion.index_owned_document_elements(
            elements, document_id="isolated-document", file_id=FILE_ID, user_id="owner-1",
            owner_user_id=42, weaviate_client=object(),
            strategy=ChunkingStrategy.get_research_strategy(), stage_checkpoint=checkpoint,
            sectioning=ingestion.model_sections("isolated-document"),
        )
    operations[stop_stage].assert_not_awaited()
    operations["vector_storage"].assert_not_awaited()
    steps.ready.assert_not_called()
    reporter.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["resolution", "metadata"])
@pytest.mark.parametrize("reporter_fails", [False, True])
async def test_shared_indexing_reports_hierarchy_failure_and_continues(
    monkeypatch, caplog, failure_stage, reporter_fails,
):
    sensitive = "private document text and provider payload"
    elements = [{"text": sensitive, "metadata": {}}]
    resolved = [{"text": sensitive, "metadata": {"section": "Results"}}]
    chunks = [{"content": sensitive}, {"content": sensitive}]
    error = RuntimeError(sensitive)
    hierarchy = AsyncMock(return_value=(resolved, {"sections": [sensitive]}))
    metadata = AsyncMock()
    if failure_stage == "resolution":
        hierarchy.side_effect = error
    else:
        metadata.side_effect = error
    reporter = Mock(side_effect=RuntimeError(sensitive) if reporter_fails else None)
    monkeypatch.setattr(ingestion, "report_runtime_exception", reporter, raising=False)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    paper_status = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", paper_status)
    steps = _patch_file_steps(monkeypatch)
    monkeypatch.setattr(ingestion, "_store_hierarchy_metadata", metadata)
    monkeypatch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy", hierarchy)
    chunk = AsyncMock(return_value=chunks)
    figures = AsyncMock(return_value=chunks)
    store = AsyncMock()
    monkeypatch.setattr("src.lib.pipeline.chunk.chunk_parsed_document", chunk)
    monkeypatch.setattr("src.lib.pipeline.figure_locator_resolution.resolve_figure_locators", figures)
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", store)
    client = object()
    strategy = ChunkingStrategy.get_research_strategy()

    receipt = ingestion.PDFProcessingReceipt(document_id="doc-1")
    result = await ingestion.index_owned_document_elements(
        elements, document_id="doc-1", file_id=FILE_ID, user_id="owner-1", owner_user_id=42,
        weaviate_client=client, strategy=strategy, sectioning=ingestion.model_sections("doc-1", receipt=receipt), receipt=receipt,
    )

    assert result == 2
    assert receipt.to_dict()["stages"]["hierarchy"]["status"] == (
        "failed" if failure_stage == "resolution" else "completed"
    )
    # The per-file part never touches the paper's status.
    paper_status.assert_not_awaited()
    steps.reserve.assert_called_once_with("doc-1", FILE_ID, 2)
    steps.ready.assert_called_once_with(FILE_ID, text_bytes=len(sensitive.encode("utf-8")))
    if failure_stage == "metadata":
        assert metadata.await_args.args[:2] == ("doc-1", FILE_ID)
    chunk.assert_awaited_once_with(
        elements if failure_stage == "resolution" else resolved, strategy, "doc-1",
    )
    figures.assert_awaited_once_with(
        chunks, provider_figure_metadata=(), record_batch_count=receipt.record_figure_locator_batch_count,
    )
    store.assert_awaited_once_with(chunks, "doc-1", client, "owner-1", chunk_range=(0, 1))
    reporter.assert_called_once()
    reported = reporter.call_args.args[0]
    assert reported is not error
    assert reported.__traceback__ is not None
    assert reported.__context__ is None
    assert reported.__cause__ is None
    assert reporter.call_args.kwargs == {
        "component": "document_ingestion",
        "operation": "hierarchy_resolution_failed",
        "context": {"document_id": "doc-1"},
    }
    assert sensitive not in str(reported)
    assert sensitive not in caplog.text
    records = [record for record in caplog.records if record.name == ingestion.__name__]
    assert len(records) == (2 if reporter_fails else 1)
    assert all("doc-1" in record.getMessage() for record in records)
    assert all(record.sentry_skip_event for record in records)


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_runs_pipeline(monkeypatch):
    reporter = Mock()
    monkeypatch.setattr(ingestion, "report_runtime_exception", reporter, raising=False)
    monkeypatch.setattr(
        ingestion,
        "_save_source_markdown",
        AsyncMock(return_value="user-1/source_markdown/doc-1.md"),
    )
    monkeypatch.setattr(
        ingestion,
        "_save_processed_json",
        AsyncMock(return_value="user-1/processed_json/doc-1.json"),
    )
    persist_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_persist_ingestion_metadata", persist_mock)
    monkeypatch.setattr(ingestion, "_store_hierarchy_metadata", AsyncMock())
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    steps = _patch_file_steps(monkeypatch)
    finalize = AsyncMock()
    monkeypatch.setattr(ingestion, "finalize_new_paper", finalize)

    async def fake_resolve(elements):
        return elements, SimpleNamespace(model_dump=lambda: {"sections": []})

    async def fake_chunk(elements, strategy, document_id):
        del strategy
        assert document_id == "doc-1"
        return [{"chunk_index": 0, "content": elements[0]["text"], "metadata": {}}]

    store_mock = AsyncMock()
    monkeypatch.setattr(
        "src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
        fake_resolve,
    )
    monkeypatch.setattr("src.lib.pipeline.chunk.chunk_parsed_document", fake_chunk)
    figure_locator_mock = AsyncMock(side_effect=lambda chunks, **_kwargs: chunks)
    monkeypatch.setattr(
        "src.lib.pipeline.figure_locator_resolution.resolve_figure_locators",
        figure_locator_mock,
    )
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", store_mock)

    result = await ingest_provider_markdown_document(
        ProviderMarkdownIngestionRequest(
            document_id="doc-1",
            user_id="user-1",
            document_owner_user_id=42,
            markdown="# Results\n\n<!-- page: 2 -->\nSignal from **B cells**.\n",
            source_provenance=_source_provenance(
                markdown="# Results\n\n<!-- page: 2 -->\nSignal from **B cells**.\n",
                access_scope="Restricted",
            ),
        ),
        weaviate_client=object(),
        provider=_FakeMarkdownProvider(),
    )

    assert result.processing_result.success is True
    reporter.assert_not_called()
    assert result.processing_result.stages_completed == [
        ProcessingStage.PARSING,
        ProcessingStage.CHUNKING,
        ProcessingStage.STORING,
    ]
    assert result.element_count == 2
    assert result.chunk_count == 1
    store_mock.assert_awaited_once()
    figure_locator_mock.assert_awaited_once_with(
        [{"chunk_index": 0, "content": "Results", "metadata": {}}],
        provider_figure_metadata=(), record_batch_count=ANY,
    )
    persist_mock.assert_awaited_once()
    persisted_call = persist_mock.await_args_list[-1]
    persisted_kwargs = persisted_call.kwargs
    assert persisted_kwargs["source_provenance"]["access_scope"] == "restricted"
    assert persisted_kwargs["owner_user_id"] == 42
    assert persisted_kwargs["source_markdown_path"] == "user-1/source_markdown/doc-1.md"
    assert persisted_kwargs["file_id"] == FILE_ID
    assert [call.kwargs["status"] for call in status_mock.await_args_list] == ["processing"]
    steps.main_file_id.assert_called_once_with("doc-1")
    steps.pending.assert_called_once_with(FILE_ID)
    steps.ready.assert_called_once()
    steps.failed.assert_not_called()
    finalize.assert_awaited_once()
    assert finalize.await_args.args == ("doc-1",)
    assert finalize.await_args.kwargs["user_id"] == "user-1"
    assert finalize.await_args.kwargs["owner_user_id"] == 42


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_requires_access_scope(monkeypatch):
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)

    with pytest.raises(DocumentSourceIngestionError, match="source access scope"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(access_scope=None),
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )

    status_mock.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("access_scope", ["unknown", "alliance"])
async def test_ingest_provider_markdown_document_rejects_unknown_access_scope(
    monkeypatch,
    access_scope,
):
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)

    with pytest.raises(DocumentSourceIngestionError, match="global, any_group or restricted"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(access_scope=access_scope),
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )

    status_mock.assert_not_awaited()


def test_provider_markdown_ingestion_allows_global_without_mods() -> None:
    provenance = ingestion._require_ingestable_provenance(
        _source_provenance(access_scope="GLOBAL", access_group_ids=None)
    )

    assert provenance["access_scope"] == "global"


def test_provider_markdown_ingestion_allows_any_group_without_mods() -> None:
    provenance = ingestion._require_ingestable_provenance(
        _source_provenance(access_scope="any_group", access_group_ids=None)
    )

    assert provenance["access_scope"] == "any_group"


def test_render_provider_figure_metadata_appendix_uses_caption_as_legend() -> None:
    appendix = render_provider_figure_metadata_appendix(
        [
            {
                "metadata_artifact_id": "110",
                "display_name": "paper_image_001",
                "figure_label": "Figure 1",
                "figure_number": "1",
                "caption_text": "Fig. 1A shows wg expression in the wing disc.",
                "nearby_text": "Nearby result text.",
                "page_index": 2,
            }
        ]
    )

    assert "## Provider Figure Metadata" in appendix
    assert "### Provider Figure: Figure 1" in appendix
    assert "Metadata artifact: 110" in appendix
    assert "Legend:\nFig. 1A shows wg expression in the wing disc." in appendix
    assert "Nearby text:\nNearby result text." in appendix


def test_render_provider_figure_metadata_appendix_falls_back_to_nearby_text() -> None:
    appendix = render_provider_figure_metadata_appendix(
        [
            {
                "metadata_artifact_id": "111",
                "display_name": "paper_image_002",
                "figure_label": "Figure 2",
                "nearby_text": "Fig. 2 shows eve expression.",
            }
        ]
    )

    assert "### Provider Figure: Figure 2" in appendix
    assert "Legend:" not in appendix
    assert "Nearby text:\nFig. 2 shows eve expression." in appendix


def test_render_provider_figure_metadata_escapes_markdown_control_lines() -> None:
    appendix = render_provider_figure_metadata_appendix(
        [
            {
                "metadata_artifact_id": "112",
                "display_name": "paper_image_003",
                "figure_label": "Figure 3",
                "caption_text": "## Abstract\nFig. 3A shows expression.",
                "nearby_text": "<!-- page: 1 -->\nFig. 3B nearby.",
            }
        ]
    )

    assert "Legend:\n\\## Abstract\nFig. 3A shows expression." in appendix
    assert "Nearby text:\n\\<!-- page: 1 -->\nFig. 3B nearby." in appendix


def test_normalize_provider_figure_metadata_sidecar_rejects_invalid_json() -> None:
    with pytest.raises(ValueError, match="not valid UTF-8 JSON"):
        normalize_provider_figure_metadata_sidecar(
            b"{not-json",
            metadata_artifact_id="bad-meta",
        )


def test_normalize_provider_figure_metadata_sidecar_rejects_empty_payload() -> None:
    with pytest.raises(ValueError, match="no indexable figure metadata"):
        normalize_provider_figure_metadata_sidecar(
            b'{"display_name":"   ","caption_text":" "}',
            metadata_artifact_id="empty-meta",
        )


def test_normalize_provider_figure_metadata_converts_zero_based_page_once() -> None:
    entry = normalize_provider_figure_metadata_sidecar(
        b'{"figure_label":"Figure 1","caption_text":"Legend.","page_index":2}',
        metadata_artifact_id="figure-meta-1",
    )

    assert entry["page_index"] == 2
    assert entry["page_number"] == 3


@pytest.mark.parametrize("page_index", [None, -1, True, 2.5, "2", "bad"])
def test_normalize_provider_figure_metadata_does_not_invent_invalid_page(
    page_index,
) -> None:
    raw = (
        '{"figure_label":"Figure 1","caption_text":"Legend.","page_index":'
        + json.dumps(page_index)
        + "}"
    ).encode()

    entry = normalize_provider_figure_metadata_sidecar(
        raw,
        metadata_artifact_id="figure-meta-invalid-page",
    )

    assert "page_index" not in entry
    assert "page_number" not in entry


@pytest.mark.asyncio
@pytest.mark.parametrize("page_field", ["", ',"page_index":"bad"'])
async def test_provider_figure_chunk_does_not_invent_absent_or_malformed_page(
    page_field,
) -> None:
    entry = normalize_provider_figure_metadata_sidecar(
        (
            '{"figure_label":"Figure 1","caption_text":"Provider legend."'
            + page_field
            + "}"
        ).encode(),
        metadata_artifact_id="figure-meta-unknown-page",
    )
    markdown = append_provider_figure_metadata_markdown("# Results\n\nText.", [entry])
    elements = markdown_to_pipeline_elements(markdown)
    apply_provider_figure_page_provenance(elements, [entry])

    chunks = await chunk_parsed_document(
        elements,
        ChunkingStrategy.get_research_strategy(),
        "doc-unknown-page",
    )
    provider_chunk = next(
        chunk for chunk in chunks if "Provider legend." in chunk.content
    )

    assert provider_chunk.page_number is None


@pytest.mark.parametrize(
    "figure_label",
    ["Figure 2 _left_", "Figure 2 A&amp;B", "Figure 2 **bold**", "Figure 2 \\*star\\*"],
)
def test_provider_figure_page_survives_a_label_the_clean_up_changes(figure_label) -> None:
    entry = normalize_provider_figure_metadata_sidecar(
        json.dumps(
            {"figure_label": figure_label, "caption_text": "Provider legend.", "page_index": 4}
        ).encode(),
        metadata_artifact_id="figure-meta-cleaned-label",
    )
    markdown = append_provider_figure_metadata_markdown("# Results\n\nText.", [entry])
    elements = markdown_to_pipeline_elements(markdown)

    apply_provider_figure_page_provenance(elements, [entry])

    legend = next(element for element in elements if element["text"].endswith("Provider legend."))
    assert legend["metadata"]["page_number"] == 5


@pytest.mark.asyncio
async def test_literal_asterisks_survive_from_markdown_to_quotable_lines() -> None:
    markdown = (
        "# Results\n\n"
        "The \\*escaped\\* allele carries p.Tyr318*/c.954C>G.\n\n"
        "| Variant | Mark |\n| --- | --- |\n| p.Gln12* | **** |\n"
    )
    elements = markdown_to_pipeline_elements(markdown)

    chunks = await chunk_parsed_document(
        elements,
        ChunkingStrategy.get_research_strategy(),
        "doc-literal-asterisks",
    )
    stored_text = "\n".join(chunk.content for chunk in chunks)
    quotable_lines = [
        span.text
        for chunk in chunks
        for span in build_evidence_spans(chunk_id=f"chunk-{chunk.chunk_index}", chunk_text=chunk.content)
    ]

    assert "The *escaped* allele carries p.Tyr318*/c.954C>G." in stored_text
    assert "| p.Gln12* | **** |" in stored_text
    assert "The *escaped* allele carries p.Tyr318*/c.954C>G." in quotable_lines


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_indexes_provider_figure_metadata(
    monkeypatch,
) -> None:
    saved_markdown = {}

    async def fake_save_source_markdown(**kwargs):
        saved_markdown.update(kwargs)
        return "user-1/source_markdown/doc-1.md"

    monkeypatch.setattr(
        ingestion,
        "_save_source_markdown",
        fake_save_source_markdown,
    )
    monkeypatch.setattr(
        ingestion,
        "_save_processed_json",
        AsyncMock(return_value="user-1/processed_json/doc-1.json"),
    )
    monkeypatch.setattr(ingestion, "_persist_ingestion_metadata", AsyncMock())
    monkeypatch.setattr(ingestion, "_store_hierarchy_metadata", AsyncMock())
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", AsyncMock())
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    _patch_file_steps(monkeypatch, offset=True)
    monkeypatch.setattr(ingestion, "finalize_new_paper", AsyncMock())

    captured_elements = {}

    async def fake_resolve(elements):
        captured_elements["before_hierarchy"] = elements
        for element in elements:
            section_path = element.get("metadata", {}).get("section_path", [])
            provider_subsection = next(
                (
                    title
                    for title in section_path
                    if title.startswith("Provider Figure:")
                ),
                None,
            )
            if provider_subsection:
                element["parent_section"] = "Provider Figure Metadata"
                element["subsection"] = provider_subsection
                element["metadata"]["parent_section"] = "Provider Figure Metadata"
                element["metadata"]["subsection"] = provider_subsection
        return elements, SimpleNamespace(model_dump=lambda: {"sections": []})

    async def fake_chunk(elements, strategy, document_id):
        captured_elements["chunked"] = elements
        chunks = await chunk_parsed_document(elements, strategy, document_id)
        captured_elements["chunks"] = chunks
        return chunks

    monkeypatch.setattr(
        "src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
        fake_resolve,
    )
    monkeypatch.setattr("src.lib.pipeline.chunk.chunk_parsed_document", fake_chunk)
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", AsyncMock())
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_MODEL", "gpt-6.1-sol")
    monkeypatch.setenv("FIGURE_LOCATOR_LLM_REASONING", "low")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    async def fake_locator_classifier(candidates, **_kwargs):
        return locator.FigureLocatorBatchOutput(
            candidates=[
                locator.FigureLocatorCandidateOutput(
                    candidate_id=f"c{position}",
                    mentions=(
                        [
                            locator.FigureLocatorMentionOutput(
                                text="Fig. 1A",
                                cardinality="single",
                                kind="figure",
                                number="1",
                                panels=["A"],
                            )
                        ]
                        if "Fig. 1A" in candidate_text
                        else []
                    ),
                )
                for position, (_chunk, candidate_text) in enumerate(candidates)
            ]
        )

    monkeypatch.setattr(
        locator,
        "_call_figure_locator_classifier",
        fake_locator_classifier,
    )

    provider_metadata = normalize_provider_figure_metadata_sidecar(
        b'{"display_name":"paper_image_001","figure_label":"Figure 1",'
        b'"caption_text":"Fig. 1A shows wg expression in the wing disc.",'
        b'"page_index":2}',
        metadata_artifact_id="110",
    )

    result = await ingest_provider_markdown_document(
        ProviderMarkdownIngestionRequest(
            document_id="doc-1",
            user_id="user-1",
            document_owner_user_id=42,
            markdown="# Results\n\nNative result text.\n",
            source_provenance=_source_provenance(
                markdown="# Results\n\nNative result text.\n", access_scope="Restricted",
            ),
            provider_figure_metadata=(provider_metadata,),
        ),
        weaviate_client=object(),
        provider=_FakeMarkdownProvider(),
    )

    assert result.processing_result.success is True
    assert result.processing_result.observability_receipt["stages"]["figure_locator"]["batch_count"] == 1
    assert saved_markdown["markdown"] == "# Results\n\nNative result text.\n"
    persisted = ingestion._persist_ingestion_metadata.await_args.kwargs
    assert persisted["source_provenance"]["converted_artifact_sha256"] == hashlib.sha256(
        saved_markdown["markdown"].encode("utf-8")
    ).hexdigest()
    indexed_text = "\n".join(
        element["text"] for element in captured_elements["before_hierarchy"]
    )
    assert "Provider Figure Metadata" in indexed_text
    assert "Provider Figure: Figure 1" in indexed_text
    assert "Fig. 1A shows wg expression in the wing disc." in indexed_text

    provider_elements = [
        element
        for element in captured_elements["before_hierarchy"]
        if "Provider Figure: Figure 1"
        in element["metadata"].get("section_path", [])
    ]
    assert provider_elements
    assert {element["metadata"]["page_number"] for element in provider_elements} == {3}

    provider_chunk = next(
        chunk
        for chunk in captured_elements["chunks"]
        if "Fig. 1A shows wg expression in the wing disc." in chunk.content
    )
    assert provider_chunk.page_number == 3

    stored_chunk = provider_chunk.model_dump()
    stored_chunk["text"] = stored_chunk.pop("content")
    stored_chunk["id"] = "55555555-5555-4555-8555-555555555555"

    async def fake_get_chunk_by_id(**_kwargs):
        return stored_chunk

    monkeypatch.setattr(record_evidence, "get_chunk_by_id", fake_get_chunk_by_id)
    monkeypatch.setattr(record_evidence, "function_tool", lambda fn: fn)
    span = next(
        candidate
        for candidate in build_evidence_spans(
            chunk_id=stored_chunk["id"],
            chunk_text=provider_chunk.content,
            page_number=provider_chunk.page_number,
            section_title=provider_chunk.section_title,
        )
        if "wg expression" in candidate.text
    )

    from tests.readable_files_support import single_file
    monkeypatch.setattr(record_evidence, "current_readable_files", lambda: single_file("doc-1"))
    evidence = await record_evidence._create_canonical_evidence_recorder(
        "doc-1",
        "user-1",
    )(entity="wg", span_ids=[span.span_id])

    assert evidence["status"] == "verified"
    assert evidence["page"] == 3
    assert evidence["source_fragments"][0]["page"] == 3
    assert evidence["figure_reference"] == "Figure 1A"


@pytest.mark.asyncio
async def test_require_owned_document_requires_matching_auth_sub(monkeypatch):
    import src.models.sql.database as database

    fake_session = SimpleNamespace(close=Mock())
    query_mock = Mock(return_value=None)
    monkeypatch.setattr(database, "SessionLocal", lambda: fake_session)
    monkeypatch.setattr(ingestion, "_query_owned_document", query_mock)

    with pytest.raises(DocumentSourceIngestionError, match="user mismatch"):
        await ingestion._require_owned_document("doc-1", "wrong-user", 42)

    query_mock.assert_called_once()
    assert query_mock.call_args.kwargs["document_id"] == "doc-1"
    assert query_mock.call_args.kwargs["user_id"] == "wrong-user"
    assert query_mock.call_args.kwargs["owner_user_id"] == 42
    fake_session.close.assert_called_once()


@pytest.mark.asyncio
async def test_sync_sql_document_status_does_not_mutate_on_user_mismatch(monkeypatch):
    import src.models.sql.database as database

    fake_session = SimpleNamespace(close=Mock(), commit=Mock(), rollback=Mock())
    monkeypatch.setattr(database, "SessionLocal", lambda: fake_session)
    monkeypatch.setattr(ingestion, "_query_owned_document", Mock(return_value=None))

    await ingestion._sync_sql_document_status(
        "doc-1",
        user_id="wrong-user",
        owner_user_id=42,
        status="failed",
        error_message="nope",
    )

    fake_session.commit.assert_not_called()
    fake_session.rollback.assert_not_called()
    fake_session.close.assert_called_once()


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_requires_restricted_group_ids(monkeypatch):
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)

    with pytest.raises(DocumentSourceIngestionError, match="source access group IDs"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(access_group_ids=[]),
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )

    status_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_marks_validation_failure(monkeypatch):
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    steps = _patch_file_steps(monkeypatch)
    provider = _FakeMarkdownProvider(
        validate_fn=lambda _markdown: (_ for _ in ()).throw(
            DocumentSourceMarkdownValidationError("bad markdown")
        )
    )

    with pytest.raises(DocumentSourceMarkdownValidationError, match="bad markdown"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(),
            ),
            weaviate_client=object(),
            provider=provider,
        )

    assert status_mock.await_args_list[-1].kwargs == {
        "user_id": "user-1",
        "owner_user_id": 42,
        "status": "failed",
        "error_message": "bad markdown",
    }
    steps.failed.assert_called_once_with(FILE_ID, error_message="bad markdown")


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_propagates_validator_unavailable(monkeypatch):
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    steps = _patch_file_steps(monkeypatch)
    provider = _FakeMarkdownProvider(
        validate_fn=lambda _markdown: (_ for _ in ()).throw(
            DocumentSourceMarkdownValidatorUnavailable(
                "Provider Markdown validator package is unavailable"
            )
        )
    )

    with pytest.raises(DocumentSourceMarkdownValidatorUnavailable) as exc_info:
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(),
            ),
            weaviate_client=object(),
            provider=provider,
        )

    assert not isinstance(exc_info.value, DocumentSourceMarkdownValidationError)
    assert not isinstance(exc_info.value, DocumentSourceIngestionError)
    assert status_mock.await_args_list[-1].kwargs == {
        "user_id": "user-1",
        "owner_user_id": 42,
        "status": "failed",
        "error_message": MARKDOWN_VALIDATOR_UNAVAILABLE_MESSAGE,
    }
    steps.failed.assert_called_once_with(
        FILE_ID, error_message=MARKDOWN_VALIDATOR_UNAVAILABLE_MESSAGE
    )


@pytest.mark.asyncio
async def test_ingest_provider_markdown_document_checks_owner_before_file_writes(
    monkeypatch,
) -> None:
    save_markdown_mock = AsyncMock()
    save_processed_mock = AsyncMock()
    status_mock = AsyncMock()
    monkeypatch.setattr(ingestion, "_save_source_markdown", save_markdown_mock)
    monkeypatch.setattr(ingestion, "_save_processed_json", save_processed_mock)
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", status_mock)
    monkeypatch.setattr(
        ingestion,
        "_require_owned_document",
        AsyncMock(
            side_effect=DocumentSourceIngestionError(
                "Document row not found for provider ingestion"
            )
        ),
    )

    with pytest.raises(DocumentSourceIngestionError, match="Document row not found"):
        await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-1",
                user_id="user-1",
                document_owner_user_id=42,
                markdown="# Results\n\nText.\n",
                source_provenance=_source_provenance(),
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )

    save_markdown_mock.assert_not_awaited()
    save_processed_mock.assert_not_awaited()
    assert status_mock.await_args_list[-1].kwargs == {
        "user_id": "user-1",
        "owner_user_id": 42,
        "status": "failed",
        "error_message": "Document row not found for provider ingestion",
    }


def test_strip_markdown_image_assets_preserves_alt_text() -> None:
    markdown = "# Results\n\nText before ![Figure 1 phenotype](fig1.png) after.\n"

    assert ingestion._strip_markdown_image_assets(markdown) == (
        "# Results\n\nText before Figure 1 phenotype after.\n"
    )


@pytest.mark.asyncio
async def test_shared_indexing_offsets_chunks_into_the_reserved_range(monkeypatch):
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    steps = _patch_file_steps(monkeypatch, range_start=7, offset=True)
    monkeypatch.setattr(
        "src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
        AsyncMock(side_effect=lambda elements: (elements, None)),
    )
    monkeypatch.setattr(
        "src.lib.pipeline.figure_locator_resolution.resolve_figure_locators",
        AsyncMock(side_effect=lambda chunks, **_kwargs: chunks),
    )
    store = AsyncMock()
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", store)
    strategy = ChunkingStrategy.get_research_strategy()
    elements = [
        {"text": "Made-up results heading", "type": "Title", "metadata": {"section_title": "Results"}},
        {"text": ("Made-up result sentence. " * 120).strip(), "type": "NarrativeText", "metadata": {}},
        {"text": "Page 1 of 3", "type": "NarrativeText", "metadata": {"doc_item_label": "page_footer"}},
    ]
    expected = await chunk_parsed_document(
        [element for element in elements if element["metadata"].get("doc_item_label") != "page_footer"],
        strategy, "doc-1",
    )
    assert len(expected) >= 2

    count = await ingestion.index_owned_document_elements(
        elements, document_id="doc-1", file_id=FILE_ID, user_id="owner-1", owner_user_id=42,
        weaviate_client=object(), strategy=strategy, sectioning=ingestion.model_sections("doc-1"),
    )

    stored = store.await_args.args[0]
    assert count == len(expected)
    steps.reserve.assert_called_once_with("doc-1", FILE_ID, len(expected))
    assert [chunk.chunk_index for chunk in stored] == list(range(7, 7 + len(expected)))
    assert [chunk.content for chunk in stored] == [chunk.content for chunk in expected]
    assert stored[0].id == "doc-1_chunk_0007"
    assert store.await_args.kwargs["chunk_range"] == (7, 6 + len(expected))
    # Page footers are not cut into pieces, so they do not count toward the text size.
    steps.ready.assert_called_once_with(
        FILE_ID, text_bytes=len(elements[0]["text"].encode()) + len(elements[1]["text"].encode()),
    )


@pytest.mark.asyncio
async def test_finalize_new_paper_writes_summed_ready_pieces_then_completes(monkeypatch):
    from contextlib import contextmanager

    order = []

    @contextmanager
    def fake_session():
        yield object()

    monkeypatch.setattr("src.models.sql.database.SessionLocal", fake_session)
    monkeypatch.setattr("src.lib.document_files.service.ready_piece_total", lambda _session, _doc: 12)

    async def metadata(document_id, stats, client, user_id):
        order.append(("metadata", document_id, stats["stored_chunks"], stats["failed_chunks"], user_id))

    async def paper_status(document_id, **kwargs):
        order.append(("status", document_id, kwargs["status"], kwargs["owner_user_id"]))

    monkeypatch.setattr("src.lib.pipeline.store.update_document_metadata", metadata)
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", paper_status)

    await ingestion.finalize_new_paper("doc-1", user_id="owner-1", owner_user_id=42, weaviate_client=object())

    assert order == [
        ("metadata", "doc-1", 12, 0, "owner-1"),
        ("status", "doc-1", "completed", 42),
    ]


@pytest.mark.asyncio
async def test_import_and_frozen_preparation_share_one_responsive_cleanup_worker(
    monkeypatch, tmp_path, record_testsuite_property,
):
    import asyncio
    import threading
    from contextlib import nullcontext

    from src.lib.benchmarks import document_preparation as preparation
    from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
    from src.lib.observability.cost_context import cost_scope
    from tests.event_loop_responsiveness_support import (
        MAX_LOOP_STALL_SECONDS,
        busy_cpu,
        run_and_measure_longest_loop_stall,
    )

    markdown = "# Results\n\nText.\n"
    elements = [{"type": "NarrativeText", "text": "Text.", "metadata": {}}]

    import_started = asyncio.Event()
    loop = asyncio.get_running_loop()
    threads = {}

    def slow_clean_up(text, figure_metadata, *, provider):
        threads["import"] = threading.get_ident()
        loop.call_soon_threadsafe(import_started.set)
        assert text == markdown
        busy_cpu()
        return elements, []

    monkeypatch.setattr(ingestion, "provider_markdown_to_pipeline_elements", slow_clean_up)
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", AsyncMock())
    _patch_file_steps(monkeypatch)
    monkeypatch.setattr(ingestion, "_save_source_markdown", AsyncMock(return_value="source.md"))
    monkeypatch.setattr(ingestion, "_save_processed_json", AsyncMock(return_value="processed.json"))
    monkeypatch.setattr(ingestion, "_persist_ingestion_metadata", AsyncMock())
    index = AsyncMock(return_value=1)
    monkeypatch.setattr(ingestion, "index_owned_document_elements", index)
    monkeypatch.setattr(ingestion, "finalize_new_paper", AsyncMock())

    content = markdown.encode()
    decode = preparation.decode_frozen_document

    def slow_decode(*args, **kwargs):
        threads["benchmark"] = threading.get_ident()
        busy_cpu()
        return decode(*args, **kwargs)

    def owner_session():
        threads["owner_sql"] = threading.get_ident()
        session = Mock()
        session.get.side_effect = [SimpleNamespace(is_active=True, auth_sub="user-1"), None]
        return nullcontext(session)

    monkeypatch.setattr(preparation, "decode_frozen_document", slow_decode)
    monkeypatch.setattr(preparation, "SessionLocal", owner_session)
    monkeypatch.setattr(preparation, "get_pdf_storage_path", lambda: str(tmp_path))
    monkeypatch.setattr(preparation, "_insert_document", Mock(return_value=uuid.uuid4()))
    monkeypatch.setattr(preparation, "create_document", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(preparation, "_sync_sql_document_status", AsyncMock())
    monkeypatch.setattr(preparation, "index_owned_document_elements", AsyncMock(return_value=1))
    monkeypatch.setattr(preparation, "finalize_new_paper", AsyncMock())

    async def prepare_during_import():
        await asyncio.wait_for(import_started.wait(), timeout=5)
        return await preparation.prepare_frozen_document(
            document_id=uuid.uuid4(), content=content, content_type="text/markdown",
            snapshot_digest=f"sha256:{hashlib.sha256(content).hexdigest()}",
            curator=BenchmarkCuratorContext(
                subject="user-1", auth_provider="oidc", db_user_id=42, active_groups=(),
            ),
            weaviate_client=object(), stage_checkpoint=AsyncMock(),
        )

    request = ProviderMarkdownIngestionRequest(
        document_id="doc-1", user_id="user-1", document_owner_user_id=42,
        markdown=markdown, source_provenance=_source_provenance(markdown=markdown),
    )
    # Supply the import's cost context so timing excludes its unrelated SQL lookup.
    with cost_scope({"run_id": "test-run", "activity": "background"}):
        work = asyncio.gather(
            ingest_provider_markdown_document(
                request, weaviate_client=object(), provider=_FakeMarkdownProvider()
            ),
            prepare_during_import(),
        )
        (result, receipt), longest_stall = await run_and_measure_longest_loop_stall(work)

    assert threads["benchmark"] == threads["import"] != threading.get_ident()
    assert threads["owner_sql"] not in (threads["benchmark"], threading.get_ident())
    assert receipt.chunk_count == 1
    record_testsuite_property("longest_loop_stall_seconds", longest_stall)
    assert longest_stall < MAX_LOOP_STALL_SECONDS
    assert result.element_count == 1
    assert index.await_args is not None
    assert index.await_args.args[0] == elements


def test_hierarchy_stored_for_a_new_paper_has_no_abstract_section_key(monkeypatch):
    """The structure model no longer names an abstract section, so none is stored."""
    from uuid import uuid4
    from src.lib.pipeline.hierarchy_resolution import HierarchyMetadata, SectionItem

    file_id = uuid4()
    document = SimpleNamespace(id=uuid4())
    file_row = SimpleNamespace(document_id=document.id, hierarchy_metadata=None)
    session = Mock()
    session.get.return_value = file_row
    monkeypatch.setattr("src.models.sql.database.SessionLocal", lambda: session)
    monkeypatch.setattr(ingestion, "_query_owned_document", lambda *args, **kwargs: document)
    metadata = HierarchyMetadata(
        sections=[SectionItem(header="Abstract", parent_section="Abstract", subsection=None,
                              is_top_level=True).model_dump()],
        top_level_sections=["Abstract"], created_at="2026-11-21T00:00:00+00:00",
        model_used="gpt-6.1-sol", llm_raw_response={"model": "gpt-6.1-sol", "sections_count": 1},
    )

    ingestion._store_hierarchy_metadata_sync(str(document.id), file_id, "user", 7, metadata)

    assert file_row.hierarchy_metadata["top_level_sections"] == ["Abstract"]
    assert "abstract_section_title" not in file_row.hierarchy_metadata
    assert "abstract_section_title" not in file_row.hierarchy_metadata["llm_raw_response"]
    session.commit.assert_called_once()


def _make_page_provenance_json(
    markdown: bytes,
    ranges: list[tuple[int, int, int, str]],
    *,
    page_count: int = 5,
) -> bytes:
    def _digest(value: bytes) -> str:
        return hashlib.sha256(value).hexdigest()

    range_items = []
    method_counts: dict[str, int] = {}
    method_bytes: dict[str, int] = {}
    source_counts: dict[str, int] = {}
    source_bytes: dict[str, int] = {}
    for start, end, page, method in ranges:
        size = end - start
        method_counts[method] = method_counts.get(method, 0) + 1
        method_bytes[method] = method_bytes.get(method, 0) + size
        source_counts["grobid"] = source_counts.get("grobid", 0) + 1
        source_bytes["grobid"] = source_bytes.get("grobid", 0) + size
        range_items.append(
            {
                "byte_start": start,
                "byte_end": end,
                "page_number": page,
                "candidate_pages": [page],
                "method": method,
                "source": "grobid",
                "operation": None,
                "evidence_digest": _digest(f"ev:{start}:{end}".encode()),
                "range_id": _digest(f"rg:{start}:{end}".encode()),
            }
        )
    payload: dict[str, object] = {
        "schema": "pdfx-merged-page-provenance",
        "contract_version": "merged-page-provenance-v1",
        "pdf_sha256": _digest(b"pdf-bytes"),
        "merged_markdown_sha256": _digest(markdown),
        "merged_markdown_size_bytes": len(markdown),
        "audit_sha256": _digest(b"audit-bytes"),
        "merge_contract_id": "pdfx-native-skeleton-primary-page-v1",
        "source_map_sha256": {"grobid": _digest(b"source-map")},
        "expected_page_count": page_count,
        "ranges": range_items,
        "summary": {
            "range_counts_by_method": dict(sorted(method_counts.items())),
            "byte_counts_by_method": dict(sorted(method_bytes.items())),
            "range_counts_by_source": dict(sorted(source_counts.items())),
            "byte_counts_by_source": dict(sorted(source_bytes.items())),
        },
        "llm_receipts": [],
    }
    canonical = json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    payload["record_sha256"] = _digest(canonical)
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


@pytest.mark.asyncio
async def test_provider_markdown_with_page_provenance_handles_images_and_figure_appendix() -> None:
    markdown = (
        "# Results\n\n"
        "See ![Figure 1 wing](fig1_url.png) in detail.\n\n"
        "## Discussion\n\n"
        "Second paragraph on page three.\n\n"
        "## Appendix Notes\n\n"
        "Unplaced model-selected note.\n"
    )
    encoded = markdown.encode("utf-8")
    img_line_start = encoded.index(b"See ![Figure 1")
    discussion_start = encoded.index(b"## Discussion")
    unplaced_start = encoded.index(b"## Appendix Notes")
    provenance_raw = _make_page_provenance_json(
        encoded,
        [
            (0, img_line_start, 1, "direct"),
            (img_line_start, discussion_start, 2, "native_start_page"),
            (discussion_start, unplaced_start, 3, "deterministic_owner"),
            (unplaced_start, len(encoded), 4, "llm_selected"),
        ],
    )
    figure_entry = normalize_provider_figure_metadata_sidecar(
        b'{"figure_label":"Figure 1","caption_text":"Wing disc phenotype.","page_index":4}',
        metadata_artifact_id="fig-meta-1",
    )

    elements, _warnings = ingestion.provider_markdown_to_pipeline_elements(
        markdown,
        (figure_entry,),
        provider=_FakeMarkdownProvider(),
        page_provenance=provenance_raw,
        expected_pdf_sha256=hashlib.sha256(b"pdf-bytes").hexdigest(),
        context_id="doc-prov-1",
    )

    by_prefix = {
        el["text"][:20]: el["metadata"]["page_number"]
        for el in elements
    }
    assert by_prefix["Results"] == 1
    assert by_prefix["See Figure 1 wing in"] == 2
    assert by_prefix["Discussion"] == 3
    assert by_prefix["Second paragraph on "] == 3
    assert by_prefix["Appendix Notes"] is None
    assert by_prefix["Unplaced model-selec"] is None
    figure_legend = next(
        el for el in elements if "Wing disc phenotype." in el["text"]
    )
    assert figure_legend["metadata"]["page_number"] == 5

    chunks = await chunk_parsed_document(
        elements, ChunkingStrategy.get_research_strategy(), "doc-prov-1"
    )
    results_chunk = next(
        chunk for chunk in chunks if "See Figure 1 wing" in chunk.content
    )
    assert results_chunk.page_number == 1
    discussion_chunk = next(
        chunk for chunk in chunks if "Second paragraph on page three." in chunk.content
    )
    assert discussion_chunk.page_number == 3
    unplaced_chunk = next(
        chunk for chunk in chunks if "Unplaced model-selected note." in chunk.content
    )
    assert unplaced_chunk.page_number is None
    figure_chunk = next(
        chunk for chunk in chunks if "Wing disc phenotype." in chunk.content
    )
    assert figure_chunk.page_number == 5


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_provenance", "expected_warning"),
    [
        (b"{not-valid-json", "page provenance JSON is invalid"),
        (
            _make_page_provenance_json(
                b"# Different markdown\n", [(0, len(b"# Different markdown\n"), 1, "direct")]
            ),
            "page provenance merged Markdown binding is invalid",
        ),
    ],
)
async def test_ingest_provider_markdown_falls_back_to_pageless_on_invalid_or_mismatched_provenance(
    monkeypatch,
    caplog,
    bad_provenance: bytes,
    expected_warning: str,
) -> None:
    markdown = "# Results\n\nSignal from cells.\n"
    monkeypatch.setattr(ingestion, "_save_source_markdown", AsyncMock(return_value="s.md"))
    monkeypatch.setattr(ingestion, "_save_processed_json", AsyncMock(return_value="p.json"))
    monkeypatch.setattr(ingestion, "_persist_ingestion_metadata", AsyncMock())
    monkeypatch.setattr(ingestion, "_store_hierarchy_metadata", AsyncMock())
    monkeypatch.setattr(ingestion, "_sync_sql_document_status", AsyncMock())
    monkeypatch.setattr(ingestion, "_require_owned_document", AsyncMock())
    _patch_file_steps(monkeypatch)
    monkeypatch.setattr(ingestion, "finalize_new_paper", AsyncMock())

    captured_elements: list[dict] = []

    async def fake_resolve(elements):
        captured_elements.extend(elements)
        return elements, None

    monkeypatch.setattr(
        "src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
        fake_resolve,
    )
    monkeypatch.setattr(
        "src.lib.pipeline.figure_locator_resolution.resolve_figure_locators",
        AsyncMock(side_effect=lambda chunks, **_kwargs: chunks),
    )
    stored_chunks = []

    async def fake_store(chunks, *_args, **_kwargs):
        stored_chunks.extend(chunks)

    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", fake_store)

    with caplog.at_level("WARNING", logger=ingestion.__name__):
        result = await ingest_provider_markdown_document(
            ProviderMarkdownIngestionRequest(
                document_id="doc-bad-prov",
                user_id="user-1",
                document_owner_user_id=42,
                markdown=markdown,
                source_provenance=_source_provenance(markdown=markdown),
                page_provenance_raw=bad_provenance,
            ),
            weaviate_client=object(),
            provider=_FakeMarkdownProvider(),
        )

    assert result.processing_result.success is True
    assert captured_elements
    assert all(el["metadata"]["page_number"] is None for el in captured_elements)
    assert stored_chunks
    assert all(chunk.page_number is None for chunk in stored_chunks)
    assert any(expected_warning in rec.getMessage() for rec in caplog.records)


def test_provider_page_provenance_rejects_mismatched_pdf_sha256(caplog) -> None:
    markdown = "# Results\n\nSignal from cells.\n"
    encoded = markdown.encode("utf-8")
    provenance_raw = _make_page_provenance_json(
        encoded,
        [(0, len(encoded), 2, "direct")],
    )
    expected_pdf_sha = hashlib.sha256(b"different-viewer-pdf-bytes").hexdigest()

    with caplog.at_level("WARNING", logger=ingestion.__name__):
        elements, _warnings = ingestion.provider_markdown_to_pipeline_elements(
            markdown,
            (),
            provider=_FakeMarkdownProvider(),
            page_provenance=provenance_raw,
            expected_pdf_sha256=expected_pdf_sha,
            context_id="doc-pdf-mismatch",
        )

    assert elements
    assert all(el["metadata"]["page_number"] is None for el in elements)
    assert any("PDF SHA-256 mismatch" in rec.getMessage() for rec in caplog.records)


def test_strip_image_assets_preserves_crlf_boundary_and_appendix_alignment() -> None:
    markdown = "# A\r![](empty.png)\n## B\r![](trailing.png)"
    encoded = markdown.encode("utf-8")
    b_start = encoded.index(b"## B")
    provenance_raw = _make_page_provenance_json(
        encoded,
        [
            (0, b_start, 1, "direct"),
            (b_start, len(encoded), 4, "direct"),
        ],
    )
    figure_entry = normalize_provider_figure_metadata_sidecar(
        b'{"figure_label":"Figure 1","caption_text":"Legend text.","page_index":2}',
        metadata_artifact_id="fig-crlf",
    )

    elements, _warnings = ingestion.provider_markdown_to_pipeline_elements(
        markdown,
        (figure_entry,),
        provider=_FakeMarkdownProvider(),
        page_provenance=provenance_raw,
        expected_pdf_sha256=hashlib.sha256(b"pdf-bytes").hexdigest(),
        context_id="doc-crlf",
    )

    pages_by_text = {el["text"]: el["metadata"]["page_number"] for el in elements}
    assert pages_by_text["A"] == 1
    assert pages_by_text["B"] == 4
    legend = next(el for el in elements if "Legend text." in el["text"])
    assert legend["metadata"]["page_number"] == 3


def test_provider_page_provenance_fails_closed_when_expected_pdf_sha256_missing(
    caplog,
) -> None:
    markdown = "# Results\n\nSignal from cells.\n"
    encoded = markdown.encode("utf-8")
    provenance_raw = _make_page_provenance_json(
        encoded,
        [(0, len(encoded), 2, "direct")],
    )

    with caplog.at_level("WARNING", logger=ingestion.__name__):
        elements, _warnings = ingestion.provider_markdown_to_pipeline_elements(
            markdown,
            (),
            provider=_FakeMarkdownProvider(),
            page_provenance=provenance_raw,
            expected_pdf_sha256=None,
            context_id="doc-missing-pdf-sha",
        )

    assert elements
    assert all(el["metadata"]["page_number"] is None for el in elements)
    assert any("missing expected PDF SHA-256" in rec.getMessage() for rec in caplog.records)


def test_markdown_to_pipeline_elements_rejects_mismatched_line_offset_length() -> None:
    markdown = "# Heading\n\nBody.\n"
    encoded = markdown.encode("utf-8")
    provenance = ingestion.resolve_provider_page_provenance(
        _make_page_provenance_json(encoded, [(0, len(encoded), 1, "direct")]),
        markdown=markdown,
        expected_pdf_sha256=hashlib.sha256(b"pdf-bytes").hexdigest(),
    )

    with pytest.raises(ValueError, match="line_content_byte_offsets length"):
        markdown_to_pipeline_elements(
            markdown,
            page_provenance=provenance,
            line_content_byte_offsets=[0],
        )
