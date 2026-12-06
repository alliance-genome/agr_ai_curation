"""Unit tests for Agent Studio OpenAI chat error handling."""
from unittest.mock import AsyncMock

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx2
import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse

from src.api import agent_studio as api_module
from src.lib import http_errors
from src.lib.agent_studio.authoring_context import workshop_draft_fingerprint
from src.lib.agent_studio.models import AgentWorkshopContext


@pytest.fixture(autouse=True)
def _reset_executable_runs():
    api_module.executable_run_manager._runs.clear()
    api_module.executable_run_manager._active_session_run_ids.clear()
    yield
    api_module.executable_run_manager._runs.clear()
    api_module.executable_run_manager._active_session_run_ids.clear()


async def _consume_stream(response: StreamingResponse) -> list[dict]:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)

    payloads = []
    for line in "".join(chunks).splitlines():
        if line.startswith("data: "):
            payloads.append(json.loads(line[6:]))
    await asyncio.sleep(0)
    return payloads


def _configure_chat_endpoint(monkeypatch, error: Exception):
    alerts = []
    logger_errors = []
    runtime_reports = []
    prepared_turn = api_module.PreparedAgentStudioTurn(
        session_id="agent-studio-session-1",
        turn_id="opus-turn-1",
        user_message="Please help",
        requested_context_session_id=None,
        user_turn_created=False,
    )

    monkeypatch.setattr(api_module, "get_api_key", lambda _provider: "test-key")
    monkeypatch.setattr(
        api_module.uuid,
        "uuid4",
        lambda: UUID("12345678-1234-5678-1234-567812345678"),
    )
    monkeypatch.setattr(
        api_module, "_build_opus_system_prompt",
        lambda **_kwargs: api_module.prompt_builder.AgentStudioPrompt("system prompt", None),
    )
    monkeypatch.setattr(api_module, "_load_agent_studio_system_prompt_template", lambda: "system prompt template")
    monkeypatch.setattr(api_module, "_get_all_opus_tools", lambda _context=None: [])
    # Error-stream tests isolate the provider from the database-backed policy catalog.
    def authorized_tools(context, **_kwargs):
        definitions = tuple(api_module._get_all_opus_tools(context))
        return api_module.AuthorizedToolUniverse(
            definitions=definitions,
            authorized_names=frozenset(item["name"] for item in definitions),
            fingerprint="sha256:" + "a" * 64, candidate_count=len(definitions),
            filtered_count=0,
        )
    monkeypatch.setattr(api_module, "_get_openai_authorized_tool_definitions", authorized_tools)
    monkeypatch.setattr(api_module, "set_workflow_user_context", lambda **_kwargs: None)
    monkeypatch.setattr(api_module, "clear_workflow_user_context", lambda: None)
    monkeypatch.setattr(api_module, "set_current_flow_context", lambda _flow_context: None)
    monkeypatch.setattr(api_module, "clear_current_flow_context", lambda: None)
    monkeypatch.setattr(
        api_module,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        api_module,
        "_prepare_agent_studio_turn",
        lambda **_kwargs: prepared_turn,
    )

    def _fake_get_db():
        yield SimpleNamespace(close=lambda: None)

    def _fake_notify_tool_failure(**kwargs):
        alerts.append(kwargs)
        async def _complete_notification():
            return None

        return _complete_notification()

    monkeypatch.setattr(api_module, "get_db", _fake_get_db)
    monkeypatch.setattr(api_module, "notify_tool_failure", _fake_notify_tool_failure)
    monkeypatch.setattr(
        api_module,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_reports.append((exc, kwargs)) or True,
    )
    async def _raise_from_openai_runtime(**_kwargs):
        if False:
            yield {}
        raise error

    monkeypatch.setattr(api_module, "stream_agent_studio_run", _raise_from_openai_runtime)
    monkeypatch.setattr(
        api_module.logger,
        "error",
        lambda *args, **kwargs: logger_errors.append((args, kwargs)),
    )

    return alerts, logger_errors, runtime_reports


def _make_bad_request_error(message: str):
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    response = httpx2.Response(400, request=request)
    return api_module.openai.BadRequestError(message, response=response, body={"request_id": "req_test_123"})


