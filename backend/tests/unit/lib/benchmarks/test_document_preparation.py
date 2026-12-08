import hashlib
import json
import logging
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest

from src.lib.benchmarks import document_preparation as preparation
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.models.sql.user import User


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["digest", "owner", "disabled", "content"])
async def test_invalid_input_never_writes_artifacts_or_starts_model_storage_work(monkeypatch, invalid):
    content = b'{"user_id":"content-cannot-authorize"}' if invalid == "content" else b"Frozen text"
    context = BenchmarkCuratorContext(
        subject="synthetic-curator", auth_provider="oidc", db_user_id=42, active_groups=(),
    )
    factory = MagicMock()
    factory.return_value.__enter__.return_value.get.return_value = User(
        id=42, auth_sub="different" if invalid == "owner" else context.subject,
        is_active=invalid != "disabled",
    )
    monkeypatch.setattr(preparation, "SessionLocal", factory)
    artifacts = MagicMock()
    create = AsyncMock()
    index = AsyncMock()
    monkeypatch.setattr(preparation, "_write_artifacts", artifacts)
    monkeypatch.setattr(preparation, "create_document", create)
    monkeypatch.setattr(preparation, "index_owned_document_elements", index)
    with pytest.raises((PermissionError, ValueError)):
        await preparation.prepare_frozen_document(
            document_id=uuid4(), content=content,
            content_type="application/json" if invalid == "content" else "text/plain",
            snapshot_digest="bad" if invalid == "digest" else f"sha256:{hashlib.sha256(content).hexdigest()}",
            curator=context, weaviate_client=object(),
            stage_checkpoint=AsyncMock(),
        )
    artifacts.assert_not_called()
    create.assert_not_called()
    index.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["context", "document_owner", "checkpoint"])
async def test_blocked_sql_can_be_cancelled_without_crossing_session_threads(monkeypatch, operation):
    import asyncio
    import threading
    from types import SimpleNamespace

    from src.lib.benchmarks import preparation_service
    from src.lib.benchmarks.preparation_repository import PreparationStageCheckpoint

    loop_thread = threading.get_ident()
    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    context = BenchmarkCuratorContext(
        subject="synthetic-curator", auth_provider="oidc", db_user_id=42, active_groups=(),
    )

    class BlockedSession:
        def __init__(self):
            self.thread = threading.get_ident()
            assert self.thread != loop_thread

        def __enter__(self):
            assert threading.get_ident() == self.thread
            return self

        def get(self, *args):
            assert threading.get_ident() == self.thread
            entered.set()
            assert release.wait(5), "test failed to release SQL"
            return SimpleNamespace(
                curator_context=context.model_dump(mode="json"), owner_subject="owner",
                is_active=True, auth_sub=context.subject,
            )

        def scalar(self, *args):
            self.get()
            # A cancelled checkpoint must not proceed to another stage even if
            # the database operation eventually fails after its caller exits.
            raise RuntimeError("synthetic late SQL failure")

        def __exit__(self, *args):
            assert threading.get_ident() == self.thread
            closed.set()

    downstream = AsyncMock()
    if operation == "context":
        monkeypatch.setattr(preparation_service, "authorize_benchmark_curator", downstream)
        pending = preparation_service.prepare_job_document(
            job_id=uuid4(), snapshot_id=uuid4(), lease_owner=uuid4(),
            session_factory=BlockedSession,
        )
    elif operation == "document_owner":
        monkeypatch.setattr(preparation, "SessionLocal", BlockedSession)
        content = b"Frozen text"
        pending = preparation.prepare_frozen_document(
            document_id=uuid4(), content=content, content_type="text/plain",
            snapshot_digest=f"sha256:{hashlib.sha256(content).hexdigest()}",
            curator=context, weaviate_client=object(), stage_checkpoint=downstream,
        )
    else:
        checkpoint = PreparationStageCheckpoint(
            job_id=uuid4(), snapshot_id=uuid4(), document_id=uuid4(), lease_owner=uuid4(),
            session_factory=BlockedSession,
        )
        pending = checkpoint("artifacts")

    task = asyncio.create_task(pending)
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(task, timeout=0.02)
        assert not closed.is_set(), "timeout waited for SQL to finish"
        downstream.assert_not_awaited()
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        assert await asyncio.to_thread(closed.wait, 5)
    downstream.assert_not_awaited()


def test_a_receipt_saved_before_text_preparation_versions_still_loads():
    from uuid import uuid4

    from src.lib.benchmarks.document_preparation import PreparedBenchmarkDocument

    saved = {
        "document_id": str(uuid4()),
        "snapshot_digest": "sha256:" + "a" * 64,
        "source_path": "benchmark_documents/x/source",
        "processed_json_path": "benchmark_documents/x/elements.json",
        "processed_json_digest": "sha256:" + "b" * 64,
        "chunk_count": 3,
    }
    receipt = PreparedBenchmarkDocument.model_validate_json(json.dumps(saved))
    assert receipt.text_preparation_version is None
    recorded = PreparedBenchmarkDocument.model_validate_json(
        json.dumps({**saved, "text_preparation_version": "2"})
    )
    assert recorded.text_preparation_version == "2"


