"""Branch tests for run_agent_streamed orchestration paths."""

from tests.sdk_tool_context_support import tool_context
from agents import RunConfig as SDKRunConfig

import asyncio
import logging
import uuid
from types import SimpleNamespace

import pytest

from src.lib.openai_agents import runner
from src.lib.openai_agents import langfuse_client
from src.lib.observability import runtime as runtime_observability
from src.lib.prompts.context import (
    bind_prompt_run,
    clear_prompt_context,
    commit_pending_prompts,
    get_used_prompt_runs,
    set_pending_prompts,
)
from src.models.sql.prompts import PromptTemplate


async def _collect_events(async_gen):
    events = []
    async for event in async_gen:
        events.append(event)
    return events


class _FakeRunResult:
    def __init__(self, events, final_output: object = "ok"):
        self._events = events
        self.final_output = final_output

    async def stream_events(self):
        for event in self._events:
            yield event


class _FakeFailingRunResult:
    final_output = None

    async def stream_events(self):
        if False:
            yield None
        raise TimeoutError("Responses websocket connect timed out after 5.0 seconds.")


@pytest.mark.asyncio
@pytest.mark.parametrize("termination", ["close", "cancel", "complete", "error", "socket_failure",
                                         "socket_on_close", "socket_on_cancel", "failure_before_close"])
async def test_nested_runner_drains_real_sdk_before_provider_close(
    monkeypatch, caplog, sentry_error_events, termination,
):
    from agents import Agent, RunContextWrapper
    from agents.result import RunResultStreaming, QueueCompleteSentinel
    from websockets.exceptions import ConnectionClosedError
    from websockets.frames import Close

    failure_ready = asyncio.Event()
    lifecycle = []
    started = asyncio.Event()
    release = asyncio.Event()
    stream_closed = asyncio.Event()
    created_results = []

    class Result(RunResultStreaming):
        def cancel(self, mode="immediate"):
            lifecycle.append("sdk_cancel")
            super().cancel(mode)

        async def stream_events(self):
            try:
                async for event in super().stream_events():
                    yield event
            finally:
                stream_closed.set()
                lifecycle.append("sdk_stream_closed")

    def start_sdk(*args, **kwargs):
        result = Result(
            input="fixture", new_items=[], raw_responses=[], final_output="done",
            input_guardrail_results=[], output_guardrail_results=[],
            tool_input_guardrail_results=[], tool_output_guardrail_results=[],
            context_wrapper=RunContextWrapper(None), current_agent=Agent(name="fixture"),
            current_turn=0, max_turns=None, _current_agent_output_schema=None, trace=None,
        )

        async def run_loop():
            try:
                await result._event_queue.put(_raw_response_stream_event(_FakeTextDelta("hello")))
                started.set()
                await release.wait()
                if termination in {"socket_failure", "failure_before_close"}:
                    raise ConnectionClosedError(Close(1011, "fake-private-socket-detail"), None)
                if termination == "error":
                    failure = RuntimeError("fixture tool failure")
                    result._stored_exception = failure
                    raise failure
                lifecycle.append("tool_work")
            except asyncio.CancelledError:
                if termination in {"socket_on_close", "socket_on_cancel"}:
                    raise ConnectionClosedError(None, None) from None
                raise
            finally:
                # Exercise awaited tool cleanup, not just a cancellation flag.
                await asyncio.sleep(0)
                lifecycle.append("sdk_run_closed")
                result.is_complete = True
                # Wake the disconnecting consumer before the SDK reader.
                failure_ready.set()
                result._event_queue.put_nowait(QueueCompleteSentinel())

        result.run_loop_task = asyncio.create_task(run_loop())
        created_results.append(result)
        return result

    class Provider:
        async def aclose(self):
            assert stream_closed.is_set()
            assert created_results[0].run_loop_task.done()
            lifecycle.append("provider_closed")

    class Client:
        async def close(self):
            lifecycle.append("client_closed")

    _patch_common_runtime(monkeypatch, {})
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", Client)
    monkeypatch.setattr(runner, "_build_request_openai_provider", lambda client: Provider())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(runner.Runner, "run_streamed", start_sdk)
    monkeypatch.setattr(runner, "write_stream_event", lambda *args, **kwargs: None)
    stream = runner._run_agent_with_tracing(
        agent=SimpleNamespace(name="Supervisor", model="gpt-5", tools=[]),
        input_items=[{"role": "user", "content": "fixture"}],
        user_id="fixture", document_id=None, document_name=None,
        user_message="fixture", trace_id="fixture-no-network",
    )
    try:
        if termination in {"cancel", "socket_on_cancel"}:
            observed = asyncio.Event()
            async def consume():
                async for _ in stream:
                    observed.set()
            consumer = asyncio.create_task(consume())
            await observed.wait()
            await started.wait()
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await consumer
        else:
            await anext(stream)
            await started.wait()
            if termination in {"close", "socket_on_close"}:
                await stream.aclose()
            else:
                release.set()
                if termination == "failure_before_close":
                    await failure_ready.wait()
                    assert created_results[0].run_loop_task.done()
                    assert not stream_closed.is_set()
                    await stream.aclose()
                    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
                    assert len(sentry_error_events) == 1
                    assert "fake-private-socket-detail" not in str(sentry_error_events)
                elif termination == "error":
                    with pytest.raises(RuntimeError, match="fixture tool failure"):
                        await _collect_events(stream)
                elif termination == "socket_failure":
                    with pytest.raises(ConnectionClosedError):
                        await _collect_events(stream)
                    assert any(record.name == runner.__name__ and record.levelno >= logging.ERROR
                               for record in caplog.records)
                    assert [event["logger"] for event in sentry_error_events] == [runner.__name__]
                else:
                    await _collect_events(stream)
        assert lifecycle.index("sdk_run_closed") < lifecycle.index("sdk_stream_closed")
        assert lifecycle.index("sdk_stream_closed") < lifecycle.index("provider_closed")
        assert lifecycle[-1] == "client_closed"
        if termination in {"close", "cancel", "socket_on_close", "socket_on_cancel"}:
            assert "sdk_cancel" in lifecycle
            assert not sentry_error_events
            assert "tool_work" not in lifecycle
            assert not [record for record in caplog.records if record.levelno >= logging.ERROR]
        # The SDK must retrieve even a completed run-loop exception.
        assert not created_results[0].run_loop_task._log_traceback
    finally:
        release.set()
        await stream.aclose()
        await asyncio.gather(*(result.run_loop_task for result in created_results), return_exceptions=True)


class _FakeContextManager:
    def __init__(self, value=None):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, exc_type, exc, tb):
        return None


class _FakeTextDelta:
    def __init__(self, delta):
        self.delta = delta


def _raw_response_stream_event(data):
    return SimpleNamespace(type="raw_response_event", data=data)


def _prompt(content: str) -> PromptTemplate:
    return PromptTemplate(
        id=uuid.uuid4(),
        agent_name="flow_supervisor",
        prompt_type="system",
        group_id=None,
        content=content,
        version=1,
        is_active=True,
    )


def _manifest(agent_id: str, content: str, hash_value: str) -> dict:
    return {
        "agent_id": agent_id,
        "layers": [
            {
                "id": f"{agent_id}:base_prompt",
                "kind": "base_prompt",
                "title": "Editable base prompt",
                "content": content,
                "provenance": "prompt_template:system",
                "editable": True,
                "locked": False,
                "source_ref": f"prompt_templates:active:{agent_id}:system:base:v1",
                "hash": f"{hash_value}:layer",
            }
        ],
        "hash": hash_value,
    }


