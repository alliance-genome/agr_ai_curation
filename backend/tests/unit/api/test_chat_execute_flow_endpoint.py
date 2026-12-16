"""Unit tests for /api/chat/execute-flow endpoint streaming behavior."""
from tests.sdk_tool_context_support import tool_context
from unittest.mock import AsyncMock

import asyncio
from datetime import datetime, timedelta, timezone
import importlib
import json
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY
from typing import cast
from uuid import uuid4

from fastapi.responses import StreamingResponse
import pytest

from src.lib import http_errors
from src.lib.openai_agents.provider_errors import PROVIDER_POLICY_CHAT_MESSAGE
from src.lib.openai_agents.curator_errors import failure_for_event
from src.lib.executable_runs import ExecutableRun
from src.lib.persistence_sanitization import sanitize_persisted_json_value
from tests.chat_api_test_support import patch_chat_impl_for

chat = importlib.import_module("src.api.chat_execute_flow")
chat_common = importlib.import_module("src.api.chat_common")

_CHAT_IMPLEMENTATION_MODULES = (chat_common, chat)
_patch_chat_impl = patch_chat_impl_for(_CHAT_IMPLEMENTATION_MODULES)
CONFIG_PATH = Path(__file__).resolve().parents[4] / "config"


@pytest.mark.parametrize("wrapped", [False, True])
def test_flow_failure_tags_preserve_typed_specialist_metadata(wrapped):
    from src.lib.openai_agents.streaming_tools import SpecialistOutputError
    from src.lib.observability.sentry import _redact_event
    error = SpecialistOutputError("Private curator display name", "Envelope", "PRIVATE PAPER")
    error.tool_name = "ask_gene_extraction_specialist"
    outer = RuntimeError("PRIVATE WRAPPER") if wrapped else error
    if wrapped:
        outer.__cause__ = error
    tags = chat._flow_failure_tags(flow_id="private-flow", failure_type=type(outer).__name__, phase="event_generator", exc=outer)
    event = _redact_event({"tags": tags})
    assert event["tags"]["tool_name"] == "ask_gene_extraction_specialist"
    assert event["tags"]["failure_category"] == "specialist_output_invalid"
    assert "private-flow" not in str(event)
    assert "PRIVATE" not in str(event)
    assert "curator" not in str(event)


def test_flow_failure_tags_terminate_on_cyclic_unknown_cause():
    error = RuntimeError("unknown")
    error.__cause__ = error
    tags = chat._flow_failure_tags(flow_id="f", failure_type="RuntimeError", phase="event_generator", exc=error)
    assert tags["tool_name"] is None
    assert "failure_category" not in tags


_PROVIDER_REFUSAL_SENTINEL = "PROVIDER-REFUSAL-SENTINEL-4c1e"
_BIO_POLICY_FLOW_MESSAGE = PROVIDER_POLICY_CHAT_MESSAGE


def _sdk_wrapped_provider_error(error_type, code):
    """Build the Agents SDK tool-failure chain seen in Sentry PROD-1J."""
    from agents import UserError
    from agents.models.openai_responses import ResponsesWebSocketError

    try:
        try:
            raise ResponsesWebSocketError({
                "type": "error", "sequence_number": 4,
                "error": {"type": error_type, "code": code,
                          "message": _PROVIDER_REFUSAL_SENTINEL, "param": None},
            })
        except ResponsesWebSocketError as provider_error:
            raise UserError(
                f"Error running tool ask_mouse_allele_specialist: {provider_error}"
            ) from provider_error
    except UserError as wrapped:
        return wrapped


@pytest.mark.parametrize(
    ("error_type", "code", "expected_message", "expected_category"),
    [
        ("invalid_request_error", "bio_policy", _BIO_POLICY_FLOW_MESSAGE, "provider_content_policy"),
        (
            "server_error", None,
            failure_for_event({"failure_category": "provider_unavailable"}).message,
            None,
        ),
        ("invalid_request_error", "context_length_exceeded",
         failure_for_event({"failure_category": "context_limit"}).message, None),
    ],
)
def test_flow_provider_policy_refusal_message_and_tag(
    error_type, code, expected_message, expected_category,
):
    """ALL-1245: bio_policy refusals get curator wording and a stable Sentry tag."""
    from src.lib.observability.runtime import _safe_tags

    error = _sdk_wrapped_provider_error(error_type, code)
    message, provider = chat._flow_execution_error_message(error)
    assert (message, provider) == (expected_message, "openai")
    tags = chat._flow_failure_tags(
        flow_id="f", failure_type=type(error).__name__, phase="event_generator",
        provider=provider, exc=error,
    )
    assert tags.get("failure_category") == expected_category
    assert tags["provider"] == "openai"
    safe_tags = _safe_tags(tags)
    assert safe_tags.get("failure_category") == expected_category
    assert _PROVIDER_REFUSAL_SENTINEL not in json.dumps([message, tags, safe_tags])


@pytest.fixture(autouse=True)
def _reset_stream_state():
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()
    yield
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()


def test_append_deduped_file_output_replaces_existing_file_id():
    file_outputs = [
        {
            "file_id": "file-1",
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 10,
        }
    ]

    surfaced = chat._append_deduped_file_output(
        file_outputs,
        {
            "file_id": "file-1",
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 20,
        },
    )

    assert surfaced is False
    assert file_outputs == [
        {
            "file_id": "file-1",
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 20,
        }
    ]


def test_append_deduped_file_output_keeps_distinct_descriptor_or_format():
    file_outputs = [
        {
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 10,
        }
    ]

    surfaced = chat._append_deduped_file_output(
        file_outputs,
        {
            "filename": "trace_genes.tsv",
            "format": "tsv",
            "size_bytes": 20,
        },
    )

    assert surfaced is True
    assert [item["filename"] for item in file_outputs] == [
        "trace_genes.csv",
        "trace_genes.tsv",
    ]


def test_append_deduped_file_output_replaces_existing_filename_format_without_id():
    file_outputs = [
        {
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 10,
        }
    ]

    surfaced = chat._append_deduped_file_output(
        file_outputs,
        {
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 30,
        },
    )

    assert surfaced is False
    assert file_outputs == [
        {
            "filename": "trace_genes.csv",
            "format": "csv",
            "size_bytes": 30,
        }
    ]


class _DummyFlowQuery:
    def __init__(self, flow):
        self._flow = flow

    def filter(self, *_args, **_kwargs):
        return self

    def first(self):
        return self._flow


class _DummyEmptyResult:
    def all(self):
        return []

    def scalars(self):
        return self


class _DummyDB:
    def __init__(self, flow):
        self._flow = flow
        self.commit_calls = 0
        self.rollback_calls = 0

    def query(self, _model):
        return _DummyFlowQuery(self._flow)

    def execute(self, *_args, **_kwargs):
        return _DummyEmptyResult()

    def scalar(self, *_args, **_kwargs):
        return None

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1


class _DummyCompletionDB:
    def __init__(self):
        self.commit_calls = 0
        self.rollback_calls = 0
        self.closed = False

    def commit(self):
        self.commit_calls += 1

    def rollback(self):
        self.rollback_calls += 1

    def close(self):
        self.closed = True


class _FakeChatHistoryRepository:
    def __init__(self) -> None:
        self.sessions: dict[tuple[str, str], chat.ChatSessionRecord] = {}
        self.messages: dict[tuple[str, str], list[chat.ChatMessageRecord]] = {}
        self._counter = 0

    def get_or_create_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        title: str | None = None,
        generated_title: str | None = None,
        active_document_id=None,
        created_at: datetime | None = None,
    ) -> chat.ChatSessionRecord:
        key = (user_auth_sub, session_id)
        existing = self.sessions.get(key)
        if existing is not None and existing.chat_kind == chat_kind:
            return existing
        created = created_at or datetime(2026, 4, 20, 9, 0, tzinfo=timezone.utc)
        record = chat.ChatSessionRecord(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
            title=title,
            generated_title=generated_title,
            active_document_id=active_document_id,
            created_at=created,
            updated_at=created,
            last_message_at=None,
            deleted_at=None,
        )
        self.sessions[key] = record
        return record

    def get_session(self, *, session_id: str, user_auth_sub: str):
        return self.sessions.get((user_auth_sub, session_id))

    def append_message(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        role: str,
        content: str,
        message_type: str = "text",
        turn_id: str | None = None,
        payload_json=None,
        trace_id: str | None = None,
        created_at: datetime | None = None,
    ):
        session = self.get_or_create_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if turn_id is not None and role in {"user", "assistant"}:
            existing = self.get_message_by_turn_id(
                session_id=session_id,
                user_auth_sub=user_auth_sub,
                turn_id=turn_id,
                role=role,
            )
            if existing is not None:
                return SimpleNamespace(message=existing, created=False)

        self._counter += 1
        message_created_at = created_at or datetime(2026, 4, 20, 9, 0, tzinfo=timezone.utc) + timedelta(seconds=self._counter)
        record = chat.ChatMessageRecord(
            message_id=uuid4(),
            session_id=session_id,
            chat_kind=chat_kind,
            turn_id=turn_id,
            role=role,
            message_type=message_type,
            content=content.replace("\x00", ""),
            payload_json=sanitize_persisted_json_value(payload_json),
            trace_id=trace_id,
            created_at=message_created_at,
        )
        key = (user_auth_sub, session_id)
        self.messages.setdefault(key, []).append(record)
        self.sessions[key] = chat.ChatSessionRecord(
            session_id=session.session_id,
            user_auth_sub=session.user_auth_sub,
            chat_kind=session.chat_kind,
            title=session.title,
            generated_title=session.generated_title,
            active_document_id=session.active_document_id,
            created_at=session.created_at,
            updated_at=message_created_at,
            last_message_at=message_created_at,
            deleted_at=session.deleted_at,
        )
        return SimpleNamespace(message=record, created=True)

    def set_generated_title(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        generated_title: str,
    ):
        key = (user_auth_sub, session_id)
        session = self.sessions.get(key)
        if session is None or session.chat_kind != chat_kind:
            return None
        if session.title is not None or session.generated_title is not None:
            return session
        updated = chat.ChatSessionRecord(
            session_id=session.session_id,
            user_auth_sub=session.user_auth_sub,
            chat_kind=session.chat_kind,
            title=session.title,
            generated_title=generated_title,
            active_document_id=session.active_document_id,
            created_at=session.created_at,
            updated_at=session.updated_at,
            last_message_at=session.last_message_at,
            deleted_at=session.deleted_at,
        )
        self.sessions[key] = updated
        return updated

    def get_message_by_turn_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        turn_id: str,
        role: str,
    ):
        for message in self.messages.get((user_auth_sub, session_id), []):
            if message.turn_id == turn_id and message.role == role:
                return message
        return None

    def list_messages_for_turn(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        turn_id: str,
    ) -> list[chat.ChatMessageRecord]:
        return [
            message
            for message in self.messages.get((user_auth_sub, session_id), [])
            if message.turn_id == turn_id and message.chat_kind == chat_kind
        ]

    def update_message_by_turn_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        turn_id: str,
        role: str,
        payload_json=None,
        trace_id=None,
    ):
        key = (user_auth_sub, session_id)
        for index, message in enumerate(self.messages.get(key, [])):
            if message.turn_id != turn_id or message.role != role:
                continue
            updated = chat.ChatMessageRecord(
                message_id=message.message_id,
                session_id=message.session_id,
                chat_kind=message.chat_kind,
                turn_id=message.turn_id,
                role=message.role,
                message_type=message.message_type,
                content=message.content,
                payload_json=(
                    sanitize_persisted_json_value(payload_json)
                    if payload_json is not None
                    else message.payload_json
                ),
                trace_id=trace_id if trace_id is not None else message.trace_id,
                created_at=message.created_at,
            )
            self.messages[key][index] = updated
            return updated
        raise LookupError("Chat message not found")

    def list_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        limit: int = 200,
        cursor=None,
    ):
        del cursor
        messages = [
            message
            for message in self.messages.get((user_auth_sub, session_id), [])
            if message.chat_kind == chat_kind
        ]
        return SimpleNamespace(items=messages[:limit], next_cursor=None)


async def _consume_stream(response: StreamingResponse) -> list[dict]:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)

    payloads = []
    for line in "".join(chunks).splitlines():
        if line.startswith("data: "):
            payloads.append(json.loads(line[6:]))
    return payloads


async def _consume_stream_prefix(response: StreamingResponse, count: int) -> list[dict]:
    chunks = []
    payloads: list[dict] = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)
        payloads = [
            json.loads(line[6:])
            for line in "".join(chunks).splitlines()
            if line.startswith("data: ")
        ]
        if len(payloads) >= count:
            aclose = getattr(response.body_iterator, "aclose", None)
            if aclose is not None:
                await aclose()
            return payloads[:count]
    return payloads


