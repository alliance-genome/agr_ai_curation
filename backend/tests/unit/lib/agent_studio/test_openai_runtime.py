"""Focused contract tests for the Agent Studio OpenAI Agents SDK adapter."""

import asyncio
from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import httpx2
import pytest
from agents import FunctionTool, ToolSearchTool

from src.lib.agent_studio import openai_runtime as runtime
from src.lib.openai_agents.config import PromptCacheIdentity, build_prompt_cache_key

_STUDIO_CACHE = PromptCacheIdentity(agent_key="agent_studio_authoring", static_prompt="Studio template")

@pytest.fixture(autouse=True)
def _capacity_fixture(monkeypatch):
    from unittest.mock import AsyncMock
    monkeypatch.setenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", '{"gpt-test":{"context_window_tokens":1050000,"max_input_tokens":922000,"max_output_tokens":128000}}')
    monkeypatch.setattr("src.lib.openai_agents.context_capacity.NativeCapacityRequest.count", AsyncMock(return_value=1000))





@pytest.mark.asyncio
@pytest.mark.parametrize("surface", ["agent_studio", "benchmark_assistant"])
async def test_real_sdk_studio_model_boundary_receives_trusted_accounting(monkeypatch, surface):
    from unittest.mock import Mock
    from agents import RunConfig
    from src.lib.cost_ledger import runtime_writes
    from src.lib.cost_ledger.runtime_context import current_runtime_cost_context
    from tests.unit.lib.openai_agents.test_model_request_measurement import FakeResponsesHTTPModel, _final

    model = FakeResponsesHTTPModel([_final()])
    provider = SimpleNamespace(get_model=lambda _name: model)
    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: SimpleNamespace(provider=provider))
    monkeypatch.setattr(runtime, "_run_config", lambda **_kwargs: RunConfig(model_provider=provider, tracing_disabled=True))
    monkeypatch.setattr(runtime, "_studio_trace_scope", lambda **_kwargs: nullcontext())
    captured = []
    sink = Mock()
    def reserve(measurement):
        context = current_runtime_cost_context()
        captured.append((context, measurement))
        return sink if context is not None else None
    monkeypatch.setattr(runtime_writes, "reserve_runtime_request", reserve)
    async def close(*_args, **_kwargs):
        pass
    monkeypatch.setattr(runtime, "close_owned_openai_resources", close)
    state = runtime.AgentStudioRunState(trace_id="studio-fixture", cost_run_id="persisted-turn")
    async for _ in runtime.stream_agent_studio_run(
        instructions="Synthetic test", input_items=[{"role": "user", "content": "Synthetic test"}],
        tools=[], state=state, session_id="owned-session", user_id="auth-sub", max_turns=1,
        model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=100, prompt_cache=_STUDIO_CACHE),
        surface=surface,
    ):
        assert current_runtime_cost_context() is None
    assert len(captured) == 1
    context, measurement = captured[0]
    if surface == "agent_studio":
        assert context.owner_subject == "auth-sub"
        assert context.session_id == "owned-session" and context.run_id == "persisted-turn"
        assert context.invocation_id and context.parent_invocation_id is None
        assert measurement["agent_id"] == "agent_studio_authoring"
        assert sink.finish.call_args.kwargs["usage"].total_tokens == 940
    else:
        assert context is None
        sink.finish.assert_not_called()
    assert current_runtime_cost_context() is None


def _tool_definition(name: str) -> dict:
    return {
        "name": name,
        "description": f"Run {name}",
        "input_schema": {
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "additionalProperties": False,
        },
    }


def test_model_settings_pin_openai_reasoning_serial_tools_and_shared_retry():
    settings = runtime.build_agent_studio_model_settings(
        max_output_tokens=8192,
        tool_choice="save_flow",
        prompt_cache=_STUDIO_CACHE,
    )

    assert settings.reasoning.effort == "medium"
    assert settings.temperature is None
    assert settings.top_p is None
    assert settings.tool_choice == "save_flow"
    assert settings.parallel_tool_calls is False
    assert settings.truncation == "disabled"
    assert settings.max_tokens == 8192
    assert settings.store is True
    assert settings.include_usage is True
    assert settings.retry is not None


