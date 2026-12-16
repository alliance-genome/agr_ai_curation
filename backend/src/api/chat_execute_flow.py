# ruff: noqa: F403,F405
"""Execute-flow chat streaming endpoint."""

from src.lib.openai_agents.curator_errors import classify_failure, failure_for_event
from uuid import UUID
from typing import Annotated
from contextlib import aclosing

from .chat_common import *
from fastapi import Header
from .chat_common import (
    _EXECUTE_FLOW_RUNTIME_FLOW_RUN_ID_KEY,
    _EXECUTE_FLOW_RUNTIME_STATE_KEY,
    _EXECUTE_FLOW_RUNTIME_TRACE_ID_KEY,
    _FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS,
    _FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY,
    _FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY,
    _claim_active_stream_lifecycle,
    _generate_title_from_turn,
    _get_chat_history_repository,
    _history_curation_handoff,
    _require_user_sub,
    _resolve_session_create_active_document,
    _rollback_and_raise,
    _stream_error_details,
    _stream_event_payload,
    _stream_event_sse,
)
from src.lib.executable_runs import (
    ExecutableRunAccessError,
    ExecutableRunConflictError,
    executable_run_manager,
)
from src.lib.openai_agents.config import get_chat_sse_keepalive_interval_seconds
from src.lib.openai_agents.provider_errors import is_provider_content_policy_refusal
from src.lib.http_errors import raise_sanitized_http_exception
from src.lib.observability.runtime import report_runtime_exception
from src.lib.observability.sentry import (
    hash_sentry_identifier,
    set_sentry_transaction_identifiers,
)
from src.lib.flows.outcome import (
    FlowRunOutcome,
    FlowRunOutcomeNotDurableError,
    flow_typed_output_transcript_values,
)
from src.lib.agent_studio.agent_service import inaccessible_flow_agent_keys
from src.lib.flows.access import get_visible_flow
from src.services.document_access import exclude_benchmark_document, require_owned_document
from src.lib.flows.execution_revisions import flow_execution_revision_findings
from src.lib.flows.unavailable_steps import stored_flow_step_reason_codes


def _extract_execute_flow_runtime_identifiers(
    payload_json: Dict[str, Any] | List[Any] | None,
) -> tuple[str | None, str | None]:
    """Read persisted execute-flow runtime identifiers from a durable user row."""

    if not isinstance(payload_json, dict):
        return None, None

    runtime_state = payload_json.get(_EXECUTE_FLOW_RUNTIME_STATE_KEY)
    if not isinstance(runtime_state, dict):
        return None, None

    flow_run_id = str(
        runtime_state.get(_EXECUTE_FLOW_RUNTIME_FLOW_RUN_ID_KEY) or ""
    ).strip() or None
    trace_id = str(
        runtime_state.get(_EXECUTE_FLOW_RUNTIME_TRACE_ID_KEY) or ""
    ).strip() or None
    return flow_run_id, trace_id



def _flow_execution_error_message(exc: Exception) -> tuple[str, str | None]:
    """Describe typed failures with the same safe message as standard chat."""
    failure = classify_failure(exc)
    return failure.message, failure.provider


def _flow_failure_tags(
    *,
    flow_id: Any,
    failure_type: str | None,
    phase: str,
    provider: str | None = None,
    tool_name: str | None = None,
    exc: BaseException | None = None,
) -> Dict[str, Any]:
    """Build the stable, non-payload tags shared by flow failure owners."""

    from src.lib.openai_agents.streaming_tools import SpecialistOutputError

    current = exc
    seen: set[int] = set()
    failure_category = None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, SpecialistOutputError):
            tool_name = current.tool_name or tool_name
            failure_category = "specialist_output_invalid"
            break
        if is_provider_content_policy_refusal(current):
            failure_category = "provider_content_policy"
            break
        current = current.__cause__ or current.__context__
    return {
        "ai_curation.flow.id_hash": hash_sentry_identifier(flow_id),
        "flow_failure_type": failure_type,
        "phase": phase,
        "provider": provider,
        "tool_name": tool_name,
        **({"failure_category": failure_category} if failure_category else {}),
    }


_EXECUTE_FLOW_RUNTIME_PINNED_FILE_IDS_KEY = "pinned_file_ids"
_EXECUTE_FLOW_RUNTIME_PENDING_SUPPLEMENTS_KEY = "pending_supplements"
_EXECUTE_FLOW_RUNTIME_DOCUMENT_ID_KEY = "document_id"


def _extract_execute_flow_runtime_scope_snapshot(
    payload_json: Dict[str, Any] | List[Any] | None,
    *,
    flow_document_id: UUID | None,
) -> tuple[Any | None, tuple[Any, ...] | None, bool, bool]:
    """Restore durable pinned reading scope and pending-supplement snapshot on retry.

    Returns ``(restored_scope, restored_pending, document_mismatch, has_document_binding)``.
    """
    if not isinstance(payload_json, dict):
        return None, None, False, False
    runtime_state = payload_json.get(_EXECUTE_FLOW_RUNTIME_STATE_KEY)
    if not isinstance(runtime_state, dict):
        return None, None, False, False

    has_document_binding = _EXECUTE_FLOW_RUNTIME_DOCUMENT_ID_KEY in runtime_state
    if has_document_binding:
        raw_saved_doc = runtime_state.get(_EXECUTE_FLOW_RUNTIME_DOCUMENT_ID_KEY)
        saved_doc_id = str(raw_saved_doc).strip() or None if raw_saved_doc is not None else None
        current_doc_id = str(flow_document_id) if flow_document_id is not None else None
        if saved_doc_id != current_doc_id:
            return None, None, True, True
    if flow_document_id is None:
        return None, None, False, has_document_binding

    restored_scope = None
    raw_pinned = runtime_state.get(_EXECUTE_FLOW_RUNTIME_PINNED_FILE_IDS_KEY)
    if isinstance(raw_pinned, list):
        from src.lib.document_files.readable import SelectedFilesScope

        restored_scope = SelectedFilesScope(
            str(flow_document_id),
            frozenset(str(file_id) for file_id in raw_pinned if isinstance(file_id, str) and file_id.strip()),
        )

    restored_pending: tuple[Any, ...] | None = None
    if _EXECUTE_FLOW_RUNTIME_PENDING_SUPPLEMENTS_KEY in runtime_state:
        from src.lib.document_files.pending_supplements import (
            PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
            extract_pending_supplements_from_metadata,
        )

        raw_pending = runtime_state.get(_EXECUTE_FLOW_RUNTIME_PENDING_SUPPLEMENTS_KEY)
        if isinstance(raw_pending, list):
            restored_pending = tuple(
                extract_pending_supplements_from_metadata(
                    {PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY: raw_pending}
                )
            )
    return restored_scope, restored_pending, False, has_document_binding


def _replay_document_matches(
    messages: Sequence[ChatMessageRecord],
    *,
    flow_document_id: UUID | None,
) -> bool:
    """Verify any stored flow-summary document binding in ``messages`` matches ``flow_document_id``."""
    expected_doc_id = str(flow_document_id) if flow_document_id is not None else None
    for message in messages:
        payload = message.payload_json
        if not isinstance(payload, dict):
            continue
        if "document_id" in payload and (
            message.message_type == "flow_summary" or "flow_id" in payload
        ):
            raw_doc = payload.get("document_id")
            stored_doc_id = str(raw_doc).strip() or None if raw_doc is not None else None
            if stored_doc_id != expected_doc_id:
                return False
    return True


