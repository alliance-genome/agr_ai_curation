"""Repository helpers for durable chat session and message persistence."""

from __future__ import annotations

import base64
import binascii
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Sequence
from uuid import UUID

from sqlalchemy import REAL, and_, cast, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.models.sql.chat_message import ChatMessage as ChatMessageModel
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_LIBRARY,
    PDFDocument as PDFDocumentModel,
)
from src.models.sql.chat_session import ChatSession as ChatSessionModel
from src.models.sql.user import User as UserModel
from src.lib.openai_agents.config import (
    get_chat_message_page_size_max,
    get_chat_recent_message_scan_size_max,
    get_chat_session_page_size_max,
)
from src.lib.persistence_sanitization import (
    sanitize_persisted_json_value,
    sanitize_persisted_text,
)


ASSISTANT_CHAT_KIND = "assistant_chat"
AGENT_STUDIO_CHAT_KIND = "agent_studio"
BENCHMARK_ASSISTANT_CHAT_KIND = "benchmark_assistant"
ALL_CHAT_KINDS_SENTINEL = "all"
# Env-configurable (defaults unchanged); see config.py getters and .env.example:
#   CHAT_SESSION_PAGE_SIZE_MAX, CHAT_MESSAGE_PAGE_SIZE_MAX,
#   CHAT_RECENT_MESSAGE_SCAN_SIZE_MAX.
MAX_SESSION_PAGE_SIZE = get_chat_session_page_size_max()
MAX_MESSAGE_PAGE_SIZE = get_chat_message_page_size_max()
MAX_RECENT_MESSAGE_SCAN_SIZE = get_chat_recent_message_scan_size_max()
TURN_ID_UNIQUE_CONSTRAINTS = (
    "uq_chat_messages_user_turn",
    "uq_chat_messages_assistant_turn",
)
IDEMPOTENT_TURN_ROLES = {"user", "assistant"}
VALID_CHAT_ROLES = {"user", "assistant", "flow"}
VALID_CHAT_KINDS = {
    ASSISTANT_CHAT_KIND,
    AGENT_STUDIO_CHAT_KIND,
    BENCHMARK_ASSISTANT_CHAT_KIND,
}
_UNSET = object()
logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatSessionCursor:
    """Keyset cursor for descending recent-activity session pagination."""

    recent_activity_at: datetime
    session_id: str
    relevance: float | None = None
    position: int = 0


@dataclass(frozen=True)
class ChatMessageCursor:
    """Keyset cursor for ascending chat-message pagination."""

    created_at: datetime
    message_id: UUID


@dataclass(frozen=True)
class ChatSessionRecord:
    """Immutable session payload returned by the repository."""

    session_id: str
    user_auth_sub: str
    title: str | None
    generated_title: str | None
    active_document_id: UUID | None
    created_at: datetime
    updated_at: datetime
    last_message_at: datetime | None
    deleted_at: datetime | None
    chat_kind: str | None
    reading_customized: bool = False
    reading_document_id: UUID | None = None
    reading_file_ids: tuple[str, ...] | None = None

    @property
    def effective_title(self) -> str | None:
        return self.title or self.generated_title

    @property
    def recent_activity_at(self) -> datetime:
        return self.last_message_at or self.created_at


@dataclass(frozen=True)
class ChatMessageRecord:
    """Immutable message payload returned by the repository."""

    message_id: UUID
    session_id: str
    chat_kind: str
    turn_id: str | None
    role: str
    message_type: str
    content: str
    payload_json: dict[str, Any] | list[Any] | None
    trace_id: str | None
    created_at: datetime


@dataclass(frozen=True)
class ChatSessionPage:
    """Paginated session result set."""

    items: list[ChatSessionRecord]
    next_cursor: ChatSessionCursor | None
    item_cursors: list[ChatSessionCursor] | None = None


@dataclass(frozen=True)
class ChatMessagePage:
    """Paginated message result set."""

    items: list[ChatMessageRecord]
    next_cursor: ChatMessageCursor | None


@dataclass(frozen=True)
class ChatSessionDetail:
    """Session detail with the first or next transcript page."""

    session: ChatSessionRecord
    messages: list[ChatMessageRecord]
    next_message_cursor: ChatMessageCursor | None


@dataclass(frozen=True)
class AppendMessageResult:
    """Outcome of a durable transcript append."""

    message: ChatMessageRecord
    created: bool


class ChatHistorySessionNotFoundError(LookupError):
    """Raised when a session is missing, deleted, or not visible to the caller."""


def encode_chat_session_cursor(cursor: ChatSessionCursor | None) -> str | None:
    """Encode a repository session cursor as a stable URL-safe token."""

    if cursor is None:
        return None
    payload: dict[str, Any] = {
        "recent_activity_at": cursor.recent_activity_at.isoformat(),
        "session_id": cursor.session_id,
    }
    if cursor.relevance is not None:
        payload["relevance"] = cursor.relevance
    if cursor.position:
        payload["position"] = cursor.position
    raw_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")