def _patch_common_runtime(monkeypatch, captured):
    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(
        runner,
        "clear_pending_configs",
        lambda: captured.update(
            cleared_configs=captured.get("cleared_configs", 0) + 1
        ),
    )
    monkeypatch.setattr(runner, "reset_consecutive_call_tracker", lambda: None)
    monkeypatch.setattr(runner, "clear_prompt_context", lambda: None)
    monkeypatch.setattr(
        runner,
        "commit_pending_prompts",
        lambda agent: captured.setdefault("committed", []).append(getattr(agent, "name", agent)),
    )
    monkeypatch.setattr(runner, "set_current_trace_id", lambda trace_id: captured.setdefault("trace_ids", []).append(trace_id))
    def _flush():
        captured["flushed"] = captured.get("flushed", 0) + 1

    monkeypatch.setattr(runner, "flush_langfuse", _flush)
    monkeypatch.setattr(
        runner,
        "_log_used_prompts_to_db",
        lambda trace_id, session_id=None, span=None: captured.setdefault("logged", []).append((trace_id, session_id, span)),
    )
    monkeypatch.setattr(runner, "create_supervisor_agent", lambda **_kwargs: SimpleNamespace(name="Supervisor", model="gpt-5"))


def test_merge_evidence_records_replaces_same_id_and_preserves_revision_history():
    existing = [
        {
            "evidence_record_id": "evidence-live-a",
            "entity": "Actin 5C",
            "verified_quote": "Previous exact source sentence.",
            "page": 4,
            "section": "Results",
            "chunk_id": "chunk-1",
            "evidence_revision_history": [
                {
                    "revision": 1,
                    "previous_source": {
                        "verified_quote": "Earlier exact source sentence.",
                    },
                }
            ],
        }
    ]
    incoming = [
        {
            "evidence_record_id": "evidence-live-a",
            "entity": "Actin 5C",
            "verified_quote": "Updated exact source sentence.",
            "page": 5,
            "section": "Results",
            "chunk_id": "chunk-2",
        }
    ]

    merged = runner._merge_evidence_records(existing, incoming)

    assert merged == [
        {
            **incoming[0],
            "evidence_revision_history": existing[0]["evidence_revision_history"],
        }
    ]


def test_safe_reset_run_context_token_logs_context_mismatch(caplog):
    def _raise_context_mismatch(_token):
        raise ValueError("token was created in a different Context")

    caplog.set_level(logging.WARNING, logger=runner.__name__)

    runner._safe_reset_run_context_token(
        label="evidence_workspace",
        reset_fn=_raise_context_mismatch,
        token=object(),
        trace_id="trace-file-ready",
        user_id="user-1",
    )

    assert "Skipped evidence_workspace context reset after async context switch" in caplog.text


@pytest.mark.asyncio
async def test_run_agent_streamed_without_langfuse(monkeypatch, tmp_path):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)

    async def _fake_run_agent_with_tracing(**kwargs):
        captured["run_kwargs"] = kwargs
        yield {
            "type": "RUN_FINISHED",
            "data": {"response_length": 5, "tool_calls": 0, "agents_used": ["Supervisor"]},
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[
                {"role": "user", "content": "older"},
                {"role": "assistant", "content": "previous answer"},
                {"role": "user", "content": "hello"},
            ],
            user_id="user-1",
            session_id="session-1",
            turn_id="turn-1",
            document_id="11111111-1111-1111-1111-111111111111",
            document_name="Paper A",
        )
    )

    assert events[0]["type"] == "RUN_STARTED"
    assert events[1]["type"] == "SUPERVISOR_START"
    assert events[-1]["type"] == "RUN_FINISHED"
    fallback_trace = events[0]["data"]["trace_id"]
    assert len(fallback_trace) == 32 and all(c in "0123456789abcdef" for c in fallback_trace)
    from src.lib.file_outputs import FileOutputStorageService
    storage = FileOutputStorageService(base_path=tmp_path)
    path, checksum, size, warnings = storage.save_output(
        fallback_trace, "session-1", "gene,value\nExample,1\n", "csv", "paper", stable_filename=True,
    )
    assert path.read_text() == "gene,value\nExample,1\n"
    assert fallback_trace in path.name and size > 0
    assert captured["run_kwargs"]["trace_id"] == fallback_trace
    assert captured["run_kwargs"]["input_items"] == [
        {"role": "user", "content": "older"},
        {"role": "assistant", "content": "previous answer"},
        {"role": "user", "content": "hello"},
    ]
    assert captured["run_kwargs"]["chat_session_id"] == "session-1"
    assert captured["run_kwargs"]["chat_turn_id"] == "turn-1"
    assert captured["logged"][0][0] == fallback_trace
    assert captured["cleared_configs"] == 1


@pytest.mark.asyncio
async def test_run_agent_with_tracing_attaches_durable_session_without_separate_compactor(monkeypatch):
    captured = {}
    order = []

    class _FakeCompactionSession:
        async def acquire_run(self):
            order.append("acquire")

        async def release_run(self, result=None):
            order.append("release")

        async def run_compaction(self, args):
            order.append("compact")
            captured["compaction_args"] = args

    class _FakeProvider:
        async def aclose(self):
            captured["provider_closed"] = True

    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "_build_request_openai_provider", lambda _client: _FakeProvider())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(runner, "provider_context_preflight", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "write_extraction_trace_event", lambda **event: event)
    monkeypatch.setattr(runner, "write_stream_event", lambda *args, **kwargs: None)

    def _build_session(**kwargs):
        captured["session_kwargs"] = kwargs
        return _FakeCompactionSession()

    monkeypatch.setattr(runner, "build_standard_chat_session", _build_session)

    def _run_streamed(*args, **kwargs):
        order.append("run")
        captured["runner_kwargs"] = kwargs
        return _FakeRunResult(
            [_raw_response_stream_event(_FakeTextDelta("precall compacted"))],
            final_output="precall compacted",
        )

    monkeypatch.setattr(runner.Runner, "run_streamed", _run_streamed)

    events = await _collect_events(
        runner._run_agent_with_tracing(
            agent=SimpleNamespace(name="Supervisor", model="gpt-5.5", tools=[]),
            input_items=[{"role": "user", "content": "current"}],
            user_id="user-1",
            document_id=None,
            document_name=None,
            user_message="current",
            trace_id="trace-compact",
            chat_session_id="session-1",
            chat_turn_id="turn-1",
        )
    )

    assert order == ["acquire", "run", "release"]
    assert "compaction_args" not in captured
    assert captured["session_kwargs"]["session_id"] == "session-1"
    assert captured["session_kwargs"]["current_turn_id"] == "turn-1"
    assert captured["runner_kwargs"]["session"].__class__.__name__ == "_FakeCompactionSession"
    assert events[-1]["type"] == "RUN_FINISHED"
    assert events[-1]["data"]["response"] == "precall compacted"