def test_tracked_sentry_span_treats_refusal_as_typed_outcome_without_content(monkeypatch):
    span = object()
    statuses = []
    data = []
    monkeypatch.setattr(runtime, "gen_ai_invoke_agent_span", lambda **_kwargs: nullcontext(span))
    monkeypatch.setattr(runtime, "set_sentry_span_status", lambda value, status: statuses.append((value, status)))
    monkeypatch.setattr(
        runtime,
        "set_redacted_ai_span_data",
        lambda value, key, payload: data.append((value, key, payload)),
    )

    with pytest.raises(runtime.ModelRefusalError):
        with runtime._tracked_agent_span(workflow="agent_studio_authoring"):
            raise runtime.ModelRefusalError("sensitive refusal details")

    assert statuses == [(span, "ok")]
    assert data[0] == (span, "ai_curation.agent_studio.outcome", "refusal")
    assert data[1][2] == {
        "phase": "agent_studio_authoring",
        "error_type": "ModelRefusalError",
    }
    assert "sensitive refusal details" not in repr(data)


@pytest.mark.parametrize(
    ("error", "expected_outcome"),
    [
        (
            runtime.ModelBehaviorError(
                "Responses stream ended with terminal event `response.incomplete`."
            ),
            "incomplete",
        ),
        (
            runtime.BadRequestError(
                "Request exceeded the context length token limit",
                response=httpx2.Response(
                    400,
                    request=httpx2.Request("POST", "https://api.openai.com/v1/responses"),
                ),
                body={},
            ),
            "context_overflow",
        ),
    ],
)
def test_tracked_sentry_span_treats_expected_terminal_outcomes_as_non_crashes(
    monkeypatch,
    error,
    expected_outcome,
):
    span = object()
    statuses = []
    data = []
    monkeypatch.setattr(runtime, "gen_ai_invoke_agent_span", lambda **_kwargs: nullcontext(span))
    monkeypatch.setattr(runtime, "set_sentry_span_status", lambda value, status: statuses.append((value, status)))
    monkeypatch.setattr(
        runtime,
        "set_redacted_ai_span_data",
        lambda value, key, payload: data.append((value, key, payload)),
    )

    with pytest.raises(type(error)):
        with runtime._tracked_agent_span(workflow="agent_studio_authoring"):
            raise error

    assert statuses == [(span, "ok")]
    assert data[0] == (
        span,
        "ai_curation.agent_studio.outcome",
        expected_outcome,
    )
    assert data[1][2]["error_type"] == type(error).__name__
    assert "Request exceeded" not in repr(data)


def test_tools_use_one_hosted_search_surface_and_keep_forced_tool_eager():
    state = runtime.AgentStudioRunState(trace_id="trace-1")

    async def execute(_name, _arguments, _call_id):
        raise AssertionError("tool should not execute while constructing the surface")

    tools, metrics = runtime.build_agent_studio_tools(
        [_tool_definition("save_flow"), _tool_definition("inspect_trace")],
        executor=execute,
        state=state,
        namespace_for_tool=lambda name: (
            "flow_authoring" if name == "save_flow" else "trace_overview",
            "Authorized capabilities",
        ),
        forced_tool_name="save_flow",
    )

    search_tool = next(tool for tool in tools if isinstance(tool, ToolSearchTool))
    assert search_tool.execution == "server"
    assert search_tool.description is None
    function_tools = [tool for tool in tools if isinstance(tool, FunctionTool)]
    assert len(function_tools) == 2
    assert next(tool for tool in function_tools if tool.name == "save_flow").defer_loading is False
    deferred = next(tool for tool in function_tools if tool.name != "save_flow")
    assert deferred.defer_loading is True
    assert "inspect_trace" in deferred.name
    assert metrics == {
        "candidate_count": 2,
        "eager_count": 1,
        "deferred_count": 1,
        "namespace_count": 1,
    }


def test_capability_search_and_studio_guide_stay_eager_without_eager_detail_catalog():
    state = runtime.AgentStudioRunState(trace_id="trace-catalog")

    async def execute(_name, _arguments, _call_id):
        raise AssertionError("tool should not execute while constructing the surface")

    tools, metrics = runtime.build_agent_studio_tools(
        [
            _tool_definition("search_studio_capabilities"),
            _tool_definition("read_studio_guide"),
            _tool_definition("get_studio_capability_detail"),
        ],
        executor=execute,
        state=state,
        namespace_for_tool=lambda _name: (
            "studio_capabilities",
            "Authenticated catalog",
        ),
    )

    function_tools = [tool for tool in tools if isinstance(tool, FunctionTool)]
    assert next(
        tool for tool in function_tools if tool.name == "search_studio_capabilities"
    ).defer_loading is False
    detail = next(
        tool for tool in function_tools if "get_studio_capability_detail" in tool.name
    )
    assert next(
        tool for tool in function_tools if tool.name == "read_studio_guide"
    ).defer_loading is False
    assert detail.defer_loading is True
    assert metrics["eager_count"] == 2
    assert metrics["deferred_count"] == 1