def _build_execute_flow_runtime_payload(
    payload_json: Dict[str, Any] | List[Any] | None,
    *,
    flow_run_id: str,
    trace_id: Optional[str],
    document_id: UUID | str | None = None,
    include_document_id: bool = False,
    pinned_file_ids: Sequence[str] | None = None,
    pending_supplements: Sequence[Any] | None = None,
) -> Dict[str, Any]:
    """Merge execute-flow runtime identifiers into a durable user-turn payload."""

    next_payload = dict(payload_json) if isinstance(payload_json, dict) else {}
    existing_runtime = (
        dict(next_payload.get(_EXECUTE_FLOW_RUNTIME_STATE_KEY))
        if isinstance(next_payload.get(_EXECUTE_FLOW_RUNTIME_STATE_KEY), dict)
        else {}
    )
    runtime_state: Dict[str, Any] = {
        **existing_runtime,
        _EXECUTE_FLOW_RUNTIME_FLOW_RUN_ID_KEY: flow_run_id,
    }
    normalized_trace_id = str(trace_id or "").strip() or None
    if normalized_trace_id is not None:
        runtime_state[_EXECUTE_FLOW_RUNTIME_TRACE_ID_KEY] = normalized_trace_id
    if include_document_id or document_id is not None:
        runtime_state[_EXECUTE_FLOW_RUNTIME_DOCUMENT_ID_KEY] = (
            str(document_id) if document_id is not None else None
        )
    if pinned_file_ids is not None:
        runtime_state[_EXECUTE_FLOW_RUNTIME_PINNED_FILE_IDS_KEY] = sorted(str(fid) for fid in pinned_file_ids)
    if pending_supplements is not None:
        from src.lib.document_files.pending_supplements import serialize_pending_supplements

        runtime_state[_EXECUTE_FLOW_RUNTIME_PENDING_SUPPLEMENTS_KEY] = serialize_pending_supplements(
            pending_supplements
        )
    next_payload[_EXECUTE_FLOW_RUNTIME_STATE_KEY] = runtime_state
    return next_payload


def _truncate_text(value: Any, max_chars: int) -> str:
    """Convert to string and truncate with deterministic suffix when needed."""
    text = str(value or "")
    if len(text) <= max_chars:
        return text
    overflow = len(text) - max_chars
    return f"{text[:max_chars]}... [truncated {overflow} chars]"


