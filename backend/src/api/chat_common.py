# ruff: noqa: F401,F403,F405
"""Chat API endpoints using OpenAI Agents SDK.

This module provides chat endpoints for the AI Curation Prototype,
using the OpenAI Agents SDK for multi-agent orchestration.

Architecture:
- Supervisor agent routes queries to domain specialists
- Bidirectional handoffs enable multi-step query handling
- Specialists: PDF, Disease Ontology, Gene Curation, Chemical Ontology
"""

import json
import logging
import asyncio
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Mapping, NoReturn, Optional, Sequence, cast
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import SQLAlchemyError

from .auth import get_auth_dependency
from ..lib.document_files.historical_evidence import (
    display_evidence_record,
    has_historical_page_one,
    owned_historical_text_papers,
)
from ..lib.evidence_search_text import with_fragment_search_texts
from .chat_models import *
from ..lib.chat_history_repository import (
    ASSISTANT_CHAT_KIND,
    AppendMessageResult,
    ChatHistoryRepository,
    ChatHistorySessionNotFoundError,
    ChatMessageCursor,
    ChatMessageRecord,
    ChatSessionCursor,
    ChatSessionRecord,
    VALID_CHAT_KINDS,
    decode_chat_session_cursor,
    decode_chat_message_cursor,
    encode_chat_session_cursor,
    encode_chat_message_cursor,
)
from ..lib.chat_reading_files import (
    EMPTY_READING_SELECTION_ERROR_DETAIL,
    READING_CHANGED_MESSAGE_TYPE,
    build_reading_changed_notice,
    list_ready_file_ids_by_document,
    reconcile_session_reading_summary,
    resolve_session_reading,
    validate_and_order_selected_file_ids,
)
from ..lib.chat_state import document_state
from ..lib.document_files.readable import ReadingScope, SelectedFilesScope, reading_scope
from ..lib.chat_transcript import (
    FLOW_SUMMARY_MESSAGE_TYPE,
    FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY,
    count_session_text_messages,
    extract_flow_assistant_message,
)
from ..lib.chat_title_generator import (
    ChatTitleSource,
    generate_chat_title,
    normalize_generated_chat_title,
)
from ..lib.curation_workspace import (
    ExtractionEnvelopeCandidate,
    build_extraction_envelope_candidate,
    persist_extraction_results,
)
from ..lib.curation_workspace.models import (
    CurationExtractionResultRecord as CurationExtractionResultRecordModel,
)
from ..lib.curation_workspace.extraction_results import get_agent_curation_metadata
from ..lib.openai_agents import run_agent_streamed
from ..lib.observability.background_tasks import (
    add_observed_background_task,
    report_background_task_exception,
)
from ..lib.observability.runtime import report_runtime_exception
from ..lib.observability.sentry import hash_sentry_identifier
from ..lib.openai_agents.chat_compaction_session import CHAT_CONTEXT_COMPACTION_MESSAGE_TYPE
from ..lib.openai_agents.config import (
    get_flow_memory_max_visible_output_chars,
    get_title_backfill_message_limit,
)
from ..lib.openai_agents.agents.supervisor_agent import get_supervisor_tool_agent_map
from ..lib.openai_agents.evidence_summary import (
    build_record_evidence_summary_record,
    normalize_evidence_records,
)
from ..lib.openai_agents.event_types import INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
from ..lib.flows.executor import PreferredFlowInspectionContext, execute_flow
from ..lib.flows.outcome import FLOW_OUTPUT_SEPARATOR, FlowRunOutcome, flow_typed_output_transcript_values
from ..lib.agent_studio.catalog_service import get_agent_by_id
from ..lib.weaviate_client.documents import get_document
from ..models.sql import CurationFlow, SessionLocal, get_db
from ..schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionSourceKind,
)
from ..schemas.flows import ExecuteFlowRequest
from ..services.user_service import principal_from_claims, provision_user_async
from ..services.chat_route_preference_service import (
    ChatRoutePreferenceState,
    get_chat_route_preference,
    resolve_chat_route_selection,
)
from ..lib.group_rules import get_groups_from_provider_groups
from ..lib.http_errors import log_exception, raise_sanitized_http_exception
from ..lib.redis_client import (
    set_cancel_signal,
    check_cancel_signal,
    clear_cancel_signal,
    register_active_stream,
    unregister_active_stream,
    is_stream_active,
    get_stream_owner,
)

# Context variables for file output tools
from ..lib.context import set_current_session_id, set_current_user_id

logger = logging.getLogger("src.api.chat")

_CHAT_ROUTE_PAYLOAD_KEY = "chat_route"

# Create router with prefix
router = APIRouter(prefix="/api")


@dataclass(frozen=True)
class PersistedExtractionResultRef:
    """Stable ref for an extraction row already persisted inline."""

    extraction_result_id: str
    result_ref: str
    tool_name: str | None = None
    agent_key: str | None = None


def _build_extraction_candidate_from_tool_event(
    event: Dict[str, Any],
    *,
    tool_agent_map: Dict[str, str],
    conversation_summary: Optional[str],
    metadata: Optional[Dict[str, Any]] = None,
    fallback_agent_key: Optional[str] = None,
) -> Optional[ExtractionEnvelopeCandidate]:
    """Parse a backend-only extraction event into a persistable candidate."""

    # Extraction candidates come ONLY from the purpose-built INTERNAL_EXTRACTION_RESULT event.
    # The supervisor's ask_*_specialist TOOL_COMPLETE event carries the same canonical payload as
    # its tool output, so accepting it too persisted every extraction twice. Every extraction
    # specialist (builder and envelope) emits INTERNAL_EXTRACTION_RESULT, so it is the single
    # authoritative source.
    if event.get("type") != INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
        return None

    details = event.get("details", {}) or {}
    details = details if isinstance(details, dict) else {}
    internal_payload = event.get("internal", {}) or {}
    internal_payload = internal_payload if isinstance(internal_payload, dict) else {}
    if _persisted_extraction_result_id(details, internal_payload):
        return None

    tool_name = str(details.get("toolName") or "").strip()
    agent_key = (
        tool_agent_map.get(tool_name)
        or str(details.get("agent_key") or internal_payload.get("agent_key") or "").strip()
        or fallback_agent_key
    )
    if not agent_key:
        return None

    candidate_metadata = dict(metadata or {})
    candidate_metadata.setdefault("tool_name", tool_name)
    candidate_metadata.update(
        {
            key: value
            for key, value in {
                "builder_run_id": (
                    internal_payload.get("builder_finalization", {}).get("builder_run_id")
                    if isinstance(internal_payload.get("builder_finalization"), dict)
                    else None
                ),
                "builder_candidate_ids": (
                    internal_payload.get("builder_finalization", {}).get("candidate_ids")
                    if isinstance(internal_payload.get("builder_finalization"), dict)
                    else None
                ),
            }.items()
            if value not in (None, "", [])
        }
    )

    return build_extraction_envelope_candidate(
        internal_payload.get("canonical_payload")
        if "canonical_payload" in internal_payload
        else internal_payload.get("tool_output"),
        agent_key=agent_key,
        adapter_key=internal_payload.get("adapter_key"),
        execution_receipt=internal_payload.get("execution_receipt"),
        conversation_summary=conversation_summary,
        metadata=candidate_metadata,
        history_invocation_ids=internal_payload.get("history_invocation_ids"),
        files_read_unrecorded=internal_payload.get("files_read_unrecorded") is True,
    )


def _build_persisted_extraction_result_ref_from_tool_event(
    event: Dict[str, Any],
    *,
    tool_agent_map: Dict[str, str],
    fallback_agent_key: Optional[str] = None,
) -> Optional[PersistedExtractionResultRef]:
    """Read the stable persisted extraction ref from a backend-only event."""

    if event.get("type") != INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
        return None

    details = event.get("details", {}) or {}
    details = details if isinstance(details, dict) else {}
    internal_payload = event.get("internal", {}) or {}
    internal_payload = internal_payload if isinstance(internal_payload, dict) else {}
    extraction_result_id = _persisted_extraction_result_id(details, internal_payload)
    if extraction_result_id is None:
        return None

    result_ref = _persisted_result_ref(details, internal_payload)
    tool_name = str(details.get("toolName") or "").strip() or None
    return PersistedExtractionResultRef(
        extraction_result_id=extraction_result_id,
        result_ref=result_ref or f"extraction-result:{extraction_result_id}",
        tool_name=tool_name,
        agent_key=(
            tool_agent_map.get(tool_name or "")
            or str(details.get("agent_key") or internal_payload.get("agent_key") or "").strip()
            or fallback_agent_key
        ),
    )


