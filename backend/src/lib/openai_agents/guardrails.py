"""
Output guardrails for OpenAI Agents SDK.

This module provides output guardrails and tool-call tracking to validate
agent outputs before they are returned to users:
- ``enforce_uncited_negative_guardrail``: blocks negative/not-found claims
  when no search tool was called.
- ``ToolCallTracker`` and ``create_tool_required_output_guardrail``: ensure
  tool-dependent agents call at least one required tool before answering.
"""

import logging
import re
from typing import Optional, List, Sequence

from agents import (
    Agent,
    GuardrailFunctionOutput,
    RunContextWrapper,
)

from .models import Answer

logger = logging.getLogger(__name__)


# ============================================================================
# Output Guardrails
# ============================================================================

# Patterns that indicate a "not found" or negative answer
NEGATIVE_ANSWER_PATTERNS = [
    r'\bnot\s+found\b',
    r'\bno\s+results?\b',
    r'\bcould\s*n[\'o]t\s+find\b',
    r'\bwas\s*n[\'o]t\s+found\b',
    r'\bno\s+mention\b',
    r'\bno\s+information\b',
    r'\bdoes\s*n[\'o]t\s+appear\b',
    r'\bdoes\s*n[\'o]t\s+mention\b',
    r'\bdoes\s*n[\'o]t\s+contain\b',
    r'\bunable\s+to\s+find\b',
    r'\bno\s+relevant\b',
    r'\bnot\s+mentioned\b',
    r'\bnot\s+present\b',
    r'\bnot\s+in\s+the\s+document\b',
]

_COMPILED_NEGATIVE_PATTERNS = [
    re.compile(pattern, re.IGNORECASE) for pattern in NEGATIVE_ANSWER_PATTERNS
]


def _contains_negative_claim(text: str) -> bool:
    """Check if text contains negative/not-found claims."""
    for pattern in _COMPILED_NEGATIVE_PATTERNS:
        if pattern.search(text):
            return True
    return False


def enforce_uncited_negative_guardrail(
    answer: Answer,
    tools_called: Sequence[str],
) -> Optional[str]:
    """
    Robust check using actual tool calls (not self-reported sources).

    Trips if a negative/not-found claim is made without any real search tool usage.
    """
    answer_text = answer.answer if hasattr(answer, "answer") else str(answer)
    has_negative = _contains_negative_claim(answer_text)
    if not has_negative:
        return None

    lower_tools = [t.lower() for t in tools_called]
    has_search_tool = any(
        any(name in tool for name in ("search_document", "weaviate_search", "hybrid_search"))
        for tool in lower_tools
    )

    if not has_search_tool:
        return (
            "Cannot claim 'not found' without using a search tool. "
            "Please run the search tool and include a search log before answering."
        )

    return None


# ============================================================================
# Tool Call Tracking for "At Least One Tool" Guardrail
# ============================================================================

class ToolCallTracker:
    """
    Tracks tool calls within a single agent run.

    Use this with output guardrails to ensure the agent called at least
    one tool before returning a response (prevents hallucination).

    Usage:
        tracker = ToolCallTracker()

        # Wrap your tools
        wrapped_search = tracker.wrap_tool(search_tool)
        wrapped_read = tracker.wrap_tool(read_tool)

        # Check after run
        if not tracker.has_tool_calls():
            # Trip guardrail
    """

    def __init__(self):
        self._call_count = 0
        self._tool_names: List[str] = []

    def record_call(self, tool_name: str) -> None:
        """Record that a tool was called (qualified wire names are normalized)."""
        from .tool_surface import canonical_tool_name

        tool_name = canonical_tool_name(tool_name)
        self._call_count += 1
        self._tool_names.append(tool_name)
        logger.debug('[ToolCallTracker] Recorded call #%s: %s', self._call_count, tool_name)

    def has_tool_calls(self) -> bool:
        """Check if at least one tool was called."""
        return self._call_count > 0

    def get_call_count(self) -> int:
        """Get total number of tool calls."""
        return self._call_count

    def get_tool_names(self) -> List[str]:
        """Get list of tools that were called."""
        return self._tool_names.copy()

    def reset(self) -> None:
        """Reset the tracker for a new run."""
        self._call_count = 0
        self._tool_names = []


def create_tool_required_output_guardrail(
    tracker: ToolCallTracker,
    minimum_calls: int = 1,
    error_message: str = "You must use at least one tool to search the document before answering. Please use the search_document or read_section tool first."
):
    """
    Create an output guardrail that ensures tools were called.

    This prevents the agent from returning a response without actually
    searching the document (which could lead to hallucination).

    Args:
        tracker: ToolCallTracker instance that wraps the agent's tools
        minimum_calls: Minimum number of tool calls required (default: 1)
        error_message: Message to return if guardrail trips

    Returns:
        An output_guardrail function

    Example:
        tracker = ToolCallTracker()
        # Agent Studio passes this tracker through ToolExecutionContext while
        # resolving the configured tools.
        tools = resolve_tools(requested_tool_ids, execution_context)
        tool_guardrail = create_tool_required_output_guardrail(tracker)

        agent = Agent(
            tools=tools,
            output_guardrails=[tool_guardrail],
        )
    """
    from agents import output_guardrail

    @output_guardrail
    async def tool_required_guardrail(
        ctx: RunContextWrapper,
        agent: Agent,
        output
    ) -> GuardrailFunctionOutput:
        """Check that at least minimum_calls tools were used."""
        call_count = tracker.get_call_count()

        if call_count < minimum_calls:
            logger.warning(
                f"[Guardrail] Tool requirement not met: {call_count}/{minimum_calls} calls. "
                f"Agent tried to respond without using tools."
            )
            return GuardrailFunctionOutput(
                output_info={
                    "error": "tool_requirement_not_met",
                    "calls_made": call_count,
                    "calls_required": minimum_calls,
                    "tools_called": tracker.get_tool_names(),
                },
                tripwire_triggered=True,
            )

        logger.debug(
            f"[Guardrail] Tool requirement met: {call_count} calls "
            f"({tracker.get_tool_names()})"
        )
        return GuardrailFunctionOutput(
            output_info={
                "calls_made": call_count,
                "tools_called": tracker.get_tool_names(),
            },
            tripwire_triggered=False,
        )

    return tool_required_guardrail
