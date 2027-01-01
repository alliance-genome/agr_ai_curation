"""One configured reviewer for direct/workspace phases; no runtime activation here."""

import asyncio
import re

from src.lib.openai_agents.model_settings_contract import model_settings_contract
from src.lib.openai_agents.model_request_measurement import (
    install_model_request_measurement,
)

from . import admission
from .provider import ExecutionBudget, budget_scope, guarded_await
from .tools import create_tools

install_model_request_measurement()


def _require_review_tools(agent):
    """Check the authorized source tools before any deferred-surface compilation."""
    from src.lib.packages.tool_roles import require_supervisor_review_tool_boundary

    surface = getattr(agent, "tool_surface", None)
    tools = surface.source_tools if surface is not None and agent.tools is surface.tools else agent.tools
    require_supervisor_review_tool_boundary(tool.name for tool in tools)


def create_reviewer(
    context,
    *,
    checkpoint_provider,
    authenticated_groups,
    refresh_inputs=None,
):
    from src.lib.agent_studio.catalog_service import get_agent_by_id
    from src.lib.openai_agents.tool_surface import apply_tool_surface
    from src.lib.observability.cost_context import (
        get_agent_cost_identity,
        attach_agent_cost_identity,
    )

    agent = get_agent_by_id(
        "validation_reviewer",
        user_id=context.history_scope.owner_id,
        document_id=context.history_scope.document_id,
        authenticated_groups=list(authenticated_groups),
    )
    agent.tools = create_tools(
        context, checkpoint_provider=checkpoint_provider, refresh_inputs=refresh_inputs
    )
    agent.tool_surface_runtime = "validation_reviewer"
    identity = get_agent_cost_identity(agent)
    attach_agent_cost_identity(agent, {**identity, "agent_role": "supervisor"})
    _require_review_tools(agent)
    apply_tool_surface(agent, runtime="validation_reviewer")
    return agent


def _review_model_overrides(supervisor, instructions):
    """Review runs on its configured model; pinned benchmark routes keep theirs."""
    from src.lib.openai_agents.benchmark_routing import benchmark_route_plan_active
    from src.lib.openai_agents.config import (
        PromptCacheIdentity,
        build_model_settings,
        get_model_for_agent,
        get_validation_review_model,
        get_validation_review_reasoning,
        resolve_model_provider,
    )

    model = get_validation_review_model()
    if not model or benchmark_route_plan_active():
        return {}
    provider = resolve_model_provider(model)
    parallel = getattr(supervisor.model_settings, "parallel_tool_calls", None)
    return {
        "model": get_model_for_agent(model, provider_override=provider),
        "model_settings": build_model_settings(
            model=model,
            reasoning_effort=get_validation_review_reasoning(),
            provider_override=provider,
            parallel_tool_calls=bool(parallel),
            prompt_cache=PromptCacheIdentity(
                agent_key="supervisor.validation_review", static_prompt=instructions,
            ),
        ),
    }


def _extractor_instructions(receipt):
    """The rules this extraction actually ran under, from its saved provenance."""
    from src.lib.openai_agents.tool_surface import DEFERRED_TOOLS_HEADING
    from .protocol import NO_SAVED_EXTRACTOR_INSTRUCTIONS, SAVED_EXTRACTOR_INSTRUCTIONS

    contract = receipt["contract"]
    if not contract:
        return NO_SAVED_EXTRACTOR_INSTRUCTIONS
    # A direct chat extractor's saved text ends with its own tool-loading note.
    # Only that trailing note is removed; the same heading elsewhere is kept, so a
    # later rule cannot be lost. If it ever fails to match, the closing line still
    # tells the reviewer those steps do not apply.
    tool_note = (
        r"\n\n" + re.escape(DEFERRED_TOOLS_HEADING)
        + r"\nTo keep your tool list short[^\n]*(?:\n- [^\n]*)*\Z"
    )
    rules = re.sub(tool_note, "", contract["instructions"])
    run_context = contract.get("run_developer_context")
    if isinstance(run_context, str) and run_context.strip():
        rules = f"{rules.rstrip()}\n\n{run_context.strip()}"
    # Paper text is inside the rules too, so it must not be able to close this block.
    rules = re.sub(
        r"</\s*saved_extractor_instructions\s*>", "[end of quoted tag]", rules, flags=re.IGNORECASE
    )
    return SAVED_EXTRACTOR_INSTRUCTIONS.format(
        agent_key=receipt["agent_key"], instructions=rules
    )


def _extractor_rules_identity(receipt):
    """Which saved setup a review's rules came from; empty means it had none."""
    from src.lib.validation_history import store

    contract = receipt["contract"]
    return {
        "extractor_agent": receipt["agent_key"],
        "extractor_contract_sha256": store.canonical(contract)[0] if contract else None,
    }


