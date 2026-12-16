"""Unit tests for /api/chat/stream endpoint lifecycle handling."""
from unittest.mock import AsyncMock, Mock

import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import ANY
from uuid import uuid4

from fastapi.responses import StreamingResponse
from sqlalchemy.exc import OperationalError
import pytest

from src.api import chat, chat_common, chat_stream
from src.api.chat_common import _persist_completed_chat_stream_turn
from src.lib import http_errors
from src.lib.curation_workspace import extraction_results as extraction_results_module
from src.lib.executable_runs import ExecutableRun
from src.lib.flows.outcome import FlowRunOutcome
from src.lib.observability import sentry
from src.lib.openai_agents.evidence_summary import build_evidence_record_id
from tests.chat_api_test_support import patch_chat_impl_for


_CHAT_IMPLEMENTATION_MODULES = (chat_common, chat_stream)
_patch_chat_impl = patch_chat_impl_for(_CHAT_IMPLEMENTATION_MODULES)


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


def _expected_evidence_record() -> dict[str, object]:
    record = {
        "entity": "crumb",
        "verified_quote": "Crumb is essential for maintaining epithelial polarity.",
        "page": 4,
        "section": "Results",
        "subsection": "Gene Expression Analysis",
        "chunk_id": "abc123",
        "figure_reference": "Figure 2A",
    }
    record["evidence_record_id"] = build_evidence_record_id(evidence_record=record)
    return record


def _db_stub(*, commits: list[str] | None = None, rollbacks: list[str] | None = None):
    return SimpleNamespace(
        commit=lambda: commits.append("commit") if commits is not None else None,
        rollback=lambda: rollbacks.append("rollback") if rollbacks is not None else None,
    )


def _assistant_record(
    *,
    session_id: str,
    turn_id: str,
    content: str,
    trace_id: str | None = None,
    payload_json=None,
):
    return chat.ChatMessageRecord(
        message_id=uuid4(),
        session_id=session_id,
        chat_kind=chat.ASSISTANT_CHAT_KIND,
        turn_id=turn_id,
        role="assistant",
        message_type="text",
        content=content,
        payload_json=payload_json,
        trace_id=trace_id,
        created_at=datetime.now(timezone.utc),
    )


@pytest.fixture(autouse=True)
def _stub_stream_turn_persistence(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()

    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(list_recent_messages=lambda **_kwargs: []),
    )
    _patch_chat_impl(
        monkeypatch,
        "provision_user_async",
        AsyncMock(side_effect=lambda principal: SimpleNamespace(id=7, auth_sub=principal.raw_claims.get('sub'))),
    )
    def _stub_resolve_active_document(*, repository, user_id):
        payload = chat_common.document_state.get_document(user_id)
        if not isinstance(payload, dict) or not payload.get("id"):
            return None, None
        return payload["id"], chat_common._build_active_document(payload)

    _patch_chat_impl(
        monkeypatch,
        "_resolve_session_create_active_document",
        _stub_resolve_active_document,
    )
    _patch_chat_impl(
        monkeypatch,
        "_backfill_chat_session_generated_title",
        lambda *_args, **_kwargs: None,
    )

    def _prepare(
        *,
        repository,
        db,
        session_id: str,
        user_id: str,
        user_message: str,
        requested_turn_id: str | None,
        active_document_id,
        **_kwargs,
    ):
        return chat.PreparedChatStreamTurn(
            turn_id=requested_turn_id or "generated-turn",
            effective_user_message=user_message,
            route=chat.ResolvedChatRoute(mode="automatic"),
            user_turn_created=True,
        )

    def _finalize(
        *,
        session_id: str,
        user_id: str,
        turn_id: str,
        user_message: str,
        assistant_message: str,
        trace_id: str | None,
        extraction_candidates,
        persisted_extraction_refs=None,
        document_id: str | None = None,
        flow_terminal_events=None,
        validation_review=None,
        evidence_records=None,
        evidence_curation_metadata=None,
        pending_supplements=None,
        failure_message=None,
        failure_state="turn_failed",
    ):
        chat._persist_extraction_candidates(
            candidates=extraction_candidates,
            document_id=document_id,
            user_id=user_id,
            session_id=session_id,
            trace_id=trace_id,
            source_kind=chat.CurationExtractionSourceKind.CHAT,
            pending_supplements=pending_supplements,
        )
        return _assistant_record(
            session_id=session_id,
            turn_id=turn_id,
            content=assistant_message,
            trace_id=trace_id,
        )

    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", _prepare)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _finalize)
    yield
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()


@pytest.mark.parametrize("review_stop", [False, True])
def test_chat_stream_endpoint_cleans_up_after_stream_is_consumed(monkeypatch, review_stop):
    calls = {"register": [], "unregister": [], "clear": []}

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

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

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-123"}}
        if review_stop:
            from src.lib.validation_review.stops import ReviewInterrupted
            raise ReviewInterrupted("Curator stopped validation review")
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-chat-stream"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    assert isinstance(response, StreamingResponse)

    events = asyncio.run(_consume_stream(response))
    assert [event["type"] for event in events] == ["RUN_STARTED", "turn_interrupted" if review_stop else "turn_completed"]
    if review_stop:
        assert "review was stopped" in events[-1]["message"]
        assert "unexpected" not in str(events) and "SUPERVISOR_ERROR" not in str(events)

    assert calls["register"] == [("session-chat-stream", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-chat-stream", "auth-sub", ANY)]
    assert calls["clear"] == ["session-chat-stream"]
    assert "session-chat-stream" not in chat._LOCAL_CANCEL_EVENTS
    assert "session-chat-stream" not in chat._LOCAL_SESSION_OWNERS


def test_chat_stream_endpoint_binds_prior_flow_refs_and_preserves_unbounded_message(
    monkeypatch,
):
    flow_id = uuid4()
    result_id = uuid4()
    flow = SimpleNamespace(id=flow_id, name="Paper Review")
    message = "For MOD:619738, assess GO:0005515. " + ("x" * 2500)
    captured = {}
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    first_turn_outcome = FlowRunOutcome()
    first_turn_outcome.observe(
        {
            "type": "FLOW_FINISHED",
            "status": "completed",
            "flow_id": str(flow_id),
            "flow_run_id": "flow-run-prior",
            "document_id": None,
            "extraction_result_refs": [
                {
                    "result_ref": f"extraction-result:{result_id}",
                    "extraction_result_id": str(result_id),
                }
            ],
        }
    )
    prior_assistant = _assistant_record(
        session_id="session-flow",
        turn_id="turn-prior",
        content="prior flow answer",
        payload_json={
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY: (
                first_turn_outcome.events_for_persistence()
            )
        },
    )
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(
            list_recent_messages=lambda **_kwargs: [prior_assistant]
        ),
    )

    async def _register(*_args, **_kwargs):
        return True

    async def _noop(*_args, **_kwargs):
        return None

    async def _not_cancelled(*_args, **_kwargs):
        return False

    _patch_chat_impl(monkeypatch, "register_active_stream", _register)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _noop)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _noop)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _not_cancelled)
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: chat.PreparedChatStreamTurn(
            turn_id="turn-flow",
            effective_user_message=message,
            route=chat.ResolvedChatRoute(
                mode="flow",
                target_id=str(flow_id),
                target_display_name="Paper Review",
                flow_run_id="flow-run-1",
            ),
            user_turn_created=True,
        ),
    )

    async def _execute_flow(**kwargs):
        captured.update(kwargs)
        yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "flow answer"}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {"status": "completed", "extraction_result_refs": []},
        }

    _patch_chat_impl(monkeypatch, "execute_flow", _execute_flow)
    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message=message,
                session_id="session-flow",
                turn_id="turn-flow",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            db=SimpleNamespace(get=lambda _model, _id: flow, rollback=lambda: None),
        )
    )
    events = asyncio.run(_consume_stream(response))
    assert captured["user_query"] == message
    assert captured["flow_run_id"] == "flow-run-1"
    assert captured["inspection_context"] == chat_common.PreferredFlowInspectionContext(
        flow_id=str(flow_id),
        flow_run_id="flow-run-prior",
        document_id=None,
        result_refs=(f"extraction-result:{result_id}",),
    )
    assert any(event["type"] == "CHAT_OUTPUT_READY" for event in events)
    assert events[-1]["type"] == "turn_completed"


def test_chat_stream_endpoint_releases_claim_after_flow_context_failure(monkeypatch):
    flow_id = uuid4()
    flow = SimpleNamespace(id=flow_id, name="Paper Review")
    context_attempts = 0
    unregister_calls = []
    reported_errors = []

    def _report_runtime_exception(exc, **kwargs):
        reported_errors.append((exc, kwargs))
        return True

    monkeypatch.setattr(
        http_errors,
        "report_runtime_exception",
        _report_runtime_exception,
    )

    def _list_recent_messages(**_kwargs):
        nonlocal context_attempts
        context_attempts += 1
        if context_attempts == 1:
            raise RuntimeError("sensitive repository failure")
        return []

    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(list_recent_messages=_list_recent_messages),
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: chat.PreparedChatStreamTurn(
            turn_id="turn-flow-context",
            effective_user_message="inspect the prior results",
            route=chat.ResolvedChatRoute(
                mode="flow",
                target_id=str(flow_id),
                target_display_name="Paper Review",
                flow_run_id="flow-run-context",
            ),
            user_turn_created=True,
        ),
    )

    async def _register(*_args, **_kwargs):
        return True

    async def _unregister(*args, **kwargs):
        unregister_calls.append((args, kwargs))

    async def _noop(*_args, **_kwargs):
        return None

    async def _not_cancelled(*_args, **_kwargs):
        return False

    async def _execute_flow(**_kwargs):
        yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "flow answer"}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {"status": "completed", "extraction_result_refs": []},
        }

    _patch_chat_impl(monkeypatch, "register_active_stream", _register)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _noop)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _not_cancelled)
    _patch_chat_impl(monkeypatch, "execute_flow", _execute_flow)
    db = SimpleNamespace(
        get=lambda _model, _id: flow,
        commit=lambda: None,
        rollback=lambda: None,
    )

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=chat.ChatMessage(
                    message="inspect the prior results",
                    session_id="session-flow-context",
                    turn_id="turn-flow-context",
                ),
                user={"sub": "auth-sub", "cognito:groups": []},
                db=db,
            )
        )

    assert exc.value.status_code == 500
    assert exc.value.detail == "Failed to process chat request"
    assert "sensitive repository failure" not in str(exc.value.detail)
    assert "session-flow-context" not in chat._LOCAL_SESSION_OWNERS
    assert len(reported_errors) == 1
    reported_error = reported_errors[0][0]
    assert isinstance(
        reported_error,
        chat_stream._PreferredFlowContextResolutionError,
    )
    assert "RuntimeError" in str(reported_error)
    assert "sensitive repository failure" not in str(reported_error)
    assert reported_error.__context__ is None
    assert reported_error.__cause__ is None

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="inspect the prior results",
                session_id="session-flow-context",
                turn_id="turn-flow-context",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            db=db,
        )
    )
    events = asyncio.run(_consume_stream(response))

    assert context_attempts == 2
    assert events[-1]["type"] == "turn_completed"
    assert len(unregister_calls) == 2
    assert "session-flow-context" not in chat._LOCAL_SESSION_OWNERS