def _persisted_extraction_result_id(
    details: Mapping[str, Any],
    internal_payload: Mapping[str, Any],
) -> str | None:
    for source in (details, internal_payload):
        value = source.get("extraction_result_id")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _persisted_result_ref(
    details: Mapping[str, Any],
    internal_payload: Mapping[str, Any],
) -> str | None:
    for source in (details, internal_payload):
        value = source.get("result_ref")
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _extract_evidence_records(value: Any) -> List[Dict[str, Any]]:
    """Parse a value into a list of normalized evidence records."""
    return normalize_evidence_records(value)


def _build_evidence_record_from_tool_event(event: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Parse a record_evidence tool-complete event into an SSE-ready evidence record."""

    if event.get("type") != "TOOL_COMPLETE":
        return None

    details = event.get("details", {}) or {}
    internal_payload = event.get("internal", {}) or {}
    tool_name = str(details.get("toolName") or "").strip()

    if tool_name != "record_evidence" or not isinstance(internal_payload, dict):
        return None

    return build_record_evidence_summary_record(
        tool_name=tool_name,
        tool_input=internal_payload.get("tool_input"),
        tool_output=internal_payload.get("tool_output"),
        report_drops=False,
    )


def _build_evidence_curation_metadata(
    *,
    event: Dict[str, Any],
    tool_agent_map: Dict[str, str],
) -> Dict[str, Any]:
    """Describe whether one evidence summary is launchable in Review & Curate."""

    if isinstance(event.get("curation_supported"), bool):
        payload = {
            "curation_supported": event.get("curation_supported"),
            "curation_agent_key": event.get("curation_agent_key"),
            "curation_adapter_key": event.get("curation_adapter_key"),
        }
        resolved_tool_name = str(event.get("tool_name") or "").strip()
        if resolved_tool_name:
            payload["tool_name"] = resolved_tool_name
        resolved_tool_names = [
            str(value).strip()
            for value in (event.get("tool_names") or [])
            if str(value).strip()
        ]
        if resolved_tool_names:
            payload["tool_names"] = resolved_tool_names
        return payload

    tool_names: List[str] = []
    seen_tool_names: set[str] = set()
    for value in [event.get("tool_name"), *(event.get("tool_names") or [])]:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen_tool_names:
            continue
        seen_tool_names.add(normalized)
        tool_names.append(normalized)

    if not tool_names:
        return {}

    resolved: List[tuple[str, str, Optional[str], bool]] = []
    for tool_name in tool_names:
        agent_key = tool_agent_map.get(tool_name)
        if not agent_key:
            return {}
        curation = get_agent_curation_metadata(agent_key)
        adapter_key = str((curation or {}).get("adapter_key") or "").strip() or None
        launchable = bool((curation or {}).get("launchable")) and adapter_key is not None
        resolved.append((tool_name, agent_key, adapter_key, launchable))

    launchable_entries = [
        (tool_name, agent_key, adapter_key)
        for tool_name, agent_key, adapter_key, launchable in resolved
        if launchable and adapter_key is not None
    ]
    if len(launchable_entries) == len(resolved):
        agent_keys = {agent_key for _, agent_key, _ in launchable_entries}
        adapter_keys = {adapter_key for _, _, adapter_key in launchable_entries}
        if len(agent_keys) == 1 and len(adapter_keys) == 1:
            payload = {
                "curation_supported": True,
                "curation_agent_key": next(iter(agent_keys)),
                "curation_adapter_key": next(iter(adapter_keys)),
            }
            if len(tool_names) == 1:
                payload["tool_name"] = tool_names[0]
            payload["tool_names"] = tool_names
            return payload

    payload = {
        "curation_supported": False,
        "curation_agent_key": None,
        "curation_adapter_key": None,
    }
    if len(tool_names) == 1:
        payload["tool_name"] = tool_names[0]
    payload["tool_names"] = tool_names
    return payload


def _build_candidate_evidence_curation_metadata(
    candidates: List[ExtractionEnvelopeCandidate],
) -> Dict[str, Any]:
    """Best-effort launchability metadata when evidence summary lacks tool context."""

    if not candidates:
        return {}

    agent_keys = {
        str(candidate.agent_key).strip()
        for candidate in candidates
        if str(candidate.agent_key).strip()
    }
    if len(agent_keys) != 1:
        return {}

    agent_key = next(iter(agent_keys))
    adapter_keys = {
        str(candidate.adapter_key).strip()
        for candidate in candidates
        if str(candidate.adapter_key or "").strip()
    }
    adapter_key = next(iter(adapter_keys)) if len(adapter_keys) == 1 else None

    return {
        "curation_supported": adapter_key is not None,
        "curation_agent_key": agent_key,
        "curation_adapter_key": adapter_key,
    }


def _reviewable_extraction_curation_metadata(event: Dict[str, Any]) -> Dict[str, Any] | None:
    """Describe a finalized result that has records for a curator to review."""

    if event.get("type") != INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
        return None
    internal = event.get("internal")
    if not isinstance(internal, dict):
        return None
    payload = internal.get("canonical_payload")
    if not isinstance(payload, dict) or not (
        payload.get("extracted_objects") or payload.get("curatable_objects")
    ):
        return None
    agent_key = str(internal.get("agent_key") or "").strip()
    curation = (get_agent_curation_metadata(agent_key) or {}) if agent_key else {}
    adapter_key = str(curation.get("adapter_key") or "").strip()
    if not adapter_key or not curation.get("launchable"):
        return None
    return {
        "curation_supported": True,
        "curation_agent_key": agent_key,
        "curation_adapter_key": adapter_key,
    }


def _resolve_fallback_evidence_curation_metadata(
    extraction_candidates: List[ExtractionEnvelopeCandidate],
    reviewable_extractions: Sequence[Dict[str, Any]],
) -> Dict[str, Any]:
    """Derive launchability metadata when an evidence summary lacks tool context."""

    metadata = _build_candidate_evidence_curation_metadata(extraction_candidates)
    if metadata:
        return metadata

    reviewable_adapter_keys = {
        str(item.get("curation_adapter_key") or "").strip()
        for item in reviewable_extractions
        if str(item.get("curation_adapter_key") or "").strip()
    }
    if len(reviewable_adapter_keys) == 1:
        return dict(reviewable_extractions[0])
    return {}


def _resolve_post_run_evidence_summary(
    *,
    evidence_records: List[Dict[str, Any]],
    evidence_curation_metadata: Dict[str, Any],
    evidence_summary_event_received: bool,
    extraction_candidates: List[ExtractionEnvelopeCandidate],
    reviewable_extractions: Sequence[Dict[str, Any]],
) -> tuple[List[Dict[str, Any]] | None, Dict[str, Any], bool]:
    """Resolve final (persisted_records, curation_metadata, should_emit_sse) at run_finished."""

    if evidence_summary_event_received:
        return list(evidence_records), dict(evidence_curation_metadata), False
    if evidence_records:
        curation_metadata = _resolve_fallback_evidence_curation_metadata(
            extraction_candidates,
            reviewable_extractions,
        )
        return list(evidence_records), curation_metadata, True
    reviewable_adapter_keys = {
        str(item.get("curation_adapter_key") or "").strip()
        for item in reviewable_extractions
        if str(item.get("curation_adapter_key") or "").strip()
    }
    if len(reviewable_adapter_keys) == 1:
        return [], dict(reviewable_extractions[0]), True
    return None, {}, False


def _build_assistant_turn_payload(
    *,
    flow_terminal_events: Sequence[Dict[str, Any]] | None = None,
    validation_review: Dict[str, Any] | None = None,
    evidence_records: Sequence[Dict[str, Any]] | None = None,
    evidence_curation_metadata: Dict[str, Any] | None = None,
    failure_message: str | None = None,
    failure_state: str | None = None,
) -> Dict[str, Any] | None:
    """Build the durable assistant payload_json for history and reconnect replay."""

    payload: Dict[str, Any] = {}
    if validation_review:
        payload["validation_review"] = validation_review
    if failure_message:
        payload["terminal_state"] = failure_state
        payload["terminal_message"] = failure_message
    if flow_terminal_events:
        payload.update(_flow_transcript_payload(flow_terminal_events))

    has_explicit_evidence_list = evidence_records is not None
    normalized_evidence = (
        _extract_evidence_records(list(evidence_records))
        if has_explicit_evidence_list
        else []
    )
    curation_metadata = dict(evidence_curation_metadata or {})
    curation_supported = curation_metadata.get("curation_supported") is True
    if has_explicit_evidence_list:
        payload["evidence_records"] = normalized_evidence
    elif curation_supported:
        payload["evidence_records"] = []

    if has_explicit_evidence_list or curation_supported:
        for key in (
            "curation_supported",
            "curation_agent_key",
            "curation_adapter_key",
            "tool_name",
            "tool_names",
        ):
            if key in curation_metadata:
                payload[key] = curation_metadata[key]

    return payload or None


def _persist_extraction_candidates(
    *,
    candidates: List[ExtractionEnvelopeCandidate],
    document_id: Optional[str],
    user_id: str,
    session_id: str,
    trace_id: Optional[str],
    source_kind: CurationExtractionSourceKind,
    flow_run_id: Optional[str] = None,
    pending_supplements: Sequence[Any] | None = None,
    db: Optional[Session] = None,
) -> None:
    """Persist extraction candidates and propagate failures to the caller."""

    if not candidates or not document_id:
        return

    requests: list[CurationExtractionPersistenceRequest] = []
    for candidate in candidates:
        adapter_key = str(candidate.adapter_key or "").strip()
        if not adapter_key:
            continue
        requests.append(
            CurationExtractionPersistenceRequest(
                document_id=document_id,
                adapter_key=adapter_key,
                agent_key=candidate.agent_key,
                execution_receipt=candidate.execution_receipt,
                source_kind=source_kind,
                origin_session_id=session_id,
                trace_id=trace_id,
                flow_run_id=flow_run_id,
                user_id=user_id,
                candidate_count=candidate.candidate_count,
                conversation_summary=candidate.conversation_summary,
                payload_json=candidate.payload_json,
                metadata=dict(candidate.metadata),
                history_invocation_ids=candidate.history_invocation_ids,
                files_read_unrecorded=candidate.files_read_unrecorded,
                pending_supplements_at_extraction=(
                    list(pending_supplements) if pending_supplements is not None else None
                ),
            )
        )
    if not requests:
        return

    persist_extraction_results(
        requests,
        db=db,
    )


def _link_persisted_extraction_results_to_chat_turn(
    *,
    refs: Sequence[PersistedExtractionResultRef],
    session_id: str,
    turn_id: str,
    trace_id: Optional[str],
    assistant_message_id: str | None,
    db: Session,
) -> None:
    """Attach final chat-turn metadata to rows created by inline persistence."""

    extraction_result_ids: list[UUID] = []
    for ref in refs:
        try:
            extraction_result_ids.append(UUID(str(ref.extraction_result_id)))
        except (AttributeError, TypeError, ValueError):
            logger.warning(
                "Skipping invalid persisted extraction_result_id during chat-turn linkage: %r",
                ref.extraction_result_id,
            )
    if not extraction_result_ids:
        return

    records = (
        db.execute(
            select(CurationExtractionResultRecordModel).where(
                CurationExtractionResultRecordModel.id.in_(extraction_result_ids)
            )
        )
        .scalars()
        .all()
    )
    for record in records:
        metadata = dict(record.extraction_metadata or {})
        metadata["final_chat_turn"] = {
            "session_id": session_id,
            "turn_id": turn_id,
            "trace_id": trace_id,
            "assistant_message_id": assistant_message_id,
        }
        record.extraction_metadata = metadata
    db.flush()


# Env-configurable via FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS (default 2500); see config.py.
_FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS = get_flow_memory_max_visible_output_chars()
_FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY = "_replay_run_started_event"
_FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY = "_replay_terminal_events"
_FLOW_TRANSCRIPT_INTERNAL_PAYLOAD_KEYS = frozenset(
    {
        FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY,
        _FLOW_TRANSCRIPT_REPLAY_RUN_STARTED_KEY,
        _FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY,
    }
)
_EXECUTE_FLOW_RUNTIME_STATE_KEY = "_execute_flow_runtime_state"
_EXECUTE_FLOW_RUNTIME_FLOW_RUN_ID_KEY = "flow_run_id"
_EXECUTE_FLOW_RUNTIME_TRACE_ID_KEY = "trace_id"


def _assistant_rescue_conflicting_fields(
    *,
    existing_turn: ChatMessageRecord,
    content: str,
    trace_id: Optional[str],
) -> list[str]:
    """List request fields that disagree with an existing rescued assistant turn."""

    conflicting_fields: list[str] = []
    if existing_turn.content != content:
        conflicting_fields.append("content")

    normalized_trace_id = str(trace_id or "").strip() or None
    if existing_turn.trace_id != normalized_trace_id:
        conflicting_fields.append("trace_id")

    return conflicting_fields


# Local cancel events for immediate in-process cancellation.
# Redis handles cross-worker cancellation coordination.
_LOCAL_CANCEL_EVENTS: Dict[str, asyncio.Event] = {}
_LOCAL_SESSION_OWNERS: Dict[str, str] = {}
# Env-configurable via TITLE_BACKFILL_MESSAGE_LIMIT (default 20); see config.py.
_TITLE_BACKFILL_MESSAGE_LIMIT = get_title_backfill_message_limit()


@dataclass
class _ActiveStreamLifecycle:
    """Shared ownership and cleanup bookkeeping for one active stream."""

    session_id: str
    user_id: str
    stream_token: str
    cancel_event: asyncio.Event
    cleanup_done: bool = False

    async def cleanup(self, target_session_id: str | None = None) -> None:
        """Release active stream ownership once, even if multiple paths call cleanup."""

        session_id = target_session_id if target_session_id is not None else self.session_id
        if self.cleanup_done:
            return

        self.cleanup_done = True
        _LOCAL_CANCEL_EVENTS.pop(session_id, None)
        if _LOCAL_SESSION_OWNERS.get(session_id) == self.user_id:
            _LOCAL_SESSION_OWNERS.pop(session_id, None)

        await unregister_active_stream(
            session_id,
            user_id=self.user_id,
            stream_token=self.stream_token,
        )
        await clear_cancel_signal(session_id)

    async def finalize(self, generated_title_candidate: str | None) -> None:
        """Release stream bookkeeping, then backfill a durable title."""

        await self.cleanup()
        await asyncio.to_thread(
            _backfill_chat_session_generated_title,
            self.session_id,
            self.user_id,
            generated_title_candidate,
        )


async def _claim_active_stream_lifecycle(
    *,
    session_id: str,
    user_id: str,
) -> _ActiveStreamLifecycle:
    """Claim local and cross-worker stream ownership or raise an HTTP error."""

    existing_owner = _LOCAL_SESSION_OWNERS.get(session_id)
    if existing_owner:
        if existing_owner != user_id:
            raise HTTPException(status_code=403, detail="Session is active for a different user")
        raise HTTPException(status_code=409, detail="Session is already active")

    stream_token = str(uuid.uuid4())
    cancel_event = asyncio.Event()
    _LOCAL_SESSION_OWNERS[session_id] = user_id
    _LOCAL_CANCEL_EVENTS[session_id] = cancel_event

    if not await register_active_stream(session_id, user_id=user_id, stream_token=stream_token):
        _LOCAL_CANCEL_EVENTS.pop(session_id, None)
        _LOCAL_SESSION_OWNERS.pop(session_id, None)
        raise HTTPException(status_code=403, detail="Session is active for a different user")

    return _ActiveStreamLifecycle(
        session_id=session_id,
        user_id=user_id,
        stream_token=stream_token,
        cancel_event=cancel_event,
    )


def _build_active_document(document_payload: Dict[str, Any]) -> ActiveDocument:
    """Convert stored document payload to response model."""
    return ActiveDocument(
        id=str(document_payload.get("id") or ""),
        filename=document_payload.get("filename"),
        chunk_count=document_payload.get("chunk_count") or document_payload.get("chunkCount"),
        vector_count=document_payload.get("vector_count") or document_payload.get("vectorCount"),
        metadata=document_payload.get("metadata") if isinstance(document_payload.get("metadata"), dict) else None,
    )


def _require_user_sub(user: Dict[str, Any]) -> str:
    """Return the authenticated user subject or raise 401."""

    user_id = str(user.get("sub") or "").strip()
    if not user_id:
        raise HTTPException(status_code=401, detail="User identifier not found in token")
    return user_id


def _get_chat_history_repository(db: Session) -> ChatHistoryRepository:
    """Construct the durable chat history repository for one request."""

    return ChatHistoryRepository(db)


def _latest_visible_chat_session(
    repository: ChatHistoryRepository,
    *,
    user_id: str,
) -> ChatSessionRecord | None:
    """Return the most recent visible durable chat session for the user."""

    page = repository.list_sessions(
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        limit=1,
    )
    if not page.items:
        return None
    return page.items[0]


def _build_durable_conversation_stats(
    repository: ChatHistoryRepository,
    *,
    user_id: str,
    current_session: ChatSessionRecord | None = None,
) -> dict[str, Any]:
    """Build the conversation-status payload from durable chat rows."""

    session = current_session or _latest_visible_chat_session(repository, user_id=user_id)
    exchange_count = 0
    conversation_id = None

    if session is not None:
        conversation_id = session.session_id
        exchange_count = count_session_text_messages(
            session_id=session.session_id,
            user_id=user_id,
            repository=repository,
        ) // 2

    return {
        "conversation_id": conversation_id,
        "memory_sizes": {
            "short_term": {
                "file_count": exchange_count,
                "size_bytes": 0,
                "size_mb": 0,
            },
        },
        "user_id": user_id,
        "session_count": repository.count_sessions(
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
        ),
    }


def _parse_document_filter(document_id: Optional[str]) -> UUID | None:
    """Parse an optional document filter into a UUID or raise 400."""

    if document_id is None:
        return None

    normalized_document_id = document_id.strip()
    if not normalized_document_id:
        raise HTTPException(status_code=400, detail="document_id cannot be blank")

    try:
        return UUID(normalized_document_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="document_id must be a valid UUID") from exc


def _decode_session_cursor(cursor: Optional[str]) -> ChatSessionCursor | None:
    """Decode an opaque history cursor into the repository representation."""

    if cursor is None:
        return None
    if not cursor.strip():
        raise HTTPException(status_code=400, detail="session cursor cannot be blank")

    try:
        return decode_chat_session_cursor(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid session cursor") from exc


def _encode_session_cursor(cursor: ChatSessionCursor | None) -> str | None:
    """Encode one repository session cursor for API responses."""

    return encode_chat_session_cursor(cursor)


def _decode_message_cursor(cursor: Optional[str]) -> ChatMessageCursor | None:
    """Decode an opaque message cursor into the repository representation."""

    if cursor is not None and not cursor.strip():
        raise HTTPException(status_code=400, detail="message cursor cannot be blank")
    try:
        return decode_chat_message_cursor(cursor)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid message cursor") from exc


def _encode_message_cursor(cursor: ChatMessageCursor | None) -> str | None:
    """Encode one repository message cursor for API responses."""

    return encode_chat_message_cursor(cursor)


def _build_title_sources_from_messages(
    messages: List[ChatMessageRecord],
) -> List[ChatTitleSource]:
    """Convert transcript rows into ordered title-candidate snippets."""

    title_sources: List[ChatTitleSource] = []
    for message in messages:
        if message.message_type in {
            CHAT_CONTEXT_COMPACTION_MESSAGE_TYPE,
            READING_CHANGED_MESSAGE_TYPE,
        }:
            continue
        normalized_content = (message.content or "").strip()
        if message.role == "flow":
            assistant_message = extract_flow_assistant_message(message)
            if assistant_message:
                title_sources.append(ChatTitleSource(role="assistant", content=assistant_message))
            if normalized_content:
                title_sources.append(ChatTitleSource(role="flow", content=normalized_content))
            continue

        if normalized_content:
            title_sources.append(ChatTitleSource(role=message.role, content=normalized_content))
    return title_sources


def _generate_title_from_turn(
    *,
    user_message: Optional[str],
    assistant_message: Optional[str] = None,
) -> str | None:
    """Build one title candidate from the just-completed exchange."""

    title_sources: List[ChatTitleSource] = []
    if isinstance(user_message, str) and user_message.strip():
        title_sources.append(ChatTitleSource(role="user", content=user_message))
    if isinstance(assistant_message, str) and assistant_message.strip():
        title_sources.append(ChatTitleSource(role="assistant", content=assistant_message))
    return generate_chat_title(title_sources)


def _generate_title_from_messages(
    messages: List[ChatMessageRecord],
) -> str | None:
    """Build one title candidate from persisted transcript rows."""

    return generate_chat_title(_build_title_sources_from_messages(messages))


def _require_persisted_session_chat_kind(
    chat_kind: str | None,
    *,
    session_id: str,
    operation: str,
) -> str:
    """Validate persisted session chat kind before downstream use."""

    normalized_chat_kind = chat_kind.strip() if isinstance(chat_kind, str) else None
    if not normalized_chat_kind:
        raise ValueError(
            f"Session {session_id} is missing chat_kind during {operation}"
        )
    if normalized_chat_kind not in VALID_CHAT_KINDS:
        raise ValueError(
            f"Session {session_id} has invalid chat_kind {normalized_chat_kind!r} during {operation}"
        )
    return normalized_chat_kind


def _backfill_chat_session_generated_title(
    session_id: str,
    user_id: str,
    preferred_generated_title: str | None = None,
) -> None:
    """Persist one generated title using a fresh SQL session."""

    completion_db = SessionLocal()
    try:
        repository = _get_chat_history_repository(completion_db)
        session = repository.get_session(
            session_id=session_id,
            user_auth_sub=user_id,
        )
        if session is None or session.effective_title is not None:
            return
        session_chat_kind = _require_persisted_session_chat_kind(
            session.chat_kind,
            session_id=session_id,
            operation="durable title backfill",
        )

        generated_title = normalize_generated_chat_title(preferred_generated_title)
        if generated_title is None:
            message_page = repository.list_messages(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=session_chat_kind,
                limit=_TITLE_BACKFILL_MESSAGE_LIMIT,
            )
            generated_title = _generate_title_from_messages(message_page.items)
        if generated_title is None:
            return

        repository.set_generated_title(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=session_chat_kind,
            generated_title=generated_title,
        )
        completion_db.commit()
    except ChatHistorySessionNotFoundError:
        completion_db.rollback()
        logger.info(
            "Skipping durable chat title backfill because session is no longer available",
            extra={"session_id": session_id, "user_id": user_id},
        )
    except (SQLAlchemyError, ValueError) as exc:
        completion_db.rollback()
        logger.warning(
            "Failed to generate durable chat title",
            extra={"session_id": session_id, "user_id": user_id},
            exc_info=True,
        )
        report_background_task_exception(
            exc,
            task_name="chat.backfill_session_title",
            tags={
                "component": "chat",
                "session_id": session_id,
            },
        )
    finally:
        completion_db.close()


def _queue_chat_title_backfill(
    background_tasks: BackgroundTasks | None,
    *,
    session_id: str,
    user_id: str,
    preferred_generated_title: str | None = None,
) -> None:
    """Schedule one best-effort background title backfill."""

    if background_tasks is None:
        logger.warning(
            "Skipping title backfill because background tasks are unavailable",
            extra={"session_id": session_id, "user_id": user_id},
        )
        return

    add_observed_background_task(
        background_tasks,
        _backfill_chat_session_generated_title,
        session_id,
        user_id,
        preferred_generated_title,
        task_name="chat.backfill_session_title",
        tags={
            "component": "chat",
            "session_id": session_id,
        },
    )


def _serialize_session(
    record: ChatSessionRecord,
    *,
    title_override: str | None = None,
    reading_override: tuple[bool, str | None, list[str] | None] | None = None,
) -> ChatSessionSummaryResponse:
    """Convert a repository session record into the API summary payload."""

    effective_title = title_override
    if effective_title is None:
        effective_title = record.effective_title

    if reading_override is not None:
        reading_customized, reading_document_id, reading_file_ids = reading_override
    elif (
        record.reading_customized
        and record.active_document_id is not None
        and record.reading_document_id == record.active_document_id
    ):
        reading_customized = True
        reading_document_id = str(record.reading_document_id)
        reading_file_ids = list(record.reading_file_ids or ())
    else:
        reading_customized = False
        reading_document_id = None
        reading_file_ids = None

    return ChatSessionSummaryResponse(
        session_id=record.session_id,
        chat_kind=_require_persisted_session_chat_kind(
            record.chat_kind,
            session_id=record.session_id,
            operation="session serialization",
        ),
        title=effective_title,
        active_document_id=str(record.active_document_id) if record.active_document_id else None,
        reading_customized=reading_customized,
        reading_document_id=reading_document_id,
        reading_file_ids=reading_file_ids,
        created_at=record.created_at,
        updated_at=record.updated_at,
        last_message_at=record.last_message_at,
        recent_activity_at=record.recent_activity_at,
    )


def _history_table_notices(
    terminal_events: Sequence[dict[str, Any]], *, include_record_keys: bool,
) -> list[dict[str, Any]]:
    """Project table notices, including viewer membership only in the response."""
    receipt_fields = ("included", "left_out", "included_keys") if include_record_keys else ("included", "left_out")
    notices = []
    content_end = 0
    for event in terminal_events:
        if event["type"] != "CHAT_OUTPUT_READY":
            continue
        text = FlowRunOutcome.visible_event_text(event)
        if text is None:
            continue
        # FlowRunOutcome joins visible outputs with a blank line. Browser string
        # offsets count UTF-16 code units, including two for a non-BMP character.
        if content_end:
            content_end += len(FLOW_OUTPUT_SEPARATOR)
        content_end += len(text.encode("utf-16-le", errors="surrogatepass")) // 2
        details = event.get("details")
        if isinstance(details, dict) and isinstance(receipt := details.get("set_aside"), dict):
            notices.append({
                "content_end_utf16": content_end,
                "formatter_node_id": details.get("formatter_node_id"),
                "flow_run_id": details.get("flow_run_id"),
                "document_id": details.get("document_id"),
                "set_aside": {key: receipt[key] for key in receipt_fields if key in receipt},
            })
    return notices


def _history_curation_handoff(
    terminal_events: Sequence[dict[str, Any]],
) -> dict[str, Any] | None:
    """Project durable curation handoff metadata from completed terminal events."""
    for event in reversed(terminal_events):
        if event.get("type") != "CURATION_HANDOFF_READY":
            continue
        details = event.get("details")
        if not isinstance(details, dict):
            return None
        raw_session_ids = details.get("review_session_ids")
        if not isinstance(raw_session_ids, list):
            return None
        review_session_ids = list(
            dict.fromkeys(
                normalized
                for raw_id in raw_session_ids
                if isinstance(raw_id, str) and (normalized := raw_id.strip())
            )
        )
        if not review_session_ids:
            return None
        raw_adapter_keys = details.get("adapter_keys")
        adapter_keys = (
            [
                normalized
                for raw_key in raw_adapter_keys
                if isinstance(raw_key, str) and (normalized := raw_key.strip())
            ]
            if isinstance(raw_adapter_keys, list)
            else []
        )
        raw_document_id = details.get("document_id")
        document_id = (
            raw_document_id.strip()
            if isinstance(raw_document_id, str) and raw_document_id.strip()
            else None
        )
        return {
            "review_session_ids": review_session_ids,
            "adapter_keys": adapter_keys,
            **({"document_id": document_id} if document_id else {}),
        }
    return None


def _flow_transcript_payload(terminal_events: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Save the public table notices alongside the private terminal events."""
    payload: dict[str, Any] = {_FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY: list(terminal_events)}
    if notices := _history_table_notices(terminal_events, include_record_keys=False):
        payload["set_aside_notices"] = notices
    return payload


def _transcript_evidence_groups(payload: Any):
    if isinstance(payload, dict):
        for container in (payload, payload.get("data"), payload.get("details")):
            if isinstance(container, dict) and isinstance(container.get("evidence_records"), list):
                yield container


def _serialize_transcript_messages(
    messages: list[ChatMessageRecord], db: Session, user_id: str,
) -> list[ChatSessionMessageResponse]:
    document_ids = {
        record["document_id"] for message in messages
        for group in _transcript_evidence_groups(message.payload_json)
        for record in group["evidence_records"]
        if isinstance(record, dict) and isinstance(record.get("document_id"), str)
        and record.get("page") == 1
    }
    text_papers = owned_historical_text_papers(db, document_ids, user_id)
    return [_serialize_message(message, text_papers=text_papers) for message in messages]


def _serialize_message(
    record: ChatMessageRecord, *, text_papers: set[str] | frozenset[str] = frozenset(),
) -> ChatSessionMessageResponse:
    """Convert a repository message row into the API detail payload."""

    payload_json: Dict[str, Any] | List[Any] | None = None
    if isinstance(record.payload_json, dict):
        payload_json = {
            key: value
            for key, value in record.payload_json.items()
            if not (
                key in _FLOW_TRANSCRIPT_INTERNAL_PAYLOAD_KEYS
                or key == _EXECUTE_FLOW_RUNTIME_STATE_KEY
                or key == _CHAT_ROUTE_PAYLOAD_KEY
            )
        }
        if notices := _history_table_notices(_preferred_flow_replay_events(record), include_record_keys=True):
            payload_json["set_aside_notices"] = notices
        if handoff := _history_curation_handoff(_preferred_flow_replay_events(record)):
            payload_json["curation_handoff"] = handoff
    elif isinstance(record.payload_json, list):
        payload_json = list(record.payload_json)

    payload_json = with_fragment_search_texts(payload_json)
    for group in _transcript_evidence_groups(payload_json):
        for index, evidence in enumerate(group["evidence_records"]):
            if not isinstance(evidence, dict):
                continue
            document_id = evidence.get("document_id")
            if isinstance(document_id, str) and document_id in text_papers:
                served = display_evidence_record(evidence, document_id)
                if has_historical_page_one(evidence, document_id):
                    served = {**served, "historical_page_suppressed": True}
                group["evidence_records"][index] = served

    return ChatSessionMessageResponse(
        message_id=str(record.message_id),
        session_id=record.session_id,
        chat_kind=record.chat_kind,
        turn_id=record.turn_id,
        role=record.role,
        message_type=record.message_type,
        content=record.content,
        payload_json=payload_json,
        trace_id=record.trace_id,
        created_at=record.created_at,
    )


def _resolve_session_create_active_document(
    *,
    repository: ChatHistoryRepository,
    user_id: str,
) -> tuple[UUID | None, ActiveDocument | None]:
    """Resolve the loaded chat document into a durable, user-visible session reference."""

    active_document_payload = document_state.get_document(user_id)
    if not isinstance(active_document_payload, dict):
        return None, None

    raw_document_id = str(active_document_payload.get("id") or "").strip()
    if not raw_document_id:
        return None, None

    try:
        active_document_id = UUID(raw_document_id)
    except ValueError:
        logger.warning(
            "Ignoring invalid active document id while creating durable chat session",
            extra={"user_id": user_id, "document_id": raw_document_id},
        )
        return None, None

    visible_document_id = repository.get_visible_document_id(
        document_id=active_document_id,
        user_auth_sub=user_id,
    )
    if visible_document_id is None:
        logger.warning(
            "Ignoring unavailable active document while creating durable chat session",
            extra={"user_id": user_id, "document_id": str(active_document_id)},
        )
        return None, None

    return visible_document_id, _build_active_document(active_document_payload)


async def _load_session_active_document(
    *,
    user_id: str,
    active_document_id: UUID | None,
) -> ActiveDocument | None:
    """Hydrate active document metadata for durable session detail."""

    if active_document_id is None:
        return None

    try:
        document_detail = await get_document(user_id, str(active_document_id), include_chunks=False)
    except HTTPException as exc:
        if exc.status_code in {403, 404}:
            logger.warning(
                "Active document %s is no longer available for chat session resume",
                active_document_id,
                extra={"user_id": user_id, "document_id": str(active_document_id)},
            )
            return None
        raise
    except ValueError as exc:
        if str(exc) == f"Document {active_document_id} not found":
            logger.warning(
                "Active document %s is no longer available for chat session resume",
                active_document_id,
                extra={"user_id": user_id, "document_id": str(active_document_id)},
            )
            return None
        raise

    document_payload = document_detail.get("document")
    if not isinstance(document_payload, dict):
        return None
    return _build_active_document(document_payload)


def _rollback_and_raise(
    db: Session,
    *,
    status_code: int,
    detail: str,
    exc: Exception,
    log_message: str | None = None,
    level: int = logging.ERROR,
) -> NoReturn:
    """Rollback the current transaction and raise an HTTP exception."""

    db.rollback()
    if log_message is not None:
        log_exception(logger, message=log_message, exc=exc, level=level)
    raise HTTPException(status_code=status_code, detail=detail) from exc


def _stream_error_details(
    *,
    error: str,
    exc: Exception,
    message: str | None = None,
) -> Dict[str, str]:
    details = {
        "error": error,
        "context": type(exc).__name__,
    }
    if message is not None:
        details["message"] = message
    return details


def _stream_event_payload(
    event_type: str,
    *,
    session_id: str,
    turn_id: str,
    trace_id: Optional[str] = None,
    **payload: Any,
) -> Dict[str, Any]:
    """Build one SSE payload with consistent stream/session identifiers."""

    event_payload: Dict[str, Any] = {
        "type": event_type,
        "session_id": session_id,
        "turn_id": turn_id,
    }
    if trace_id:
        event_payload["trace_id"] = trace_id
    event_payload.update(payload)
    return event_payload


def _stream_event_sse(event_payload: Dict[str, Any]) -> str:
    """Serialize one SSE payload, with read-time search text on table-row evidence."""

    return f"data: {json.dumps(with_fragment_search_texts(event_payload), default=str)}\n\n"


def _build_terminal_turn_event(
    event_type: str,
    *,
    session_id: str,
    turn_id: str,
    trace_id: Optional[str] = None,
    message: Optional[str] = None,
    error_type: Optional[str] = None,
    assistant_rescue_allowed: Optional[bool] = None,
) -> Dict[str, Any]:
    """Build one closed terminal stream event."""

    payload = _stream_event_payload(
        event_type,
        session_id=session_id,
        turn_id=turn_id,
        trace_id=trace_id,
    )
    if message:
        payload["message"] = message
    if error_type:
        payload["error_type"] = error_type
    if assistant_rescue_allowed is not None:
        payload["assistant_rescue_allowed"] = assistant_rescue_allowed
    return payload


def _chat_route_payload(route: ResolvedChatRoute) -> Dict[str, Any]:
    route_payload: Dict[str, Any] = {"mode": route.mode}
    if route.target_id is not None:
        route_payload["target_id"] = route.target_id
    if route.target_display_name is not None:
        route_payload["target_display_name"] = route.target_display_name
    if route.flow_run_id is not None:
        route_payload["flow_run_id"] = route.flow_run_id
    if route.execution_receipt is not None:
        route_payload["execution_receipt"] = route.execution_receipt
    return {_CHAT_ROUTE_PAYLOAD_KEY: route_payload}


def _chat_route_from_payload(
    payload_json: Dict[str, Any] | List[Any] | None,
) -> ResolvedChatRoute:
    """Read the required route identity from a durable ordinary-chat user row."""

    route_payload = (
        payload_json.get(_CHAT_ROUTE_PAYLOAD_KEY)
        if isinstance(payload_json, dict)
        else None
    )
    if not isinstance(route_payload, dict):
        raise ValueError("Durable chat turn is missing its resolved route identity")

    mode = str(route_payload.get("mode") or "").strip()
    if mode not in {"automatic", "agent", "flow"}:
        raise ValueError("Durable chat turn has an invalid resolved route mode")
    target_id = str(route_payload.get("target_id") or "").strip() or None
    target_display_name = (
        str(route_payload.get("target_display_name") or "").strip() or None
    )
    flow_run_id = str(route_payload.get("flow_run_id") or "").strip() or None
    if mode == "automatic" and (target_id is not None or flow_run_id is not None):
        raise ValueError("Automatic chat route cannot contain a target identity")
    if mode == "agent" and (target_id is None or flow_run_id is not None):
        raise ValueError("Agent chat route requires exactly one agent identity")
    if mode == "flow" and (target_id is None or flow_run_id is None):
        raise ValueError("Flow chat route requires a flow and flow-run identity")
    execution_receipt = route_payload.get("execution_receipt")
    if mode == "agent" and (target_id or "").startswith("ca_"):
        from src.schemas.agent_execution_revision import AgentExecutionReceipt

        receipt = AgentExecutionReceipt.model_validate(execution_receipt)
        if receipt.agent_key != target_id:
            raise ValueError("Durable chat turn has a mismatched executable identity")
        execution_receipt = receipt.model_dump(mode="json")
    elif execution_receipt is not None:
        raise ValueError("Only custom agent chat routes accept executable receipts")
    return ResolvedChatRoute(
        mode=cast(Literal["automatic", "agent", "flow"], mode),
        target_id=target_id,
        target_display_name=target_display_name,
        flow_run_id=flow_run_id,
        execution_receipt=execution_receipt,
    )


def _route_from_preference(state: ChatRoutePreferenceState) -> ResolvedChatRoute:
    if state.mode == "automatic":
        return ResolvedChatRoute(mode="automatic")
    if state.target is None:
        _raise_unavailable_chat_route(state)
    target_id = state.target.id
    return ResolvedChatRoute(
        mode=state.mode,
        target_id=target_id,
        target_display_name=state.target.display_name,
        flow_run_id=str(uuid.uuid4()) if state.mode == "flow" else None,
    )


def _new_chat_route(
    *,
    repository: ChatHistoryRepository,
    db: Session,
    session_id: str,
    user_id: str,
    db_user_id: int,
    active_groups: Sequence[str],
) -> ResolvedChatRoute:
    if repository.has_message_type(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        message_type=FLOW_SUMMARY_MESSAGE_TYPE,
    ):
        logger.info(
            "Routing chat turn via automatic supervisor because session %s has an explicit flow run",
            session_id,
            extra={"session_id": session_id, "user_id": user_id},
        )
        return ResolvedChatRoute(mode="automatic")

    route = _route_from_preference(
        get_chat_route_preference(
            db,
            user_id=db_user_id,
            active_group_ids=active_groups,
        )
    )
    if route.mode == "agent" and (route.target_id or "").startswith("ca_"):
        from src.lib.agent_studio.execution_revision_service import current_execution_receipt

        receipt = current_execution_receipt(
            db, route.target_id or "", db_user_id, active_group_ids=list(active_groups),
        )
        route = replace(route, execution_receipt=receipt.model_dump(mode="json"))
    return route


def _authorize_chat_route(
    *,
    db: Session,
    db_user_id: int,
    active_groups: Sequence[str],
    route: ResolvedChatRoute,
) -> ResolvedChatRoute:
    if route.mode == "agent" and (route.target_id or "").startswith("ca_"):
        from src.lib.agent_studio.execution_revision_service import authorize_execution_receipt

        receipt = authorize_execution_receipt(
            db, route.execution_receipt, db_user_id, active_group_ids=list(active_groups),
        )
        if receipt.agent_key != route.target_id:
            raise ValueError("Durable chat turn has a mismatched executable identity")
        return route
    flow_id: UUID | None = None
    if route.mode == "flow":
        try:
            flow_id = UUID(route.target_id or "")
        except ValueError as exc:
            raise ValueError("Durable chat turn has an invalid flow identity") from exc
    state = resolve_chat_route_selection(
        db,
        user_id=db_user_id,
        active_group_ids=active_groups,
        mode=route.mode,
        agent_id=route.target_id if route.mode == "agent" else None,
        flow_id=flow_id,
        target_public_id=route.target_id,
        target_display_name=route.target_display_name,
    )
    if not state.available:
        _raise_unavailable_chat_route(state)
    return route


def _raise_unavailable_chat_route(state: ChatRoutePreferenceState) -> NoReturn:
    target_kind = state.mode if state.mode in {"agent", "flow"} else "selection"
    display_name = state.target.display_name if state.target is not None else "selection"
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            f"Your preferred chat {target_kind} '{display_name}' is no longer available. "
            "Choose another chat route in Tools and retry."
        ),
    )


