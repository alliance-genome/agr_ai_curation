"""Unit tests for feedback transcript capture and formatting helpers."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import cast
from uuid import uuid4

from src.lib.chat_history_repository import ASSISTANT_CHAT_KIND, ChatHistoryRepository, ChatMessageRecord
from src.lib.feedback import transcript as transcript_module


def _message(
    *,
    session_id: str,
    role: str,
    content: str,
    minute: int,
    chat_kind: str = ASSISTANT_CHAT_KIND,
    message_type: str = "text",
    payload_json=None,
) -> ChatMessageRecord:
    return ChatMessageRecord(
        message_id=uuid4(),
        session_id=session_id,
        chat_kind=chat_kind,
        turn_id=None,
        role=role,
        message_type=message_type,
        content=content,
        payload_json=payload_json,
        trace_id=None,
        created_at=datetime(2026, 4, 22, 12, minute, tzinfo=timezone.utc),
    )


class _Repository:
    def __init__(self, detail, pages):
        self._detail = detail
        self._pages = list(pages)
        self.calls: list[tuple[str, str, object]] = []

    def get_session_detail(self, *, session_id: str, user_auth_sub: str, message_limit: int):
        assert session_id == "session-1"
        assert user_auth_sub == "auth-sub-1"
        assert message_limit == transcript_module.TRANSCRIPT_PAGE_SIZE
        return self._detail

    def list_messages(
        self,
        *,
        session_id: str,
        user_auth_sub: str,
        chat_kind: str,
        limit: int,
        cursor,
    ):
        self.calls.append((session_id, chat_kind, cursor))
        assert session_id == "session-1"
        assert user_auth_sub == "auth-sub-1"
        assert chat_kind == ASSISTANT_CHAT_KIND
        assert limit == transcript_module.TRANSCRIPT_PAGE_SIZE
        assert self._pages
        return self._pages.pop(0)


def test_capture_feedback_conversation_transcript_collects_all_pages():
    detail = SimpleNamespace(
        session=SimpleNamespace(
            session_id="session-1",
            title="Saved title",
            generated_title="Generated title",
            effective_title="Saved title",
            active_document_id=None,
            created_at=datetime(2026, 4, 22, 12, 0, tzinfo=timezone.utc),
            updated_at=datetime(2026, 4, 22, 12, 5, tzinfo=timezone.utc),
            last_message_at=datetime(2026, 4, 22, 12, 6, tzinfo=timezone.utc),
            chat_kind="assistant_chat",
        ),
        messages=[
            _message(session_id="session-1", role="user", content="hello", minute=1),
        ],
        next_message_cursor="next-page-1",
    )
    pages = [
        SimpleNamespace(
            items=[
                _message(session_id="session-1", role="assistant", content="world", minute=2),
            ],
            next_cursor="next-page-2",
        ),
        SimpleNamespace(
            items=[
                _message(session_id="session-1", role="user", content="again", minute=3),
            ],
            next_cursor=None,
        ),
    ]
    repository = cast(ChatHistoryRepository, _Repository(detail, pages))

    transcript = transcript_module.capture_feedback_conversation_transcript(
        repository=repository,
        session_id="session-1",
        user_auth_sub="auth-sub-1",
    )

    assert transcript is not None
    assert transcript["message_count"] == 3
    assert transcript["session"]["session_id"] == "session-1"
    assert transcript["session"]["chat_kind"] == "assistant_chat"
    assert [message["content"] for message in transcript["messages"]] == ["hello", "world", "again"]
    assert repository.calls == [
        ("session-1", ASSISTANT_CHAT_KIND, "next-page-1"),
        ("session-1", ASSISTANT_CHAT_KIND, "next-page-2"),
    ]


def test_capture_feedback_conversation_transcript_hides_context_compaction_rows():
    detail = SimpleNamespace(
        session=SimpleNamespace(
            session_id="session-1",
            title=None,
            generated_title=None,
            effective_title=None,
            active_document_id=None,
            created_at=datetime(2026, 4, 22, 12, 0, tzinfo=timezone.utc),
            updated_at=datetime(2026, 4, 22, 12, 5, tzinfo=timezone.utc),
            last_message_at=datetime(2026, 4, 22, 12, 6, tzinfo=timezone.utc),
            chat_kind="assistant_chat",
        ),
        messages=[
            _message(session_id="session-1", role="user", content="hello", minute=1),
            _message(
                session_id="session-1",
                role="assistant",
                content="Compacted standard-chat model-live context projection",
                minute=2,
                message_type="context_compaction",
            ),
        ],
        next_message_cursor=None,
    )
    repository = cast(ChatHistoryRepository, _Repository(detail, pages=[]))

    transcript = transcript_module.capture_feedback_conversation_transcript(
        repository=repository,
        session_id="session-1",
        user_auth_sub="auth-sub-1",
    )

    assert transcript is not None
    assert transcript["message_count"] == 1
    assert [message["content"] for message in transcript["messages"]] == ["hello"]


def test_capture_feedback_conversation_transcript_returns_none_for_missing_session():
    repository = cast(ChatHistoryRepository, _Repository(detail=None, pages=[]))

    assert (
        transcript_module.capture_feedback_conversation_transcript(
            repository=repository,
            session_id="session-1",
            user_auth_sub="auth-sub-1",
        )
        is None
    )
    assert repository.calls == []


def test_format_feedback_transcript_section_uses_flow_assistant_memory_when_showing_full_snapshot():
    transcript = {
        "messages": [
            {"role": "user", "content": "turn 1"},
            {
                "role": "flow",
                "content": "summary",
                "payload_json": {transcript_module.FLOW_TRANSCRIPT_ASSISTANT_MESSAGE_KEY: "flow reply"},
            },
            {"role": "user", "content": "turn 2"},
            {"role": "assistant", "content": "reply 2"},
        ]
    }

    section = transcript_module.format_feedback_transcript_section(
        transcript=transcript,
        feedback_id="feedback-123",
    )

    assert section is not None
    assert "Conversation transcript snapshot:" in section
    assert "2. Assistant: flow reply" in section


def test_notification_truncates_only_the_displayed_turn():
    content = "x" * 501
    transcript = {"messages": [{"role": "user", "content": content}]}

    section = transcript_module.format_feedback_transcript_section(
        transcript=transcript, feedback_id="feedback-123",
    )

    assert section is not None
    assert section.splitlines()[-1] == "1. User: " + "x" * 497 + "..."
    assert transcript["messages"][0]["content"] == content


def test_format_feedback_transcript_section_includes_excerpt_for_long_transcript():
    transcript = {
        "messages": [
            {"role": "user", "content": "turn 1"},
            {"role": "assistant", "content": "reply 1"},
            {"role": "user", "content": "turn 2"},
            {"role": "assistant", "content": "reply 2"},
            {"role": "user", "content": "turn 3"},
            {"role": "assistant", "content": "reply 3"},
            {"role": "user", "content": "turn 4"},
            {"role": "assistant", "content": "reply 4"},
        ]
    }

    section = transcript_module.format_feedback_transcript_section(
        transcript=transcript,
        feedback_id="feedback-123",
    )

    assert section is not None
    assert "Conversation transcript excerpt:" in section
    assert "Full durable transcript stored on feedback report feedback-123." in section
    assert "1. User: turn 1" in section
    assert "... 2 middle turns omitted ..." in section
    assert "7. User: turn 4" in section
    assert "8. Assistant: reply 4" in section


def test_format_feedback_transcript_section_logs_malformed_entries_and_blank_roles(caplog):
    transcript = {
        "messages": [
            42,
            {"role": "", "content": "No role content"},
            {"role": "user", "content": "Visible user message"},
        ]
    }

    with caplog.at_level("WARNING"):
        section = transcript_module.format_feedback_transcript_section(
            transcript=transcript,
            feedback_id="feedback-123",
        )

    assert section is not None
    assert "1. Message: No role content" in section
    assert "2. User: Visible user message" in section
    assert "Skipping malformed feedback transcript entry at position 1 with type int" in caplog.text
    assert "Feedback transcript contained a message without a role" in caplog.text


def test_a_saved_feedback_transcript_never_contains_the_served_table_row_search_text():
    """The feedback transcript is persisted, emailed and read by TraceReview; it keeps
    evidence exactly as stored. The read-time search_text (PR #1096) is only served."""
    row = "| XS1 | 3 | 5 | 4.0 |"
    stored_payload = {
        "evidence_records": [{
            "entity": "zeta",
            "verified_quote": row,
            "page": 3,
            "section": "Results",
            "chunk_id": "chunk-3",
            "source_fragments": [{"text": row, "span_type": "table_row"}],
        }],
    }
    detail = SimpleNamespace(
        session=SimpleNamespace(
            session_id="session-1",
            title=None,
            generated_title=None,
            effective_title=None,
            active_document_id=None,
            created_at=datetime(2026, 11, 21, 12, 0, tzinfo=timezone.utc),
            updated_at=datetime(2026, 11, 21, 12, 5, tzinfo=timezone.utc),
            last_message_at=None,
            chat_kind="assistant_chat",
        ),
        messages=[_message(session_id="session-1", role="assistant", content="Answer.", minute=1,
                           payload_json=stored_payload)],
        next_message_cursor=None,
    )

    transcript = transcript_module.capture_feedback_conversation_transcript(
        repository=cast(ChatHistoryRepository, _Repository(detail, [])),
        session_id="session-1",
        user_auth_sub="auth-sub-1",
    )

    assert transcript is not None
    assert "search_text" not in str(transcript)
    assert transcript["messages"][0]["payload_json"] == stored_payload