def test_chat_stream_endpoint_keeps_sentry_transaction_open_for_stream(monkeypatch):
    calls = []

    class FakeTransaction:
        def set_data(self, key, value):
            calls.append(("data", key, value))

        def set_status(self, status):
            calls.append(("status", status))

    class FakeTransactionContext:
        def __enter__(self):
            calls.append(("enter", None))
            return FakeTransaction()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type))

    def _fake_transaction(**kwargs):
        calls.append(("transaction", kwargs))
        return FakeTransactionContext()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-sentry", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})
    _patch_chat_impl(monkeypatch, "gen_ai_workflow_transaction", _fake_transaction)
    identifier_calls = []
    _patch_chat_impl(
        monkeypatch,
        "set_sentry_transaction_identifiers",
        lambda **kwargs: identifier_calls.append(kwargs),
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-sentry-stream"}}
        yield {
            "type": "SPECIALIST_ERROR",
            "details": {
                "specialist": "Gene Extraction",
                "reason": "domain_validator_dispatch_error",
                "fatal": False,
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "stream complete"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="What genes are involved?",
                session_id="session-sentry-stream",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "SPECIALIST_ERROR",
        "turn_completed",
    ]
    assert calls[0] == (
        "transaction",
        {
            "name": "/api/chat/stream",
            "workflow": "assistant_chat_stream",
            "conversation_id": "session-sentry-stream",
            "document_id": "doc-sentry",
            "document_present": True,
            "input_preview": "What genes are involved?",
        },
    )
    assert (
        "data",
        "ai_curation.trace.id_hash",
        sentry._hash_identifier("trace-sentry-stream"),
    ) in calls
    assert ("data", "ai_curation.validation.status", "warning") in calls
    assert ("data", "ai_curation.error.event_count", 1) in calls
    assert ("data", "ai_curation.finalization.status", "completed_with_warnings") in calls
    assert ("data", "ai_curation.agent.output", "stream complete") in calls
    assert ("status", "ok") in calls
    assert calls[-1] == ("exit", None)
    assert identifier_calls == [
        {"session_id": "session-sentry-stream"},
        {"document_id": "doc-sentry"},
        {"session_id": "session-sentry-stream", "document_id": "doc-sentry"},
        {"trace_id": "trace-sentry-stream"},
    ]


def test_chat_stream_endpoint_sanitizes_prepare_turn_validation_error(monkeypatch, caplog):
    calls = {"register": [], "unregister": [], "clear": []}

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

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

    def _raise_prepare(**_kwargs):
        raise ValueError("stream turn invalid because hidden detail leaked")

    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", _raise_prepare)
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=chat.ChatMessage(message="hello", session_id="session-stream-invalid"),
                user={"sub": "auth-sub", "cognito:groups": []},
                db=_db_stub(rollbacks=[]),
            )
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid chat request"
    assert "stream turn invalid because hidden detail leaked" in caplog.text
    assert calls["register"] == [("session-stream-invalid", "auth-sub", ANY)]
    assert calls["unregister"] == [("session-stream-invalid", "auth-sub", ANY)]
    assert calls["clear"] == ["session-stream-invalid"]


@pytest.mark.parametrize("review_status", [None, {"pending_count": 1, "results": []}])
def test_chat_stream_endpoint_background_backfill_uses_final_assistant_aware_title(monkeypatch, review_status):
    captured_backfill_calls = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})
    _patch_chat_impl(
        monkeypatch,
        "_generate_title_from_turn",
        lambda *, user_message, assistant_message=None: (
            "assistant-aware-title" if assistant_message else "user-only-title"
        ),
    )
    _patch_chat_impl(
        monkeypatch,
        "_backfill_chat_session_generated_title",
        lambda session_id, user_id, preferred_generated_title=None: captured_backfill_calls.append(
            (session_id, user_id, preferred_generated_title)
        ),
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-123"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "assistant reply", "validation_review": review_status}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="Summarize the evidence",
                session_id="session-stream-title",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", *(["VALIDATION_REVIEW_STATUS"] if review_status else []), "turn_completed"]
    if review_status:
        assert events[1]["validation_review"] == review_status
    assert captured_backfill_calls == [
        ("session-stream-title", "auth-sub", "assistant-aware-title")
    ]


def test_chat_stream_endpoint_passes_model_overrides_to_runner(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    captured = {}

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**kwargs):
        captured.update(kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-stream", "model": "gpt-5.4-mini"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "stream complete"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="hello",
                session_id="session-stream-override",
                model="gpt-5.4-mini",
                specialist_model="gpt-5.4-mini",
                supervisor_temperature=0.0,
                specialist_temperature=0.0,
                supervisor_reasoning="minimal",
                specialist_reasoning="minimal",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))
    assert [event["type"] for event in events] == ["RUN_STARTED", "turn_completed"]
    assert captured["supervisor_model"] == "gpt-5.4-mini"
    assert captured["specialist_model"] == "gpt-5.4-mini"
    assert captured["supervisor_temperature"] == 0.0
    assert captured["specialist_temperature"] == 0.0
    assert captured["supervisor_reasoning"] == "minimal"
    assert captured["specialist_reasoning"] == "minimal"
    assert captured["context_messages"] == [{"role": "user", "content": "hello"}]


def test_chat_stream_endpoint_commits_the_turn_row_before_chat_review_can_run(monkeypatch):
    """A chat review reads its result's question from this turn's user row (v0.11.6 G2).

    The turn is prepared (chat session and user row written and committed) before
    the runner, the only path that builds a chat review, receives that session and turn.
    """
    calls = []
    for name, value in (("set_current_session_id", lambda _session_id: None),
                        ("set_current_user_id", lambda _user_id: None),
                        ("document_state", SimpleNamespace(get_document=lambda _uid: None)),
                        ("get_groups_from_provider_groups", lambda _groups: []),
                        ("get_supervisor_tool_agent_map", lambda _active_groups=None: {})):
        _patch_chat_impl(monkeypatch, name, value)

    async def _quiet(*_args, **_kwargs):
        return True

    async def _no_signal(_session_id):
        return False

    for name in ("register_active_stream", "unregister_active_stream", "clear_cancel_signal"):
        _patch_chat_impl(monkeypatch, name, _quiet)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _no_signal)

    def _prepare(*, session_id, requested_turn_id, user_message, **_kwargs):
        calls.append(("prepare", session_id, requested_turn_id))
        return chat.PreparedChatStreamTurn(turn_id=requested_turn_id, effective_user_message=user_message,
                                           route=chat.ResolvedChatRoute(mode="automatic"), user_turn_created=True)

    async def _run_agent_streamed(**kwargs):
        calls.append(("runner", kwargs["session_id"], kwargs["turn_id"], kwargs["inline_chat_persistence"]))
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", _prepare)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    response = asyncio.run(chat.chat_stream_endpoint(
        chat_message=chat.ChatMessage(message="What alleles were examined?", session_id="session-g2",
                                      turn_id="turn-g2"),
        user={"sub": "auth-sub", "cognito:groups": []},
    ))
    asyncio.run(_consume_stream(response))
    assert calls == [("prepare", "session-g2", "turn-g2"), ("runner", "session-g2", "turn-g2", True)]


def test_chat_stream_endpoint_leaves_model_overrides_unset_when_omitted(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    captured = {}

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**kwargs):
        captured.update(kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-stream-defaults"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "stream complete"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="hello",
                session_id="session-stream-defaults",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))
    assert [event["type"] for event in events] == ["RUN_STARTED", "turn_completed"]
    assert captured["supervisor_model"] is None
    assert captured["specialist_model"] is None
    assert captured["supervisor_temperature"] is None
    assert captured["specialist_temperature"] is None
    assert captured["supervisor_reasoning"] is None
    assert captured["specialist_reasoning"] is None
    assert captured["context_messages"] == [{"role": "user", "content": "hello"}]


def test_chat_stream_endpoint_rejects_same_user_when_session_already_active(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    existing_event = asyncio.Event()
    chat._LOCAL_SESSION_OWNERS["session-active-same-user"] = "auth-sub"
    chat._LOCAL_CANCEL_EVENTS["session-active-same-user"] = existing_event

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=chat.ChatMessage(message="hello", session_id="session-active-same-user"),
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 409
    assert chat._LOCAL_SESSION_OWNERS["session-active-same-user"] == "auth-sub"
    assert chat._LOCAL_CANCEL_EVENTS["session-active-same-user"] is existing_event


def test_chat_stream_endpoint_reattaches_to_active_same_turn_without_reclaiming(monkeypatch):
    session_id = "session-active-reattach"
    turn_id = "turn-active-reattach"
    run_id = f"assistant_chat_turn:{session_id}:{turn_id}"
    existing_event = asyncio.Event()
    chat._LOCAL_SESSION_OWNERS[session_id] = "auth-sub"
    chat._LOCAL_CANCEL_EVENTS[session_id] = existing_event
    chat.executable_run_manager._runs[run_id] = ExecutableRun(
        run_id=run_id,
        kind="assistant_chat_turn",
        owner_user_id="auth-sub",
        session_id=session_id,
        turn_id=turn_id,
        status="running",
        events=[
            chat._stream_event_sse(
                chat._stream_event_payload(
                    "RUN_STARTED",
                    session_id=session_id,
                    turn_id=turn_id,
                    trace_id="trace-active-reattach",
                )
            )
        ],
    )
    chat.executable_run_manager._active_session_run_ids[session_id] = run_id

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: (_ for _ in ()).throw(AssertionError("reattach should not resolve runner config")),
    )
    keepalive_calls = []
    _patch_chat_impl(
        monkeypatch,
        "get_chat_sse_keepalive_interval_seconds",
        lambda: keepalive_calls.append(True) or 17.0,
    )
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("reattach should not prepare a new turn")),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="hello",
                session_id=session_id,
                turn_id=turn_id,
            ),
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
            "trace_id": "trace-active-reattach",
        }
    ]
    assert chat._LOCAL_SESSION_OWNERS[session_id] == "auth-sub"
    assert chat._LOCAL_CANCEL_EVENTS[session_id] is existing_event
    assert keepalive_calls == [True]