def _make_api_error(message: str):
    request = httpx2.Request("POST", "https://api.openai.com/v1/responses")
    return api_module.openai.APIError(message, request, body={"request_id": "req_test_456"})


def _chat_request():
    return api_module.ChatRequest(
        messages=[api_module.ChatMessage(role="user", content="Please help")],
        context=api_module.ChatContext(trace_id="trace-123"),
    )


@pytest.mark.parametrize("api_key", [None, "", " \t\n"])
@pytest.mark.parametrize("capture_fails", [False, True])
def test_chat_with_opus_reports_missing_api_key_safely(
    monkeypatch, caplog, api_key, capture_fails,
):
    alerts, _, runtime_reports = _configure_chat_endpoint(
        monkeypatch, RuntimeError("unused"),
    )
    monkeypatch.setattr(api_module, "get_api_key", lambda _provider: api_key)
    provider = Mock(side_effect=AssertionError("Provider must not be invoked"))
    monkeypatch.setattr(api_module, "stream_agent_studio_run", provider)
    report = Mock(
        side_effect=RuntimeError("capture unavailable") if capture_fails else None,
        return_value=True,
    )
    monkeypatch.setattr(http_errors, "report_runtime_exception", report)
    caplog.set_level(logging.ERROR, logger=api_module.logger.name)
    request = _chat_request()
    request.messages[0].content = "private prompt sk-test-secret-credential"

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(api_module.chat_with_opus(
            request=request,
            user={"email": "curator@example.org", "sub": "private-auth-sub"},
        ))

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Chat service not properly configured"
    provider.assert_not_called()
    report.assert_called_once()
    reported_exc = report.call_args.args[0]
    assert type(reported_exc) is RuntimeError
    assert str(reported_exc) == "OpenAI API key is not configured"
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert report.call_args.kwargs == {
        "component": "api",
        "operation": "sanitized_http_exception",
        "context": {
            "logger_name": api_module.logger.name,
            "status_code": 500,
            "log_level": logging.ERROR,
            "level_name": "ERROR",
        },
    }
    assert alerts == []
    assert runtime_reports == []
    error_logs = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(error_logs) == 1
    assert error_logs[0].sentry_skip_event is True
    for sensitive_value in (
        request.messages[0].content, "sk-test-secret-credential",
        "curator@example.org", "private-auth-sub", "trace-123",
    ):
        assert sensitive_value not in repr(report.call_args)
        assert sensitive_value not in caplog.text
        assert sensitive_value not in str(exc_info.value.detail)


def _assert_provider_context_preflight(event: dict) -> None:
    assert event["type"] == "PROVIDER_CONTEXT_PREFLIGHT"
    assert event["session_id"] == "agent-studio-session-1"
    assert event["turn_id"] == "opus-turn-1"
    assert event["trace_id"] == "12345678123456781234567812345678"
    assert event["operation"] == "agents_sdk_run"
    assert event["provider"] == "openai"
    assert event["model"] == "gpt-6.2-astra"
    assert event["model_live"] is False
    assert event["payload_summary"]["scope"] == "application_turn_before_session_restore"
    assert event["payload_summary"]["json_chars"] > 0


def _events_after_preflight(events: list[dict]) -> list[dict]:
    assert events
    _assert_provider_context_preflight(events[0])
    return events[1:]


def test_chat_with_opus_sanitizes_invalid_request_errors(monkeypatch, caplog):
    caplog.set_level(logging.WARNING, logger=api_module.logger.name)

    def _fake_get_db():
        yield SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(api_module, "get_db", _fake_get_db)
    monkeypatch.setattr(
        api_module,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        api_module,
        "_prepare_agent_studio_turn",
        lambda **_kwargs: (_ for _ in ()).throw(ValueError("session context exploded")),
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_module.chat_with_opus(
                request=_chat_request(),
                user={"email": "curator@example.org", "sub": "auth-sub"},
            )
        )

    assert exc_info.value.status_code == 400
    assert exc_info.value.detail == "Agent Studio chat request is invalid"
    assert "session context exploded" not in str(exc_info.value.detail)
    assert "session context exploded" in caplog.text