@pytest.mark.parametrize(
    "compaction_error",
    [RuntimeError("compaction failed"), asyncio.CancelledError()],
    ids=["failure", "cancellation"],
)
@pytest.mark.asyncio
async def test_run_agent_with_tracing_closes_owned_resources_after_session_creation_error(
    monkeypatch,
    compaction_error,
):
    captured = {}
    lifecycle_order = []

    def broken_session(**_kwargs):
        raise compaction_error

    class _FakeClient:
        async def close(self):
            lifecycle_order.append("client_closed")

    class _FakeProvider:
        async def aclose(self):
            lifecycle_order.append("provider_closed")

    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", _FakeClient)
    monkeypatch.setattr(
        runner,
        "_build_request_openai_provider",
        lambda _client: _FakeProvider(),
    )
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(
        runner,
        "build_standard_chat_session",
        broken_session,
    )

    with pytest.raises(type(compaction_error)) as exc_info:
        await _collect_events(
            runner._run_agent_with_tracing(
                agent=SimpleNamespace(name="Supervisor", model="gpt-5.5", tools=[]),
                input_items=[{"role": "user", "content": "current"}],
                user_id="user-1",
                document_id=None,
                document_name=None,
                user_message="current",
                trace_id="trace-compact-error",
                chat_session_id="session-1",
                chat_turn_id="turn-1",
            )
        )

    assert exc_info.value is compaction_error
    assert lifecycle_order == ["provider_closed", "client_closed"]


@pytest.mark.asyncio
async def test_run_agent_streamed_preserves_bound_prompt_runs_for_provided_agent(monkeypatch):
    captured = {}
    agent = SimpleNamespace(name="Flow Supervisor", model="gpt-5", tools=[])
    prompt = _prompt("flow prompt")

    clear_prompt_context()
    bind_prompt_run(
        agent,
        set_pending_prompts(
            agent.name,
            [prompt],
            effective_prompt_hash="hash-flow",
            layer_manifest=_manifest("flow_supervisor", "flow prompt", "hash-flow"),
        ),
    )

    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(runner, "clear_pending_configs", lambda: None)
    monkeypatch.setattr(runner, "reset_consecutive_call_tracker", lambda: None)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    monkeypatch.setattr(
        runner,
        "set_current_trace_id",
        lambda trace_id: captured.setdefault("trace_ids", []).append(trace_id),
    )

    async def _fake_run_agent_with_tracing(**kwargs):
        # The real run commits the agent's prompts right before the SDK run
        # starts (after the tool surface is compiled, ALL-1280).
        runner.commit_pending_prompts(kwargs["agent"])
        yield {
            "type": "RUN_FINISHED",
            "data": {"response_length": 5, "tool_calls": 0, "agents_used": ["Flow Supervisor"]},
        }

    def _capture_prompt_logging(**_kwargs):
        captured["used_prompt_runs"] = get_used_prompt_runs()
        return len(captured["used_prompt_runs"])

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)
    monkeypatch.setattr(runner, "_log_used_prompts_to_db", _capture_prompt_logging)

    try:
        events = await _collect_events(
            runner.run_agent_streamed(
                context_messages=[{"role": "user", "content": "hello"}],
                user_id="user-flow",
                agent=agent,
            )
        )
    finally:
        clear_prompt_context()

    assert events[-1]["type"] == "RUN_FINISHED"
    assert len(captured["used_prompt_runs"]) == 1
    used_run = captured["used_prompt_runs"][0]
    assert used_run.agent_name == "Flow Supervisor"
    assert used_run.prompts == [prompt]
    assert used_run.assembly is not None
    assert used_run.assembly.effective_prompt_hash == "hash-flow"


@pytest.mark.asyncio
async def test_run_agent_streamed_passes_model_overrides_to_supervisor_builder(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)

    def _create_supervisor_agent(**kwargs):
        captured["supervisor_kwargs"] = kwargs
        return SimpleNamespace(name="Supervisor", model=kwargs["model_override"])

    monkeypatch.setattr(runner, "create_supervisor_agent", _create_supervisor_agent)

    async def _fake_run_agent_with_tracing(**kwargs):
        captured["run_kwargs"] = kwargs
        yield {
            "type": "RUN_FINISHED",
            "data": {"response": "ok", "response_length": 2, "tool_calls": 0, "agents_used": ["Supervisor"]},
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-override",
            supervisor_model="gpt-5.4-mini",
            specialist_model="gpt-5.4-mini",
            supervisor_temperature=0.0,
            specialist_temperature=0.0,
            supervisor_reasoning="minimal",
            specialist_reasoning="minimal",
        )
    )

    assert events[0]["type"] == "RUN_STARTED"
    assert events[0]["data"]["model"] == "gpt-5.4-mini"
    assert captured["supervisor_kwargs"]["model_override"] == "gpt-5.4-mini"
    assert captured["supervisor_kwargs"]["specialist_model_override"] == "gpt-5.4-mini"
    assert captured["supervisor_kwargs"]["temperature_override"] == 0.0
    assert captured["supervisor_kwargs"]["specialist_temperature_override"] == 0.0
    assert captured["supervisor_kwargs"]["reasoning_override"] == "minimal"
    assert captured["supervisor_kwargs"]["specialist_reasoning_override"] == "minimal"
    # The runner owns the full current-turn message. Passing it explicitly prevents
    # isolated specialists from seeing only a lossy supervisor-authored summary.
    assert captured["supervisor_kwargs"]["current_user_request"] == "hello"


@pytest.mark.asyncio
async def test_run_agent_streamed_with_langfuse_trace_success(monkeypatch):
    from unittest.mock import AsyncMock
    fetch = AsyncMock(side_effect=AssertionError("Supplied context must not retrieve metadata"))
    monkeypatch.setattr("src.lib.document_context.DocumentContext.fetch", fetch)
    captured = {}
    _patch_common_runtime(monkeypatch, captured)

    langfuse_client.clear_pending_configs()
    monkeypatch.setattr(runner, "clear_pending_configs", langfuse_client.clear_pending_configs)
    monkeypatch.setattr(runner, "flush_agent_configs", langfuse_client.flush_agent_configs)
    langfuse_client.log_agent_config(
        agent_name="Restricted Specialist",
        instructions="bounded instructions",
        model="gpt-5",
        tools=["rgd_identity_lookup"],
        metadata={
            "group_tool_exposure": {
                "active_group_ids": ["RGD"],
                "added_tool_ids": ["rgd_identity_lookup"],
                "denied_tool_ids": [],
            }
        },
    )

    class _RootSpan:
        trace_id = "trace-abc"
        id = "span-abc"

        def update(self, **kwargs):
            captured["update"] = kwargs

        def set_trace_io(self, **kwargs):
            captured.setdefault("trace_io", []).append(kwargs)

    root_span = _RootSpan()

    class _SpanContext:
        def __enter__(self):
            return root_span

        def __exit__(self, exc_type, exc, tb):
            captured["span_exit"] = (exc_type, exc, tb)

    class _TraceAttributeContext:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            captured["propagate_attributes"] = self.kwargs
            return None

        def __exit__(self, exc_type, exc, tb):
            captured["trace_attr_exit"] = (exc_type, exc, tb)

    class _Langfuse:
        def start_as_current_observation(self, **kwargs):
            captured["span_start"] = kwargs
            return _SpanContext()

        def create_event(self, **kwargs):
            captured.setdefault("config_events", []).append(kwargs)

    fake_langfuse = _Langfuse()
    monkeypatch.setattr(langfuse_client, "_langfuse_client", fake_langfuse)
    monkeypatch.setattr(runner, "get_langfuse", lambda: fake_langfuse)
    monkeypatch.setattr(runner, "propagate_attributes", lambda **kwargs: _TraceAttributeContext(kwargs))

    async def _fake_run_agent_with_tracing(**_kwargs):
        yield {
            "type": "RUN_FINISHED",
            "data": {
                "response": "grounded answer",
                "response_length": 12,
                "tool_calls": 1,
                "agents_used": ["Supervisor"],
            },
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "longer message"}],
            user_id="user-2",
            document_id="document-2",
            session_id="session-2",
            agent=SimpleNamespace(name="Flow Supervisor", model="gpt-5", tools=[]),
            doc_context=SimpleNamespace(hierarchy={"sections": []}, section_count=lambda: 0),
            active_groups=["WB"],
            chat_route_mode="flow",
            chat_route_target_id="flow-123",
        )
    )

    fetch.assert_not_called()
    assert events[0]["type"] == "RUN_STARTED"
    assert events[0]["data"]["trace_id"] == "trace-abc"
    assert events[-1]["type"] == "RUN_FINISHED"
    assert captured["trace_ids"][-1] == "trace-abc"
    assert captured["span_start"]["as_type"] == "span"
    assert captured["span_start"]["metadata"]["chat_route_mode"] == "flow"
    assert captured["span_start"]["metadata"]["chat_route_target_id"] == "flow-123"
    assert "document_hierarchy" in captured["span_start"]["metadata"]
    assert "document_abstract" not in captured["span_start"]["metadata"]
    assert captured["propagate_attributes"]["user_id"] == "user-2"
    assert captured["propagate_attributes"]["session_id"] == "session-2"
    assert captured["propagate_attributes"]["tags"] == ["chat", "openai-agents", "group:WB"]
    assert captured["propagate_attributes"]["trace_name"].startswith("chat: longer message")
    assert captured["trace_attr_exit"] == (None, None, None)
    assert captured["span_exit"] == (None, None, None)
    assert captured["update"]["output"]["response"] == "grounded answer"
    assert captured["trace_io"][0] == {"input": {"query": "longer message"}}
    assert captured["trace_io"][-1] == {
        "input": {"query": "longer message"},
        "output": {"response": "grounded answer"},
    }
    config_events = [
        event
        for event in captured["config_events"]
        if event["name"] == "restricted_specialist_config"
    ]
    assert config_events == [
        {
            "name": "restricted_specialist_config",
            "metadata": {
                "agent_config": {
                    "agent_name": "Restricted Specialist",
                    "instructions": "bounded instructions",
                    "model": "gpt-5",
                    "tools": ["rgd_identity_lookup"],
                    "model_settings": {},
                    "metadata": {
                        "group_tool_exposure": {
                            "active_group_ids": ["RGD"],
                            "added_tool_ids": ["rgd_identity_lookup"],
                            "denied_tool_ids": [],
                        }
                    },
                }
            },
            "trace_context": {"trace_id": "trace-abc", "parent_span_id": "span-abc"},
        }
    ]
    assert captured["logged"][0][0] == "trace-abc"