def test_chat_stream_endpoint_persists_extraction_envelopes_after_success(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    persisted_requests = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_gene_expression_specialist": "gene-expression"},
    )
    monkeypatch.setattr(
        extraction_results_module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {"adapter_key": "gene_expression", "launchable": True},
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-123"}}
        yield {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "actor": "gene_expression_specialist",
                        "destination": "gene_expression",
                        "confidence": 0.9,
                        "reasoning": "done",
                        "items": [{"label": "notch"}],
                        "raw_mentions": [],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 1,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "actor": "gene_expression_specialist",
                        "destination": "gene_expression",
                        "confidence": 0.9,
                        "reasoning": "done",
                        "items": [{"label": "notch"}],
                        "raw_mentions": [],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 1,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(
        monkeypatch,
        "persist_extraction_results",
        lambda requests, **_kwargs: persisted_requests.extend(requests),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract findings", session_id="session-chat-persist"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", "TOOL_COMPLETE", "turn_completed"]
    assert len(persisted_requests) == 1
    persisted_request = persisted_requests[0]
    assert persisted_request.document_id == "doc-1"
    assert persisted_request.agent_key == "gene-expression"
    assert persisted_request.source_kind is chat.CurationExtractionSourceKind.CHAT
    assert persisted_request.origin_session_id == "session-chat-persist"
    assert persisted_request.trace_id == "trace-123"
    assert persisted_request.user_id == "auth-sub"
    assert persisted_request.candidate_count == 1
    assert persisted_request.adapter_key == "gene_expression"
    assert persisted_request.metadata["tool_name"] == "ask_gene_expression_specialist"
    assert persisted_request.metadata["envelope_destination"] == "gene_expression"


def test_chat_stream_endpoint_persists_internal_extraction_result_without_streaming_it(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    persisted_requests = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_gene_expression_specialist": "gene-expression"},
    )
    monkeypatch.setattr(
        extraction_results_module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {"adapter_key": "gene_expression", "launchable": True},
    )

    full_extraction_output = json.dumps(
        {
            "actor": "gene_expression_specialist",
            "destination": "gene_expression",
            "confidence": 0.9,
            "reasoning": "done",
            "items": [{"label": "notch"}],
            "raw_mentions": [],
            "exclusions": [],
            "ambiguities": [],
            "run_summary": {
                "candidate_count": 1,
                "kept_count": 1,
                "excluded_count": 0,
                "ambiguous_count": 0,
                "warnings": [],
            },
        }
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-456"}}
        yield {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {"tool_output": full_extraction_output},
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {
                "tool_output": "Validated domain envelope result for gene_expression."
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(
        monkeypatch,
        "persist_extraction_results",
        lambda requests, **_kwargs: persisted_requests.extend(requests),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract findings", session_id="session-chat-internal"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", "TOOL_COMPLETE", "turn_completed"]
    assert len(persisted_requests) == 1
    assert persisted_requests[0].origin_session_id == "session-chat-internal"
    assert persisted_requests[0].candidate_count == 1
    assert persisted_requests[0].metadata["tool_name"] == "ask_gene_expression_specialist"


@pytest.mark.parametrize(
    ("summary_failed", "reporting_fails"),
    [(False, False), (True, False), ("save_failed", False), ("save_failed", True), ("session_gone", False)],
)
def test_chat_stream_endpoint_does_not_repersist_inline_extraction_result(
    monkeypatch, caplog, summary_failed, reporting_fails,
):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    captured_finalize = {}
    captured_reports = []
    sensitive_detail = "private curator text SQL params password=secret-recovery-token"

    def _report(exc, **kwargs):
        captured_reports.append((exc, kwargs))
        if reporting_fails:
            raise RuntimeError("Sentry unavailable")
        return True

    monkeypatch.setattr(chat_stream, "report_runtime_exception", _report)

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {"ask_gene_expression_specialist": "gene-expression"})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-inline"}}
        yield {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {
                "toolName": "ask_gene_expression_specialist",
                "extraction_result_id": "11111111-1111-4111-8111-111111111111",
                "result_ref": "extraction-result:11111111-1111-4111-8111-111111111111",
            },
            "internal": {
                "canonical_payload": {
                    "envelope_id": "env-1",
                    "domain_pack_id": "gene",
                    "extracted_objects": [],
                }
            },
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {"tool_output": "Extraction result ready: gene"},
        }
        if summary_failed:
            yield {"type": "RUN_ERROR", "data": {"message": "Provider overloaded", "error_type": "ResponsesWebSocketError"}}
        else:
            yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    def _finalize(**kwargs):
        captured_finalize.update(kwargs)
        if summary_failed == "save_failed":
            raise RuntimeError(sensitive_detail)
        if summary_failed == "session_gone":
            raise chat_common.ChatHistorySessionNotFoundError(sensitive_detail)
        return _assistant_record(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            content=kwargs["assistant_message"],
            trace_id=kwargs["trace_id"],
        )

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _finalize)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract findings", session_id="session-inline"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    expected_terminal = "session_gone" if summary_failed == "session_gone" else (
        "turn_save_failed" if summary_failed == "save_failed" else "turn_failed" if summary_failed else "turn_completed"
    )
    assert events[-1]["type"] == expected_terminal
    if summary_failed == "save_failed":
        assert "could not be saved to chat history" in events[-1]["message"]
        assert events[-1]["error_type"] == "ResponsesWebSocketError"
        assert not any(event["type"] == "turn_completed" for event in events)
        assert len(captured_reports) == 1
        reported, metadata = captured_reports[0]
        assert str(reported) == "Chat partial-result recovery persistence failed"
        assert reported.__traceback__ is not None
        assert reported.__context__ is None
        assert reported.__cause__ is None
        assert metadata == {
            "component": "chat_stream",
            "operation": "partial_result_recovery_persistence_failed",
            "context": {"exception_type": "RuntimeError"},
        }
        companion_logs = [
            record for record in caplog.records
            if record.msg.startswith("Failed to preserve saved extraction access")
        ]
        assert len(companion_logs) == 1
        assert companion_logs[0].sentry_skip_event is True
        assert companion_logs[0].exc_info is None
    else:
        assert captured_reports == []
    assert sensitive_detail not in caplog.text + repr(captured_reports) + repr(events)
    if summary_failed == "session_gone":
        assert events[-1]["message"].startswith("Chat session is no longer available.")
    elif summary_failed is True:
        assert "Review & Curate" in events[-1]["message"]
        assert captured_finalize["failure_message"]
        assert "Extraction results were saved" in captured_finalize["assistant_message"]
    assert captured_finalize["extraction_candidates"] == []
    refs = captured_finalize["persisted_extraction_refs"]
    assert len(refs) == 1
    assert refs[0].result_ref == "extraction-result:11111111-1111-4111-8111-111111111111"


def test_chat_stream_endpoint_emits_evidence_summary_after_record_evidence(monkeypatch):
    span_id = "abc123:s0000:c0000-c0055:1234abcd"
    expected_record = {
        "entity": "crumb",
        "verified_quote": "Crumb is essential for maintaining epithelial polarity.",
        "page": 4,
        "section": "Results",
        "subsection": "Gene Expression Analysis",
        "chunk_id": "abc123",
        "document_id": "doc-123",
        "source_span_ids": [span_id],
        "source_fragments": [
            {
                "span_id": span_id,
                "chunk_id": "abc123",
                "document_id": "doc-123",
                "text": "Crumb is essential for maintaining epithelial polarity.",
                "char_start": 0,
                "char_end": 55,
                "text_hash": "1234abcd",
                "page": 4,
                "section": "Results",
                "subsection": "Gene Expression Analysis",
            }
        ],
        "figure_reference": "Figure 2A",
    }
    expected_record["evidence_record_id"] = build_evidence_record_id(evidence_record=expected_record)
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-evidence"}}
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "record_evidence"},
            "internal": {
                "tool_input": {
                    "entity": "crumb",
                    "span_ids": [span_id],
                },
                "tool_output": json.dumps(
                    {
                        "status": "verified",
                        "document_id": "doc-123",
                        "span_ids": [span_id],
                        "source_span_ids": [span_id],
                        "chunk_id": "abc123",
                        "verified_quote": "Crumb is essential for maintaining epithelial polarity.",
                        "page": 4,
                        "section": "Results",
                        "subsection": "Gene Expression Analysis",
                        "source_fragments": expected_record["source_fragments"],
                        "figure_reference": "Figure 2A",
                    }
                ),
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract verified evidence", session_id="session-chat-evidence"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TOOL_COMPLETE",
        "evidence_summary",
        "turn_completed",
    ]
    assert events[2]["evidence_records"] == [expected_record]


def _reviewable_result_events(extracted_objects):
    payload = {
        "domain_pack_id": "fixture.pack",
        "extracted_objects": extracted_objects,
    }
    return [
        {"type": "RUN_STARTED", "data": {"trace_id": "trace-reviewable"}},
        {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": "ask_fixture_specialist", "agent_key": "fixture_agent"},
            "internal": {
                "canonical_payload": payload,
                "tool_output": json.dumps(payload),
                "agent_key": "fixture_agent",
                "extraction_result_id": "11111111-1111-1111-1111-111111111111",
            },
        },
        {"type": "RUN_FINISHED", "data": {"response": "done"}},
    ]


def _stream_events(monkeypatch, runner_events, *, launchable=True):
    monkeypatch.setattr(
        chat_common,
        "get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "fixture_adapter", "launchable": launchable},
    )
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        for event in runner_events:
            yield event

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Assess this paper", session_id="session-review"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    return asyncio.run(_consume_stream(response))


def test_reviewable_result_without_evidence_still_offers_review_and_curate(monkeypatch):
    events = _stream_events(
        monkeypatch,
        _reviewable_result_events([{"object_type": "tag", "payload": {"absent": True}}]),
    )

    summaries = [event for event in events if event["type"] == "evidence_summary"]
    assert len(summaries) == 1
    assert summaries[0]["evidence_records"] == []
    assert summaries[0]["curation_supported"] is True
    assert summaries[0]["curation_adapter_key"] == "fixture_adapter"


def test_empty_extraction_does_not_offer_review_and_curate(monkeypatch):
    events = _stream_events(monkeypatch, _reviewable_result_events([]))

    assert not [event for event in events if event["type"] == "evidence_summary"]


def test_result_from_a_non_launchable_agent_does_not_offer_review_and_curate(monkeypatch):
    events = _stream_events(
        monkeypatch,
        _reviewable_result_events([{"object_type": "tag", "payload": {"absent": True}}]),
        launchable=False,
    )

    assert not [event for event in events if event["type"] == "evidence_summary"]


def test_chat_stream_endpoint_uses_runner_emitted_evidence_summary(monkeypatch):
    expected_record = _expected_evidence_record()
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {"ask_gene_extractor_specialist": "gene_extractor"})
    _patch_chat_impl(
        monkeypatch,
        "get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True}
        if agent_key == "gene_extractor"
        else None,
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-evidence-runner-summary"}}
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "record_evidence"},
            "internal": {
                "tool_input": {
                    "entity": "crumb",
                    "chunk_id": "abc123",
                    "claimed_quote": "Crumb is essential for maintaining epithelial polarity.",
                },
                "tool_output": json.dumps(
                    {
                        "status": "verified",
                        "verified_quote": "Crumb is essential for maintaining epithelial polarity.",
                        "page": 4,
                        "section": "Results",
                        "subsection": "Gene Expression Analysis",
                        "figure_reference": "Figure 2A",
                    }
                ),
            },
        }
        yield {
            "type": "evidence_summary",
            "timestamp": "2026-03-28T12:00:00Z",
            "tool_name": "ask_gene_extractor_specialist",
            "evidence_records": [expected_record],
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract verified evidence", session_id="session-chat-evidence-runner"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TOOL_COMPLETE",
        "evidence_summary",
        "turn_completed",
    ]
    assert sum(1 for event in events if event.get("type") == "evidence_summary") == 1
    evidence_summary_event = next(
        (event for event in events if event.get("type") == "evidence_summary"),
        None
    )
    assert evidence_summary_event is not None
    assert evidence_summary_event["evidence_records"] == [expected_record]
    assert evidence_summary_event["curation_supported"] is True
    assert evidence_summary_event["curation_agent_key"] == "gene_extractor"
    assert evidence_summary_event["curation_adapter_key"] == "gene"


