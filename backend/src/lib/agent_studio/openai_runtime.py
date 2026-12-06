"""OpenAI Agents SDK runtime for Agent Studio authoring conversations.

This module deliberately owns only provider orchestration. Authentication,
authorization, business-tool dispatch, durable chat rows, and curator approval
remain application concerns supplied by the API layer.
"""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field, replace
from uuid import uuid4
from typing import Any, AsyncIterator, Awaitable, Callable, Literal, Mapping, Sequence

from agents import (
    FunctionTool,
    ModelBehaviorError,
    ModelRefusalError,
    ModelSettings,
    RunConfig,
    Runner,
    ToolsToFinalOutputResult,
)
from langfuse import propagate_attributes
from openai import BadRequestError
from openai.types.responses import ResponseTextDeltaEvent

from src.lib.config.models_loader import get_model as get_catalog_model
from src.lib.observability.sentry import (
    gen_ai_conversation_scope,
    gen_ai_invoke_agent_span,
    set_redacted_ai_span_data,
    set_sentry_span_status,
)
from src.lib.openai_agents.config import (
    PromptCacheIdentity, ReasoningEffort, build_model_settings, get_agent_studio_openai_model,
    get_agent_studio_reasoning_effort, require_model_reasoning_effort,
)
from src.lib.openai_agents.langfuse_client import get_langfuse, is_openai_agents_tracing_enabled
from src.lib.observability.cost_context import (
    agent_identity, attach_agent_cost_identity, cost_scope, costed_stream, execution_context,
    runtime_context_for_boundary,
)
from src.lib.openai_agents.stable_prompts import StablePromptAgent
from src.lib.openai_agents.tool_surface import (
    ToolSurface,
    canonical_tool_name,
    compile_tool_surface,
    model_supports_tool_search,
    resolve_tool_loading_policy,
)
from src.lib.openai_agents.runner import (
    build_owned_openai_responses_resources,
    close_owned_openai_resources,
)
from src.lib.openai_agents.model_request_measurement import flatten_loaded_tool_definitions

logger = logging.getLogger(__name__)

ChatSurface = Literal["agent_studio", "benchmark_assistant"]


def _surface_identity(surface: ChatSurface) -> tuple[str, str, str]:
    return {
        "agent_studio": ("Agent Studio AI Chat", "Agent Studio Authoring Assistant", "agent_studio_authoring"),
        "benchmark_assistant": ("Benchmark AI Chat", "Benchmark Assistant", "benchmark_assistant"),
    }[surface]

def resolve_agent_studio_model() -> tuple[str, ReasoningEffort]:
    """Resolve the dedicated Chat model using canonical capability metadata."""
    model = get_catalog_model(get_agent_studio_openai_model())
    if model is None:
        raise ValueError("Agent Studio requires a registered Chat model")
    if model.provider.strip().lower() != "openai":
        raise ValueError("Agent Studio requires the Chat model to use OpenAI")
    reasoning = require_model_reasoning_effort(
        model.model_id, get_agent_studio_reasoning_effort(),
    )
    return model.model_id, reasoning


AGENT_STUDIO_OPENAI_MODEL, AGENT_STUDIO_REASONING_EFFORT = resolve_agent_studio_model()


@dataclass(frozen=True)
class ToolExecutionResult:
    """Application tool result in UI and model-facing representations."""

    full_output: Any
    provider_output: str


ToolExecutor = Callable[
    [str, dict[str, Any], str | None],
    Awaitable[ToolExecutionResult],
]


@dataclass(frozen=True)
class ExecutedTool:
    tool_name: str
    call_id: str | None
    arguments: dict[str, Any]
    output: Any


@dataclass
class AgentStudioRunState:
    """Mutable result populated while the SDK-owned run is streamed."""

    trace_id: str
    cost_run_id: str = field(default_factory=lambda: str(uuid4()))
    assistant_text_parts: list[str] = field(default_factory=list)
    executed_tools: list[ExecutedTool] = field(default_factory=list)
    review_message: str | None = None
    response_id: str | None = None
    usage_observed: bool = False
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    tool_search_calls: int = 0
    tool_search_outputs: int = 0
    tool_search_loaded_tools: int = 0
    tool_surface: ToolSurface | None = None

    @property
    def assistant_text(self) -> str:
        return "".join(self.assistant_text_parts)


