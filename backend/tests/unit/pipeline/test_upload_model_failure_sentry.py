"""Exercise the upload classifier with the installed SDK integrations and no network."""

import asyncio
import json
import logging
import os
import subprocess
import sys
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest


def test_sdk_exception_ownership_ends_for_inherited_contexts():
    from sentry_sdk.utils import event_from_exception
    from src.lib.observability.sentry import application_owned_terminal_failure_capture, before_send

    error = RuntimeError("independent failure")
    sdk = event_from_exception(error, mechanism={"type": "openai_agents", "handled": False})
    explicit = event_from_exception(error, mechanism={"type": "generic", "handled": True})
    with application_owned_terminal_failure_capture(sdk_exceptions=True):
        inherited = copy_context()
        assert before_send(*sdk) is None
        assert before_send(*explicit) is not None
    assert inherited.run(before_send, *sdk) is not None
    with application_owned_terminal_failure_capture():
        assert before_send(*sdk) is not None


@pytest.mark.parametrize("upload_case", ["pdf", "pdf_rejected", "markdown"])
def test_upload_model_failure_sentry(upload_case):
    # Sentry patches the SDK runner process-wide, including future SDK clients.
    subprocess.run(
        [sys.executable, __file__, upload_case],
        env={
            **os.environ,
            "OPENAI_AGENTS_DONT_LOG_MODEL_DATA": "1",
            "OPENAI_AGENTS_DISABLE_TRACING": "1",
        },
        check=True, timeout=180,
    )


async def _run_markdown_upload(patch, document_id, job_id, private_text):
    from src.lib.document_sources import ingestion
    from src.lib.pdf_jobs import upload_execution_service as worker

    request = worker.ProviderMarkdownExecutionRequest(
        document_id=document_id, job_id=job_id, user_id="user", owner_user_id=1,
        filename="paper.pdf", converted_artifact_id="markdown-artifact", curator_token="fixture",
        bearer_kind=worker.ProviderBearerKind.CURATOR,
        source_provenance={"provider": "fixture", "access_scope": "global"},
        file_path=Path("unused.pdf"),
    )
    provider = SimpleNamespace(
        download_artifact=AsyncMock(return_value=private_text.encode()), aclose=AsyncMock(),
    )
    service = worker.UploadExecutionService(
        pipeline_tracker=AsyncMock(), document_source_provider_factory=lambda: provider,
    )
    patch.setattr(worker.pdf_job_service, "get_job_by_id", MagicMock(return_value=None))
    patch.setattr(worker.pdf_job_service, "is_cancel_requested", MagicMock(return_value=False))
    patch.setattr(worker.pdf_job_service, "update_progress", MagicMock())
    patch.setattr(worker, "get_connection", MagicMock())
    patch.setattr(worker, "_sync_failed_index_status", AsyncMock())
    patch.setattr(service, "_sync_provider_markdown_sql_failure", AsyncMock())
    failure_message = "Provider Markdown ingestion failed"
    mark_failed = MagicMock(return_value=SimpleNamespace(status="failed", message=failure_message))
    patch.setattr(worker.pdf_job_service, "mark_failed", mark_failed)

    patch.setattr(ingestion, "run_text_cleanup", AsyncMock(return_value=([], [])))
    patch.setattr(ingestion, "main_file_id", lambda _: "file")
    for name in ("mark_file_pending", "mark_file_failed"):
        patch.setattr(ingestion, name, MagicMock())
    for name in ("_require_owned_document", "_sync_sql_document_status", "_save_source_markdown",
                 "_save_processed_json", "_persist_ingestion_metadata"):
        patch.setattr(ingestion, name, AsyncMock())

    await service.execute_provider_markdown(request)
    receipt = mark_failed.call_args.kwargs["metadata"]["pdf_processing_receipt"]
    mark_failed.assert_called_once_with(
        job_id=job_id, message=failure_message, stage="failed",
        metadata={"pdf_processing_receipt": receipt},
    )
    assert receipt["stages"]["total"]["status"] == "not_started"  # Set by the terminal job write.
    assert receipt["stages"]["figure_locator"]["status"] == "failed"
    assert receipt["stages"]["figure_locator"]["batch_count"] == 1
    assert receipt["stages"]["embedding_storage"]["status"] == "not_started"