@pytest.mark.asyncio
async def test_run_agent_streamed_passes_trace_context_to_langfuse(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class _RootSpan:
        trace_id = "trace-existing"
        id = "span-existing"

        def update(self, **kwargs):
            captured["update"] = kwargs

    root_span = _RootSpan()

    class _SpanContext:
        def __enter__(self):
            return root_span

        def __exit__(self, exc_type, exc, tb):
            captured["span_exit"] = (exc_type, exc, tb)

    class _TraceAttributeContext:
        def __init__(self, kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            captured["propagate_attributes"] = self.kwargs
            return None

        def __exit__(self, exc_type, exc, tb):
            captured["trace_attr_exit"] = (exc_type, exc, tb)

    class _Langfuse:
        def start_as_current_observation(self, **kwargs):
            captured["span_start"] = kwargs
            return _SpanContext()

    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(runner, "propagate_attributes", lambda **kwargs: _TraceAttributeContext(kwargs))

    async def _fake_run_agent_with_tracing(**_kwargs):
        yield {
            "type": "RUN_FINISHED",
            "data": {
                "response": "grounded answer",
                "response_length": 12,
                "tool_calls": 1,
                "agents_used": ["Supervisor"],
            },
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "retry me"}],
            user_id="user-3",
            session_id="session-3",
            trace_context={"trace_id": "trace-existing"},
        )
    )

    assert events[0]["type"] == "RUN_STARTED"
    assert events[0]["data"]["trace_id"] == "trace-existing"
    assert captured["span_start"]["trace_context"] == {"trace_id": "trace-existing"}


@pytest.mark.asyncio
async def test_run_agent_streamed_falls_back_when_span_creation_fails(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)

    class _BrokenLangfuse:
        def start_as_current_observation(self, **_kwargs):
            raise RuntimeError("span init failed")

    monkeypatch.setattr(runner, "get_langfuse", lambda: _BrokenLangfuse())

    async def _fake_run_agent_with_tracing(**kwargs):
        captured["fallback_kwargs"] = kwargs
        yield {"type": "RUN_FINISHED", "data": {"response_length": 1, "tool_calls": 0, "agents_used": ["Supervisor"]}}

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-3",
        )
    )

    assert events[0]["type"] == "RUN_STARTED"
    fallback_trace = events[0]["data"]["trace_id"]
    assert len(fallback_trace) == 32 and all(c in "0123456789abcdef" for c in fallback_trace)
    assert captured["fallback_kwargs"]["trace_id"] == fallback_trace
    assert captured["logged"][0][0] == fallback_trace


@pytest.mark.asyncio
async def test_run_agent_streamed_specialist_output_error_path(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class _RootSpan:
        trace_id = "trace-specialist"
        id = "span-specialist"

        def update(self, **kwargs):
            captured.setdefault("span_updates", []).append(kwargs)

    class _SpanContext:
        def __enter__(self):
            return _RootSpan()

        def __exit__(self, exc_type, exc, tb):
            return False

    class _TraceAttributeContext:
        def __enter__(self):
            return None

        def __exit__(self, exc_type, exc, tb):
            return False

    class _Langfuse:
        def start_as_current_observation(self, **_kwargs):
            return _SpanContext()

    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(runner, "propagate_attributes", lambda **_kwargs: _TraceAttributeContext())

    async def _notify_tool_failure(**_kwargs):
        return None

    monkeypatch.setattr(runner, "notify_tool_failure", _notify_tool_failure)

    async def _raising_stream(**_kwargs):
        if False:
            yield {}
        raise runner.SpecialistOutputError("Gene Specialist", "GeneResultEnvelope")

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _raising_stream)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-4",
        )
    )

    event_types = [event["type"] for event in events]
    assert "SPECIALIST_ERROR" in event_types
    assert "RUN_ERROR" in event_types
    assert any(
        update.get("output", {}).get("error_type") == "SpecialistOutputError"
        and update.get("metadata", {}).get("specialist_retry_failed") is True
        for update in captured["span_updates"]
    )
    assert captured["logged"][0][0] == "trace-specialist"


@pytest.mark.asyncio
async def test_flow_owned_specialist_output_error_keeps_notification_and_terminal_events(
    monkeypatch,
    caplog,
):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class _RootSpan:
        trace_id = "trace-flow-specialist"
        id = "span-flow-specialist"

        def update(self, **_kwargs):
            return None

    class _Langfuse:
        def start_as_current_observation(self, **_kwargs):
            return _FakeContextManager(_RootSpan())

    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(
        runner,
        "propagate_attributes",
        lambda **_kwargs: _FakeContextManager(),
    )
    notifications = []

    async def _notify_tool_failure(**kwargs):
        notifications.append(kwargs)

    async def _raising_stream(**_kwargs):
        if False:
            yield {}
        logging.getLogger("openai.agents").error("SDK propagation failure")
        raise runner.SpecialistOutputError("Gene Specialist", "GeneResultEnvelope")

    monkeypatch.setattr(runner, "notify_tool_failure", _notify_tool_failure)
    monkeypatch.setattr(runner, "_run_agent_with_tracing", _raising_stream)
    caplog.set_level(logging.ERROR, logger=runner.logger.name)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-flow",
            agent=SimpleNamespace(name="Flow Supervisor", model="gpt-5", tools=[]),
            propagate_runtime_exceptions=True,
        )
    )
    await asyncio.sleep(0)

    assert [event["type"] for event in events][-2:] == [
        "SPECIALIST_ERROR",
        "RUN_ERROR",
    ]
    assert notifications[0]["error_type"] == "SpecialistOutputError"
    assert notifications[0]["capture_sentry"] is False
    specialist_records = [
        record
        for record in caplog.records
        if record.message.startswith("Specialist output error")
    ]
    assert len(specialist_records) == 1
    assert specialist_records[0].sentry_skip_event is True
    logging.getLogger("openai.agents").error("Independent SDK failure")
    sdk_records = [
        record for record in caplog.records if record.name == "openai.agents"
    ]
    assert len(sdk_records) == 2
    assert sdk_records[0].sentry_skip_event is True
    assert not hasattr(sdk_records[1], "sentry_skip_event")