def _patch_stream_dependencies(monkeypatch, *, cancel_requested: bool):
    calls = {"register": [], "unregister": [], "clear": []}
    repository = _FakeChatHistoryRepository()
    completion_db = _DummyCompletionDB()

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "_resolve_session_create_active_document", lambda **_kwargs: (None, None))

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        calls["register"].append((session_id, user_id, stream_token))
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        calls["unregister"].append((session_id, user_id, stream_token))

    async def _clear_cancel_signal(session_id: str):
        calls["clear"].append(session_id)

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: {"filename": "paper.pdf"}))
    monkeypatch.setattr(chat, "require_owned_document", lambda *_args: SimpleNamespace(filename="paper.pdf"))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    monkeypatch.setattr(chat, "inaccessible_flow_agent_keys", lambda *_args, **_kwargs: [])
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _db: repository)
    _patch_chat_impl(monkeypatch, "SessionLocal", lambda: completion_db)

    async def _check_cancel_signal(_session_id: str) -> bool:
        return cancel_requested

    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    calls["repository"] = repository
    calls["completion_db"] = completion_db
    return calls


def _patch_durable_history(monkeypatch):
    repository = _FakeChatHistoryRepository()
    completion_db = _DummyCompletionDB()
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _db: repository)
    _patch_chat_impl(monkeypatch, "SessionLocal", lambda: completion_db)
    return repository, completion_db


def test_execute_flow_endpoint_streams_flattened_events(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-1")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow A",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-123"}}
        yield {
            "type": "TOOL_START",
            "data": {"tool_name": "lookup"},
            "timestamp": "2026-02-26T00:00:00+00:00",
            "details": {"note": "ok"},
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    assert isinstance(response, StreamingResponse)
    events = asyncio.run(_consume_stream(response))

    assert db.commit_calls == 1
    assert flow.execution_count == 1
    assert events[0]["type"] == "RUN_STARTED"
    assert events[0]["trace_id"] == "trace-123"
    assert events[0]["session_id"] == "session-flow-1"
    assert events[1]["type"] == "TOOL_START"
    assert events[1]["tool_name"] == "lookup"
    assert events[1]["timestamp"] == "2026-02-26T00:00:00+00:00"
    assert events[1]["details"] == {"note": "ok"}
    assert "session-flow-1" not in chat._LOCAL_CANCEL_EVENTS
    assert calls["register"] == [("session-flow-1", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-flow-1", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-1"]


def test_execute_flow_endpoint_returns_contract_findings_before_stream_registration(monkeypatch):
    flow_id = uuid4()
    flow = SimpleNamespace(
        id=flow_id, user_id=7, name="Unpinned flow", execution_count=0,
        is_active=True, visibility="private", project_id=None,
        last_executed_at=None, flow_definition={"nodes": []},
    )
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    finding = {"node_id": "custom_node", "code": "missing_execution_revision", "severity": "error"}
    monkeypatch.setattr(chat, "flow_execution_revision_findings", lambda *args, **kwargs: [finding])
    db = _DummyDB(flow=flow)
    with pytest.raises(chat.HTTPException) as error:
        asyncio.run(chat.execute_flow_endpoint(
            request=chat.ExecuteFlowRequest(flow_id=flow_id, session_id="unpinned-flow"),
            db=db, user={"sub": "auth-sub", "cognito:groups": []},
        ))
    assert error.value.status_code == 422
    assert error.value.detail == {"code": "flow_execution_contract_invalid", "findings": [finding]}
    assert db.commit_calls == 0
    assert calls["register"] == []


def test_execute_flow_endpoint_rechecks_saved_agent_access(monkeypatch):
    flow_id = uuid4()
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Restricted flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={"nodes": [{"data": {"agent_id": "rgd-only"}}]},
    )
    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    monkeypatch.setattr(
        chat,
        "inaccessible_flow_agent_keys",
        lambda *_args, **_kwargs: ["rgd-only"],
    )

    with pytest.raises(chat.HTTPException) as exc_info:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=chat.ExecuteFlowRequest(
                    flow_id=flow_id,
                    session_id="revoked-membership",
                ),
                db=_DummyDB(flow=flow),
                user={"sub": "auth-sub", "cognito:groups": ["MGI"]},
            )
        )

    assert exc_info.value.status_code == 403
    assert exc_info.value.detail == "Flow contains unavailable agents"


def test_execute_flow_endpoint_suppresses_duplicates_but_preserves_distinct_files(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-file-dedupe",
        turn_id="turn-flow-file-dedupe",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow File Dedupe",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    execute_calls = []

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs["flow_run_id"])
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-file-dedupe"}}
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "file-1",
                "filename": "trace_gene_results.csv",
                "format": "csv",
                "size_bytes": 10,
            },
        }
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "file-1",
                "filename": "trace_gene_results.csv",
                "format": "csv",
                "size_bytes": 20,
            },
        }
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "file-2",
                "filename": "trace_gene_results.json",
                "format": "json",
                "size_bytes": 30,
                "formatter_node_id": "json-output",
                "source_node_id": "gene-extraction",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "failure_reason": None,
                "flow_run_id": "flow-run-file-dedupe",
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    replay_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))

    streamed_file_events = [event for event in events if event["type"] == "FILE_READY"]
    assert len(streamed_file_events) == 2
    assert streamed_file_events[0]["details"]["size_bytes"] == 10
    assert streamed_file_events[1]["details"]["file_id"] == "file-2"
    assert replay_events == events
    assert len(execute_calls) == 1

    repository = calls["repository"]
    assert isinstance(repository, _FakeChatHistoryRepository)
    stored_messages = repository.messages[("auth-sub", "session-flow-file-dedupe")]
    transcript_file_rows = [
        message
        for message in stored_messages
        if message.message_type == "file_download"
    ]
    assert len(transcript_file_rows) == 2
    assert transcript_file_rows[0].payload_json["details"]["size_bytes"] == 10
    summary_message = next(
        message
        for message in stored_messages
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    assert "trace_gene_results.csv" in summary_message.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert "trace_gene_results.json" in summary_message.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]


def test_execute_flow_endpoint_replays_file_result_when_evidence_contains_nul(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-nul-evidence",
        turn_id="turn-flow-nul-evidence",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Tumor Terms",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    repository, _completion_db = _patch_durable_history(monkeypatch)
    execute_calls = []

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs["flow_run_id"])
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-nul-evidence"}}
        yield {
            "type": "FLOW_STEP_EVIDENCE",
            "timestamp": "2026-07-28T14:31:00+00:00",
            "details": {
                "flow_run_id": "flow-run-nul-evidence",
                "step": 2,
                "evidence_count": 1,
                "total_evidence_records": 1,
                "evidence_records": [
                    {
                        "quote": "A\x00B",
                        "nested": {"unsafe\x00key": "C\x00D"},
                        "sequence": ["E\x00F", {"value": "G\x00H"}],
                    }
                ],
            },
        }
        yield {
            "type": "FILE_READY",
            "timestamp": "2026-07-28T14:31:01+00:00",
            "details": {
                "file_id": "d9018522-d2dc-4eea-9152-68a56bf040d0",
                "filename": "tumor_terms.csv",
                "format": "csv",
                "row_count": 7,
                "size_bytes": 1176,
                "download_path": (
                    "/api/files/d9018522-d2dc-4eea-9152-68a56bf040d0/download"
                ),
            },
        }
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {"output": "Generated 7 tumor-term rows."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "flow_run_id": "flow-run-nul-evidence",
                "total_evidence_records": 1,
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    first_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    first_events = asyncio.run(_consume_stream(first_response))

    replay_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))

    assert len(execute_calls) == 1
    assert [event["type"] for event in first_events] == [
        "RUN_STARTED",
        "FLOW_STEP_EVIDENCE",
        "FILE_READY",
        "CHAT_OUTPUT_READY",
        "FLOW_FINISHED",
    ]
    assert [event["type"] for event in replay_events] == [
        "RUN_STARTED",
        "FLOW_STEP_EVIDENCE",
        "FILE_READY",
        "CHAT_OUTPUT_READY",
        "FLOW_FINISHED",
    ]

    stored_messages = repository.messages[("auth-sub", "session-flow-nul-evidence")]
    evidence_row = next(
        message
        for message in stored_messages
        if message.message_type == "flow_step_evidence"
    )
    assert evidence_row.payload_json["details"]["evidence_records"] == [
        {
            "quote": "AB",
            "nested": {"unsafekey": "CD"},
            "sequence": ["EF", {"value": "GH"}],
        }
    ]
    file_row = next(
        message for message in stored_messages if message.message_type == "file_download"
    )
    assert file_row.payload_json["details"] == {
        "file_id": "d9018522-d2dc-4eea-9152-68a56bf040d0",
        "filename": "tumor_terms.csv",
        "format": "csv",
        "row_count": 7,
        "size_bytes": 1176,
        "download_path": "/api/files/d9018522-d2dc-4eea-9152-68a56bf040d0/download",
    }
    summary_row = next(
        message
        for message in stored_messages
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    assert summary_row.content == "Generated 7 tumor-term rows."
    assert replay_events[2]["details"] == file_row.payload_json["details"]


@pytest.mark.parametrize("answer_type", ["CHAT_OUTPUT_READY", "RUN_FINISHED"])
def test_execute_flow_endpoint_persists_and_replays_mixed_text_and_file_outputs(monkeypatch, answer_type):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-mixed-output",
        turn_id="turn-flow-mixed-output",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Mixed Output Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    execute_calls = []

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs["flow_run_id"])
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-mixed-output"}}
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "Provisional answer"}}
        yield {
            "type": answer_type,
            "data": {"response": "Priority: High — relevant tumor terms were found."},
            "details": {
                "output": "Priority: High — relevant tumor terms were found.",
                "specialist_node_id": "priority",
                "specialist_label": "Paper Priority",
            },
        }
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "file-mixed-csv",
                "filename": "tumor_terms.csv",
                "format": "csv",
                "formatter_node_id": "csv",
                "source_node_id": "extract",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "failure_reason": None,
                "flow_run_id": "flow-run-mixed-output",
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    events = asyncio.run(_consume_stream(response))
    replay_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))

    terminal_types = (["CHAT_OUTPUT_READY", "FILE_READY", "FLOW_FINISHED"]
                      if answer_type == "CHAT_OUTPUT_READY"
                      else ["FILE_READY", "RUN_FINISHED", "FLOW_FINISHED"])
    visible_types = ["TEXT_MESSAGE_CONTENT" if value == "RUN_FINISHED" else value for value in terminal_types]
    assert [event["type"] for event in events] == ["RUN_STARTED", *visible_types]
    if answer_type == "RUN_FINISHED":
        text_event = next(event for event in events if event["type"] == "TEXT_MESSAGE_CONTENT")
        assert text_event["content"] == "Priority: High — relevant tumor terms were found."
        assert text_event.get("observer_reconcile") is True
    assert replay_events == events
    assert len(execute_calls) == 1
    repository = calls["repository"]
    assert isinstance(repository, _FakeChatHistoryRepository)
    summary_message = next(
        message
        for message in repository.messages[("auth-sub", "session-flow-mixed-output")]
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    assert summary_message.payload_json["final_user_output"] == (
        "Priority: High — relevant tumor terms were found."
    )
    assert "Priority: High" in summary_message.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert [
        event["type"]
        for event in summary_message.payload_json[
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY
        ]
    ] == terminal_types


def test_execute_flow_endpoint_persists_full_rendered_chat_table_once(monkeypatch):
    """ALL-1275: the application-rendered table reaches the curator and transcript
    once and intact, while follow-up model history keeps only a bounded excerpt."""

    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-large-chat",
        turn_id="turn-flow-large-chat",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        name="Large Chat Flow",
        is_active=True,
        visibility="private",
        project_id=None,
        shared_at=None,
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    rows = [f"| gene-{index} | anatomy term {index} (WBbt:{index:07d}) | \u2014 |" for index in range(400)]
    table = "\n".join(["| Gene | Anatomy Terms | Life Stages |", "| --- | --- | --- |", *rows])
    chat_event = {
        "type": "CHAT_OUTPUT_READY",
        "details": {
            "output": table,
            "output_length": len(table),
            "formatter_node_id": "chat",
            "source_node_ids": ["extract"],
            "flow_run_id": "flow-run-large-chat",
            "document_id": None,
            "set_aside": {"included": 0, "left_out": 2, "included_keys": []},
        },
    }

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-large-chat"}}
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_chat_output_formatter_specialist", "success": True},
            "internal": {"tool_output": json.dumps({"status": "ok", "delivered": True})},
        }
        yield dict(chat_event)
        yield dict(chat_event)
        yield {
            "type": "FLOW_FINISHED",
            "data": {"status": "completed", "failure_reason": None, "flow_run_id": "flow-run-large-chat"},
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    response = asyncio.run(
        chat.execute_flow_endpoint(request=request, db=db, user={"sub": "auth-sub", "cognito:groups": []})
    )
    events = asyncio.run(_consume_stream(response))

    chat_events = [event for event in events if event["type"] == "CHAT_OUTPUT_READY"]
    assert len(chat_events) == 1
    assert chat_events[0]["details"]["output"] == table
    repository = calls["repository"]
    messages = repository.messages[("auth-sub", "session-flow-large-chat")]
    summary_message = next(
        message for message in messages if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    replayed = [
        event
        for event in summary_message.payload_json[chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY]
        if event["type"] == "CHAT_OUTPUT_READY"
    ]
    assert len(replayed) == 1
    assert replayed[0]["details"]["output"] == table
    assert summary_message.payload_json["final_user_output"] == table
    assert summary_message.payload_json["set_aside_notices"] == [{
        "content_end_utf16": len(table),
        "formatter_node_id": "chat",
        "flow_run_id": "flow-run-large-chat",
        "document_id": None,
        "set_aside": {"included": 0, "left_out": 2},
    }]
    history_message = summary_message.payload_json[chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY]
    assert rows[-1] not in history_message
    assert len(history_message) < len(table) // 4
    assert not any(
        message.message_type != chat.FLOW_SUMMARY_MESSAGE_TYPE
        and table in json.dumps(message.payload_json or {}, ensure_ascii=False)
        for message in messages
    )


def test_execute_flow_endpoint_failure_keeps_saved_files_but_discards_unfinalized_success_text(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-stale-success",
        turn_id="turn-flow-stale-success",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Stale Success Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    execute_calls = []
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs["flow_run_id"])
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-stale-success"}}
        yield {
            "type": "FILE_READY",
            "details": {
                "file_id": "stale-file",
                "filename": "stale-result.tsv",
                "format": "tsv",
                "download_url": "/api/files/stale-file/download",
            },
        }
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "The model declared completion prematurely."},
        }
        yield {
            "type": "FLOW_ERROR",
            "details": {
                "reason": "extraction_persistence_failed",
                "message": "Extraction persistence failed after model completion.",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "failed",
                "failure_reason": "Extraction persistence failed.",
                "flow_run_id": "flow-run-stale-success",
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    events = asyncio.run(_consume_stream(response))

    replay_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "FLOW_ERROR",
        "FILE_READY",
        "FLOW_FINISHED",
    ]
    assert all(
        "declared completion prematurely" not in json.dumps(event).lower()
        for event in events
    )
    assert replay_events == events
    assert len(execute_calls) == 1

    stored_messages = calls["repository"].messages[
        ("auth-sub", "session-flow-stale-success")
    ]
    summary = next(
        message
        for message in stored_messages
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    assert summary.content == (
        "Flow failed before producing a final output. "
        "Reason: Extraction persistence failed."
    )
    assert summary.payload_json["status"] == "failed"
    assert summary.payload_json["final_user_output"] is None
    assert "declared completion prematurely" not in summary.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ].lower()
    assert "stale-result.tsv" in summary.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert "- File refs: none recorded" not in summary.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert any(message.message_type == "file_download" for message in stored_messages)
    assert runtime_reports == []



def test_execute_flow_endpoint_maps_real_mgi_provider_groups_to_active_groups(monkeypatch):
    from src.lib.config.groups_loader import (
        get_groups_for_provider_groups,
        load_groups,
        reset_cache,
    )

    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-mgi")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="MGI Alleles Test",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    captured_execute_kwargs = {}

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    reset_cache()
    load_groups(CONFIG_PATH / "groups.yaml", force_reload=True)
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", get_groups_for_provider_groups)

    async def _fake_execute_flow(**kwargs):
        captured_execute_kwargs.update(kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-mgi"}}

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    try:
        response = asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={
                    "sub": "auth-sub",
                    "cognito:groups": ["MGIStaff", "Tester", "MGICurator"],
                },
            )
        )

        events = asyncio.run(_consume_stream(response))

        assert events[0]["type"] == "RUN_STARTED"
        assert captured_execute_kwargs["active_groups"] == ["MGI"]
        assert calls["register"] == [("session-flow-mgi", "auth-sub", ANY)]
        assert calls["unregister"] == [("session-flow-mgi", "auth-sub", ANY)]
        assert calls["clear"] == ["session-flow-mgi"]
    finally:
        reset_cache()