def _mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, Mapping):
        return dict(value)
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        dumped = model_dump(exclude_unset=True)
        if isinstance(dumped, Mapping):
            return dict(dumped)
    return {}


def _tool_call_details(item: Any) -> tuple[str, str | None, dict[str, Any]]:
    raw_item = getattr(item, "raw_item", None)
    raw = _mapping(raw_item)
    wire_tool_name = str(
        getattr(item, "tool_name", None)
        or raw.get("name")
        or getattr(raw_item, "name", None)
        or "tool"
    )
    # Hosted search exposes deferred functions as ``namespace.tool_name``.
    # Keep that provider-only namespace out of the stable application SSE and
    # audit contracts, which use the registered application tool name.
    tool_name = canonical_tool_name(wire_tool_name)
    call_id_value = (
        getattr(item, "call_id", None)
        or raw.get("call_id")
        or raw.get("id")
        or getattr(raw_item, "call_id", None)
        or getattr(raw_item, "id", None)
    )
    call_id = str(call_id_value) if call_id_value is not None else None
    arguments_value = raw.get("arguments", getattr(raw_item, "arguments", None))
    if isinstance(arguments_value, str):
        try:
            parsed = json.loads(arguments_value)
        except json.JSONDecodeError:
            parsed = {}
    elif isinstance(arguments_value, Mapping):
        parsed = dict(arguments_value)
    else:
        parsed = {}
    return tool_name, call_id, parsed if isinstance(parsed, dict) else {}


def _execution_for_call(
    state: AgentStudioRunState,
    call_id: str | None,
) -> ExecutedTool | None:
    if call_id is not None:
        for execution in reversed(state.executed_tools):
            if execution.call_id == call_id:
                return execution
        return None
    return state.executed_tools[-1] if state.executed_tools else None


def _build_function_tool(
    definition: Mapping[str, Any],
    *,
    executor: ToolExecutor,
    state: AgentStudioRunState,
) -> FunctionTool:
    name = str(definition.get("name") or "").strip()
    description = str(definition.get("description") or "").strip()
    schema = definition.get("input_schema")
    if not name or not isinstance(schema, Mapping):
        raise ValueError("Agent Studio tool definitions require name and input_schema")

    async def invoke(context: Any, input_json: str) -> str:
        try:
            parsed = json.loads(input_json or "{}")
        except json.JSONDecodeError as exc:
            parsed = {"_invalid_json": str(exc)}
        if not isinstance(parsed, dict):
            parsed = {"_invalid_input_type": type(parsed).__name__}
        call_id_value = getattr(context, "tool_call_id", None)
        call_id = str(call_id_value) if call_id_value is not None else None
        result = await executor(name, parsed, call_id)
        from src.lib.openai_agents.run_history import record_runtime_payload
        await record_runtime_payload("canonical_tool_result", result.full_output, tool_name=name, call_id=call_id)
        state.executed_tools.append(
            ExecutedTool(
                tool_name=name,
                call_id=call_id,
                arguments=parsed,
                output=result.full_output,
            )
        )
        state.review_message = None
        expected = {
            "propose_workshop_draft_update": "workshop_authoring_proposal.v1",
            "propose_flow_draft_update": "flow_authoring_proposal.v1",
            "propose_paper_reference_draft": "paper_reference_proposal.v1",
            "propose_experiment_draft": "experiment_draft_proposal.v1",
        }.get(name)
        output = result.full_output
        if (expected and isinstance(output, Mapping)
                and output.get("contract_version") == expected
                and output.get("success") is True and output.get("valid") is True
                and output.get("pending_user_approval") is True):
            state.review_message = "Your change is ready for review. Choose Apply changes to update the draft, or Cancel. Nothing has been saved."
        return result.provider_output

    return FunctionTool(
        name=name,
        description=description,
        params_json_schema=dict(schema),
        on_invoke_tool=invoke,
        strict_json_schema=False,
    )


