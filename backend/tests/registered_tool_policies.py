"""Inventory concrete callable IDs across Studio and the agent runtime for policy tests."""

import logging


def registered_tool_ids() -> set[str]:
    from src.api.agent_studio_opus_tools import get_all_opus_tools
    from src.lib.agent_studio.catalog_service import TOOL_BINDINGS, get_tool_registry
    from src.lib.agent_studio.flow_tools import register_flow_tools

    # Include every tab, including tools that require a populated draft at request time.
    studio_tools = get_all_opus_tools(
        ensure_registered=lambda _registry: register_flow_tools(),
        logger=logging.getLogger(__name__),
        is_allowed=lambda _name, _context: True,
    )
    return set(get_tool_registry()) | set(TOOL_BINDINGS) | {tool["name"] for tool in studio_tools}
