"""Request, response, and durable turn models for chat endpoints."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Literal, Optional

from pydantic import BaseModel, Field, model_validator

from ..lib.chat_history_repository import ChatMessageRecord
from ..lib.document_files.readable import ReadingScope, SelectedFilesScope


class LoadDocumentRequest(BaseModel):
    """Request payload when selecting a document for chat."""
    document_id: str
    intent_owner: Optional[str] = None
    intent_generation: Optional[int] = Field(default=None, ge=1)

    @model_validator(mode="after")
    def validate_latest_intent(self) -> "LoadDocumentRequest":
        if (self.intent_owner is None) != (self.intent_generation is None):
            raise ValueError("intent_owner and intent_generation must be provided together")
        return self


class ActiveDocument(BaseModel):
    """Details for the currently active document in chat."""
    id: str
    filename: Optional[str] = None
    chunk_count: Optional[int] = None
    vector_count: Optional[int] = None
    metadata: Optional[Dict[str, Any]] = None


class DocumentStatusResponse(BaseModel):
    """Response model describing current chat document selection."""
    active: bool
    document: Optional[ActiveDocument] = None
    message: Optional[str] = None


class ChatMessage(BaseModel):
    """Request model for chat messages.

    Supports advanced OpenAI Agents SDK features:
    - Per-agent model selection (supervisor vs specialists)
    - Temperature control for response determinism
    - Reasoning effort for models that support reasoning (extended thinking)
    - Conversation history for multi-turn context
    """
    message: str
    session_id: Optional[str] = None
    turn_id: Optional[str] = None
    model: Optional[str] = None
    specialist_model: Optional[str] = None

    # Temperature settings (0.0=deterministic, 1.0=creative)
    supervisor_temperature: Optional[float] = None
    specialist_temperature: Optional[float] = None

    # Reasoning effort; each model's catalog entry lists the levels it accepts.
    # Only applies to models that support reasoning
    supervisor_reasoning: Optional[str] = None
    specialist_reasoning: Optional[str] = None



class ChatResponse(BaseModel):
    """Response model for non-streaming chat."""
    response: str
    session_id: str
    validation_review: Optional[Dict[str, Any]] = None


class SessionResponse(BaseModel):
    """Response model for durable session creation."""
    session_id: str
    created_at: datetime
    updated_at: datetime
    title: Optional[str] = None
    active_document_id: Optional[str] = None
    active_document: Optional[ActiveDocument] = None
    reading_customized: bool = False
    reading_document_id: Optional[str] = None
    reading_file_ids: Optional[List[str]] = None


class CreateSessionRequest(BaseModel):
    """Request payload for durable session creation."""

    chat_kind: Literal["assistant_chat", "agent_studio"]


class ChatSessionSummaryResponse(BaseModel):
    """Compact session payload for history browsing and mutations."""

    session_id: str
    chat_kind: str
    title: Optional[str] = None
    active_document_id: Optional[str] = None
    reading_customized: bool = False
    reading_document_id: Optional[str] = None
    reading_file_ids: Optional[List[str]] = None
    created_at: datetime
    updated_at: datetime
    last_message_at: Optional[datetime] = None
    recent_activity_at: datetime


class ChatSessionListResponse(BaseModel):
    """Paginated durable history response."""

    chat_kind: str
    total_sessions: int
    limit: int
    query: Optional[str] = None
    document_id: Optional[str] = None
    next_cursor: Optional[str] = None
    sessions: List[ChatSessionSummaryResponse]


class ChatSessionMessageResponse(BaseModel):
    """Transcript row returned by durable session detail responses."""

    message_id: str
    session_id: str
    chat_kind: str
    turn_id: Optional[str] = None
    role: str
    message_type: str
    content: str
    payload_json: Optional[Dict[str, Any] | List[Any]] = None
    trace_id: Optional[str] = None
    created_at: datetime


class ChatSessionDetailResponse(BaseModel):
    """Durable session detail response for resume flows."""

    session: ChatSessionSummaryResponse
    active_document: Optional[ActiveDocument] = None
    messages: List[ChatSessionMessageResponse]
    message_limit: int
    next_message_cursor: Optional[str] = None


class ChatContextReportMessageResponse(BaseModel):
    """Per-message model-live replay size classification."""

    message_id: str
    role: str
    message_type: str
    content_chars: int
    payload_json_chars: int
    trace_id: Optional[str] = None
    model_live: bool
    model_live_source: Optional[str] = None
    payload_json_model_live: bool
    replay_content_chars: int


class ChatContextReportResponse(BaseModel):
    """Read-only size report for durable chat replay context."""

    session_id: str
    chat_kind: str
    message_count: int
    visible_content_chars: int
    payload_json_chars: int
    hidden_flow_memory_chars: int
    flow_memory_message_count: int
    trace_ids: List[str]
    messages: List[ChatContextReportMessageResponse]
    estimated_replay_tokens: int
    threshold: Optional[str] = None


class RenameSessionRequest(BaseModel):
    """Rename payload for one durable chat session."""

    title: str = Field(..., max_length=255)


class RenameSessionResponse(BaseModel):
    """Response payload for one renamed durable session."""

    session: ChatSessionSummaryResponse


class UpdateSessionReadingFilesRequest(BaseModel):
    """Update or reset the persisted Reading file selection for one chat session."""

    reading_file_ids: Optional[List[str]] = None
    reading_customized: Optional[bool] = None
    document_id: Optional[str] = None
    record_notice: bool = False

    @model_validator(mode="after")
    def validate_reading_selection_mode(self) -> "UpdateSessionReadingFilesRequest":
        if self.reading_customized is True and self.reading_file_ids is None:
            raise ValueError("reading_file_ids is required when reading_customized is true")
        if self.reading_customized is False and self.reading_file_ids is not None:
            raise ValueError(
                "reading_file_ids must be null or omitted when resetting reading_customized to false"
            )
        if self.reading_customized is None:
            self.reading_customized = self.reading_file_ids is not None
        return self


class UpdateSessionReadingFilesResponse(BaseModel):
    """Response payload for updating a session's persisted Reading file selection."""

    session: ChatSessionSummaryResponse
    notice_message: Optional[ChatSessionMessageResponse] = None