def _dedupe_preserve_order(values: List[str]) -> List[str]:
    """Return unique strings while preserving insertion order."""
    seen = set()
    ordered: List[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _file_output_identity(file_output: Dict[str, Any]) -> tuple[str, str] | None:
    """Return a stable identity for one surfaced file output, when available."""

    file_id = str(file_output.get("file_id") or "").strip()
    if file_id:
        return ("file_id", file_id)
    filename = str(file_output.get("filename") or "").strip()
    file_format = str(file_output.get("format") or file_output.get("file_type") or "").strip()
    if filename and file_format:
        return ("filename_format", f"{file_format}:{filename}")
    return None


def _append_deduped_file_output(
    file_outputs: List[Dict[str, Any]],
    file_output: Dict[str, Any],
) -> bool:
    """Append or replace a file output by identity, keeping the latest details.

    Returns True when the file output is new and should be surfaced, False when
    it replaced a previously surfaced identity.
    """

    identity = _file_output_identity(file_output)
    if identity is None:
        file_outputs.append(file_output)
        return True
    for index, existing in enumerate(file_outputs):
        if _file_output_identity(existing) == identity:
            file_outputs[index] = file_output
            return False
    file_outputs.append(file_output)
    return True


def _flow_ref_lines(
    label: str,
    values: List[Any],
    *,
    max_items: int = 12,
) -> List[str]:
    """Render compact reference lines without embedding raw specialist payloads."""

    if not values:
        return [f"- {label}: none recorded"]

    lines = [f"- {label}:"]
    for value in values[:max_items]:
        if isinstance(value, dict):
            ref_id = (
                value.get("result_ref")
                or _canonical_extraction_result_ref(value.get("extraction_result_id"))
                or value.get("review_session_id")
                or value.get("file_id")
                or value.get("id")
                or "unknown"
            )
            details = []
            for key in ("adapter_key", "agent_key", "candidate_count", "filename", "format"):
                if value.get(key) not in (None, ""):
                    details.append(f"{key}={value.get(key)}")
            suffix = f" ({', '.join(details)})" if details else ""
            lines.append(f"  - {_truncate_text(ref_id, 160)}{suffix}")
        else:
            lines.append(f"  - {_truncate_text(value, 160)}")
    if len(values) > max_items:
        lines.append(f"  - ... {len(values) - max_items} more")
    return lines


def _canonical_extraction_result_ref(value: Any) -> str | None:
    """Return canonical extraction-result:<uuid> refs for UUID-shaped IDs only."""

    text = str(value or "").strip()
    if not text:
        return None
    raw_id = text.removeprefix("extraction-result:")
    try:
        result_id = UUID(raw_id)
    except (TypeError, ValueError):
        return None
    return f"extraction-result:{result_id}"


def _build_flow_memory_assistant_message(
    *,
    flow_name: str,
    flow_id: str,
    flow_run_id: Optional[str],
    session_id: str,
    document_id: Optional[str],
    status: str,
    trace_id: Optional[str],
    final_user_output: Optional[str],
    agents_used: List[str],
    extraction_result_refs: List[Dict[str, Any]],
    review_session_ids: List[str],
    adapter_keys: List[str],
    domain_warning_count: int,
    file_outputs: List[Dict[str, Any]],
    failure_reason: Optional[str],
) -> str:
    """Build a ref-only flow execution context message for follow-up chat grounding."""
    agents = _dedupe_preserve_order([str(agent) for agent in agents_used if agent])
    visible_output = _truncate_text(final_user_output or "", _FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS)

    agents_line = ", ".join(agents) if agents else "Unknown"
    adapters_line = ", ".join(_dedupe_preserve_order([str(key) for key in adapter_keys if key])) or "none recorded"
    if visible_output:
        final_output_block = visible_output
    elif status == "failed":
        final_output_block = (
            "Flow failed before producing a final output. "
            f"Reason: {_format_flow_failure_reason(failure_reason)}"
        )
    elif (review_stop_message := _build_review_stop_summary_message(status, failure_reason)) is not None:
        final_output_block = review_stop_message
    else:
        final_output_block = "No final user-visible output was emitted."

    file_refs = [
        {
            "file_id": file_output.get("file_id"),
            "filename": file_output.get("filename"),
            "format": file_output.get("format"),
        }
        for file_output in file_outputs
        if isinstance(file_output, dict)
    ]

    lines = [
        "Flow execution summary for follow-up questions:",
        f"- Flow: {flow_name} ({flow_id})",
        f"- Flow run ID: {flow_run_id or 'n/a'}",
        f"- Status: {status}",
        f"- Session: {session_id}",
        f"- Trace ID: {trace_id or 'n/a'}",
        f"- Document ID: {document_id or 'n/a'}",
        f"- Agents involved: {agents_line}",
        f"- Adapter keys: {adapters_line}",
        f"- Domain warning count: {domain_warning_count}",
        *_flow_ref_lines("Extraction result refs", extraction_result_refs),
        *_flow_ref_lines("Review session refs", review_session_ids),
        *_flow_ref_lines("File refs", file_refs),
        "- Detail lookup:",
        "  - Use inspect_results with target=\"flow_run\" and flow_run_id for persisted extraction-result details, or inspect_results with a listed extraction-result:<uuid> ref for one result.",
        "  - Review workspace lookup, file download/preview, and curation prep are separate explicit actions and are not handled by inspect_results.",
        "  - Use inspect_chat_traces with the trace_id for debugging behavior and tool execution.",
        "- Final user-visible output:",
        final_output_block,
    ]
    return (
        "\n".join(lines)
    )


def _format_flow_failure_reason(failure_reason: Optional[str]) -> str:
    """Render a failed flow reason without masking missing or blank values."""

    normalized = failure_reason.strip() if isinstance(failure_reason, str) else None
    if normalized:
        return normalized
    return repr(failure_reason)


def _build_review_stop_summary_message(
    status: str,
    failure_reason: Optional[str],
) -> Optional[str]:
    """Build a curator-facing summary when a flow pauses or stops during validation review."""

    base_messages = {
        "review_pending": (
            "Flow paused while validation review is pending. "
            "Saved extraction and review history are retained; downstream steps have not run."
        ),
        "review_exhausted": (
            "Flow stopped after reaching validation review limits. "
            "Saved extraction and review history are retained; downstream steps have not run."
        ),
        "interrupted": (
            "Flow was interrupted before validation review completed. "
            "Any previously saved extraction and review history remains available; downstream steps have not run."
        ),
    }
    base_message = base_messages.get(status)
    if base_message is None:
        return None
    if isinstance(failure_reason, str) and failure_reason.strip():
        return f"{base_message} Reason: {_format_flow_failure_reason(failure_reason)}"
    return base_message


def _parse_event_created_at(value: Any) -> datetime | None:
    """Return a datetime when an optional SSE timestamp string parses cleanly."""

    if not isinstance(value, str):
        return None

    normalized = value.strip()
    if not normalized:
        return None

    try:
        return datetime.fromisoformat(normalized.replace("Z", "+00:00"))
    except ValueError:
        return None


def _build_execute_flow_summary_content(
    *,
    status: str,
    final_user_output: Optional[str],
    failure_reason: Optional[str],
    curation_handoff_session_count: int = 0,
) -> str:
    """Build the user-visible durable transcript content for one completed flow turn."""

    visible_output = str(final_user_output or "").strip()
    if visible_output:
        return visible_output
    if status == "failed":
        return (
            "Flow failed before producing a final output. "
            f"Reason: {_format_flow_failure_reason(failure_reason)}"
        )
    if (review_stop_message := _build_review_stop_summary_message(status, failure_reason)) is not None:
        return review_stop_message
    if curation_handoff_session_count == 1:
        return "Prepared 1 curation review session."
    if curation_handoff_session_count > 1:
        return f"Prepared {curation_handoff_session_count} curation review sessions."
    return "No final user-visible output was emitted."


def _execute_flow_visible_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """Project a durable supervisor completion into the chat's text contract."""
    if event.get("type") != "RUN_FINISHED":
        return event
    return {
        **event,
        "type": "TEXT_MESSAGE_CONTENT",
        "content": str(event.get("response") or "").strip(),
        "observer_reconcile": True,
    }


def _build_execute_flow_transcript_row_from_event(
    event_payload: Dict[str, Any],
) -> "ExecuteFlowTranscriptRow | None":
    """Convert one replayable SSE payload into a durable execute-flow transcript row."""

    event_type = str(event_payload.get("type") or "").strip()
    details = event_payload.get("details", {}) or {}
    trace_id = str(event_payload.get("trace_id") or "").strip() or None
    created_at = _parse_event_created_at(event_payload.get("timestamp"))

    if event_type == "DOMAIN_WARNING":
        warning_message = details.get("message") or event_payload.get("message")
        content = warning_message.strip() if isinstance(warning_message, str) else ""
        if not content:
            content = "Flow warning event missing message payload."
        return ExecuteFlowTranscriptRow(
            content=content,
            message_type="text",
            payload_json=dict(event_payload),
            trace_id=trace_id,
            created_at=created_at,
        )

    if event_type == "FLOW_STEP_EVIDENCE":
        step = event_payload.get("step")
        evidence_count = event_payload.get("evidence_count")
        if isinstance(step, int) and isinstance(evidence_count, int):
            quote_label = "quote" if evidence_count == 1 else "quotes"
            content = f"Flow step {step} captured {evidence_count} evidence {quote_label}."
        else:
            content = "Flow step evidence event missing integer step/evidence_count metadata."
        return ExecuteFlowTranscriptRow(
            content=content,
            message_type="flow_step_evidence",
            payload_json=dict(event_payload),
            trace_id=trace_id,
            created_at=created_at,
        )

    if event_type == "FILE_READY":
        transcript_values = flow_typed_output_transcript_values(event_payload)
        if transcript_values is None:
            return None
        content, message_type, payload_json = transcript_values
        return ExecuteFlowTranscriptRow(
            content=content,
            message_type=message_type,
            payload_json=payload_json,
            trace_id=trace_id,
            created_at=created_at,
        )

    if event_type == "FLOW_ERROR":
        failure_message = details.get("message") or details.get("error")
        content = str(failure_message or "Flow failure diagnostic missing message metadata.")
        return ExecuteFlowTranscriptRow(
            content=content,
            message_type="flow_diagnostic",
            payload_json=dict(event_payload),
            trace_id=trace_id,
            created_at=created_at,
        )

    return None


def _build_execute_flow_summary_row(
    *,
    flow_id: str,
    flow_name: str,
    flow_run_id: Optional[str],
    session_id: str,
    document_id: Optional[str],
    status: str,
    trace_id: Optional[str],
    final_user_output: Optional[str],
    failure_reason: Optional[str],
    assistant_message: str,
    run_started_event: Optional[Dict[str, Any]],
    terminal_events: List[Dict[str, Any]],
) -> "ExecuteFlowTranscriptRow":
    """Build the final durable flow summary row used for replay and follow-up grounding."""

    payload_json: Dict[str, Any] = {
        "flow_id": flow_id,
        "flow_name": flow_name,
        "flow_run_id": flow_run_id,
        "session_id": session_id,
        "document_id": document_id,
        "status": status,
        "trace_id": trace_id,
        "failure_reason": failure_reason,
        "output_status": next((event.get("output_status") for event in reversed(terminal_events) if event.get("type") == "FLOW_FINISHED"), None),
        "final_user_output": str(final_user_output or "").strip() or None,
        # Safe per-step codes from the terminal event. New records always carry
        # a list; records written before ALL-1244 lack the key.
        "unavailable_step_reason_codes": next(
            (
                stored_flow_step_reason_codes(event.get("unavailable_step_reason_codes")) or []
                for event in reversed(terminal_events)
                if isinstance(event, dict) and event.get("type") == "FLOW_FINISHED"
            ),
            [],
        ),
        FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY: assistant_message,
        **_flow_transcript_payload([
            dict(event)
            for event in terminal_events
            if isinstance(event, dict) and isinstance(event.get("type"), str)
        ]),
    }
    if isinstance(run_started_event, dict) and isinstance(run_started_event.get("type"), str):
        payload_json[_FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY] = dict(run_started_event)

    created_at = None
    for candidate in [*terminal_events[::-1], run_started_event]:
        if not isinstance(candidate, dict):
            continue
        created_at = _parse_event_created_at(candidate.get("timestamp"))
        if created_at is not None:
            break

    curation_handoff = _history_curation_handoff(terminal_events)
    curation_handoff_session_count = (
        len(curation_handoff["review_session_ids"])
        if curation_handoff is not None
        else 0
    )

    return ExecuteFlowTranscriptRow(
        content=_build_execute_flow_summary_content(
            status=status,
            final_user_output=final_user_output,
            failure_reason=failure_reason,
            curation_handoff_session_count=curation_handoff_session_count,
        ),
        message_type=FLOW_SUMMARY_MESSAGE_TYPE,
        payload_json=payload_json,
        trace_id=trace_id,
        created_at=created_at,
    )


def _build_execute_flow_turn_replay(
    messages: List[ChatMessageRecord],
) -> tuple[List[Dict[str, Any]], str] | None:
    """Return replayable SSE payloads plus assistant flow memory for a completed durable turn."""

    summary_message: ChatMessageRecord | None = None
    assistant_message: str | None = None
    for message in reversed(messages):
        assistant_candidate = extract_flow_assistant_message(message)
        if assistant_candidate is None:
            continue
        summary_message = message
        assistant_message = assistant_candidate
        break

    if summary_message is None or assistant_message is None:
        return None

    replay_events: List[Dict[str, Any]] = []
    summary_payload = summary_message.payload_json if isinstance(summary_message.payload_json, dict) else {}
    run_started_event = summary_payload.get(_FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY)
    if isinstance(run_started_event, dict) and isinstance(run_started_event.get("type"), str):
        replay_events.append(dict(run_started_event))

    raw_terminal_events = summary_payload.get(
        _FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY
    ) or []
    terminal_events = (
        [
            dict(event)
            for event in raw_terminal_events
            if isinstance(event, dict) and isinstance(event.get("type"), str)
        ]
        if isinstance(raw_terminal_events, list)
        else []
    )

    for message in messages:
        if message.message_id == summary_message.message_id:
            continue
        if not isinstance(message.payload_json, dict):
            continue
        event_type = message.payload_json.get("type")
        if not isinstance(event_type, str) or not event_type.strip():
            continue
        # FILE_READY events also have first-class ``file_download`` history
        # rows. The summary retains the same payloads so terminal output order
        # can be replayed exactly; do not publish those durable copies twice.
        if any(message.payload_json == event for event in terminal_events):
            continue
        replay_events.append(dict(message.payload_json))

    replay_events.extend(terminal_events)

    return replay_events, assistant_message



def _prepare_execute_flow_turn(
    *,
    repository: ChatHistoryRepository,
    db: Session,
    flow: CurationFlow,
    session_id: str,
    user_id: str,
    user_message: str,
    requested_turn_id: Optional[str],
    active_document_id: UUID | None,
    flow_document_id: UUID | None = None,
) -> PreparedExecuteFlowTurn:
    """Persist the durable execute-flow user turn and detect completed replays."""

    turn_id = requested_turn_id or uuid.uuid4().hex
    flow_run_id = str(uuid.uuid4())
    effective_user_message = user_message

    session_record = repository.get_or_create_session(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        active_document_id=active_document_id,
    )
    if requested_turn_id:
        existing_user_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="user",
        )
        if existing_user_turn is not None:
            restored_scope, restored_pending, doc_mismatch, has_doc_binding = (
                _extract_execute_flow_runtime_scope_snapshot(
                    existing_user_turn.payload_json,
                    flow_document_id=flow_document_id,
                )
            )
            if doc_mismatch:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Retried flow turn document does not match the original request.",
                )
            turn_messages = repository.list_messages_for_turn(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                turn_id=turn_id,
            )
            replay = _build_execute_flow_turn_replay(turn_messages)
            if replay is not None:
                if not _replay_document_matches(turn_messages, flow_document_id=flow_document_id):
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="Retried flow turn document does not match the original request.",
                    )
                stored_flow_run_id, stored_trace_id = _extract_execute_flow_runtime_identifiers(
                    existing_user_turn.payload_json,
                )
                replay_events, replay_assistant_message = replay
                logger.info(
                    "Returning durable replay for execute-flow turn %s",
                    turn_id,
                    extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
                )
                return PreparedExecuteFlowTurn(
                    turn_id=turn_id,
                    flow_run_id=stored_flow_run_id or flow_run_id,
                    effective_user_message=existing_user_turn.content,
                    replay_events=replay_events,
                    replay_assistant_message=replay_assistant_message,
                    resume_trace_id=stored_trace_id,
                )
            if not has_doc_binding:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Retried flow turn document could not be verified.",
                )
            if restored_scope is not None or restored_pending is not None:
                stored_flow_run_id, stored_trace_id = _extract_execute_flow_runtime_identifiers(
                    existing_user_turn.payload_json,
                )
                if stored_flow_run_id is None:
                    stored_flow_run_id = flow_run_id
                    repository.update_message_by_turn_id(
                        session_id=session_id,
                        user_auth_sub=user_id,
                        turn_id=turn_id,
                        role="user",
                        payload_json=_build_execute_flow_runtime_payload(
                            existing_user_turn.payload_json,
                            flow_run_id=stored_flow_run_id,
                            trace_id=stored_trace_id,
                        ),
                        trace_id=stored_trace_id,
                    )
                    db.commit()
                from src.lib.document_files.readable import ReadingScope

                return PreparedExecuteFlowTurn(
                    turn_id=turn_id,
                    flow_run_id=stored_flow_run_id,
                    effective_user_message=existing_user_turn.content,
                    replay_events=[],
                    resume_trace_id=stored_trace_id,
                    reading_scope=(
                        restored_scope if restored_scope is not None else ReadingScope.ALL_READY_FILES
                    ),
                    pending_supplements=restored_pending,
                )

    resolved_reading = resolve_session_reading(
        db,
        session=session_record,
        document_id=flow_document_id,
        user_auth_sub=user_id,
    )
    if resolved_reading.is_empty_selection:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=EMPTY_READING_SELECTION_ERROR_DETAIL,
        )
    scope_pending_supplements = None
    effective_reading_scope = resolved_reading.scope
    pinned_file_ids_for_turn: list[str] | None = None
    if flow_document_id is not None:
        from src.lib.document_files.pending_supplements import (
            filter_ready_pending_supplements,
            pending_supplements_for_document,
        )
        from src.lib.document_files.readable import ReadingScope, SelectedFilesScope
        from src.models.sql.pdf_document import (
            DOCUMENT_KIND_LIBRARY,
            FILE_STATUS_READY,
            PDFDocument,
            PDFDocumentFile,
        )
        from src.models.sql.user import User

        # Read pending BEFORE ready and reconcile against the subsequent ready set so
        # a supplement completing between the two queries is included (not warned) and
        # never silently omitted from both sets.
        raw_pending = pending_supplements_for_document(db, flow_document_id)
        ready_file_rows = list(
            db.execute(
                select(PDFDocumentFile)
                .join(PDFDocument, PDFDocumentFile.document_id == PDFDocument.id)
                .join(User, PDFDocument.user_id == User.id)
                .where(
                    PDFDocumentFile.document_id == flow_document_id,
                    PDFDocumentFile.status == FILE_STATUS_READY,
                    PDFDocument.document_kind == DOCUMENT_KIND_LIBRARY,
                    User.auth_sub == user_id,
                )
                .order_by(PDFDocumentFile.tab_order.asc(), PDFDocumentFile.id.asc())
            )
            .scalars()
            .all()
        )
        scope_pending_supplements = tuple(
            filter_ready_pending_supplements(flow_document_id, raw_pending, ready_file_rows)
        )
        if (
            scope_pending_supplements
            and effective_reading_scope is ReadingScope.ALL_READY_FILES
        ):
            ready_file_ids = frozenset(str(row.id) for row in ready_file_rows)
            effective_reading_scope = SelectedFilesScope(
                str(flow_document_id),
                ready_file_ids,
            )
            pinned_file_ids_for_turn = sorted(ready_file_ids)
        elif isinstance(effective_reading_scope, SelectedFilesScope):
            pinned_file_ids_for_turn = sorted(effective_reading_scope.file_ids)

    user_turn = repository.append_message(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        role="user",
        content=user_message,
        turn_id=turn_id,
        payload_json=_build_execute_flow_runtime_payload(
            None,
            flow_run_id=flow_run_id,
            trace_id=None,
            document_id=flow_document_id,
            include_document_id=True,
            pinned_file_ids=pinned_file_ids_for_turn,
            pending_supplements=scope_pending_supplements,
        ),
    )

    if user_turn.created:
        flow.execution_count += 1
        flow.last_executed_at = datetime.now(timezone.utc)
        db.commit()
        return PreparedExecuteFlowTurn(
            turn_id=turn_id,
            flow_run_id=flow_run_id,
            effective_user_message=effective_user_message,
            replay_events=[],
            reading_scope=effective_reading_scope,
            pending_supplements=scope_pending_supplements,
        )

    effective_user_message = user_turn.message.content
    stored_flow_run_id, stored_trace_id = _extract_execute_flow_runtime_identifiers(
        user_turn.message.payload_json,
    )
    if stored_flow_run_id is None:
        stored_flow_run_id = flow_run_id
        repository.update_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="user",
            payload_json=_build_execute_flow_runtime_payload(
                user_turn.message.payload_json,
                flow_run_id=stored_flow_run_id,
                trace_id=stored_trace_id,
            ),
            trace_id=stored_trace_id,
        )
        db.commit()

    restored_scope, restored_pending, doc_mismatch, has_doc_binding = _extract_execute_flow_runtime_scope_snapshot(
        user_turn.message.payload_json,
        flow_document_id=flow_document_id,
    )
    if doc_mismatch:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Retried flow turn document does not match the original request.",
        )

    turn_messages = repository.list_messages_for_turn(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        turn_id=turn_id,
    )
    replay = _build_execute_flow_turn_replay(turn_messages)
    if replay is not None:
        if not _replay_document_matches(turn_messages, flow_document_id=flow_document_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Retried flow turn document does not match the original request.",
            )
        replay_events, replay_assistant_message = replay
        logger.info(
            "Returning durable replay for execute-flow turn %s",
            turn_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
        )
        return PreparedExecuteFlowTurn(
            turn_id=turn_id,
            flow_run_id=stored_flow_run_id,
            effective_user_message=effective_user_message,
            replay_events=replay_events,
            replay_assistant_message=replay_assistant_message,
            resume_trace_id=stored_trace_id,
        )

    if not has_doc_binding:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Retried flow turn document could not be verified.",
        )

    logger.info(
        "Retrying incomplete execute-flow turn %s after prior request ended",
        turn_id,
        extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
    )
    if effective_user_message != user_message:
        logger.info(
            "Reusing stored user content for retried execute-flow turn %s",
            turn_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
        )
    if stored_trace_id:
        logger.info(
            "Reusing persisted trace context for retried execute-flow turn %s",
            turn_id,
            extra={
                "session_id": session_id,
                "user_id": user_id,
                "turn_id": turn_id,
                "trace_id": stored_trace_id,
                "flow_run_id": stored_flow_run_id,
            },
        )

    return PreparedExecuteFlowTurn(
        turn_id=turn_id,
        flow_run_id=stored_flow_run_id,
        effective_user_message=effective_user_message,
        replay_events=[],
        resume_trace_id=stored_trace_id,
        reading_scope=restored_scope if restored_scope is not None else effective_reading_scope,
        pending_supplements=(
            restored_pending if restored_pending is not None else scope_pending_supplements
        ),
    )