async def _exercise_upload(upload_case, patch):
    import sentry_sdk
    from agents.models.openai_responses import OpenAIResponsesWSModel, ResponsesWebSocketError
    from openai import AsyncOpenAI
    from sentry_sdk.integrations.dedupe import DedupeIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration
    from sentry_sdk.integrations.openai_agents import OpenAIAgentsIntegration
    from sentry_sdk.transport import Transport

    from src.lib.config.models_loader import load_models
    from src.lib.document_sources.ingestion import PreparedFile, store_file_pieces
    from src.lib.observability.sentry import before_send, hash_sentry_identifier
    from src.lib.pipeline.orchestrator import DocumentPipelineOrchestrator

    document_id = "private-upload-document"
    job_id = "private-upload-job"
    private_text = "private-figure-caption"
    token = "synthetic-private-provider-token"
    overload = {
        "type": "error",
        "error": {
            "type": "service_unavailable_error",
            "code": "server_is_overloaded",
            "message": f"Provider overloaded. Authorization: Bearer {token}",
            "headers": {"x-retry-metadata": "NO_MORE_RETRY"},
        },
    }
    catalog = Path(__file__).resolve().parents[4] / "packages/core/config/models.yaml"
    load_models(models_path=catalog, force_reload=True)
    patch.setenv("FIGURE_LOCATOR_LLM_MODEL", "gpt-6.2-sol")
    patch.setenv("FIGURE_LOCATOR_LLM_REASONING", "low")
    patch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "false")
    patch.setenv("OPENAI_MODEL_MAX_RETRIES", "1" if upload_case == "markdown" else "0")
    patch.setenv("OPENAI_MODEL_RETRY_INITIAL_DELAY", "0")
    events = []
    report_attempts = []

    def filter_event(event, hint):
        if event.get("tags", {}).get("operation") == "process_pdf_document_failed":
            report_attempts.append(event["event_id"])
            if upload_case == "pdf_rejected":
                return None
        return before_send(event, hint)

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    sentry_sdk.init(
        dsn="http://public@example.invalid/1", transport=MemoryTransport,
        integrations=[LoggingIntegration(event_level=logging.WARNING), DedupeIntegration(),
                      OpenAIAgentsIntegration()],
        default_integrations=False, before_send=filter_event, include_local_variables=False,
        traces_sample_rate=0,
    )
    records = []
    handler = logging.Handler()
    handler.emit = records.append
    logging.getLogger("openai.agents").addHandler(handler)
    logging.getLogger("src.lib.openai_agents.config").addHandler(handler)

    # Synchronize at the provider boundary so the standalone request fails while
    # this upload owns the classifier. Both use the SDK's actual log and re-raise.
    both_running = asyncio.Barrier(2)

    async def fail_response(*args, **kwargs):
        await both_running.wait()
        raise ResponsesWebSocketError(overload)

    patch.setattr(OpenAIResponsesWSModel, "_fetch_response", fail_response)
    async with AsyncOpenAI(api_key="fixture") as client:
        def model_for_agent(name):
            return OpenAIResponsesWSModel(model=name, openai_client=client)

        patch.setattr("src.lib.openai_agents.config.get_model_for_agent", model_for_agent)
        patch.setattr("src.lib.observability.cost_context.execution_context",
                      lambda **kwargs: {"run_id": "test-run", "activity": "background"})
        pipeline = DocumentPipelineOrchestrator(MagicMock())
        pipeline._update_file_paths = AsyncMock()
        pipeline._sync_sql_document_status = AsyncMock()
        pipeline._reconcile_failed_status = AsyncMock()

        def figure_chunk(doc_id):
            return SimpleNamespace(
                id="chunk", document_id=doc_id, chunk_index=0, content=f"Figure 1. {private_text}",
                parent_section=None, subsection=None, section_path=[], metadata=SimpleNamespace(section_path=[]),
            )

        patch.setattr("src.lib.document_files.service.main_file_id", lambda _: "file")
        patch.setattr("src.lib.document_files.service.reserve_file_chunk_range", lambda *args: 0)
        patch.setattr("src.lib.pipeline.pdfx_parser.parse_pdf_document", AsyncMock(return_value={
            "elements": [], "pdfx_json_path": "parsed.json", "processed_json_path": "processed.json",
        }))
        patch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
                      AsyncMock(return_value=([], None)))
        patch.setattr("src.lib.pipeline.chunk.chunk_parsed_document",
                      AsyncMock(return_value=[figure_chunk(document_id)]))

        async def upload():
            with (
                sentry_sdk.isolation_scope(),
                sentry_sdk.start_transaction(name="upload", sampled=False) as transaction,
            ):
                if upload_case == "markdown":
                    await _run_markdown_upload(patch, document_id, job_id, private_text)
                    return transaction.trace_id
                result = await pipeline.process_pdf_document(
                    Path("unused.pdf"), document_id, "user", validate_first=False,
                )
                assert not result.success
                assert result.error == str(ResponsesWebSocketError(overload)), result.error
                return transaction.trace_id

        async def standalone():
            with (
                sentry_sdk.isolation_scope(),
                sentry_sdk.start_transaction(name="standalone", sampled=False) as transaction,
            ):
                standalone_doc = "standalone-document"
                chunk = figure_chunk(standalone_doc)
                prepared = PreparedFile(
                    elements=[], chunks=[chunk], text_bytes=len(chunk.content), hierarchy_metadata=None,
                )
                with pytest.raises(ResponsesWebSocketError, match="Provider overloaded"):
                    await store_file_pieces(
                        prepared, document_id=standalone_doc, file_id=UUID(int=1), user_id="user",
                        weaviate_client=MagicMock(), added_to_finished_paper=False,
                    )
                return transaction.trace_id

        upload_trace, standalone_trace = await asyncio.gather(upload(), standalone())

    sentry_sdk.flush()

    def events_for(trace_id):
        return [event for event in events if event["contexts"]["trace"]["trace_id"] == trace_id]

    standalone_events = events_for(standalone_trace)
    assert standalone_trace != upload_trace
    assert any(e.get("logger") == "src.lib.openai_agents.config" for e in standalone_events)
    assert any(e.get("logger") == "openai.agents" for e in standalone_events)
    assert any(
        value["mechanism"]["type"] == "openai_agents"
        for e in standalone_events for value in e.get("exception", {}).get("values", [])
    )
    upload_events = events_for(upload_trace)
    assert len(upload_events) == 1, [
        (e.get("logger"), e.get("tags", {}).get("operation"),
         [v["mechanism"]["type"] for v in e.get("exception", {}).get("values", [])])
        for e in upload_events
    ]
    sdk_errors = [r for r in records if r.name == "openai.agents" and r.levelno == logging.ERROR]
    assert any(getattr(r, "sentry_skip_event", False) for r in sdk_errors)
    assert any(not getattr(r, "sentry_skip_event", False) for r in sdk_errors)

    refusals = [r for r in records if r.getMessage().startswith("Not resending Responses WebSocket")]
    assert len(refusals) == 2
    assert sum(getattr(r, "sentry_skip_event", False) for r in refusals) == 1

    event = upload_events[0]
    details = event["exception"]["values"]
    provider_error, = (detail for detail in details if detail["type"] == "ResponsesWebSocketError")
    assert "server_is_overloaded" in provider_error["value"]
    if upload_case == "markdown":
        tags = event["tags"]
        assert tags["task_name"] == "pdf_jobs.execute_provider_markdown"
        assert tags["failure_stage"] == "provider_markdown"
        assert tags["ai_curation.document.id_hash"] == hash_sentry_identifier(document_id)
        assert tags["job_id"] == hash_sentry_identifier(job_id)
        assert details[-1]["type"] == "DocumentSourceIngestionError"
    else:
        assert len(report_attempts) == 1
        if upload_case == "pdf_rejected":
            assert event["logger"] == "src.lib.pipeline.tracker"
        else:
            assert event["tags"]["runtime_component"] == "document_pipeline"
            assert event["tags"]["operation"] == "process_pdf_document_failed"
            assert event["contexts"]["runtime_exception"]["document_id"] == hash_sentry_identifier(document_id)
    for sensitive in (document_id, job_id, private_text, token):
        assert sensitive not in json.dumps(events)


if __name__ == "__main__":
    with pytest.MonkeyPatch.context() as patch:
        asyncio.run(_exercise_upload(sys.argv[1], patch))