def test_chat_with_opus_hides_group_restricted_workshop_agent_without_selected_id(
    monkeypatch,
):
    from src.lib.config.groups_loader import get_valid_group_ids

    custom_agent_uuid = uuid4()
    db = SimpleNamespace(close=lambda: None)
    allowed_group_id, active_group_id = get_valid_group_ids()[:2]

    def _fake_get_db():
        yield db

    monkeypatch.setattr(api_module, "get_db", _fake_get_db)
    monkeypatch.setattr(
        api_module,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        api_module,
        "get_custom_agent_visible_to_user",
        lambda _db, _uuid, _user_id: SimpleNamespace(
            allowed_group_ids=[allowed_group_id]
        ),
    )
    monkeypatch.setattr(
        api_module,
        "get_groups_from_provider_groups",
        lambda _groups: [active_group_id],
    )
    monkeypatch.setattr(
        api_module,
        "_prepare_agent_studio_turn",
        lambda **_kwargs: pytest.fail("inaccessible workshop agent reached persistence"),
    )

    workshop = AgentWorkshopContext(
        custom_agent_id=str(custom_agent_uuid),
        custom_agent_updated_at="2026-09-04T00:00:00Z",
    )
    workshop.draft_fingerprint = workshop_draft_fingerprint(workshop)
    request = api_module.ChatRequest(
        messages=[api_module.ChatMessage(role="user", content="Review this prompt")],
        context=api_module.ChatContext(
            active_tab="agent_workshop",
            agent_workshop=workshop,
        ),
    )

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_module.chat_with_opus(
                request=request,
                user={"sub": "auth-sub", "cognito:groups": ["provider-group-a"]},
            )
        )

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == "Agent not found"


def test_chat_with_opus_reports_sanitized_persistence_errors_and_closes_session(
    monkeypatch,
):
    raw_error = RuntimeError("sensitive persisted request payload")
    calls: dict[str, object] = {}

    class _FakeDb:
        def close(self):
            calls["closed"] = True

    def _fake_get_db():
        yield _FakeDb()

    def _report_runtime_exception(exc, *, component, operation, context):
        calls["reported"] = {
            "exc": exc,
            "component": component,
            "operation": operation,
            "context": context,
        }
        return True

    monkeypatch.setattr(api_module, "get_db", _fake_get_db)
    monkeypatch.setattr(
        api_module,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )
    monkeypatch.setattr(
        api_module,
        "_prepare_agent_studio_turn",
        lambda **_kwargs: (_ for _ in ()).throw(raw_error),
    )
    monkeypatch.setattr(http_errors, "report_runtime_exception", _report_runtime_exception)

    with pytest.raises(HTTPException) as exc_info:
        asyncio.run(
            api_module.chat_with_opus(
                request=_chat_request(),
                user={"email": "curator@example.org", "sub": "auth-sub"},
            )
        )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to persist Agent Studio chat request"
    assert "sensitive persisted request payload" not in str(exc_info.value.detail)
    assert calls["closed"] is True
    assert calls["reported"] == {
        "exc": raw_error,
        "component": "api",
        "operation": "sanitized_http_exception",
        "context": {
            "logger_name": api_module.logger.name,
            "status_code": 500,
            "log_level": logging.ERROR,
            "level_name": "ERROR",
        },
    }


def test_chat_with_opus_sanitizes_bad_request_errors(monkeypatch):
    raw_message = (
        "Bad request: {'type': 'error', 'error': {'type': 'invalid_request_error', "
        "'message': 'Bad body'}, 'request_id': 'req_test_123'}"
    )
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(
        monkeypatch,
        _make_bad_request_error(raw_message),
    )

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )

    events = asyncio.run(_consume_stream(response))

    output_events = _events_after_preflight(events)

    assert output_events == [
        {
            "type": "ERROR",
            "session_id": "agent-studio-session-1",
            "turn_id": "opus-turn-1",
            "trace_id": "12345678123456781234567812345678",
            "message": "Agent Studio could not complete the model request. Please review the last step and retry.",
            "error_source": "openai",
        }
    ]
    assert "req_test_123" not in output_events[0]["message"]
    assert alerts == []
    assert logger_errors == []
    assert runtime_reports[0][1]["operation"] == "openai_bad_request"
    assert runtime_reports[0][1]["tags"] == {
        "phase": "agents_sdk_run",
        "provider": "openai",
    }
    assert runtime_reports[0][1]["context"] == {"model": "gpt-6.2-astra"}