def _persist_execute_flow_runtime_state(
    *,
    session_id: str,
    user_id: str,
    turn_id: str,
    flow_run_id: str,
    trace_id: Optional[str],
) -> None:
    """Persist execute-flow runtime identifiers on the durable user row."""

    completion_db = SessionLocal()
    try:
        repository = _get_chat_history_repository(completion_db)
        user_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="user",
        )
        if user_turn is None:
            raise LookupError("Chat user turn not found")

        existing_flow_run_id, existing_trace_id = _extract_execute_flow_runtime_identifiers(
            user_turn.payload_json,
        )
        effective_flow_run_id = existing_flow_run_id or flow_run_id
        effective_trace_id = str(trace_id or existing_trace_id or "").strip() or None
        if (
            existing_flow_run_id == effective_flow_run_id
            and existing_trace_id == effective_trace_id
            and user_turn.trace_id == effective_trace_id
        ):
            return

        repository.update_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="user",
            payload_json=_build_execute_flow_runtime_payload(
                user_turn.payload_json,
                flow_run_id=effective_flow_run_id,
                trace_id=effective_trace_id,
            ),
            trace_id=effective_trace_id,
        )
        completion_db.commit()
    except Exception:
        completion_db.rollback()
        raise
    finally:
        completion_db.close()