def test_execute_flow_endpoint_background_backfill_uses_final_assistant_aware_title(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-title",
        user_query="Summarize TP53 evidence",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Title",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    captured_backfill_calls = []

    _patch_chat_impl(
        monkeypatch,
        "_generate_title_from_turn",
        lambda *, user_message, assistant_message=None: (
            "assistant-aware-flow-title" if assistant_message else "user-only-flow-title"
        ),
    )
    _patch_chat_impl(
        monkeypatch,
        "_backfill_chat_session_generated_title",
        lambda session_id, user_id, preferred_generated_title=None: captured_backfill_calls.append(
            (session_id, user_id, preferred_generated_title)
        ),
    )

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-title"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {
                "output": "Allele branch answer",
                "formatter_node_id": "allele-chat",
            },
        }
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {
                "output": "Gene branch answer",
                "formatter_node_id": "gene-chat",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "failure_reason": None,
                "flow_run_id": "flow-run-context",
                "adapter_keys": ["fb_gene"],
                "extraction_result_refs": [
                    {
                        "result_ref": "extraction-result:33333333-3333-3333-3333-333333333333",
                        "extraction_result_id": "33333333-3333-3333-3333-333333333333",
                        "adapter_key": "fb_gene",
                        "agent_key": "gene",
                        "candidate_count": 1,
                    }
                ],
                "review_session_ids": ["review-flow-context-1"],
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "CHAT_OUTPUT_READY",
        "CHAT_OUTPUT_READY",
        "FLOW_FINISHED",
    ]
    repository = calls["repository"]
    summary_message = next(
        message
        for message in repository.messages[("auth-sub", "session-flow-title")]
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    )
    assistant_message = summary_message.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert "Allele branch answer" in assistant_message
    assert "Gene branch answer" in assistant_message
    assert [
        event["details"]["formatter_node_id"]
        for event in summary_message.payload_json[
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY
        ]
        if event["type"] == "CHAT_OUTPUT_READY"
    ] == ["allele-chat", "gene-chat"]
    assert captured_backfill_calls == [
        ("session-flow-title", "auth-sub", "assistant-aware-flow-title")
    ]
    assert calls["register"] == [("session-flow-title", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-flow-title", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-title"]


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_interrupted_producer_persists_without_observer(monkeypatch, save_fails):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="interrupted", turn_id="interrupted-turn")
    flow = SimpleNamespace(id=flow_id, user_id=7, name="Interrupted Flow", execution_count=0,
                           last_executed_at=None, flow_definition={}, is_active=True,
                           visibility="private", project_id=None, shared_at=None)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    ready = asyncio.Event()
    closed = []
    reports = []
    monkeypatch.setattr(chat, "report_runtime_exception", lambda exc, **kw: reports.append(kw) or True)

    async def execute(**kwargs):
        try:
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-interrupted"}}
            yield {"type": "FILE_READY", "details": {"file_id": "discarded-file"}}
            ready.set()
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    _patch_chat_impl(monkeypatch, "execute_flow", execute)
    if save_fails:
        def fail_save(**kwargs):
            raise RuntimeError("interrupted outcome write failed")
        _patch_chat_impl(monkeypatch, "_persist_completed_execute_flow_turn", fail_save)
    await chat.execute_flow_endpoint(request=request, db=_DummyDB(flow=flow),
                                    user={"sub": "auth-sub", "cognito:groups": []})
    await ready.wait()
    run = next(iter(chat.executable_run_manager._runs.values()))
    run.task.cancel()
    if save_fails:
        await run.task
    else:
        with pytest.raises(asyncio.CancelledError):
            await run.task
    assert closed == [True]
    assert run.outcome_status == "failed"
    summaries = [m for m in calls["repository"].messages[("auth-sub", request.session_id)]
                 if m.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE]
    if save_fails:
        assert summaries == []
        assert run.status == "failed"
        assert any(r["operation"] == "failure_outcome_persistence_failed" for r in reports)
    else:
        assert len(summaries) == 1
        summary = summaries[0].payload_json
        assert summary["status"] == "failed"
        assert summary["trace_id"] == "trace-interrupted"
        assert "interrupted unexpectedly" in summary["failure_reason"]
        assert summary["flow_run_id"] == run.flow_run_id
        replay = await chat.execute_flow_endpoint(request=request, db=_DummyDB(flow=flow),
                                                 user={"sub": "auth-sub", "cognito:groups": []})
        events = await _consume_stream(replay)
        assert sum(e["type"] == "RUN_ERROR" for e in events) == 1
        assert not any(e["type"] == "RUN_FINISHED" for e in events)
        assert any(e["type"] == "FILE_READY" for e in events)


def test_execute_flow_endpoint_cancel_stops_stream(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-cancel")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Cancel",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=True)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"delta": "should-not-stream"}}

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert len(events) == 1
    assert events[0]["type"] == "RUN_ERROR"
    assert "cancelled by user" in events[0]["message"].lower()
    assert events[0]["session_id"] == "session-flow-cancel"
    assert "session-flow-cancel" not in chat._LOCAL_CANCEL_EVENTS
    assert calls["register"] == [("session-flow-cancel", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-flow-cancel", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-cancel"]
    summaries = [m for m in calls["repository"].messages[("auth-sub", request.session_id)]
                 if m.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE]
    assert len(summaries) == 1
    assert "cancelled by user" in summaries[0].payload_json["failure_reason"]


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_mode", ["stop", "complete", "consumer_error", "disconnect"])
async def test_flow_stream_closes_in_producer_context(monkeypatch, exit_mode):
    """A retained nested stream must close before its producer task finishes."""
    from contextvars import ContextVar
    from src.lib.observability.sentry import (
        application_owned_terminal_failure_capture,
        _TERMINAL_FAILURE_CAPTURE_OWNED,
    )

    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id=f"owned-{exit_mode}")
    flow = SimpleNamespace(
        id=flow_id, user_id=7, name="Owned stream", execution_count=0,
        is_active=True, visibility="private", project_id=None,
        last_executed_at=None, flow_definition={},
    )
    _patch_stream_dependencies(monkeypatch, cancel_requested=exit_mode == "stop")
    workspace = ContextVar[str | None]("test_flow_workspace", default=None)
    lifecycle = []
    retained_streams = []
    resume = asyncio.Event()

    async def provider_stream():
        try:
            yield {"type": "TOOL_START", "data": {"tool_name": "lookup"}}
            if exit_mode == "disconnect":
                await resume.wait()
            yield {"type": "TOOL_END", "data": {"tool_name": "lookup"}}
        finally:
            lifecycle.append("provider_closed")

    async def flow_stream():
        owner_task = asyncio.current_task()
        token = workspace.set("flow-workspace")
        provider = provider_stream()
        try:
            with application_owned_terminal_failure_capture():
                async for event in provider:
                    yield event
        finally:
            await provider.aclose()
            assert asyncio.current_task() is owner_task
            workspace.reset(token)
            assert workspace.get() is None
            assert not _TERMINAL_FAILURE_CAPTURE_OWNED.get()
            lifecycle.append("flow_closed")

    def make_flow(**_kwargs):
        stream = flow_stream()
        retained_streams.append(stream)  # Prevent GC from concealing missing ownership.
        return stream

    _patch_chat_impl(monkeypatch, "execute_flow", make_flow)
    if exit_mode == "consumer_error":
        original_sse = chat._stream_event_sse

        def fail_content_serialization(event):
            if event.get("type") == "TOOL_START":
                raise ValueError("test consumer serialization failure")
            return original_sse(event)

        monkeypatch.setattr(chat, "_stream_event_sse", fail_content_serialization)

    response = await chat.execute_flow_endpoint(
        request=request, db=_DummyDB(flow=flow),
        user={"sub": "auth-sub", "cognito:groups": []},
    )
    if exit_mode == "disconnect":
        events = await _consume_stream_prefix(response, 1)
        # Detaching HTTP must not cancel the resumable producer.
        assert lifecycle == []
        run = next(iter(chat.executable_run_manager._runs.values()))
        assert not run.task.done()
        resume.set()
        await run.task
    else:
        events = await _consume_stream(response)
    assert events
    assert lifecycle == ["provider_closed", "flow_closed"]
    assert retained_streams[0].ag_frame is None