def test_chat_with_opus_sanitizes_api_errors(monkeypatch):
    raw_message = (
        "API error: {'type': 'error', 'error': {'details': None, 'type': 'api_error', "
        "'message': 'Internal server error'}, 'request_id': 'req_test_456'}"
    )
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(
        monkeypatch,
        _make_api_error(raw_message),
    )

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )

    events = asyncio.run(_consume_stream(response))

    output_events = _events_after_preflight(events)

    assert output_events == [
        {
            "type": "ERROR",
            "session_id": "agent-studio-session-1",
            "turn_id": "opus-turn-1",
            "trace_id": "12345678123456781234567812345678",
            "message": "The model service had a temporary problem. Check any completed tool actions before retrying.",
            "error_source": "openai",
        }
    ]
    assert "req_test_456" not in output_events[0]["message"]
    assert alerts == []  # Canonical runtime capture owns this failure; no SNS task.
    assert logger_errors[0][0][0] == "OpenAI Agent Studio API error: %s"
    assert logger_errors[0][1]["exc_info"] is True
    assert logger_errors[0][1]["extra"] == {"sentry_skip_event": True}
    assert runtime_reports[0][1]["operation"] == "openai_provider_failure"


def test_chat_with_opus_preserves_context_overflow_branch(monkeypatch):
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(
        monkeypatch,
        _make_bad_request_error("Prompt is too long and exceeded the token limit"),
    )

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )

    events = asyncio.run(_consume_stream(response))

    output_events = _events_after_preflight(events)

    assert output_events == [
        {
            "type": "CONTEXT_OVERFLOW",
            "session_id": "agent-studio-session-1",
            "turn_id": "opus-turn-1",
            "trace_id": "12345678123456781234567812345678",
            "message": "The conversation exceeded the model context. Use a bounded recall tool or start a new chat.",
            "error_source": "openai",
        }
    ]
    assert alerts == []
    assert logger_errors == []
    assert runtime_reports == []


@pytest.mark.parametrize(
    ("error", "event_type", "error_source"),
    [
        (
            api_module.ModelRefusalError("sensitive refusal details"),
            "REFUSAL",
            "model_refusal",
        ),
        (
            api_module.ModelBehaviorError(
                "Responses stream ended with terminal event `response.incomplete`."
            ),
            "INCOMPLETE",
            "openai",
        ),
    ],
)
def test_chat_with_opus_preserves_typed_non_crash_terminal_outcomes(
    monkeypatch,
    error,
    event_type,
    error_source,
):
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(monkeypatch, error)

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )
    events = asyncio.run(_consume_stream(response))
    output_events = _events_after_preflight(events)

    assert output_events[0]["type"] == event_type
    assert output_events[0]["error_source"] == error_source
    assert "sensitive refusal details" not in output_events[0]["message"]
    assert alerts == []
    assert logger_errors == []
    assert runtime_reports == []


def test_chat_with_opus_sanitizes_unexpected_errors(monkeypatch):
    raw_message = "stream exploded while completing Agent Studio response"
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(
        monkeypatch,
        RuntimeError(raw_message),
    )

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )

    events = asyncio.run(_consume_stream(response))

    output_events = _events_after_preflight(events)

    assert output_events == [
        {
            "type": "ERROR",
            "session_id": "agent-studio-session-1",
            "turn_id": "opus-turn-1",
            "trace_id": "12345678123456781234567812345678",
            "message": "Agent Studio ran into an unexpected problem. Check completed actions before retrying.",
            "error_source": "RuntimeError",
        }
    ]
    assert raw_message not in output_events[0]["message"]
    assert alerts == []
    assert logger_errors[0][0][0] == "Agent Studio OpenAI stream error: %s"
    assert logger_errors[0][1]["exc_info"] is True
    assert logger_errors[0][1]["extra"] == {"sentry_skip_event": True}
    assert runtime_reports[0][1]["operation"] == "openai_stream_failure"