def test_chat_stream_endpoint_flattens_details_evidence_summary(monkeypatch):
    expected_record = _expected_evidence_record()
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-evidence-legacy-summary"}}
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "record_evidence"},
            "internal": {
                "tool_input": {
                    "entity": "crumb",
                    "chunk_id": "abc123",
                    "claimed_quote": "Crumb is essential for maintaining epithelial polarity.",
                },
                "tool_output": json.dumps(
                    {
                        "status": "verified",
                        "verified_quote": "Crumb is essential for maintaining epithelial polarity.",
                        "page": 4,
                        "section": "Results",
                        "subsection": "Gene Expression Analysis",
                        "figure_reference": "Figure 2A",
                    }
                ),
            },
        }
        yield {
            "type": "evidence_summary",
            "timestamp": "2026-03-28T12:00:00Z",
            "details": {
                "evidence_records": [expected_record],
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="legacy evidence summary", session_id="session-chat-evidence-legacy"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "RUN_STARTED",
        "TOOL_COMPLETE",
        "evidence_summary",
        "turn_completed",
    ]

    evidence_summary_event = next(
        (event for event in events if event.get("type") == "evidence_summary"),
        None
    )
    assert evidence_summary_event is not None
    assert evidence_summary_event["evidence_records"] == [expected_record]


def test_chat_stream_endpoint_infers_scope_for_scope_free_extraction_envelopes(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    persisted_requests = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_gene_extractor_specialist": "gene_extractor"},
    )
    monkeypatch.setattr(
        extraction_results_module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {"adapter_key": "gene", "launchable": True},
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-456"}}
        yield {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": "ask_gene_extractor_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "genes": [{"mention": "tinman"}],
                        "items": [{"label": "tinman"}],
                        "raw_mentions": [{"mention": "tinman", "evidence": []}],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 4,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_gene_extractor_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "genes": [{"mention": "tinman"}],
                        "items": [{"label": "tinman"}],
                        "raw_mentions": [{"mention": "tinman", "evidence": []}],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 4,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(
        monkeypatch,
        "persist_extraction_results",
        lambda requests, **_kwargs: persisted_requests.extend(requests),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract focus genes", session_id="session-chat-infer"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", "TOOL_COMPLETE", "turn_completed"]
    assert len(persisted_requests) == 1
    persisted_request = persisted_requests[0]
    assert persisted_request.agent_key == "gene_extractor"
    assert persisted_request.adapter_key == "gene"


def test_chat_stream_endpoint_emits_turn_failed_when_completion_side_effect_persistence_fails(monkeypatch, caplog):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_gene_expression_specialist": "gene-expression"},
    )
    monkeypatch.setattr(
        extraction_results_module,
        "_get_agent_curation_metadata",
        lambda _agent_key: {"adapter_key": "gene_expression", "launchable": True},
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-123"}}
        yield {
            "type": chat_common.INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "actor": "gene_expression_specialist",
                        "destination": "gene_expression",
                        "confidence": 0.9,
                        "reasoning": "done",
                        "items": [{"label": "notch"}],
                        "raw_mentions": [],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 1,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "ask_gene_expression_specialist"},
            "internal": {
                "tool_output": json.dumps(
                    {
                        "actor": "gene_expression_specialist",
                        "destination": "gene_expression",
                        "confidence": 0.9,
                        "reasoning": "done",
                        "items": [{"label": "notch"}],
                        "raw_mentions": [],
                        "exclusions": [],
                        "ambiguities": [],
                        "run_summary": {
                            "candidate_count": 1,
                            "kept_count": 1,
                            "excluded_count": 0,
                            "ambiguous_count": 0,
                            "warnings": [],
                        },
                    }
                )
            },
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    def _raise_persistence(_requests, **_kwargs):
        raise RuntimeError("db unavailable")

    _patch_chat_impl(monkeypatch, "persist_extraction_results", _raise_persistence)
    caplog.set_level(logging.ERROR, logger=chat.logger.name)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="Extract findings", session_id="session-chat-persist-fail"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    event_types = [event["type"] for event in events]
    assert event_types == ["RUN_STARTED", "TOOL_COMPLETE", "SUPERVISOR_ERROR", "turn_failed"]
    assert events[2]["details"]["error"] == "Failed to save chat side effects."
    assert "db unavailable" not in json.dumps(events)
    assert "db unavailable" in caplog.text
    assert events[-1]["error_type"] == "RuntimeError"


def test_chat_stream_endpoint_emits_turn_save_failed_when_assistant_persistence_requires_rescue(monkeypatch, caplog):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-456"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    def _raise_assistant_save_failed(**_kwargs):
        raise chat.ChatStreamAssistantSaveFailedError(
            "Failed to persist stream assistant turn"
        ) from RuntimeError("assistant row unavailable")

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _raise_assistant_save_failed)
    caplog.set_level(logging.ERROR, logger=chat.logger.name)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-chat-assistant-save-fail"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    event_types = [event["type"] for event in events]
    assert event_types == ["RUN_STARTED", "SUPERVISOR_ERROR", "turn_save_failed"]
    assert events[1]["details"]["error"] == "Failed to save the assistant response."
    assert "assistant row unavailable" not in json.dumps(events)
    assert "assistant row unavailable" in caplog.text
    assert events[-1]["error_type"] == "RuntimeError"


_TOOL_GROUP_CAP_MESSAGE = (
    "This agent has 11 tools from the 'staged object corrections' group, and custom "
    "agents can use at most 10 tools from one group. Please contact the AI Curation "
    "developers for help setting up this agent."
)


@pytest.mark.parametrize(
    ("runner_message", "error_type", "shown_message"),
    [
        (
            "runner exploded",
            "RuntimeError",
            "This request could not be completed. Review the request before sending it again later. If it keeps failing, report it using the feedback menu.",
        ),
        (
            "private tool output", "NoEligibleActiveGroup",
            "This result cannot be created because your account has no eligible active curator group. "
            "Contact your administrator to check your group membership.",
        ),
        (
            "private tool output", "MultipleEligibleActiveGroups",
            "This result cannot be created because your account has multiple eligible active curator groups. "
            "Contact your administrator to confirm which group should own the result.",
        ),
        # Written for the curator (ALL-1280 custom agent over the tool-group cap).
        (_TOOL_GROUP_CAP_MESSAGE, "ToolGroupCapError", _TOOL_GROUP_CAP_MESSAGE),
    ],
)
def test_chat_stream_endpoint_sanitizes_runner_run_error_event(
    monkeypatch, caplog, runner_message, error_type, shown_message
):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_ERROR", "data": {"message": runner_message, "error_type": error_type}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    caplog.set_level(logging.ERROR, logger=chat.logger.name)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-chat-run-error"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["turn_failed"]
    assert events[0]["message"] == shown_message
    if runner_message != shown_message:
        assert runner_message not in json.dumps(events)
    log_record, = [record for record in caplog.records if "Agent error during streaming chat" in record.message]
    assert runner_message in log_record.message
    assert log_record.sentry_skip_event is (error_type in {"NoEligibleActiveGroup", "MultipleEligibleActiveGroups"})


def test_preferred_flow_run_error_log_skips_duplicate_sentry_capture(monkeypatch, caplog):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    flow_id = uuid4()
    flow = SimpleNamespace(id=flow_id, name="Paper Review")
    captures = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: chat.PreparedChatStreamTurn(
            turn_id="turn-flow-failed",
            effective_user_message="review this",
            route=chat.ResolvedChatRoute(
                mode="flow",
                target_id=str(flow_id),
                target_display_name=flow.name,
                flow_run_id="flow-run-failed",
            ),
            user_turn_created=True,
        ),
    )

    async def _register_active_stream(*_args, **_kwargs):
        return True

    async def _noop(*_args, **_kwargs):
        return None

    async def _not_cancelled(*_args, **_kwargs):
        return False

    async def _execute_flow(**_kwargs):
        yield {
            "type": "RUN_ERROR",
            "data": {
                "message": "provider failure detail",
                "error_type": "InvalidStatus",
            },
        }
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "status": "failed",
                "failure_reason": "provider failure detail",
            },
        }

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _noop)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _noop)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _not_cancelled)
    _patch_chat_impl(monkeypatch, "execute_flow", _execute_flow)
    monkeypatch.setattr(
        chat_common,
        "report_runtime_exception",
        lambda exc, **kwargs: captures.append((exc, kwargs)),
    )
    caplog.set_level(logging.ERROR, logger=chat.logger.name)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="review this",
                session_id="session-flow-failed",
                turn_id="turn-flow-failed",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            db=SimpleNamespace(get=lambda _model, _id: flow, rollback=lambda: None),
        )
    )
    events = asyncio.run(_consume_stream(response))

    assert len(captures) == 1
    assert [event["type"] for event in events] == ["turn_failed"]
    log_record = next(
        record
        for record in caplog.records
        if record.message.startswith("Agent error during streaming chat")
    )
    assert log_record.sentry_skip_event is True


def test_chat_stream_endpoint_emits_turn_interrupted_on_cancel_signal(monkeypatch, caplog):
    from src.lib.openai_agents import runner

    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    check_calls = {"count": 0}
    finalize_calls = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        check_calls["count"] += 1
        return check_calls["count"] > 1

    async def _run_agent_streamed(**_kwargs):
        owner = asyncio.current_task()
        try:
            yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-stop"}}
            yield {"type": "TOOL_COMPLETE", "details": {"toolName": "should-not-arrive"}}
        finally:
            finalize_calls.append(("close", asyncio.current_task() is owner))

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    monkeypatch.setattr(runner, "_run_agent_with_groq_retry", _run_agent_streamed)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", lambda **kwargs:
                     runner._run_agent_with_chat_review(review_context=None, **kwargs))
    _patch_chat_impl(
        monkeypatch,
        "_persist_completed_chat_stream_turn",
        lambda **_kwargs: finalize_calls.append("finalize"),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-stop"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", "turn_interrupted"]
    assert events[-1]["turn_id"] == "generated-turn"
    assert finalize_calls == [("close", True), "finalize"]
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
    assert "session-stop" not in chat._LOCAL_CANCEL_EVENTS


@pytest.mark.parametrize("failed_summary", [False, True])
@pytest.mark.parametrize("has_review", [False, True])
def test_chat_stream_endpoint_replays_existing_assistant_turn_without_runner(monkeypatch, failed_summary, has_review):
    review_status = {"pending_count": 0, "results": []} if has_review else None
    refreshed = []
    def refresh(**kwargs):
        refreshed.append(kwargs)
        return review_status
    monkeypatch.setattr("src.lib.validation_review.chat.refresh_saved_status", refresh)
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})
    durable_assistant = _assistant_record(
        session_id="session-replay",
        turn_id="turn-replay",
        content="stored response",
        trace_id="trace-replay",
        payload_json={**({"terminal_state": "turn_failed", "terminal_message": "Saved results; summary failed"} if failed_summary else {}), **({"validation_review": {"pending_count": 1, "results": []}} if has_review else {})},
    )
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(get_message_by_turn_id=lambda **_kwargs: durable_assistant),
    )
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: chat.PreparedChatStreamTurn(
            turn_id="turn-replay",
            effective_user_message="hello",
            route=None,
            user_turn_created=False,
            replay_assistant_turn=durable_assistant,
        ),
    )

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        raise AssertionError("runner should not be invoked for replayed turns")
        yield

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-replay", turn_id="turn-replay"),
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["TEXT_MESSAGE_CONTENT", *(["VALIDATION_REVIEW_STATUS"] if has_review else []), "turn_failed" if failed_summary else "turn_completed"]
    assert events[0]["content"] == "stored response"
    assert events[-1]["turn_id"] == "turn-replay"
    assert events[-1]["trace_id"] == "trace-replay"


    if has_review:
        assert events[1]["validation_review"] == review_status
        assert refreshed[0]["owner_id"] == "auth-sub"
        assert refreshed[0]["session_id"] == "session-replay"
        assert refreshed[0]["saved_status"]["pending_count"] == 1


