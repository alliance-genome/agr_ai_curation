"""Canonical terminal outcome reduction for streamed flow runs."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Literal, cast

from agr_ai_curation_runtime.group_errors import REPORTED_GROUP_REFUSAL_CODES


FLOW_OUTPUT_SEPARATOR = "\n\n"
FlowRunStatus = Literal["running", "completed", "failed", "review_pending", "review_exhausted", "interrupted"]
REVIEW_STOP_STATUSES = frozenset({"review_pending", "review_exhausted", "interrupted"})
FlowPersistenceStatus = Literal["pending", "succeeded", "failed"]

_TYPED_SUCCESS_OUTPUT_EVENTS = {"FILE_READY", "CHAT_OUTPUT_READY"}
_MACHINE_FAILURE_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,99}$")
# A formatter finalization/delivery failure reported through the payload
# contract (ALL-1275); the terminal outcome must not capture it again.
FORMATTER_OUTPUT_FAILURE_REPORTED = "formatter_output_failure_reported"
FLOW_FAILURE_REASONS_REPORTED_UPSTREAM = {
    "closing_answer_failed",
    "extraction_persistence_empty_result",
    "extraction_persistence_failed",
    "extraction_persistence_partial_result",
    "paper_run_budget_exceeded",
    "PaperRunBudgetExceededError",
    FORMATTER_OUTPUT_FAILURE_REPORTED,
    *REPORTED_GROUP_REFUSAL_CODES,
}


def flow_typed_output_transcript_values(
    event: dict[str, Any],
) -> tuple[str, str, dict[str, Any]] | None:
    """Return the durable transcript values for a typed flow output event."""

    event_type = str(event.get("type") or "").strip()
    if event_type != "FILE_READY":
        return None
    details = event.get("details")
    details = details if isinstance(details, dict) else {}
    filename_value = details.get("filename") or event.get("filename")
    filename = filename_value.strip() if isinstance(filename_value, str) else ""
    content = (
        f"Generated file: {filename}"
        if filename
        else "Generated file event missing filename metadata."
    )
    return content, "file_download", dict(event)


class FlowRunOutcomeNotDurableError(RuntimeError):
    """Signal that no terminal event may publish for the failed outcome."""


class FlowTerminalOutcomeError(RuntimeError):
    """Synthetic exception for a durable, non-exception flow failure."""

    def __init__(self, *, error_type: str, phase: str) -> None:
        self.error_type = error_type
        self.phase = phase
        super().__init__(f"{error_type} during {phase}")


@dataclass
class FlowRunOutcome:
    """Reduce runtime events to the durable, user-visible flow outcome.

    Typed success outputs are retained as candidates until the authoritative
    ``FLOW_FINISHED`` event is observed and transcript persistence succeeds.
    ``CHAT_OUTPUT_READY`` owns textual output when present; otherwise retain
    ``RUN_FINISHED`` text alongside any files. A failed terminal status always
    preserves already-generated files while discarding unfinalized chat text.
    """

    status: FlowRunStatus = "running"
    failure_reason: str | None = None
    stop_reason: str | None = None
    failure_type: str | None = None
    failure_category: str | None = None
    failure_phase: str | None = None
    failure_tool: str | None = None
    failure_provider: str | None = None
    failure_already_reported: bool = False
    final_user_visible_text: str | None = None
    output_status: str | None = None
    # Records the run's reviews set aside (ALL-1561): FLOW_FINISHED's
    # ``set_aside`` summary on a completed run, else None.
    set_aside: dict[str, Any] | None = None
    persistence_status: FlowPersistenceStatus = "pending"
    persistence_result: dict[str, Any] = field(default_factory=dict)
    _success_output_events: list[dict[str, Any]] = field(default_factory=list)
    _queued_files: dict[tuple[str, str, str], dict[str, Any]] = field(default_factory=dict)
    _run_finished_event: dict[str, Any] | None = None
    _curation_handoff_ready_event: dict[str, Any] | None = None
    _run_error_event: dict[str, Any] | None = None
    _flow_finished_event: dict[str, Any] | None = None
    _replacement_failure_events: list[dict[str, Any]] = field(default_factory=list)

    def observe(self, event: dict[str, Any]) -> None:
        """Consume one flattened endpoint event without publishing it."""

        event_type = str(event.get("type") or "")
        if event_type == "RUN_FINISHED":
            self._run_finished_event = dict(event)
            self.final_user_visible_text = self._selected_visible_text()
            return

        if event_type in _TYPED_SUCCESS_OUTPUT_EVENTS:
            candidate = dict(event)
            identity = self._success_output_identity(candidate)
            if event_type == "FILE_READY":
                self._queued_files.pop(identity, None)
            if not any(
                self._success_output_identity(existing) == identity
                for existing in self._success_output_events
            ):
                self._success_output_events.append(candidate)
            self.final_user_visible_text = self._selected_visible_text()
            return

        if event_type == "CURATION_HANDOFF_READY":
            self._curation_handoff_ready_event = dict(event)
            return

        if event_type == "RUN_ERROR":
            self.status = "failed"
            self._run_error_event = dict(event)
            self.failure_reason = str(event.get("message") or "Flow execution failed.")
            self.failure_type = (
                self._machine_failure_value(event, "error_type") or "FlowRunError"
            )
            self.failure_phase = self._machine_failure_value(event, "phase") or "runner"
            self.failure_tool = self._machine_failure_value(event, "tool_name")
            self.failure_provider = self._machine_failure_value(event, "provider")
            self.failure_category = self._machine_failure_value(event, "failure_category")
            self.failure_already_reported = self.failure_reported_upstream(event)
            self.final_user_visible_text = None
            self._success_output_events = self.retained_file_events()
            self._run_finished_event = None
            self._curation_handoff_ready_event = None
            return

        if event_type == "FLOW_ERROR":
            # Retain only stable machine metadata. The accompanying message and
            # other details may contain curator or provider content.
            incoming_failure_type = self._machine_failure_value(
                event,
                "error_type",
                "reason",
            )
            if self.failure_type is None:
                self.failure_type = incoming_failure_type
                self.failure_already_reported = (
                    incoming_failure_type
                    in FLOW_FAILURE_REASONS_REPORTED_UPSTREAM
                    or self.failure_reported_upstream(event)
                )
            self.failure_phase = (
                self.failure_phase
                or self._machine_failure_value(event, "phase")
                or "flow_execution"
            )
            self.failure_tool = (
                self.failure_tool or self._machine_failure_value(event, "tool_name")
            )
            self.failure_provider = (
                self.failure_provider or self._machine_failure_value(event, "provider")
            )
            self.failure_category = (
                self.failure_category or self._machine_failure_value(event, "failure_category")
            )
            return

        if event_type != "FLOW_FINISHED":
            return

        self._flow_finished_event = dict(event)
        self.output_status = event.get("output_status")
        terminal_status = str(event.get("status") or "failed")
        if terminal_status in REVIEW_STOP_STATUSES and self.status != "failed" and self.failure_type is None:
            self.status = cast(FlowRunStatus, terminal_status)
            self.stop_reason = str(event.get("review_reason") or "Review did not complete.")
            self.final_user_visible_text = None
            self._success_output_events = self.retained_file_events()
            self._run_finished_event = None
            self._curation_handoff_ready_event = None
            return
        if terminal_status != "completed" or self.status == "failed":
            self.status = "failed"
            self.failure_reason = str(
                event.get("failure_reason") or self.failure_reason or "Flow execution failed."
            )
            self.final_user_visible_text = None
            self._success_output_events = self.retained_file_events()
            self._run_finished_event = None
            self._curation_handoff_ready_event = None
            self._flow_finished_event["status"] = "failed"
            self._flow_finished_event["failure_reason"] = self.failure_reason
            self.failure_type = (
                self.failure_type
                or self._machine_failure_value(event, "error_type", "reason")
                or "FlowTerminalFailure"
            )
            self.failure_phase = self.failure_phase or "flow_finalization"
        else:
            self.status = "completed"
            # Inspection-only completions carry no review summary.
            self.set_aside = event.get("set_aside")
            self.failure_reason = None
            self.failure_type = None
            self.failure_category = None
            self.failure_phase = None
            self.failure_tool = None
            self.failure_provider = None
            self.failure_already_reported = False
            if self.output_status == "partial":
                self.final_user_visible_text = self._partial_notice() + (
                    "\n\n" + self._selected_visible_text() if self._selected_visible_text() else ""
                )

    def _partial_notice(self) -> str:
        return (
            "Partial result: some requested outputs could not be produced. "
            "The available outputs are shown below and saved files remain available. "
            "Review which requested outputs are missing. "
            "A saved result does not by itself establish curation readiness."
        )

    @property
    def terminal(self) -> bool:
        return self._flow_finished_event is not None or self._run_error_event is not None

    def retain_queued_file(self, details: dict[str, Any]) -> None:
        """Keep a download available if interruption preempts the executor's public yield."""
        event = {"type": "FILE_READY", "details": dict(details)}
        self._queued_files[self._success_output_identity(event)] = event

    def retained_file_events(self, *, include_queued: bool = False) -> list[dict[str, Any]]:
        """Include executor-buffered downloads only when recovering an interrupted turn."""
        files = [dict(event) for event in self._success_output_events if event["type"] == "FILE_READY"]
        if include_queued:
            files.extend(dict(event) for event in self._queued_files.values())
        return files

    def events_for_persistence(self) -> list[dict[str, Any]]:
        """Return the canonical terminal order to store for durable replay."""

        if self.status == "failed" and self._replacement_failure_events:
            return [dict(event) for event in [*self._success_output_events, *self._replacement_failure_events]]

        events: list[dict[str, Any]] = []
        if self.status == "completed":
            events.extend(dict(event) for event in self._success_output_events)
            if (
                not self._has_chat_output
                and self._run_finished_event is not None
                and self.visible_event_text(self._run_finished_event) is not None
            ):
                events.append(dict(self._run_finished_event))
        elif self.status == "failed" or self.status in REVIEW_STOP_STATUSES:
            events.extend(dict(event) for event in self._success_output_events)
            if self._run_error_event is not None:
                events.append(dict(self._run_error_event))
        if (
            self.status == "completed"
            and self._curation_handoff_ready_event is not None
        ):
            events.append(dict(self._curation_handoff_ready_event))
        if self.status == "completed" and self.output_status == "partial":
            # Outputs are held until this durable terminal outcome is committed,
            # so live delivery and replay receive the exact same partial notice.
            text_event = next((item for item in events if item.get("type") in {"CHAT_OUTPUT_READY", "RUN_FINISHED"}), None)
            if text_event is None:
                partial_event = (
                    dict(self._run_finished_event)
                    if not self._has_chat_output and self._run_finished_event is not None
                    else {"type": "RUN_FINISHED"}
                )
                partial_event["response"] = self._partial_notice()
                events.append(partial_event)
            elif text_event["type"] == "CHAT_OUTPUT_READY":
                details = dict(text_event.get("details") or {})
                existing = self.visible_event_text(text_event)
                details["output"] = self._partial_notice() + ("\n\n" + existing if existing else "")
                text_event["details"] = details
            else:
                existing = self.visible_event_text(text_event)
                text_event["response"] = self._partial_notice() + ("\n\n" + existing if existing else "")
        if self._flow_finished_event is not None:
            events.append(dict(self._flow_finished_event))
        return events

    def mark_persisted(self, **result: Any) -> None:
        self.persistence_status = "succeeded"
        self.persistence_result = dict(result)

    def replace_with_failure(
        self,
        reason: str,
        *,
        terminal_events: list[dict[str, Any]],
        failure_type: str,
        phase: str,
        provider: str | None = None,
    ) -> None:
        """Replace candidate outputs with a failure awaiting transcript persistence."""

        self.persistence_status = "pending"
        self.persistence_result = {}
        self.status = "failed"
        self.failure_reason = reason
        self.failure_type = failure_type
        self.failure_phase = phase
        self.failure_provider = provider
        self.failure_tool = None
        self.failure_already_reported = True
        self.final_user_visible_text = None
        self._success_output_events = self.retained_file_events()
        self._run_finished_event = None
        self._curation_handoff_ready_event = None
        self._run_error_event = None
        self._flow_finished_event = None
        self._replacement_failure_events = [dict(event) for event in terminal_events]

    def publishable_terminal_events(self) -> list[dict[str, Any]]:
        """Release terminal events only after their durable transcript commit."""

        if self.persistence_status != "succeeded":
            return []
        return self.events_for_persistence()

    def terminal_failure_exception(self) -> FlowTerminalOutcomeError:
        """Return stable, payload-free exception context for canonical capture."""

        return FlowTerminalOutcomeError(
            error_type=self.failure_type or "FlowTerminalFailure",
            phase=self.failure_phase or "flow_finalization",
        )

    @property
    def _has_chat_output(self) -> bool:
        return any(event.get("type") == "CHAT_OUTPUT_READY" for event in self._success_output_events)

    def _selected_visible_text(self) -> str | None:
        if self._has_chat_output:
            return self._combined_visible_text(self._success_output_events)
        return self.visible_event_text(self._run_finished_event or {})

    @staticmethod
    def _failure_value(event: dict[str, Any], *keys: str) -> str | None:
        sources = [event]
        for container_key in ("data", "details"):
            value = event.get(container_key)
            if isinstance(value, dict):
                sources.append(value)
        for key in keys:
            for source in sources:
                value = source.get(key)
                normalized = str(value or "").strip()
                if normalized:
                    return normalized
        return None

    @classmethod
    def failure_reported_upstream(cls, event: dict[str, Any]) -> bool:
        code = cls._machine_failure_value(event, "reason", "error_type")
        return code in FLOW_FAILURE_REASONS_REPORTED_UPSTREAM

    @classmethod
    def _machine_failure_value(cls, event: dict[str, Any], *keys: str) -> str | None:
        value = cls._failure_value(event, *keys)
        if value and _MACHINE_FAILURE_VALUE_RE.fullmatch(value):
            return value
        return None

    @staticmethod
    def visible_event_text(event: dict[str, Any]) -> str | None:
        event_type = str(event.get("type") or "")
        if event_type == "RUN_FINISHED":
            value = event.get("response")
        elif event_type == "CHAT_OUTPUT_READY":
            details = event.get("details")
            value = details.get("output") if isinstance(details, dict) else event.get("output")
        else:
            value = None
        normalized = str(value or "").strip()
        return normalized or None

    @classmethod
    def _combined_visible_text(cls, events: list[dict[str, Any]]) -> str | None:
        visible = [
            text
            for event in events
            if (text := cls.visible_event_text(event)) is not None
        ]
        return FLOW_OUTPUT_SEPARATOR.join(visible) or None

    @staticmethod
    def _success_output_identity(event: dict[str, Any]) -> tuple[str, str, str]:
        event_type = str(event.get("type") or "")
        details = event.get("details")
        details = details if isinstance(details, dict) else {}
        formatter_node_id = str(details.get("formatter_node_id") or "")
        if event_type == "FILE_READY":
            output_identity = str(
                details.get("file_id")
                or f"{details.get('format') or details.get('file_type') or ''}:"
                f"{details.get('filename') or ''}"
            )
        else:
            output_identity = str(details.get("output") or event.get("output") or "")
        return event_type, formatter_node_id, output_identity