@pytest.mark.asyncio
async def test_flow_owned_dependency_outage_reaches_single_runtime_capture(monkeypatch):
    import agr_ai_curation_alliance.tools.weaviate_search as weaviate_search  # pyright: ignore[reportMissingImports]

    from src.lib.packages.package_runner_entrypoint import _build_tool_context

    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class _RootSpan:
        trace_id = "trace-weaviate-outage"
        id = "span-weaviate-outage"

        def update(self, **_kwargs):
            return None

    class _Langfuse:
        def start_as_current_observation(self, **_kwargs):
            return _FakeContextManager(_RootSpan())

    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(
        runner,
        "propagate_attributes",
        lambda **_kwargs: _FakeContextManager(),
    )
    notifications = []

    async def _notify_tool_failure(**kwargs):
        notifications.append(kwargs)

    outage = RuntimeError("Weaviate unavailable")

    async def _weaviate_outage(**_kwargs):
        raise outage

    monkeypatch.setattr(weaviate_search, "hybrid_search_chunks", _weaviate_outage)
    monkeypatch.setattr(weaviate_search, "scoped_document_tool", lambda tool, **kwargs: tool)
    from tests.readable_files_support import single_file
    monkeypatch.setattr(weaviate_search, "current_readable_files", lambda: single_file("doc-12345678"))
    weaviate_tool = weaviate_search.create_search_tool("doc-12345678", "user-flow")
    tool_payload = {
        "query": "gene expression",
        "intent": "The passage describes gene expression.",
    }

    async def _raising_stream(**_kwargs):
        if False:
            yield {}
        await weaviate_tool.on_invoke_tool(
            _build_tool_context(weaviate_tool.name, tool_payload),
            '{"query": "gene expression", "intent": "The passage describes gene expression."}',
        )

    monkeypatch.setattr(runner, "notify_tool_failure", _notify_tool_failure)
    monkeypatch.setattr(runner, "_run_agent_with_tracing", _raising_stream)
    runtime_captures = []
    monkeypatch.setattr(
        runtime_observability,
        "report_runtime_exception",
        lambda exc, **kwargs: runtime_captures.append((exc, kwargs)) or True,
    )

    async def _runtime_sentry_boundary():
        try:
            await _collect_events(
                runner.run_agent_streamed(
                    context_messages=[{"role": "user", "content": "hello"}],
                    user_id="user-flow",
                    agent=SimpleNamespace(
                        name="Flow Supervisor",
                        model="gpt-5",
                        tools=[],
                    ),
                    propagate_runtime_exceptions=True,
                )
            )
        except Exception as exc:
            runtime_observability.report_runtime_exception(
                exc,
                component="execute_flow_stream",
                operation="event_generator_failed",
            )
            raise

    from agr_ai_curation_runtime.document_errors import DocumentReadError
    with pytest.raises(DocumentReadError) as exc_info:
        await _runtime_sentry_boundary()

    assert exc_info.value.__cause__ is outage
    assert runtime_captures == [
        (
            exc_info.value,
            {
                "component": "execute_flow_stream",
                "operation": "event_generator_failed",
            },
        )
    ]
    assert notifications == []


@pytest.mark.asyncio
async def test_provided_agent_keeps_runtime_error_events_by_default(monkeypatch, caplog):
    """Agent Studio-style callers must retain RUN_ERROR and Sentry notification."""
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class _RootSpan:
        trace_id = "trace-agent-studio"
        id = "span-agent-studio"

        def update(self, **_kwargs):
            return None

    class _Langfuse:
        def start_as_current_observation(self, **_kwargs):
            return _FakeContextManager(_RootSpan())

    monkeypatch.setattr(runner, "get_langfuse", lambda: _Langfuse())
    monkeypatch.setattr(
        runner,
        "propagate_attributes",
        lambda **_kwargs: _FakeContextManager(),
    )

    async def _notify_tool_failure(**kwargs):
        captured["notification"] = kwargs

    async def _raising_stream(**_kwargs):
        if False:
            yield {}
        logging.getLogger("openai.agents").error("Agent Studio SDK failure")
        raise RuntimeError("agent studio provider failure")

    monkeypatch.setattr(runner, "notify_tool_failure", _notify_tool_failure)
    monkeypatch.setattr(runner, "_run_agent_with_tracing", _raising_stream)
    caplog.set_level(logging.ERROR)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-agent-studio",
            agent=SimpleNamespace(name="Agent Studio Test", model="gpt-5", tools=[]),
        )
    )
    await asyncio.sleep(0)

    assert [event["type"] for event in events][-2:] == [
        "SUPERVISOR_ERROR",
        "RUN_ERROR",
    ]
    assert captured["notification"]["error_message"] == (
        "agent studio provider failure"
    )
    sdk_record = next(
        record
        for record in caplog.records
        if record.name == "openai.agents"
        and record.message == "Agent Studio SDK failure"
    )
    run_record = next(
        record
        for record in caplog.records
        if record.name == runner.logger.name
        and record.message.startswith("Run error")
    )
    assert not getattr(sdk_record, "sentry_skip_event", False)
    assert not getattr(run_record, "sentry_skip_event", False)


@pytest.mark.asyncio
async def test_run_agent_streamed_core_only_round_trip_does_not_require_specialists(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)

    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(
        runner,
        "create_supervisor_agent",
        lambda **_kwargs: SimpleNamespace(
            name="Query Supervisor",
            model="gpt-4o",
            tools=[SimpleNamespace(name="inspect_results", description="Inspect results")],
        ),
    )
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeRunResult(
            [_raw_response_stream_event(_FakeTextDelta("Core-only hello"))],
            final_output="Core-only hello",
        ),
    )

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-core",
        )
    )

    event_types = [event["type"] for event in events]
    assert event_types[0] == "RUN_STARTED"
    assert event_types[1] == "SUPERVISOR_START"
    assert "TEXT_MESSAGE_CONTENT" in event_types
    assert "TOOL_START" not in event_types
    assert "CHAT_OUTPUT_READY" not in event_types
    assert "FILE_READY" not in event_types
    assert event_types[-1] == "RUN_FINISHED"
    assert events[-1]["data"]["response"] == "Core-only hello"
    assert captured["committed"] == ["Query Supervisor"]