@pytest.mark.parametrize("file_first", [False, True])
@pytest.mark.parametrize("outcome_kind", ["answer", "canonical", "blank", "flow_failed", "save_failed"])
def test_preferred_flow_answer_and_file_live_persisted_and_replayed(monkeypatch, file_first, outcome_kind):
    flow_id = uuid4()
    flow = SimpleNamespace(id=flow_id, name="File and answer")
    saved = []
    executions = []
    answer = "Here is the handoff prompt, not the full assembled model input."
    file_event = {"type": "FILE_READY", "details": {
        "file_id": "file-answer", "filename": "reagents.tsv", "format": "tsv",
        "download_url": "/api/files/file-answer/download",
    }}
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: SimpleNamespace(
        list_recent_messages=lambda **_: [], get_message_by_turn_id=lambda **_: saved[0] if saved else None))

    async def noop(*_args, **_kwargs):
        return None

    async def register(*_args, **_kwargs):
        return True

    async def not_cancelled(*_args, **_kwargs):
        return False

    _patch_chat_impl(monkeypatch, "register_active_stream", register)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", noop)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", noop)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", not_cancelled)
    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", lambda **_: chat.PreparedChatStreamTurn(
        turn_id="turn-file-answer", effective_user_message="Show the model input and TSV",
        route=chat.ResolvedChatRoute(mode="flow", target_id=str(flow_id), flow_run_id="run-file-answer"),
        user_turn_created=not saved, replay_assistant_turn=saved[0] if saved else None))

    async def execute(**_kwargs):
        executions.append(True)
        # Provisional prose must neither duplicate the final answer nor leak on failure.
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "Provisional text"}}
        response = " \n " if outcome_kind == "blank" else answer
        run = {"type": "RUN_FINISHED", "data": {"response": response}}
        for event in ([file_event, run] if file_first else [run, file_event]):
            yield event
        yield file_event
        if outcome_kind == "canonical":
            yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "Canonical answer."}}
        yield {"type": "FLOW_FINISHED", "data": {
            "status": "failed" if outcome_kind == "flow_failed" else "completed",
            "failure_reason": "Controlled test failure" if outcome_kind == "flow_failed" else None,
        }}

    def persist(**kwargs):
        if outcome_kind == "save_failed":
            raise RuntimeError("Controlled save failure")
        record = _assistant_record(session_id=kwargs["session_id"], turn_id=kwargs["turn_id"],
                                   content=kwargs["assistant_message"], payload_json={
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY: kwargs["flow_terminal_events"],
            **({"terminal_state": "turn_failed", "terminal_message": kwargs["failure_message"]} if kwargs.get("failure_message") else {})})
        saved.append(record)
        return record

    _patch_chat_impl(monkeypatch, "execute_flow", execute)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", persist)
    request = chat.ChatMessage(message="Show the model input and TSV", session_id="session-file-answer", turn_id="turn-file-answer")

    def consume():
        response = asyncio.run(chat.chat_stream_endpoint(
            chat_message=request, user={"sub": "auth-sub", "cognito:groups": []},
            db=SimpleNamespace(get=lambda *_: flow, rollback=lambda: None)))
        return asyncio.run(_consume_stream(response))

    live = consume()
    if outcome_kind == "flow_failed":
        assert len(saved) == 1
        assert saved[0].payload_json["terminal_state"] == "turn_failed"
        assert live[-1]["type"] == "turn_failed"
        assert sum(event["type"] == "FILE_READY" for event in live) == 1
        assert not any(event["type"] in {"CHAT_OUTPUT_READY", "turn_completed"} for event in live)
        replay = consume()
        assert sum(event["type"] == "FILE_READY" for event in replay) == 1
        assert replay[-1]["type"] == "turn_failed"
        assert len(executions) == 1
        return
    if outcome_kind == "save_failed":
        assert not saved
        assert live[-1]["type"] == "turn_failed"
        assert not any(event["type"] in {"FILE_READY", "CHAT_OUTPUT_READY", "TEXT_MESSAGE_CONTENT", "turn_completed"} for event in live)
        return
    expected = ("Canonical answer." if outcome_kind == "canonical" else
                "Flow 'File and answer' completed. Review the generated results above." if outcome_kind == "blank" else answer)
    assert saved[0].content == expected
    replay = consume()
    assert len(executions) == 1
    for events in (live, replay):
        assert sum(event["type"] == "FILE_READY" for event in events) == 1
        assert next(event["details"] for event in events if event["type"] == "FILE_READY") == file_event["details"]
        assert events[-1]["type"] == "turn_completed"
        assert sum(event["type"] == "turn_completed" for event in events) == 1
        text = [event["content"] for event in events if event["type"] == "TEXT_MESSAGE_CONTENT"]
        if outcome_kind == "canonical":
            assert text == []
            assert [event["details"]["output"] for event in events if event["type"] == "CHAT_OUTPUT_READY"] == [expected]
        else:
            assert text == [expected]


@pytest.mark.parametrize(
    "scenario",
    ["file_only_answer", "file_only_blank", "file_and_chat_output", "failed_run"],
)
def test_preferred_flow_unmocked_executor_persists_supervisor_answer_and_file(
    monkeypatch, scenario
):
    """End-to-end unmocked execute_flow + FlowRunOutcome + durable chat persistence."""
    flow_id = uuid4()
    nodes = [
        {"id": "source", "type": "agent", "data": {"agent_id": "reagent_extractor"}},
        {"id": "export", "type": "output", "data": {"agent_id": "tsv_formatter"}},
    ]
    edges = [
        {"id": "att-tsv", "source": "source", "target": "export", "role": "output_attachment"}
    ]
    ordered_tools = ["ask_tsv_formatter_specialist"]
    if scenario == "file_and_chat_output":
        nodes.append(
            {"id": "chat_out", "type": "output", "data": {"agent_id": "chat_output_formatter"}}
        )
        edges.append(
            {"id": "att-chat", "source": "source", "target": "chat_out", "role": "output_attachment"}
        )
        ordered_tools.append("ask_chat_output_formatter_specialist")

    flow = SimpleNamespace(
        id=flow_id,
        name="Reagent Extractor (TSV)",
        flow_definition={"version": "1.1", "entry_node_id": "source", "nodes": nodes, "edges": edges},
    )
    request = chat.ChatMessage(
        message="Does the supplemental spreadsheet need re-embedding before exporting the TSV?",
        session_id="session-unmocked-file-answer",
        turn_id="turn-unmocked-file-answer",
    )
    file_event = {
        "type": "FILE_READY",
        "details": {
            "file_id": "file-reagents-tsv",
            "filename": "reagents.tsv",
            "format": "tsv",
            "download_url": "/api/files/file-reagents-tsv/download",
            "formatter_node_id": "export",
            "source_node_id": "source",
            "source_node_ids": ["source"],
        },
    }
    supervisor_answer = (
        "No re-embedding is needed; the supplemental spreadsheet is already indexed "
        "and the 148-row TSV is available below."
    )
    canonical_chat = "Canonical summary table from chat output formatter."

    saved_assistant_rows = []
    saved_flow_rows = []
    executions = []
    completion_db = Mock()
    completion_db.execute.return_value.scalars.return_value.all.return_value = []

    def append_message(**kwargs):
        if kwargs["role"] == "flow":
            saved_flow_rows.append(
                {
                    "role": kwargs["role"],
                    "message_type": kwargs["message_type"],
                    "content": kwargs["content"],
                    "payload_json": kwargs["payload_json"],
                    "turn_id": kwargs["turn_id"],
                }
            )
            return SimpleNamespace(message=None, created=True)
        record = _assistant_record(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            content=kwargs["content"],
            payload_json=kwargs["payload_json"],
        )
        saved_assistant_rows.append(record)
        return SimpleNamespace(message=record, created=True)

    repository = SimpleNamespace(
        list_recent_messages=lambda **_: [],
        get_session=lambda **_: request.session_id,
        get_message_by_turn_id=lambda **_: saved_assistant_rows[0] if saved_assistant_rows else None,
        append_message=append_message,
    )

    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat_impl(monkeypatch, "unregister_active_stream", AsyncMock())
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", AsyncMock())
    _patch_chat_impl(monkeypatch, "check_cancel_signal", AsyncMock(return_value=False))
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: repository)
    _patch_chat_impl(monkeypatch, "SessionLocal", lambda: completion_db)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _persist_completed_chat_stream_turn)
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_: chat.PreparedChatStreamTurn(
            turn_id=request.turn_id,
            effective_user_message=request.message,
            user_turn_created=not saved_assistant_rows,
            route=chat.ResolvedChatRoute(
                mode="flow",
                target_id=str(flow_id),
                flow_run_id="run-unmocked-file-answer",
            ),
            replay_assistant_turn=saved_assistant_rows[0] if saved_assistant_rows else None,
        ),
    )

    completed_steps = []
    if scenario == "failed_run":
        completed_steps.append(
            {
                "step": 1,
                "node_id": "source",
                "agent_id": "reagent_extractor",
                "agent_name": "Reagent Extractor",
                "tool_name": "ask_reagent_extractor_specialist",
                "output": "{}",
                "candidate": None,
                "evidence_records": [],
                "evidence_count": 0,
                "extraction_handoff_audit": {
                    "step": 1,
                    "toolName": "ask_reagent_extractor_specialist",
                    "agentId": "reagent_extractor",
                    "agentName": "Reagent Extractor",
                    "candidateExpected": True,
                    "candidateBuilt": False,
                    "candidateRejectReason": "internal_payload_missing",
                    "adapterKeyResolved": False,
                    "evidenceCount": 0,
                    "internalPayloadFound": False,
                    "internalEventFoundByFlow": False,
                },
            }
        )

    supervisor = SimpleNamespace(
        _flow_unavailable_steps=[],
        _flow_execution_state={
            "ordered_tool_names": ordered_tools,
            "completed_steps": completed_steps,
            "evidence_registry": SimpleNamespace(records=lambda: []),
            "persisted_extraction_results": [],
        },
    )
    monkeypatch.setattr("src.lib.flows.executor.create_flow_supervisor", lambda **_: supervisor)
    monkeypatch.setattr("src.lib.flows.executor.build_flow_prompt", lambda *_: request.message)
    monkeypatch.setattr("src.lib.flows.executor.report_runtime_exception", lambda *_, **__: True)
    _patch_chat_impl(monkeypatch, "report_runtime_exception", lambda *_, **__: True)

    async def runner(**_kwargs):
        executions.append(True)
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-unmocked-1"}}
        # Provisional prose must neither duplicate the final answer nor leak on failure.
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "Provisional draft text"}}
        yield file_event
        completed_steps.append({"tool_name": "ask_tsv_formatter_specialist", "node_id": "export"})
        yield {"type": "TOOL_COMPLETE", "details": {"toolName": "ask_tsv_formatter_specialist"}}
        if scenario == "file_and_chat_output":
            yield {
                "type": "CHAT_OUTPUT_READY",
                "details": {
                    "output": canonical_chat,
                    "formatter_node_id": "chat_out",
                    "source_node_id": "source",
                    "source_node_ids": ["source"],
                },
            }
            completed_steps.append(
                {"tool_name": "ask_chat_output_formatter_specialist", "node_id": "chat_out"}
            )
            yield {
                "type": "TOOL_COMPLETE",
                "details": {"toolName": "ask_chat_output_formatter_specialist"},
            }
        response_text = (
            " \n "
            if scenario == "file_only_blank"
            else "Unfinalized text must not leak."
            if scenario == "failed_run"
            else supervisor_answer
        )
        yield {"type": "RUN_FINISHED", "data": {"response": response_text}}

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", runner)

    def consume():
        response = asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=request,
                user={"sub": "auth-sub", "cognito:groups": []},
                db=SimpleNamespace(get=lambda *_: flow, rollback=lambda: None),
            )
        )
        return asyncio.run(_consume_stream(response))

    live = consume()
    replay = consume()
    assert len(executions) == 1
    assert len(saved_assistant_rows) == 1
    reloaded_assistant = saved_assistant_rows[0]

    if scenario == "failed_run":
        assert reloaded_assistant.payload_json["terminal_state"] == "turn_failed"
        assert "Unfinalized text must not leak." not in reloaded_assistant.content
        for events in (live, replay):
            assert events[-1]["type"] == "turn_failed"
            assert not any(event["type"] == "turn_completed" for event in events)
            assert "Unfinalized text must not leak." not in json.dumps(events)
        return

    expected_text = (
        canonical_chat
        if scenario == "file_and_chat_output"
        else "Flow 'Reagent Extractor (TSV)' completed. Review the generated results above."
        if scenario == "file_only_blank"
        else supervisor_answer
    )
    assert reloaded_assistant.content == expected_text
    assert len(saved_flow_rows) == 1
    assert saved_flow_rows[0]["message_type"] == "file_download"
    assert saved_flow_rows[0]["payload_json"]["type"] == "FILE_READY"
    assert saved_flow_rows[0]["payload_json"]["details"] == file_event["details"]

    for events in (live, replay):
        assert sum(event["type"] == "FILE_READY" for event in events) == 1
        assert next(
            event["details"] for event in events if event["type"] == "FILE_READY"
        ) == file_event["details"]
        assert events[-1]["type"] == "turn_completed"
        assert sum(event["type"] == "turn_completed" for event in events) == 1
        assert "Provisional draft text" not in json.dumps(events)
        text_events = [
            event for event in events if event["type"] == "TEXT_MESSAGE_CONTENT"
        ]
        if scenario == "file_and_chat_output":
            assert text_events == []
            assert [
                event["details"]["output"]
                for event in events
                if event["type"] == "CHAT_OUTPUT_READY"
            ] == [canonical_chat]
        else:
            assert [event["content"] for event in text_events] == [expected_text]
            assert all(event.get("observer_reconcile") is True for event in text_events)