def test_chat_with_opus_reports_turn_limit_without_leaking_sdk_detail(monkeypatch):
    raw_message = "turn limit reached after sensitive tool activity"
    alerts, logger_errors, runtime_reports = _configure_chat_endpoint(
        monkeypatch,
        api_module.MaxTurnsExceeded(raw_message),
    )

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )
    events = asyncio.run(_consume_stream(response))
    output_events = _events_after_preflight(events)

    assert output_events == [
        {
            "type": "ERROR",
            "session_id": "agent-studio-session-1",
            "turn_id": "opus-turn-1",
            "trace_id": "12345678123456781234567812345678",
            "message": "I could not finish within this turn. Ask me to continue with the remaining work. Any verification is incomplete; review any proposed changes before applying them.",
            "error_source": "turn_limit",
        }
    ]
    assert raw_message not in output_events[0]["message"]
    assert alerts == []
    assert logger_errors == []
    assert runtime_reports[0][1]["operation"] == "openai_turn_limit_exceeded"
    assert runtime_reports[0][1]["tags"] == {
        "phase": "agents_sdk_run",
        "provider": "openai",
    }


def test_chat_preflight_sizes_visible_tool_schemas_apart_from_deferred_catalog(monkeypatch):
    captured = {}
    tool_definition = {
        "name": "inspect_catalog",
        "description": "Inspect the authorized catalog",
        "input_schema": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "additionalProperties": False,
        },
    }
    _configure_chat_endpoint(
        monkeypatch,
        api_module.ModelRefusalError("expected typed refusal"),
    )
    monkeypatch.setattr(
        api_module,
        "_get_all_opus_tools",
        lambda _context=None: [tool_definition],
    )

    def _capture_preflight(**kwargs):
        captured.update(kwargs)
        return {
            "operation": kwargs["operation"],
            "json_chars": 100,
            "estimated_tokens": 25,
            "threshold": None,
            "largest_paths": [],
        }

    monkeypatch.setattr(api_module, "provider_context_preflight", _capture_preflight)

    response = asyncio.run(
        api_module.chat_with_opus(
            request=_chat_request(),
            user={"email": "curator@example.org", "sub": "auth-sub"},
        )
    )
    asyncio.run(_consume_stream(response))

    assert captured["payload"]["instructions"] == "system prompt"
    assert captured["payload"]["input"] == [
        {"role": "user", "content": "Please help"}
    ]
    # The only authorized tool is deferred behind hosted tool search: it is
    # transported, not model-visible, so it is sized apart from the visible surface.
    assert captured["payload"]["initially_visible_tools"] == []
    assert "tools" not in captured["payload"]
    deferred = captured["metadata"]["deferred_tool_definitions"]
    assert deferred["count"] == 1
    assert deferred["json_chars"] == len(json.dumps([tool_definition], sort_keys=True))
    assert deferred["loaded_status"] == "provider_managed"
    assert {
        key: value
        for key, value in captured["payload"]["tool_search"].items()
        if not key.startswith("authorization_")
    } == {
        "forced_tool_name": None,
        "candidate_count": 1,
        "eager_count": 0,
        "deferred_count": 1,
        "namespace_count": 1,
    }
    assert captured["payload"]["tool_search"]["authorization_fingerprint"].startswith(
        "sha256:"
    )
    assert captured["payload"]["tool_search"]["authorization_filtered_count"] == 0