@pytest.mark.asyncio
async def test_runner_traces_impossible_top_level_curation_shaped_output(monkeypatch):
    trace_events = []

    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(
        runner,
        "structured_result_requires_evidence",
        lambda *args, **kwargs: False,
    )
    monkeypatch.setattr(
        runner,
        "extract_evidence_records_from_structured_result",
        lambda _structured_result, **_kwargs: [],
    )
    monkeypatch.setattr(
        runner,
        "write_extraction_trace_event",
        lambda **event: trace_events.append(event) or event,
    )
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeRunResult(
            [],
            final_output={
                "domain_pack_id": "agr.alliance.gene_expression",
                "curatable_objects": [
                    {
                        "object_type": "gene_expression_annotation",
                        "pending_ref_id": "annotation-1",
                    }
                ],
                "metadata": {},
            },
        ),
    )

    emitted_events = [
        event
        async for event in runner._run_agent_with_tracing(
            agent=SimpleNamespace(
                name="Query Supervisor",
                tools=[],
                model="gpt-4o",
                output_type=None,
            ),
            input_items=[{"role": "user", "content": "extract expression"}],
            user_id="user-1",
            document_id=None,
            document_name=None,
            user_message="extract expression",
            trace_id="trace-curation-shaped",
        )
    ]

    assert not any(event.get("type") == "RUN_ERROR" for event in emitted_events)
    diagnostic_event = next(
        event
        for event in trace_events
        if event.get("event_type")
        == "extraction_builder.top_level_curation_shaped_structured_output"
    )
    assert diagnostic_event["trace_id"] == "trace-curation-shaped"
    assert diagnostic_event["output_summary"]["object_count"] == 1
    assert diagnostic_event["metadata"]["agent"] == "Query Supervisor"


@pytest.mark.asyncio
async def test_run_agent_with_tracing_skips_sentry_span_for_unlabeled_custom_agent(monkeypatch):
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(
        runner,
        "gen_ai_conversation_scope",
        lambda _conversation_id: pytest.fail("custom Agent Studio-style runs must not bind Sentry conversations"),
    )
    monkeypatch.setattr(
        runner,
        "gen_ai_invoke_agent_span",
        lambda **_kwargs: pytest.fail("custom Agent Studio-style runs must not start Sentry AI spans"),
    )
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeRunResult([], final_output="ok"),
    )

    emitted_events = [
        event
        async for event in runner._run_agent_with_tracing(
            agent=SimpleNamespace(
                name="Agent Studio Custom Agent",
                tools=[],
                model="gpt-5.5",
                output_type=None,
            ),
            input_items=[{"role": "user", "content": "hello"}],
            user_id="user-1",
            document_id=None,
            document_name=None,
            user_message="hello",
            trace_id="trace-custom-agent",
        )
    ]

    assert any(event.get("type") == "RUN_FINISHED" for event in emitted_events)


@pytest.mark.asyncio
async def test_run_agent_with_tracing_starts_sentry_span_for_explicit_workflow(monkeypatch):
    calls = []

    class FakeSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

    def _fake_sentry_span(**kwargs):
        calls.append(("span", kwargs))
        return _FakeContextManager(FakeSpan())

    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(runner, "gen_ai_conversation_scope", lambda _conversation_id: _FakeContextManager())
    monkeypatch.setattr(runner, "gen_ai_invoke_agent_span", _fake_sentry_span)
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeRunResult([], final_output="ok"),
    )

    emitted_events = [
        event
        async for event in runner._run_agent_with_tracing(
            agent=SimpleNamespace(
                name="Flow Supervisor",
                tools=[],
                model="gpt-5.5",
                output_type=None,
                group_tool_exposure={
                    "active_group_ids": ["ZFIN"],
                    "base_tool_ids": ["search_document"],
                    "added_tool_ids": ["zfin_helper"],
                    "denied_tool_ids": [],
                },
            ),
            input_items=[{"role": "user", "content": "run flow"}],
            user_id="user-1",
            document_id="doc-1",
            document_name="paper.pdf",
            user_message="run flow",
            trace_id="trace-flow",
            sentry_workflow="execute_flow",
            sentry_span_data={"ai_curation.flow.total_steps": 2},
        )
    ]

    assert any(event.get("type") == "RUN_FINISHED" for event in emitted_events)
    assert calls[0][0] == "span"
    assert calls[0][1]["workflow"] == "execute_flow"
    assert calls[0][1]["span_data"]["ai_curation.flow.total_steps"] == 2
    assert calls[0][1]["span_data"]["ai_curation.agent.group_tool_exposure"] == {
        "active_group_ids": ["ZFIN"],
        "base_tool_ids": ["search_document"],
        "added_tool_ids": ["zfin_helper"],
        "denied_tool_ids": [],
    }
    assert ("data", "ai_curation.tool_call.count", 0) in calls
    post_stream_span = next(
        call
        for call in calls
        if call[0] == "span" and call[1]["workflow"] == "execute_flow_post_stream"
    )
    assert post_stream_span[1]["output_preview"] == "ok"
    assert post_stream_span[1]["finalization_status"] == "accepted"


@pytest.mark.asyncio
async def test_runner_propagates_sdk_stream_errors(monkeypatch):
    sentry_calls = []

    class FakeSentrySpan:
        def set_data(self, key, value):
            sentry_calls.append(("data", key, value))

    def _fake_sentry_span(**kwargs):
        sentry_calls.append(("span", kwargs))
        return _FakeContextManager(FakeSentrySpan())

    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "clear_collected_events", lambda: None)
    monkeypatch.setattr(runner, "gen_ai_conversation_scope", lambda _conversation_id: _FakeContextManager())
    monkeypatch.setattr(runner, "gen_ai_invoke_agent_span", _fake_sentry_span)
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeFailingRunResult(),
    )

    with pytest.raises(
        TimeoutError,
        match="Responses websocket connect timed out",
    ):
        async for _event in runner._run_agent_with_tracing(
            agent=SimpleNamespace(
                name="Flow Supervisor",
                tools=[],
                model="gpt-5.5",
                output_type=None,
            ),
            input_items=[{"role": "user", "content": "run flow"}],
            user_id="user-1",
            document_id=None,
            document_name=None,
            user_message="run flow",
            trace_id="trace-sdk-timeout",
            sentry_workflow="execute_flow",
        ):
            pass

    error_span = next(
        call
        for call in sentry_calls
        if call[0] == "span" and call[1]["workflow"] == "execute_flow_post_stream"
    )
    assert error_span[1]["finalization_status"] == "error"
    assert error_span[1]["validation_status"] == "error"
    assert error_span[1]["span_data"]["ai_curation.error.detail"]["error_type"] == "TimeoutError"
    assert error_span[1]["span_data"]["ai_curation.error.detail"]["phase"] == "runner_stream"
    assert ("data", "ai_curation.finalization.status", "error") in sentry_calls


@pytest.mark.asyncio
async def test_run_agent_streamed_retries_transient_groq_tool_call_parse_failure(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    monkeypatch.setattr(runner, "get_groq_tool_call_max_retries", lambda: 1)
    monkeypatch.setattr(runner, "get_groq_tool_call_retry_delay_seconds", lambda: 0.0)

    attempts = {"count": 0}

    async def _flaky_run(**_kwargs):
        attempts["count"] += 1
        if attempts["count"] == 1:
            if False:
                yield {}
            raise RuntimeError(
                "GroqException - Failed to parse tool call arguments as JSON"
            )
        yield {
            "type": "RUN_FINISHED",
            "data": {"response_length": 3, "tool_calls": 0, "agents_used": ["Supervisor"]},
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _flaky_run)

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "hello"}],
            user_id="user-5",
            agent=SimpleNamespace(
                name="Flow Supervisor",
                model=SimpleNamespace(
                    model="stub-groq-model",
                    _agr_provider_id="groq",
                ),
                tools=[],
            ),
        )
    )

    event_types = [event["type"] for event in events]
    assert "SUPERVISOR_RETRY" in event_types
    assert event_types[-1] == "RUN_FINISHED"
    assert attempts["count"] == 2


