"""Layout U stable prompt support: per-run developer context carried outside instructions.

Keep agent ``instructions`` byte-identical across runs so OpenAI prompt caching
reuses the static prefix. Per-run text (document name/hierarchy, validator slot
contracts, flow supervisor document/inspection context) travels on the agent's
``run_developer_context`` dataclass field so ``Agent.clone()``, Sentry's
``dataclasses.replace()``, and fan-out writer cloning preserve it, and
``MeasuredModel`` injects it as a developer message right after leading user
message(s), or at the latest turn boundary for session-backed authoring.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from agents import Agent
from agents.exceptions import UserError


class StablePromptContextError(UserError):
    """Non-retryable fail-closed error when per-run developer context cannot be safely injected."""


def get_run_developer_context(agent: Any) -> str | None:
    """Return stripped per-run developer context from an agent, or None when empty."""
    raw = getattr(agent, "run_developer_context", None)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    return text or None


def append_run_developer_context(agent: Any, text: str | None) -> None:
    """Append per-run developer context onto an agent without mutating instructions."""
    if not isinstance(text, str):
        return
    addition = text.strip()
    if not addition:
        return
    existing = get_run_developer_context(agent)
    agent.run_developer_context = f"{existing}\n\n{addition}" if existing else addition


def require_measurement_wrapper_installed(agent: Any) -> None:
    """Fail closed if an agent carries run_developer_context without MeasuredModel active."""
    from .model_request_measurement import MeasuredModel, model_request_measurement_installed

    agent_model = getattr(agent, "model", None)
    if isinstance(agent_model, MeasuredModel) and agent_model._agent is not agent:
        if model_request_measurement_installed():
            return
        if (
            get_run_developer_context(agent) is not None
            or get_run_developer_context(agent_model._agent) is not None
        ):
            agent_name = getattr(agent, "name", None) or "unknown"
            raise StablePromptContextError(
                f"Refusing to run agent '{agent_name}' because its MeasuredModel wrapper is "
                "bound to a different agent and install_model_request_measurement() is not installed."
            )
        return
    if get_run_developer_context(agent) is None:
        return
    if isinstance(agent_model, MeasuredModel):
        return
    if model_request_measurement_installed():
        return
    agent_name = getattr(agent, "name", None) or "unknown"
    raise StablePromptContextError(
        f"Refusing to run agent '{agent_name}' with per-run developer context because "
        "MeasuredModel request measurement is not installed. Call "
        "install_model_request_measurement() before running."
    )


def _is_compaction_item(item: Any) -> bool:
    if isinstance(item, Mapping):
        return item.get("type") == "compaction"
    return getattr(item, "type", None) == "compaction"


def _is_message_item(item: Any, roles: tuple[str, ...]) -> bool:
    if isinstance(item, Mapping):
        role = item.get("role")
        item_type = item.get("type", "message")
    else:
        role = getattr(item, "role", None)
        item_type = getattr(item, "type", "message")
    return role in roles and item_type in (None, "message")


def inject_run_developer_context(input_value: Any, context: str, *, latest_turn: bool = False) -> list[Any]:
    """Add context to a model-only copy, leaving SDK session and retry inputs intact.

    Layout U follows leading compaction and user items. Studio follows the most
    recent turn opener (user message or developer application event), before
    that turn's tool calls. A compaction item can replace the opener.
    """
    if isinstance(input_value, str):
        items: list[Any] = [{"role": "user", "content": input_value}]
    elif isinstance(input_value, Sequence) and not isinstance(input_value, (bytes, bytearray)):
        items = list(input_value)
    else:
        raise StablePromptContextError(
            "Cannot inject per-run developer context into unsupported model input type "
            f"'{type(input_value).__name__}'."
        )

    index = 0
    if latest_turn:
        for position in range(len(items) - 1, -1, -1):
            item = items[position]
            if _is_message_item(item, ("user", "developer")) or _is_compaction_item(item):
                index = position + 1
                break
        else:
            raise StablePromptContextError("Cannot locate the latest turn in the model input.")
    else:
        while index < len(items) and _is_compaction_item(items[index]):
            index += 1
        while index < len(items) and _is_message_item(items[index], ("user",)):
            index += 1

    developer_item = {"role": "developer", "content": context}
    return [*items[:index], developer_item, *items[index:]]


@dataclass(eq=False)
class StablePromptAgent(Agent):
    """SDK Agent that preserves ``run_developer_context`` across clones and fails closed."""

    run_developer_context: str | None = None
    context_at_latest_turn: bool = False

    async def get_system_prompt(self, run_context: Any) -> str | None:
        require_measurement_wrapper_installed(self)
        return await super().get_system_prompt(run_context)