def test_function_tool_preserves_full_output_but_returns_bounded_provider_output():
    state = runtime.AgentStudioRunState(trace_id="trace-1")

    async def execute(name, arguments, call_id):
        assert (name, arguments, call_id) == ("save_flow", {"value": "draft"}, "call-1")
        return runtime.ToolExecutionResult(
            full_output={"success": True, "large_ui_payload": [1, 2, 3]},
            provider_output='{"success":true}',
        )

    tools, _ = runtime.build_agent_studio_tools(
        [_tool_definition("save_flow")],
        executor=execute,
        state=state,
        namespace_for_tool=lambda _name: ("flow_authoring", "Flow authoring"),
        forced_tool_name="save_flow",
    )
    tool = next(tool for tool in tools if isinstance(tool, FunctionTool))

    provider_output = asyncio.run(
        tool.on_invoke_tool(
            SimpleNamespace(tool_call_id="call-1"),
            '{"value":"draft"}',
        )
    )

    assert provider_output == '{"success":true}'
    assert state.executed_tools[0].output == {
        "success": True,
        "large_ui_payload": [1, 2, 3],
    }


@pytest.mark.parametrize("surface", ["agent_studio", "benchmark_assistant"])
def test_stream_translates_sdk_events_and_records_response_usage(monkeypatch, surface):
    captured = {}
    closed = []
    provider = object()
    resources = SimpleNamespace(provider=provider)
    state = runtime.AgentStudioRunState(
        trace_id="trace-1",
        executed_tools=[
            runtime.ExecutedTool(
                tool_name="save_flow",
                call_id="call-1",
                arguments={"value": "draft"},
                output={"success": True},
            )
        ],
    )

    class _TextDelta:
        def __init__(self, delta):
            self.delta = delta

    events = [
        SimpleNamespace(type="raw_response_event", data=_TextDelta("Done")),
        SimpleNamespace(type="run_item_stream_event", name="tool_search_called", item=None),
        SimpleNamespace(
            type="run_item_stream_event",
            name="tool_search_output_created",
            # Hosted tool search returns namespaces; the loaded count is their
            # member definitions, not the number of namespaces.
            item=SimpleNamespace(raw_item={
                "type": "tool_search_output",
                "tools": [{
                    "type": "namespace",
                    "name": "flow_authoring",
                    "description": "Flow authoring tools",
                    "tools": [
                        {"type": "function", "name": "save_flow", "parameters": {}},
                        {"type": "function", "name": "validate_flow", "parameters": {}},
                    ],
                }],
            }),
        ),
        SimpleNamespace(
            type="run_item_stream_event",
            name="tool_called",
            item=SimpleNamespace(
                type="tool_call_item",
                tool_name="flow_authoring.save_flow",
                call_id="call-1",
                raw_item={"arguments": '{"value":"draft"}'},
            ),
        ),
        SimpleNamespace(
            type="run_item_stream_event",
            name="tool_output",
            item=SimpleNamespace(type="tool_call_output_item", call_id="call-1", output="bounded"),
        ),
    ]

    class _Result:
        last_response_id = "resp-1"
        final_output = "Done"
        context_wrapper = SimpleNamespace(
            usage=SimpleNamespace(
                input_tokens=11,
                output_tokens=7,
                input_tokens_details=SimpleNamespace(cached_tokens=3),
                output_tokens_details=SimpleNamespace(reasoning_tokens=2),
            )
        )

        async def stream_events(self):
            for event in events:
                yield event

    def _run_streamed(agent, *, input, max_turns, run_config, session=None):
        captured.update(
            agent=agent,
            input=input,
            max_turns=max_turns,
            run_config=run_config,
        )
        return _Result()

    async def _close(value, **kwargs):
        closed.append((value, kwargs))

    monkeypatch.setattr(runtime, "ResponseTextDeltaEvent", _TextDelta)
    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: resources)
    monkeypatch.setattr(runtime, "close_owned_openai_resources", _close)
    monkeypatch.setattr(runtime.Runner, "run_streamed", _run_streamed)
    monkeypatch.setattr(runtime, "gen_ai_conversation_scope", lambda _session_id: nullcontext())
    def _sentry_span(**kwargs):
        captured["sentry"] = kwargs
        return nullcontext()

    monkeypatch.setattr(runtime, "gen_ai_invoke_agent_span", _sentry_span)

    async def collect():
        return [
            event
            async for event in runtime.stream_agent_studio_run(
                instructions="system",
                input_items=[{"role": "user", "content": "help"}],
                tools=[],
                state=state,
                session_id="session-1",
                user_id="user-1",
                max_turns=5,
                model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=1024, prompt_cache=_STUDIO_CACHE),
                surface=surface,
            )
        ]

    translated = asyncio.run(collect())

    assert [event["type"] for event in translated] == [
        "TEXT_DELTA",
        "TOOL_SEARCH",
        "TOOL_SEARCH_RESULT",
        "TOOL_USE",
        "TOOL_RESULT",
    ]
    assert translated[-1]["result"] == {"success": True}
    assert translated[-2]["tool_name"] == "save_flow"
    assert captured["agent"].model == "gpt-6.2-astra"
    assert captured["max_turns"] == 5
    assert captured["run_config"].model_provider is provider
    assert captured["run_config"].workflow_name == (
        "Agent Studio AI Chat" if surface == "agent_studio" else "Benchmark AI Chat"
    )
    assert captured["sentry"]["workflow"] == (
        "agent_studio_authoring" if surface == "agent_studio" else "benchmark_assistant"
    )
    from src.lib.observability.cost_context import get_agent_cost_identity
    assert get_agent_cost_identity(captured["agent"])["agent_id"] == captured["sentry"]["workflow"]
    assert "input_preview" not in captured["sentry"]
    assert captured["sentry"]["span_data"] == {
        f"ai_curation.{surface}.input_item_count": 1,
        f"ai_curation.{surface}.tool_count": 0,
    }
    assert state.assistant_text == "Done"
    assert state.response_id == "resp-1"
    assert (state.input_tokens, state.output_tokens) == (11, 7)
    assert (state.cached_input_tokens, state.reasoning_tokens) == (3, 2)
    assert translated[2]["loaded_tool_count"] == 2
    assert (state.tool_search_calls, state.tool_search_outputs, state.tool_search_loaded_tools) == (1, 1, 2)
    assert closed == [(resources, {"trace_id": "trace-1", "user_id": "user-1"})]