class BulkDeleteSessionsRequest(BaseModel):
    """Bulk soft-delete payload for durable chat sessions."""

    session_ids: List[str] = Field(..., min_length=1, max_length=100)


class BulkDeleteSessionsResponse(BaseModel):
    """Bulk soft-delete outcome for durable chat sessions."""

    requested_count: int
    deleted_count: int
    deleted_session_ids: List[str]


class ConversationStatusResponse(BaseModel):
    """Response model for conversation status."""
    is_active: bool
    conversation_id: Optional[str]
    memory_stats: Optional[Dict[str, Any]]
    message: str


class ConversationResetResponse(BaseModel):
    """Response model for conversation reset."""
    success: bool
    message: str
    memory_stats: Optional[Dict[str, Any]]
    session_id: Optional[str] = None


class StopRequest(BaseModel):
    """Request model for stopping a chat stream."""
    session_id: str


class AssistantRescueRequest(BaseModel):
    """Payload used to backfill a durable assistant row; same-turn retries must match."""

    turn_id: str
    content: str
    trace_id: Optional[str] = None


class AssistantRescueResponse(BaseModel):
    """Outcome of an assistant-rescue write."""

    session_id: str
    turn_id: str
    created: bool
    trace_id: Optional[str] = None



@dataclass(frozen=True)
class ResolvedChatRoute:
    """Authorized executor identity pinned to one durable ordinary-chat turn."""

    mode: Literal["automatic", "agent", "flow"]
    target_id: str | None = None
    target_display_name: str | None = None
    flow_run_id: str | None = None
    execution_receipt: dict[str, Any] | None = None


@dataclass(frozen=True)
class PreparedChatStreamTurn:
    """Durable turn state; completed replays omit the unneeded execution route."""

    turn_id: str
    effective_user_message: str
    route: ResolvedChatRoute | None
    user_turn_created: bool
    replay_assistant_turn: ChatMessageRecord | None = None
    reading_scope: ReadingScope | SelectedFilesScope = ReadingScope.ALL_READY_FILES
    pending_supplements: tuple[Any, ...] | None = None


@dataclass(frozen=True)
class PreparedExecuteFlowTurn:
    """Durable execute-flow state prepared before the flow runner starts."""

    turn_id: str
    flow_run_id: str
    effective_user_message: str
    replay_events: List[Dict[str, Any]]
    replay_assistant_message: str | None = None
    resume_trace_id: str | None = None
    reading_scope: ReadingScope | SelectedFilesScope = ReadingScope.ALL_READY_FILES
    pending_supplements: tuple[Any, ...] | None = None


@dataclass(frozen=True)
class ExecuteFlowTranscriptRow:
    """One durable transcript row captured from execute-flow output."""

    content: str
    message_type: str
    payload_json: Dict[str, Any] | List[Any] | None = None
    trace_id: str | None = None
    created_at: datetime | None = None


class ChatStreamAssistantSaveFailedError(RuntimeError):
    """Raised when a completed stream only needs the assistant row to be rescued."""



__all__ = [name for name in globals() if not name.startswith("__")]