def _persist_completed_execute_flow_turn(
    *,
    session_id: str,
    user_id: str,
    turn_id: str,
    user_message: str,
    transcript_rows: List[ExecuteFlowTranscriptRow],
) -> None:
    """Persist completed execute-flow transcript rows using a fresh SQL session."""

    completion_db = SessionLocal()
    try:
        repository = _get_chat_history_repository(completion_db)
        session = repository.get_session(
            session_id=session_id,
            user_auth_sub=user_id,
        )
        if session is None:
            raise ChatHistorySessionNotFoundError("Chat session not found")

        existing_replay = _build_execute_flow_turn_replay(
            repository.list_messages_for_turn(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                turn_id=turn_id,
            )
        )
        if existing_replay is not None:
            return

        for row in transcript_rows:
            repository.append_message(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                role="flow",
                content=row.content,
                message_type=row.message_type,
                turn_id=turn_id,
                payload_json=row.payload_json,
                trace_id=row.trace_id,
                created_at=row.created_at,
            )
        completion_db.commit()

    except Exception:
        completion_db.rollback()
        raise
    finally:
        completion_db.close()


# Document Management Endpoints



@router.post("/chat/execute-flow")
async def execute_flow_endpoint(
    request: ExecuteFlowRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
    observer_recovery: Annotated[bool, Header(alias="X-Observer-Recovery")] = False,
):
    """Execute a curation flow with SSE streaming response.

    Executes a user-defined curation flow, streaming events back via SSE.
    Flow visibility is verified before execution.

    Returns:
        StreamingResponse with Server-Sent Events

    HTTP Status Codes:
        200: Success (streaming response)
        400: Validation error (Pydantic)
        401: Unauthorized
        403: Flow or its agents are unavailable to the caller
        404: Flow not found or soft-deleted
    """
    db_user = await provision_user_async(principal_from_claims(user))
    repository = _get_chat_history_repository(db)

    flow = get_visible_flow(db, request.flow_id, db_user.id)

    exclude_benchmark_document(db, request.document_id)
    user_id = _require_user_sub(user)
    history_user_message = (request.user_query or "").strip() or f"Run flow '{flow.name}'"

    provider_groups = user.get("cognito:groups", [])
    active_groups = get_groups_from_provider_groups(provider_groups)
    contract_findings = flow_execution_revision_findings(
        db, flow.flow_definition or {}, user_id=db_user.id, active_group_ids=active_groups,
    )
    if contract_findings:
        raise HTTPException(status_code=422, detail={
            "code": "flow_execution_contract_invalid", "findings": contract_findings,
        })
    if inaccessible_flow_agent_keys(
        db,
        flow.flow_definition or {},
        user_id=db_user.id,
        active_group_ids=active_groups,
    ):
        raise HTTPException(status_code=403, detail="Flow contains unavailable agents")
    if active_groups:
        logger.info(
            "User has active groups: %s",
            active_groups,
            extra={"session_id": request.session_id, "user_id": user_id},
        )

    set_current_session_id(request.session_id)
    set_current_user_id(user_id)

    document_name = (
        require_owned_document(db, request.document_id, db_user.id).filename
        if request.document_id else None
    )
    set_sentry_transaction_identifiers(
        session_id=request.session_id,
        document_id=request.document_id,
        flow_id=flow.id,
    )

    logger.info(
        "Starting flow execution: flow_id=%s flow_name=%s document_id=%s document_name=%s turn_id=%s",
        request.flow_id,
        flow.name,
        request.document_id,
        document_name,
        request.turn_id,
        extra={"session_id": request.session_id, "user_id": user_id, "turn_id": request.turn_id},
    )

    active_executable_run = await executable_run_manager.get_active_session_run(
        request.session_id,
    )
    if active_executable_run is not None:
        if active_executable_run.owner_user_id != user_id:
            raise HTTPException(status_code=403, detail="Session is active for a different user")

        expected_run_id = (
            f"curation_flow_run:{request.session_id}:{request.turn_id}"
            if request.turn_id
            else None
        )
        if expected_run_id is not None and active_executable_run.run_id == expected_run_id:
            existing_turn = repository.get_owned_turn_message_including_deleted(
                session_id=request.session_id,
                user_auth_sub=user_id,
                turn_id=request.turn_id,
                role="user",
            )
            if existing_turn is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Retried flow turn document could not be verified.",
                )
            _, _, doc_mismatch, has_doc_binding = _extract_execute_flow_runtime_scope_snapshot(
                existing_turn.payload_json,
                flow_document_id=request.document_id,
            )
            if not has_doc_binding:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Retried flow turn document could not be verified.",
                )
            if doc_mismatch:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="Retried flow turn document does not match the original request.",
                )
            return StreamingResponse(
                executable_run_manager.observe(
                    active_executable_run,
                    keepalive_interval_seconds=get_chat_sse_keepalive_interval_seconds(),
                    include_event_ids=True,
                ),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        raise HTTPException(status_code=409, detail="Session is already active")

    if observer_recovery:
        durable_replay = (
            _build_execute_flow_turn_replay(
                repository.list_messages_for_turn(
                    session_id=request.session_id,
                    user_auth_sub=user_id,
                    chat_kind=ASSISTANT_CHAT_KIND,
                    turn_id=request.turn_id,
                )
            )
            if request.turn_id
            else None
        )
        if durable_replay is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The original executable run is not observable on this worker "
                    "and has not reached durable completion."
                ),
            )

    generated_title_candidate: str | None = None
    stream_lifecycle = await _claim_active_stream_lifecycle(
        session_id=request.session_id,
        user_id=user_id,
    )

    try:
        active_document_id, _ = _resolve_session_create_active_document(
            repository=repository,
            user_id=user_id,
        )
        prepared_turn = _prepare_execute_flow_turn(
            repository=repository,
            db=db,
            flow=flow,
            session_id=request.session_id,
            user_id=user_id,
            user_message=history_user_message,
            requested_turn_id=request.turn_id,
            active_document_id=active_document_id,
            flow_document_id=request.document_id,
        )
        generated_title_candidate = _generate_title_from_turn(
            user_message=prepared_turn.effective_user_message,
        )
    except HTTPException:
        if hasattr(db, "rollback"):
            db.rollback()
        await stream_lifecycle.cleanup()
        raise
    except ValueError as exc:
        await stream_lifecycle.cleanup()
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid flow execution request",
            exc=exc,
            log_message=f"Failed to prepare execute-flow request for session {request.session_id}",
            level=logging.WARNING,
        )
        raise AssertionError("unreachable")
    except Exception as exc:
        await stream_lifecycle.cleanup()
        db.rollback()
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to start flow execution",
            log_message=f"Failed to persist execute-flow request for session {request.session_id}",
            exc=exc,
        )

    if prepared_turn.replay_events:
        if prepared_turn.replay_assistant_message is not None:
            generated_title_candidate = _generate_title_from_turn(
                user_message=prepared_turn.effective_user_message,
                assistant_message=prepared_turn.replay_assistant_message,
            )
        await stream_lifecycle.finalize(generated_title_candidate)

        async def replay_stream():
            for event_payload in prepared_turn.replay_events:
                yield _stream_event_sse(_execute_flow_visible_event(event_payload))

        return StreamingResponse(
            replay_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def event_generator():
        """Generate SSE events from flow execution with cancellation support."""
        nonlocal generated_title_candidate
        current_session_id = request.session_id
        current_turn_id = prepared_turn.turn_id
        cancel_event = stream_lifecycle.cancel_event
        trace_id = None
        outcome = FlowRunOutcome()
        agents_used: List[str] = []
        extraction_result_refs: List[Dict[str, Any]] = []
        review_session_ids: List[str] = []
        adapter_keys: List[str] = []
        domain_warning_count = 0
        file_outputs: List[Dict[str, Any]] = []
        transcript_rows: List[ExecuteFlowTranscriptRow] = []
        run_started_event: Optional[Dict[str, Any]] = None
        user_stop = False
        incomplete_review: dict[str, Any] = {}

        set_sentry_transaction_identifiers(
            session_id=current_session_id,
            document_id=request.document_id,
            flow_id=flow.id,
            flow_run_id=prepared_turn.flow_run_id,
        )

        from contextlib import nullcontext
        from src.lib.document_files.readable import pending_supplements_snapshot_scope

        pending_ctx = (
            pending_supplements_snapshot_scope(request.document_id, prepared_turn.pending_supplements)
            if request.document_id and prepared_turn.pending_supplements is not None
            else nullcontext()
        )
        try:
            with reading_scope(prepared_turn.reading_scope), pending_ctx:
                async with aclosing(execute_flow(
                    flow=flow,
                    user_id=user_id,
                    session_id=current_session_id,
                    db_user_id=db_user.id,
                    document_id=str(request.document_id) if request.document_id else None,
                    document_name=document_name,
                    user_query=request.user_query,
                    active_groups=active_groups,
                    flow_run_id=prepared_turn.flow_run_id,
                    cost_run_id=current_turn_id,
                    on_incomplete_review=incomplete_review.update,
                    trace_context=(
                        {"trace_id": prepared_turn.resume_trace_id}
                        if prepared_turn.resume_trace_id
                        else None
                    ),
                )) as flow_stream:
                    async for event in flow_stream:
                        if cancel_event.is_set() or await check_cancel_signal(current_session_id):
                            logger.info(
                                "Flow execution cancelled for session %s",
                                current_session_id,
                                extra={
                                    "session_id": current_session_id,
                                    "user_id": user_id,
                                    "trace_id": trace_id,
                                    "turn_id": current_turn_id,
                                },
                            )
                            user_stop = True
                            raise asyncio.CancelledError()

                        event_type = event.get("type")
                        event_data = event.get("data", {}) or {}
                        event_details = event.get("details", {}) or {}

                        if event_type == INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
                            continue

                        if event_type == "RUN_STARTED" and "trace_id" in event_data:
                            trace_id = event_data.get("trace_id")
                            set_sentry_transaction_identifiers(trace_id=trace_id)
                            _persist_execute_flow_runtime_state(
                                session_id=current_session_id,
                                user_id=user_id,
                                turn_id=current_turn_id,
                                flow_run_id=prepared_turn.flow_run_id,
                                trace_id=trace_id,
                            )

                        if event_type == "RUN_FINISHED":
                            agents_used.extend([
                                str(agent_name) for agent_name in (event_data.get("agents_used") or [])
                                if agent_name
                            ])
                        elif event_type == "CREW_START":
                            crew_name = event_details.get("crewDisplayName") or event_details.get("crewName")
                            if crew_name:
                                agents_used.append(str(crew_name))
                        elif event_type == "DOMAIN_WARNING":
                            domain_warning_count += 1
                        elif event_type == "FILE_READY":
                            if not _append_deduped_file_output(file_outputs, dict(event_details)):
                                continue
                        elif event_type == "FLOW_FINISHED":
                            extraction_result_refs = [
                                dict(ref)
                                for ref in (event_data.get("extraction_result_refs") or [])
                                if isinstance(ref, dict)
                            ]
                            review_session_ids = [
                                str(ref)
                                for ref in (event_data.get("review_session_ids") or [])
                                if ref
                            ]
                            adapter_keys = [
                                str(ref)
                                for ref in (event_data.get("adapter_keys") or [])
                                if ref
                            ]

                        flat_event = {
                            "type": event_type,
                            "session_id": current_session_id,
                            "turn_id": current_turn_id,
                        }
                        flat_event.update(event_data)

                        if "timestamp" in event:
                            flat_event["timestamp"] = event["timestamp"]
                        if "details" in event:
                            flat_event["details"] = event["details"]

                        if event_type == "FLOW_STEP_EVIDENCE":
                            for source in (event, event_details):
                                for key in (
                                    "flow_id",
                                    "flow_name",
                                    "flow_run_id",
                                    "step",
                                    "tool_name",
                                    "agent_id",
                                    "agent_name",
                                    "evidence_preview",
                                    "evidence_records",
                                    "evidence_count",
                                    "total_evidence_records",
                                ):
                                    if key in source and key not in flat_event:
                                        flat_event[key] = source[key]

                        if event_type == "RUN_STARTED":
                            run_started_event = dict(flat_event)
                        elif event_type == "RUN_ERROR":
                            raw_message = str(flat_event.get("message") or "").strip()
                            if raw_message:
                                logger.error(
                                    "Flow runner emitted RUN_ERROR: %s",
                                    raw_message,
                                    extra={
                                        "session_id": current_session_id,
                                        "user_id": user_id,
                                        "trace_id": trace_id,
                                        "turn_id": current_turn_id,
                                        "sentry_skip_event": True,
                                    },
                                )
                            else:
                                logger.error(
                                    "Flow runner emitted RUN_ERROR without message field",
                                    extra={
                                        "session_id": current_session_id,
                                        "user_id": user_id,
                                        "trace_id": trace_id,
                                        "turn_id": current_turn_id,
                                        "sentry_skip_event": True,
                                    },
                                )
                            flat_event.update(failure_for_event(flat_event).event_fields())
                            details = flat_event.get("details")
                            if isinstance(details, dict) and "error" in details:
                                flat_event["details"] = {**details, "error": flat_event["message"]}

                        outcome.observe(flat_event)

                        if event_type in {
                            "TEXT_MESSAGE_START",
                            "TEXT_MESSAGE_CONTENT",
                            "TEXT_MESSAGE_END",
                            "RUN_FINISHED",
                            "CHAT_OUTPUT_READY",
                            "FILE_READY",
                            "CURATION_HANDOFF_READY",
                            "RUN_ERROR",
                            "FLOW_FINISHED",
                        }:
                            continue

                        transcript_row = _build_execute_flow_transcript_row_from_event(flat_event)
                        if transcript_row is not None:
                            transcript_rows.append(transcript_row)

                        yield _stream_event_sse(flat_event)

            if outcome.terminal:
                terminal_events = outcome.events_for_persistence()
                terminal_transcript_rows = [
                    row
                    for event_payload in terminal_events
                    if (row := _build_execute_flow_transcript_row_from_event(event_payload))
                    is not None
                ]
                history_assistant_message = _build_flow_memory_assistant_message(
                    flow_name=flow.name,
                    flow_id=str(flow.id),
                    flow_run_id=str(
                        next(
                            (
                                event_payload.get("flow_run_id")
                                for event_payload in reversed(terminal_events)
                                if event_payload.get("type") == "FLOW_FINISHED"
                            ),
                            None,
                        )
                        or prepared_turn.flow_run_id
                        or ""
                    ).strip() or None,
                    session_id=current_session_id,
                    document_id=str(request.document_id) if request.document_id else None,
                    status=outcome.status,
                    trace_id=trace_id,
                    final_user_output=outcome.final_user_visible_text,
                    agents_used=agents_used,
                    extraction_result_refs=extraction_result_refs,
                    review_session_ids=review_session_ids,
                    adapter_keys=adapter_keys,
                    domain_warning_count=domain_warning_count,
                    file_outputs=file_outputs,
                    failure_reason=outcome.failure_reason or outcome.stop_reason,
                )
                summary_row = _build_execute_flow_summary_row(
                    flow_id=str(flow.id),
                    flow_name=flow.name,
                    flow_run_id=str(
                        next(
                            (
                                event_payload.get("flow_run_id")
                                for event_payload in reversed(terminal_events)
                                if event_payload.get("type") == "FLOW_FINISHED"
                            ),
                            None,
                        )
                        or ""
                    ).strip() or None,
                    session_id=current_session_id,
                    document_id=str(request.document_id) if request.document_id else None,
                    status=outcome.status,
                    trace_id=trace_id,
                    final_user_output=outcome.final_user_visible_text,
                    failure_reason=outcome.failure_reason or outcome.stop_reason,
                    assistant_message=history_assistant_message,
                    run_started_event=run_started_event,
                    terminal_events=terminal_events,
                )
                _persist_completed_execute_flow_turn(
                    session_id=current_session_id,
                    user_id=user_id,
                    turn_id=current_turn_id,
                    user_message=prepared_turn.effective_user_message,
                    transcript_rows=[*transcript_rows, *terminal_transcript_rows, summary_row],
                )
                outcome.mark_persisted(
                    transcript=True,
                    extraction_result_refs=extraction_result_refs,
                )
                if outcome.status == "failed" and not outcome.failure_already_reported:
                    report_runtime_exception(
                        outcome.terminal_failure_exception(),
                        component="execute_flow_stream",
                        operation="terminal_outcome_failed",
                        tags=_flow_failure_tags(
                            flow_id=flow.id,
                            failure_type=outcome.failure_type,
                            phase=outcome.failure_phase or "flow_finalization",
                            provider=outcome.failure_provider,
                            tool_name=outcome.failure_tool,
                        ),
                        context={
                            "session_id": current_session_id,
                            "turn_id": current_turn_id,
                            "trace_id": trace_id,
                            "flow_id": str(flow.id),
                            "flow_run_id": prepared_turn.flow_run_id,
                        },
                    )
                authoritative_run_status = outcome.status
                assert authoritative_run_status != "running", "Terminal flow outcome must have a terminal status"
                await executable_run_manager.set_outcome_status(
                    run_id,
                    authoritative_run_status,
                )
                generated_title_candidate = _generate_title_from_turn(
                    user_message=prepared_turn.effective_user_message,
                    assistant_message=outcome.final_user_visible_text or history_assistant_message,
                )

                for terminal_event in outcome.publishable_terminal_events():
                    yield _stream_event_sse(_execute_flow_visible_event(terminal_event))

        except (Exception, asyncio.CancelledError) as exc:
            interrupted = isinstance(exc, asyncio.CancelledError)
            user_stop = interrupted and (user_stop or cancel_event.is_set())
            if interrupted:
                run_error_message = (
                    "Flow execution cancelled by user" if user_stop
                    else "Flow execution was interrupted unexpectedly."
                )
                failure_provider = None
            else:
                run_error_message, failure_provider = _flow_execution_error_message(exc)
            if not user_stop:
                report_runtime_exception(
                    exc,
                    component="execute_flow_stream",
                    operation="event_generator_failed",
                    tags=_flow_failure_tags(
                        flow_id=flow.id,
                        failure_type=type(exc).__name__,
                        phase="event_generator",
                        provider=failure_provider,
                        exc=exc,
                    ),
                    context={
                        "session_id": current_session_id,
                        "turn_id": current_turn_id,
                        "trace_id": trace_id,
                        "flow_id": str(flow.id),
                        "flow_run_id": prepared_turn.flow_run_id,
                        "document_id": str(request.document_id) if request.document_id else None,
                    },
                )
            logger.warning(
                "Flow execution error: %s",
                exc,
                extra={
                    "session_id": current_session_id,
                    "user_id": user_id,
                    "trace_id": trace_id,
                    "turn_id": current_turn_id,
                },
                exc_info=True,
            )
            supervisor_error_event = _stream_event_payload(
                "SUPERVISOR_ERROR",
                session_id=current_session_id,
                turn_id=current_turn_id,
                trace_id=trace_id,
                timestamp=datetime.now(timezone.utc).isoformat(),
                details=_stream_error_details(
                    error=run_error_message,
                    exc=exc,
                ),
            )
            run_error_event = _stream_event_payload(
                "RUN_ERROR",
                session_id=current_session_id,
                turn_id=current_turn_id,
                trace_id=trace_id,
                message=run_error_message,
                error_type="FlowCancelled" if user_stop else type(exc).__name__,
            )
            terminal_events = [run_error_event] if user_stop else [supervisor_error_event, run_error_event]
            if incomplete_review:
                extraction_result_refs = incomplete_review["extraction_result_refs"]
                adapter_keys = incomplete_review["adapter_keys"]
                terminal_events.append(
                    _stream_event_payload(
                        "FLOW_FINISHED",
                        session_id=current_session_id,
                        turn_id=current_turn_id,
                        trace_id=trace_id,
                        **incomplete_review,
                        status="failed",
                        output_status="partial" if outcome.retained_file_events() else "none",
                        failure_reason=run_error_message,
                    )
                )
            outcome.replace_with_failure(
                run_error_message,
                failure_type=type(exc).__name__,
                phase="event_generator",
                provider=failure_provider,
                terminal_events=terminal_events,
            )
            await executable_run_manager.set_outcome_status(run_id, "failed")

            failure_terminal_events = outcome.events_for_persistence()
            for saved_event in failure_terminal_events:
                if saved_event.get("type") != "FILE_READY":
                    continue
                row = _build_execute_flow_transcript_row_from_event(saved_event)
                if row is not None and not any(existing.payload_json == row.payload_json for existing in transcript_rows):
                    transcript_rows.append(row)
            failure_assistant_message = _build_flow_memory_assistant_message(
                flow_name=flow.name,
                flow_id=str(flow.id),
                flow_run_id=prepared_turn.flow_run_id,
                session_id=current_session_id,
                document_id=str(request.document_id) if request.document_id else None,
                status=outcome.status,
                trace_id=trace_id,
                final_user_output=outcome.final_user_visible_text,
                agents_used=agents_used,
                extraction_result_refs=extraction_result_refs,
                review_session_ids=review_session_ids,
                adapter_keys=adapter_keys,
                domain_warning_count=domain_warning_count,
                file_outputs=file_outputs,
                failure_reason=outcome.failure_reason or outcome.stop_reason,
            )
            failure_summary_row = _build_execute_flow_summary_row(
                flow_id=str(flow.id),
                flow_name=flow.name,
                flow_run_id=prepared_turn.flow_run_id,
                session_id=current_session_id,
                document_id=str(request.document_id) if request.document_id else None,
                status=outcome.status,
                trace_id=trace_id,
                final_user_output=outcome.final_user_visible_text,
                failure_reason=outcome.failure_reason or outcome.stop_reason,
                assistant_message=failure_assistant_message,
                run_started_event=run_started_event,
                terminal_events=failure_terminal_events,
            )
            try:
                _persist_completed_execute_flow_turn(
                    session_id=current_session_id,
                    user_id=user_id,
                    turn_id=current_turn_id,
                    user_message=prepared_turn.effective_user_message,
                    transcript_rows=[*transcript_rows, failure_summary_row],
                )
            except Exception as recovery_exc:
                report_runtime_exception(
                    recovery_exc,
                    component="execute_flow_stream",
                    operation="failure_outcome_persistence_failed",
                    tags=_flow_failure_tags(
                        flow_id=flow.id,
                        failure_type=type(recovery_exc).__name__,
                        phase="outcome_persistence",
                    ),
                    context={
                        "session_id": current_session_id,
                        "turn_id": current_turn_id,
                        "trace_id": trace_id,
                        "flow_id": str(flow.id),
                        "flow_run_id": prepared_turn.flow_run_id,
                    },
                )
                logger.error(
                    "Failed to persist recoverable execute-flow failure outcome",
                    extra={
                        "session_id": current_session_id,
                        "user_id": user_id,
                        "trace_id": trace_id,
                        "turn_id": current_turn_id,
                        "sentry_skip_event": True,
                    },
                    exc_info=True,
                )
                raise FlowRunOutcomeNotDurableError(
                    "Flow terminal outcome could not be persisted."
                ) from recovery_exc

            outcome.mark_persisted(transcript=True, recovered_failure=True)
            for terminal_event in outcome.publishable_terminal_events():
                yield _stream_event_sse(terminal_event)
            if interrupted:
                # The durable failure is saved before publication; retain structured
                # cancellation ownership and let the manager terminate the producer.
                raise
        finally:
            await stream_lifecycle.finalize(generated_title_candidate)

    run_id = f"curation_flow_run:{request.session_id}:{prepared_turn.turn_id}"

    def terminal_error_event(exc: Exception) -> str | None:
        if isinstance(exc, FlowRunOutcomeNotDurableError):
            return None
        detail = getattr(exc, "detail", None)
        message = str(detail or exc or "Flow execution failed to start.")
        return _stream_event_sse(
            _stream_event_payload(
                "RUN_ERROR",
                session_id=request.session_id,
                turn_id=prepared_turn.turn_id,
                message=message,
                error_type=type(exc).__name__,
            )
        )

    try:
        executable_run, created = await executable_run_manager.get_or_start_stream(
            run_id=run_id,
            kind="curation_flow_run",
            owner_user_id=user_id,
            session_id=request.session_id,
            turn_id=prepared_turn.turn_id,
            flow_run_id=prepared_turn.flow_run_id,
            stream_factory=event_generator,
            terminal_error_event_factory=terminal_error_event,
        )
    except ExecutableRunAccessError as exc:
        await stream_lifecycle.cleanup()
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ExecutableRunConflictError as exc:
        await stream_lifecycle.cleanup()
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception:
        await stream_lifecycle.cleanup()
        raise

    if not created:
        await stream_lifecycle.cleanup()

    return StreamingResponse(
        executable_run_manager.observe(
            executable_run,
            keepalive_interval_seconds=get_chat_sse_keepalive_interval_seconds(),
            include_event_ids=True,
        ),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        }
    )