@pytest.mark.asyncio
async def test_run_agent_streamed_requires_trailing_user_context_message(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)

    with pytest.raises(ValueError, match="context_messages must end with a user message"):
        await _collect_events(
            runner.run_agent_streamed(
                context_messages=[{"role": "assistant", "content": "not a prompt"}],
                user_id="user-invalid",
            )
        )


@pytest.mark.asyncio
async def test_run_agent_streamed_requires_context_message_list(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)

    with pytest.raises(TypeError, match="context_messages must be a list of message dicts"):
        await _collect_events(
            runner.run_agent_streamed(
                context_messages=None,
                user_id="user-invalid",
            )
        )


@pytest.mark.asyncio
async def test_run_agent_streamed_normalizes_flow_context_roles(monkeypatch):
    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)

    async def _fake_run_agent_with_tracing(**kwargs):
        captured["run_kwargs"] = kwargs
        yield {
            "type": "RUN_FINISHED",
            "data": {"response_length": 5, "tool_calls": 0, "agents_used": ["Supervisor"]},
        }

    monkeypatch.setattr(runner, "_run_agent_with_tracing", _fake_run_agent_with_tracing)

    await _collect_events(
        runner.run_agent_streamed(
            context_messages=[
                {"role": "flow", "content": "previous flow memory"},
                {"role": "user", "content": "hello"},
            ],
            user_id="user-flow",
        )
    )

    assert captured["run_kwargs"]["input_items"] == [
        {"role": "assistant", "content": "previous flow memory"},
        {"role": "user", "content": "hello"},
    ]


@pytest.mark.asyncio
async def test_deferred_agent_run_commits_the_prompt_it_sends_and_recovers_bare_calls(monkeypatch):
    """ALL-1280: a provided extractor with deferred tools, run by the chat runner."""
    from agents import Agent, FunctionTool

    from src.lib.config.tool_loading_loader import ToolLoadingPolicy
    from src.lib.openai_agents import tool_surface

    captured = {}

    class _FakeProvider:
        async def aclose(self):
            return None

    def _tool(name):
        async def invoke(_ctx, _args):
            return name

        return FunctionTool(
            name=name,
            description=f"Run {name}",
            params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
            on_invoke_tool=invoke,
        )

    namespaces = {
        "record_evidence": ("evidence_maintenance", "Record and maintain evidence."),
    }
    monkeypatch.setattr(
        tool_surface,
        "resolve_tool_loading_policy",
        lambda *_args: ToolLoadingPolicy(mode="deferred"),
    )
    monkeypatch.setattr(tool_surface, "model_supports_tool_search", lambda *_args: True)
    monkeypatch.setattr(tool_surface, "declarative_namespace_resolver", lambda: namespaces.get)
    _patch_common_runtime(monkeypatch, captured)
    # This test observes the real prompt commit.
    monkeypatch.setattr(runner, "commit_pending_prompts", commit_pending_prompts)
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "_build_request_openai_provider", lambda _client: _FakeProvider())
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(runner, "provider_context_preflight", lambda **_kwargs: None)
    monkeypatch.setattr(runner, "write_extraction_trace_event", lambda **event: event)
    monkeypatch.setattr(runner, "write_stream_event", lambda *args, **kwargs: None)

    def _run_streamed(agent, **kwargs):
        captured["run_config"] = kwargs["run_config"]
        captured["instructions"] = agent.instructions
        captured["active_agent"] = agent
        captured["used_prompt_runs"] = get_used_prompt_runs()
        return _FakeRunResult(
            [_raw_response_stream_event(_FakeTextDelta("done"))], final_output="done"
        )

    monkeypatch.setattr(runner.Runner, "run_streamed", _run_streamed)

    agent = Agent(
        name="Gene Extractor",
        instructions="Extract genes.",
        model="gpt-5.5",
        tools=[_tool("read_chunk"), _tool("record_evidence")],
    )
    agent.tool_surface_runtime = "extractor"
    clear_prompt_context()
    bind_prompt_run(
        agent,
        set_pending_prompts(
            agent.name,
            [_prompt("extract prompt")],
            effective_prompt_hash="hash-extract",
            layer_manifest=_manifest("gene_extractor", "Extract genes.", "hash-extract"),
        ),
    )
    try:
        events = await _collect_events(
            runner._run_agent_with_tracing(
                agent=agent,
                input_items=[{"role": "user", "content": "go"}],
                user_id="user-1",
                document_id=None,
                document_name=None,
                user_message="go",
                trace_id="trace-deferred",
            )
        )
    finally:
        clear_prompt_context()

    assert events[-1]["type"] == "RUN_FINISHED"
    assert captured["active_agent"] is not agent
    assert agent.instructions == "Extract genes."
    note = tool_surface.deferred_tools_note(captured["active_agent"].tool_surface)
    assert captured["instructions"] == f"Extract genes.\n\n{note}"
    [used_run] = captured["used_prompt_runs"]
    assert used_run.assembly.layer_manifest["layers"][-1]["content"] == note
    assert captured["run_config"].tool_not_found_behavior == "return_error_to_model"
    assert captured["run_config"].tool_error_formatter is not None


def _staged_probe_impl() -> str:
    from src.lib.openai_agents.extraction_builder_workspace import (
        get_active_extraction_builder_workspace,
    )

    workspace = get_active_extraction_builder_workspace()
    return f"staged run={workspace.run_id}"


class _RunStateToolCallingRunResult:
    final_output = "done"

    def __init__(self, agent, captured):
        self._agent = agent
        self._captured = captured

    async def stream_events(self):
        tool = next(t for t in self._agent.tools if t.name == "stage_probe_observation")
        self._captured["tool_output"] = await tool.on_invoke_tool(
            tool_context(tool.name, run_config=None), "{}"
        )
        if False:
            yield None

    def to_input_list(self):
        return [{"role": "user", "content": "stage"}]