async def _run_resolved_chat_route(
    *,
    route: ResolvedChatRoute,
    outcome: FlowRunOutcome,
    db: Session,
    db_user_id: int,
    context_messages: List[Dict[str, Any]],
    user_id: str,
    session_id: str,
    turn_id: str,
    document_id: Optional[str],
    document_name: Optional[str],
    active_groups: List[str],
    supervisor_model: Optional[str],
    specialist_model: Optional[str],
    supervisor_temperature: Optional[float],
    specialist_temperature: Optional[float],
    supervisor_reasoning: Optional[str],
    specialist_reasoning: Optional[str],
    inspection_context: PreferredFlowInspectionContext | None = None,
):
    """Yield the shared chat event contract from the turn's pinned executor."""

    if route.mode == "flow":
        try:
            flow = db.get(CurationFlow, UUID(route.target_id or ""))
            if flow is None:
                raise RuntimeError("Authorized preferred flow disappeared before execution")
            agents_used: List[str] = []
            flow_stream = execute_flow(
                flow=flow,
                user_id=user_id,
                session_id=session_id,
                db_user_id=db_user_id,
                document_id=document_id,
                document_name=document_name,
                user_query=context_messages[-1]["content"],
                active_groups=active_groups,
                flow_run_id=route.flow_run_id,
                cost_run_id=turn_id,
                chat_route_mode=route.mode,
                chat_route_target_id=route.target_id,
                inspection_context=inspection_context,
                on_file_queued=outcome.retain_queued_file,
            )
        except Exception as exc:
            # Preserve the original exception for response classification. The
            # streaming handler owns capture; non-stream chat has its HTTP owner.
            setattr(exc, "_preferred_flow_setup_failed", True)
            raise
        try:
            async for event in flow_stream:
                event_type = str(event.get("type") or "")
                event_data = event.get("data", {}) or {}
                flat_event = {"type": event_type, **event_data}
                if "details" in event:
                    flat_event["details"] = event["details"]
                outcome.observe(flat_event)
                if event_type == "RUN_FINISHED":
                    agents_used.extend(
                        str(name)
                        for name in (event_data.get("agents_used") or [])
                        if name
                    )
                    continue
                if event_type == "FLOW_FINISHED":
                    for ref in event_data.get("extraction_result_refs") or []:
                        if not isinstance(ref, dict):
                            continue
                        yield {
                            "type": INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
                            "details": {
                                "extraction_result_id": ref.get("extraction_result_id"),
                                "result_ref": ref.get("result_ref"),
                                "agent_key": ref.get("agent_key"),
                            },
                            "internal": dict(ref),
                        }
                if event_type in {
                    # Flow prose is selected at completion and published only
                    # after persistence, not appended from provisional chunks.
                    "TEXT_MESSAGE_START",
                    "TEXT_MESSAGE_CONTENT",
                    "TEXT_MESSAGE_END",
                    "CHAT_OUTPUT_READY",
                    "FILE_READY",
                    "CURATION_HANDOFF_READY",
                    "RUN_ERROR",
                    "FLOW_FINISHED",
                }:
                    continue
                yield event
        finally:
            await flow_stream.aclose()

        from src.lib.flows.outcome import REVIEW_STOP_STATUSES
        if outcome.status in REVIEW_STOP_STATUSES:
            response = f"Flow review did not complete: {outcome.stop_reason}"
            yield {"type": "RUN_FINISHED", "data": {
                "response": response, "response_length": len(response),
                "agents_used": agents_used, "flow_status": outcome.status,
            }}
            return
        if outcome.status != "completed":
            if not outcome.failure_already_reported:
                report_runtime_exception(
                    outcome.terminal_failure_exception(),
                    component="preferred_flow_chat_stream",
                    operation="terminal_outcome_failed",
                    tags={
                        "ai_curation.flow.id_hash": hash_sentry_identifier(flow.id),
                        "flow_failure_type": outcome.failure_type,
                        "phase": outcome.failure_phase or "flow_finalization",
                        "provider": outcome.failure_provider,
                        "tool_name": outcome.failure_tool,
                    },
                    context={
                        "session_id": session_id,
                        "turn_id": turn_id,
                        "flow_id": str(flow.id),
                        "flow_run_id": route.flow_run_id,
                        "document_id": document_id,
                    },
                )
            failure_reason = outcome.failure_reason or "Flow execution did not complete."
            yield {
                "type": "RUN_ERROR",
                "data": {
                    "message": failure_reason,
                    "error_type": outcome.failure_type or "PreferredFlowFailed",
                    "failure_category": outcome.failure_category,
                    "provider": outcome.failure_provider,
                },
            }
            return
        response = outcome.final_user_visible_text or (
            f"Flow '{flow.name}' completed. Review the generated results above."
        )
        yield {
            "type": "RUN_FINISHED",
            "data": {
                "response": response,
                "response_length": len(response),
                "agents_used": agents_used,
                # Records the run's review set aside, when there are any (ALL-1561).
                **({"set_aside": outcome.set_aside} if outcome.set_aside else {}),
            },
        }
        return

    runtime_agent = None
    if route.mode == "agent":
        if (route.target_id or "").startswith("ca_") and route.execution_receipt is None:
            raise ValueError("Custom agent chat requires a durable executable receipt")
        # Custom agents execute their saved model configuration. Chat-wide
        # specialist overrides apply only to system agents, never saved heads.
        model_overrides = {} if (route.target_id or "").startswith("ca_") else {
            "model_id_override": specialist_model,
            "model_temperature_override": specialist_temperature,
            "model_reasoning_override": specialist_reasoning,
        }
        runtime_agent = get_agent_by_id(
            route.target_id or "",
            db_user_id=db_user_id,
            document_id=document_id,
            user_id=user_id,
            document_name=document_name,
            active_groups=active_groups,
            authenticated_groups=active_groups,
            **({"execution_receipt": route.execution_receipt,
                "execution_revision_id": route.execution_receipt["agent_revision_id"]}
               if route.execution_receipt is not None else {}),
            **model_overrides,
        )

    agent_stream = run_agent_streamed(
        context_messages=context_messages,
        user_id=user_id,
        session_id=session_id,
        turn_id=turn_id,
        document_id=document_id,
        document_name=document_name,
        active_groups=active_groups,
        supervisor_model=supervisor_model,
        specialist_model=specialist_model,
        supervisor_temperature=supervisor_temperature,
        specialist_temperature=specialist_temperature,
        supervisor_reasoning=supervisor_reasoning,
        specialist_reasoning=specialist_reasoning,
        agent=runtime_agent,
        sentry_workflow=("preferred_agent_chat" if runtime_agent is not None else None),
        sentry_span_data=(
            {"ai_curation.agent.id": route.target_id}
            if runtime_agent is not None
            else None
        ),
        chat_route_mode=route.mode,
        chat_route_target_id=route.target_id,
        inline_chat_persistence=True,
    )
    try:
        async for event in agent_stream:
            yield event
    finally:
        await agent_stream.aclose()