@pytest.mark.parametrize("interruption", [
    "task_cancel", "stop_at_handoff", "review_stop", "save_failed",
    "stop_at_tool_complete", "cancel_during_runner_drain",
])
def test_preferred_flow_interruption_recovers_file_on_live_stream_and_replay(monkeypatch, interruption):
    flow = SimpleNamespace(id=uuid4(), name="File export")
    request = chat.ChatMessage(message="Export results", session_id="export-session", turn_id="export-turn")
    file_event = {"type": "FILE_READY", "details": {
        "file_id": "export-file", "filename": "results.tsv", "download_url": "/api/files/export-file/download",
    }}
    executions = []
    saved = []
    file_rows = []
    completion_db = Mock()
    completion_db.execute.return_value.scalars.return_value.all.return_value = []
    stop = asyncio.Event()

    async def execute(**_kwargs):
        executions.append(True)
        yield {"type": "RUN_FINISHED", "data": {"response": "Provisional response"}}
        yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "Provisional answer"}}
        yield file_event
        yield file_event
        if interruption == "review_stop":
            raise chat_stream.ReviewInterrupted()
        if interruption != "stop_at_handoff":
            asyncio.current_task().cancel()
            await asyncio.sleep(0)
        yield {"type": "FLOW_FINISHED", "data": {"status": "completed"}}
        stop.set()

    async def stop_requested(*_args):
        return stop.is_set()

    def append_message(**kwargs):
        if kwargs["role"] == "flow":
            file_rows.append((kwargs["message_type"], kwargs["payload_json"]))
            return
        if interruption == "save_failed":
            raise RuntimeError("Controlled recovery save failure")
        record = _assistant_record(
            session_id=kwargs["session_id"], turn_id=kwargs["turn_id"],
            content=kwargs["content"], payload_json=kwargs["payload_json"],
        )
        saved.append(record)
        return SimpleNamespace(message=record, created=True)

    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    for name in ("unregister_active_stream", "clear_cancel_signal"):
        _patch_chat_impl(monkeypatch, name, AsyncMock())
    _patch_chat_impl(monkeypatch, "check_cancel_signal", stop_requested)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    repository = SimpleNamespace(
        list_recent_messages=lambda **_: [], get_session=lambda **_: request.session_id,
        get_message_by_turn_id=lambda **_: saved[0] if saved else None, append_message=append_message,
    )
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: repository)
    _patch_chat_impl(monkeypatch, "SessionLocal", lambda: completion_db)
    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", lambda **_: chat.PreparedChatStreamTurn(
        turn_id=request.turn_id, effective_user_message=request.message, user_turn_created=not saved,
        route=chat.ResolvedChatRoute(mode="flow", target_id=str(flow.id), flow_run_id="export-run"),
        replay_assistant_turn=saved[0] if saved else None))
    if interruption in {"stop_at_tool_complete", "cancel_during_runner_drain"}:
        flow.flow_definition = {
            "version": "1.1", "entry_node_id": "source",
            "nodes": [
                {"id": "source", "type": "agent", "data": {"agent_id": "source"}},
                {"id": "export", "type": "output", "data": {"agent_id": "tsv_formatter"}},
            ],
            "edges": [{"id": "attachment", "source": "source", "target": "export", "role": "output_attachment"}],
        }
        completed_steps = []
        tool_name = "ask_tsv_formatter_specialist"
        supervisor = SimpleNamespace(_flow_execution_state={
            "ordered_tool_names": [tool_name], "completed_steps": completed_steps,
            "evidence_registry": SimpleNamespace(records=lambda: []),
        })
        monkeypatch.setattr("src.lib.flows.executor.create_flow_supervisor", lambda **_: supervisor)
        monkeypatch.setattr("src.lib.flows.executor.build_flow_prompt", lambda *_: request.message)

        async def runner(**_kwargs):
            executions.append(True)
            yield {"type": "CHAT_OUTPUT_READY", "details": {"output": "Provisional answer"}}
            yield file_event
            yield file_event
            completed_steps.append({"tool_name": tool_name, "node_id": "export"})
            if interruption == "stop_at_tool_complete":
                stop.set()
            yield {"type": "TOOL_COMPLETE", "details": {"toolName": tool_name}}
            asyncio.current_task().cancel()
            await asyncio.sleep(0)

        monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_streamed", runner)
    else:
        _patch_chat_impl(monkeypatch, "execute_flow", execute)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _persist_completed_chat_stream_turn)

    async def consume():
        response = await chat.chat_stream_endpoint(
            chat_message=request, user={"sub": "owner", "cognito:groups": []},
            db=SimpleNamespace(get=lambda *_: flow, rollback=lambda: None))
        return await _consume_stream(response)

    live = asyncio.run(consume())
    if interruption == "stop_at_tool_complete":
        assert stop.is_set()
        assert not any(event["type"] == "TOOL_COMPLETE" for event in live)
        assert "stopped" in live[-1]["message"]
    if interruption == "cancel_during_runner_drain":
        assert any(event["type"] == "TOOL_COMPLETE" for event in live)
    assert file_rows == [("file_download", file_event)]
    if interruption == "save_failed":
        completion_db.rollback.assert_called()
        assert not saved
        assert live[-1]["type"] == "turn_save_failed"
        assert "remain available below" not in live[-1]["message"]
        assert not any(event["type"] == "FILE_READY" for event in live)
        return

    (record,) = saved
    assert record.payload_json["terminal_state"] == "turn_interrupted"
    assert record.payload_json[chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY] == [file_event]
    assert "Generated files" in record.content
    assert "Provisional" not in record.content
    replay = asyncio.run(consume())
    assert len(executions) == 1
    for events in (live, replay):
        assert events[-1]["type"] == "turn_interrupted"
        assert [e["details"] for e in events if e["type"] == "FILE_READY"] == [file_event["details"]]
        assert not any(e["type"] in {"turn_completed", "CHAT_OUTPUT_READY", "FLOW_FINISHED"} for e in events)
        assert "Provisional" not in json.dumps(events)


def test_chat_stream_endpoint_replays_preferred_flow_file_output(monkeypatch):
    file_event = {
        "type": "FILE_READY",
        "details": {"file_id": "file-123", "filename": "review.tsv", "format": "tsv"},
    }
    durable_assistant = _assistant_record(
        session_id="session-flow-replay",
        turn_id="turn-flow-replay",
        content="Flow completed. Review the generated results above.",
        trace_id="trace-flow-replay",
        payload_json={
            chat._FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY: [
                file_event,
                {"type": "FLOW_FINISHED", "status": "completed"},
            ]
        },
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(get_message_by_turn_id=lambda **_kwargs: durable_assistant),
    )
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_kwargs: chat.PreparedChatStreamTurn(
            turn_id="turn-flow-replay",
            effective_user_message="create a review file",
            route=None,
            user_turn_created=False,
            replay_assistant_turn=durable_assistant,
        ),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="create a review file",
                session_id="session-flow-replay",
                turn_id="turn-flow-replay",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )
    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == [
        "FILE_READY",
        "FLOW_FINISHED",
        "TEXT_MESSAGE_CONTENT",
        "turn_completed",
    ]
    assert events[0]["details"]["file_id"] == "file-123"
    assert events[2]["content"] == durable_assistant.content


def test_chat_stream_observer_recovery_does_not_start_missing_local_run(monkeypatch):
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _db: SimpleNamespace(get_message_by_turn_id=lambda **_kwargs: None),
    )

    async def _claim_lifecycle(**_kwargs):
        raise AssertionError("observer recovery must not claim the producer lifecycle")

    async def _unexpected_start(**_kwargs):
        raise AssertionError("observer recovery must not start a second producer")

    _patch_chat_impl(monkeypatch, "_claim_active_stream_lifecycle", _claim_lifecycle)
    monkeypatch.setattr(chat.executable_run_manager, "get_or_start_stream", _unexpected_start)

    with pytest.raises(chat.HTTPException) as exc_info:
        asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=chat.ChatMessage(
                    message="hello",
                    session_id="session-cross-worker",
                    turn_id="turn-cross-worker",
                ),
                user={"sub": "auth-sub", "cognito:groups": []},
                observer_recovery=True,
            )
        )

    assert exc_info.value.status_code == 409
    assert "not observable on this worker" in exc_info.value.detail


def test_chat_stream_endpoint_terminal_replay_releases_lifecycle_before_next_turn(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    calls = {"register": [], "unregister": [], "clear": []}
    runner_calls = []

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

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

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        runner_calls.append(_kwargs)
        yield {"type": "RUN_STARTED", "data": {"trace_id": f"trace-{len(runner_calls)}"}}
        if len(runner_calls) == 1:
            raise RuntimeError("terminal failure")
        yield {"type": "RUN_FINISHED", "data": {"response": "fresh reply"}}

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    first_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="fail once",
                session_id="session-terminal-replay",
                turn_id="turn-terminal-replay",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    first_events = asyncio.run(_consume_stream(first_response))

    second_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="fail once",
                session_id="session-terminal-replay",
                turn_id="turn-terminal-replay",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    second_events = asyncio.run(_consume_stream(second_response))

    third_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="fresh turn",
                session_id="session-terminal-replay",
                turn_id="turn-after-terminal-replay",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    third_events = asyncio.run(_consume_stream(third_response))

    assert [event["type"] for event in first_events] == [
        "RUN_STARTED",
        "SUPERVISOR_ERROR",
        "turn_failed",
    ]
    assert second_events == first_events
    assert [event["type"] for event in third_events] == ["RUN_STARTED", "turn_completed"]
    assert len(runner_calls) == 2
    assert chat._LOCAL_SESSION_OWNERS == {}
    assert chat._LOCAL_CANCEL_EVENTS == {}
    assert len(calls["register"]) == 3
    assert len(calls["unregister"]) == 3
    assert calls["clear"] == ["session-terminal-replay"] * 3


def test_chat_stream_endpoint_emits_session_gone_when_session_disappears_before_completion_save(monkeypatch):
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _uid: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return True

    async def _unregister_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        return None

    async def _clear_cancel_signal(_session_id: str):
        return None

    async def _check_cancel_signal(_session_id: str) -> bool:
        return False

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-gone"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "done"}}

    def _raise_session_gone(**_kwargs):
        raise chat.ChatHistorySessionNotFoundError("Chat session not found")

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)
    _patch_chat_impl(monkeypatch, "unregister_active_stream", _unregister_active_stream)
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", _clear_cancel_signal)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", _check_cancel_signal)
    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _raise_session_gone)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="hello", session_id="session-gone"),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )

    events = asyncio.run(_consume_stream(response))

    assert [event["type"] for event in events] == ["RUN_STARTED", "session_gone"]
    assert events[-1]["trace_id"] == "trace-gone"


@pytest.mark.asyncio
async def test_assistant_rescue_endpoint_is_idempotent_on_turn_id(monkeypatch):
    commits: list[str] = []
    assistant_record = _assistant_record(
        session_id="session-rescue",
        turn_id="turn-rescue",
        content="rescued response",
        trace_id="trace-rescue",
    )
    created_values = iter([True, False])

    repository = SimpleNamespace(
        get_session=lambda **_kwargs: object(),
        get_message_by_turn_id=lambda **kwargs: SimpleNamespace(content="hello")
        if kwargs["role"] == "user"
        else None,
        append_message=lambda **_kwargs: SimpleNamespace(
            message=assistant_record,
            created=next(created_values),
        ),
    )

    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _db: repository)

    first_response = await chat.assistant_rescue(
        session_id="session-rescue",
        request=chat.AssistantRescueRequest(
            turn_id="turn-rescue",
            content="rescued response",
            trace_id="trace-rescue",
        ),
        db=_db_stub(commits=commits),
        user={"sub": "auth-sub"},
    )
    second_response = await chat.assistant_rescue(
        session_id="session-rescue",
        request=chat.AssistantRescueRequest(
            turn_id="turn-rescue",
            content="rescued response",
            trace_id="trace-rescue",
        ),
        db=_db_stub(commits=commits),
        user={"sub": "auth-sub"},
    )

    assert first_response.created is True
    assert second_response.created is False
    assert first_response.trace_id == "trace-rescue"
    assert second_response.trace_id == "trace-rescue"
    assert commits == ["commit", "commit"]