def test_stream_closes_owned_resources_when_runtime_construction_fails(monkeypatch):
    resources = SimpleNamespace(provider=object())
    state = runtime.AgentStudioRunState(trace_id="trace-construction")
    closed = []
    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: resources)
    monkeypatch.setattr(
        runtime,
        "_run_config",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("construction failed")),
    )

    async def _close(value, **kwargs):
        closed.append((value, kwargs))

    monkeypatch.setattr(runtime, "close_owned_openai_resources", _close)

    async def collect():
        return [
            event
            async for event in runtime.stream_agent_studio_run(
                instructions="system",
                input_items=[],
                tools=[],
                state=state,
                session_id="session-1",
                user_id="user-1",
                max_turns=1,
                model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=100, prompt_cache=_STUDIO_CACHE),
            )
        ]

    with pytest.raises(RuntimeError, match="construction failed"):
        asyncio.run(collect())
    assert closed == [
        (resources, {"trace_id": "trace-construction", "user_id": "user-1"})
    ]


def test_forced_tool_run_uses_sdk_runner_and_stops_after_submission(monkeypatch):
    captured = {}
    provider = object()
    resources = SimpleNamespace(provider=provider)
    state = runtime.AgentStudioRunState(trace_id="trace-suggestion")

    async def execute(name, arguments, call_id):
        assert (name, arguments, call_id) == (
            "submit_prompt_suggestion",
            {"value": "feedback"},
            "call-suggestion",
        )
        return runtime.ToolExecutionResult(
            full_output={"success": True, "suggestion_id": "suggestion-1"},
            provider_output='{"success":true}',
        )

    async def _run(agent, *, input, max_turns, run_config):
        captured.update(
            agent=agent,
            input=input,
            max_turns=max_turns,
            run_config=run_config,
        )
        await agent.tools[0].on_invoke_tool(
            SimpleNamespace(tool_call_id="call-suggestion"),
            '{"value":"feedback"}',
        )
        return SimpleNamespace(
            last_response_id="resp-suggestion",
            context_wrapper=SimpleNamespace(usage=None),
        )

    async def _close(_resources, **_kwargs):
        return None

    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: resources)
    monkeypatch.setattr(runtime, "close_owned_openai_resources", _close)
    monkeypatch.setattr(runtime.Runner, "run", _run)
    monkeypatch.setattr(runtime, "gen_ai_conversation_scope", lambda _session_id: nullcontext())
    monkeypatch.setattr(runtime, "gen_ai_invoke_agent_span", lambda **_kwargs: nullcontext())

    execution = asyncio.run(
        runtime.run_forced_agent_studio_tool(
            instructions="submit feedback",
            static_prompt="Studio template",
            input_items=[{"role": "user", "content": "feedback"}],
            tool_definition=_tool_definition("submit_prompt_suggestion"),
            executor=execute,
            state=state,
            session_id="suggestion-session",
            user_id="user-1",
            max_turns=2,
            max_output_tokens=512,
        )
    )

    assert execution is not None
    assert execution.output == {"success": True, "suggestion_id": "suggestion-1"}
    assert captured["agent"].tool_use_behavior == {"stop_at_tool_names": ["submit_prompt_suggestion"]}
    assert captured["agent"].model_settings.tool_choice == "submit_prompt_suggestion"
    assert captured["agent"].model_settings.parallel_tool_calls is False
    # ALL-1284: every suggestion run shares one stable key, not the per-run session id.
    assert captured["agent"].model_settings.extra_args == {
        "prompt_cache_key": build_prompt_cache_key(
            PromptCacheIdentity(
                agent_key="agent_studio_suggestion", static_prompt="Studio template"
            ),
            model=runtime.AGENT_STUDIO_OPENAI_MODEL,
        )
    }
    assert captured["run_config"].model_provider is provider
    assert captured["max_turns"] == 2
    assert state.response_id == "resp-suggestion"