def _prepare_chat_stream_turn(
    *,
    repository: ChatHistoryRepository,
    db: Session,
    session_id: str,
    user_id: str,
    user_message: str,
    requested_turn_id: Optional[str],
    active_document_id: UUID | None,
    db_user_id: int,
    active_groups: Sequence[str],
) -> PreparedChatStreamTurn:
    """Persist the user turn and pin its currently authorized executor identity."""

    turn_id = requested_turn_id or uuid.uuid4().hex
    effective_user_message = user_message

    session_record = repository.get_or_create_session(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
        active_document_id=active_document_id,
    )

    existing_user_turn = (
        repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="user",
        )
        if requested_turn_id
        else None
    )
    if existing_user_turn is not None:
        effective_user_message = existing_user_turn.content
        replay_assistant_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="assistant",
        )
        if replay_assistant_turn is not None:
            db.commit()
            logger.info(
                "Returning durable replay for streaming chat turn %s",
                turn_id,
                extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
            )
            return PreparedChatStreamTurn(
                turn_id=turn_id,
                effective_user_message=effective_user_message,
                route=None,
                user_turn_created=False,
                replay_assistant_turn=replay_assistant_turn,
            )

    resolved_reading = resolve_session_reading(
        db,
        session=session_record,
        document_id=active_document_id,
        user_auth_sub=user_id,
    )
    if resolved_reading.is_empty_selection:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=EMPTY_READING_SELECTION_ERROR_DETAIL,
        )
    scope_pending_supplements = None
    if active_document_id is not None:
        from src.lib.document_files.pending_supplements import pending_supplements_for_document

        scope_pending_supplements = tuple(pending_supplements_for_document(db, active_document_id))

    if existing_user_turn is None:
        route = _new_chat_route(
            repository=repository,
            db=db,
            session_id=session_id,
            user_id=user_id,
            db_user_id=db_user_id,
            active_groups=active_groups,
        )
        user_turn = repository.append_message(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="user",
            content=user_message,
            turn_id=turn_id,
            payload_json=_chat_route_payload(route),
        )
    else:
        user_turn = AppendMessageResult(message=existing_user_turn, created=False)
    db.commit()

    replay_assistant_turn: ChatMessageRecord | None = None
    if not user_turn.created:
        effective_user_message = user_turn.message.content
        replay_assistant_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="assistant",
        )
        if replay_assistant_turn is not None:
            logger.info(
                "Returning durable replay for streaming chat turn %s",
                turn_id,
                extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
            )
            return PreparedChatStreamTurn(
                turn_id=turn_id,
                effective_user_message=effective_user_message,
                route=None,
                user_turn_created=user_turn.created,
                replay_assistant_turn=replay_assistant_turn,
            )

        logger.info(
            "Retrying incomplete streaming chat turn %s after prior request ended",
            turn_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
        )
        if effective_user_message != user_message:
            logger.info(
                "Reusing stored user content for retried streaming turn %s",
                turn_id,
                extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
            )

    route = _chat_route_from_payload(user_turn.message.payload_json)

    route = _authorize_chat_route(
        db=db,
        db_user_id=db_user_id,
        active_groups=active_groups,
        route=route,
    )

    return PreparedChatStreamTurn(
        turn_id=turn_id,
        effective_user_message=effective_user_message,
        route=route,
        user_turn_created=user_turn.created,
        reading_scope=resolved_reading.scope,
        pending_supplements=scope_pending_supplements,
    )