def test_execute_flow_endpoint_preserves_event_order_and_domain_warning(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-domain-warning")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Warning",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-domain"}}
        yield {
            "type": "DOMAIN_WARNING",
            "timestamp": "2026-02-26T00:00:00+00:00",
            "details": {
                "reason": "flow_step_unavailable",
                "message": "Step 2 unavailable",
                "step": 2,
            },
        }
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"delta": "done"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}
        yield {"type": "FLOW_FINISHED", "data": {"status": "completed"}}

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))
    event_types = [event["type"] for event in events]
    assert "RUN_STARTED" in event_types
    assert "DOMAIN_WARNING" in event_types
    assert "TEXT_MESSAGE_CONTENT" in event_types
    assert event_types.index("RUN_STARTED") < event_types.index("DOMAIN_WARNING")
    assert event_types.index("DOMAIN_WARNING") < event_types.index("TEXT_MESSAGE_CONTENT")
    warning_event = next(event for event in events if event.get("type") == "DOMAIN_WARNING")
    assert warning_event["details"]["reason"] == "flow_step_unavailable"
    assert warning_event["details"]["step"] == 2
    assert warning_event["session_id"] == "session-flow-domain-warning"
    assert calls["register"] == [("session-flow-domain-warning", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-flow-domain-warning", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-domain-warning"]


def test_execute_flow_endpoint_preserves_flow_step_evidence_payload(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-evidence")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Evidence",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "FLOW_STEP_EVIDENCE",
            "timestamp": "2026-02-26T00:00:01+00:00",
            "details": {
                "flow_id": str(flow_id),
                "flow_name": "Flow Evidence",
                "flow_run_id": "flow-run-123",
                "step": 2,
                "tool_name": "ask_gene_specialist",
                "agent_id": "gene",
                "agent_name": "Gene Agent",
                "evidence_preview": [
                    {
                        "entity": "TP53",
                        "verified_quote": "TP53 increased.",
                        "page": 2,
                        "section": "Results",
                        "chunk_id": "chunk-1",
                    }
                ],
                "evidence_records": [
                    {
                        "entity": "TP53",
                        "verified_quote": "TP53 increased.",
                        "page": 2,
                        "section": "Results",
                        "chunk_id": "chunk-1",
                    }
                ],
                "evidence_count": 1,
                "total_evidence_records": 3,
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert len(events) == 1
    flow_step_event = events[0]
    assert flow_step_event["type"] == "FLOW_STEP_EVIDENCE"
    assert flow_step_event["flow_run_id"] == "flow-run-123"
    assert flow_step_event["step"] == 2
    assert flow_step_event["tool_name"] == "ask_gene_specialist"
    assert flow_step_event["evidence_count"] == 1
    assert flow_step_event["total_evidence_records"] == 3
    assert flow_step_event["evidence_preview"][0]["entity"] == "TP53"
    assert flow_step_event["evidence_records"][0]["entity"] == "TP53"
    assert flow_step_event["session_id"] == "session-flow-evidence"
    assert flow_step_event["details"]["agent_name"] == "Gene Agent"
    assert calls["register"] == [("session-flow-evidence", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-flow-evidence", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-evidence"]


def test_execute_flow_endpoint_streams_flat_step_progress_events(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-progress")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Progress",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "FLOW_STARTED",
            "timestamp": "2026-10-02T00:00:00+00:00",
            "data": {"flow_name": "Flow Progress", "total_steps": 2},
        }
        yield {
            "type": "FLOW_STEP_STARTED",
            "timestamp": "2026-10-02T00:00:01+00:00",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Flow Progress",
                "flow_run_id": "flow-run-progress",
                "step": 2,
                "total_steps": 2,
                "step_name": "Find disease findings",
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["FLOW_STARTED", "FLOW_STEP_STARTED"]
    assert events[0]["total_steps"] == 2
    step_event = events[1]
    assert step_event["step"] == 2
    assert step_event["total_steps"] == 2
    assert step_event["step_name"] == "Find disease findings"
    assert step_event["timestamp"] == "2026-10-02T00:00:01+00:00"
    assert step_event["session_id"] == "session-flow-progress"


def test_execute_flow_endpoint_injects_flow_context_without_leaking_internal_payload(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-context",
        user_query="Run gene selection flow",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Gene Selection Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-context"}}
        yield {
            "type": "CREW_START",
            "timestamp": "2026-02-26T00:00:00+00:00",
            "details": {"crewName": "Gene Agent", "crewDisplayName": "Gene Agent", "agents": ["Gene Agent"]},
        }
        yield {
            "type": "TOOL_COMPLETE",
            "timestamp": "2026-02-26T00:00:01+00:00",
            "details": {"toolName": "ask_gene_specialist", "friendlyName": "Gene Agent complete", "success": True},
            "internal": {"tool_output": "{\"selected_gene\":\"TP53\"}", "output_length": 24},
        }
        yield {
            "type": "SPECIALIST_SUMMARY",
            "timestamp": "2026-02-26T00:00:02+00:00",
            "details": {"specialist": "Gene Agent", "toolCallCount": 2},
        }
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:00:03+00:00",
            "details": {"output": "Selected TP53 for highest evidence confidence."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "failure_reason": None,
                "flow_run_id": "flow-run-context-1",
                "adapter_keys": ["gene"],
                "extraction_result_refs": [
                    {
                        "result_ref": "extraction-result:33333333-3333-3333-3333-333333333333",
                        "extraction_result_id": "33333333-3333-3333-3333-333333333333",
                        "adapter_key": "gene",
                        "agent_key": "gene",
                        "candidate_count": 1,
                        "trace_id": "trace-flow-context-1",
                    }
                ],
                "review_session_ids": ["review-flow-context-1"],
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    tool_complete_event = next(event for event in events if event.get("type") == "TOOL_COMPLETE")
    assert "internal" not in tool_complete_event

    stored_turn_messages = list(
        calls["repository"].messages[("auth-sub", "session-flow-context")]
    )
    assert [message.role for message in stored_turn_messages] == ["user", "flow"]
    history_assistant_msg = stored_turn_messages[1].payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]
    assert "Flow execution summary for follow-up questions" in history_assistant_msg
    assert "<FLOW_INTERNAL_CONTEXT_JSON>" not in history_assistant_msg
    assert "ask_gene_specialist" not in history_assistant_msg
    assert "{\"selected_gene\":\"TP53\"}" not in history_assistant_msg
    assert "extraction-result:33333333-3333-3333-3333-333333333333" in history_assistant_msg
    assert "review-flow-context-1" in history_assistant_msg


@pytest.mark.parametrize(
    ("review_session_ids", "adapter_keys", "extraction_result_ids"),
    [
        ([], [], []),
        (["review-gene"], ["gene"], ["extract-gene"]),
        (
            ["review-gene", "review-allele"],
            ["gene", "allele"],
            ["extract-gene", "extract-allele"],
        ),
    ],
    ids=["zero-review-sessions", "one-review-session", "multiple-review-sessions"],
)
def test_execute_flow_endpoint_replays_completed_turn_without_rerunning(
    monkeypatch,
    review_session_ids,
    adapter_keys,
    extraction_result_ids,
):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-replay",
        turn_id="turn-flow-replay",
        user_query="Run gene selection flow",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Replayable Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    repository, _completion_db = _patch_durable_history(monkeypatch)

    execute_calls = []

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs["session_id"])
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-replay"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:00:03+00:00",
            "details": {"output": "Selected TP53 for highest evidence confidence."},
        }
        yield {
            "type": "CURATION_HANDOFF_READY",
            "timestamp": "2026-02-26T00:00:03+00:00",
            "details": {
                "review_session_ids": review_session_ids,
                "adapter_keys": adapter_keys,
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": "2026-02-26T00:00:04+00:00",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Replayable Flow",
                "flow_run_id": "flow-run-replay",
                "document_id": None,
                "origin_session_id": "session-flow-replay",
                "status": "completed",
                "failure_reason": None,
                "total_evidence_records": 0,
                "step_evidence_counts": {},
                "adapter_keys": adapter_keys,
                "extraction_result_ids": extraction_result_ids,
                "extraction_result_refs": [
                    {
                        "result_ref": f"extraction-result:{result_id}",
                        "extraction_result_id": result_id,
                        "adapter_key": adapter_key,
                    }
                    for result_id, adapter_key in zip(
                        extraction_result_ids,
                        adapter_keys,
                        strict=True,
                    )
                ],
                "review_session_ids": review_session_ids,
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    first_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    first_events = asyncio.run(_consume_stream(first_response))

    second_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )

    second_events = asyncio.run(_consume_stream(second_response))

    assert execute_calls == ["session-flow-replay"]
    assert flow.execution_count == 1
    assert db.commit_calls == 1
    assert [event["type"] for event in first_events] == [
        "RUN_STARTED",
        "CHAT_OUTPUT_READY",
        "CURATION_HANDOFF_READY",
        "FLOW_FINISHED",
    ]
    assert [event["type"] for event in second_events] == [
        "RUN_STARTED",
        "CHAT_OUTPUT_READY",
        "CURATION_HANDOFF_READY",
        "FLOW_FINISHED",
    ]
    assert {event["turn_id"] for event in second_events} == {"turn-flow-replay"}
    assert second_events[0]["trace_id"] == "trace-flow-replay"
    assert second_events[1]["details"]["output"] == "Selected TP53 for highest evidence confidence."
    assert second_events[2]["details"]["review_session_ids"] == review_session_ids
    assert second_events[2]["details"]["adapter_keys"] == adapter_keys
    assert second_events[3]["adapter_keys"] == adapter_keys
    assert second_events[3]["extraction_result_ids"] == extraction_result_ids
    assert second_events[3]["extraction_result_refs"] == first_events[3]["extraction_result_refs"]
    assert second_events[3]["review_session_ids"] == review_session_ids
    stored_turn_messages = repository.list_messages_for_turn(
        session_id="session-flow-replay",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id="turn-flow-replay",
    )
    assert [message.role for message in stored_turn_messages] == ["user", "flow"]
    assert stored_turn_messages[1].message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    assert "curation_handoff" not in stored_turn_messages[1].payload_json
    serialized = chat._serialize_message(stored_turn_messages[1])
    if review_session_ids:
        assert serialized.payload_json["curation_handoff"] == {
            "review_session_ids": review_session_ids,
            "adapter_keys": adapter_keys,
        }
    else:
        assert "curation_handoff" not in serialized.payload_json
    assert stored_turn_messages[1].payload_json[chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY].startswith(
        "Flow execution summary for follow-up questions"
    )


def test_execute_flow_endpoint_retries_incomplete_turn_without_reincrementing_counter(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-retry",
        turn_id="turn-flow-retry",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Retry Flow",
        execution_count=1,
        last_executed_at=datetime(2026, 2, 26, 0, 0, tzinfo=timezone.utc),
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    repository, _completion_db = _patch_durable_history(monkeypatch)
    repository.get_or_create_session(
        session_id="session-flow-retry",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
    )
    repository.append_message(
        session_id="session-flow-retry",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        role="user",
        content="Run flow 'Retry Flow'",
        turn_id="turn-flow-retry",
        payload_json=chat._build_execute_flow_runtime_payload(
            None,
            flow_run_id="flow-run-retry",
            trace_id=None,
            document_id=None,
            include_document_id=True,
        ),
        created_at=datetime(2026, 2, 26, 0, 0, tzinfo=timezone.utc),
    )

    execute_calls = []

    async def _fake_execute_flow(**_kwargs):
        execute_calls.append(_kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-retry"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:01:03+00:00",
            "details": {"output": "Retried flow output."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": "2026-02-26T00:01:04+00:00",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Retry Flow",
                "flow_run_id": "flow-run-retry",
                "document_id": None,
                "origin_session_id": "session-flow-retry",
                "status": "completed",
                "failure_reason": None,
                "total_evidence_records": 0,
                "step_evidence_counts": {},
                "adapter_keys": [],
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    with pytest.raises(chat.HTTPException) as exc_info:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
                observer_recovery=True,
            )
        )

    assert exc_info.value.status_code == 409
    assert "not observable on this worker" in exc_info.value.detail
    assert execute_calls == []
    assert [
        message.role
        for message in repository.list_messages_for_turn(
            session_id="session-flow-retry",
            user_auth_sub="auth-sub",
            chat_kind=chat.ASSISTANT_CHAT_KIND,
            turn_id="turn-flow-retry",
        )
    ] == ["user"]

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert len(execute_calls) == 1
    assert execute_calls[0]["session_id"] == "session-flow-retry"
    assert execute_calls[0]["flow_run_id"] == "flow-run-retry"
    assert execute_calls[0]["trace_context"] is None
    assert flow.execution_count == 1
    assert db.commit_calls == 0
    assert [event["type"] for event in events] == ["RUN_STARTED", "CHAT_OUTPUT_READY", "FLOW_FINISHED"]
    stored_turn_messages = repository.list_messages_for_turn(
        session_id="session-flow-retry",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id="turn-flow-retry",
    )
    assert [message.role for message in stored_turn_messages] == ["user", "flow"]


def test_execute_flow_endpoint_terminal_failure_reattach_replays_trace_context(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-trace-reuse",
        turn_id="turn-flow-trace-reuse",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Trace Reuse Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    repository, _completion_db = _patch_durable_history(monkeypatch)
    execute_calls = []

    async def _fake_execute_flow(**kwargs):
        execute_calls.append(kwargs)
        if len(execute_calls) == 1:
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-first"}}
            raise RuntimeError("socket dropped")

        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow-first"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:01:03+00:00",
            "details": {"output": "Recovered flow output."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": "2026-02-26T00:01:04+00:00",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Trace Reuse Flow",
                "flow_run_id": kwargs["flow_run_id"],
                "document_id": None,
                "origin_session_id": "session-flow-trace-reuse",
                "status": "completed",
                "failure_reason": None,
                "total_evidence_records": 0,
                "step_evidence_counts": {},
                "adapter_keys": [],
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    first_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    first_events = asyncio.run(_consume_stream(first_response))

    second_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    second_events = asyncio.run(_consume_stream(second_response))

    assert [event["type"] for event in first_events] == ["RUN_STARTED", "SUPERVISOR_ERROR", "RUN_ERROR"]
    assert second_events == first_events
    assert len(execute_calls) == 1
    assert execute_calls[0]["flow_run_id"]
    assert execute_calls[0]["trace_context"] is None
    user_turn = repository.get_message_by_turn_id(
        session_id="session-flow-trace-reuse",
        user_auth_sub="auth-sub",
        turn_id="turn-flow-trace-reuse",
        role="user",
    )
    assert user_turn is not None
    assert user_turn.trace_id == "trace-flow-first"
    flow_run_id, trace_id = chat._extract_execute_flow_runtime_identifiers(user_turn.payload_json)
    assert flow_run_id == execute_calls[0]["flow_run_id"]
    assert trace_id == "trace-flow-first"


def test_execute_flow_endpoint_terminal_replay_releases_lifecycle_before_next_turn(monkeypatch):
    flow_id = uuid4()
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Replay Cleanup Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    execute_calls = []

    async def _fake_execute_flow(**kwargs):
        execute_calls.append(kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": f"trace-flow-{len(execute_calls)}"}}
        if len(execute_calls) == 1:
            raise RuntimeError("terminal flow failure")
        yield {
            "type": "CHAT_OUTPUT_READY",
            "timestamp": "2026-02-26T00:01:03+00:00",
            "details": {"output": "Fresh flow output."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": "2026-02-26T00:01:04+00:00",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Replay Cleanup Flow",
                "flow_run_id": kwargs["flow_run_id"],
                "document_id": None,
                "origin_session_id": kwargs["session_id"],
                "status": "completed",
                "failure_reason": None,
                "total_evidence_records": 0,
                "step_evidence_counts": {},
                "adapter_keys": [],
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    first_request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-flow-terminal-replay",
        turn_id="turn-flow-terminal-replay",
    )
    first_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=first_request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    first_events = asyncio.run(_consume_stream(first_response))

    second_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=first_request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    second_events = asyncio.run(_consume_stream(second_response))

    third_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=chat.ExecuteFlowRequest(
                flow_id=flow_id,
                session_id="session-flow-terminal-replay",
                turn_id="turn-after-flow-terminal-replay",
            ),
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    third_events = asyncio.run(_consume_stream(third_response))

    assert [event["type"] for event in first_events] == ["RUN_STARTED", "SUPERVISOR_ERROR", "RUN_ERROR"]
    assert second_events == first_events
    assert [event["type"] for event in third_events] == ["RUN_STARTED", "CHAT_OUTPUT_READY", "FLOW_FINISHED"]
    assert len(execute_calls) == 2
    assert chat._LOCAL_SESSION_OWNERS == {}
    assert chat._LOCAL_CANCEL_EVENTS == {}
    assert len(calls["register"]) == 3
    assert len(calls["unregister"]) == 3
    assert calls["clear"] == ["session-flow-terminal-replay"] * 3


def test_build_flow_memory_message_contains_refs_not_hidden_payloads():
    assistant_message = chat._build_flow_memory_assistant_message(
        flow_name="Large Flow",
        flow_id="flow-123",
        flow_run_id="flow-run-123",
        session_id="session-123",
        document_id="document-123",
        status="completed",
        trace_id="trace-123",
        final_user_output="done",
        agents_used=["Agent A"],
        extraction_result_refs=[
            {
                "result_ref": "extraction-result:33333333-3333-3333-3333-333333333333",
                "extraction_result_id": "33333333-3333-3333-3333-333333333333",
                "adapter_key": "fb_gene",
                "agent_key": "gene",
                "candidate_count": 1,
            }
        ],
        review_session_ids=["review-123"],
        adapter_keys=["fb_gene"],
        domain_warning_count=1,
        file_outputs=[{"file_id": "f1", "filename": "result.tsv", "format": "tsv"}],
        failure_reason=None,
    )

    assert "<FLOW_INTERNAL_CONTEXT_JSON>" not in assistant_message
    assert "specialist_outputs" not in assistant_message
    assert "flow-run-123" in assistant_message
    assert "document-123" in assistant_message
    assert "extraction-result:33333333-3333-3333-3333-333333333333" in assistant_message
    assert "review-123" in assistant_message
    assert "f1" in assistant_message
    assert "inspect_curation_context" not in assistant_message
    assert 'Use inspect_results with target="flow_run" and flow_run_id' in assistant_message
    assert (
        "Review workspace lookup, file download/preview, and curation prep are separate explicit actions"
        in assistant_message
    )


def test_execute_flow_failure_messages_surface_missing_reason():
    summary_content = chat._build_execute_flow_summary_content(
        status="failed",
        final_user_output=None,
        failure_reason=None,
    )
    assistant_message = chat._build_flow_memory_assistant_message(
        flow_name="Failure Flow",
        flow_id="flow-failure",
        flow_run_id="flow-run-failure",
        session_id="session-failure",
        document_id=None,
        status="failed",
        trace_id="trace-failure",
        final_user_output=None,
        agents_used=[],
        extraction_result_refs=[],
        review_session_ids=[],
        adapter_keys=[],
        domain_warning_count=0,
        file_outputs=[],
        failure_reason=None,
    )

    assert summary_content == "Flow failed before producing a final output. Reason: None"
    assert "Reason: None" in assistant_message


@pytest.mark.parametrize(
    ("event_payload", "expected_message_type", "expected_content"),
    [
        (
            {"type": "DOMAIN_WARNING", "details": {}},
            "text",
            "Flow warning event missing message payload.",
        ),
        (
            {"type": "FLOW_STEP_EVIDENCE", "step": "one", "evidence_count": "many"},
            "flow_step_evidence",
            "Flow step evidence event missing integer step/evidence_count metadata.",
        ),
        (
            {"type": "FILE_READY", "details": {}},
            "file_download",
            "Generated file event missing filename metadata.",
        ),
    ],
)
def test_build_execute_flow_transcript_row_from_event_surfaces_missing_metadata(
    event_payload,
    expected_message_type,
    expected_content,
):
    row = chat._build_execute_flow_transcript_row_from_event(event_payload)

    assert row is not None
    assert row.message_type == expected_message_type
    assert row.content == expected_content


def test_execute_flow_endpoint_surfaces_trace_checkpoint_persistence_failure(monkeypatch, caplog):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-trace-checkpoint-failure",
        turn_id="turn-trace-checkpoint-failure",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Trace Checkpoint Failure Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    _patch_durable_history(monkeypatch)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-checkpoint-failure"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {"output": "This output should never be reached."},
        }

    def _raise_checkpoint_failure(**_kwargs):
        raise RuntimeError("checkpoint write failed")

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    _patch_chat_impl(monkeypatch, "_persist_execute_flow_runtime_state", _raise_checkpoint_failure)
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["SUPERVISOR_ERROR", "RUN_ERROR"]
    assert events[0]["details"]["context"] == "RuntimeError"
    assert events[0]["details"]["error"] == failure_for_event({}).message
    assert events[1]["message"] == failure_for_event({}).message
    assert "checkpoint write failed" not in json.dumps(events)
    assert "checkpoint write failed" in caplog.text
    assert calls["unregister"] == [("session-trace-checkpoint-failure", "auth-sub", ANY)]
    assert calls["clear"] == ["session-trace-checkpoint-failure"]


def test_execute_flow_endpoint_surfaces_completion_persistence_failure(monkeypatch, caplog):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-completion-persistence-failure",
        turn_id="turn-completion-persistence-failure",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Completion Persistence Failure Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-completion-failure"}}
        yield {
            "type": "FLOW_STEP_EVIDENCE",
            "details": {
                "step": 1,
                "evidence_count": 1,
                "evidence_records": [{"quote": "A\x00B"}],
            },
        }
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {"output": "This output should be discarded when persistence fails."},
        }
        yield {
            "type": "CURATION_HANDOFF_READY",
            "details": {
                "review_session_ids": ["review-completion-failure"],
                "adapter_keys": ["gene"],
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "flow_run_id": "flow-run-completion-failure",
            },
        }

    original_persist_completed_turn = chat._persist_completed_execute_flow_turn
    persistence_attempts = 0

    def _fail_initial_completion_persistence(**kwargs):
        nonlocal persistence_attempts
        persistence_attempts += 1
        if persistence_attempts == 1:
            raise RuntimeError("completion transcript write failed")
        return original_persist_completed_turn(**kwargs)

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    _patch_chat_impl(
        monkeypatch,
        "_persist_completed_execute_flow_turn",
        _fail_initial_completion_persistence,
    )
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "FLOW_STEP_EVIDENCE",
        "SUPERVISOR_ERROR",
        "RUN_ERROR",
    ]
    assert all(event["type"] != "FLOW_FINISHED" for event in events)
    assert all(event["type"] != "CURATION_HANDOFF_READY" for event in events)
    assert "output should be discarded" not in json.dumps(events).lower()
    assert events[2]["details"]["context"] == "RuntimeError"
    assert events[2]["details"]["error"] == failure_for_event({}).message
    assert events[3]["message"] == failure_for_event({}).message
    assert "completion transcript write failed" not in json.dumps(events)
    assert "completion transcript write failed" in caplog.text
    turn_messages = calls["repository"].list_messages_for_turn(
        session_id="session-completion-persistence-failure",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id="turn-completion-persistence-failure",
    )
    assert [message.role for message in turn_messages] == ["user", "flow", "flow"]
    recovered_evidence = turn_messages[-2]
    assert recovered_evidence.message_type == "flow_step_evidence"
    assert recovered_evidence.payload_json["details"]["evidence_records"] == [
        {"quote": "AB"}
    ]
    failure_summary = turn_messages[-1]
    assert failure_summary.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    assert failure_summary.payload_json["status"] == "failed"
    assert failure_summary.payload_json["final_user_output"] is None
    assert "output should be discarded" not in json.dumps(failure_summary.payload_json).lower()
    assert [
        event["type"]
        for event in failure_summary.payload_json[
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY
        ]
    ] == ["SUPERVISOR_ERROR", "RUN_ERROR"]
    assert "CURATION_HANDOFF_READY" not in json.dumps(
        failure_summary.payload_json
    )
    assert "Flow failed" in failure_summary.payload_json[
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
    ]

    replay_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))

    assert [event["type"] for event in replay_events] == [
        event["type"] for event in events
    ]
    assert replay_events[0] == events[0]
    assert replay_events[1]["details"]["evidence_records"] == [{"quote": "AB"}]
    assert replay_events[2:] == events[2:]
    assert persistence_attempts == 2
    assert calls["unregister"] == [
        ("session-completion-persistence-failure", "auth-sub", ANY),
        ("session-completion-persistence-failure", "auth-sub", ANY),
    ]
    assert calls["clear"] == ["session-completion-persistence-failure"] * 2


def test_execute_flow_endpoint_suppresses_terminal_sse_when_failure_cannot_persist(
    monkeypatch,
    caplog,
):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-double-persistence-failure",
        turn_id="turn-double-persistence-failure",
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Double Persistence Failure Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-double-failure"}}
        yield {
            "type": "CHAT_OUTPUT_READY",
            "details": {"output": "This stale output must never become final."},
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "completed",
                "flow_run_id": "flow-run-double-failure",
            },
        }

    persistence_attempts = 0

    def _fail_all_completion_persistence(**_kwargs):
        nonlocal persistence_attempts
        persistence_attempts += 1
        raise RuntimeError(f"completion transcript write {persistence_attempts} failed")

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    _patch_chat_impl(
        monkeypatch,
        "_persist_completed_execute_flow_turn",
        _fail_all_completion_persistence,
    )
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    async def _execute_and_consume():
        response = await chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
        return await _consume_stream(response)

    events = asyncio.run(_execute_and_consume())

    assert [event["type"] for event in events] == ["RUN_STARTED"]
    assert "stale output" not in json.dumps(events).lower()
    assert persistence_attempts == 2
    repository = calls["repository"]
    assert isinstance(repository, _FakeChatHistoryRepository)
    turn_messages = repository.list_messages_for_turn(
        session_id=request.session_id,
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id=request.turn_id,
    )
    assert [message.role for message in turn_messages] == ["user"]
    assert all(
        message.message_type != chat.FLOW_SUMMARY_MESSAGE_TYPE
        for message in turn_messages
    )
    assert all(
        chat.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY
        not in (message.payload_json or {})
        for message in turn_messages
    )
    assert all(
        chat._FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY
        not in (message.payload_json or {})
        for message in turn_messages
    )
    assert all(
        chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY
        not in (message.payload_json or {})
        for message in turn_messages
    )
    run_id = f"curation_flow_run:{request.session_id}:{request.turn_id}"
    executable_run = chat.executable_run_manager._runs[run_id]
    assert executable_run.status == "failed"
    assert all("RUN_ERROR" not in event for event in executable_run.events)
    assert "completion transcript write 1 failed" in caplog.text
    assert "completion transcript write 2 failed" in caplog.text
    assert [str(exc) for exc, _kwargs in runtime_reports] == [
        "completion transcript write 1 failed",
        "completion transcript write 2 failed",
    ]
    assert [kwargs["operation"] for _exc, kwargs in runtime_reports] == [
        "event_generator_failed",
        "failure_outcome_persistence_failed",
    ]
    recovery_logs = [
        record
        for record in caplog.records
        if record.message == "Failed to persist recoverable execute-flow failure outcome"
    ]
    assert len(recovery_logs) == 1
    assert recovery_logs[0].sentry_skip_event is True

    retry_response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    assert asyncio.run(_consume_stream(retry_response)) == events
    assert persistence_attempts == 2


@pytest.mark.parametrize("shared", [False, True])
def test_execute_flow_endpoint_rejects_session_owned_by_different_user(monkeypatch, shared):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-owned-elsewhere")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Collision",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    if shared:
        from src.lib.flows import access
        flow.user_id = 1234
        flow.visibility = "project"
        flow.project_id = uuid4()
        monkeypatch.setattr(access, "get_project_ids_for_user", lambda *_: {flow.project_id})
    db = _DummyDB(flow=flow)

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: {"filename": "paper.pdf"}))
    monkeypatch.setattr(chat, "require_owned_document", lambda *_args: SimpleNamespace(filename="paper.pdf"))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    async def _deny_register(
        _session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        del stream_token
        return False

    _patch_chat_impl(monkeypatch, "register_active_stream", _deny_register)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 403
    assert db.commit_calls == 0
    assert flow.execution_count == 0


def test_execute_flow_endpoint_rejects_local_session_collision_before_register(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-preowned")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Collision",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    chat._LOCAL_SESSION_OWNERS["session-preowned"] = "different-user"

    register_calls = []

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: {"filename": "paper.pdf"}))
    monkeypatch.setattr(chat, "require_owned_document", lambda *_args: SimpleNamespace(filename="paper.pdf"))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    async def _register_active_stream(
        _session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        del stream_token
        register_calls.append(user_id)
        return True

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 403
    assert register_calls == []
    assert "session-preowned" not in chat._LOCAL_CANCEL_EVENTS


def test_execute_flow_endpoint_rejects_same_user_when_session_already_active(monkeypatch):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-active-same-user")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Already Active",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    existing_event = asyncio.Event()
    chat._LOCAL_SESSION_OWNERS["session-active-same-user"] = "auth-sub"
    chat._LOCAL_CANCEL_EVENTS["session-active-same-user"] = existing_event

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: {"filename": "paper.pdf"}))
    monkeypatch.setattr(chat, "require_owned_document", lambda *_args: SimpleNamespace(filename="paper.pdf"))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 409
    assert chat._LOCAL_SESSION_OWNERS["session-active-same-user"] == "auth-sub"
    assert chat._LOCAL_CANCEL_EVENTS["session-active-same-user"] is existing_event


def test_execute_flow_endpoint_reattaches_to_active_same_turn_without_reclaiming(monkeypatch):
    flow_id = uuid4()
    session_id = "session-flow-active-reattach"
    turn_id = "turn-flow-active-reattach"
    run_id = f"curation_flow_run:{session_id}:{turn_id}"
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id=session_id, turn_id=turn_id)
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Active Reattach",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    existing_event = asyncio.Event()
    chat._LOCAL_SESSION_OWNERS[session_id] = "auth-sub"
    chat._LOCAL_CANCEL_EVENTS[session_id] = existing_event
    chat.executable_run_manager._runs[run_id] = ExecutableRun(
        run_id=run_id,
        kind="curation_flow_run",
        owner_user_id="auth-sub",
        session_id=session_id,
        turn_id=turn_id,
        flow_run_id="flow-run-active-reattach",
        status="running",
        events=[
            chat._stream_event_sse(
                chat._stream_event_payload(
                    "RUN_STARTED",
                    session_id=session_id,
                    turn_id=turn_id,
                    trace_id="trace-flow-active-reattach",
                )
            )
        ],
    )
    chat.executable_run_manager._active_session_run_ids[session_id] = run_id

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    keepalive_calls = []
    monkeypatch.setattr(
        chat,
        "get_chat_sse_keepalive_interval_seconds",
        lambda: keepalive_calls.append(True) or 17.0,
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(
            get_owned_turn_message_including_deleted=lambda **_kwargs: SimpleNamespace(
                payload_json=chat._build_execute_flow_runtime_payload(
                    None,
                    flow_run_id="flow-run-active-reattach",
                    trace_id=None,
                    document_id=None,
                    include_document_id=True,
                )
            )
        ),
    )
    _patch_chat_impl(
        monkeypatch,
        "_prepare_execute_flow_turn",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("reattach should not prepare a new turn")),
    )

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )

    events = asyncio.run(_consume_stream_prefix(response, 1))

    assert events == [
        {
            "type": "RUN_STARTED",
            "session_id": session_id,
            "turn_id": turn_id,
            "trace_id": "trace-flow-active-reattach",
        }
    ]
    assert db.commit_calls == 0
    assert flow.execution_count == 0
    assert chat._LOCAL_SESSION_OWNERS[session_id] == "auth-sub"
    assert chat._LOCAL_CANCEL_EVENTS[session_id] is existing_event
    assert keepalive_calls == [True]