def test_forced_tool_run_closes_owned_resources_when_runtime_construction_fails(
    monkeypatch,
):
    resources = SimpleNamespace(provider=object())
    state = runtime.AgentStudioRunState(trace_id="trace-suggestion-construction")
    closed = []

    async def execute(_name, _arguments, _call_id):
        raise AssertionError("tool must not execute")

    async def _close(value, **kwargs):
        closed.append((value, kwargs))

    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: resources)
    monkeypatch.setattr(runtime, "close_owned_openai_resources", _close)
    monkeypatch.setattr(
        runtime,
        "_run_config",
        lambda **_kwargs: (_ for _ in ()).throw(RuntimeError("construction failed")),
    )

    with pytest.raises(RuntimeError, match="construction failed"):
        asyncio.run(
            runtime.run_forced_agent_studio_tool(
                instructions="submit feedback",
                static_prompt="Studio template",
                input_items=[],
                tool_definition=_tool_definition("submit_prompt_suggestion"),
                executor=execute,
                state=state,
                session_id="suggestion-session",
                user_id="user-1",
                max_turns=2,
                max_output_tokens=512,
            )
        )
    assert closed == [
        (
            resources,
            {
                "trace_id": "trace-suggestion-construction",
                "user_id": "user-1",
            },
        )
    ]


@pytest.mark.parametrize("tool_name,contract", [
    ("propose_workshop_draft_update", "workshop_authoring_proposal.v1"),
    ("propose_flow_draft_update", "flow_authoring_proposal.v1"),
    ("propose_paper_reference_draft", "paper_reference_proposal.v1"),
    ("propose_experiment_draft", "experiment_draft_proposal.v1"),
])
def test_proposal_review_stops_only_after_valid_repair(tool_name, contract):
    state = runtime.AgentStudioRunState(trace_id="review-test")
    output = {"contract_version": contract, "success": False, "valid": False, "pending_user_approval": False}
    async def executor(*_args):
        return runtime.ToolExecutionResult(full_output=dict(output), provider_output="bounded result")
    tool = runtime._build_function_tool(_tool_definition(tool_name), executor=executor, state=state)
    behavior = runtime._proposal_review_behavior(state)
    asyncio.run(tool.on_invoke_tool(SimpleNamespace(tool_call_id="invalid"), '{}'))
    assert behavior(None, []).is_final_output is False
    output.update(success=True, valid=True, pending_user_approval=True)
    asyncio.run(tool.on_invoke_tool(SimpleNamespace(tool_call_id="repaired"), '{}'))
    result = behavior(None, [])
    assert result.is_final_output is True
    assert 'Apply changes' in result.final_output
    assert 'Nothing has been saved' in result.final_output
    output.update(pending_user_approval=False)
    asyncio.run(tool.on_invoke_tool(SimpleNamespace(tool_call_id="no_change"), '{}'))
    assert behavior(None, []).is_final_output is False


def test_sdk_accepts_review_on_last_allowed_model_turn_without_another_request():
    from agents import Agent, Model, ModelResponse, RunConfig, Runner, Usage
    from openai.types.responses import ResponseFunctionToolCall

    class ProposalModel(Model):
        calls = 0
        async def get_response(self, *args, **kwargs):
            self.calls += 1
            assert self.calls == 1
            return ModelResponse(output=[ResponseFunctionToolCall(
                id="fc_review", call_id="review", name="propose_workshop_draft_update",
                arguments='{}', type="function_call",
            )], usage=Usage(), response_id="response-review")
        async def stream_response(self, *args, **kwargs):
            raise AssertionError("This regression exercises the SDK turn-limit boundary")
            yield

    state = runtime.AgentStudioRunState(trace_id="last-turn")
    async def executor(*_args):
        return runtime.ToolExecutionResult(full_output={
            "contract_version": "workshop_authoring_proposal.v1", "success": True,
            "valid": True, "pending_user_approval": True,
        }, provider_output='{"valid":true}')
    tool = runtime._build_function_tool(_tool_definition("propose_workshop_draft_update"),
        executor=executor, state=state)
    model = ProposalModel()
    result = asyncio.run(Runner.run(Agent(name="Review", model=model, tools=[tool],
        tool_use_behavior=runtime._proposal_review_behavior(state)), "Make a draft",
        max_turns=1, run_config=RunConfig(tracing_disabled=True)))
    assert model.calls == 1
    assert 'Apply changes' in result.final_output