def _persist_completed_chat_stream_turn(
    *,
    session_id: str,
    user_id: str,
    turn_id: str,
    user_message: str,
    assistant_message: str,
    trace_id: Optional[str],
    extraction_candidates: List[ExtractionEnvelopeCandidate],
    persisted_extraction_refs: Sequence[PersistedExtractionResultRef] | None = None,
    document_id: Optional[str],
    flow_terminal_events: Sequence[Dict[str, Any]] | None = None,
    validation_review: Dict[str, Any] | None = None,
    evidence_records: Sequence[Dict[str, Any]] | None = None,
    evidence_curation_metadata: Dict[str, Any] | None = None,
    pending_supplements: Sequence[Any] | None = None,
    failure_message: str | None = None,
    failure_state: str = "turn_failed",
) -> ChatMessageRecord:
    """Persist an assistant outcome and link existing extraction without revalidation."""

    completion_db = SessionLocal()
    try:
        repository = _get_chat_history_repository(completion_db)
        session = repository.get_session(
            session_id=session_id,
            user_auth_sub=user_id,
        )
        if session is None:
            raise ChatHistorySessionNotFoundError("Chat session not found")

        if failure_message:
            # Only already durable results from this owner's session may be recovered.
            # Do not materialize in-memory candidates or rerun scientific validation.
            if extraction_candidates:
                raise ValueError("Partial recovery requires durable extraction references only")
            if failure_state not in {"turn_failed", "turn_interrupted"}:
                raise ValueError("Unsupported failed-turn state")
            ids = {UUID(str(ref.extraction_result_id)) for ref in (persisted_extraction_refs or [])}
            owned = completion_db.execute(
                select(CurationExtractionResultRecordModel.id).where(
                    CurationExtractionResultRecordModel.id.in_(ids),
                    CurationExtractionResultRecordModel.user_id == user_id,
                    CurationExtractionResultRecordModel.origin_session_id == session_id,
                )
            ).scalars().all()
            if set(owned) != ids:
                raise ValueError("Partial recovery references are missing or not owned by this session")

        existing_assistant_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=turn_id,
            role="assistant",
        )
        if existing_assistant_turn is not None:
            _link_persisted_extraction_results_to_chat_turn(
                refs=persisted_extraction_refs or [],
                session_id=session_id,
                turn_id=turn_id,
                trace_id=trace_id,
                assistant_message_id=str(existing_assistant_turn.message_id),
                db=completion_db,
            )
            completion_db.commit()
            return existing_assistant_turn

        _persist_extraction_candidates(
            candidates=extraction_candidates,
            document_id=document_id,
            user_id=user_id,
            session_id=session_id,
            trace_id=trace_id,
            source_kind=CurationExtractionSourceKind.CHAT,
            pending_supplements=pending_supplements,
            db=completion_db,
        )
        completion_db.commit()

        try:
            _append_preferred_flow_transcript_rows(
                repository=repository,
                session_id=session_id,
                user_id=user_id,
                turn_id=turn_id,
                trace_id=trace_id,
                flow_terminal_events=flow_terminal_events or [],
            )
            assistant_turn = repository.append_message(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                role="assistant",
                content=assistant_message,
                turn_id=turn_id,
                trace_id=trace_id,
                payload_json=_build_assistant_turn_payload(
                    flow_terminal_events=flow_terminal_events,
                    validation_review=validation_review,
                    evidence_records=evidence_records,
                    evidence_curation_metadata=evidence_curation_metadata,
                    failure_message=failure_message,
                    failure_state=failure_state,
                ),
            )
            _link_persisted_extraction_results_to_chat_turn(
                refs=persisted_extraction_refs or [],
                session_id=session_id,
                turn_id=turn_id,
                trace_id=trace_id,
                assistant_message_id=str(assistant_turn.message.message_id),
                db=completion_db,
            )
            completion_db.commit()
        except Exception as exc:
            completion_db.rollback()
            raise ChatStreamAssistantSaveFailedError(
                "Failed to persist stream assistant turn"
            ) from exc

        return assistant_turn.message
    except ChatHistorySessionNotFoundError:
        completion_db.rollback()
        raise
    except ChatStreamAssistantSaveFailedError:
        raise
    except Exception:
        completion_db.rollback()
        raise
    finally:
        completion_db.close()