def build_agent_studio_tools(
    definitions: Sequence[Mapping[str, Any]],
    *,
    executor: ToolExecutor,
    state: AgentStudioRunState,
    namespace_for_tool: Callable[[str], tuple[str, str]],
    forced_tool_name: str | None = None,
    eager_tool_names: Sequence[str] = (),
) -> tuple[list[Any], dict[str, int]]:
    """Build one hosted-search surface from an already authorized tool universe.

    The shared tool-surface compiler applies the ``agent_studio`` loading
    policy (tool_loading.yaml): the forced tool, caller-required eager tools,
    and the policy's eager tools stay eager; every other tool is deferred into
    its Studio namespace. Eager names never add tools to the authorized universe.
    """

    tools = [
        _build_function_tool(
            definition,
            executor=executor,
            state=state,
        )
        for definition in definitions
    ]
    surface = compile_tool_surface(
        tools,
        runtime="agent_studio",
        agent_key="agent_studio_authoring",
        policy=resolve_tool_loading_policy("agent_studio"),
        supports_tool_search=model_supports_tool_search(AGENT_STUDIO_OPENAI_MODEL, "openai"),
        namespace_resolver=namespace_for_tool,
        forced_tool_names=(*eager_tool_names, *((forced_tool_name,) if forced_tool_name else ())),
        model=AGENT_STUDIO_OPENAI_MODEL,
        provider="openai",
    )
    state.tool_surface = surface
    return surface.tools, surface.counts


def build_agent_studio_model_settings(
    *,
    max_output_tokens: int,
    prompt_cache: PromptCacheIdentity,
    tool_choice: str | None = None,
) -> ModelSettings:
    """Return the exact OpenAI Responses settings required by Agent Studio.

    ``prompt_cache`` names the Studio assistant and its installed system prompt
    template, so every Studio session shares one stable prompt cache key.
    """

    shared_settings = build_model_settings(
        model=AGENT_STUDIO_OPENAI_MODEL,
        reasoning_effort=AGENT_STUDIO_REASONING_EFFORT,
        tool_choice=tool_choice,
        parallel_tool_calls=False,
        include_usage=True,
        provider_override="openai",
        prompt_cache=prompt_cache,
    )
    return replace(
        shared_settings,
        truncation="disabled",
        max_tokens=max_output_tokens,
        store=True,
    )


@contextmanager
def _studio_trace_scope(*, state: AgentStudioRunState, session_id: str, user_id: str,
                        surface: ChatSurface = "agent_studio"):
    """Parent SDK observations with the same identity exposed to the curator."""
    from src.lib.context import agent_request_scope
    with agent_request_scope(user_id=user_id, session_id=session_id, trace_id=state.trace_id), cost_scope(execution_context(activity="authoring", run_id=state.cost_run_id)):
        with _studio_langfuse_scope(state=state, session_id=session_id, user_id=user_id, surface=surface):
            yield


@contextmanager
def _studio_langfuse_scope(*, state: AgentStudioRunState, session_id: str, user_id: str,
                         surface: ChatSurface = "agent_studio"):
    client = get_langfuse()
    if client is None or not is_openai_agents_tracing_enabled():
        yield
        return
    with client.start_as_current_observation(
        trace_context={"trace_id": state.trace_id},
        name="agent-studio-chat" if surface == "agent_studio" else "benchmark-assistant-chat",
        as_type="span",
        metadata={"provider": "openai", "model": AGENT_STUDIO_OPENAI_MODEL},
    ):
        with propagate_attributes(
            session_id=session_id,
            user_id=user_id,
            trace_name=_surface_identity(surface)[0],
            tags=[surface.replace("_", "-"), "openai-agents"],
        ):
            yield


def _run_config(
    *,
    state: AgentStudioRunState,
    session_id: str,
    user_id: str,
    model_provider: Any,
    surface: ChatSurface = "agent_studio",
) -> RunConfig:
    return RunConfig(
        model_provider=model_provider,
        tracing_disabled=not is_openai_agents_tracing_enabled(),
        trace_include_sensitive_data=True,
        workflow_name=_surface_identity(surface)[0],
        group_id=session_id,
        trace_metadata={
            "langfuse_trace_id": state.trace_id,
            "session_id": session_id,
            "user_id": user_id,
            "provider": "openai",
            "model": AGENT_STUDIO_OPENAI_MODEL,
            "reasoning_effort": AGENT_STUDIO_REASONING_EFFORT,
        },
    )