def test_streamed_invalid_then_valid_proposal_finishes_on_last_turn(monkeypatch, isolated_agent_history):
    from agents import Model, RunConfig
    from openai.types.responses import Response, ResponseCompletedEvent, ResponseFunctionToolCall

    class ProposalModel(Model):
        calls = 0
        async def get_response(self, *args, **kwargs):
            raise AssertionError("Must exercise streaming")
        async def stream_response(self, *args, **kwargs):
            self.calls += 1
            assert self.calls <= 2
            response = Response.model_construct(
                id=f"response-{self.calls}", created_at=0, model="gpt-6.2-astra",
                object="response", status="completed", usage=None,
                output=[ResponseFunctionToolCall(
                    id=f"fc_{self.calls}", call_id=f"call_{self.calls}",
                    name="propose_workshop_draft_update", arguments='{}', type="function_call",
                )],
            )
            yield ResponseCompletedEvent(type="response.completed", sequence_number=0, response=response)

    model = ProposalModel()
    state = runtime.AgentStudioRunState(trace_id="streamed-review")
    async def executor(*_args):
        valid = model.calls == 2
        return runtime.ToolExecutionResult(full_output={
            "contract_version": "workshop_authoring_proposal.v1", "success": valid,
            "valid": valid, "pending_user_approval": valid,
        }, provider_output='{"valid":' + str(valid).lower() + '}')
    tool = runtime._build_function_tool(_tool_definition("propose_workshop_draft_update"),
        executor=executor, state=state)
    provider = SimpleNamespace(get_model=lambda _name: model)
    monkeypatch.setattr(runtime, 'build_owned_openai_responses_resources', lambda: SimpleNamespace(provider=provider))
    monkeypatch.setattr(runtime, '_run_config', lambda **_kwargs: RunConfig(model_provider=provider, tracing_disabled=True))
    async def close(*_args, **_kwargs): pass
    monkeypatch.setattr(runtime, 'close_owned_openai_resources', close)
    async def collect():
        return [event async for event in runtime.stream_agent_studio_run(
            instructions="Prepare one change", input_items=[{"role":"user","content":"Stocks and source"}],
            tools=[tool], state=state, session_id="test", user_id="test", max_turns=2,
            model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=100, prompt_cache=_STUDIO_CACHE),
        )]
    events = asyncio.run(collect())
    results = [event for event in events if event['type'] == 'TOOL_RESULT']
    assert [event['result']['valid'] for event in results] == [False, True]
    assert events[-1]['type'] == 'TEXT_DELTA'
    assert 'Apply changes' in events[-1]['delta']
    assert model.calls == 2


def test_stop_cancels_sdk_while_waiting_and_finishes_cleanup(monkeypatch):
    async def scenario():
        stop = asyncio.Event()
        started = asyncio.Event()
        drained = asyncio.Event()
        closed = []
        calls = []
        active = []
        @contextmanager
        def observation(**kwargs):
            assert kwargs["trace_context"] == {"trace_id": "a" * 32}
            active.append("trace")
            try:
                yield
            finally:
                active.pop()
        @contextmanager
        def attributes(**kwargs):
            assert kwargs["session_id"] == "session"
            assert kwargs["user_id"] == "owner"
            active.append("attributes")
            try:
                yield
            finally:
                active.pop()
        monkeypatch.setattr(runtime, "get_langfuse", lambda: SimpleNamespace(start_as_current_observation=observation))
        monkeypatch.setattr(runtime, "is_openai_agents_tracing_enabled", lambda: True)
        monkeypatch.setattr(runtime, "propagate_attributes", attributes)
        class Result:
            last_response_id = None
            context_wrapper = None
            final_output = None
            def cancel(self):
                calls.append('cancel')
                drained.set()
            async def stream_events(self):
                assert active == ["trace", "attributes"]
                started.set()
                await drained.wait()
                if False:
                    yield None
        monkeypatch.setattr(runtime.Runner, 'run_streamed', lambda *_args, **_kwargs: Result())
        resources = SimpleNamespace(provider=object())
        monkeypatch.setattr(runtime, 'build_owned_openai_responses_resources', lambda: resources)
        monkeypatch.setattr(runtime, '_run_config', lambda **_kwargs: None)
        monkeypatch.setattr(runtime, '_tracked_agent_span', lambda **_kwargs: nullcontext())
        async def close(*_args, **_kwargs):
            assert not active
            closed.append(True)
        monkeypatch.setattr(runtime, 'close_owned_openai_resources', close)
        async def consume():
            return [event async for event in runtime.stream_agent_studio_run(
                instructions='help', input_items=[], tools=[], state=runtime.AgentStudioRunState(trace_id='a' * 32),
                session_id='session', user_id='owner', max_turns=2,
                model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=100, prompt_cache=_STUDIO_CACHE), cancel_event=stop,
            )]
        task = asyncio.create_task(consume())
        await asyncio.wait_for(started.wait(), timeout=2)
        stop.set()
        assert await asyncio.wait_for(task, timeout=2) == []
        assert calls == ['cancel']
        assert closed == [True]
    asyncio.run(scenario())