def _append_preferred_flow_transcript_rows(
    *,
    repository: ChatHistoryRepository,
    session_id: str,
    user_id: str,
    turn_id: str,
    trace_id: str | None,
    flow_terminal_events: Sequence[Dict[str, Any]],
) -> None:
    """Persist first-class typed outputs from the canonical flow outcome."""

    for event in flow_terminal_events:
        transcript_values = flow_typed_output_transcript_values(event)
        if transcript_values is None:
            continue
        content, message_type, payload_json = transcript_values
        repository.append_message(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="flow",
            content=content,
            message_type=message_type,
            turn_id=turn_id,
            payload_json=payload_json,
            trace_id=trace_id,
        )


def _preferred_flow_replay_events(
    assistant_turn: ChatMessageRecord,
) -> List[Dict[str, Any]]:
    """Read canonical preferred-flow terminal events from an assistant row."""

    payload = assistant_turn.payload_json
    if not isinstance(payload, dict):
        return []
    raw_events = payload.get(_FLOW_TRANSCRIPT_REPLAY_TERMINAL_EVENTS_KEY)
    if not isinstance(raw_events, list):
        return []
    return [
        dict(event)
        for event in raw_events
        if isinstance(event, dict) and isinstance(event.get("type"), str)
    ]


def _canonical_preferred_flow_result_ref(value: Any) -> str | None:
    """Return one canonical persisted extraction ref, rejecting other shapes."""

    text = str(value or "").strip()
    if not text.startswith("extraction-result:"):
        return None
    try:
        result_id = UUID(text.removeprefix("extraction-result:"))
    except ValueError:
        return None
    return f"extraction-result:{result_id}"