def _capture_terminal_metadata(result: Any, state: AgentStudioRunState) -> None:
    state.response_id = getattr(result, "last_response_id", None)
    usage = getattr(getattr(result, "context_wrapper", None), "usage", None)
    if usage is None:
        return
    state.usage_observed = True
    state.input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    state.output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
    input_details = getattr(usage, "input_tokens_details", None)
    output_details = getattr(usage, "output_tokens_details", None)
    state.cached_input_tokens = int(getattr(input_details, "cached_tokens", 0) or 0)
    state.reasoning_tokens = int(getattr(output_details, "reasoning_tokens", 0) or 0)


def expected_agent_studio_terminal_outcome(exc: BaseException) -> str | None:
    """Classify provider outcomes that are product states, not runtime crashes."""

    if isinstance(exc, ModelRefusalError):
        return "refusal"
    if isinstance(exc, ModelBehaviorError) and "response.incomplete" in str(exc).lower():
        return "incomplete"
    if isinstance(exc, BadRequestError) and any(
        phrase in str(exc).lower()
        for phrase in ("too many tokens", "context length", "maximum context", "token limit")
    ):
        return "context_overflow"
    return None


@contextmanager
def _tracked_agent_span(**kwargs: Any):
    """Give the manual Sentry span a sanitized terminal outcome and status."""

    with gen_ai_invoke_agent_span(**kwargs) as span:
        try:
            yield span
        except BaseException as exc:
            expected_outcome = expected_agent_studio_terminal_outcome(exc)
            if expected_outcome is not None:
                outcome = expected_outcome
                status = "ok"
            elif type(exc).__name__ == "CancelledError":
                outcome = "cancelled"
                status = "cancelled"
            else:
                outcome = "error"
                status = "internal_error"
            if span is not None:
                set_sentry_span_status(span, status)
                set_redacted_ai_span_data(
                    span,
                    "ai_curation.agent_studio.outcome",
                    outcome,
                )
                set_redacted_ai_span_data(
                    span,
                    "ai_curation.error.detail",
                    {
                        "phase": str(kwargs.get("workflow") or "agent_studio"),
                        "error_type": type(exc).__name__,
                    },
                )
            raise
        else:
            if span is not None:
                set_sentry_span_status(span, "ok")
                set_redacted_ai_span_data(
                    span,
                    "ai_curation.agent_studio.outcome",
                    "completed",
                )


def _proposal_review_behavior(state: AgentStudioRunState):
    """A validated proposal is the end of this turn: the curator must review it."""
    def finish_at_review(_context: Any, tool_results: list[Any]) -> ToolsToFinalOutputResult:
        return ToolsToFinalOutputResult(
            is_final_output=state.review_message is not None,
            final_output=state.review_message,
        )
    return finish_at_review


