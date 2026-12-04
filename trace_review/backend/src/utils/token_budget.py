"""
Advisory Size Metadata for Claude-Specific Endpoints

Reports character counts and heuristic token estimates for diagnostics.
Model capacity is governed by the shared context policy, not these estimates.
"""

import json
from datetime import datetime
from typing import Any, Dict



# Configuration
CHARS_PER_TOKEN = 4  # Heuristic: 4 characters ≈ 1 token


def estimate_tokens(text: str) -> int:
    """
    Estimate token count using character heuristic.

    Uses 4 chars ≈ 1 token, as advisory size metadata, not as a capacity decision.
    This avoids API calls to tokenizers while providing reasonable estimates.

    Args:
        text: The text to estimate tokens for

    Returns:
        Estimated token count
    """
    if not text:
        return 0
    return len(text) // CHARS_PER_TOKEN


def create_token_info_dict(data: Any) -> Dict[str, Any]:
    """Advisory response size; shared native model policy owns capacity."""
    serialized = json.dumps(data, default=str)
    return {"estimated_tokens": estimate_tokens(serialized), "serialized_chars": len(serialized)}


def create_lightweight_tool_call_summary(tool_call: Dict) -> Dict:
    """
    Create a lightweight summary of a tool call for listing.

    Removes full results, keeping only essential info for overview.

    Args:
        tool_call: Full tool call dictionary

    Returns:
        Lightweight summary dictionary
    """
    # Convert datetime to ISO string if needed
    time_value = tool_call.get("time")
    if isinstance(time_value, datetime):
        time_value = time_value.isoformat()

    def display_value(value, default: str = "N/A") -> str:
        if value is None:
            return default
        text = str(value)
        return text if text else default

    from ..analyzers.tool_calls import ToolCallAnalyzer

    outcome = ToolCallAnalyzer.classify_call_outcome(tool_call)
    summary: Dict[str, Any] = {
        "call_id": display_value(tool_call.get("call_id"), "N/A"),
        "name": display_value(tool_call.get("name"), "unknown"),
        "agent": display_value(tool_call.get("agent"), "unknown"),
        "time": display_value(time_value, "N/A"),
        "duration": display_value(tool_call.get("duration"), "N/A"),
        "status": display_value(outcome.get("status"), "N/A"),
    }
    domain_envelope = tool_call.get("domain_envelope")
    if isinstance(domain_envelope, dict) and domain_envelope.get("found"):
        summary["domain_envelope"] = domain_envelope

    # Add input summary (truncate if too long)
    input_data = tool_call.get("input", {})
    if isinstance(input_data, dict):
        # Create a summary of input parameters
        input_summary_parts = []
        for key, value in input_data.items():
            if key in ["calling", "tool_string"]:  # Skip verbose fields
                continue
            value_str = str(value)
            if len(value_str) > 50:
                value_str = value_str[:50] + "..."
            input_summary_parts.append(f"{key}={value_str}")
        summary["input_summary"] = ", ".join(input_summary_parts[:3])  # Max 3 params
    else:
        summary["input_summary"] = str(input_data)[:100] if input_data else ""

    # Add result summary if available
    tool_result = tool_call.get("tool_result")
    if isinstance(tool_result, dict):
        summary["result_summary"] = display_value(tool_result.get("summary"), "N/A")
    else:
        summary["result_summary"] = "N/A"

    if isinstance(domain_envelope, dict) and domain_envelope.get("found"):
        envelope_ids = ", ".join(domain_envelope.get("envelope_ids", [])[:3])
        counts = domain_envelope.get("summary", {})
        blocker_count = counts.get("blocker_count", 0)
        domain_bits = []
        if envelope_ids:
            domain_bits.append(f"envelopes={envelope_ids}")
        if blocker_count:
            domain_bits.append(f"blockers={blocker_count}")
        if domain_bits:
            summary["result_summary"] = f"{summary['result_summary']} | Domain envelope: {', '.join(domain_bits)}"

    return summary