def _preferred_flow_inspection_context(
    *,
    repository: ChatHistoryRepository,
    session_id: str,
    user_id: str,
    flow_id: str,
    document_id: str | None,
) -> PreferredFlowInspectionContext | None:
    """Derive the newest same-flow refs from server-owned assistant events."""

    normalized_flow_id = str(UUID(flow_id))
    normalized_document_id = str(document_id or "").strip() or None
    messages = repository.list_recent_messages(
        session_id=session_id,
        user_auth_sub=user_id,
        chat_kind=ASSISTANT_CHAT_KIND,
    )
    for message in reversed(messages):
        if message.role != "assistant":
            continue
        for event in reversed(_preferred_flow_replay_events(message)):
            if event.get("type") != "FLOW_FINISHED":
                continue
            if event.get("status") != "completed":
                continue
            try:
                event_flow_id = str(UUID(str(event.get("flow_id") or "")))
            except ValueError:
                continue
            if event_flow_id != normalized_flow_id:
                continue
            event_document_id = str(event.get("document_id") or "").strip() or None
            if event_document_id != normalized_document_id:
                return None

            refs: list[str] = []
            for value in event.get("extraction_result_refs") or []:
                if not isinstance(value, Mapping):
                    continue
                result_ref = _canonical_preferred_flow_result_ref(
                    value.get("result_ref")
                )
                if result_ref is not None and result_ref not in refs:
                    refs.append(result_ref)
            flow_run_id = str(event.get("flow_run_id") or "").strip()
            if refs and flow_run_id:
                return PreferredFlowInspectionContext(
                    flow_id=normalized_flow_id,
                    flow_run_id=flow_run_id,
                    document_id=normalized_document_id,
                    result_refs=tuple(refs),
                )
            if event.get("completion_mode") != "inspection_only":
                return None
    return None


__all__ = [name for name in globals() if not name.startswith("__")]