@costed_stream
async def stream_agent_studio_run(
    *,
    instructions: str,
    run_developer_context: str | None = None,
    input_items: list[dict[str, Any]],
    tools: list[Any],
    state: AgentStudioRunState,
    session_id: str,
    user_id: str,
    max_turns: int,
    model_settings: ModelSettings,
    cancel_event: asyncio.Event | None = None,
    surface: ChatSurface = "agent_studio",
    current_turn_id: str | None = None,
) -> AsyncIterator[dict[str, Any]]:
    """Run the SDK-owned authoring loop and emit provider-neutral Studio events."""

    if cancel_event is not None and cancel_event.is_set():
        return
    _, agent_name, workflow = _surface_identity(surface)
    cancellation_task: asyncio.Task | None = None
    sdk_session = None
    result = None
    if current_turn_id is not None:
        from src.lib.openai_agents.chat_compaction_session import DurableChatHistorySession
        sdk_session = DurableChatHistorySession(session_id=session_id, user_id=user_id,
            current_turn_id=current_turn_id, chat_kind=surface)
    resources = build_owned_openai_responses_resources()
    try:
        run_config = _run_config(
            state=state,
            session_id=session_id,
            user_id=user_id,
            model_provider=resources.provider,
            surface=surface,
        )
        agent = StablePromptAgent(
            run_developer_context=run_developer_context,
            context_at_latest_turn=True,
            name=agent_name,
            instructions=(instructions + f"\nThis request allows at most {max_turns} model turns, including "
                          "the final response. Use consolidated inspections, reserve a turn to answer, "
                          "and report outstanding work as incomplete instead of starting unrelated lookups."),
            model=AGENT_STUDIO_OPENAI_MODEL,
            model_settings=model_settings,
            tools=tools,
            tool_use_behavior=_proposal_review_behavior(state),
        )
        agent.tool_surface = state.tool_surface
        attach_agent_cost_identity(agent, {
            **agent_identity(workflow, agent.name, "other"),
            "provider": "openai",
        })
        pending_calls: dict[str, tuple[str, dict[str, Any]]] = {}
        with _studio_trace_scope(state=state, session_id=session_id, user_id=user_id, surface=surface), gen_ai_conversation_scope(session_id):
            with _tracked_agent_span(
                agent_name=agent_name,
                model=AGENT_STUDIO_OPENAI_MODEL,
                conversation_id=session_id,
                provider_name="openai",
                response_streaming=True,
                workflow=workflow,
                agent_key=workflow,
                agent_source="runtime",
                trace_id=state.trace_id,
                span_data={
                    f"ai_curation.{surface}.input_item_count": len(input_items),
                    f"ai_curation.{surface}.tool_count": len(tools),
                },
            ):
                from src.lib.openai_agents.run_history import prepare_history_run
                agent.tool_surface_runtime = surface
                run_config = prepare_history_run(agent, run_config)
                state.tool_surface = getattr(agent, "tool_surface", state.tool_surface)
                if sdk_session is not None:
                    await sdk_session.acquire_run()
                result = Runner.run_streamed(
                    agent,
                    input=input_items,
                    max_turns=max_turns,
                    run_config=run_config,
                    session=sdk_session,
                )
                if cancel_event is not None:
                    async def stop_when_requested():
                        await cancel_event.wait()
                        result.cancel()
                    cancellation_task = asyncio.create_task(stop_when_requested())
                async for event in result.stream_events():
                    if getattr(event, "type", None) == "raw_response_event":
                        data = getattr(event, "data", None)
                        if isinstance(data, ResponseTextDeltaEvent):
                            delta = str(getattr(data, "delta", "") or "")
                            if delta:
                                state.assistant_text_parts.append(delta)
                                yield {"type": "TEXT_DELTA", "delta": delta}
                        continue

                    if getattr(event, "type", None) != "run_item_stream_event":
                        continue
                    event_name = getattr(event, "name", None)
                    item = getattr(event, "item", None)
                    if event_name == "tool_search_called":
                        state.tool_search_calls += 1
                        yield {"type": "TOOL_SEARCH", "status": "searching"}
                    elif event_name == "tool_search_output_created":
                        state.tool_search_outputs += 1
                        raw = _mapping(getattr(item, "raw_item", None))
                        loaded_count = len(flatten_loaded_tool_definitions(raw.get("tools")))
                        state.tool_search_loaded_tools += loaded_count
                        yield {
                            "type": "TOOL_SEARCH_RESULT",
                            "status": "loaded",
                            "loaded_tool_count": loaded_count,
                        }
                    elif getattr(item, "type", None) == "tool_call_item":
                        tool_name, call_id, arguments = _tool_call_details(item)
                        if call_id:
                            pending_calls[call_id] = (tool_name, arguments)
                        yield {
                            "type": "TOOL_USE",
                            "tool_name": tool_name,
                            "tool_input": arguments,
                            "call_id": call_id,
                        }
                    elif getattr(item, "type", None) == "tool_call_output_item":
                        call_id_value = getattr(item, "call_id", None)
                        call_id = str(call_id_value) if call_id_value is not None else None
                        execution = _execution_for_call(state, call_id)
                        pending = pending_calls.pop(call_id, None) if call_id else None
                        yield {
                            "type": "TOOL_RESULT",
                            "tool_name": (
                                execution.tool_name
                                if execution is not None
                                else (pending[0] if pending else "tool")
                            ),
                            "result": (
                                execution.output
                                if execution is not None
                                else getattr(item, "output", None)
                            ),
                            "call_id": call_id,
                        }
                if not (cancel_event is not None and cancel_event.is_set()) and (state.review_message or not state.assistant_text):
                    final_output = getattr(result, "final_output", None)
                    if isinstance(final_output, str) and final_output:
                        state.assistant_text_parts.append(final_output)
                        yield {"type": "TEXT_DELTA", "delta": final_output}
                _capture_terminal_metadata(result, state)
    finally:
        try:
            if sdk_session is not None:
                await sdk_session.release_run(result)
        finally:
            try:
                if cancellation_task is not None:
                    cancellation_task.cancel()
                    with suppress(asyncio.CancelledError):
                        await cancellation_task
            finally:
                await close_owned_openai_resources(
                    resources, trace_id=state.trace_id, user_id=user_id,
                )