@pytest.mark.parametrize("error", [None, RuntimeError("turn limit"), asyncio.CancelledError()])
def test_studio_trace_correlates_user_session_and_unwinds_on_all_outcomes(monkeypatch, error):
    from contextlib import contextmanager
    active = []
    observed = {}

    @contextmanager
    def observation(**kwargs):
        observed["trace"] = kwargs
        active.append("trace")
        try:
            yield
        finally:
            active.pop()

    @contextmanager
    def attributes(**kwargs):
        observed["attributes"] = kwargs
        active.append("attributes")
        try:
            yield
        finally:
            active.pop()

    monkeypatch.setattr(runtime, "get_langfuse", lambda: SimpleNamespace(start_as_current_observation=observation))
    monkeypatch.setattr(runtime, "is_openai_agents_tracing_enabled", lambda: True)
    monkeypatch.setattr(runtime, "propagate_attributes", attributes)
    state = runtime.AgentStudioRunState(trace_id="a" * 32)
    try:
        with runtime._studio_trace_scope(state=state, session_id="session", user_id="curator"):
            assert active == ["trace", "attributes"]
            if error is not None:
                raise error
    except BaseException as exc:
        assert exc is error
    assert not active
    assert observed["trace"]["trace_context"] == {"trace_id": state.trace_id}
    assert observed["attributes"]["session_id"] == "session"
    assert observed["attributes"]["user_id"] == "curator"


def test_history_read_does_not_reuse_an_unrelated_studio_tool_result():
    state = runtime.AgentStudioRunState(trace_id="trace", executed_tools=[
        runtime.ExecutedTool(tool_name="save", call_id="saved", arguments={}, output={"saved": True})])
    assert runtime._execution_for_call(state, "history-read") is None
    assert runtime._execution_for_call(state, "saved").tool_name == "save"


def test_studio_trace_scope_binds_and_restores_history_identity(monkeypatch):
    from src.lib.context import agent_request_scope, get_current_user_id, get_current_session_id, get_current_trace_id
    monkeypatch.setattr(runtime, "_studio_langfuse_scope", lambda **kwargs: nullcontext())
    with agent_request_scope(user_id="outer", session_id="outer-chat", trace_id="outer-run"):
        with runtime._studio_trace_scope(state=runtime.AgentStudioRunState(trace_id="studio-run"), session_id="studio-chat", user_id="curator"):
            assert (get_current_user_id(), get_current_session_id(), get_current_trace_id()) == ("curator", "studio-chat", "studio-run")
        assert (get_current_user_id(), get_current_session_id(), get_current_trace_id()) == ("outer", "outer-chat", "outer-run")


def test_preparing_studio_history_preserves_deferred_namespaces_and_adds_runtime_read_tools(monkeypatch):
    from agents import Agent, RunConfig
    from src.lib.context import agent_request_scope
    from src.lib.openai_agents.run_history import prepare_history_run
    state = runtime.AgentStudioRunState(trace_id="studio-run")
    async def execute(*args):
        raise AssertionError("No tool executes during preparation")
    tools, _ = runtime.build_agent_studio_tools(
        [_tool_definition("save_flow"), _tool_definition("inspect_trace")], executor=execute, state=state,
        namespace_for_tool=lambda name: ("studio_debug", "Debugging"), forced_tool_name="save_flow")
    agent = Agent(name="studio", tools=tools)
    agent.tool_surface = state.tool_surface
    agent.tool_surface_runtime = "agent_studio"
    before = agent.tool_surface
    with agent_request_scope(user_id="owner", session_id="chat", trace_id="run"):
        config = prepare_history_run(agent, RunConfig(tracing_disabled=True))
    after = agent.tool_surface
    assert after.deferred_names == before.deferred_names
    assert after.namespace_names == before.namespace_names
    assert set(after.eager_names) == {*before.eager_names, "read_run_history", "search_run_history", "read_pending_context"}
    assert after.counts["candidate_count"] == before.counts["candidate_count"] + 3
    assert config.call_model_input_filter is not None

    monkeypatch.setenv("AGENT_HISTORY_ENABLED", "false")
    with agent_request_scope(user_id="another-owner", session_id="other-chat", trace_id="other-run"):
        disabled = prepare_history_run(agent, config)
    assert callable(disabled.call_model_input_filter)
    assert not {"read_run_history", "search_run_history", "read_pending_context"}.intersection(t.name for t in agent.tools if isinstance(t, FunctionTool))
    assert agent.tool_surface.deferred_names == before.deferred_names