def create_supervisor_phase(
    context, *, supervisor, checkpoint_provider, authenticated_groups, extractor_receipt, **callbacks
):
    """Same supervisor identity and policy on the review model; a strictly smaller capability set.

    One review covers one extraction, so it carries only that extractor's rules.
    They live in the instructions, which every request resends and compaction
    leaves alone.
    """
    from src.lib.observability.cost_context import (
        get_agent_cost_identity,
        attach_agent_cost_identity,
    )
    from src.lib.openai_agents.tool_surface import apply_tool_surface
    from .protocol import REVIEW_PROTOCOL

    from src.lib.prompts.assembly import (
        PromptLayer,
        _bundle,
        _make_layer,
        prompt_templates_for_bundle,
    )
    from src.lib.prompts.context import set_pending_prompts, bind_prompt_run
    from src.lib.openai_agents.extraction_trace_events import write_extraction_trace_event
    from src.lib.openai_agents.langfuse_client import log_agent_config

    layers: list[PromptLayer] = list(
        getattr(supervisor, "validation_review_policy_layers", ())
    )
    layers.append(
        _make_layer(
            layer_id="supervisor:validation_review",
            kind="runtime_context",
            title="Supervisor validation review",
            content=REVIEW_PROTOCOL
            + "\n"
            + "Review the bound saved extraction using saved evidence and history. "
            "Delegate paper investigation through the authorized targeted-follow-up tool when available. "
            "Never read the paper directly, dispatch arbitrary agents, change the workflow, or author evidence. "
            "Only saved configured extractors and validators may perform the explicitly requested follow-up.",
            provenance="backend:validation_review",
            editable=False,
            locked=True,
            source_ref="src.lib.validation_review.protocol:REVIEW_PROTOCOL",
        )
    )
    # Rules vary by agent and paper, so they stay out of the shared cache identity.
    shared_prompt = _bundle("supervisor", layers).render()
    layers.append(
        _make_layer(
            layer_id="supervisor:saved_extractor_instructions",
            kind="runtime_context",
            title="Saved extractor instructions",
            content=_extractor_instructions(extractor_receipt),
            provenance="backend:validation_review",
            editable=False,
            locked=True,
            source_ref="validation_artifacts.provenance:extractor_contract",
        )
    )
    bundle = _bundle("supervisor", layers)
    instructions = bundle.render()
    agent = supervisor.clone(
        name=supervisor.name + " Validation Review",
        instructions=instructions,
        tools=create_tools(
            context, checkpoint_provider=checkpoint_provider, **callbacks
        ),
        handoffs=[],
        output_type=None,
        **_review_model_overrides(supervisor, shared_prompt),
    )
    if hasattr(agent, "run_developer_context"):
        agent.run_developer_context = None
    identity = get_agent_cost_identity(supervisor)
    attach_agent_cost_identity(
        agent, {**identity, "agent_id": context.actor_id, "agent_name": agent.name}
    )
    agent.tool_surface_base_instructions = agent.instructions
    agent.tool_surface_runtime = "validation_reviewer"
    prompt_id = set_pending_prompts(
        agent.name,
        list(prompt_templates_for_bundle(bundle)),
        effective_prompt_hash=bundle.hash,
        layer_manifest=bundle.to_manifest(),
    )
    bind_prompt_run(agent, prompt_id)
    _require_review_tools(agent)
    apply_tool_surface(agent, runtime="validation_reviewer")
    rules_identity = _extractor_rules_identity(extractor_receipt)
    write_extraction_trace_event(
        event_type="runtime.review_extractor_rules",
        output_summary={"review_episode_id": context.episode_id, **rules_identity},
    )
    log_agent_config(
        agent_name=agent.name,
        instructions=agent.instructions,
        model=str(agent.model),
        tools=[tool.name for tool in agent.tools],
        model_settings=model_settings_contract(agent.model_settings)
        if agent.model_settings
        else {},
        metadata={
            "review_episode_id": context.episode_id,
            "actor_id": context.actor_id,
            "effective_prompt_hash": bundle.hash,
            "layer_manifest": bundle.to_manifest(),
            **rules_identity,
        },
    )
    return agent


