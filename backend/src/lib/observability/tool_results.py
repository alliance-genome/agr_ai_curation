"""Explicit shallow tool-result contracts and invocation-local capture ownership."""

from dataclasses import dataclass, field
import json
from typing import Any
from uuid import uuid4

from src.lib.lookup_status import (
    LOOKUP_CLIENT_INITIALIZATION_FAILED,
    LOOKUP_PROVIDER_MAPPING_FAILED,
    LOOKUP_STATUS_BLOCKED,
)
from src.lib.observability.runtime import report_runtime_exception
from src.lib.observability.sentry import hash_sentry_identifier

LOOKUP_DEPENDENCY_FAILURE = "lookup_dependency_failure"
PARTIAL_LOOKUP_FAILURE = "lookup_partial_source_failure"
LOOKUP_CONFIGURATION_FAILURES = frozenset({
    LOOKUP_PROVIDER_MAPPING_FAILED,
    LOOKUP_CLIENT_INITIALIZATION_FAILED,
})


@dataclass(frozen=True)
class ToolOutcome:
    success: bool = True
    operational_code: str | None = None


def result_mapping(output: Any) -> dict | None:
    if hasattr(output, "model_dump"):
        output = output.model_dump(mode="json")
    if isinstance(output, str):
        try:
            output = json.loads(output)
        except (ValueError, TypeError):
            return None
    return output if isinstance(output, dict) else None


def has_partial_lookup_failure(value: dict) -> bool:
    """A successful lookup may omit the null failure_classification in JSON."""
    return (
        value.get("lookup_status") == "success"
        and value.get("status") != "error"
        and value.get("partial_source_failure") is True
    )


def lookup_configuration_failure(value: dict) -> str | None:
    """Only explicit blocked lookup codes can identify a configuration failure."""
    code = value.get("lookup_failure_code")
    if (
        isinstance(code, str)
        and code in LOOKUP_CONFIGURATION_FAILURES
        and value.get("lookup_status") == LOOKUP_STATUS_BLOCKED
        and value.get("failure_classification") == LOOKUP_STATUS_BLOCKED
    ):
        return code
    return None


def classify_tool_result(output: Any, *, studio: bool = False) -> ToolOutcome:
    value = result_mapping(output)
    if value is None:
        return ToolOutcome()
    if (
        value.get("failure_category") == "provider_content_policy"
        and value.get("provider") == "openai"
        and value.get("error_code") == "bio_policy"
        and value.get("retryable") is False
    ):
        # The specialist SDK error formatter owns the terminal policy report.
        return ToolOutcome(False)
    if (
        value.get("failure_kind") == "operational"
        and value.get("code") == "flow_authoring_compile_failed"
    ):
        return ToolOutcome(False, "flow_authoring_compile_failed")
    if has_partial_lookup_failure(value) and value.get("partial_source_failure_handled") is not True:
        return ToolOutcome(success=True, operational_code=PARTIAL_LOOKUP_FAILURE)
    # Lookup/builder result contract: both fields are declared in the result
    # schema. A status field alone (or nested biological data) is not a contract.
    if "lookup_status" in value and "failure_classification" in value:
        if value.get("lookup_status") == "transient":
            return ToolOutcome(False, LOOKUP_DEPENDENCY_FAILURE)
        if code := lookup_configuration_failure(value):
            return ToolOutcome(False, None if value.get("lookup_failure_handled") is True else code)
        return ToolOutcome(value.get("status") != "error")
    if (
        (
            (value.get("status") == "needs_source_read"
             and value.get("error_code") in ("unissued_document_selection", "unreadable_document_selection"))
            or (value.get("status") == "invalid_arguments"
                and value.get("error_code") == "invalid_tool_arguments")
        )
        and value.get("saved") is False
    ):
        # A rejected selection or malformed call is visible as unsuccessful,
        # but is not an outage.
        return ToolOutcome(False)
    if studio:
        return ToolOutcome(
            not (value.get("success") is False or value.get("status") == "error")
        )
    return ToolOutcome()


class ReturnedToolFailure(RuntimeError):
    """Sanitized exception identity retained for linked terminal propagation."""


@dataclass
class ToolFailureState:
    """One turn/run's failure identities; never shared globally or across users."""

    failures: dict[str, tuple[ReturnedToolFailure, bool]] = field(default_factory=dict)
    invocation_ids: dict[str, str] = field(default_factory=dict)

    def capture(
        self,
        *,
        code: str,
        tool_name: str,
        invocation_id: str,
        trace_id: str | None,
        session_id: str | None
    ) -> tuple[str, bool]:
        if invocation_id in self.invocation_ids:
            identity = self.invocation_ids[invocation_id]
            return identity, self.failures[identity][1]
        identity = uuid4().hex
        exc = ReturnedToolFailure(code)
        try:
            captured = report_runtime_exception(
                exc,
                component="tool_result",
                operation=code,
                include_request=code != PARTIAL_LOOKUP_FAILURE and code not in LOOKUP_CONFIGURATION_FAILURES,
                tags={
                    "tool_name": tool_name,
                    "ai_curation.trace.id_hash": hash_sentry_identifier(trace_id),
                    "ai_curation.chat.session_id_hash": hash_sentry_identifier(
                        session_id
                    ),
                },
                context={"failure_id": identity},
            )
        except Exception:
            captured = False
        if captured:
            setattr(exc, "_ai_curation_sentry_captured", True)
        self.failures[identity] = (exc, captured)
        self.invocation_ids[invocation_id] = identity
        return identity, captured