@pytest.mark.parametrize("websocket_failure", [False, True, "specialist", "pdf", "finalized_provider"])
def test_execute_flow_endpoint_streams_error_events_on_executor_exception(monkeypatch, caplog, websocket_failure):
    finalized_provider = websocket_failure == "finalized_provider"
    specialist_failure = websocket_failure == "specialist"
    pdf_failure = websocket_failure == "pdf"
    websocket_failure = websocket_failure is True or finalized_provider
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-error")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Error",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )

    finalized_workspaces = []
    persisted = []
    if finalized_provider:
        from copy import deepcopy
        from agents.models.openai_responses import ResponsesWebSocketError
        from src.lib.openai_agents import streaming_tools
        from src.lib.openai_agents.agents import supervisor_agent

        provider_error = ResponsesWebSocketError({
            "type": "error", "sequence_number": 56,
            "error": {"type": "server_error", "code": "server_error",
                      "message": "private provider payload"},
        })

        class FinalizedFailingStream:
            async def stream_events(self):
                workspace = streaming_tools.get_active_extraction_builder_workspace()
                for index in range(28):
                    workspace.upsert_candidate(
                        candidate_id=f"candidate-{index}", staged_fields={"value": index},
                    )
                workspace.finalize(candidate_ids=list(workspace.candidates))
                finalized_workspaces.append((workspace, deepcopy(workspace.snapshot(redact_payload=False))))
                if False:
                    yield None
                raise provider_error

        monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _: None)
        monkeypatch.setattr(streaming_tools.Runner, "run_streamed", lambda *a, **kw: FinalizedFailingStream())
        monkeypatch.setattr(streaming_tools, "persist_inline_validated_extraction_result", lambda **kw: persisted.append(kw))
        specialist_tool = supervisor_agent._create_streaming_tool(
            agent=SimpleNamespace(name="PDF Specialist", tools=[], output_type=None, instructions="", model="gpt-4o"),
            tool_name="run_flow_specialist", tool_description="Extract",
            specialist_name="PDF Specialist", inline_chat_persistence=False,
            propagate_errors=True,
        )

    async def _fake_execute_flow(**_kwargs):
        from agents.models.openai_responses import ResponsesWebSocketError
        if False:
            yield {"type": "RUN_STARTED"}
        if finalized_provider:
            from agents import UserError
            try:
                await specialist_tool.on_invoke_tool(
                    tool_context(specialist_tool.name, run_config=None),
                    json.dumps({"query": "extract"}),
                )
            except ResponsesWebSocketError as cause:
                raise UserError("executor boom") from cause
            pytest.fail("Provider failure was converted to successful tool output")
        if pdf_failure:
            from agents import UserError
            from agr_ai_curation_runtime.document_errors import DocumentReadError
            raise UserError("executor boom") from DocumentReadError("read_chunk")
        if specialist_failure:
            from agents import UserError
            from src.lib.openai_agents.streaming_tools import SpecialistOutputError
            cause = SpecialistOutputError("Private display name", "Envelope", "PRIVATE PAPER")
            cause.tool_name = "ask_gene_extraction_specialist"
            raise UserError("executor boom") from cause
        if websocket_failure:
            from agents import UserError
            from agents.models.openai_responses import ResponsesWebSocketError
            try:
                raise ResponsesWebSocketError({
                    "type": "error", "sequence_number": 23,
                    "error": {"type": "server_error", "code": None,
                              "message": "private provider payload"},
                })
            except ResponsesWebSocketError as cause:
                raise UserError("executor boom") from cause
        raise RuntimeError("executor boom")

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))
    assert [event["type"] for event in events] == ["SUPERVISOR_ERROR", "RUN_ERROR"]
    expected_message = (
        failure_for_event({"error_type": "DocumentReadError"}).message if pdf_failure else
        failure_for_event({"failure_category": "provider_unavailable"}).message
        if websocket_failure else failure_for_event({"error_type": "SpecialistOutputError"} if specialist_failure else {}).message
    )
    assert events[0]["details"]["error"] == expected_message
    assert events[1]["message"] == expected_message
    assert "private provider payload" not in json.dumps(events)
    assert "executor boom" not in json.dumps(events)
    assert "executor boom" in caplog.text
    summaries = [
        message
        for messages in calls["repository"].messages.values()
        for message in messages
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    ]
    assert len(summaries) == 1
    assert summaries[0].payload_json["failure_reason"] == expected_message
    assert "terminal outcome was durable" not in json.dumps(summaries[0].payload_json)
    expected_type = "UserError" if websocket_failure or specialist_failure or pdf_failure else "RuntimeError"
    assert events[1]["error_type"] == expected_type
    assert events[1]["session_id"] == "session-flow-error"
    assert calls["unregister"] == [("session-flow-error", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-error"]
    assert len(runtime_reports) == 1
    reported_exc, report_kwargs = runtime_reports[0]
    assert type(reported_exc).__name__ == expected_type
    assert str(reported_exc) == "executor boom"
    if finalized_provider:
        assert reported_exc.__cause__ is provider_error
        assert len(finalized_workspaces) == 1
        workspace, snapshot = finalized_workspaces[0]
        assert workspace.snapshot(redact_payload=False) == snapshot
        assert workspace.state == "finalized"
        assert persisted == []
    assert report_kwargs == {
        "component": "execute_flow_stream",
        "operation": "event_generator_failed",
        "tags": {
            "ai_curation.flow.id_hash": chat.hash_sentry_identifier(flow_id),
            "flow_failure_type": expected_type,
            "phase": "event_generator",
            "provider": "openai" if websocket_failure else None,
            "tool_name": "ask_gene_extraction_specialist" if specialist_failure else None,
            **({"failure_category": "specialist_output_invalid"} if specialist_failure else {}),
        },
        "context": {
            "session_id": "session-flow-error",
            "turn_id": ANY,
            "trace_id": None,
            "flow_id": str(flow_id),
            "flow_run_id": ANY,
            "document_id": None,
        },
    }
    failure_logs = [
        record for record in caplog.records if record.message.startswith("Flow execution error")
    ]
    assert len(failure_logs) == 1
    assert failure_logs[0].levelno == logging.WARNING
    assert failure_logs[0].exc_info is not None


def test_execute_flow_endpoint_stores_bio_policy_refusal_message(monkeypatch):
    """ALL-1245: replay the 12:54 PROD-1J failure shape through the endpoint."""
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-bio-policy")
    flow = SimpleNamespace(
        id=flow_id, user_id=7, name="Identify MGI Allele IDs",
        execution_count=0, last_executed_at=None, flow_definition={},
        is_active=True, visibility="private", project_id=None, shared_at=None,
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )

    async def _fake_execute_flow(**_kwargs):
        if False:
            yield {"type": "RUN_STARTED"}
        raise _sdk_wrapped_provider_error("invalid_request_error", "bio_policy")

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["SUPERVISOR_ERROR", "RUN_ERROR"]
    assert events[0]["details"]["error"] == _BIO_POLICY_FLOW_MESSAGE
    assert events[1]["message"] == _BIO_POLICY_FLOW_MESSAGE
    summaries = [
        message
        for messages in calls["repository"].messages.values()
        for message in messages
        if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    ]
    assert len(summaries) == 1
    assert summaries[0].payload_json["failure_reason"] == _BIO_POLICY_FLOW_MESSAGE
    assert len(runtime_reports) == 1
    reported_exc, report_kwargs = runtime_reports[0]
    assert type(reported_exc).__name__ == "UserError"
    assert report_kwargs["operation"] == "event_generator_failed"
    assert report_kwargs["tags"]["provider"] == "openai"
    assert report_kwargs["tags"]["failure_category"] == "provider_content_policy"
    assert _PROVIDER_REFUSAL_SENTINEL not in json.dumps(events)
    assert _PROVIDER_REFUSAL_SENTINEL not in json.dumps(
        summaries[0].payload_json, default=str
    )
    assert _PROVIDER_REFUSAL_SENTINEL not in json.dumps(report_kwargs, default=str)


def test_execute_flow_endpoint_sanitizes_runner_run_error_event(monkeypatch, caplog):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-run-error")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Runner Error Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )

    async def _fake_execute_flow(**_kwargs):
        yield {
            "type": "RUN_ERROR",
            "timestamp": "2026-02-26T00:01:03+00:00",
            "data": {"message": "runner exploded", "error_type": "RuntimeError"},
            "details": {"error": "runner exploded"},
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    caplog.set_level(logging.ERROR, logger=chat.logger.name)

    response = asyncio.run(
        chat.execute_flow_endpoint(
            request=request,
            db=db,
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_ERROR"]
    assert events[0]["message"] == failure_for_event({}).message
    assert events[0]["details"]["error"] == failure_for_event({}).message
    assert "runner exploded" not in json.dumps(events)
    assert "runner exploded" in caplog.text
    assert len(runtime_reports) == 1
    reported_exc, report_kwargs = runtime_reports[0]
    assert str(reported_exc) == "RuntimeError during runner"
    assert "runner exploded" not in str(reported_exc)
    assert report_kwargs["operation"] == "terminal_outcome_failed"
    assert report_kwargs["tags"] == {
        "ai_curation.flow.id_hash": chat.hash_sentry_identifier(flow_id),
        "flow_failure_type": "RuntimeError",
        "phase": "runner",
        "provider": None,
        "tool_name": None,
    }
    failure_logs = [
        record
        for record in caplog.records
        if record.message.startswith("Flow runner emitted RUN_ERROR")
    ]
    assert len(failure_logs) == 1
    assert failure_logs[0].sentry_skip_event is True
    assert calls["unregister"] == [("session-flow-run-error", "auth-sub", ANY)]
    assert calls["clear"] == ["session-flow-run-error"]


def test_execute_flow_endpoint_returns_404_when_flow_missing(monkeypatch):
    request = chat.ExecuteFlowRequest(flow_id=uuid4(), session_id="session-missing-flow")
    db = _DummyDB(flow=None)

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 404


def test_execute_flow_endpoint_returns_403_for_cross_user_flow(monkeypatch):
    flow = SimpleNamespace(
        id=uuid4(),
        user_id=1234,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Other User Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    request = chat.ExecuteFlowRequest(flow_id=flow.id, session_id="session-cross-user-flow")
    db = _DummyDB(flow=flow)

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 403


def test_execute_flow_endpoint_sanitizes_validation_error(monkeypatch, caplog):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-invalid-flow")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Validation",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    def _raise_prepare(**_kwargs):
        raise ValueError("flow request contains hidden validation detail")

    _patch_chat_impl(monkeypatch, "_prepare_execute_flow_turn", _raise_prepare)
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid flow execution request"
    assert "flow request contains hidden validation detail" in caplog.text
    assert db.rollback_calls == 1
    assert calls["register"] == [("session-invalid-flow", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-invalid-flow", "auth-sub", ANY)]
    assert calls["clear"] == ["session-invalid-flow"]


def test_execute_flow_endpoint_requires_user_sub(monkeypatch):
    flow = SimpleNamespace(
        id=uuid4(),
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Valid Flow",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    request = chat.ExecuteFlowRequest(flow_id=flow.id, session_id="session-no-user-sub")
    db = _DummyDB(flow=flow)

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"cognito:groups": []},
            )
        )

    assert exc.value.status_code == 401


def test_execute_flow_endpoint_cleans_up_when_commit_fails(monkeypatch):
    report_calls = []
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-commit-failure")
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True, visibility="private", project_id=None, shared_at=None,
        name="Flow Commit Failure",
        execution_count=0,
        last_executed_at=None,
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)

    def _failing_commit():
        db.commit_calls += 1
        raise RuntimeError("db down")

    def _fake_report_runtime_exception(exc, **kwargs):
        report_calls.append((exc, kwargs))
        return True

    db.commit = _failing_commit
    monkeypatch.setattr(http_errors, "report_runtime_exception", _fake_report_runtime_exception)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 500
    assert "Failed to start flow execution" in str(exc.value.detail)
    assert db.commit_calls == 1
    assert db.rollback_calls == 1
    assert len(report_calls) == 1
    assert isinstance(report_calls[0][0], RuntimeError)
    assert report_calls[0][1]["component"] == "api"
    assert report_calls[0][1]["operation"] == "sanitized_http_exception"
    assert report_calls[0][1]["context"]["logger_name"] == chat.logger.name
    assert report_calls[0][1]["context"]["status_code"] == 500
    assert calls["register"] == [("session-commit-failure", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-commit-failure", "auth-sub", ANY)]
    assert calls["clear"] == ["session-commit-failure"]
    assert "session-commit-failure" not in chat._LOCAL_CANCEL_EVENTS
    assert "session-commit-failure" not in chat._LOCAL_SESSION_OWNERS


@pytest.mark.parametrize("agents_available", [True, False])
def test_shared_execution_uses_caller_identity(monkeypatch, agents_available):
    from src.lib.flows import access
    project = uuid4()
    flow = SimpleNamespace(id=uuid4(), user_id=1234, is_active=True,
        visibility="project", project_id=project, name="Shared",
        execution_count=0, last_executed_at=None, flow_definition={})
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    monkeypatch.setattr(access, "get_project_ids_for_user", lambda *_: {project})
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: ["WB"])
    checks = []
    def check_agents(*args, **kwargs):
        checks.append(kwargs)
        return [] if agents_available else ["ca_private"]
    monkeypatch.setattr(chat, "inaccessible_flow_agent_keys", check_agents)
    executed = []
    async def run(**kwargs):
        executed.append(kwargs)
        yield {"type": "RUN_FINISHED", "data": {}}
    _patch_chat_impl(monkeypatch, "execute_flow", run)
    db = _DummyDB(flow)
    monkeypatch.setattr(db, "scalar", lambda _: "library", raising=False)
    request = chat.ExecuteFlowRequest(flow_id=flow.id, session_id="shared-session", document_id=uuid4())
    if not agents_available:
        with pytest.raises(chat.HTTPException) as exc:
            asyncio.run(chat.execute_flow_endpoint(request, db, {"sub": "member", "cognito:groups": ["WB"]}))
        assert exc.value.status_code == 403
        assert not executed and not calls["register"]
    else:
        response = asyncio.run(chat.execute_flow_endpoint(request, db, {"sub": "member", "cognito:groups": ["WB"]}))
        asyncio.run(_consume_stream(response))
        assert executed and executed[0]["db_user_id"] == 7
        assert executed[0]["user_id"] == "member"
        assert executed[0]["document_id"] == str(request.document_id)
        assert ("member", "shared-session") in cast(_FakeChatHistoryRepository, calls["repository"]).sessions
        assert calls["register"][0][1] == "member"
    assert checks[0]["user_id"] == 7
    assert checks[0]["active_group_ids"] == ["WB"]


@pytest.mark.parametrize("error_type", ["server_error", "invalid_request_error"])
def test_flow_provider_failure_description_handles_context_and_cycles(error_type):
    from agents.models.openai_responses import ResponsesWebSocketError

    provider_error = ResponsesWebSocketError({
        "type": "error", "error": {
            "type": error_type, "code": None, "message": "private data",
        },
    })
    wrapper = RuntimeError("private wrapper")
    wrapper.__context__ = provider_error
    message, provider = chat._flow_execution_error_message(wrapper)
    assert provider == "openai"
    assert "private" not in message
    assert ("send the request again later" in message) == (error_type == "server_error")
    cyclic = RuntimeError("private cycle")
    cyclic.__cause__ = cyclic
    assert chat._flow_execution_error_message(cyclic) == (
        failure_for_event({}).message, None,
    )


def test_execute_flow_endpoint_persists_unavailable_step_reason_codes(monkeypatch):
    """ALL-1244: flow_summary alone carries the refusal's safe per-step codes."""
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-flow-refusal")
    flow = SimpleNamespace(
        id=flow_id, user_id=7, name="Identify MGI Allele IDs",
        execution_count=0, last_executed_at=None, flow_definition={},
        is_active=True, visibility="private", project_id=None, shared_at=None,
    )
    db = _DummyDB(flow=flow)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    runtime_reports = []
    monkeypatch.setattr(
        chat,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )
    message = (
        "Flow cannot start. Steps 1 (Mouse Allele Identification) and 2 (Allele Extraction) "
        "need a PDF. Open Documents in the top navigation and load a paper into chat, "
        "then run the flow again."
    )
    codes = [
        {"step": 1, "reason_code": "document_required"},
        {"step": 2, "reason_code": "document_required"},
    ]

    async def _fake_execute_flow(**_kwargs):
        yield {"type": "FLOW_STARTED", "data": {"flow_id": str(flow_id), "flow_run_id": "run-refused"}}
        yield {
            "type": "FLOW_ERROR",
            "timestamp": "2026-09-17T11:19:10.971676+00:00",
            "details": {
                "reason": "flow_step_unavailable",
                "message": message,
                "unavailable_steps": [
                    {"step": 1, "agent_id": "ca_1", "agent_name": "Mouse Allele Identification",
                     "reason_code": "document_required"},
                    {"step": 2, "agent_id": "ca_2", "agent_name": "Allele Extraction",
                     "reason_code": "document_required"},
                ],
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "timestamp": "2026-09-17T11:19:10.972028+00:00",
            "data": {
                "flow_id": str(flow_id), "flow_name": flow.name, "flow_run_id": "run-refused",
                "document_id": None, "status": "failed", "failure_reason": message,
                "unavailable_step_reason_codes": codes,
            },
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _fake_execute_flow)
    response = asyncio.run(
        chat.execute_flow_endpoint(request=request, db=db, user={"sub": "auth-sub", "cognito:groups": []})
    )
    asyncio.run(_consume_stream(response))

    stored = [
        message_row
        for messages in calls["repository"].messages.values()
        for message_row in messages
    ]
    summary = next(row for row in stored if row.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE)
    assert summary.payload_json["status"] == "failed"
    assert summary.payload_json["document_id"] is None
    assert summary.payload_json["failure_reason"] == message
    assert summary.payload_json["unavailable_step_reason_codes"] == codes
    diagnostic = next(row for row in stored if row.message_type == "flow_diagnostic")
    assert [step["reason_code"] for step in diagnostic.payload_json["details"]["unavailable_steps"]] == [
        "document_required", "document_required",
    ]
    # The Sentry failure type still comes from details.reason.
    assert [kwargs["tags"]["flow_failure_type"] for _exc, kwargs in runtime_reports] == [
        "flow_step_unavailable",
    ]


def test_flow_summary_row_marks_new_records_without_step_codes():
    """New summaries store [] so legacy rows (key absent) stay distinguishable."""
    row = chat._build_execute_flow_summary_row(
        flow_id="flow-1", flow_name="Flow", flow_run_id="run-1", session_id="s1",
        document_id="doc-1", status="completed", trace_id="trace-1",
        final_user_output="done", failure_reason=None, assistant_message="memory",
        run_started_event=None,
        terminal_events=[{"type": "FLOW_FINISHED", "status": "completed", "flow_run_id": "run-1"}],
    )
    assert row.payload_json["unavailable_step_reason_codes"] == []


@pytest.mark.parametrize("active", [None, {"filename": "wrong.pdf"}, {"filename": "8447967_J393047.pdf"}])
def test_flow_name_comes_from_owned_requested_document(monkeypatch, active):
    flow_id, document_id = uuid4(), uuid4()
    flow = SimpleNamespace(id=flow_id, user_id=7, is_active=True, visibility="private", project_id=None, shared_at=None, name="Flow A", execution_count=0, last_executed_at=None, flow_definition={})
    db = _DummyDB(flow=flow)
    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: active))
    def owned(actual_db, actual_id, owner):
        assert actual_db is db and actual_id == document_id and owner == 7
        return SimpleNamespace(filename="8447967_J393047.pdf")
    monkeypatch.setattr(chat, "exclude_benchmark_document", lambda *args: None)
    monkeypatch.setattr(chat, "require_owned_document", owned)
    captured = {}
    async def run(**kwargs):
        captured.update(kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "a" * 32}}
    _patch_chat_impl(monkeypatch, "execute_flow", run)
    response = asyncio.run(chat.execute_flow_endpoint(request=chat.ExecuteFlowRequest(flow_id=flow_id, session_id="filename-test", document_id=document_id), db=db, user={"sub": "auth-sub", "cognito:groups": []}))
    asyncio.run(_consume_stream(response))
    assert captured["document_name"] == "8447967_J393047.pdf"


@pytest.mark.parametrize("status", [403, 404])
def test_flow_rejects_unavailable_document_before_stream(monkeypatch, status):
    from fastapi import HTTPException
    flow_id = uuid4()
    flow = SimpleNamespace(id=flow_id, user_id=7, is_active=True, visibility="private", project_id=None, shared_at=None, name="Flow", flow_definition={})
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    def reject(*args):
        raise HTTPException(status_code=status, detail="unavailable")
    monkeypatch.setattr(chat, "exclude_benchmark_document", lambda *args: None)
    monkeypatch.setattr(chat, "require_owned_document", reject)
    with pytest.raises(HTTPException) as caught:
        asyncio.run(chat.execute_flow_endpoint(request=chat.ExecuteFlowRequest(flow_id=flow_id, session_id="deny", document_id=uuid4()), db=_DummyDB(flow=flow), user={"sub": "auth-sub", "cognito:groups": []}))
    assert caught.value.status_code == status and not calls["register"]


@pytest.mark.parametrize("status", ["review_pending", "review_exhausted", "interrupted"])
def test_execute_flow_persists_review_stop_without_reporting_server_failure(monkeypatch, status):
    flow_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow_id, session_id="session-review-stop")
    flow = SimpleNamespace(id=flow_id, user_id=7, is_active=True, visibility="private",
        project_id=None, shared_at=None, name="Review fixture", execution_count=0,
        last_executed_at=None, flow_definition={})
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    reports = []
    monkeypatch.setattr(chat, "report_runtime_exception", lambda *args, **kwargs: reports.append(kwargs))

    async def execute(**kwargs):
        yield {"type": "FLOW_FINISHED", "data": {"status": status,
            "flow_id": str(flow_id), "flow_name": flow.name, "flow_run_id": "stopped-run",
            "review_reason": "PRIVATE_review_reason", "review_details": {"episode_id": "exact"},
            "output_status": "none", "total_evidence_records": 0}}
    _patch_chat_impl(monkeypatch, "execute_flow", execute)
    response = asyncio.run(chat.execute_flow_endpoint(request=request, db=_DummyDB(flow=flow),
        user={"sub": "auth-sub", "cognito:groups": []}))
    events = asyncio.run(_consume_stream(response))
    terminal = next(event for event in events if event["type"] == "FLOW_FINISHED")
    assert terminal["status"] == status and terminal["review_reason"] == "PRIVATE_review_reason"
    assert not any(event["type"] == "RUN_ERROR" for event in events)
    assert reports == []
    summaries = [message for messages in calls["repository"].messages.values() for message in messages
                 if message.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE]
    assert len(summaries) == 1
    assert summaries[0].payload_json["status"] == status
    assert "No final user-visible output was emitted." not in summaries[0].content
    assert "Reason: PRIVATE_review_reason" in summaries[0].content


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["review_stop", "provider_exception", "user_stop", "runner_error"])
async def test_incomplete_review_publishes_saved_source_to_flow_card(monkeypatch, failure):
    from src.lib.flows import executor
    from src.lib.validation_review.admission import ReviewStopped
    from tests.unit.lib.flows.test_executor import (
        _agent_node,
        _make_flow,
        _make_flow_execution_state,
        _task_input_node,
    )

    flow = _make_flow([_task_input_node(), _agent_node("extract", "fixture")])
    flow.user_id = 7
    flow.visibility = "private"
    flow.is_active = True
    flow.execution_count = 0
    document_id = uuid4()
    request = chat.ExecuteFlowRequest(flow_id=flow.id, session_id="saved-source", document_id=document_id)
    monkeypatch.setattr(chat, "exclude_benchmark_document", lambda *_: None)
    calls = _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    reports = []
    monkeypatch.setattr(chat, "report_runtime_exception", lambda exc, **kw: reports.append(exc))
    monkeypatch.setattr(
        executor.DocumentContext,
        "fetch",
        AsyncMock(return_value=SimpleNamespace(section_count=lambda: 1)),
    )
    state = _make_flow_execution_state(ordered_tool_names=["extract"])
    supervisor = SimpleNamespace(_flow_execution_state=state, _flow_unavailable_steps=[])
    monkeypatch.setattr(executor, "create_flow_supervisor", lambda **kw: supervisor)
    monkeypatch.setattr(executor, "build_flow_prompt", lambda *args: "Run the fixture.")

    record = SimpleNamespace(
        extraction_result_id="first-pass",
        adapter_key="fixture",
        agent_key="extract",
        candidate_count=1,
        trace_id=None,
    )

    async def run(**kwargs):
        state["pending_review"] = SimpleNamespace(
            record=record,
            step_id="extract",
            reference=lambda _: {"episode_id": "episode"},
        )
        if failure == "user_stop":
            _patch_chat_impl(monkeypatch, "check_cancel_signal", AsyncMock(return_value=True))
            yield {"type": "TOOL_START", "details": {"toolName": "extract"}}
        elif failure == "provider_exception":
            raise _sdk_wrapped_provider_error("server_error", "server_error")
        elif failure == "runner_error":
            yield {"type": "RUN_ERROR", "data": {"message": "Review failed."}}
        else:
            raise ReviewStopped("cancelled")

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", run)
    response = await chat.execute_flow_endpoint(
        request=request,
        db=_DummyDB(flow),
        user={"sub": "auth-sub", "cognito:groups": []},
    )
    events = await _consume_stream(response)
    (finished,) = [event for event in events if event["type"] == "FLOW_FINISHED"]
    assert finished["status"] == ("interrupted" if failure == "review_stop" else "failed")
    assert finished.get("review_reason") or finished["failure_reason"]
    assert finished["document_id"] == str(document_id)
    assert finished["origin_session_id"] == request.session_id
    assert finished["adapter_keys"] == ["fixture"]
    assert finished["extraction_result_ids"] == ["first-pass"]
    (ref,) = finished["extraction_result_refs"]
    assert ref["result_ref"] == finished["review_details"]["result_ref"] == "extraction-result:first-pass"
    assert ref["candidate_count"] == 1
    assert not any(event["type"] == "CURATION_HANDOFF_READY" for event in events)
    assert len(reports) == int(failure in {"provider_exception", "runner_error"})
    (summary,) = [
        msg.payload_json
        for msg in calls["repository"].messages[("auth-sub", request.session_id)]
        if msg.message_type == chat.FLOW_SUMMARY_MESSAGE_TYPE
    ]
    assert _PROVIDER_REFUSAL_SENTINEL not in json.dumps(events)
    assert finished in summary[chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY]
    assert summary["flow_run_id"] == finished["flow_run_id"]


def test_flow_summary_row_persists_and_serializes_handoff_only_completion():
    row = chat._build_execute_flow_summary_row(
        flow_id="flow-handoff",
        flow_name="Handoff Only Flow",
        flow_run_id="run-handoff",
        session_id="session-handoff",
        document_id="doc-1",
        status="completed",
        trace_id="trace-handoff",
        final_user_output=None,
        failure_reason=None,
        assistant_message="Flow summary",
        run_started_event=None,
        terminal_events=[
            {
                "type": "CURATION_HANDOFF_READY",
                "details": {
                    "review_session_ids": ["review-session-1"],
                    "adapter_keys": ["gene"],
                    "document_id": "doc-1",
                },
            },
            {
                "type": "FLOW_FINISHED",
                "status": "completed",
                "review_session_ids": ["review-session-1"],
            },
        ],
    )

    assert row.content == "Prepared 1 curation review session."
    assert "curation_handoff" not in row.payload_json

    persisted_record = SimpleNamespace(
        message_id="msg-handoff",
        session_id="session-handoff",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id="turn-handoff",
        role="flow",
        message_type=chat.FLOW_SUMMARY_MESSAGE_TYPE,
        content=row.content,
        payload_json=row.payload_json,
        trace_id="trace-handoff",
        created_at=datetime(2026, 4, 20, tzinfo=timezone.utc),
    )

    serialized = chat._serialize_message(persisted_record)
    assert serialized.payload_json["curation_handoff"] == {
        "review_session_ids": ["review-session-1"],
        "adapter_keys": ["gene"],
        "document_id": "doc-1",
    }
    assert chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY not in serialized.payload_json


def test_flow_summary_row_omits_curation_handoff_when_review_session_ids_empty_or_missing_details():
    row = chat._build_execute_flow_summary_row(
        flow_id="flow-empty-handoff",
        flow_name="Empty Handoff Flow",
        flow_run_id="run-empty-handoff",
        session_id="session-empty-handoff",
        document_id="doc-1",
        status="completed",
        trace_id="trace-empty-handoff",
        final_user_output=None,
        failure_reason=None,
        assistant_message="Flow summary",
        run_started_event=None,
        terminal_events=[
            {
                "type": "CURATION_HANDOFF_READY",
                "details": {
                    "review_session_ids": [],
                    "adapter_keys": ["gene"],
                    "document_id": "doc-1",
                },
            },
            {
                "type": "FLOW_FINISHED",
                "status": "completed",
                "review_session_ids": [],
            },
        ],
    )

    assert "curation_handoff" not in row.payload_json
    assert row.content == "No final user-visible output was emitted."
    assert chat._history_curation_handoff(
        [{"type": "CURATION_HANDOFF_READY", "review_session_ids": ["top-level-only"]}]
    ) is None


def test_execute_flow_endpoint_rejects_incomplete_turn_without_document_binding(monkeypatch):
    flow_id = uuid4()
    doc_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id="session-legacy-incomplete",
        turn_id="turn-legacy-incomplete",
        document_id=doc_id,
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True,
        visibility="private",
        project_id=None,
        shared_at=None,
        name="Legacy Retry Flow",
        execution_count=1,
        last_executed_at=datetime(2026, 2, 26, 0, 0, tzinfo=timezone.utc),
        flow_definition={},
    )
    db = _DummyDB(flow=flow)

    _patch_stream_dependencies(monkeypatch, cancel_requested=False)
    _patch_chat_impl(
        monkeypatch,
        "require_owned_document",
        lambda *_args, **_kwargs: SimpleNamespace(id=doc_id, filename="paper.pdf"),
    )
    repository, _completion_db = _patch_durable_history(monkeypatch)
    repository.get_or_create_session(
        session_id="session-legacy-incomplete",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
    )
    # Pre-upgrade incomplete user turn lacking `_execute_flow_runtime_state.document_id`.
    repository.append_message(
        session_id="session-legacy-incomplete",
        user_auth_sub="auth-sub",
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        role="user",
        content="Run flow 'Legacy Retry Flow'",
        turn_id="turn-legacy-incomplete",
        payload_json=chat._build_execute_flow_runtime_payload(
            None,
            flow_run_id="flow-run-legacy-incomplete",
            trace_id=None,
        ),
        created_at=datetime(2026, 2, 26, 0, 0, tzinfo=timezone.utc),
    )

    with pytest.raises(chat.HTTPException) as exc_info:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc_info.value.status_code == 400
    assert "could not be verified" in exc_info.value.detail


def test_execute_flow_endpoint_rejects_active_reattach_without_document_binding(monkeypatch):
    flow_id = uuid4()
    session_id = "session-flow-active-reattach-legacy"
    turn_id = "turn-flow-active-reattach-legacy"
    doc_id = uuid4()
    request = chat.ExecuteFlowRequest(
        flow_id=flow_id,
        session_id=session_id,
        turn_id=turn_id,
        document_id=doc_id,
    )
    flow = SimpleNamespace(
        id=flow_id,
        user_id=7,
        is_active=True,
        visibility="private",
        project_id=None,
        shared_at=None,
        name="Active Reattach Flow",
        execution_count=1,
        last_executed_at=datetime(2026, 2, 26, 0, 0, tzinfo=timezone.utc),
        flow_definition={},
    )
    db = _DummyDB(flow=flow)
    run_id = f"curation_flow_run:{session_id}:{turn_id}"
    chat.executable_run_manager._runs[run_id] = ExecutableRun(
        run_id=run_id,
        kind="curation_flow_run",
        owner_user_id="auth-sub",
        session_id=session_id,
        turn_id=turn_id,
        flow_run_id="flow-run-active-legacy",
        events=[],
    )
    chat.executable_run_manager._active_session_run_ids[session_id] = run_id

    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=7)),
    )
    _patch_chat_impl(
        monkeypatch,
        "require_owned_document",
        lambda *_args, **_kwargs: SimpleNamespace(id=doc_id, filename="paper.pdf"),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(
            get_owned_turn_message_including_deleted=lambda **_kwargs: SimpleNamespace(
                payload_json=chat._build_execute_flow_runtime_payload(
                    None,
                    flow_run_id="flow-run-active-legacy",
                    trace_id=None,
                )
            )
        ),
    )

    with pytest.raises(chat.HTTPException) as exc_info:
        asyncio.run(
            chat.execute_flow_endpoint(
                request=request,
                db=db,
                user={"sub": "auth-sub", "cognito:groups": []},
                observer_recovery=True,
            )
        )

    assert exc_info.value.status_code == 400
    assert "could not be verified" in exc_info.value.detail


