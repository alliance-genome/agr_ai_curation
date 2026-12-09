"""Structured provider failure diagnostics and policy classification."""

from collections.abc import Iterator

from agents.models.openai_responses import ResponsesWebSocketError
from openai import APIError, APIStatusError
from websockets.exceptions import InvalidStatus

from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.observability.sentry import hash_sentry_identifier


PROVIDER_POLICY_CHAT_MESSAGE = (
    "The AI provider's automatic safety check flagged this request as possible "
    "biological risk and stopped this request before completion. "
    "Check any previously saved results separately; this run is incomplete. "
    "Please report the paper using the feedback button so we can follow up. "
    "Do not retry this blocked request."
)


def is_provider_content_policy_refusal(error: BaseException) -> bool:
    """Recognize the provider's code, never infer policy from message text."""
    return isinstance(error, ResponsesWebSocketError) and error.code == "bio_policy"


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = error
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def provider_error_fields(error: BaseException) -> dict[str, str | int | None]:
    """Describe the raised exception and its typed provider cause without formatting either."""
    provider_type = code = status = None
    for cause in _exception_chain(error):
        if isinstance(cause, ResponsesWebSocketError):
            provider_type, code = cause.error_type, cause.code
            frame_status = cause.payload.get("status")
            if type(frame_status) is int:
                status = frame_status
            break
        if isinstance(cause, APIError):
            # The SDK stringifies arbitrary body["code"] values, including objects.
            if isinstance(cause.body, dict):
                raw_type = cause.body.get("type")
                raw_code = cause.body.get("code")
                provider_type = raw_type if isinstance(raw_type, str) else None
                if isinstance(raw_code, str) or type(raw_code) is int:
                    code = raw_code
            if isinstance(cause, APIStatusError):
                status = cause.status_code
            if status is not None or provider_type is not None or code is not None:
                break
        if isinstance(cause, InvalidStatus):
            status = cause.response.status_code
            break
    return {
        "error_type": type(error).__name__,
        "provider_error_type": provider_type,
        "provider_error_code": code,
        "http_status": status,
    }


def provider_policy_error(error: BaseException) -> BaseException | None:
    """Find a typed policy refusal through SDK cause/context wrappers."""
    for cause in _exception_chain(error):
        if is_provider_content_policy_refusal(cause):
            return cause
    return None


def chat_policy_failure() -> dict:
    """Safe terminal outcome for the supervisor and curator event stream."""
    return {
        "status": "error",
        "failure_category": "provider_content_policy",
        "provider": "openai",
        "error_code": "bio_policy",
        "retryable": False,
        "message": PROVIDER_POLICY_CHAT_MESSAGE,
    }


def report_chat_policy_failure(
    error: BaseException, *, tool_name: str | None,
    trace_id: str | None, session_id: str | None,
) -> None:
    """Own one sanitized terminal report per provider failure, including wrappers."""
    policy_error = provider_policy_error(error)
    if policy_error is None or getattr(policy_error, "_ai_curation_sentry_captured", False):
        return
    captured = report_runtime_exception(
        sanitized_runtime_error("AI provider safety check stopped extraction (bio_policy)"),
        component="chat",
        operation="provider_policy_failure",
        tags={
            "provider": "openai",
            "failure_category": "provider_content_policy",
            "tool_name": tool_name,
            "ai_curation.trace.id_hash": hash_sentry_identifier(trace_id),
            "ai_curation.chat.session_id_hash": hash_sentry_identifier(session_id),
        },
        context={"error_code": "bio_policy", "retryable": False},
    )
    if captured:
        # Reuse the common Sentry duplicate guard for subsequent SDK wrappers/logs.
        setattr(policy_error, "_ai_curation_sentry_captured", True)
        setattr(error, "_ai_curation_sentry_captured", True)
