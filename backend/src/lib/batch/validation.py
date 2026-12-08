"""Flow validation for batch compatibility."""

from collections.abc import Mapping
from typing import Any

from src.lib.agent_studio.catalog_service import AGENT_REGISTRY
from src.lib.agent_studio.refused_flow_steps import CUSTOM_AGENT_KEY_PREFIX, refused_flow_step
from src.lib.executable_flow_graph import (
    ExecutableFlowTopologyError,
    project_executable_flow_graph,
)
from src.schemas.batch import BatchValidationResponse


def get_node_agent_id(flow_definition: dict, node_id: str) -> str | None:
    """Get agent_id for a node."""
    for node in flow_definition.get("nodes", []):
        if node["id"] == node_id:
            return node.get("data", {}).get("agent_id")
    return None


def has_batch_capability(agent_id: str, capability: str) -> bool:
    """Check if an agent has a specific batch capability."""
    agent = AGENT_REGISTRY.get(agent_id)
    if not agent:
        return False
    return capability in agent.get("batch_capabilities", [])


def flow_has_curation_handoff(flow_definition: dict) -> bool:
    """Return True when the flow already includes a curation handoff step."""
    if not isinstance(flow_definition, dict):
        return False
    try:
        projection = project_executable_flow_graph(flow_definition)
        candidate_agent_ids = [
            agent_id
            for node_id in projection.ordered_executable_node_ids
            if (agent_id := get_node_agent_id(flow_definition, node_id))
        ]
    except ExecutableFlowTopologyError:
        candidate_agent_ids = [
            agent_id
            for node in flow_definition.get("nodes", [])
            if isinstance(node, dict)
            and (agent_id := node.get("data", {}).get("agent_id"))
        ]
    return any(
        has_batch_capability(agent_id, "curation_handoff")
        for agent_id in candidate_agent_ids
    )


def validate_flow_for_batch(
    flow_definition: dict, *, entries_by_node: Mapping[str, Mapping[str, Any] | None] | None = None,
    active_group_ids: list[str] | None = None,
    owner: bool = True,
) -> BatchValidationResponse:
    """Validate a flow is compatible with batch processing.

    Rules:
    1. Must contain at least one node with pdf_extraction capability
    2. All exit nodes must have file_output or curation_handoff capability (not chat_output)
    3. No step may be one the flow policy refuses (a validator, a copy of one, or an
       internal agent): the same refusal as a flow save, said once at set-up instead
       of once per document.
    """
    try:
        projection = project_executable_flow_graph(flow_definition)
    except ExecutableFlowTopologyError as exc:
        return BatchValidationResponse(valid=False, errors=[str(exc)])

    errors = []
    error_codes = []
    control_node_ids = set(projection.control_node_ids)

    executable_node_ids = set(projection.ordered_executable_node_ids)
    for node in flow_definition.get("nodes", []):
        agent_id = node.get("data", {}).get("agent_id")
        # The same steps the executor runs (and refuses): never the entry node.
        if node.get("id") not in executable_node_ids or not agent_id:
            continue
        entry = (
            (entries_by_node or {}).get(node.get("id"))
            if agent_id.startswith(CUSTOM_AGENT_KEY_PREFIX) else AGENT_REGISTRY.get(agent_id)
        )
        refused = refused_flow_step(
            agent_id, entry, active_group_ids=list(active_group_ids or []), owner=owner,
        )
        if refused is not None:
            errors.append(refused.explanation)
            error_codes.append(refused.save_code)

    # Check flow contains at least one PDF extraction agent
    has_pdf_agent = False
    for node in flow_definition.get("nodes", []):
        if node.get("id") not in control_node_ids:
            continue
        agent_id = node.get("data", {}).get("agent_id")
        entry = entries_by_node.get(node.get("id")) if entries_by_node is not None else None
        custom = bool(agent_id and agent_id.startswith("ca_"))
        capable = (
            bool(entry and "pdf_extraction" in entry.get("batch_capabilities", []))
            if custom else bool(agent_id and has_batch_capability(agent_id, "pdf_extraction"))
        )
        if capable:
            has_pdf_agent = True
            break

    if not has_pdf_agent:
        errors.append("Flow must contain a PDF extraction agent (PDF Specialist or Gene Expression Extractor)")

    terminal_agent_ids = [
        agent_id
        for node_id in projection.terminal_node_ids
        if (agent_id := get_node_agent_id(flow_definition, node_id))
    ]
    executable_agent_ids = [
        agent_id
        for node_id in projection.ordered_executable_node_ids
        if (agent_id := get_node_agent_id(flow_definition, node_id))
    ]
    has_terminal_file_output = any(
        has_batch_capability(agent_id, "file_output")
        for agent_id in terminal_agent_ids
    )
    has_file_output = has_terminal_file_output or any(
        has_batch_capability(agent_id, "file_output")
        for agent_id in executable_agent_ids
    )
    has_terminal_curation_handoff = any(
        has_batch_capability(agent_id, "curation_handoff")
        for agent_id in terminal_agent_ids
    )
    has_curation_handoff = has_terminal_curation_handoff or any(
        has_batch_capability(agent_id, "curation_handoff")
        for agent_id in executable_agent_ids
    )
    has_batch_output = has_terminal_file_output or has_terminal_curation_handoff
    if not has_batch_output:
        if any(
            has_batch_capability(agent_id, "chat_output")
            for agent_id in terminal_agent_ids
        ):
            errors.append(
                "Flow ends with Chat Output - batch requires file output or curation handoff"
            )
        else:
            errors.append(
                "Flow must end with a file output agent (CSV, TSV, or JSON Formatter) "
                "or the Curation Handoff agent"
            )

    return BatchValidationResponse(
        valid=len(errors) == 0,
        errors=errors,
        error_codes=error_codes,
        has_file_output=has_file_output,
        has_curation_handoff=has_curation_handoff,
    )