def _bundle_payload(text="small", **changes):
    from src.lib.pipeline.text_preparation import TEXT_PREPARATION_VERSION

    main = dict(file_id="opaque/main", file_name="paper", role="main", content="main",
                checksum="sha256:" + hashlib.sha256(b"main").hexdigest(),
                text_preparation_version=TEXT_PREPARATION_VERSION, content_type="text/markdown")
    supplement = {**main, "file_id": "../opaque#2", "file_name": "../table", "role": "supplement",
                  "content": text, "checksum": "sha256:" + hashlib.sha256(text.encode()).hexdigest(),
                  **changes}
    return {"files": [main, supplement]}


def _decode_bundle(payload):
    raw = json.dumps(payload).encode()
    return preparation._decode_inputs(raw, preparation.BUNDLE_MEDIA_TYPE,
                                      "sha256:" + hashlib.sha256(raw).hexdigest())


@pytest.fixture
def file_limits(monkeypatch):
    from src.lib.document_sources.file_assessment import FileCheckLimits

    monkeypatch.setattr(preparation, "current_file_check_limits", lambda: FileCheckLimits(
        max_bytes=100, few_characters_below=20, row_token_limit=12,
        count_tokens=len, token_encoding="test",
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_phases,reporter_fails", [
    pytest.param([], False, id="both-writes-succeed"),
    pytest.param(["mark_file_failed"], False, id="file-write-fails"),
    pytest.param(["sync_sql_document_status"], False, id="paper-write-fails"),
    pytest.param(["mark_file_failed", "sync_sql_document_status"], True, id="both-writes-and-reporter-fail"),
])
async def test_indexing_error_survives_reconciliation(
    monkeypatch, tmp_path, file_limits, caplog, failed_phases, reporter_fails,
):
    from src.lib.observability import runtime

    caplog.set_level(logging.INFO)
    document_id, file_id = uuid4(), uuid4()
    curator = BenchmarkCuratorContext(
        subject="synthetic-curator", auth_provider="oidc", db_user_id=42, active_groups=(),
    )
    content = json.dumps(_bundle_payload()).encode()
    indexing_error = RuntimeError("synthetic indexing failure")
    sql_text = "UPDATE private_table SET credential='synthetic-secret'"
    reporter_text = "synthetic reporter credential"
    mark_failed = MagicMock(
        side_effect=ValueError(sql_text) if "mark_file_failed" in failed_phases else None,
    )
    sync_status = AsyncMock(side_effect=[
        None, ValueError(sql_text) if "sync_sql_document_status" in failed_phases else None,
    ])
    report = MagicMock(side_effect=RuntimeError(reporter_text) if reporter_fails else None)
    monkeypatch.setattr(runtime, "report_runtime_exception", report)
    monkeypatch.setattr(preparation, "get_pdf_storage_path", lambda: str(tmp_path))
    monkeypatch.setattr(preparation, "_check_preparation_owner", MagicMock())
    monkeypatch.setattr(preparation, "_insert_document", MagicMock(return_value=file_id))
    monkeypatch.setattr(preparation, "create_document", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr(preparation, "index_owned_document_elements", AsyncMock(side_effect=indexing_error))
    monkeypatch.setattr(preparation, "mark_file_failed", mark_failed)
    monkeypatch.setattr(preparation, "_sync_sql_document_status", sync_status)

    with pytest.raises(RuntimeError) as caught:
        await preparation.prepare_frozen_document(
            document_id=document_id, content=content, content_type=preparation.BUNDLE_MEDIA_TYPE,
            snapshot_digest=f"sha256:{hashlib.sha256(content).hexdigest()}",
            curator=curator, weaviate_client=object(), stage_checkpoint=AsyncMock(),
        )

    assert caught.value is indexing_error
    mark_failed.assert_called_once_with(file_id, error_message="Frozen benchmark preparation failed")
    sync_status.assert_awaited_with(
        str(document_id), user_id=curator.subject, owner_user_id=curator.db_user_id,
        status="failed", error_message="Frozen benchmark preparation failed",
    )
    assert [call.kwargs["tags"]["phase"] for call in report.call_args_list] == failed_phases
    for call in report.call_args_list:
        (error,) = call.args
        assert error.__traceback__ is not None
        assert error.__context__ is error.__cause__ is None
        assert call.kwargs["include_request"] is False
    for sensitive in ("UPDATE private_table", "synthetic-secret", curator.subject, str(document_id)):
        assert sensitive not in repr(report.call_args_list)

    warnings = [
        record for record in caplog.records
        if record.name == preparation.__name__ and record.levelno >= logging.WARNING
    ]
    expected_phases = failed_phases if reporter_fails else []
    assert [record.getMessage() for record in warnings] == [
        f"Could not report benchmark preparation reconciliation failure for {phase}" for phase in expected_phases
    ]
    assert all(record.sentry_skip_event and record.exc_info is None for record in warnings)


@pytest.mark.parametrize("text,changes,reason", [
    ("x" * 101, {}, "too_large"),
    ("bad\x02text", {}, "invalid_text"),
    ("| a | b |\n| --- | --- |\n| one |", {}, "table_cells_mismatch"),
    ("| a |\n| --- |\n| too many characters |", {}, "table_row_too_wide"),
    ("| a |\n| --- |\n| --- |", {}, "table_stray_separator"),
    ("# one\n# two", {"single_title_required": True}, "title_count"),
    ("text", {"text_preparation_version": "unknown"}, "unsupported_text_preparation_version"),
])
def test_bundle_refusal_identifies_failed_file(file_limits, text, changes, reason):
    with pytest.raises(preparation.BenchmarkDocumentError) as failed:
        _decode_bundle(_bundle_payload(text, **changes))
    assert (failed.value.code, failed.value.file_index) == (reason, 1)


@pytest.mark.parametrize("content_type", ["text/markdown", "application/json"])
@pytest.mark.parametrize("headings,accepted", [
    ("## Methods", False),
    ("# Paper\n## Methods", True),
    ("# First\n# Second", False),
])
def test_bundle_title_check_agrees_with_converted_markdown(file_limits, content_type, headings, accepted):
    from src.lib.pipeline.pdfx_parser import markdown_to_pipeline_elements

    markdown = headings + "\n\nBody"
    text = json.dumps(markdown_to_pipeline_elements(markdown)) if content_type == "application/json" else markdown
    payload = _bundle_payload(text, content_type=content_type, single_title_required=True)
    if accepted:
        assert len(_decode_bundle(payload)) == 2
    else:
        with pytest.raises(preparation.BenchmarkDocumentError) as failed:
            _decode_bundle(payload)
        assert (failed.value.code, failed.value.file_index) == ("title_count", 1)


def test_unranked_json_title_requires_evidence_only_for_required_check(file_limits):
    text = json.dumps([{"type": "Title", "text": "Paper", "metadata": {"hierarchy_level": 1}}])
    assert len(_decode_bundle(_bundle_payload(text, content_type="application/json"))) == 2
    with pytest.raises(preparation.BenchmarkDocumentError) as failed:
        _decode_bundle(_bundle_payload(text, content_type="application/json", single_title_required=True))
    assert (failed.value.code, failed.value.file_index) == ("missing_heading_level", 1)


def test_json_body_cannot_supply_a_required_title(file_limits):
    text = json.dumps([{"type": "NarrativeText", "text": "# Literal text"}])
    with pytest.raises(preparation.BenchmarkDocumentError, match="title_count"):
        _decode_bundle(_bundle_payload(text, content_type="application/json", single_title_required=True))


def test_bundle_uses_shared_paper_caps_and_r3_stays_advisory(monkeypatch, file_limits):
    payload = _bundle_payload("é")
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "6")
    files = _decode_bundle(payload)
    assert len(files) == 2
    assert [item.metadata.file_id for item in files if item.metadata] == ["opaque/main", "../opaque#2"]
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "5")
    with pytest.raises(preparation.BenchmarkDocumentError, match="paper_text_limit"):
        _decode_bundle(payload)
    payload["files"].extend({**payload["files"][1], "file_id": str(i)} for i in range(19))
    with pytest.raises(preparation.BenchmarkDocumentError, match="paper_file_limit"):
        _decode_bundle(payload)