@pytest.mark.asyncio
async def test_assistant_rescue_endpoint_returns_404_when_session_is_missing(monkeypatch):
    repository = SimpleNamespace(
        get_session=lambda **_kwargs: None,
    )
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _db: repository)

    with pytest.raises(chat.HTTPException) as exc:
        await chat.assistant_rescue(
            session_id="missing-session",
            request=chat.AssistantRescueRequest(
                turn_id="turn-rescue",
                content="rescued response",
            ),
            db=_db_stub(),
            user={"sub": "auth-sub"},
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_assistant_rescue_endpoint_sanitizes_validation_error(monkeypatch, caplog):
    repository = SimpleNamespace(
        get_session=lambda **_kwargs: SimpleNamespace(session_id="session-rescue"),
        get_message_by_turn_id=lambda **_kwargs: (_ for _ in ()).throw(ValueError("assistant rescue invariant exploded")),
    )
    rollbacks: list[str] = []
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _db: repository)
    caplog.set_level(logging.WARNING, logger=chat.logger.name)

    with pytest.raises(chat.HTTPException) as exc:
        await chat.assistant_rescue(
            session_id="session-rescue",
            request=chat.AssistantRescueRequest(
                turn_id="turn-rescue",
                content="rescued response",
            ),
            db=_db_stub(rollbacks=rollbacks),
            user={"sub": "auth-sub"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == "Invalid assistant rescue request"
    assert rollbacks == ["rollback"]
    assert "assistant rescue invariant exploded" in caplog.text


def test_chat_stream_endpoint_raises_when_tool_map_resolution_fails(monkeypatch):
    """Regression: ALL-137 — tool-map resolution failure must fail closed, not silently disable extraction."""
    calls = []
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()

    def _fake_report_runtime_exception(exc, **kwargs):
        calls.append((exc, kwargs))
        return True

    monkeypatch.setattr(http_errors, "report_runtime_exception", _fake_report_runtime_exception)
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda _session_id: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda _user_id: None)
    _patch_chat_impl(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": "doc-1", "filename": "paper.pdf"}),
    )
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])

    def _raise_tool_map(_active_groups=None):
        raise RuntimeError("agent registry unavailable")

    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", _raise_tool_map)

    # Turn preparation now precedes Automatic runner configuration, so the
    # lifecycle claim must be released when tool-map resolution fails.
    stream_infra_called = False

    async def _register_active_stream(
        session_id: str,
        user_id: str | None = None,
        stream_token: str | None = None,
    ):
        nonlocal stream_infra_called
        stream_infra_called = True
        return True

    _patch_chat_impl(monkeypatch, "register_active_stream", _register_active_stream)

    with pytest.raises(chat.HTTPException) as exc:
        asyncio.run(
            chat.chat_stream_endpoint(
                chat_message=chat.ChatMessage(message="hello", session_id="session-toolmap-fail"),
                user={"sub": "auth-sub", "cognito:groups": []},
            )
        )

    assert exc.value.status_code == 500
    assert "Internal configuration error" in exc.value.detail
    assert stream_infra_called
    assert "session-toolmap-fail" not in chat._LOCAL_SESSION_OWNERS
    assert len(calls) == 1
    assert calls[0][1]["component"] == "api"
    assert calls[0][1]["operation"] == "sanitized_http_exception"


@pytest.mark.parametrize("ending", ["error", "eof", "exception", "cancel", "flow_lookup", "flow_missing", "flow_capture_failure"])
def test_visible_partial_text_survives_failed_turn_and_replay(monkeypatch, caplog, ending):
    saved, executions, captures = [], [], []
    setup_failure = ending.startswith("flow_")
    flow_id = uuid4()
    def lookup(*_args):
        executions.append(True)
        if ending == "flow_missing":
            return None
        raise OperationalError("SELECT private_sql", {"token": "secret_token"}, RuntimeError("curator_text"))
    def report(exc, **kwargs):
        captures.append((exc, kwargs))
        if ending == "flow_capture_failure":
            raise RuntimeError("reporter unavailable")
    _patch_chat_impl(monkeypatch, "report_runtime_exception", report)
    caplog.set_level(logging.ERROR, logger=chat.logger.name)
    for name in ("set_current_session_id", "set_current_user_id"):
        _patch_chat_impl(monkeypatch, name, lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda *_: {})
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: SimpleNamespace(
        list_recent_messages=lambda **_: [], get_message_by_turn_id=lambda **_: saved[0] if saved else None))
    _patch_chat_impl(monkeypatch, "_prepare_chat_stream_turn", lambda **_: chat.PreparedChatStreamTurn(
        turn_id="partial-turn", effective_user_message="extract", route=chat.ResolvedChatRoute(mode="flow", target_id=str(flow_id)) if setup_failure else chat.ResolvedChatRoute(mode="automatic"),
        user_turn_created=not saved, replay_assistant_turn=saved[0] if saved else None))

    async def noop(*_args, **_kwargs):
        return None
    async def register(*_args, **_kwargs):
        return True
    async def not_cancelled(*_args, **_kwargs):
        return False
    for name in ("unregister_active_stream", "clear_cancel_signal"):
        _patch_chat_impl(monkeypatch, name, noop)
    _patch_chat_impl(monkeypatch, "register_active_stream", register)
    _patch_chat_impl(monkeypatch, "check_cancel_signal", not_cancelled)

    async def execute(**_kwargs):
        executions.append(True)
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"delta": "Partial "}}
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"content": "work β"}}
        if ending == "error":
            yield {"type": "RUN_ERROR", "data": {"error_type": "server_is_overloaded", "message": "private"}}
        elif ending == "exception":
            raise ConnectionError("private connection details")
        elif ending == "cancel":
            raise asyncio.CancelledError()

    def persist(**kwargs):
        record = _assistant_record(session_id=kwargs["session_id"], turn_id=kwargs["turn_id"],
            content=kwargs["assistant_message"], payload_json={
                "terminal_state": kwargs["failure_state"], "terminal_message": kwargs["failure_message"]})
        saved.append(record)
        return record
    _patch_chat_impl(monkeypatch, "run_agent_streamed", execute)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", persist)
    def consume():
        response = asyncio.run(chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(message="extract", session_id="partial-session", turn_id="partial-turn"),
            user={"sub": "auth-sub", "cognito:groups": []},
            db=SimpleNamespace(get=lookup)))
        return asyncio.run(_consume_stream(response))
    live = consume()
    assert len(saved) == 1
    if setup_failure:
        assert len(captures) == 1
        exc, metadata = captures[0]
        assert str(exc) == "Preferred-flow setup failed"
        assert exc.__traceback__ is not None
        assert exc.__context__ is None
        assert exc.__cause__ is None
        assert metadata == {
            "component": "preferred_flow_chat_stream",
            "operation": "setup_failed",
            "context": {"exception_type": "RuntimeError" if ending == "flow_missing" else "OperationalError"},
        }
        record = next(r for r in caplog.records if r.message.startswith("Stream error"))
        assert record.sentry_skip_event is True
        assert not record.exc_info
        for sensitive in ("private_sql", "secret_token", "curator_text", str(flow_id)):
            assert sensitive not in str(captures)
            assert sensitive not in caplog.text
    else:
        assert "Partial response (the request did not finish):\nPartial work β" in saved[0].content
    assert saved[0].payload_json["terminal_state"] in {"turn_failed", "turn_interrupted"}
    assert not any(item["type"] == "turn_completed" for item in live)
    replay = consume()
    assert next(item["content"] for item in replay if item["type"] == "TEXT_MESSAGE_CONTENT") == saved[0].content
    assert replay[-1]["type"] == saved[0].payload_json["terminal_state"]
    assert len(executions) == 1
    if setup_failure:
        assert len(captures) == 1


def test_chat_stream_persists_reconciled_evidence_and_restores_on_replay_and_history(monkeypatch):
    surviving_record = _expected_evidence_record()
    retired_record = {
        "entity": "w*",
        "verified_quote": "w* served as the genetic control.",
        "page": 7,
        "section": "Methods",
        "chunk_id": "chunk-w-star",
        "evidence_record_id": "evidence-w-star",
    }
    review_status = {
        "document_id": "doc-1",
        "results": [{"result_ref": "extraction-result:res-1", "ready": True, "state": "complete", "episode_id": "ep-1"}],
        "pending_count": 0,
    }
    saved_assistant_rows = []
    completion_db = SimpleNamespace(commit=lambda: None, rollback=lambda: None, close=lambda: None)

    def append_message(**kwargs):
        record = _assistant_record(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            content=kwargs["content"],
            trace_id=kwargs["trace_id"],
            payload_json=kwargs["payload_json"],
        )
        saved_assistant_rows.append(record)
        return SimpleNamespace(message=record, created=True)

    repository = SimpleNamespace(
        get_session=lambda **_: SimpleNamespace(session_id="session-persist-ev"),
        get_message_by_turn_id=lambda **_: saved_assistant_rows[0] if saved_assistant_rows else None,
        append_message=append_message,
    )

    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    monkeypatch.setattr("src.lib.validation_review.chat.refresh_saved_status", lambda **_: review_status)
    monkeypatch.setattr(
        chat_common,
        "get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "allele", "launchable": True} if agent_key == "allele_extractor" else None,
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_allele_extractor_specialist": "allele_extractor"},
    )
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: repository)
    _patch_chat_impl(monkeypatch, "SessionLocal", lambda: completion_db)
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _persist_completed_chat_stream_turn)
    _patch_chat_impl(monkeypatch, "_persist_extraction_candidates", lambda **_: None)
    _patch_chat_impl(monkeypatch, "_link_persisted_extraction_results_to_chat_turn", lambda **_: None)
    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat_impl(monkeypatch, "unregister_active_stream", AsyncMock())
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", AsyncMock())
    _patch_chat_impl(monkeypatch, "check_cancel_signal", AsyncMock(return_value=False))
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_: chat.PreparedChatStreamTurn(
            turn_id="turn-persist-ev",
            effective_user_message="What alleles were examined?",
            user_turn_created=not saved_assistant_rows,
            route=chat.ResolvedChatRoute(mode="automatic") if not saved_assistant_rows else None,
            replay_assistant_turn=saved_assistant_rows[0] if saved_assistant_rows else None,
        ),
    )

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-persist-ev"}}
        # Provisional record_evidence tool outputs arrive before review retires w*.
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "record_evidence"},
            "internal": {
                "tool_input": {"entity": retired_record["entity"], "chunk_id": retired_record["chunk_id"]},
                "tool_output": {"status": "verified", **retired_record},
            },
        }
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"delta": "Surviving allele answer."}}
        # Final post-review reconciled evidence_summary excludes w*.
        yield {
            "type": "evidence_summary",
            "tool_name": "ask_allele_extractor_specialist",
            "tool_names": ["ask_allele_extractor_specialist"],
            "evidence_records": [surviving_record],
        }
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "Surviving allele answer.", "validation_review": review_status},
        }

    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    live_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="What alleles were examined?",
                session_id="session-persist-ev",
                turn_id="turn-persist-ev",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    live_events = asyncio.run(_consume_stream(live_response))

    live_summaries = [e for e in live_events if e["type"] == "evidence_summary"]
    assert len(live_summaries) == 1
    assert live_summaries[0]["evidence_records"] == [surviving_record]
    assert live_summaries[0]["curation_supported"] is True
    assert live_summaries[0]["curation_adapter_key"] == "allele"

    # Durable DB payload preserves reconciled evidence + curation metadata + validation_review.
    assert len(saved_assistant_rows) == 1
    saved_payload = saved_assistant_rows[0].payload_json
    assert saved_payload["evidence_records"] == [surviving_record]
    assert saved_payload["curation_supported"] is True
    assert saved_payload["curation_agent_key"] == "allele_extractor"
    assert saved_payload["curation_adapter_key"] == "allele"
    assert saved_payload["validation_review"] == review_status

    # History serialization returns evidence_records and curation metadata cleanly.
    serialized = chat_common._serialize_message(saved_assistant_rows[0])
    assert serialized.payload_json["evidence_records"] == [surviving_record]
    assert serialized.payload_json["curation_supported"] is True
    assert serialized.payload_json["curation_adapter_key"] == "allele"

    # Completed-turn reconnect replay emits evidence_summary from persisted payload.
    replay_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="What alleles were examined?",
                session_id="session-persist-ev",
                turn_id="turn-persist-ev",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))
    replay_summaries = [e for e in replay_events if e["type"] == "evidence_summary"]
    assert len(replay_summaries) == 1
    assert replay_summaries[0]["evidence_records"] == [surviving_record]
    assert replay_summaries[0]["curation_supported"] is True
    assert replay_summaries[0]["curation_adapter_key"] == "allele"


