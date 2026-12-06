"""Contract tests for Agent Studio ChatContext session_id support."""

from __future__ import annotations
from unittest.mock import AsyncMock

import json
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

from src.api import agent_studio as api_module
from src.lib.agent_studio.authoring_context import flow_draft_fingerprint
from src.lib.chat_history_repository import AGENT_STUDIO_CHAT_KIND, ChatMessageRecord


CONTEXT_SESSION_ID = "agent-studio-chatcontext-session"
CONTEXT_TURN_ID = "agent-studio-chatcontext-turn-1"


def _consume_sse_events(stream_response) -> list[dict]:
    if stream_response.status_code != 200:
        stream_response.read()
        raise AssertionError(stream_response.text)
    events: list[dict] = []
    for line in stream_response.iter_lines():
        if not line.startswith("data: "):
            continue
        events.append(json.loads(line[6:]))
    return events


def _with_flow_fingerprint(payload: dict) -> dict:
    context = api_module.ChatContext.model_validate(payload["context"])
    payload["context"]["flow_draft_fingerprint"] = flow_draft_fingerprint(context)
    return payload


def test_chat_context_model_round_trips_session_id():
    context = api_module.ChatContext.model_validate(
        {
            "trace_id": "trace-123",
            "session_id": "assistant-session-123",
            "active_tab": "agents",
        }
    )

    assert context.session_id == "assistant-session-123"
    assert context.model_dump(exclude_none=True)["session_id"] == "assistant-session-123"


def test_chat_context_model_round_trips_flow_entry_node_id():
    context = api_module.ChatContext.model_validate(
        {
            "active_tab": "flows",
            "flow_definition": {
                "version": "1.1",
                "entry_node_id": "task_input_0",
                "nodes": [],
                "edges": [],
            },
        }
    )

    assert context.flow_definition is not None
    assert context.flow_definition.entry_node_id == "task_input_0"


def test_agent_studio_chat_endpoint_round_trips_context_session_id(
    contract_client,
    chat_contract_auth_headers,
    monkeypatch,
):
    captured: dict[str, Any] = {}

    monkeypatch.setattr(api_module, "get_api_key", lambda _provider: "test-key")
    monkeypatch.setattr(
        api_module, "_build_opus_system_prompt",
        lambda **_kwargs: api_module.prompt_builder.AgentStudioPrompt("system prompt", None),
    )
    monkeypatch.setattr(api_module, "_load_agent_studio_system_prompt_template", lambda: "system prompt template")
    monkeypatch.setattr(api_module, "_get_all_opus_tools", lambda _context=None: [])
    monkeypatch.setattr(api_module, "set_workflow_user_context", lambda **_kwargs: None)
    monkeypatch.setattr(api_module, "clear_workflow_user_context", lambda: None)
    monkeypatch.setattr(
        api_module,
        "set_current_flow_context",
        lambda flow_context: captured.setdefault("flow_context", flow_context),
    )
    monkeypatch.setattr(api_module, "clear_current_flow_context", lambda: None)
    monkeypatch.setattr(
        api_module,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=1)),
    )

    def _fake_get_db():
        yield SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(api_module, "get_db", _fake_get_db)

    def _prepare_turn(*, request, **_kwargs):
        captured["request_context_session_id"] = request.context.session_id
        return api_module.PreparedAgentStudioTurn(
            session_id=CONTEXT_SESSION_ID,
            turn_id=CONTEXT_TURN_ID,
            user_message=request.messages[-1].content,
            requested_context_session_id=request.context.session_id,
            user_turn_created=False,
        )

    def _persist_turn(*, payload_json, trace_id, **_kwargs):
        captured["assistant_payload"] = payload_json
        captured["assistant_trace_id"] = trace_id
        return ChatMessageRecord(
            message_id=uuid4(),
            session_id=CONTEXT_SESSION_ID,
            chat_kind=AGENT_STUDIO_CHAT_KIND,
            turn_id=CONTEXT_TURN_ID,
            role="assistant",
            message_type="text",
            content="Stored answer",
            payload_json=payload_json,
            trace_id=trace_id,
            created_at=api_module.datetime.utcnow(),
        )

    monkeypatch.setattr(api_module, "_prepare_agent_studio_turn", _prepare_turn)
    monkeypatch.setattr(api_module, "_persist_completed_agent_studio_turn", _persist_turn)
    async def _fake_openai_runtime(**kwargs):
        captured["runtime"] = kwargs
        kwargs["state"].assistant_text_parts.append("Stored answer")
        kwargs["state"].response_id = "resp-context-1"
        yield {"type": "TEXT_DELTA", "delta": "Stored answer"}

    monkeypatch.setattr(api_module, "stream_agent_studio_run", _fake_openai_runtime)

    with contract_client.stream(
        "POST",
        "/api/agent-studio/chat",
        headers=chat_contract_auth_headers,
        json=_with_flow_fingerprint({
            "messages": [{"role": "user", "content": "Please analyze this trace"}],
            "context": {
                "trace_id": "trace-123",
                "session_id": "assistant-session-123",
                "active_tab": "flows",
                "flow_name": "Entry Context Flow",
                "flow_definition": {
                    "version": "1.1",
                    "nodes": [
                        {
                            "id": "task_input_0",
                            "position": {"x": 250, "y": 100},
                            "node_type": "task_input",
                            "agent_id": "task_input",
                            "agent_display_name": "Initial Instructions",
                            "task_instructions": "Extract alleles.",
                            "output_key": "task_input",
                        },
                        {
                            "id": "allele_1",
                            "position": {"x": 250, "y": 280},
                            "node_type": "agent",
                            "agent_id": "allele_extractor",
                            "agent_display_name": "Allele Extractor",
                            "output_key": "alleles",
                        },
                    ],
                    "edges": [
                        {
                            "id": "control_1",
                            "source": "task_input_0",
                            "target": "allele_1",
                            "role": "control_flow",
                        }
                    ],
                },
            },
        }),
    ) as response:
        events = _consume_sse_events(response)

    assert response.status_code == 200, response.text
    # PROVIDER_CONTEXT_PREFLIGHT is token-budget observability emitted before each
    # provider call (96ab9632); filter it to assert the meaningful stream.
    assert any(event["type"] == "PROVIDER_CONTEXT_PREFLIGHT" for event in events)
    assert [
        event["type"] for event in events if event["type"] != "PROVIDER_CONTEXT_PREFLIGHT"
    ] == ["TEXT_DELTA", "DONE"]
    assert all(event["session_id"] == CONTEXT_SESSION_ID for event in events)
    assert captured["request_context_session_id"] == "assistant-session-123"
    assert captured["flow_context"]["entry_node_id"] == "task_input_0"
    assert captured.get("assistant_trace_id")
    assert captured["assistant_trace_id"] != "trace-123"
    assistant_payload = captured["assistant_payload"]
    assert isinstance(assistant_payload, dict)
    assert assistant_payload["trace_capture"] == {
        "status": "captured",
        "trace_id": captured["assistant_trace_id"],
        "source_trace_id": "trace-123",
        "error": None,
    }
    assert assistant_payload["seed_session_id"] == "assistant-session-123"
    assert assistant_payload["provider_run"]["provider"] == "openai"
    from src.lib.config.models_loader import get_model
    from src.lib.openai_agents.config import get_agent_studio_openai_model

    # The record names the model actually called: the catalog entry for the configured
    # Studio model (a replaced id resolves to the entry replacing it, ALL-1708).
    assert assistant_payload["provider_run"]["model"] == get_model(get_agent_studio_openai_model()).model_id
    assert assistant_payload["provider_run"]["response_id"] == "resp-context-1"