@pytest.mark.parametrize("changes,message", [
    ({"role": "main"}, "invalid_bundle_order"),
    ({"file_id": "opaque/main"}, "duplicate_file_id"),
    ({"checksum": "sha256:" + "0" * 64}, "checksum_mismatch"),
])
def test_bundle_rejects_invalid_members(changes, message):
    with pytest.raises(ValueError, match=message):
        _decode_bundle(_bundle_payload(**changes))


def test_bundle_requires_a_main_file():
    payload = _bundle_payload()
    payload["files"].pop(0)
    with pytest.raises(ValueError, match="invalid_bundle_order"):
        _decode_bundle(payload)


def test_default_two_million_byte_cap_counts_all_converted_elements(monkeypatch):
    from src.lib.document_sources.file_assessment import FileCheckLimits

    monkeypatch.delenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", raising=False)
    monkeypatch.setattr(preparation, "current_file_check_limits", lambda: FileCheckLimits(
        max_bytes=1_000_000, few_characters_below=200, row_token_limit=1000, count_tokens=len, token_encoding="test",
    ))
    payload = _bundle_payload()
    payload["files"].append({**payload["files"][1], "file_id": "third"})
    for file in payload["files"]:
        file["content_type"] = "application/json"
        file["content"] = json.dumps([{"text": "x" * 666_667}])
        file["checksum"] = "sha256:" + hashlib.sha256(file["content"].encode()).hexdigest()
    with pytest.raises(preparation.BenchmarkDocumentError) as refusal:
        _decode_bundle(payload)
    assert (refusal.value.code, refusal.value.file_index) == ("paper_text_limit", 2)
