"""
Prompt Suggestion Service.

Handles submission of prompt improvement suggestions via SNS,
similar to the feedback system. Suggestions can be submitted
manually by users or triggered by AI Chat when it detects
actionable improvements during conversation.
"""

from src.lib.observability.runtime import report_runtime_exception

import json
import logging
import os
import uuid
from datetime import datetime
from enum import Enum
from typing import Optional

import boto3
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)


def _format_suggestion_email(message: dict) -> str:
    """
    Format a suggestion message as a human-readable email body.

    Args:
        message: The raw suggestion message dict

    Returns:
        Formatted string for email body
    """
    lines = []

    # Header
    lines.append("=" * 60)
    lines.append("PROMPT IMPROVEMENT SUGGESTION")
    lines.append("=" * 60)
    lines.append("")

    # Basic info section
    lines.append(f"Suggestion ID: {message.get('suggestion_id', 'N/A')}")
    lines.append(f"Submitted At:  {message.get('submitted_at', 'N/A')}")
    lines.append(f"Submitted By:  {message.get('submitted_by', 'N/A')}")
    lines.append(f"Source:        {message.get('source', 'N/A')}")
    lines.append("")

    # Target info
    lines.append("-" * 40)
    lines.append("TARGET")
    lines.append("-" * 40)
    lines.append(f"Agent:           {message.get('agent_id', 'N/A')}")
    group_id = message.get("group_id")
    if group_id:
        lines.append(f"Group:           {group_id}")
    lines.append(f"Suggestion Type: {message.get('suggestion_type', 'N/A')}")
    lines.append("")

    # Summary
    lines.append("-" * 40)
    lines.append("SUMMARY")
    lines.append("-" * 40)
    lines.append(message.get('summary', 'No summary provided'))
    lines.append("")

    # Detailed reasoning
    lines.append("-" * 40)
    lines.append("DETAILED REASONING")
    lines.append("-" * 40)
    lines.append(message.get('detailed_reasoning', 'No detailed reasoning provided'))
    lines.append("")

    # Proposed change (if provided)
    if message.get('proposed_change'):
        lines.append("-" * 40)
        lines.append("PROPOSED CHANGE")
        lines.append("-" * 40)
        lines.append(message.get('proposed_change'))
        lines.append("")

    # Trace ID for debugging (if provided)
    if message.get('trace_id'):
        lines.append("-" * 40)
        lines.append("DEBUG INFO")
        lines.append("-" * 40)
        lines.append(f"Trace ID: {message.get('trace_id')}")
        lines.append("")

    # Conversation context (if provided)
    if message.get('conversation_context'):
        lines.append("-" * 40)
        lines.append("CONVERSATION CONTEXT")
        lines.append("-" * 40)
        lines.append(message.get('conversation_context'))
        lines.append("")

    lines.append("=" * 60)

    return "\n".join(lines)


class SuggestionType(str, Enum):
    """Types of prompt suggestions."""
    IMPROVEMENT = "improvement"  # General improvement to prompt
    BUG = "bug"  # Prompt produces incorrect behavior
    CLARIFICATION = "clarification"  # Prompt is ambiguous
    GROUP_SPECIFIC = "group_specific"  # Group-specific rule addition/change
    MISSING_CASE = "missing_case"  # Prompt doesn't handle a case
    GENERAL = "general"  # General feedback based on conversation/trace (no specific agent)


class PromptSuggestion(BaseModel):
    """A prompt improvement suggestion."""
    model_config = ConfigDict(extra="forbid")

    agent_id: Optional[str] = Field(None, description="Which agent's prompt this applies to (optional for general feedback)")
    suggestion_type: SuggestionType = Field(..., description="Type of suggestion")
    summary: str = Field(..., description="Brief summary of the suggestion (1-2 sentences)")
    detailed_reasoning: str = Field(..., description="Full explanation of why this change is needed")
    proposed_change: Optional[str] = Field(None, description="Specific text change if applicable")
    group_id: Optional[str] = Field(None, description="Group ID if this is group-specific")
    trace_id: Optional[str] = Field(None, description="Related trace ID for context")
    conversation_context: Optional[str] = Field(None, description="Recent conversation excerpt")


class SuggestionSubmission(BaseModel):
    """Full submission record for a suggestion."""
    suggestion_id: str
    suggestion: PromptSuggestion
    submitted_by: str  # Curator email/ID
    submitted_at: datetime
    source: str  # "manual" or "opus_tool"


def _log_suggestion_locally(message: dict, reason: str) -> None:
    """Record a suggestion in local logs when SNS delivery is unavailable or disabled."""
    logger.info(
        'Prompt suggestion received (%s): %s',
        reason,
        json.dumps(message, indent=2),
    )


