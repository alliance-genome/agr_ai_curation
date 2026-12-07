"""Authorized Workshop validator revisions reusing a packaged input contract.

A custom prompt is not a schema declaration. Only saved validators derived from
an opted-in packaged validator, retaining its result schema, can reuse its slots.
The capability identity includes the immutable executable revision, never a head.
"""
from contextlib import nullcontext
from dataclasses import replace
from uuid import UUID

from sqlalchemy import select

from src.schemas.profile_validator_mapping import ValidatorCapabilityRef

CUSTOM_BINDING_SEPARATOR = "--custom--"


def split_custom_validator_ref(ref: ValidatorCapabilityRef) -> tuple[ValidatorCapabilityRef, UUID] | None:
    """A declared package binding keeps its full identity, including any separators."""
    base, separator, suffix = ref.binding_id.rpartition(CUSTOM_BINDING_SEPARATOR)
    if not separator:
        return None
    try:
        revision_id = UUID(suffix)
    except ValueError:
        return None  # Custom references always end in a revision UUID.
    from src.lib.flows.validation_attachments import domain_pack_validation_registries

    registry = domain_pack_validation_registries().get(ref.domain_pack_id)
    if registry is not None:
        pack = registry.domain_pack
        if ((pack.package_id, pack.package_version, pack.version)
                == (ref.package_id, ref.package_version, ref.domain_pack_version)
                and any(binding.binding_id == ref.binding_id for binding in registry.bindings)):
            return None
    return ref.model_copy(update={"binding_id": base}), revision_id


def custom_validator_ref(base: ValidatorCapabilityRef, revision_id: UUID) -> ValidatorCapabilityRef:
    return base.model_copy(update={"binding_id": f"{base.binding_id}{CUSTOM_BINDING_SEPARATOR}{revision_id}"})


def pinned_validator_capability(base, *, agent_id, agent_key, name, revision_id, fingerprint):
    ref = custom_validator_ref(base.ref, revision_id)
    pin = {"agent_id": str(agent_id), "agent_key": agent_key,
           "revision_id": str(revision_id), "fingerprint": fingerprint}
    binding = replace(base.binding, binding_id=ref.binding_id, display_name=name, batch_enabled=False,
                      raw={**base.binding.raw, "custom_validator": pin})
    return replace(base, ref=ref, binding=binding)


def custom_validator_capabilities(packaged, *, user_id, active_group_ids, references=(), db=None):
    from src.lib.agent_studio.catalog_service import SavedToolUnavailable, authorized_revision_tool_ids, has_tool_binding
    from src.lib.agent_studio.custom_agent_service import list_custom_agents_visible_to_user
    from src.lib.agent_studio.execution_revision_service import get_execution_revision, ExecutionRevisionNotFoundError
    from src.lib.config.agent_loader import canonical_system_agent_key, get_agent_definition_for_package
    from src.lib.packages.tool_roles import forbidden_tools_on_validator
    from src.models.sql.agent import Agent
    from src.models.sql.agent_execution_revision import AgentExecutionRevision
    from src.models.sql.database import SessionLocal
    from src.schemas.domain_validator import is_domain_validator_result_schema
    from src.lib.config.schema_discovery import resolve_output_schema

    if user_id is None:
        return []
    by_binding = {cap.key(): cap for cap in packaged}
    result = []
    with (nullcontext(db) if db is not None else SessionLocal()) as session:
        candidates = {(agent.id, agent.execution_revision_id) for agent in list_custom_agents_visible_to_user(session, user_id)
                      if agent.execution_revision_id is not None}
        # Previously saved pins stay exact even after the custom head advances.
        for ref in references:
            parts = split_custom_validator_ref(ref)
            if parts is None:
                continue
            revision_id = parts[1]
            agent_id = session.scalar(select(AgentExecutionRevision.agent_id).where(
                AgentExecutionRevision.id == revision_id))
            if agent_id is not None:
                candidates.add((agent_id, revision_id))
        for agent_id, revision_id in candidates:
            try:
                revision, saved = get_execution_revision(session, agent_id, revision_id, user_id,
                                                        active_group_ids=list(active_group_ids))
            except (ExecutionRevisionNotFoundError, ValueError):
                continue
            schema_key = saved.output_contract.output_schema_key
            if saved.output_contract.output_mode != "domain" or not schema_key:
                continue
            if not is_domain_validator_result_schema(resolve_output_schema(schema_key)):
                continue
            try:
                tools = authorized_revision_tool_ids(session, saved, list(active_group_ids))
                tools_available = (not forbidden_tools_on_validator(tools, validator_role=True)
                                   and all(has_tool_binding(tool) for tool in tools))
            except SavedToolUnavailable:
                tools_available = False
            agent = session.get(Agent, agent_id)
            for capability in by_binding.values():
                source = capability.binding
                ref = source.validator_agent
                definition = get_agent_definition_for_package(ref.package_id, ref.agent_id) if ref else None
                if definition is None or saved.template_source != canonical_system_agent_key(definition):
                    continue
                if schema_key != definition.output_schema:
                    continue
                custom = pinned_validator_capability(
                    capability, agent_id=agent_id, agent_key=agent.agent_key, name=agent.name,
                    revision_id=revision.id, fingerprint=revision.fingerprint)
                if not tools_available:
                    custom = replace(custom, available=False, unavailable_reason="Validator tools are unavailable")
                result.append(custom)
    return result


def runtime_validator_user_id(identity=None, *, db=None):
    """Resolve the request's authenticated identity; never use the profile owner."""
    from src.lib.context import get_current_user_id
    from src.models.sql.database import SessionLocal
    from src.models.sql.user import User
    if identity is None:
        identity = get_current_user_id()
    if identity is None:
        return None
    if str(identity).isdigit():
        return int(identity)
    with (nullcontext(db) if db is not None else SessionLocal()) as session:
        return session.execute(select(User.id).where(User.auth_sub == identity)).scalar_one_or_none()


def build_custom_validator_agent(pin, runtime_context, *, benchmark_slot: str | None = None):
    """Reauthorize the exact custom revision again at dispatch, including tools."""
    from src.lib.agent_studio.catalog_service import get_agent_by_id, get_benchmark_agent_by_id
    from src.lib.openai_agents.benchmark_routing import benchmark_route_plan_active
    identity = runtime_context.user_id if runtime_context else None
    user_id = runtime_validator_user_id(identity)
    if user_id is None:
        raise ValueError("Authenticated user is required for custom validator execution")
    benchmark = benchmark_slot is not None and benchmark_route_plan_active()
    if benchmark:
        from src.lib.benchmarks.source_revisions import require_benchmark_source
        source = require_benchmark_source(benchmark_slot, pin["agent_key"])
        if str(source.agent_revision_id) != pin["revision_id"] or source.fingerprint != pin["fingerprint"]:
            raise ValueError("Custom validator differs from its frozen benchmark source")
    construction = get_benchmark_agent_by_id if benchmark else get_agent_by_id
    agent = construction(
        pin["agent_key"], db_user_id=user_id,
        user_id=identity if identity is not None else str(user_id),
        document_id=runtime_context.document_id if runtime_context else None,
        authenticated_groups=list(runtime_context.authenticated_groups or ()) if runtime_context else [],
        **({"benchmark_slot": benchmark_slot} if benchmark else {"execution_revision_id": pin["revision_id"]}),
    )
    if agent.execution_receipt["fingerprint"] != pin["fingerprint"]:
        raise ValueError("Custom validator revision fingerprint changed")
    return agent