async def run_forced_agent_studio_tool(
    *,
    instructions: str,
    run_developer_context: str | None = None,
    static_prompt: str,
    input_items: list[dict[str, Any]],
    tool_definition: Mapping[str, Any],
    executor: ToolExecutor,
    state: AgentStudioRunState,
    session_id: str,
    user_id: str,
    max_turns: int,
    max_output_tokens: int,
) -> ExecutedTool | None:
    """Run a bounded SDK turn that must execute one named application tool.

    ``static_prompt`` is the installed Studio system prompt template the
    instructions are rendered from; it keys the stable prompt cache.
    """

    tool_name = str(tool_definition.get("name") or "").strip()
    tools, _ = build_agent_studio_tools(
        [tool_definition],
        executor=executor,
        state=state,
        namespace_for_tool=lambda _name: ("studio_submission", "Suggestion submission"),
        forced_tool_name=tool_name,
    )
    resources = build_owned_openai_responses_resources()
    try:
        run_config = _run_config(
            state=state,
            session_id=session_id,
            user_id=user_id,
            model_provider=resources.provider,
        )
        agent = StablePromptAgent(
            run_developer_context=run_developer_context,
            context_at_latest_turn=True,
            name="Agent Studio Suggestion Assistant",
            instructions=instructions,
            model=AGENT_STUDIO_OPENAI_MODEL,
            model_settings=build_agent_studio_model_settings(
                max_output_tokens=max_output_tokens,
                tool_choice=tool_name,
                prompt_cache=PromptCacheIdentity(
                    agent_key="agent_studio_suggestion",
                    static_prompt=static_prompt,
                ),
            ),
            tools=tools,
            tool_use_behavior={"stop_at_tool_names": [tool_name]},
        )
        agent.tool_surface = state.tool_surface
        attach_agent_cost_identity(agent, {
            **agent_identity("agent_studio_suggestion", agent.name, "other"),
            "provider": "openai",
        })
        from src.lib.cost_ledger.runtime_context import runtime_agent_scope
        accounting = runtime_context_for_boundary(
            execution_context(activity="authoring_suggestion", run_id=state.cost_run_id),
            owner_subject=user_id,
        )
        with runtime_agent_scope(accounting, agent), _studio_trace_scope(state=state, session_id=session_id, user_id=user_id), gen_ai_conversation_scope(session_id):
            with _tracked_agent_span(
                agent_name="Agent Studio Suggestion Assistant",
                model=AGENT_STUDIO_OPENAI_MODEL,
                conversation_id=session_id,
                provider_name="openai",
                response_streaming=False,
                workflow="agent_studio_suggestion",
                agent_key="agent_studio_suggestion",
                agent_source="runtime",
                trace_id=state.trace_id,
                span_data={
                    "ai_curation.agent_studio.input_item_count": len(input_items),
                    "ai_curation.agent_studio.tool_count": len(tools),
                },
            ):
                from src.lib.openai_agents.run_history import prepare_history_run
                agent.tool_surface_runtime = "agent_studio"
                run_config = prepare_history_run(agent, run_config)
                state.tool_surface = getattr(agent, "tool_surface", state.tool_surface)
                result = await Runner.run(
                    agent,
                    input=input_items,
                    max_turns=max_turns,
                    run_config=run_config,
                )
        _capture_terminal_metadata(result, state)
        return state.executed_tools[-1] if state.executed_tools else None
    finally:
        await close_owned_openai_resources(
            resources,
            trace_id=state.trace_id,
            user_id=user_id,
        )