def decode_chat_session_cursor(cursor: str | None) -> ChatSessionCursor | None:
    """Decode a repository session cursor or reject malformed input."""

    if cursor is None:
        return None
    normalized_cursor = cursor.strip()
    if not normalized_cursor:
        raise ValueError("session cursor cannot be blank")

    padding = "=" * (-len(normalized_cursor) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(f"{normalized_cursor}{padding}")
        payload = json.loads(decoded_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid session cursor")
        recent_activity_at = str(payload.get("recent_activity_at", "")).strip()
        session_id = str(payload.get("session_id", "")).strip()
        relevance_value = payload.get("relevance")
        position_value = payload.get("position", 0)
        if not recent_activity_at or not session_id:
            raise ValueError("Invalid session cursor")
        if relevance_value is not None and (
            isinstance(relevance_value, bool)
            or not isinstance(relevance_value, (int, float))
            or not math.isfinite(float(relevance_value))
        ):
            raise ValueError("Invalid session cursor")
        if (
            isinstance(position_value, bool)
            or not isinstance(position_value, int)
            or position_value < 0
        ):
            raise ValueError("Invalid session cursor")
        return ChatSessionCursor(
            recent_activity_at=datetime.fromisoformat(recent_activity_at),
            session_id=session_id,
            relevance=float(relevance_value) if relevance_value is not None else None,
            position=position_value,
        )
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("Invalid session cursor") from exc


def encode_chat_message_cursor(cursor: ChatMessageCursor | None) -> str | None:
    """Encode a repository message cursor as a stable URL-safe token."""

    if cursor is None:
        return None
    payload = {
        "created_at": cursor.created_at.isoformat(),
        "message_id": str(cursor.message_id),
    }
    raw_payload = json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw_payload).decode("ascii").rstrip("=")


def decode_chat_message_cursor(cursor: str | None) -> ChatMessageCursor | None:
    """Decode a repository message cursor or reject malformed input."""

    if cursor is None:
        return None
    normalized_cursor = cursor.strip()
    if not normalized_cursor:
        raise ValueError("message cursor cannot be blank")

    padding = "=" * (-len(normalized_cursor) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode(f"{normalized_cursor}{padding}")
        payload = json.loads(decoded_bytes.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("Invalid message cursor")
        created_at = str(payload.get("created_at", "")).strip()
        message_id = str(payload.get("message_id", "")).strip()
        if not created_at or not message_id:
            raise ValueError("Invalid message cursor")
        return ChatMessageCursor(
            created_at=datetime.fromisoformat(created_at),
            message_id=UUID(message_id),
        )
    except (ValueError, TypeError, binascii.Error) as exc:
        raise ValueError("Invalid message cursor") from exc


def _normalize_required_text(value: str, *, field_name: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} is required")
    return normalized


def _normalize_optional_text(value: str | None, *, field_name: str) -> str | None:
    if value is None:
        return None
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} cannot be blank")
    return normalized


def _normalize_chat_kind(value: str) -> str:
    normalized = _normalize_required_text(value, field_name="chat_kind")
    if normalized not in VALID_CHAT_KINDS:
        raise ValueError(f"chat_kind must be one of {sorted(VALID_CHAT_KINDS)}")
    return normalized


def _normalize_list_chat_kinds(value: str) -> tuple[str, ...]:
    normalized = _normalize_required_text(value, field_name="chat_kind")
    if normalized == ALL_CHAT_KINDS_SENTINEL:
        # The existing curation/Workshop browser must not absorb benchmark
        # assistance sessions. That surface selects its explicit kind.
        return (
            ASSISTANT_CHAT_KIND,
            AGENT_STUDIO_CHAT_KIND,
        )
    if normalized not in VALID_CHAT_KINDS:
        valid_kinds = sorted((*VALID_CHAT_KINDS, ALL_CHAT_KINDS_SENTINEL))
        raise ValueError(f"chat_kind must be one of {valid_kinds}")
    return (normalized,)


def _validate_page_size(limit: int, *, field_name: str, max_value: int) -> int:
    if limit < 1:
        raise ValueError(f"{field_name} must be greater than zero")
    if limit > max_value:
        raise ValueError(f"{field_name} must be less than or equal to {max_value}")
    return limit


def _resolve_session_reading_state(
    session: ChatSessionModel,
) -> tuple[bool, UUID | None, tuple[str, ...] | None]:
    raw_customized = bool(getattr(session, "reading_customized", False))
    raw_document_id = getattr(session, "reading_document_id", None)
    raw_file_ids = getattr(session, "reading_file_ids", None)
    if not raw_customized:
        return False, None, None
    normalized_file_ids = (
        tuple(str(file_id) for file_id in raw_file_ids)
        if isinstance(raw_file_ids, (list, tuple))
        else ()
    )
    return True, raw_document_id, normalized_file_ids


def _session_record(session: ChatSessionModel) -> ChatSessionRecord:
    reading_customized, reading_document_id, reading_file_ids = (
        _resolve_session_reading_state(session)
    )
    return ChatSessionRecord(
        session_id=session.session_id,
        user_auth_sub=session.user_auth_sub,
        title=session.title,
        generated_title=session.generated_title,
        active_document_id=session.active_document_id,
        created_at=session.created_at,
        updated_at=session.updated_at,
        last_message_at=session.last_message_at,
        deleted_at=session.deleted_at,
        chat_kind=_resolve_session_chat_kind(session),
        reading_customized=reading_customized,
        reading_document_id=reading_document_id,
        reading_file_ids=reading_file_ids,
    )


def _resolve_session_chat_kind(session: ChatSessionModel) -> str | None:
    # The class-level check detects a mapped column; the instance-level check covers
    # ad-hoc row payloads that set chat_kind outside the ORM mapping.
    if hasattr(type(session), "chat_kind"):
        raw_chat_kind = session.chat_kind
    else:
        raw_chat_kind = vars(session).get("chat_kind", _UNSET)
        if raw_chat_kind is _UNSET:
            return None
    if raw_chat_kind is None:
        return None
    normalized_chat_kind = str(getattr(raw_chat_kind, "value", raw_chat_kind)).strip()
    return normalized_chat_kind or None


def _message_record(message: ChatMessageModel) -> ChatMessageRecord:
    return ChatMessageRecord(
        message_id=message.message_id,
        session_id=message.session_id,
        chat_kind=message.chat_kind,
        turn_id=message.turn_id,
        role=message.role,
        message_type=message.message_type,
        content=message.content,
        payload_json=message.payload_json,
        trace_id=message.trace_id,
        created_at=message.created_at,
    )


def _is_duplicate_turn_integrity_error(error: IntegrityError) -> bool:
    error_text = f"{error}\n{error.orig}"
    return any(constraint_name in error_text for constraint_name in TURN_ID_UNIQUE_CONSTRAINTS)


class ChatHistoryRepository:
    """Single SQL read/write surface for durable chat history tables."""

    def __init__(self, db: Session):
        self._db = db

    def create_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        title: str | None = None,
        generated_title: str | None = None,
        active_document_id: UUID | None = None,
        created_at: datetime | None = None,
    ) -> ChatSessionRecord:
        """Insert one chat session and flush it without committing."""

        session = ChatSessionModel(
            session_id=_normalize_required_text(session_id, field_name="session_id"),
            user_auth_sub=_normalize_required_text(
                user_auth_sub,
                field_name="user_auth_sub",
            ),
            chat_kind=_normalize_chat_kind(chat_kind),
            title=_normalize_optional_text(title, field_name="title"),
            generated_title=_normalize_optional_text(
                generated_title,
                field_name="generated_title",
            ),
            active_document_id=active_document_id,
        )
        if created_at is not None:
            session.created_at = created_at
            session.updated_at = created_at

        self._db.add(session)
        self._db.flush()
        self._db.refresh(session)
        return _session_record(session)

    def get_visible_document_id(
        self,
        *,
        document_id: UUID,
        user_auth_sub: str,
    ) -> UUID | None:
        """Return one document UUID when it belongs to the authenticated user."""

        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        return self._db.scalar(
            select(PDFDocumentModel.id)
            .join(UserModel, UserModel.id == PDFDocumentModel.user_id)
            .where(
                PDFDocumentModel.id == document_id,
                PDFDocumentModel.document_kind == DOCUMENT_KIND_LIBRARY,
                UserModel.auth_sub == normalized_user_auth_sub,
            )
        )

    def get_or_create_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        title: str | None = None,
        generated_title: str | None = None,
        active_document_id: UUID | None = None,
        created_at: datetime | None = None,
    ) -> ChatSessionRecord:
        """Return the visible session or insert a new one when absent."""

        normalized_chat_kind = _normalize_chat_kind(chat_kind)
        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=normalized_chat_kind,
        )
        if session is not None:
            return _session_record(session)

        return self.create_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=normalized_chat_kind,
            title=title,
            generated_title=generated_title,
            active_document_id=active_document_id,
            created_at=created_at,
        )

    def get_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
    ) -> ChatSessionRecord | None:
        """Fetch one active session scoped to the authenticated user."""

        session = self._get_active_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
        )
        if session is None:
            return None

        return _session_record(session)

    def get_session_detail(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        message_limit: int = 100,
        message_cursor: ChatMessageCursor | None = None,
        excluded_message_types: set[str] | None = None,
    ) -> ChatSessionDetail | None:
        """Fetch one active session and one chronological page of transcript rows."""

        session = self._get_active_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
        )
        if session is None:
            return None

        message_page = self._list_messages_for_session(
            session_id=session.session_id,
            chat_kind=session.chat_kind,
            limit=message_limit,
            cursor=message_cursor,
            excluded_message_types=excluded_message_types,
        )
        return ChatSessionDetail(
            session=_session_record(session),
            messages=message_page.items,
            next_message_cursor=message_page.next_cursor,
        )

    def list_sessions(
        self,
        *,
        user_auth_sub: str,
        chat_kind: str,
        limit: int = 20,
        cursor: ChatSessionCursor | None = None,
        active_document_id: UUID | None = None,
        require_messages: bool = False,
    ) -> ChatSessionPage:
        """List active sessions ordered by null-safe recent activity descending."""

        return self._list_sessions(
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
            limit=limit,
            cursor=cursor,
            search_query=None,
            active_document_id=active_document_id,
            require_messages=require_messages,
        )

    def search_sessions(
        self,
        *,
        user_auth_sub: str,
        chat_kind: str,
        query: str,
        limit: int = 20,
        cursor: ChatSessionCursor | None = None,
        active_document_id: UUID | None = None,
        require_messages: bool = False,
    ) -> ChatSessionPage:
        """Search active sessions with Postgres full-text search and recent ordering."""

        normalized_query = _normalize_required_text(query, field_name="query")
        return self._list_sessions(
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
            limit=limit,
            cursor=cursor,
            search_query=normalized_query,
            active_document_id=active_document_id,
            require_messages=require_messages,
        )

    def search_sessions_ranked(
        self,
        *,
        user_auth_sub: str,
        chat_kind: str,
        query: str,
        limit: int = 20,
        cursor: ChatSessionCursor | None = None,
        active_document_id: UUID | None = None,
        excluded_message_types: set[str] | None = None,
    ) -> ChatSessionPage:
        """Search active sessions ordered by full-text relevance, then recent activity."""

        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_SESSION_PAGE_SIZE,
        )
        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        normalized_chat_kinds = _normalize_list_chat_kinds(chat_kind)
        normalized_query = _normalize_required_text(query, field_name="query")
        search_query = func.websearch_to_tsquery("english", normalized_query)
        relevance_rank = func.ts_rank_cd(
            ChatSessionModel.search_vector,
            search_query,
        )
        recent_activity = func.coalesce(
            ChatSessionModel.last_message_at,
            ChatSessionModel.created_at,
        )

        stmt = select(ChatSessionModel).where(
            ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
            ChatSessionModel.chat_kind.in_(normalized_chat_kinds),
            ChatSessionModel.deleted_at.is_(None),
            ChatSessionModel.search_vector.op("@@")(search_query),
        )

        if excluded_message_types:
            stmt = stmt.where(
                self._session_matches_visible_search(
                    search_query=search_query,
                    excluded_message_types=excluded_message_types,
                )
            )

        if active_document_id is not None:
            stmt = stmt.where(
                ChatSessionModel.active_document_id == active_document_id,
            )

        if cursor is not None:
            if cursor.relevance is None:
                raise ValueError("ranked search cursor is missing relevance")
            cursor_relevance = cast(cursor.relevance, REAL)
            stmt = stmt.where(
                or_(
                    relevance_rank < cursor_relevance,
                    and_(
                        relevance_rank == cursor_relevance,
                        recent_activity < cursor.recent_activity_at,
                    ),
                    and_(
                        relevance_rank == cursor_relevance,
                        recent_activity == cursor.recent_activity_at,
                        ChatSessionModel.session_id < cursor.session_id,
                    ),
                )
            )

        rows = self._db.execute(
            stmt.add_columns(relevance_rank.label("relevance_rank")).order_by(
                relevance_rank.desc(),
                recent_activity.desc(),
                ChatSessionModel.session_id.desc(),
            ).limit(page_size + 1)
        ).all()

        has_more = len(rows) > page_size
        page_rows = rows[:page_size]
        items = [_session_record(row[0]) for row in page_rows]
        item_cursors = [
            ChatSessionCursor(
                recent_activity_at=item.recent_activity_at,
                session_id=item.session_id,
                relevance=float(row.relevance_rank),
            )
            for item, row in zip(items, page_rows)
        ]

        return ChatSessionPage(
            items=items,
            next_cursor=item_cursors[-1] if has_more and item_cursors else None,
            item_cursors=item_cursors,
        )

    def count_sessions(
        self,
        *,
        user_auth_sub: str,
        chat_kind: str,
        query: str | None = None,
        active_document_id: UUID | None = None,
        require_messages: bool = False,
        excluded_message_types: set[str] | None = None,
    ) -> int:
        """Count visible sessions for the authenticated user and optional filters."""

        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        normalized_chat_kinds = _normalize_list_chat_kinds(chat_kind)
        stmt = select(func.count()).select_from(ChatSessionModel).where(
            ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
            ChatSessionModel.chat_kind.in_(normalized_chat_kinds),
            ChatSessionModel.deleted_at.is_(None),
        )

        if require_messages:
            stmt = stmt.where(self._session_has_messages())

        if query is not None:
            normalized_query = _normalize_required_text(query, field_name="query")
            search_query = func.websearch_to_tsquery("english", normalized_query)
            stmt = stmt.where(
                ChatSessionModel.search_vector.op("@@")(search_query)
            )
            if excluded_message_types:
                stmt = stmt.where(
                    self._session_matches_visible_search(
                        search_query=search_query,
                        excluded_message_types=excluded_message_types,
                    )
                )

        if active_document_id is not None:
            stmt = stmt.where(
                ChatSessionModel.active_document_id == active_document_id,
            )

        return int(self._db.scalar(stmt) or 0)

    def rename_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        title: str,
    ) -> ChatSessionRecord | None:
        """Rename one visible session and refresh trigger-managed columns."""

        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if session is None:
            return None

        session.title = _normalize_required_text(title, field_name="title")
        self._db.flush()
        self._db.refresh(session)
        return _session_record(session)

    def lock_session_for_update(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
    ) -> ChatSessionRecord | None:
        """Lock and return one active owned session row for serialized updates."""

        normalized_session_id = _normalize_required_text(
            session_id,
            field_name="session_id",
        )
        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        normalized_chat_kind = _normalize_chat_kind(chat_kind)
        session = self._db.scalar(
            select(ChatSessionModel)
            .where(
                ChatSessionModel.session_id == normalized_session_id,
                ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
                ChatSessionModel.chat_kind == normalized_chat_kind,
                ChatSessionModel.deleted_at.is_(None),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if session is None:
            return None
        return _session_record(session)

    def update_session_reading_files(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        reading_customized: bool,
        reading_document_id: UUID | None,
        reading_file_ids: Sequence[str] | None,
        bind_active_document_id: UUID | None = None,
    ) -> ChatSessionRecord | None:
        """Persist or reset the Reading file selection for one visible session."""

        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if session is None:
            return None

        if reading_customized:
            if reading_document_id is None:
                raise ValueError("reading_document_id is required when reading_customized is true")
            if reading_file_ids is None:
                raise ValueError("reading_file_ids is required when reading_customized is true")
            normalized_ids = [str(UUID(str(file_id))) for file_id in reading_file_ids]
            session.reading_customized = True
            session.reading_document_id = reading_document_id
            session.reading_file_ids = normalized_ids
            if bind_active_document_id is not None and session.active_document_id is None:
                session.active_document_id = bind_active_document_id
        else:
            session.reading_customized = False
            session.reading_document_id = None
            session.reading_file_ids = None

        self._db.flush()
        self._db.refresh(session)
        return _session_record(session)

    def set_generated_title(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        generated_title: str,
    ) -> ChatSessionRecord | None:
        """Persist one generated title when the session is still untitled by the user."""

        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if session is None:
            return None

        if session.title is not None:
            return _session_record(session)

        normalized_generated_title = _normalize_required_text(
            generated_title,
            field_name="generated_title",
        )
        if session.generated_title is not None:
            return _session_record(session)

        rows_updated = (
            self._db.execute(
                update(ChatSessionModel)
                .where(
                    and_(
                        ChatSessionModel.session_id == session.session_id,
                        ChatSessionModel.user_auth_sub == session.user_auth_sub,
                        ChatSessionModel.chat_kind == session.chat_kind,
                        ChatSessionModel.deleted_at.is_(None),
                        ChatSessionModel.title.is_(None),
                        ChatSessionModel.generated_title.is_(None),
                    )
                )
                .values(generated_title=normalized_generated_title)
            )
            .rowcount
        )
        if rows_updated != 1:
            logger.warning(
                "Could not update generated title for session",
                extra={
                    "session_id": session_id,
                    "user_id": user_auth_sub,
                    "rows_updated": rows_updated,
                },
            )
            self._db.refresh(session)
            return _session_record(session)

        self._db.refresh(session)
        return _session_record(session)

    def soft_delete_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        deleted_at: datetime | None = None,
    ) -> bool:
        """Soft-delete one visible session without deleting transcript rows."""

        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if session is None:
            return False

        deleted_timestamp = deleted_at or datetime.now(timezone.utc)
        session.deleted_at = deleted_timestamp
        session.updated_at = deleted_timestamp
        self._db.flush()
        return True

    def list_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        limit: int = 100,
        cursor: ChatMessageCursor | None = None,
        excluded_message_types: set[str] | None = None,
        after_created_at: datetime | None = None,
    ) -> ChatMessagePage:
        """List transcript rows for one visible session in chronological order."""

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        return self._list_messages_for_session(
            session_id=session.session_id,
            chat_kind=session.chat_kind,
            limit=limit,
            cursor=cursor,
            excluded_message_types=excluded_message_types,
            after_created_at=after_created_at,
        )

    def count_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        turn_id: str | None = None,
        excluded_message_types: set[str] | None = None,
        through_cursor: ChatMessageCursor | None = None,
    ) -> int:
        """Count visible transcript rows, optionally through one stable cursor."""

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        stmt = select(func.count()).select_from(ChatMessageModel).where(
            ChatMessageModel.session_id == session.session_id,
            ChatMessageModel.chat_kind == session.chat_kind,
        )
        if turn_id is not None:
            stmt = stmt.where(
                ChatMessageModel.turn_id
                == _normalize_required_text(turn_id, field_name="turn_id")
            )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))
        if through_cursor is not None:
            stmt = stmt.where(
                or_(
                    ChatMessageModel.created_at < through_cursor.created_at,
                    and_(
                        ChatMessageModel.created_at == through_cursor.created_at,
                        ChatMessageModel.message_id <= through_cursor.message_id,
                    ),
                )
            )
        return int(self._db.scalar(stmt) or 0)

    def has_message_type(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        message_type: str,
    ) -> bool:
        """Return whether an active session contains at least one row with message_type."""

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        normalized_message_type = _normalize_required_text(
            message_type,
            field_name="message_type",
        )
        stmt = (
            select(ChatMessageModel.message_id)
            .where(
                ChatMessageModel.session_id == session.session_id,
                ChatMessageModel.chat_kind == session.chat_kind,
                ChatMessageModel.message_type == normalized_message_type,
            )
            .limit(1)
        )
        return self._db.scalar(stmt) is not None

    def list_recent_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        limit: int = MAX_MESSAGE_PAGE_SIZE,
    ) -> list[ChatMessageRecord]:
        """List the most recent visible transcript rows in chronological order."""

        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_RECENT_MESSAGE_SCAN_SIZE,
        )
        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        messages = self._db.scalars(
            select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session.session_id,
                ChatMessageModel.chat_kind == session.chat_kind,
            )
            .order_by(
                ChatMessageModel.created_at.desc(),
                ChatMessageModel.message_id.desc(),
            )
            .limit(page_size)
        ).all()
        return [_message_record(message) for message in reversed(messages)]

    def append_message(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        role: str,
        content: str,
        message_type: str = "text",
        turn_id: str | None = None,
        payload_json: dict[str, Any] | list[Any] | None = None,
        trace_id: str | None = None,
        created_at: datetime | None = None,
    ) -> AppendMessageResult:
        """Append one transcript row and reuse an existing row on duplicate turn replay."""

        normalized_role = _normalize_required_text(role, field_name="role")
        if normalized_role not in VALID_CHAT_ROLES:
            raise ValueError(f"role must be one of {sorted(VALID_CHAT_ROLES)}")

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        persisted_content = sanitize_persisted_text(content)
        if not persisted_content.strip():
            raise ValueError("content is required")

        message = ChatMessageModel(
            session_id=session.session_id,
            chat_kind=session.chat_kind,
            turn_id=_normalize_optional_text(turn_id, field_name="turn_id"),
            role=normalized_role,
            message_type=_normalize_required_text(
                message_type,
                field_name="message_type",
            ),
            content=persisted_content,
            payload_json=sanitize_persisted_json_value(payload_json),
            trace_id=_normalize_optional_text(trace_id, field_name="trace_id"),
        )
        if created_at is not None:
            message.created_at = created_at

        use_savepoint = (
            message.turn_id is not None and message.role in IDEMPOTENT_TURN_ROLES
        )
        if use_savepoint:
            try:
                with self._db.begin_nested():
                    self._db.add(message)
                    self._db.flush()
            except IntegrityError as error:
                if message in self._db:
                    self._db.expunge(message)
                if not _is_duplicate_turn_integrity_error(error):
                    raise
                existing = self._db.scalar(
                    select(ChatMessageModel).where(
                        ChatMessageModel.session_id == session.session_id,
                        ChatMessageModel.chat_kind == session.chat_kind,
                        ChatMessageModel.turn_id == message.turn_id,
                        ChatMessageModel.role == message.role,
                    )
                )
                if existing is None:
                    raise
                return AppendMessageResult(
                    message=_message_record(existing),
                    created=False,
                )
        else:
            self._db.add(message)
            self._db.flush()

        self._db.refresh(message)
        self._db.refresh(session)
        return AppendMessageResult(
            message=_message_record(message),
            created=True,
        )

    def get_message_by_turn_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        turn_id: str,
        role: str,
    ) -> ChatMessageRecord | None:
        """Return one visible transcript row for a specific turn id and role."""

        normalized_role = _normalize_required_text(role, field_name="role")
        if normalized_role not in VALID_CHAT_ROLES:
            raise ValueError(f"role must be one of {sorted(VALID_CHAT_ROLES)}")

        session = self._require_active_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
        )
        normalized_turn_id = _normalize_required_text(turn_id, field_name="turn_id")
        message = self._db.scalar(
            select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session.session_id,
                ChatMessageModel.chat_kind == session.chat_kind,
                ChatMessageModel.turn_id == normalized_turn_id,
                ChatMessageModel.role == normalized_role,
            )
            .order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            )
        )
        if message is None:
            return None

        return _message_record(message)

    def get_owned_turn_message_including_deleted(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        turn_id: str,
        role: str,
    ) -> ChatMessageRecord | None:
        """Return one stored transcript row of the owner's session for a turn and role.

        Unlike get_message_by_turn_id, the session may since have been soft-deleted:
        soft deletion keeps transcript rows, and work a turn saved (such as a chat
        review's result) still reads the message that produced it. Ownership is
        still required.
        """

        normalized_role = _normalize_required_text(role, field_name="role")
        if normalized_role not in VALID_CHAT_ROLES:
            raise ValueError(f"role must be one of {sorted(VALID_CHAT_ROLES)}")
        message = self._db.scalar(
            select(ChatMessageModel)
            .join(
                ChatSessionModel,
                (ChatSessionModel.session_id == ChatMessageModel.session_id)
                & (ChatSessionModel.chat_kind == ChatMessageModel.chat_kind),
            )
            .where(
                ChatSessionModel.session_id == _normalize_required_text(session_id, field_name="session_id"),
                ChatSessionModel.user_auth_sub == _normalize_required_text(
                    user_auth_sub, field_name="user_auth_sub"),
                ChatMessageModel.turn_id == _normalize_required_text(turn_id, field_name="turn_id"),
                ChatMessageModel.role == normalized_role,
            )
            .order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            )
        )
        if message is None:
            return None
        return _message_record(message)

    def list_messages_for_turn(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        turn_id: str,
        excluded_message_types: set[str] | None = None,
    ) -> list[ChatMessageRecord]:
        """Return all visible transcript rows for one turn in chronological order."""

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        normalized_turn_id = _normalize_required_text(turn_id, field_name="turn_id")
        stmt = select(ChatMessageModel).where(
            ChatMessageModel.session_id == session.session_id,
            ChatMessageModel.chat_kind == session.chat_kind,
            ChatMessageModel.turn_id == normalized_turn_id,
        )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))

        messages = self._db.scalars(
            stmt.order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            )
        ).all()
        return [_message_record(message) for message in messages]

    def list_messages_for_turn_page(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        turn_id: str,
        limit: int,
        cursor: ChatMessageCursor | None = None,
        excluded_message_types: set[str] | None = None,
    ) -> ChatMessagePage:
        """Return one bounded chronological page of visible rows for a turn."""

        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_MESSAGE_PAGE_SIZE,
        )
        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        normalized_turn_id = _normalize_required_text(turn_id, field_name="turn_id")
        stmt = select(ChatMessageModel).where(
            ChatMessageModel.session_id == session.session_id,
            ChatMessageModel.chat_kind == session.chat_kind,
            ChatMessageModel.turn_id == normalized_turn_id,
        )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))
        if cursor is not None:
            stmt = stmt.where(
                or_(
                    ChatMessageModel.created_at > cursor.created_at,
                    and_(
                        ChatMessageModel.created_at == cursor.created_at,
                        ChatMessageModel.message_id > cursor.message_id,
                    ),
                )
            )
        messages = self._db.scalars(
            stmt.order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            ).limit(page_size + 1)
        ).all()
        items = messages[:page_size]
        next_cursor = None
        if len(messages) > page_size and items:
            last_item = items[-1]
            next_cursor = ChatMessageCursor(
                created_at=last_item.created_at,
                message_id=last_item.message_id,
            )
        return ChatMessagePage(
            items=[_message_record(message) for message in items],
            next_cursor=next_cursor,
        )

    def get_message_by_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        message_id: UUID,
        excluded_message_types: set[str] | None = None,
    ) -> ChatMessageRecord | None:
        """Return one visible transcript row by durable message id."""

        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        stmt = select(ChatMessageModel).where(
            ChatMessageModel.session_id == session.session_id,
            ChatMessageModel.chat_kind == session.chat_kind,
            ChatMessageModel.message_id == message_id,
        )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))
        message = self._db.scalar(stmt)
        if message is None:
            return None

        return _message_record(message)

    def search_session_messages_ranked(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        query: str,
        limit: int = 20,
        excluded_message_types: set[str] | None = None,
    ) -> list[ChatMessageRecord]:
        """Search transcript rows within one visible session by full-text relevance."""

        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_MESSAGE_PAGE_SIZE,
        )
        session = self._require_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        normalized_query = _normalize_required_text(query, field_name="query")
        search_query = func.websearch_to_tsquery("english", normalized_query)
        relevance_rank = func.ts_rank_cd(
            ChatMessageModel.search_vector,
            search_query,
        )
        stmt = select(ChatMessageModel).where(
            ChatMessageModel.session_id == session.session_id,
            ChatMessageModel.chat_kind == session.chat_kind,
            ChatMessageModel.search_vector.op("@@")(search_query),
        )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))

        messages = self._db.scalars(
            stmt
            .order_by(
                relevance_rank.desc(),
                ChatMessageModel.created_at.desc(),
                ChatMessageModel.message_id.desc(),
            )
            .limit(page_size)
        ).all()
        return [_message_record(message) for message in messages]

    def update_message_by_turn_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        turn_id: str,
        role: str,
        payload_json: dict[str, Any] | list[Any] | None | object = _UNSET,
        trace_id: str | None | object = _UNSET,
    ) -> ChatMessageRecord:
        """Update one visible transcript row addressed by turn id and role."""

        normalized_role = _normalize_required_text(role, field_name="role")
        if normalized_role not in VALID_CHAT_ROLES:
            raise ValueError(f"role must be one of {sorted(VALID_CHAT_ROLES)}")

        session = self._require_active_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
        )
        normalized_turn_id = _normalize_required_text(turn_id, field_name="turn_id")
        message = self._db.scalar(
            select(ChatMessageModel)
            .where(
                ChatMessageModel.session_id == session.session_id,
                ChatMessageModel.chat_kind == session.chat_kind,
                ChatMessageModel.turn_id == normalized_turn_id,
                ChatMessageModel.role == normalized_role,
            )
            .order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            )
        )
        if message is None:
            raise LookupError("Chat message not found")

        if payload_json is not _UNSET:
            message.payload_json = sanitize_persisted_json_value(payload_json)
        if trace_id is not _UNSET:
            normalized_trace_id = None
            if trace_id is not None:
                if not isinstance(trace_id, str):
                    raise TypeError("trace_id must be a string or None")
                normalized_trace_id = _normalize_optional_text(
                    trace_id,
                    field_name="trace_id",
                )
            message.trace_id = normalized_trace_id

        self._db.flush()
        self._db.refresh(message)
        return _message_record(message)

    def _get_active_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
    ) -> ChatSessionModel | None:
        normalized_session_id = _normalize_required_text(
            session_id,
            field_name="session_id",
        )
        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        return self._db.scalar(
            select(ChatSessionModel).where(
                ChatSessionModel.session_id == normalized_session_id,
                ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
                ChatSessionModel.deleted_at.is_(None),
            )
        )

    def _get_active_session_for_kind(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
    ) -> ChatSessionModel | None:
        normalized_session_id = _normalize_required_text(
            session_id,
            field_name="session_id",
        )
        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        normalized_chat_kind = _normalize_chat_kind(chat_kind)
        return self._db.scalar(
            select(ChatSessionModel).where(
                ChatSessionModel.session_id == normalized_session_id,
                ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
                ChatSessionModel.chat_kind == normalized_chat_kind,
                ChatSessionModel.deleted_at.is_(None),
            )
        )

    def _require_active_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
    ) -> ChatSessionModel:
        session = self._get_active_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
        )
        if session is None:
            raise ChatHistorySessionNotFoundError("Chat session not found")
        return session

    def _require_active_session_for_kind(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
    ) -> ChatSessionModel:
        session = self._get_active_session_for_kind(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
        )
        if session is None:
            raise ChatHistorySessionNotFoundError("Chat session not found")
        return session

    @staticmethod
    def _session_has_messages():
        """Keep history filtering separate from active, not-yet-used sessions."""
        return select(ChatMessageModel.message_id).where(
            ChatMessageModel.session_id == ChatSessionModel.session_id,
            ChatMessageModel.chat_kind == ChatSessionModel.chat_kind,
        ).exists()

    @staticmethod
    def _session_matches_visible_search(*, search_query, excluded_message_types: set[str]):
        """Match a session's title or at least one non-hidden message for search."""
        title_vector = func.to_tsvector(
            "english",
            func.coalesce(
                ChatSessionModel.title,
                ChatSessionModel.generated_title,
                "",
            ),
        )
        visible_message_match = (
            select(ChatMessageModel.message_id)
            .where(
                ChatMessageModel.session_id == ChatSessionModel.session_id,
                ChatMessageModel.chat_kind == ChatSessionModel.chat_kind,
                ChatMessageModel.message_type.notin_(excluded_message_types),
                ChatMessageModel.search_vector.op("@@")(search_query),
            )
            .exists()
        )
        return or_(title_vector.op("@@")(search_query), visible_message_match)

    def _list_sessions(
        self,
        *,
        user_auth_sub: str,
        chat_kind: str,
        limit: int,
        cursor: ChatSessionCursor | None,
        search_query: str | None,
        active_document_id: UUID | None,
        require_messages: bool,
    ) -> ChatSessionPage:
        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_SESSION_PAGE_SIZE,
        )
        normalized_user_auth_sub = _normalize_required_text(
            user_auth_sub,
            field_name="user_auth_sub",
        )
        normalized_chat_kinds = _normalize_list_chat_kinds(chat_kind)
        recent_activity = func.coalesce(
            ChatSessionModel.last_message_at,
            ChatSessionModel.created_at,
        )

        stmt = select(ChatSessionModel).where(
            ChatSessionModel.user_auth_sub == normalized_user_auth_sub,
            ChatSessionModel.chat_kind.in_(normalized_chat_kinds),
            ChatSessionModel.deleted_at.is_(None),
        )

        if require_messages:
            stmt = stmt.where(self._session_has_messages())

        if active_document_id is not None:
            stmt = stmt.where(
                ChatSessionModel.active_document_id == active_document_id,
            )

        if search_query is not None:
            stmt = stmt.where(
                ChatSessionModel.search_vector.op("@@")(
                    func.websearch_to_tsquery("english", search_query)
                )
            )

        if cursor is not None:
            stmt = stmt.where(
                or_(
                    recent_activity < cursor.recent_activity_at,
                    and_(
                        recent_activity == cursor.recent_activity_at,
                        ChatSessionModel.session_id < cursor.session_id,
                    ),
                )
            )

        sessions = self._db.scalars(
            stmt.order_by(
                recent_activity.desc(),
                ChatSessionModel.session_id.desc(),
            ).limit(page_size + 1)
        ).all()

        has_more = len(sessions) > page_size
        items = sessions[:page_size]
        next_cursor = None
        if has_more and items:
            last_item = _session_record(items[-1])
            next_cursor = ChatSessionCursor(
                recent_activity_at=last_item.recent_activity_at,
                session_id=last_item.session_id,
            )

        return ChatSessionPage(
            items=[_session_record(session) for session in items],
            next_cursor=next_cursor,
        )

    def _list_messages_for_session(
        self,
        *,
        session_id: str,
        chat_kind: str,
        limit: int,
        cursor: ChatMessageCursor | None,
        excluded_message_types: set[str] | None = None,
        after_created_at: datetime | None = None,
    ) -> ChatMessagePage:
        page_size = _validate_page_size(
            limit,
            field_name="limit",
            max_value=MAX_MESSAGE_PAGE_SIZE,
        )
        stmt = select(ChatMessageModel).where(
            ChatMessageModel.session_id == session_id,
            ChatMessageModel.chat_kind == chat_kind,
        )
        if excluded_message_types:
            stmt = stmt.where(ChatMessageModel.message_type.notin_(excluded_message_types))
        if after_created_at is not None:
            stmt = stmt.where(ChatMessageModel.created_at > after_created_at)

        if cursor is not None:
            stmt = stmt.where(
                or_(
                    ChatMessageModel.created_at > cursor.created_at,
                    and_(
                        ChatMessageModel.created_at == cursor.created_at,
                        ChatMessageModel.message_id > cursor.message_id,
                    ),
                )
            )

        messages = self._db.scalars(
            stmt.order_by(
                ChatMessageModel.created_at.asc(),
                ChatMessageModel.message_id.asc(),
            ).limit(page_size + 1)
        ).all()

        has_more = len(messages) > page_size
        items = messages[:page_size]
        next_cursor = None
        if has_more and items:
            last_item = items[-1]
            next_cursor = ChatMessageCursor(
                created_at=last_item.created_at,
                message_id=last_item.message_id,
            )

        return ChatMessagePage(
            items=[_message_record(message) for message in items],
            next_cursor=next_cursor,
        )


__all__ = [
    "ASSISTANT_CHAT_KIND",
    "AGENT_STUDIO_CHAT_KIND",
    "ALL_CHAT_KINDS_SENTINEL",
    "AppendMessageResult",
    "ChatHistoryRepository",
    "ChatHistorySessionNotFoundError",
    "ChatMessageCursor",
    "ChatMessagePage",
    "ChatMessageRecord",
    "ChatSessionCursor",
    "ChatSessionDetail",
    "ChatSessionPage",
    "ChatSessionRecord",
    "decode_chat_session_cursor",
    "decode_chat_message_cursor",
    "encode_chat_session_cursor",
    "encode_chat_message_cursor",
    "VALID_CHAT_KINDS",
]