@pytest.mark.asyncio
async def test_provided_builder_agent_without_profile_binds_run_state_tools(monkeypatch):
    """Direct runs (Agent Studio Test, benchmarks) bind builder run state for every agent."""
    import contextvars

    from agents import function_tool

    from src.lib.openai_agents import streaming_tools

    @function_tool(name_override="stage_probe_observation")
    def _package_stage_probe() -> str:
        """Stage one probe observation."""
        # Unbound package tools execute in the package subprocess, where none of
        # the run's context exists.
        return contextvars.Context().run(_staged_probe_impl)

    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "OpenAIProvider", lambda *args, **kwargs: object())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(
        streaming_tools,
        "_run_state_tool_impls",
        lambda: {"stage_probe_observation": "probe.module:_stage_probe_observation_impl"},
    )
    monkeypatch.setattr(streaming_tools, "_import_callable", lambda _path: _staged_probe_impl)
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda agent, **_kwargs: _RunStateToolCallingRunResult(agent, captured),
    )

    events = await _collect_events(
        runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "stage one observation"}],
            user_id="user-1",
            session_id="custom-test-1",
            agent=SimpleNamespace(
                name="Domain Builder", model="gpt-4o", tools=[_package_stage_probe]
            ),
        )
    )

    assert events[-1]["type"] == "RUN_FINISHED"
    output = str(captured["tool_output"])
    assert output.startswith("staged run="), output


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,code,is_policy", [
    ("invalid_request_error", "bio_policy", True),
    ("invalid_request_error", "context_length_exceeded", False),
    ("server_error", None, False),
])
async def test_chat_propagated_provider_failure(monkeypatch, caplog, error_type, code, is_policy):
    import sentry_sdk
    from sentry_sdk.integrations.logging import LoggingIntegration
    from agents import UserError
    from agents.models.openai_responses import ResponsesWebSocketError
    from src.lib.observability import sentry

    captured = {}
    _patch_common_runtime(monkeypatch, captured)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)

    class RootSpan:
        trace_id = "trace-policy"
        id = "span-policy"

        def update(self, **kwargs):
            pass

    class Langfuse:
        def start_as_current_observation(self, **kwargs):
            return _FakeContextManager(RootSpan())

    monkeypatch.setattr(runner, "get_langfuse", lambda: Langfuse())
    monkeypatch.setattr(runner, "propagate_attributes", lambda **kw: _FakeContextManager())
    reports = []
    notifications = []

    async def notify(**kwargs):
        notifications.append(kwargs)

    async def fail():
        if False:
            yield None
        try:
            raise ResponsesWebSocketError({"type": "error", "error": {
                "type": error_type, "code": code, "message": "PRIVATE PROVIDER PAYLOAD", "param": None,
            }})
        except ResponsesWebSocketError as exc:
            raise UserError("PRIVATE SDK WRAPPER") from exc

    async def close():
        pass

    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", lambda: SimpleNamespace(close=close))
    monkeypatch.setattr(runner, "_build_request_openai_provider", lambda client: SimpleNamespace(aclose=close))
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner.Runner, "run_streamed", lambda *a, **kw: SimpleNamespace(stream_events=fail))
    monkeypatch.setattr(runner, "notify_tool_failure", notify)
    caplog.set_level(logging.ERROR)
    # Exercise the actual producer log before terminal capture, with real serialization.
    with sentry_sdk.Client(
        dsn="http://public@example.invalid/1", transport=reports.append,
        before_send=sentry.before_send, include_local_variables=False,
        integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
        default_integrations=False,
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        events = await _collect_events(runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "extract"}], user_id="user-policy",
        ))
        await asyncio.sleep(0)
        client.flush()
    terminal = next(event for event in events if event["type"] == "RUN_ERROR")
    producer = next(record for record in caplog.records if record.message.startswith("SDK producer error:"))
    assert producer.sentry_skip_event is is_policy
    assert len(notifications) == int(not is_policy)
    if is_policy:
        assert len(reports) == 1
        assert reports[0]["tags"]["provider"] == "openai"
        assert reports[0]["tags"]["failure_category"] == "provider_content_policy"
        assert reports[0]["contexts"]["runtime_exception"]["error_code"] == "bio_policy"
        assert reports[0]["contexts"]["runtime_exception"]["retryable"] is False
        assert "PRIVATE" not in repr(reports)
        assert terminal["data"]["retryable"] is False
        assert terminal["data"]["failure_category"] == "provider_content_policy"
        assert "PRIVATE" not in str(events)
        assert "Please try again" not in str(events)
    else:
        assert "PRIVATE" not in terminal["data"]["message"]
        assert terminal["data"]["failure_category"] == ("context_limit" if code == "context_length_exceeded" else "provider_unavailable")
        assert terminal["data"]["retryable"] is (code != "context_length_exceeded")
        audit = next(event for event in events if event["type"] == "SUPERVISOR_ERROR")
        assert "PRIVATE" not in str(audit)


@pytest.mark.asyncio
async def test_chat_awaits_preparation_and_propagates_cancellation(monkeypatch):
    entered = asyncio.Event()

    async def fetch(document_id, user_id, document_name):
        assert (document_id, user_id, document_name) == ("doc", "user", "paper.pdf")
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr("src.lib.document_context.DocumentContext.fetch", fetch)
    task = asyncio.create_task(_collect_events(runner.run_agent_streamed(
        context_messages=[{"role": "user", "content": "Read this paper"}],
        user_id="user", session_id="session", document_id="doc", document_name="paper.pdf",
    )))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        assert not task.done()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_traced_chat_cross_context_close_completes_without_error_events(monkeypatch, caplog):
    from unittest.mock import MagicMock

    _patch_common_runtime(monkeypatch, {})
    langfuse = MagicMock()
    langfuse.start_as_current_observation.return_value.__enter__.return_value.trace_id = "trace-close"
    monkeypatch.setattr(runner, "get_langfuse", lambda: langfuse)
    monkeypatch.setattr(runner, "propagate_attributes", lambda **kwargs: _FakeContextManager())
    monkeypatch.setattr(runner, "write_stream_event", lambda *args, **kwargs: None)

    async def active_run(**kwargs):
        yield {"type": "TEXT_MESSAGE_CONTENT", "data": {"delta": "fixture"}}

    monkeypatch.setattr(runner, "_run_agent_with_groq_retry", active_run)
    stream = runner.run_agent_streamed(
        context_messages=[{"role": "user", "content": "fixture"}], user_id="fixture",
    )

    async def read_partial_turn():
        async for event in stream:
            if event["type"] == "TEXT_MESSAGE_CONTENT":
                return
        pytest.fail("Run ended before its first text event")

    await asyncio.create_task(read_partial_turn())
    await stream.aclose()
    assert "Skipped chat_validation_review context reset" in caplog.text
    assert not [record for record in caplog.records if record.levelno >= logging.ERROR]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("final_output", "expected_response"),
    [
        (
            "No re-embedding is needed; the TSV is ready below.",
            "No re-embedding is needed; the TSV is ready below.",
        ),
        ("", ""),
    ],
)
async def test_flow_supervisor_run_finished_uses_closing_answer_not_pre_tool_deltas(
    monkeypatch, final_output, expected_response
):
    """Flow supervisor RUN_FINISHED must keep only the final authored turn, not pre-tool deltas."""
    class _FakeStreamResult:
        def __init__(self, final_text: str):
            self.final_output = final_text

        async def stream_events(self):
            yield SimpleNamespace(
                type="raw_response_event",
                data=_FakeTextDelta("Running the reagent extractor first. "),
            )
            if self.final_output:
                yield SimpleNamespace(
                    type="raw_response_event",
                    data=_FakeTextDelta(self.final_output),
                )

    class _Provider:
        async def aclose(self):
            return None

    class _Client:
        async def close(self):
            return None

    _patch_common_runtime(monkeypatch, {})
    monkeypatch.setattr(runner, "SafeLangfuseAsyncOpenAI", _Client)
    monkeypatch.setattr(runner, "_build_request_openai_provider", lambda _client: _Provider())
    monkeypatch.setattr(runner, "RunConfig", SDKRunConfig)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "ResponseTextDeltaEvent", _FakeTextDelta)
    monkeypatch.setattr(
        runner.Runner,
        "run_streamed",
        lambda *_args, **_kwargs: _FakeStreamResult(final_output),
    )
    monkeypatch.setattr(runner, "write_stream_event", lambda *_args, **_kwargs: None)

    agent = SimpleNamespace(
        name="Flow Supervisor: Reagent Extractor",
        model="gpt-5",
        tools=[],
        tool_surface_runtime="flow_supervisor",
    )
    events = await _collect_events(
        runner._run_agent_with_tracing(
            agent=agent,
            input_items=[{"role": "user", "content": "Does the spreadsheet need re-embedding?"}],
            user_id="user-1",
            document_id=None,
            document_name=None,
            user_message="Does the spreadsheet need re-embedding?",
            trace_id="trace-flow-closing-only",
        )
    )
    run_finished = next(event for event in events if event["type"] == "RUN_FINISHED")
    assert run_finished["data"]["response"] == expected_response
    assert "Running the reagent extractor first." not in run_finished["data"]["response"]