@pytest.mark.parametrize("launchable", [True, False])
def test_chat_stream_all_retired_empty_evidence_summary_clears_provisional_tool_evidence(monkeypatch, launchable):
    retired_record = {
        "entity": "w*",
        "verified_quote": "w* served as the genetic control.",
        "page": 7,
        "section": "Methods",
        "chunk_id": "chunk-w-star",
        "evidence_record_id": "evidence-w-star",
    }
    captured_persist = []
    saved_rows = []

    def _capture_persist(**kwargs):
        captured_persist.append(kwargs)
        record = _assistant_record(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            content=kwargs["assistant_message"],
            trace_id=kwargs["trace_id"],
            payload_json=chat_common._build_assistant_turn_payload(
                evidence_records=kwargs.get("evidence_records"),
                evidence_curation_metadata=kwargs.get("evidence_curation_metadata"),
            ),
        )
        saved_rows.append(record)
        return record

    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    monkeypatch.setattr(
        chat_common,
        "get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "allele", "launchable": launchable} if agent_key == "allele_extractor" else None,
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_allele_extractor_specialist": "allele_extractor"},
    )
    _patch_chat_impl(monkeypatch, "_persist_completed_chat_stream_turn", _capture_persist)
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _: SimpleNamespace(
            get_message_by_turn_id=lambda **_: saved_rows[0] if saved_rows else None
        ),
    )
    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat_impl(monkeypatch, "unregister_active_stream", AsyncMock())
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", AsyncMock())
    _patch_chat_impl(monkeypatch, "check_cancel_signal", AsyncMock(return_value=False))
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_: chat.PreparedChatStreamTurn(
            turn_id="turn-all-retired",
            effective_user_message="Extract alleles",
            user_turn_created=not saved_rows,
            route=chat.ResolvedChatRoute(mode="automatic") if not saved_rows else None,
            replay_assistant_turn=saved_rows[0] if saved_rows else None,
        ),
    )

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-all-retired"}}
        yield {
            "type": "TOOL_COMPLETE",
            "details": {"toolName": "record_evidence"},
            "internal": {
                "tool_input": {"entity": retired_record["entity"], "chunk_id": retired_record["chunk_id"]},
                "tool_output": {"status": "verified", **retired_record},
            },
        }
        yield {
            "type": "evidence_summary",
            "tool_name": "ask_allele_extractor_specialist",
            "evidence_records": [],
        }
        yield {"type": "RUN_FINISHED", "data": {"response": "All candidate alleles were retired."}}

    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="Extract alleles",
                session_id="session-all-retired",
                turn_id="turn-all-retired",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
        )
    )
    events = asyncio.run(_consume_stream(response))

    summaries = [e for e in events if e["type"] == "evidence_summary"]
    assert len(summaries) == 1
    assert summaries[0]["evidence_records"] == []
    assert captured_persist[0]["evidence_records"] == []
    assert captured_persist[0]["evidence_curation_metadata"]["curation_supported"] is launchable
    assert saved_rows[0].payload_json["evidence_records"] == []
    assert saved_rows[0].payload_json["curation_supported"] is launchable

    # Reconnect replay also preserves explicit empty evidence_records=[] for both launchable states.
    replay_response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="Extract alleles",
                session_id="session-all-retired",
                turn_id="turn-all-retired",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )
    replay_events = asyncio.run(_consume_stream(replay_response))
    replay_summaries = [e for e in replay_events if e["type"] == "evidence_summary"]
    assert len(replay_summaries) == 1
    assert replay_summaries[0]["evidence_records"] == []
    assert replay_summaries[0]["curation_supported"] is launchable


def test_non_streaming_chat_persists_reconciled_evidence_and_curation_metadata(monkeypatch):
    surviving_record = _expected_evidence_record()
    review_status = {"document_id": "doc-1", "results": [], "pending_count": 0}
    appended = []

    def append_message(**kwargs):
        record = _assistant_record(
            session_id=kwargs["session_id"],
            turn_id=kwargs["turn_id"],
            content=kwargs["content"],
            trace_id=kwargs["trace_id"],
            payload_json=kwargs["payload_json"],
        )
        appended.append(record)
        return SimpleNamespace(message=record, created=True)

    repository = SimpleNamespace(
        list_recent_messages=lambda **_: [],
        append_message=append_message,
    )
    db = SimpleNamespace(commit=lambda: None, rollback=lambda: None)
    monkeypatch.setattr(
        chat_common,
        "get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "allele", "launchable": True} if agent_key == "allele_extractor" else None,
    )
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(
        monkeypatch,
        "get_supervisor_tool_agent_map",
        lambda _active_groups=None: {"ask_allele_extractor_specialist": "allele_extractor"},
    )
    _patch_chat_impl(monkeypatch, "provision_user_async", AsyncMock(return_value=SimpleNamespace(id=1)))
    _patch_chat_impl(monkeypatch, "_get_chat_history_repository", lambda _: repository)
    _patch_chat_impl(monkeypatch, "_persist_extraction_candidates", lambda **_: None)
    _patch_chat_impl(monkeypatch, "_link_persisted_extraction_results_to_chat_turn", lambda **_: None)
    _patch_chat_impl(monkeypatch, "_queue_chat_title_backfill", lambda *_args, **_kwargs: None)
    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat_impl(monkeypatch, "unregister_active_stream", AsyncMock())
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_: chat.PreparedChatStreamTurn(
            turn_id="turn-nonstream-ev",
            effective_user_message="Extract alleles",
            user_turn_created=True,
            route=chat.ResolvedChatRoute(mode="automatic"),
        ),
    )

    async def _run_agent_streamed(**_kwargs):
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-nonstream-ev"}}
        yield {
            "type": "evidence_summary",
            "tool_name": "ask_allele_extractor_specialist",
            "evidence_records": [surviving_record],
        }
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "Non-stream allele answer.", "validation_review": review_status},
        }

    _patch_chat_impl(monkeypatch, "run_agent_streamed", _run_agent_streamed)

    response = asyncio.run(
        chat.chat_endpoint(
            chat_message=chat.ChatMessage(
                message="Extract alleles",
                session_id="session-nonstream-ev",
                turn_id="turn-nonstream-ev",
            ),
            background_tasks=SimpleNamespace(add_task=lambda *a, **kw: None),
            user={"sub": "auth-sub", "cognito:groups": []},
            db=db,
        )
    )

    assert response.response == "Non-stream allele answer."
    assert len(appended) == 1
    saved_payload = appended[0].payload_json
    assert saved_payload["evidence_records"] == [surviving_record]
    assert saved_payload["curation_supported"] is True
    assert saved_payload["curation_agent_key"] == "allele_extractor"
    assert saved_payload["curation_adapter_key"] == "allele"
    assert saved_payload["validation_review"] == review_status


def test_completed_direct_replay_refreshes_evidence_after_subsequent_retirement(monkeypatch):
    surviving_record = _expected_evidence_record()
    stale_retired_record = {
        "entity": "w*",
        "verified_quote": "w* served as the genetic control.",
        "page": 7,
        "section": "Methods",
        "chunk_id": "chunk-w-star",
        "evidence_record_id": "evidence-w-star",
    }
    refreshed_status = {
        "document_id": "00000000-0000-0000-0000-000000000001",
        "results": [
            {
                "result_ref": "extraction-result:res-direct-1",
                "ready": True,
                "state": "complete",
                "episode_id": "ep-1",
            }
        ],
        "pending_count": 0,
        "presentation": "selected_values",
    }
    durable_assistant = _assistant_record(
        session_id="session-direct-replay",
        turn_id="turn-direct-replay",
        content="Old response with w*",
        trace_id="trace-direct-replay",
        payload_json={
            "validation_review": refreshed_status,
            "evidence_records": [surviving_record, stale_retired_record],
            "curation_supported": True,
            "curation_agent_key": "allele_extractor",
            "curation_adapter_key": "allele",
        },
    )
    evidence_refresh_calls = []

    def _fake_refresh_evidence(**kwargs):
        evidence_refresh_calls.append(kwargs)
        return {
            "evidence_records": [surviving_record],
            "audit_evidence_ids": {surviving_record["evidence_record_id"], "evidence-w-star"},
            "curation_metadata": {
                "curation_supported": True,
                "curation_agent_key": "allele_extractor",
                "curation_adapter_key": "allele",
            },
        }

    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    monkeypatch.setattr("src.lib.validation_review.chat.refresh_saved_status", lambda **_: refreshed_status)
    monkeypatch.setattr(
        "src.lib.validation_review.chat.refresh_saved_response",
        lambda **_: "Refreshed response without w*",
    )
    monkeypatch.setattr("src.lib.validation_review.chat.refresh_saved_evidence", _fake_refresh_evidence)
    _patch_chat_impl(monkeypatch, "set_current_session_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "set_current_user_id", lambda *_: None)
    _patch_chat_impl(monkeypatch, "document_state", SimpleNamespace(get_document=lambda _: None))
    _patch_chat_impl(monkeypatch, "get_groups_from_provider_groups", lambda _: [])
    _patch_chat_impl(monkeypatch, "get_supervisor_tool_agent_map", lambda _active_groups=None: {})
    _patch_chat_impl(
        monkeypatch,
        "_get_chat_history_repository",
        lambda _: SimpleNamespace(get_message_by_turn_id=lambda **_: durable_assistant),
    )
    _patch_chat_impl(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat_impl(monkeypatch, "unregister_active_stream", AsyncMock())
    _patch_chat_impl(monkeypatch, "clear_cancel_signal", AsyncMock())
    _patch_chat_impl(monkeypatch, "check_cancel_signal", AsyncMock(return_value=False))
    _patch_chat_impl(
        monkeypatch,
        "_prepare_chat_stream_turn",
        lambda **_: chat.PreparedChatStreamTurn(
            turn_id="turn-direct-replay",
            effective_user_message="Extract alleles",
            user_turn_created=False,
            route=None,
            replay_assistant_turn=durable_assistant,
        ),
    )

    response = asyncio.run(
        chat.chat_stream_endpoint(
            chat_message=chat.ChatMessage(
                message="Extract alleles",
                session_id="session-direct-replay",
                turn_id="turn-direct-replay",
            ),
            user={"sub": "auth-sub", "cognito:groups": []},
            observer_recovery=True,
        )
    )
    events = asyncio.run(_consume_stream(response))

    assert len(evidence_refresh_calls) == 1
    assert evidence_refresh_calls[0]["status"] == refreshed_status
    text_event = next(e for e in events if e["type"] == "TEXT_MESSAGE_CONTENT")
    assert text_event["content"] == "Refreshed response without w*"
    summaries = [e for e in events if e["type"] == "evidence_summary"]
    assert len(summaries) == 1
    assert summaries[0]["evidence_records"] == [surviving_record]
    assert summaries[0]["curation_supported"] is True
    assert summaries[0]["curation_adapter_key"] == "allele"