@pytest.mark.asyncio
async def test_studio_latest_turn_context_stays_out_of_durable_history(monkeypatch, isolated_agent_history):
    import json
    from copy import deepcopy
    from unittest.mock import AsyncMock
    from agents import RunConfig
    from src.lib.agent_studio.models import AgentWorkshopContext, ChatContext
    from src.lib.agent_studio.prompt_builder import build_opus_system_prompt
    from src.lib.openai_agents.chat_compaction_session import DurableChatHistorySession
    from tests.unit.lib.openai_agents.test_model_request_measurement import FakeResponsesHTTPModel, _final

    # Exercise the real Runner and durable session interface with in-memory storage.
    stored = []
    monkeypatch.setattr(DurableChatHistorySession, "_acquire_run_sync", lambda self: None)
    monkeypatch.setattr(DurableChatHistorySession, "_get_items_sync", lambda self, limit: deepcopy(stored))
    monkeypatch.setattr(DurableChatHistorySession, "_add_items_sync", lambda self, items: stored.extend(deepcopy(items)))
    model = FakeResponsesHTTPModel([_final(f"reply {n}", f"resp_{n}") for n in range(3)])
    provider = SimpleNamespace(get_model=lambda name: model)
    monkeypatch.setattr(runtime, "build_owned_openai_responses_resources", lambda: SimpleNamespace(provider=provider))
    monkeypatch.setattr(runtime, "_run_config", lambda **kw: RunConfig(model_provider=provider, tracing_disabled=True))
    monkeypatch.setattr(runtime, "close_owned_openai_resources", AsyncMock())

    turns = (("user", "agent_workshop"), ("developer", "flows"), ("user", "agent_workshop"))
    for n, (role, tab) in enumerate(turns):
        workshop = AgentWorkshopContext(prompt_draft=f"draft-{n}") if tab == "agent_workshop" else None
        prompt = build_opus_system_prompt(
            ChatContext(session_id="studio", trace_id=f"trace-{n}", active_tab=tab, agent_workshop=workshop),
            user_name=f"Curator {n}", load_template=lambda: "Studio instructions",
            list_model_definitions=list, get_prompt_catalog=lambda: None,
            prepare_trace_context=lambda trace_id: f"Inspect {trace_id}",
        )
        assert prompt.run_developer_context is not None
        for value in (f"Curator {n}", f"trace-{n}"):
            assert value in prompt.run_developer_context
            assert value not in prompt.instructions

        opener = {"role": role, "content": f"turn {n}"}
        history_before = json.dumps(stored).encode()
        async for _ in runtime.stream_agent_studio_run(
            instructions=prompt.instructions, run_developer_context=prompt.run_developer_context,
            input_items=[opener], tools=[], state=runtime.AgentStudioRunState(trace_id=f"run-{n}"),
            session_id="studio", user_id="owner", current_turn_id=f"turn-{n}", max_turns=1,
            model_settings=runtime.build_agent_studio_model_settings(max_output_tokens=100, prompt_cache=_STUDIO_CACHE),
        ):
            pass
        wire = model.calls[n]
        assert wire["instructions"].encode() == model.calls[0]["instructions"].encode()
        assert json.dumps(wire["input"][:-2]).encode() == history_before
        assert wire["input"][-2:] == [opener, {"role": "developer", "content": prompt.run_developer_context}]
        turn_context = wire["input"][-1]["content"]
        assert ("<flow_context>" in turn_context) == (tab == "flows")
        assert ("<agent_workshop_context>" in turn_context) == (workshop is not None)
        assert ("<agent_workshop_current_draft>" in turn_context) == (workshop is not None)
        if workshop is not None:
            assert f"draft-{n}" in turn_context
        assert len(stored) == 2 * (n + 1)
        assert stored[-2] == opener
        assert stored[-1]["role"] == "assistant"
        assert stored[-1]["content"][0]["text"] == f"reply {n}"
