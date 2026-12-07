"""Files read wiring (KANBAN-1976 / ALL-1460, P8b2): who names the producing invocation,
what reaches the trace, and that results saved before files were recorded are unchanged.

The lookup itself runs on PostgreSQL (tests/integration/persistence/test_extraction_result_files_read.py).
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.lib.curation_workspace import extraction_results as results
from src.lib.document_files.files_read import (
    FilesReadIntegrityError,
    _as_read,
    _decode_payload,
    _validated_payload,
)
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)

# As a result stores them: each file as it was when read, and whether it was removed by the save.
FILES = [
    {"file_id": "file-0", "file_name": "paper.pdf", "role": "main",
     "converted_artifact_id": None, "converted_artifact_sha256": None, "removed": False},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
     "converted_artifact_id": "artifact-1", "converted_artifact_sha256": "1" * 64, "removed": True},
]


def _record(**overrides):
    values = dict(
        extraction_result_id="result-1", document_id="doc-1", adapter_key="reference_adapter",
        agent_key="gene_extractor", source_kind=CurationExtractionSourceKind.CHAT,
        candidate_count=1, payload_json={"items": []},
        created_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
    )
    values.update(overrides)
    return CurationExtractionResultRecord(**values)


def test_a_result_saved_before_files_were_recorded_serializes_exactly_as_before():
    # Golden: the served JSON of a pre-release result (files_read NULL) has no new key.
    served = json.loads(_record().model_dump_json())

    assert served == {
        "extraction_result_id": "result-1", "execution_receipt": None, "document_id": "doc-1",
        "adapter_key": "reference_adapter", "agent_key": "gene_extractor", "source_kind": "chat",
        "origin_session_id": None, "trace_id": None, "flow_run_id": None, "user_id": None,
        "candidate_count": 1, "conversation_summary": None, "payload_json": {"items": []},
        "idempotency_key": None, "payload_hash": None, "created_at": "2026-11-01T00:00:00Z",
        "metadata": {},
    }


def test_a_recorded_result_serves_its_files_and_an_empty_list_means_none_read():
    assert _record(files_read=FILES).model_dump(mode="json")["files_read"] == FILES
    assert _record(files_read=[]).model_dump(mode="json")["files_read"] == []


def test_the_record_stores_the_producing_invocations_files_and_traces_them(monkeypatch):
    lookups, traced = [], []
    monkeypatch.setattr(results, "files_read_for_result",
                        lambda db, **kwargs: lookups.append(kwargs) or FILES)
    monkeypatch.setattr(results, "read_pending_keys_for_result", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(results, "pending_supplements_for_document", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(results, "write_extraction_trace_event", lambda **kwargs: traced.append(kwargs))
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()), adapter_key="reference_adapter", agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.FLOW, trace_id="trace-1", user_id="owner-1",
        payload_json={"items": []}, history_invocation_ids=["invocation-1", "writer-1"],
    )

    record = results._build_extraction_result_record(request, session=object())
    record.id = "result-1"
    results._trace_files_read(record)

    assert record.files_read == FILES
    assert lookups == [{"owner_id": "owner-1", "run_id": "trace-1", "document_id": request.document_id,
                        "invocation_ids": ["invocation-1", "writer-1"]}]
    assert traced == [{"event_type": "extraction.files_read", "trace_id": "trace-1",
                       "output_summary": {"extraction_result_id": "result-1", "files_read": FILES}}]


def test_a_result_without_an_identified_run_records_nothing_and_traces_nothing(monkeypatch):
    traced = []
    monkeypatch.setattr(results, "pending_supplements_for_document", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(results, "write_extraction_trace_event", lambda **kwargs: traced.append(kwargs))
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()), adapter_key="reference_adapter", agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.CHAT, payload_json={"items": []},
    )

    record = results._build_extraction_result_record(request, session=object())
    results._trace_files_read(record)

    assert record.files_read is None
    assert traced == []


def _agent(invocation_id):
    return SimpleNamespace(run_history=SimpleNamespace(scope=SimpleNamespace(invocation_id=invocation_id)))


def test_the_result_reads_are_the_agents_and_every_fanout_writers():
    from src.lib.openai_agents import streaming_tools

    planner = _agent("planner-1")
    fanout = SimpleNamespace(writer_invocation_ids=["writer-1", "writer-1-rerun", "writer-2"],
                             writer_invocations_unknown=False)

    assert streaming_tools._files_read_scope(planner) == {"history_invocation_ids": ["planner-1"]}
    assert streaming_tools._files_read_scope(planner, fanout) == {
        "history_invocation_ids": ["planner-1", "writer-1", "writer-1-rerun", "writer-2"]}
    # History off: every read row carries the run, so the whole run is complete.
    assert streaming_tools._files_read_scope(SimpleNamespace(run_history=None), fanout) == {}


def test_a_writer_whose_invocation_is_unknown_leaves_the_result_unrecorded():
    from src.lib.openai_agents import streaming_tools

    fanout = SimpleNamespace(writer_invocation_ids=["writer-1"], writer_invocations_unknown=True)

    assert streaming_tools._files_read_scope(_agent("planner-1"), fanout) == {"files_read_unrecorded": True}


def test_an_unrecorded_scope_saves_null_files_read(monkeypatch):
    monkeypatch.setattr(results, "files_read_for_result", lambda db, **kwargs: FILES)
    monkeypatch.setattr(results, "pending_supplements_for_document", lambda *_args, **_kwargs: [])
    request = CurationExtractionPersistenceRequest(
        document_id=str(uuid4()), adapter_key="reference_adapter", agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.CHAT, trace_id="trace-1", user_id="owner-1",
        payload_json={"items": []}, history_invocation_ids=["planner-1"], files_read_unrecorded=True,
    )

    assert results._build_extraction_result_record(request, session=object()).files_read is None


def test_the_specialists_extraction_event_names_its_invocations():
    from src.lib.openai_agents import streaming_tools

    event = streaming_tools._with_files_read_scope(
        {"internal": {"tool_output": "{}"}}, {"history_invocation_ids": ["planner-1", "writer-1"]},
    )

    assert event["internal"]["history_invocation_ids"] == ["planner-1", "writer-1"]


def test_a_flow_step_takes_the_invocations_from_its_extraction_event():
    from src.lib.flows import executor
    from src.lib.openai_agents.event_types import INTERNAL_EXTRACTION_RESULT_EVENT_TYPE

    event = {"type": INTERNAL_EXTRACTION_RESULT_EVENT_TYPE, "details": {"toolName": "ask_gene"},
             "internal": {"tool_output": "{}", "history_invocation_ids": ["planner-1", "writer-1"]}}
    cursor = {"live_events": [event], "live_index": 0}
    _output, audit = executor._internal_extraction_tool_output_with_audit_since(cursor, tool_name="ask_gene")

    assert executor._internal_extraction_files_read_scope_since(cursor, tool_name="ask_gene") == {
        "history_invocation_ids": ["planner-1", "writer-1"], "files_read_unrecorded": False}
    # The lookup audit is published in flow events; the invocation ids stay out of it.
    assert "history_invocation_ids" not in audit


def test_the_trace_metadata_carries_file_ids_and_names_only(monkeypatch):
    from src.lib.openai_agents import runner

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(runner, "SessionLocal", _Session)
    monkeypatch.setattr(runner, "files_read_for_result", lambda db, **kwargs: FILES)
    updates = []
    span = SimpleNamespace(update=lambda **kwargs: updates.append(kwargs))

    runner._record_trace_files_read(span, user_id="owner-1", trace_id="trace-1", document_id="doc-1")

    assert updates == [{"metadata": {"files_read": [
        {"file_id": "file-0", "file_name": "paper.pdf"},
        {"file_id": "file-1", "file_name": "Table S1.xlsx"},
    ]}}]


@pytest.mark.parametrize(
    ("stage", "error_factory", "expected_type"),
    [
        (
            "lookup",
            lambda: FilesReadIntegrityError(
                "corrupt payload secret_filename.xlsx raw_history_secret"
            ),
            "FilesReadIntegrityError",
        ),
        (
            "lookup",
            lambda: _chained_error(
                RuntimeError("SQL params secret_filename.xlsx Bearer secret-token-1234567890"),
                ValueError("inner_history_payload_secret"),
            ),
            "RuntimeError",
        ),
        (
            "span_update",
            lambda: _chained_error(
                RuntimeError("langfuse error secret_filename.xlsx Bearer secret-token-1234567890"),
                ValueError("inner_span_secret"),
            ),
            "RuntimeError",
        ),
    ],
)
def test_trace_files_read_reports_sanitized_lookup_and_span_update_failures(
    monkeypatch, caplog, stage, error_factory, expected_type,
):
    from src.lib.openai_agents import runner

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    reported = []
    span_updates = []

    def _lookup(db, **kwargs):
        if stage == "lookup":
            raise error_factory()
        return FILES

    def _update(**kwargs):
        span_updates.append(kwargs)
        if stage == "span_update":
            raise error_factory()

    monkeypatch.setattr(runner, "SessionLocal", _Session)
    monkeypatch.setattr(runner, "files_read_for_result", _lookup)
    monkeypatch.setattr(
        runner,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )
    span = SimpleNamespace(update=_update)
    caplog.set_level(logging.WARNING, logger=runner.logger.name)

    runner._record_trace_files_read(span, user_id="owner-1", trace_id="trace-1", document_id="doc-1")

    assert len(span_updates) == (0 if stage == "lookup" else 1)
    assert len(reported) == 1
    reported_exc, reported_kwargs = reported[0]
    assert isinstance(reported_exc, RuntimeError)
    assert str(reported_exc) == "Failed to record trace files read metadata"
    assert reported_exc.__traceback__ is not None
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert reported_kwargs == {
        "component": "openai_runner",
        "operation": "trace_files_read_failed",
        "level": "warning",
        "context": {"step": stage, "type": expected_type},
        "fingerprint": ["trace_files_read_failed", stage, expected_type],
        "include_request": False,
    }

    warnings = [record for record in caplog.records if record.name == runner.logger.name]
    assert len(warnings) == 1
    assert getattr(warnings[0], "sentry_skip_event", False) is True
    assert warnings[0].exc_info is None
    combined = f"{reported_exc} {reported_kwargs} {caplog.text}"
    for secret in (
        "secret_filename.xlsx",
        "raw_history_secret",
        "inner_history_payload_secret",
        "inner_span_secret",
        "secret-token-1234567890",
        "paper.pdf",
        "Table S1.xlsx",
    ):
        assert secret not in combined


def _chained_error(outer: Exception, cause: Exception) -> Exception:
    try:
        raise outer from cause
    except Exception as exc:
        return exc


@pytest.mark.parametrize("redaction_enabled", ["false", "true"])
def test_trace_files_read_failure_event_omits_request_and_retains_stage_and_exception_type(
    monkeypatch, redaction_enabled,
):
    from src.lib.observability import sentry
    from src.lib.openai_agents import runner

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", redaction_enabled)

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    captured_events = []

    class _Scope:
        def __init__(self):
            self.level = None
            self.fingerprint = None
            self.tags = {}
            self.contexts = {}
            self.processors = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def add_event_processor(self, processor):
            self.processors.append(processor)

        def set_level(self, level):
            self.level = level

        def set_tag(self, key, value):
            self.tags[key] = value

        def set_context(self, key, value):
            self.contexts[key] = value

    active_scope = {}

    class _FakeSentrySDK:
        @staticmethod
        def new_scope():
            scope = _Scope()
            active_scope["current"] = scope
            return scope

        @staticmethod
        def capture_exception(exc):
            scope = active_scope["current"]
            event = {
                "level": scope.level,
                "fingerprint": scope.fingerprint,
                "tags": dict(scope.tags),
                "contexts": dict(scope.contexts),
                "request": {"url": "https://example.org/api/chat/stream?doc=secret_filename.xlsx"},
                "exception": {"values": [{"type": type(exc).__name__, "value": str(exc)}]},
            }
            hint = {"exc_info": (type(exc), exc, exc.__traceback__)}
            for processor in scope.processors:
                event = processor(event, hint)
            event = sentry.before_send(event, hint)
            captured_events.append(event)
            return "event-123"

    def _failing_lookup(db, **kwargs):
        raise FilesReadIntegrityError(
            "secret_filename.xlsx raw_history_secret Bearer secret-token-1234567890"
        )

    monkeypatch.setitem(sys.modules, "sentry_sdk", _FakeSentrySDK)
    monkeypatch.setattr(runner, "SessionLocal", _Session)
    monkeypatch.setattr(runner, "files_read_for_result", _failing_lookup)
    span = SimpleNamespace(update=lambda **_kwargs: None)

    runner._record_trace_files_read(span, user_id="owner-1", trace_id="trace-1", document_id="doc-1")

    assert len(captured_events) == 1
    event = captured_events[0]
    assert "request" not in event
    assert event["level"] == "warning"
    assert event["tags"]["runtime_component"] == "openai_runner"
    assert event["tags"]["operation"] == "trace_files_read_failed"
    assert event["fingerprint"] == ["trace_files_read_failed", "lookup", "FilesReadIntegrityError"]
    assert event["contexts"]["runtime_exception"] == {
        "component": "openai_runner",
        "operation": "trace_files_read_failed",
        "step": "lookup",
        "type": "FilesReadIntegrityError",
    }
    serialized = json.dumps(event)
    for secret in ("secret_filename.xlsx", "raw_history_secret", "secret-token-1234567890"):
        assert secret not in serialized


@pytest.mark.parametrize("stage", ["lookup", "span_update"])
def test_trace_files_read_survives_reporting_failure(monkeypatch, caplog, stage):
    from src.lib.openai_agents import runner

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    def _lookup(db, **kwargs):
        if stage == "lookup":
            raise RuntimeError("secret_filename.xlsx raw_history_secret")
        return FILES

    def _update(**kwargs):
        if stage == "span_update":
            raise RuntimeError("secret_filename.xlsx span_secret")

    def _broken_report(*_args, **_kwargs):
        raise RuntimeError("reporter_secret_payload")

    monkeypatch.setattr(runner, "SessionLocal", _Session)
    monkeypatch.setattr(runner, "files_read_for_result", _lookup)
    monkeypatch.setattr(runner, "report_runtime_exception", _broken_report)
    span = SimpleNamespace(update=_update)
    caplog.set_level(logging.WARNING, logger=runner.logger.name)

    runner._record_trace_files_read(span, user_id="owner-1", trace_id="trace-1", document_id="doc-1")

    warnings = [record for record in caplog.records if record.name == runner.logger.name]
    assert len(warnings) == 2
    assert all(getattr(record, "sentry_skip_event", False) is True for record in warnings)
    assert all(record.exc_info is None for record in warnings)
    for secret in ("secret_filename.xlsx", "raw_history_secret", "span_secret", "reporter_secret_payload"):
        assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stage", "reporting_fails"),
    [
        ("lookup", False),
        ("span_update", False),
        ("lookup", True),
        ("span_update", True),
    ],
)
async def test_chat_run_completes_when_trace_files_read_or_reporting_fails(
    monkeypatch, stage, reporting_fails,
):
    from src.lib.openai_agents import extraction_trace_events, runner

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    captured = {"reported": [], "flushed": 0}

    class _RootSpan:
        trace_id = "trace-abc"
        id = "span-abc"

        def update(self, **kwargs):
            if "metadata" in kwargs and "files_read" in kwargs["metadata"] and stage == "span_update":
                raise RuntimeError("langfuse update failed secret_filename.xlsx")

        def set_trace_io(self, **_kwargs):
            pass

    class _NoopContext:
        def __init__(self, value=None):
            self._value = value

        def __enter__(self):
            return self._value

        def __exit__(self, *_args):
            return False

    class _Langfuse:
        def start_as_current_observation(self, **_kwargs):
            return _NoopContext(_RootSpan())

    def _lookup(db, **kwargs):
        if stage == "lookup":
            raise FilesReadIntegrityError("corrupt history secret_filename.xlsx")
        return FILES

    def _report(exc, **kwargs):
        captured["reported"].append((exc, kwargs))
        if reporting_fails:
            raise RuntimeError("sentry reporter failed")
        return True

    async def _fake_run_agent_with_tracing(**_kwargs):
        yield {
            "type": "RUN_FINISHED",
            "data": {
                "response": "grounded answer",
                "response_length": 15,
                "tool_calls": 1,
                "agents_used": ["Supervisor"],
            },
        }

    monkeypatch.setattr(runner, "SessionLocal", _Session)
    monkeypatch.setattr(runner, "files_read_for_result", _lookup)
    monkeypatch.setattr(runner, "report_runtime_exception", _report)
    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(runner, "propagate_attributes", lambda **_kwargs: _NoopContext())
    monkeypatch.setattr(runner, "flush_langfuse", lambda: captured.__setitem__("flushed", captured["flushed"] + 1))
    monkeypatch.setattr(runner, "flush_agent_configs", lambda *_args, **_kwargs: 0)
    monkeypatch.setattr(runner, "clear_pending_configs", lambda: None)
    monkeypatch.setattr(runner, "reset_consecutive_call_tracker", lambda: None)
    monkeypatch.setattr(runner, "clear_prompt_context", lambda: None)
    monkeypatch.setattr(runner, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(runner, "set_current_trace_id", lambda _trace_id: None)
    monkeypatch.setattr(runner, "_log_used_prompts_to_db", lambda **_kwargs: 0)
    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)
    monkeypatch.setattr(extraction_trace_events, "write_extraction_trace_event", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "write_extraction_trace_event", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "write_stream_event", lambda *_args, **_kwargs: None)

    events = []
    async for event in runner.run_agent_streamed(
        context_messages=[{"role": "user", "content": "check files"}],
        user_id="owner-1",
        document_id="doc-1",
        session_id="session-1",
        agent=SimpleNamespace(name="Supervisor", model="gpt-5", tools=[]),
        doc_context=SimpleNamespace(hierarchy={"sections": []}, section_count=lambda: 0),
    ):
        events.append(event)

    assert [event["type"] for event in events] == ["RUN_STARTED", "SUPERVISOR_START", "RUN_FINISHED"]
    assert events[0]["data"]["trace_id"] == "trace-abc"
    assert events[-1]["data"]["response"] == "grounded answer"
    assert captured["flushed"] == 1
    assert len(captured["reported"]) == 1
    assert captured["reported"][0][1]["context"] == {
        "step": stage,
        "type": "FilesReadIntegrityError" if stage == "lookup" else "RuntimeError",
    }


def test_as_read_accepts_full_and_pre_012_entries_and_rejects_partial_entries():
    full = {
        "file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
        "converted_artifact_id": "artifact-1", "converted_artifact_sha256": "1" * 64,
    }
    assert _as_read(full) == full
    assert _as_read({"file_id": "file-1", "file_name": "Table S1.xlsx"}) == {
        "file_id": "file-1", "file_name": "Table S1.xlsx", "role": None,
        "converted_artifact_id": None, "converted_artifact_sha256": None,
    }


@pytest.mark.parametrize("partial", [
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement"},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "converted_artifact_id": "artifact-1"},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "converted_artifact_sha256": "1" * 64},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement", "converted_artifact_id": "artifact-1"},
])
def test_as_read_raises_integrity_error_for_partial_read_time_values(partial):
    with pytest.raises(FilesReadIntegrityError, match="only some of its read-time values"):
        _as_read(partial)


@pytest.mark.parametrize("raw", [
    "{not valid json",
    "[]",
    '"a string"',
    "123",
    "null",
])
def test_decode_payload_raises_integrity_error_for_malformed_or_non_object_json(raw):
    with pytest.raises(FilesReadIntegrityError):
        _decode_payload(raw)


@pytest.mark.parametrize("payload", [
    {"files": []},
    {"document_id": None, "files": []},
    {"document_id": "", "files": []},
    {"document_id": "   ", "files": []},
    {"document_id": 123, "files": []},
    {"document_id": "doc-1"},
    {"document_id": "doc-1", "files": {}},
    {"document_id": "doc-1", "files": "paper.pdf"},
    {"document_id": "doc-1", "files": ["not-a-dict"]},
    {"document_id": "doc-1", "files": [None]},
])
def test_validated_payload_raises_integrity_error_for_malformed_container(payload):
    with pytest.raises(FilesReadIntegrityError):
        _validated_payload(payload)


@pytest.mark.parametrize("bad_entry", [
    "not-a-dict",
    None,
    {"file_name": "Table S1.xlsx"},
    {"file_id": "", "file_name": "Table S1.xlsx"},
    {"file_id": 123, "file_name": "Table S1.xlsx"},
    {"file_id": "file-1"},
    {"file_id": "file-1", "file_name": ""},
    {"file_id": "file-1", "file_name": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "invalid",
     "converted_artifact_id": None, "converted_artifact_sha256": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": None,
     "converted_artifact_id": None, "converted_artifact_sha256": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": True,
     "converted_artifact_id": None, "converted_artifact_sha256": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
     "converted_artifact_id": 123, "converted_artifact_sha256": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
     "converted_artifact_id": True, "converted_artifact_sha256": None},
    {"file_id": "file-1", "file_name": "Table S1.xlsx", "role": "supplement",
     "converted_artifact_id": None, "converted_artifact_sha256": {"sha": "bad"}},
])
def test_as_read_raises_integrity_error_for_corrupt_entry_fields(bad_entry):
    with pytest.raises(FilesReadIntegrityError):
        _as_read(bad_entry)


def test_files_read_for_result_rejects_malformed_container_before_filtering(monkeypatch):
    from src.lib.document_files import files_read as module

    monkeypatch.setattr(module, "_rows", lambda *args, **kwargs: [{"files": []}])
    with pytest.raises(FilesReadIntegrityError, match="document_id"):
        module.files_read_for_result(
            object(), owner_id="owner-1", run_id="run-1", document_id="doc-1", invocation_ids=None,
        )