def _env_flag_enabled(name: str) -> bool:
    return os.getenv(name, "false").strip().lower() == "true"


def check_prompt_suggestion_sns_config_at_startup() -> bool:
    """Validate prompt-suggestion SNS configuration at backend startup.

    Reports a sanitized Sentry warning if feedback SNS is enabled while prompt
    suggestion SNS is silently disabled, or if prompt suggestion SNS is enabled
    without a topic ARN. Returns True when configuration is consistent.
    """
    feedback_use_sns = _env_flag_enabled("FEEDBACK_USE_SNS")
    use_sns = _env_flag_enabled("PROMPT_SUGGESTIONS_USE_SNS")
    topic_configured = bool((os.getenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN") or "").strip())

    if use_sns and not topic_configured:
        report_runtime_exception(
            RuntimeError("Prompt suggestion SNS is enabled at startup without a topic ARN"),
            component="notification_delivery",
            operation="suggestion_sns_misconfigured_at_startup",
            level="warning",
            context={
                "feedback_use_sns": feedback_use_sns,
                "prompt_suggestions_use_sns": True,
                "topic_configured": False,
            },
            include_request=False,
        )
        logger.warning(
            "Startup check: PROMPT_SUGGESTIONS_USE_SNS=true but PROMPT_SUGGESTIONS_SNS_TOPIC_ARN is not configured.",
            extra={"sentry_skip_event": True},
        )
        return False

    if feedback_use_sns and not use_sns:
        report_runtime_exception(
            RuntimeError("Prompt suggestion SNS is disabled at startup while feedback SNS is enabled"),
            component="notification_delivery",
            operation="suggestion_sns_misconfigured_at_startup",
            level="warning",
            context={
                "feedback_use_sns": True,
                "prompt_suggestions_use_sns": False,
                "topic_configured": topic_configured,
            },
            include_request=False,
        )
        logger.warning(
            "Startup check: FEEDBACK_USE_SNS=true but PROMPT_SUGGESTIONS_USE_SNS is not enabled; "
            "Agent Studio prompt suggestions will only be logged locally.",
            extra={"sentry_skip_event": True},
        )
        return False

    return True


async def submit_suggestion_sns(
    suggestion: PromptSuggestion,
    submitted_by: str,
    source: str = "manual"
) -> dict:
    """
    Submit a prompt suggestion via SNS.

    Args:
        suggestion: The suggestion details
        submitted_by: Curator email/ID
        source: How it was submitted ("manual" or "opus_tool")

    Returns:
        dict with explicit success/failure status and delivery metadata
    """
    suggestion_id = str(uuid.uuid4())
    submitted_at = datetime.utcnow()

    # Build the SNS message
    message = {
        "type": "prompt_suggestion",
        "suggestion_id": suggestion_id,
        "agent_id": suggestion.agent_id,
        "group_id": suggestion.group_id,
        "suggestion_type": suggestion.suggestion_type.value,
        "summary": suggestion.summary,
        "detailed_reasoning": suggestion.detailed_reasoning,
        "proposed_change": suggestion.proposed_change,
        "trace_id": suggestion.trace_id,
        "conversation_context": suggestion.conversation_context,
        "submitted_by": submitted_by,
        "submitted_at": submitted_at.isoformat(),
        "source": source,
    }

    # Check if SNS is configured (uses separate topic from user feedback)
    sns_topic_arn = (os.getenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN") or "").strip()
    use_sns = _env_flag_enabled("PROMPT_SUGGESTIONS_USE_SNS")

    if not use_sns:
        if _env_flag_enabled("FEEDBACK_USE_SNS"):
            report_runtime_exception(
                RuntimeError("Prompt suggestion SNS is disabled while feedback SNS is enabled"),
                component="notification_delivery",
                operation="suggestion_sns_disabled_while_feedback_sns_enabled",
                level="warning",
                context={
                    "feedback_use_sns": True,
                    "prompt_suggestions_use_sns": False,
                    "topic_configured": bool(sns_topic_arn),
                },
                include_request=False,
            )
        _log_suggestion_locally(message, "sns_disabled")
        return {
            "status": "success",
            "suggestion_id": suggestion_id,
            "sns_status": "disabled",
            "message": "Suggestion logged locally because prompt suggestion SNS is disabled.",
        }

    if not sns_topic_arn:
        report_runtime_exception(
            RuntimeError("Enabled suggestion delivery is not configured"),
            component="notification_delivery", operation="suggestion_sns_not_configured",
        )
        logger.error(
            "Prompt suggestion SNS is enabled but PROMPT_SUGGESTIONS_SNS_TOPIC_ARN is not configured.",
            extra={"sentry_skip_event": True},
        )
        _log_suggestion_locally(message, "sns_not_configured")
        return {
            "status": "failed",
            "sns_status": "not_configured",
            "message": "Suggestion submission failed because prompt suggestion delivery is not configured.",
        }

    try:
        sns_region = os.getenv("SNS_REGION", "us-east-1")
        # Use AWS_PROFILE if set (for local dev), otherwise use default credential chain
        aws_profile = os.getenv("AWS_PROFILE")
        if aws_profile:
            session = boto3.Session(profile_name=aws_profile)
            sns_client = session.client("sns", region_name=sns_region)
        else:
            sns_client = boto3.client("sns", region_name=sns_region)

        # Format subject for email (use 'General' if no agent_id)
        agent_label = suggestion.agent_id or "General"
        subject = f"[Prompt Suggestion] {suggestion.suggestion_type.value}: {agent_label}"
        if suggestion.group_id:
            subject += f" ({suggestion.group_id})"

        # Format message for human readability
        formatted_message = _format_suggestion_email(message)

        # Build message attributes (agent_id only if present)
        message_attrs = {
            "type": {
                "DataType": "String",
                "StringValue": "prompt_suggestion"
            },
            "suggestion_type": {
                "DataType": "String",
                "StringValue": suggestion.suggestion_type.value
            }
        }
        if suggestion.agent_id:
            message_attrs["agent_id"] = {
                "DataType": "String",
                "StringValue": suggestion.agent_id
            }

        # Send to SNS
        response = sns_client.publish(
            TopicArn=sns_topic_arn,
            Subject=subject[:100],  # SNS subject limit
            Message=formatted_message,
            MessageAttributes=message_attrs
        )

        logger.info('Suggestion %s sent to SNS: %s', suggestion_id, response['MessageId'])

        return {
            "status": "success",
            "suggestion_id": suggestion_id,
            "sns_status": "published",
            "sns_message_id": response["MessageId"],
            "message": "Suggestion submitted successfully. The development team will review it.",
        }

    except Exception as e:
        report_runtime_exception(
            RuntimeError("Suggestion notification delivery failed"),
            component="notification_delivery", operation="suggestion_sns_publish_failed",
            context={"error_type": type(e).__name__},
        )
        logger.error('Failed to send suggestion %s to SNS: %s', suggestion_id, e, exc_info=True,
                     extra={"sentry_skip_event": True})
        _log_suggestion_locally(message, "sns_publish_failed")
        return {
            "status": "failed",
            "sns_status": "failed",
            "message": "Suggestion submission failed because prompt suggestion delivery is temporarily unavailable. Please try again.",
        }


# Tool definition for AI Chat
SUBMIT_SUGGESTION_TOOL = {
    "name": "submit_prompt_suggestion",
    "description": """Submit a prompt improvement suggestion to the development team.

Use this tool when:
1. You've identified a concrete improvement to an agent's prompt or general feedback
2. The user agrees the suggestion should be submitted
3. You have enough detail to make an actionable recommendation

Always ask the user for confirmation before submitting unless they explicitly
told you to submit suggestions automatically.

The suggestion is recorded for the development team; the result says whether a notification was sent.""",
    "input_schema": {
        "type": "object",
        "properties": {
            "agent_id": {
                "type": "string",
                "description": "The agent ID whose prompt this suggestion applies to (e.g., 'gene_expression', 'supervisor'). Optional for general feedback based on trace/conversation."
            },
            "suggestion_type": {
                "type": "string",
                "enum": ["improvement", "bug", "clarification", "group_specific", "missing_case", "general"],
                "description": "Type of suggestion: improvement (general enhancement), bug (incorrect behavior), clarification (ambiguous), group_specific (group rule change), missing_case (unhandled scenario), general (feedback based on trace/conversation not tied to specific prompt)"
            },
            "summary": {
                "type": "string",
                "description": "Brief 1-2 sentence summary of the suggestion"
            },
            "detailed_reasoning": {
                "type": "string",
                "description": "Full explanation of why this change is needed and what problem it solves"
            },
            "proposed_change": {
                "type": "string",
                "description": "Optional: The specific text or structural change you're proposing"
            },
            "group_id": {
                "type": "string",
                "description": "Optional group identifier for group-specific prompt changes (for example 'WB')."
            }
        },
        "required": ["suggestion_type", "summary", "detailed_reasoning"]
    }
}
