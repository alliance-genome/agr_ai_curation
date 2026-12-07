"""Unit tests for persisted chat & single-paper flow Reading file selection (KANBAN-2132)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from fastapi.responses import StreamingResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from src.api import chat, chat_common, chat_execute_flow, chat_sessions, chat_stream
from src.api.chat_models import (
    ChatMessage,
    CreateSessionRequest,
    RenameSessionRequest,
    UpdateSessionReadingFilesRequest,
)
from src.lib import http_errors
from src.lib.agent_studio.chat_session import (
    get_chat_conversation_payload,
    get_chat_turn_payload,
)
from src.lib.chat_context_report import build_chat_context_report
from src.lib.chat_history_repository import (
    ASSISTANT_CHAT_KIND,
    AppendMessageResult,
    ChatMessagePage,
    ChatMessageRecord,
    ChatSessionDetail,
    ChatSessionRecord,
)
from src.lib.chat_reading_files import (
    EMPTY_READING_SELECTION_ERROR_DETAIL,
    READING_CHANGED_MESSAGE_TYPE,
    ReadyPaperFile,
    resolve_session_reading,
)
from src.lib.chat_transcript import collect_durable_text_exchanges
from src.lib.document_context import DocumentContext
from src.lib.document_files.readable import (
    ReadingScope,
    SelectedFilesScope,
    current_reading_scope,
    reading_scope,
)
from src.lib.openai_agents import runner
from src.schemas.flows import ExecuteFlowRequest
from tests.chat_api_test_support import patch_chat_impl_for


_CHAT_MODULES = (chat_common, chat_sessions, chat_stream, chat_execute_flow)
_patch_chat = patch_chat_impl_for(_CHAT_MODULES)


def _now() -> datetime:
    return datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)


def _session(
    *,
    session_id: str = "session-1",
    user_auth_sub: str = "user-1",
    chat_kind: str = ASSISTANT_CHAT_KIND,
    active_document_id: UUID | None = None,
    reading_customized: bool = False,
    reading_document_id: UUID | None = None,
    reading_file_ids: tuple[str, ...] | None = None,
) -> ChatSessionRecord:
    ts = _now()
    return ChatSessionRecord(
        session_id=session_id,
        user_auth_sub=user_auth_sub,
        chat_kind=chat_kind,
        title=None,
        generated_title=None,
        active_document_id=active_document_id,
        created_at=ts,
        updated_at=ts,
        last_message_at=None,
        deleted_at=None,
        reading_customized=reading_customized,
        reading_document_id=reading_document_id,
        reading_file_ids=reading_file_ids,
    )


class _InMemoryChatRepo:
    def __init__(
        self,
        *,
        sessions: list[ChatSessionRecord] | None = None,
        visible_documents: set[UUID] | None = None,
        messages: list[ChatMessageRecord] | None = None,
    ) -> None:
        self.sessions: dict[tuple[str, str], ChatSessionRecord] = {
            (record.user_auth_sub, record.session_id): record
            for record in (sessions or [])
        }
        self.visible_documents = set(visible_documents or ())
        self.messages: list[ChatMessageRecord] = list(messages or [])
        self.append_calls: list[dict[str, object]] = []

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
        record = _session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
            active_document_id=active_document_id,
        )
        self.sessions[(user_auth_sub, session_id)] = record
        return record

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
        existing = self.sessions.get((user_auth_sub, session_id))
        if existing is not None and existing.chat_kind == chat_kind:
            return existing
        return self.create_session(
            session_id=session_id,
            user_auth_sub=user_auth_sub,
            chat_kind=chat_kind,
            active_document_id=active_document_id,
        )

    def get_session(self, *, session_id: str, user_auth_sub: str) -> ChatSessionRecord | None:
        return self.sessions.get((user_auth_sub, session_id))

    def lock_session_for_update(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
    ) -> ChatSessionRecord | None:
        session = self.sessions.get((user_auth_sub, session_id))
        if session is None or session.chat_kind != chat_kind:
            return None
        return session

    def rename_session(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        title: str,
    ) -> ChatSessionRecord | None:
        existing = self.sessions.get((user_auth_sub, session_id))
        if existing is None or existing.chat_kind != chat_kind:
            return None
        updated = ChatSessionRecord(
            session_id=existing.session_id,
            user_auth_sub=existing.user_auth_sub,
            chat_kind=existing.chat_kind,
            title=title,
            generated_title=existing.generated_title,
            active_document_id=existing.active_document_id,
            created_at=existing.created_at,
            updated_at=_now(),
            last_message_at=existing.last_message_at,
            deleted_at=existing.deleted_at,
            reading_customized=existing.reading_customized,
            reading_document_id=existing.reading_document_id,
            reading_file_ids=existing.reading_file_ids,
        )
        self.sessions[(user_auth_sub, session_id)] = updated
        return updated

    def get_message_by_id(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        message_id: UUID,
        excluded_message_types=None,
    ) -> ChatMessageRecord | None:
        excluded = excluded_message_types or set()
        for msg in self.messages:
            if (
                msg.session_id == session_id
                and msg.chat_kind == chat_kind
                and msg.message_id == message_id
                and msg.message_type not in excluded
            ):
                return msg
        return None

    def list_messages_for_turn_page(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        turn_id: str,
        limit: int = 100,
        cursor=None,
        excluded_message_types=None,
    ) -> ChatMessagePage:
        excluded = excluded_message_types or set()
        rows = [
            msg
            for msg in self.messages
            if msg.session_id == session_id
            and msg.chat_kind == chat_kind
            and msg.turn_id == turn_id
            and msg.message_type not in excluded
        ]
        return ChatMessagePage(items=rows[:limit], next_cursor=None)

    def get_visible_document_id(self, *, document_id: UUID, user_auth_sub: str) -> UUID | None:
        return document_id if document_id in self.visible_documents else None

    def get_session_detail(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        message_limit: int = 100,
        message_cursor=None,
        excluded_message_types=None,
    ) -> ChatSessionDetail | None:
        session = self.get_session(session_id=session_id, user_auth_sub=user_auth_sub)
        if session is None:
            return None
        excluded = excluded_message_types or set()
        rows = [
            msg
            for msg in self.messages
            if msg.session_id == session_id and msg.message_type not in excluded
        ]
        return ChatSessionDetail(session=session, messages=rows[:message_limit], next_message_cursor=None)

    def update_session_reading_files(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        reading_customized: bool,
        reading_document_id: UUID | None,
        reading_file_ids,
        bind_active_document_id: UUID | None = None,
    ) -> ChatSessionRecord | None:
        existing = self.sessions.get((user_auth_sub, session_id))
        if existing is None or existing.chat_kind != chat_kind:
            return None
        updated = ChatSessionRecord(
            session_id=existing.session_id,
            user_auth_sub=existing.user_auth_sub,
            chat_kind=existing.chat_kind,
            title=existing.title,
            generated_title=existing.generated_title,
            active_document_id=(
                bind_active_document_id
                if bind_active_document_id is not None and existing.active_document_id is None
                else existing.active_document_id
            ),
            created_at=existing.created_at,
            updated_at=_now(),
            last_message_at=existing.last_message_at,
            deleted_at=existing.deleted_at,
            reading_customized=reading_customized,
            reading_document_id=reading_document_id if reading_customized else None,
            reading_file_ids=(
                tuple(str(UUID(str(fid))) for fid in (reading_file_ids or ()))
                if reading_customized
                else None
            ),
        )
        self.sessions[(user_auth_sub, session_id)] = updated
        return updated

    def count_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        excluded_message_types=None,
        **_kwargs,
    ) -> int:
        excluded = excluded_message_types or set()
        return sum(
            1
            for msg in self.messages
            if msg.session_id == session_id
            and msg.chat_kind == chat_kind
            and msg.message_type not in excluded
        )

    def list_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        limit: int = 100,
        cursor=None,
        excluded_message_types=None,
        **_kwargs,
    ) -> ChatMessagePage:
        excluded = excluded_message_types or set()
        rows = [
            msg
            for msg in self.messages
            if msg.session_id == session_id
            and msg.chat_kind == chat_kind
            and msg.message_type not in excluded
        ]
        return ChatMessagePage(items=rows[:limit], next_cursor=None)

    def list_recent_messages(self, **_kwargs):
        return []

    def list_messages_for_turn(self, *, session_id: str, turn_id: str, **_kwargs):
        return [msg for msg in self.messages if msg.session_id == session_id and msg.turn_id == turn_id]

    def get_message_by_turn_id(self, *, session_id: str, user_auth_sub: str, turn_id: str, role: str):
        for msg in self.messages:
            if msg.session_id == session_id and msg.turn_id == turn_id and msg.role == role:
                return msg
        return None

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
        payload_json=None,
        trace_id: str | None = None,
        created_at=None,
    ) -> AppendMessageResult:
        record = ChatMessageRecord(
            message_id=uuid4(),
            session_id=session_id,
            chat_kind=chat_kind,
            turn_id=turn_id,
            role=role,
            message_type=message_type,
            content=content,
            payload_json=payload_json,
            trace_id=trace_id,
            created_at=created_at or _now(),
        )
        self.messages.append(record)
        self.append_calls.append({"role": role, "message_type": message_type, "content": content})
        return AppendMessageResult(message=record, created=True)


def _db_stub():
    commits: list[str] = []
    rollbacks: list[str] = []
    return SimpleNamespace(
        commit=lambda: commits.append("commit"),
        rollback=lambda: rollbacks.append("rollback"),
        execute=lambda *_args, **_kwargs: SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: []),
            all=lambda: [],
        ),
        commits=commits,
        rollbacks=rollbacks,
    )


async def _consume_sse(response: StreamingResponse) -> list[dict]:
    chunks = []
    async for chunk in response.body_iterator:
        chunks.append(chunk.decode("utf-8") if isinstance(chunk, bytes) else chunk)
    return [
        json.loads(line[6:])
        for line in "".join(chunks).splitlines()
        if line.startswith("data: ")
    ]


@pytest.fixture(autouse=True)
def _reset_stream_registries(monkeypatch):
    chat._LOCAL_NON_STREAM_TURN_OWNERS.clear()
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()
    _patch_chat(
        monkeypatch,
        "provision_user_async",
        AsyncMock(side_effect=lambda principal: SimpleNamespace(id=7, auth_sub=principal.raw_claims.get("sub"))),
    )
    _patch_chat(monkeypatch, "_new_chat_route", lambda **_kwargs: chat.ResolvedChatRoute(mode="automatic"))
    _patch_chat(monkeypatch, "_authorize_chat_route", lambda *, route, **_kwargs: route)
    _patch_chat(monkeypatch, "register_active_stream", AsyncMock(return_value=True))
    _patch_chat(monkeypatch, "unregister_active_stream", AsyncMock(return_value=None))
    _patch_chat(monkeypatch, "clear_cancel_signal", AsyncMock(return_value=None))
    _patch_chat(monkeypatch, "check_cancel_signal", AsyncMock(return_value=False))
    _patch_chat(monkeypatch, "_backfill_chat_session_generated_title", lambda *_a, **_kw: None)
    _patch_chat(monkeypatch, "set_current_session_id", lambda _sid: None)
    _patch_chat(monkeypatch, "set_current_user_id", lambda _uid: None)
    _patch_chat(monkeypatch, "get_groups_from_provider_groups", lambda _groups: [])
    _patch_chat(monkeypatch, "get_supervisor_tool_agent_map", lambda _groups: {})
    _patch_chat(monkeypatch, "exclude_benchmark_document", lambda *_a, **_kw: None)
    yield
    chat._LOCAL_NON_STREAM_TURN_OWNERS.clear()
    chat._LOCAL_CANCEL_EVENTS.clear()
    chat._LOCAL_SESSION_OWNERS.clear()
    chat.executable_run_manager._runs.clear()
    chat.executable_run_manager._active_session_run_ids.clear()


def test_update_session_reading_files_request_validates_mode_consistency():
    explicit = UpdateSessionReadingFilesRequest(reading_file_ids=[])
    assert explicit.reading_customized is True
    assert explicit.reading_file_ids == []

    reset_null = UpdateSessionReadingFilesRequest(reading_file_ids=None)
    assert reset_null.reading_customized is False

    reset_flag = UpdateSessionReadingFilesRequest(reading_customized=False)
    assert reset_flag.reading_customized is False
    assert reset_flag.reading_file_ids is None

    with pytest.raises(ValidationError, match="reading_file_ids is required"):
        UpdateSessionReadingFilesRequest(reading_customized=True, reading_file_ids=None)

    with pytest.raises(ValidationError, match="must be null or omitted"):
        UpdateSessionReadingFilesRequest(reading_customized=False, reading_file_ids=[])


@pytest.mark.asyncio
async def test_create_session_exposes_default_uncustomized_reading_fields(monkeypatch):
    doc_id = uuid4()
    repo = _InMemoryChatRepo(visible_documents={doc_id})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": str(doc_id), "filename": "paper.pdf"}),
    )

    response = await chat_sessions.create_session(
        CreateSessionRequest(chat_kind=ASSISTANT_CHAT_KIND),
        db=_db_stub(),
        user={"sub": "user-1"},
    )

    assert response.active_document_id == str(doc_id)
    assert response.reading_customized is False
    assert response.reading_document_id is None
    assert response.reading_file_ids is None


@pytest.mark.asyncio
async def test_patch_reading_files_enforces_owner_check_and_validation(monkeypatch):
    doc_id = uuid4()
    main_id = str(uuid4())
    supp_id = str(uuid4())
    session = _session(session_id="sess-own", user_auth_sub="owner-1", active_document_id=doc_id)
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_id})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(monkeypatch, "reconcile_session_reading_summary", lambda *_a, **_kw: (False, None, None))

    # Another user cannot read or mutate owner-1's session (404, no existence leak).
    with pytest.raises(HTTPException) as other_exc:
        await chat_sessions.update_session_reading_files(
            "sess-own",
            UpdateSessionReadingFilesRequest(reading_file_ids=[main_id]),
            db=_db_stub(),
            user={"sub": "other-user"},
        )
    assert other_exc.value.status_code == 404

    # Non-ready / foreign file ID rejected with 400.
    def _reject_invalid(*_args, **_kwargs):
        raise ValueError(
            "All selected reading files must be ready files belonging to the session's active document"
        )

    _patch_chat(monkeypatch, "validate_and_order_selected_file_ids", _reject_invalid)
    with pytest.raises(HTTPException) as bad_file_exc:
        await chat_sessions.update_session_reading_files(
            "sess-own",
            UpdateSessionReadingFilesRequest(reading_file_ids=[supp_id]),
            db=_db_stub(),
            user={"sub": "owner-1"},
        )
    assert bad_file_exc.value.status_code == 400
    assert "ready files" in bad_file_exc.value.detail

    # Explicit empty selection [] is persisted cleanly.
    _patch_chat(monkeypatch, "validate_and_order_selected_file_ids", lambda *_a, **_kw: [])
    db = _db_stub()
    empty_resp = await chat_sessions.update_session_reading_files(
        "sess-own",
        UpdateSessionReadingFilesRequest(reading_file_ids=[]),
        db=db,
        user={"sub": "owner-1"},
    )
    assert empty_resp.session.reading_customized is True
    assert empty_resp.session.reading_document_id == str(doc_id)
    assert empty_resp.session.reading_file_ids == []
    assert empty_resp.notice_message is None
    assert db.commits == ["commit"]


@pytest.mark.asyncio
async def test_patch_reading_files_appends_non_llm_notice_mid_chat_only(monkeypatch):
    doc_id = uuid4()
    main_id = str(uuid4())
    supp_id = str(uuid4())
    existing_user_msg = ChatMessageRecord(
        message_id=uuid4(),
        session_id="sess-mid",
        chat_kind=ASSISTANT_CHAT_KIND,
        turn_id="turn-1",
        role="user",
        message_type="text",
        content="Summarize methods",
        payload_json=None,
        trace_id=None,
        created_at=_now(),
    )
    session = _session(session_id="sess-mid", user_auth_sub="user-1", active_document_id=doc_id)
    repo = _InMemoryChatRepo(
        sessions=[session],
        visible_documents={doc_id},
        messages=[existing_user_msg],
    )
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(
        monkeypatch,
        "reconcile_session_reading_summary",
        lambda _db, *, session, **_kw: (
            (True, str(session.reading_document_id), list(session.reading_file_ids or ()))
            if session.reading_customized
            else (False, None, None)
        ),
    )
    _patch_chat(
        monkeypatch,
        "validate_and_order_selected_file_ids",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=supp_id, display_name="Table S1.xlsx", role="supplement")
        ],
    )

    resp = await chat_sessions.update_session_reading_files(
        "sess-mid",
        UpdateSessionReadingFilesRequest(reading_file_ids=[supp_id], record_notice=True),
        db=_db_stub(),
        user={"sub": "user-1"},
    )

    assert resp.session.reading_customized is True
    assert resp.session.reading_file_ids == [supp_id]
    assert resp.notice_message is not None
    assert resp.notice_message.message_type == READING_CHANGED_MESSAGE_TYPE
    assert resp.notice_message.content == "Now reading: Table S1.xlsx"

    # Re-submitting the identical selection does not spam duplicate divider notices.
    same_resp = await chat_sessions.update_session_reading_files(
        "sess-mid",
        UpdateSessionReadingFilesRequest(reading_file_ids=[supp_id], record_notice=True),
        db=_db_stub(),
        user={"sub": "user-1"},
    )
    assert same_resp.notice_message is None

    # Notice row is non-LLM: excluded from exchanges, title generation, and model_live context report.
    exchanges, pending = collect_durable_text_exchanges(repo.messages)
    assert exchanges == []
    assert pending == "Summarize methods"
    assert chat_common._build_title_sources_from_messages(repo.messages) == [
        chat_common.ChatTitleSource(role="user", content="Summarize methods")
    ]
    report = build_chat_context_report(
        repository=repo,
        session_id="sess-mid",
        user_auth_sub="user-1",
    )
    notice_rows = [row for row in report["messages"] if row["message_type"] == READING_CHANGED_MESSAGE_TYPE]
    assert len(notice_rows) == 1
    assert notice_rows[0]["model_live"] is False
    assert notice_rows[0]["replay_content_chars"] == 0

    # Resetting back to default clears customization and records a notice.
    reset_resp = await chat_sessions.update_session_reading_files(
        "sess-mid",
        UpdateSessionReadingFilesRequest(reading_customized=False, record_notice=True),
        db=_db_stub(),
        user={"sub": "user-1"},
    )
    assert reset_resp.session.reading_customized is False
    assert reset_resp.session.reading_file_ids is None
    assert reset_resp.notice_message is not None
    assert reset_resp.notice_message.content == "Now reading: All ready files"
    assert main_id != supp_id


def test_reconciliation_drops_removed_files_keeps_new_supplements_unticked_and_resets_on_doc_switch():
    doc_a = uuid4()
    doc_b = uuid4()
    main_id = str(uuid4())
    supp1_id = str(uuid4())
    supp2_id = str(uuid4())

    # Customized to [main, supp1]; later supp1 is removed and supp2 is added.
    customized = _session(
        active_document_id=doc_a,
        reading_customized=True,
        reading_document_id=doc_a,
        reading_file_ids=(main_id, supp1_id),
    )
    resolved = resolve_session_reading(
        db=object(),
        session=customized,
        document_id=doc_a,
        user_auth_sub="user-1",
        ready_ids_by_document={doc_a: [main_id, supp2_id]},
    )
    assert resolved.customized is True
    assert resolved.file_ids == (main_id,)
    assert resolved.removed_file_ids == (supp1_id,)
    assert resolved.scope == SelectedFilesScope(str(doc_a), frozenset({main_id}))
    assert not resolved.is_empty_selection

    # Customized to only [supp1]; when supp1 is removed, reconciles to empty [] (never falls back to all files!).
    only_supp = _session(
        active_document_id=doc_a,
        reading_customized=True,
        reading_document_id=doc_a,
        reading_file_ids=(supp1_id,),
    )
    empty_after_removal = resolve_session_reading(
        db=object(),
        session=only_supp,
        document_id=doc_a,
        user_auth_sub="user-1",
        ready_ids_by_document={doc_a: [main_id]},
    )
    assert empty_after_removal.customized is True
    assert empty_after_removal.file_ids == ()
    assert empty_after_removal.is_empty_selection is True

    # Switching to doc_b cleanly treats doc_b as uncustomized (ALL_READY_FILES).
    switched = resolve_session_reading(
        db=object(),
        session=only_supp,
        document_id=doc_b,
        user_auth_sub="user-1",
        ready_ids_by_document={doc_b: [str(uuid4())]},
    )
    assert switched.customized is False
    assert switched.file_ids is None
    assert switched.scope is ReadingScope.ALL_READY_FILES
    assert not switched.is_empty_selection


@pytest.mark.asyncio
async def test_chat_and_chat_stream_enforce_selected_scope_and_reject_empty_with_400(monkeypatch):
    doc_id = uuid4()
    main_id = str(uuid4())
    supp_id = str(uuid4())

    empty_session = _session(
        session_id="sess-empty",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(),
    )
    subset_session = _session(
        session_id="sess-subset",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(supp_id,),
    )
    repo = _InMemoryChatRepo(
        sessions=[empty_session, subset_session],
        visible_documents={doc_id},
    )
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": str(doc_id), "filename": "paper.pdf"}),
    )
    monkeypatch.setattr(
        "src.lib.chat_reading_files.list_ready_paper_files",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=main_id, display_name="paper.pdf", role="main"),
            ReadyPaperFile(file_id=supp_id, display_name="Table S1.xlsx", role="supplement"),
        ],
    )

    observed_scopes: list[ReadingScope | SelectedFilesScope] = []

    async def _fake_run_agent_streamed(**_kwargs):
        observed_scopes.append(current_reading_scope())
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-1"}}
        await asyncio.sleep(0)
        observed_scopes.append(current_reading_scope())
        yield {"type": "RUN_FINISHED", "data": {"response": "ok"}}

    _patch_chat(monkeypatch, "run_agent_streamed", _fake_run_agent_streamed)

    # 1) /chat with empty selection -> HTTP 400, agent never runs, zero user row appended.
    with pytest.raises(HTTPException) as non_stream_exc:
        await chat_stream.chat_endpoint(
            ChatMessage(message="Read paper", session_id="sess-empty"),
            user={"sub": "user-1", "cognito:groups": []},
            db=_db_stub(),
        )
    assert non_stream_exc.value.status_code == 400
    assert non_stream_exc.value.detail == EMPTY_READING_SELECTION_ERROR_DETAIL
    assert observed_scopes == []
    assert repo.append_calls == []

    # 2) /chat/stream with empty selection -> HTTP 400, agent never runs, zero user row appended.
    with pytest.raises(HTTPException) as stream_exc:
        await chat_stream.chat_stream_endpoint(
            ChatMessage(message="Read paper", session_id="sess-empty"),
            user={"sub": "user-1", "cognito:groups": []},
            db=_db_stub(),
        )
    assert stream_exc.value.status_code == 400
    assert stream_exc.value.detail == EMPTY_READING_SELECTION_ERROR_DETAIL
    assert observed_scopes == []
    assert repo.append_calls == []

    # 3) /chat with subset -> runs under SelectedFilesScope(doc_id, {supp_id}) across yields.
    expected_scope = SelectedFilesScope(str(doc_id), frozenset({supp_id}))
    resp = await chat_stream.chat_endpoint(
        ChatMessage(message="Read supplement", session_id="sess-subset"),
        user={"sub": "user-1", "cognito:groups": []},
        db=_db_stub(),
    )
    assert resp.response == "ok"
    assert observed_scopes == [expected_scope, expected_scope]
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES

    # 4) /chat/stream with subset -> runs under SelectedFilesScope(doc_id, {supp_id}) across yields.
    _patch_chat(
        monkeypatch,
        "_persist_completed_chat_stream_turn",
        lambda **_kw: ChatMessageRecord(
            message_id=uuid4(),
            session_id="sess-subset",
            chat_kind=ASSISTANT_CHAT_KIND,
            turn_id="t-stream",
            role="assistant",
            message_type="text",
            content="ok",
            payload_json=None,
            trace_id="trace-1",
            created_at=_now(),
        ),
    )
    stream_resp = await chat_stream.chat_stream_endpoint(
        ChatMessage(message="Stream supplement", session_id="sess-subset"),
        user={"sub": "user-1", "cognito:groups": []},
        db=_db_stub(),
    )
    events = await _consume_sse(stream_resp)
    assert any(event.get("type") == "turn_completed" for event in events)
    assert observed_scopes == [expected_scope] * 4
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES


@pytest.mark.asyncio
async def test_execute_flow_enforces_selected_scope_and_rejects_empty_with_400(monkeypatch):
    doc_id = uuid4()
    other_doc_id = uuid4()
    flow_id = uuid4()
    supp_id = str(uuid4())

    empty_session = _session(
        session_id="sess-flow-empty",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(),
    )
    subset_session = _session(
        session_id="sess-flow-subset",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(supp_id,),
    )
    repo = _InMemoryChatRepo(
        sessions=[empty_session, subset_session],
        visible_documents={doc_id, other_doc_id},
    )
    flow = SimpleNamespace(
        id=flow_id,
        name="Gene Flow",
        flow_definition={"nodes": [], "edges": []},
        execution_count=0,
        last_executed_at=None,
    )
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(monkeypatch, "get_visible_flow", lambda *_a, **_kw: flow)
    _patch_chat(monkeypatch, "exclude_benchmark_document", lambda *_a, **_kw: None)
    _patch_chat(monkeypatch, "flow_execution_revision_findings", lambda *_a, **_kw: [])
    _patch_chat(monkeypatch, "inaccessible_flow_agent_keys", lambda *_a, **_kw: [])
    _patch_chat(
        monkeypatch,
        "require_owned_document",
        lambda *_a, **_kw: SimpleNamespace(filename="paper.pdf"),
    )
    _patch_chat(monkeypatch, "_resolve_session_create_active_document", lambda **_kw: (doc_id, None))
    _patch_chat(monkeypatch, "_persist_execute_flow_runtime_state", lambda **_kw: None)
    _patch_chat(monkeypatch, "_persist_completed_execute_flow_turn", lambda **_kw: None)
    monkeypatch.setattr(
        "src.lib.chat_reading_files.list_ready_paper_files",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=supp_id, display_name="Table S1.xlsx", role="supplement"),
        ],
    )

    observed_scopes: list[ReadingScope | SelectedFilesScope] = []

    async def _fake_execute_flow(**_kwargs):
        observed_scopes.append(current_reading_scope())
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-flow"}}
        yield {
            "type": "FLOW_FINISHED",
            "data": {
                "flow_id": str(flow_id),
                "flow_name": "Gene Flow",
                "status": "completed",
                "output_status": "chat",
                "final_user_output": "done",
            },
        }

    _patch_chat(monkeypatch, "execute_flow", _fake_execute_flow)

    # 1) Empty selection on active paper -> HTTP 400 before flow executes or increments execution_count.
    with pytest.raises(HTTPException) as exc:
        await chat_execute_flow.execute_flow_endpoint(
            ExecuteFlowRequest(flow_id=flow_id, session_id="sess-flow-empty", document_id=doc_id),
            db=_db_stub(),
            user={"sub": "user-1", "cognito:groups": []},
        )
    assert exc.value.status_code == 400
    assert exc.value.detail == EMPTY_READING_SELECTION_ERROR_DETAIL
    assert flow.execution_count == 0
    assert observed_scopes == []

    # 2) Same session targeting a DIFFERENT paper -> uncustomized ALL_READY_FILES, succeeds!
    other_resp = await chat_execute_flow.execute_flow_endpoint(
        ExecuteFlowRequest(flow_id=flow_id, session_id="sess-flow-empty", document_id=other_doc_id),
        db=_db_stub(),
        user={"sub": "user-1", "cognito:groups": []},
    )
    await _consume_sse(other_resp)
    assert observed_scopes == [ReadingScope.ALL_READY_FILES]
    assert flow.execution_count == 1

    # 3) Subset selection -> executes under SelectedFilesScope(doc_id, {supp_id}).
    subset_resp = await chat_execute_flow.execute_flow_endpoint(
        ExecuteFlowRequest(flow_id=flow_id, session_id="sess-flow-subset", document_id=doc_id),
        db=_db_stub(),
        user={"sub": "user-1", "cognito:groups": []},
    )
    await _consume_sse(subset_resp)
    assert observed_scopes == [
        ReadingScope.ALL_READY_FILES,
        SelectedFilesScope(str(doc_id), frozenset({supp_id})),
    ]
    assert flow.execution_count == 2
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES


@pytest.mark.asyncio
async def test_runner_records_both_selected_file_ids_and_files_read_in_langfuse_metadata(monkeypatch):
    doc_id = str(uuid4())
    main_id = str(uuid4())
    supp_id = str(uuid4())

    captured_start_metadata: list[dict] = []
    captured_span_updates: list[dict] = []

    class _FakeSpan:
        trace_id = "trace-reading-meta"
        id = "obs-1"

        def update(self, **kwargs):
            captured_span_updates.append(kwargs)

        def set_trace_io(self, **_kwargs):
            return None

    class _FakeSpanCM:
        def __enter__(self):
            return _FakeSpan()

        def __exit__(self, *_args):
            return False

    class _FakeLangfuse:
        def start_as_current_observation(self, **kwargs):
            captured_start_metadata.append(dict(kwargs.get("metadata") or {}))
            return _FakeSpanCM()

    class _NoopCM:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    monkeypatch.setattr(runner, "get_langfuse", lambda: _FakeLangfuse())
    monkeypatch.setattr(runner, "propagate_attributes", lambda **_kw: _NoopCM())
    monkeypatch.setattr(runner, "flush_langfuse", lambda: None)
    monkeypatch.setattr(runner, "flush_agent_configs", lambda _span: 0)
    monkeypatch.setattr(runner, "_log_used_prompts_to_db", lambda **_kw: 0)
    monkeypatch.setattr(runner, "start_extraction_trace_run", lambda **_kw: None)
    monkeypatch.setattr(runner, "clear_extraction_trace_run", lambda: None)
    monkeypatch.setattr(runner, "write_stream_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "provider_context_preflight", lambda **_kw: None)
    monkeypatch.setattr(runner, "SessionLocal", lambda: _NoopCM())
    monkeypatch.setattr(
        runner,
        "files_read_for_result",
        lambda _db, **_kw: [
            {"file_id": supp_id, "file_name": "Table S1.xlsx"},
        ],
    )

    async def _fake_review_stream(**_kwargs):
        yield {"type": "RUN_FINISHED", "data": {"response": "done", "response_length": 4}}

    monkeypatch.setattr(runner, "_run_agent_with_chat_review", _fake_review_stream)

    doc_ctx = DocumentContext(
        document_id=doc_id,
        user_id="user-1",
        document_name="paper.pdf",
        hierarchy={"sections": [], "top_level_sections": []},
        sections=[],
        readable_file_ids=(supp_id,),
    )
    fake_agent = SimpleNamespace(name="Test Supervisor", model="gpt-5")

    with reading_scope(SelectedFilesScope(doc_id, frozenset({supp_id}))):
        events = [
            event
            async for event in runner.run_agent_streamed(
                context_messages=[{"role": "user", "content": "Check table S1"}],
                user_id="user-1",
                session_id="sess-meta",
                document_id=doc_id,
                document_name="paper.pdf",
                agent=fake_agent,
                doc_context=doc_ctx,
            )
        ]

    assert any(event.get("type") == "RUN_FINISHED" for event in events)
    assert len(captured_start_metadata) == 1
    assert captured_start_metadata[0]["reading_scope"] == "selected_files"
    assert captured_start_metadata[0]["selected_file_ids"] == [supp_id]

    files_read_updates = [
        upd["metadata"]["files_read"]
        for upd in captured_span_updates
        if isinstance(upd.get("metadata"), dict) and "files_read" in upd["metadata"]
    ]
    assert files_read_updates == [[{"file_id": supp_id, "file_name": "Table S1.xlsx"}]]

    # Default ALL_READY_FILES run also records resolved selected_file_ids from DocumentContext.
    captured_start_metadata.clear()
    all_ready_ctx = DocumentContext(
        document_id=doc_id,
        user_id="user-1",
        document_name="paper.pdf",
        hierarchy={"sections": [], "top_level_sections": []},
        sections=[],
        readable_file_ids=(main_id, supp_id),
    )
    _ = [
        event
        async for event in runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "Check whole paper"}],
            user_id="user-1",
            session_id="sess-meta-all",
            document_id=doc_id,
            document_name="paper.pdf",
            agent=fake_agent,
            doc_context=all_ready_ctx,
        )
    ]
    assert captured_start_metadata[0]["reading_scope"] == "all_ready_files"
    assert captured_start_metadata[0]["selected_file_ids"] == [main_id, supp_id]


@pytest.mark.asyncio
async def test_chat_uses_single_owner_validated_document_snapshot_when_state_switches_mid_request(
    monkeypatch,
):
    doc_a = uuid4()
    doc_b = uuid4()
    supp_b = str(uuid4())
    session = _session(
        session_id="sess-race",
        user_auth_sub="user-1",
        active_document_id=doc_b,
        reading_customized=True,
        reading_document_id=doc_b,
        reading_file_ids=(supp_b,),
    )
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_a, doc_b})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    monkeypatch.setattr(
        "src.lib.chat_reading_files.list_ready_paper_files",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=supp_b, display_name="S1_B.xlsx", role="supplement"),
        ],
    )

    state = {"current": {"id": str(doc_a), "filename": "paper-a.pdf"}}
    read_count = 0

    def _get_doc(_uid):
        nonlocal read_count
        read_count += 1
        return state["current"]

    async def _provision_switching_doc(principal):
        # Another tab switches active document to doc_b while this request awaits provisioning.
        state["current"] = {"id": str(doc_b), "filename": "paper-b.pdf"}
        return SimpleNamespace(id=7, auth_sub=principal.raw_claims.get("sub"))

    _patch_chat(monkeypatch, "document_state", SimpleNamespace(get_document=_get_doc))
    _patch_chat(monkeypatch, "provision_user_async", _provision_switching_doc)

    captured_runs: list[tuple[str | None, str | None, ReadingScope | SelectedFilesScope]] = []

    async def _fake_stream(**kwargs):
        captured_runs.append((kwargs.get("document_id"), kwargs.get("document_name"), current_reading_scope()))
        yield {"type": "RUN_STARTED", "data": {"trace_id": "trace-race"}}
        yield {"type": "RUN_FINISHED", "data": {"response": "ok"}}

    _patch_chat(monkeypatch, "run_agent_streamed", _fake_stream)

    resp = await chat_stream.chat_endpoint(
        ChatMessage(message="Check paper", session_id="sess-race"),
        user={"sub": "user-1", "cognito:groups": []},
        db=_db_stub(),
    )
    assert resp.response == "ok"
    assert read_count == 1
    assert captured_runs == [
        (str(doc_b), "paper-b.pdf", SelectedFilesScope(str(doc_b), frozenset({supp_b}))),
    ]


@pytest.mark.asyncio
async def test_non_stream_chat_closes_route_generator_inside_reading_scope_on_early_error(monkeypatch):
    doc_id = uuid4()
    supp_id = str(uuid4())
    session = _session(
        session_id="sess-close",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(supp_id,),
    )
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_id})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(
        monkeypatch,
        "document_state",
        SimpleNamespace(get_document=lambda _uid: {"id": str(doc_id), "filename": "paper.pdf"}),
    )
    monkeypatch.setattr(
        "src.lib.chat_reading_files.list_ready_paper_files",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=supp_id, display_name="Table S1.xlsx", role="supplement"),
        ],
    )
    _patch_chat(monkeypatch, "_persist_failure_notice", lambda **_kw: ("turn_failed", "boom"))

    finalizer_scopes: list[ReadingScope | SelectedFilesScope] = []

    async def _failing_route(**_kwargs):
        try:
            yield {"type": "RUN_ERROR", "data": {"message": "provider failed", "error_type": "Err"}}
            yield {"type": "RUN_FINISHED", "data": {"response": "never"}}
        finally:
            finalizer_scopes.append(current_reading_scope())

    _patch_chat(monkeypatch, "_run_resolved_chat_route", _failing_route)

    with pytest.raises(HTTPException) as exc:
        await chat_stream.chat_endpoint(
            ChatMessage(message="Trigger error", session_id="sess-close"),
            user={"sub": "user-1", "cognito:groups": []},
            db=_db_stub(),
        )
    assert exc.value.status_code == 500
    assert finalizer_scopes == [SelectedFilesScope(str(doc_id), frozenset({supp_id}))]
    assert current_reading_scope() is ReadingScope.ALL_READY_FILES


@pytest.mark.asyncio
async def test_patch_reading_files_rejects_frozen_benchmark_document_even_for_empty_list(monkeypatch):
    doc_id = uuid4()
    session = _session(session_id="sess-bench", user_auth_sub="owner-1", active_document_id=doc_id)
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_id})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(monkeypatch, "reconcile_session_reading_summary", lambda *_a, **_kw: (False, None, None))

    def _reject_benchmark(_db, target_doc_id):
        assert target_doc_id == doc_id
        raise HTTPException(status_code=404, detail="Document not found")

    _patch_chat(monkeypatch, "exclude_benchmark_document", _reject_benchmark)

    with pytest.raises(HTTPException) as exc:
        await chat_sessions.update_session_reading_files(
            "sess-bench",
            UpdateSessionReadingFilesRequest(reading_file_ids=[]),
            db=_db_stub(),
            user={"sub": "owner-1"},
        )
    assert exc.value.status_code == 404
    assert exc.value.detail == "Document not found"


@pytest.mark.asyncio
async def test_patch_reading_files_sanitizes_db_errors_for_logs_and_sentry(monkeypatch, caplog):
    doc_id = uuid4()
    private_session = "private-session-redaction-8841"
    private_user = "private-user-redaction-7732"
    private_filename = "Private_Unpublished_Manuscript_2026.pdf"
    session = _session(
        session_id=private_session,
        user_auth_sub=private_user,
        active_document_id=doc_id,
    )
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_id})

    class _FakePsycopgFailure(Exception):
        pass

    def _explode(**_kwargs):
        orig = _FakePsycopgFailure(
            f"constraint failed for {private_filename} / {private_session} / {private_user}"
        )
        raise IntegrityError("UPDATE chat_sessions ...", {"filename": private_filename}, orig)

    repo.update_session_reading_files = _explode
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    _patch_chat(monkeypatch, "reconcile_session_reading_summary", lambda *_a, **_kw: (False, None, None))
    _patch_chat(monkeypatch, "validate_and_order_selected_file_ids", lambda *_a, **_kw: [])

    reported: list[tuple[BaseException, dict]] = []
    monkeypatch.setattr(
        http_errors,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    db = _db_stub()
    with caplog.at_level(logging.ERROR):
        with pytest.raises(HTTPException) as exc_info:
            await chat_sessions.update_session_reading_files(
                private_session,
                UpdateSessionReadingFilesRequest(reading_file_ids=[]),
                db=db,
                user={"sub": private_user},
            )

    assert exc_info.value.status_code == 500
    assert exc_info.value.detail == "Failed to update reading file selection"
    assert db.rollbacks == ["rollback"]
    assert len(reported) == 1
    reported_exc, _kwargs = reported[0]
    assert isinstance(reported_exc, chat_sessions._ChatReadingFilesDatabaseError)
    assert reported_exc.__traceback__ is not None
    assert reported_exc.__cause__ is None
    assert reported_exc.__context__ is None
    assert "_FakePsycopgFailure" in str(reported_exc)
    for sensitive in (private_filename, private_session, private_user):
        assert sensitive not in str(reported_exc)
        assert sensitive not in caplog.text


@pytest.mark.asyncio
async def test_rename_session_reconciles_reading_file_ids(monkeypatch):
    doc_id = uuid4()
    main_id = str(uuid4())
    removed_id = str(uuid4())
    session = _session(
        session_id="sess-rename",
        user_auth_sub="user-1",
        active_document_id=doc_id,
        reading_customized=True,
        reading_document_id=doc_id,
        reading_file_ids=(main_id, removed_id),
    )
    repo = _InMemoryChatRepo(sessions=[session], visible_documents={doc_id})
    _patch_chat(monkeypatch, "_get_chat_history_repository", lambda _db: repo)
    monkeypatch.setattr(
        "src.lib.chat_reading_files.list_ready_paper_files",
        lambda *_a, **_kw: [
            ReadyPaperFile(file_id=main_id, display_name="paper.pdf", role="main"),
        ],
    )

    response = await chat_sessions.rename_session(
        "sess-rename",
        RenameSessionRequest(title="Renamed chat"),
        db=_db_stub(),
        user={"sub": "user-1"},
    )
    assert response.session.title == "Renamed chat"
    assert response.session.reading_customized is True
    assert response.session.reading_file_ids == [main_id]

    # A failure while reconciling reading files during rename rolls back without committing.
    def _explode_reconcile(*_a, **_kw):
        raise RuntimeError("reading lookup failed")

    _patch_chat(monkeypatch, "reconcile_session_reading_summary", _explode_reconcile)
    failing_db = _db_stub()
    with pytest.raises(HTTPException) as err:
        await chat_sessions.rename_session(
            "sess-rename",
            RenameSessionRequest(title="Should rollback"),
            db=failing_db,
            user={"sub": "user-1"},
        )
    assert err.value.status_code == 500
    assert failing_db.commits == []
    assert failing_db.rollbacks == ["rollback"]


@pytest.mark.asyncio
async def test_reading_changed_divider_excluded_from_model_recall_and_agent_studio_inventory(monkeypatch):
    from src.lib.openai_agents import supervisor_context_tools as recall_tools

    user_msg = ChatMessageRecord(
        message_id=uuid4(),
        session_id="sess-recall",
        chat_kind=ASSISTANT_CHAT_KIND,
        turn_id="turn-1",
        role="user",
        message_type="text",
        content="Summarize paper",
        payload_json=None,
        trace_id=None,
        created_at=_now(),
    )
    divider_msg = ChatMessageRecord(
        message_id=uuid4(),
        session_id="sess-recall",
        chat_kind=ASSISTANT_CHAT_KIND,
        turn_id=None,
        role="assistant",
        message_type=READING_CHANGED_MESSAGE_TYPE,
        content="Now reading: Secret_Supplement_Title.xlsx",
        payload_json={"reading_customized": True, "reading_file_ids": []},
        trace_id=None,
        created_at=_now(),
    )
    session = _session(session_id="sess-recall", user_auth_sub="user-1")
    repo = _InMemoryChatRepo(sessions=[session], messages=[user_msg, divider_msg])

    # 1) Agent Studio conversation inventory excludes reading_changed dividers.
    convo = get_chat_conversation_payload(
        repository=repo,
        db=MagicMock(),
        session_id="sess-recall",
        user_auth_sub="user-1",
        cursor=None,
        limit=20,
    )
    assert convo["success"] is True
    assert [m["message_type"] for m in convo["messages"]] == ["text"]
    assert convo["total_message_count"] == 1

    # Direct turn/field lookup also excludes reading_changed.
    turn_payload = get_chat_turn_payload(
        repository=repo,
        db=MagicMock(),
        session_id="sess-recall",
        turn_id="turn-1",
        user_auth_sub="user-1",
        cursor=None,
        limit=20,
        message_id=str(divider_msg.message_id),
        field="content",
        start=0,
        max_chars=100,
        field_hash="deadbeef",
    )
    assert turn_payload["success"] is False

    # 2) Supervisor recall_chat_history helpers exclude reading_changed across all paths.
    monkeypatch.setattr(recall_tools, "_list_session_messages", lambda **_kw: [user_msg, divider_msg])
    assert [m.message_id for m in recall_tools._recall_visible_messages(session_id="sess-recall", user_id="user-1")] == [
        user_msg.message_id
    ]
    assert [m.message_id for m in recall_tools._exclude_compaction_messages([user_msg, divider_msg])] == [
        user_msg.message_id
    ]

    class _DummyDB:
        def close(self):
            return None

    monkeypatch.setattr(recall_tools, "SessionLocal", lambda: _DummyDB())
    monkeypatch.setattr(recall_tools, "ChatHistoryRepository", lambda _db: repo)
    assert (
        recall_tools._direct_recall_turn_messages(
            session_id="sess-recall",
            user_id="user-1",
            turn_ref=str(divider_msg.message_id),
        )
        == []
    )
    detail_raw = await recall_tools._recall_message_detail(
        session_id="sess-recall",
        user_id="user-1",
        message_id=str(divider_msg.message_id),
        message_field="content",
        content_cursor=None,
    )
    assert json.loads(detail_raw)["status"] == "not_found"


def test_build_agents_run_config_wires_selected_file_ids_consistently():
    doc_id = str(uuid4())
    file_a = str(uuid4())
    file_b = str(uuid4())
    fake_agent = SimpleNamespace(name="Test Supervisor")

    run_config = runner._build_agents_run_config(
        model_provider=object(),
        agent=fake_agent,
        trace_id="trace-cfg",
        session_id="sess-cfg",
        user_id="user-1",
        document_id=doc_id,
        document_name="paper.pdf",
        selected_file_ids=[file_a, file_b],
    )
    assert run_config.trace_metadata["reading_scope"] == "all_ready_files"
    assert run_config.trace_metadata["selected_file_ids"] == [file_a, file_b]


@pytest.mark.asyncio
async def test_runner_forwards_selected_file_ids_when_langfuse_disabled(monkeypatch):
    doc_id = str(uuid4())
    file_a = str(uuid4())
    file_b = str(uuid4())
    captured_selected: list[list[str] | None] = []

    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    monkeypatch.setattr(runner, "_log_used_prompts_to_db", lambda **_kw: 0)
    monkeypatch.setattr(runner, "start_extraction_trace_run", lambda **_kw: None)
    monkeypatch.setattr(runner, "clear_extraction_trace_run", lambda: None)
    monkeypatch.setattr(runner, "write_stream_event", lambda *_a, **_kw: None)
    monkeypatch.setattr(runner, "provider_context_preflight", lambda **_kw: None)

    async def _fake_review_stream(**kwargs):
        captured_selected.append(kwargs.get("selected_file_ids"))
        yield {"type": "RUN_FINISHED", "data": {"response": "done", "response_length": 4}}

    monkeypatch.setattr(runner, "_run_agent_with_chat_review", _fake_review_stream)

    doc_ctx = DocumentContext(
        document_id=doc_id,
        user_id="user-1",
        document_name="paper.pdf",
        hierarchy={"sections": [], "top_level_sections": []},
        sections=[],
        readable_file_ids=(file_a, file_b),
    )
    events = [
        event
        async for event in runner.run_agent_streamed(
            context_messages=[{"role": "user", "content": "Inspect whole paper"}],
            user_id="user-1",
            session_id="sess-no-langfuse",
            document_id=doc_id,
            document_name="paper.pdf",
            agent=SimpleNamespace(name="Test Supervisor", model="gpt-5"),
            doc_context=doc_ctx,
        )
    ]
    assert any(event.get("type") == "RUN_FINISHED" for event in events)
    assert captured_selected == [[file_a, file_b]]