@pytest.mark.parametrize(
    ("status", "failure_reason", "expected_phrase", "expected_reason"),
    [
        (
            "review_pending",
            "reviewer_stalled",
            "validation review is pending",
            "Reason: reviewer_stalled",
        ),
        (
            "review_pending",
            None,
            "validation review is pending",
            None,
        ),
        (
            "review_exhausted",
            "max_review_cycles_reached",
            "validation review limits",
            "Reason: max_review_cycles_reached",
        ),
        (
            "interrupted",
            "cancelled",
            "Any previously saved extraction and review history remains available",
            "Reason: cancelled",
        ),
        (
            "interrupted",
            None,
            "Any previously saved extraction and review history remains available",
            None,
        ),
    ],
)
def test_review_stop_flow_summary_and_memory_message_explain_pause(
    status,
    failure_reason,
    expected_phrase,
    expected_reason,
):
    summary = chat._build_execute_flow_summary_content(
        status=status,
        final_user_output=None,
        failure_reason=failure_reason,
    )
    memory_message = chat._build_flow_memory_assistant_message(
        flow_name="Gene Flow",
        flow_id="flow-1",
        flow_run_id="run-1",
        session_id="session-1",
        document_id="doc-1",
        status=status,
        trace_id="trace-1",
        final_user_output=None,
        agents_used=["gene_extractor"],
        extraction_result_refs=[],
        review_session_ids=[],
        adapter_keys=["gene"],
        domain_warning_count=0,
        file_outputs=[],
        failure_reason=failure_reason,
    )

    for text in (summary, memory_message):
        assert "No final user-visible output was emitted." not in text
        assert expected_phrase in text
        if status == "interrupted":
            assert "Saved extraction and review history are retained" not in text
        if expected_reason is not None:
            assert expected_reason in text
        else:
            assert "Reason:" not in text