def test_capability_catalog_dependency_failure_is_reported_without_resource_leak(
    monkeypatch,
):
    reports = []
    monkeypatch.setattr(
        api_module,
        "SessionLocal",
        lambda: SimpleNamespace(close=lambda: None),
    )
    monkeypatch.setattr(
        api_module,
        "search_capabilities",
        lambda **_kwargs: (_ for _ in ()).throw(
            RuntimeError("secret agent ca_not_authorized")
        ),
    )
    monkeypatch.setattr(
        api_module,
        "_report_agent_studio_exception_once",
        lambda exc, **kwargs: reports.append((exc, kwargs)) or True,
    )

    result = asyncio.run(
        api_module._handle_tool_call(
            tool_name="search_studio_capabilities",
            tool_input={},
            context=None,
            user_email="curator@example.org",
            user_auth_sub="auth-sub",
            user_db_id=7,
            active_group_ids=[],
        )
    )

    assert result == {
        "success": False,
        "error": "The authenticated capability catalog is temporarily unavailable.",
        "code": "catalog_unavailable",
    }
    assert reports[0][1]["context"] == {
        "authorization_phase": "catalog_build",
        "active_tab": "agents",
        "artifact_kind": "agent",
    }
    assert "ca_not_authorized" not in str(result)


def test_application_continuation_reaches_model_without_rewriting_curator_turn(monkeypatch):
    from src.lib.agent_studio.application_events import ApplicationEvent, application_event_instruction

    _configure_chat_endpoint(monkeypatch, RuntimeError("unused"))
    event = ApplicationEvent(kind="draft_applied", event_id=uuid4())
    instruction = application_event_instruction(event)
    monkeypatch.setattr(api_module, "_prepare_agent_studio_turn", lambda **_: api_module.PreparedAgentStudioTurn(
        session_id="agent-studio-session-1", turn_id="application-turn", user_message=instruction,
        requested_context_session_id=None, input_role="flow", user_turn_created=False,
    ))
    captured = []

    async def runtime(**kwargs):
        captured.extend(kwargs["input_items"])
        kwargs["state"].assistant_text_parts.append("Changes applied.")
        yield {"type": "TEXT_DELTA", "delta": "Changes applied."}

    monkeypatch.setattr(api_module, "stream_agent_studio_run", runtime)
    request = _chat_request()
    request.application_event = event

    async def scenario():
        response = await api_module.chat_with_opus(request, user={"sub": "owner"})
        await _consume_stream(response)

    asyncio.run(scenario())
    assert captured == [
        {"role": "developer", "content": instruction},
    ]


def test_stop_is_owned_turn_scoped_and_persists_partial_response(monkeypatch):
    _configure_chat_endpoint(monkeypatch, RuntimeError('unused'))
    saved = []
    monkeypatch.setattr(api_module, '_persist_completed_agent_studio_turn',
        lambda **kwargs: saved.append(kwargs) or SimpleNamespace(trace_id='trace-stopped'))

    async def scenario():
        started = asyncio.Event()
        async def runtime(**kwargs):
            kwargs['state'].assistant_text_parts.append('Partial useful answer')
            yield {'type': 'TEXT_DELTA', 'delta': 'Partial useful answer'}
            started.set()
            await kwargs['cancel_event'].wait()
        monkeypatch.setattr(api_module, 'stream_agent_studio_run', runtime)
        response = await api_module.chat_with_opus(_chat_request(), user={'sub': 'owner'})
        consumer = asyncio.create_task(_consume_stream(response))
        await asyncio.wait_for(started.wait(), timeout=2)
        request = api_module.StopAgentStudioRequest(session_id='agent-studio-session-1', turn_id='opus-turn-1')
        with pytest.raises(HTTPException) as forbidden:
            await api_module.stop_agent_studio_chat(request, user={'sub': 'someone-else'})
        assert forbidden.value.status_code == 403
        with pytest.raises(HTTPException) as stale:
            await api_module.stop_agent_studio_chat(request.model_copy(update={'turn_id': 'older-turn'}), user={'sub': 'owner'})
        assert stale.value.status_code == 409
        run = await api_module.executable_run_manager.get_active_session_run(request.session_id)
        assert not run.cancel_event.is_set()
        assert await api_module.stop_agent_studio_chat(request, user={'sub': 'owner'}) == {'status': 'stopping'}
        events = await asyncio.wait_for(consumer, timeout=2)
        assert events[-1]['type'] == 'INCOMPLETE'
        assert events[-1]['error_source'] == 'cancelled'
        assert saved[0]['assistant_message'] == 'Partial useful answer'
        assert saved[0]['payload_json']['interrupted'] is True
        assert run.status == 'cancelled'
    asyncio.run(scenario())