async def run(context, agent, *, input, run_config=None, check_followup=None):
    """A model's final prose cannot mark the episode complete; consult the ledger."""
    from src.lib.validation_history import store
    from src.lib.openai_agents.config import (
        get_validation_review_initial_corrective_continuations,
        get_validation_review_max_repeated_tool_calls,
    )
    from . import continuation
    from .observations import Observations, observation_scope

    def _policy_repeat_limit():
        from src.models.sql.validation_review import ValidationReviewEpisode
        try:
            with store.SessionLocal() as db:
                ep = db.get(ValidationReviewEpisode, context.episode_id)
                if ep is not None and isinstance(ep.policy, dict) and ep.policy.get("max_repeated_tool_calls") is not None:
                    return ep.policy["max_repeated_tool_calls"]
        except Exception:
            pass
        return get_validation_review_max_repeated_tool_calls()

    observations = Observations(
        max_repeated_tool_calls=_policy_repeat_limit()
    )
    allowance = get_validation_review_initial_corrective_continuations()
    consecutive_idle = 0
    last_output = None
    try:

        def policy_turns():
            with store.SessionLocal.begin() as db:
                return admission.remaining_reviewer_turns(
                    db, context.history_scope, context.episode_id
                )

        from src.lib.observability.cost_context import get_agent_cost_identity

        budget = ExecutionBudget(
            context.history_scope,
            context.episode_id,
            "reviewer_tokens",
            True,
            reviewer_agent_id=get_agent_cost_identity(agent)["agent_id"],
        )
        with budget_scope(budget), observation_scope(observations):
            from src.lib.openai_agents.tool_surface import apply_tool_surface

            _require_review_tools(agent)
            apply_tool_surface(agent, runtime="validation_reviewer")
            from src.lib.openai_agents.runner import (
                run_agent_with_owned_openai_resources,
            )
            from src.lib.prompts.context import commit_pending_prompts

            commit_pending_prompts(agent)
            flush_phase_config()
            from agents import RunConfig
            from dataclasses import replace

            phase_config = replace(
                run_config or RunConfig(),
                tool_not_found_behavior="return_error_to_model",
            )
            surface = getattr(agent, "tool_surface", None)
            source_tools = surface.source_tools if surface is not None else agent.tools
            tool_names = {tool.name for tool in source_tools}
            result = None
            while True:
                view = await asyncio.to_thread(continuation.inspect, context, tool_names, check_followup)
                if view["review"]["ready"]:
                    return {"output": last_output, "review": view["review"]}
                _, refusals = observations.snapshot()
                if not view["eligible"]:
                    return continuation.terminal(view, refusals, last_output)
                if observations.progress(view["signature"]):
                    consecutive_idle = 0
                elif consecutive_idle < allowance:
                    consecutive_idle += 1
                else:
                    return continuation.terminal(view, refusals, last_output, stalled=True)
                # Reuse SDK-owned exact history and the same compiled agent,
                # context policy and budget; the reminder carries no IDs or data.
                if result is not None:
                    input = [*result.to_input_list(),
                             {"role": "user", "content": continuation.REMINDER}]
                turns = await asyncio.to_thread(policy_turns)
                result = await guarded_await(
                    run_agent_with_owned_openai_resources(
                        agent, input, run_config=phase_config, max_turns=turns
                    )
                )
                last_output = result.final_output
    except Exception as error:
        from .stops import review_stop

        stopped = review_stop(error)
        if stopped is not None:
            response = await _stopped_response(context, stopped)
            if last_output is not None:
                response["output"] = last_output
            return response
        from .audit import report_operational_failure

        report_operational_failure(error)
        raise



async def _stopped_response(context, exc):
    from .stops import stop_reason

    status = await asyncio.to_thread(
        admission.status, context.history_scope, context.episode_id
    )
    return {
        "state": "complete" if status["ready"] else "needs_curator_review",
        "reason": stop_reason(exc),
        "resource": (
            exc.resource if isinstance(exc, admission.ReviewStopped) else None
        ),
        "review": status,
    }


def create_direct_supervisor(
    *,
    active_groups,
    model_override=None,
    temperature_override=None,
    reasoning_override=None,
):
    """Resolve supervisor policy/settings without building or logging a routing agent."""
    from agents import Agent
    from src.lib.openai_agents.config import (
        get_agent_config,
        get_model_for_agent,
        resolve_model_provider,
        PromptCacheIdentity,
    )
    from src.lib.openai_agents.agents.supervisor_agent import _build_model_settings
    from src.lib.prompts.assembly import build_agent_prompt_layers
    from src.lib.observability.cost_context import (
        attach_agent_cost_identity,
        agent_identity,
    )

    config = get_agent_config("supervisor")
    model = str(model_override or config.model).strip() or config.model
    provider = resolve_model_provider(model)
    bundle = build_agent_prompt_layers("supervisor", group_id=active_groups)
    layers = tuple(
        layer
        for layer in bundle.layers
        if layer.kind in {"group_rules", "curator_overlay"}
    )
    policy = "You are the supervisor for this direct-agent chat. Use only the capabilities provided for the current phase."
    policy += "\n\n" + "\n\n".join(layer.content for layer in layers)
    agent = Agent(
        name="Direct Chat Supervisor",
        instructions=policy,
        model=get_model_for_agent(model, provider_override=provider),
        model_settings=_build_model_settings(
            model,
            temperature=temperature_override
            if temperature_override is not None
            else config.temperature,
            reasoning_effort=reasoning_override
            if reasoning_override is not None
            else config.reasoning,
            provider_override=provider,
            prompt_cache=PromptCacheIdentity(
                agent_key="supervisor", static_prompt=policy
            ),
        ),
        tools=[],
    )
    agent.validation_review_policy_layers = layers
    attach_agent_cost_identity(
        agent,
        {
            **agent_identity(
                "supervisor.direct_chat", agent.name, "supervisor", bundle.hash
            ),
            "provider": provider,
        },
    )
    return agent


def flush_phase_config():
    from types import SimpleNamespace
    from src.lib.openai_agents.extraction_trace_events import (
        get_current_extraction_trace_run,
    )
    from src.lib.openai_agents.langfuse_client import flush_agent_configs

    trace = get_current_extraction_trace_run()
    if trace is not None:
        flush_agent_configs(
            SimpleNamespace(trace_id=trace.trace_id, id=trace.observation_id)
        )
