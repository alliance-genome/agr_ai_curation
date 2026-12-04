"""PostgreSQL persistence tests for chat session Reading file selection (KANBAN-2132)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import delete, inspect, text
from sqlalchemy.exc import IntegrityError

from src.lib.chat_context_report import build_chat_context_report
from src.lib.chat_history_repository import ASSISTANT_CHAT_KIND, ChatHistoryRepository
from src.lib.chat_reading_files import (
    READING_CHANGED_MESSAGE_TYPE,
    build_reading_changed_notice,
    list_ready_file_ids_by_document,
    reconcile_session_reading_summary,
    resolve_session_reading,
    validate_and_order_selected_file_ids,
)
from src.lib.document_files.readable import (
    ReadingScope,
    SelectedFilesScope,
    readable_files_in_session,
    reading_scope,
)
from src.lib.openai_agents.chat_compaction_session import DurableChatHistorySession
from src.models.sql.chat_session import ChatSession
from src.models.sql.database import SessionLocal, engine
from src.models.sql.pdf_document import (
    DISPLAY_MODE_LOCAL_PDF,
    DISPLAY_MODE_TEXT,
    DOCUMENT_KIND_BENCHMARK_FROZEN,
    FILE_ROLE_MAIN,
    FILE_ROLE_SUPPLEMENT,
    FILE_STATUS_PENDING,
    FILE_STATUS_READY,
    FILE_STATUS_REMOVED,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User
from src.services.document_access import exclude_benchmark_document


@pytest.fixture
def alembic_config() -> Config:
    config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
    command.upgrade(config, "head")
    return config


@pytest.fixture
def reading_fixture(alembic_config):
    """Create an owned paper with main + supplement files and clean up afterward."""

    suffix = uuid4().hex
    owner_sub = f"reading-owner-{suffix}"
    other_sub = f"reading-other-{suffix}"

    with SessionLocal() as db, db.begin():
        owner = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Owner")
        other = User(auth_sub=other_sub, email=f"{other_sub}@example.org", display_name="Other")
        db.add_all([owner, other])
        db.flush()

        doc_a = PDFDocument(
            id=uuid4(),
            filename="paper-a.pdf",
            user_id=owner.id,
            status="completed",
            next_chunk_index=30,
        )
        doc_b = PDFDocument(
            id=uuid4(),
            filename="paper-b.pdf",
            user_id=owner.id,
            status="completed",
            next_chunk_index=10,
        )
        other_doc = PDFDocument(
            id=uuid4(),
            filename="other.pdf",
            user_id=other.id,
            status="completed",
            next_chunk_index=10,
        )
        db.add_all([doc_a, doc_b, other_doc])
        db.flush()

        main_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_MAIN,
            display_name="paper-a.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-paper-a.pdf",
            file_hash=f"{suffix}00"[:64].ljust(64, "a"),
            file_size=1024,
            page_count=5,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        supp1_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name="Table S1.xlsx",
            status=FILE_STATUS_READY,
            tab_order=1,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=f"/tmp/{suffix}-table-s1.xlsx",
            file_hash=f"{suffix}01"[:64].ljust(64, "b"),
            file_size=512,
            chunk_index_start=10,
            chunk_index_end=19,
            chunk_count=10,
        )
        pending_a = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_a.id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name="Table S2.xlsx",
            status=FILE_STATUS_PENDING,
            tab_order=2,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=f"/tmp/{suffix}-table-s2.xlsx",
            file_hash=f"{suffix}02"[:64].ljust(64, "c"),
            file_size=512,
        )
        main_b = PDFDocumentFile(
            id=uuid4(),
            document_id=doc_b.id,
            role=FILE_ROLE_MAIN,
            display_name="paper-b.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-paper-b.pdf",
            file_hash=f"{suffix}03"[:64].ljust(64, "d"),
            file_size=1024,
            page_count=4,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        other_main = PDFDocumentFile(
            id=uuid4(),
            document_id=other_doc.id,
            role=FILE_ROLE_MAIN,
            display_name="other.pdf",
            status=FILE_STATUS_READY,
            tab_order=0,
            display_mode=DISPLAY_MODE_LOCAL_PDF,
            file_path=f"/tmp/{suffix}-other.pdf",
            file_hash=f"{suffix}04"[:64].ljust(64, "e"),
            file_size=1024,
            page_count=3,
            chunk_index_start=0,
            chunk_index_end=9,
            chunk_count=10,
        )
        db.add_all([main_a, supp1_a, pending_a, main_b, other_main])
        db.flush()

        fixture_data = {
            "owner_sub": owner_sub,
            "other_sub": other_sub,
            "owner_id": owner.id,
            "other_id": other.id,
            "doc_a": doc_a.id,
            "doc_b": doc_b.id,
            "other_doc": other_doc.id,
            "main_a": main_a.id,
            "supp1_a": supp1_a.id,
            "pending_a": pending_a.id,
            "main_b": main_b.id,
            "other_main": other_main.id,
        }

    try:
        yield fixture_data
    finally:
        with SessionLocal() as db, db.begin():
            db.execute(delete(ChatSession).where(ChatSession.user_auth_sub.in_([owner_sub, other_sub])))
            db.execute(delete(PDFDocument).where(PDFDocument.user_id.in_([fixture_data["owner_id"], fixture_data["other_id"]])))
            db.execute(delete(User).where(User.id.in_([fixture_data["owner_id"], fixture_data["other_id"]])))


def test_migration_f2132_schema_constraints_and_forward_only_downgrade(alembic_config):
    scripts = ScriptDirectory.from_config(alembic_config)
    assert len(scripts.get_heads()) == 1
    assert scripts.get_revision("f2132a1b2c3d") is not None
    with pytest.raises(RuntimeError, match="forward-only"):
        scripts.get_revision("f2132a1b2c3d").module.downgrade()

    inspector = inspect(engine)
    columns = {col["name"] for col in inspector.get_columns("chat_sessions")}
    assert {"reading_customized", "reading_document_id", "reading_file_ids"} <= columns

    fks = [
        fk
        for fk in inspector.get_foreign_keys("chat_sessions")
        if fk["constrained_columns"] == ["reading_document_id"]
    ]
    assert len(fks) == 1
    assert fks[0]["referred_table"] == "pdf_documents"
    assert (fks[0].get("options") or {}).get("ondelete") == "SET NULL"

    # CheckConstraint rejects inconsistent uncustomized row carrying reading_file_ids.
    bad_session_id = f"bad-reading-{uuid4().hex}"
    with SessionLocal() as db:
        db.add(
            ChatSession(
                session_id=bad_session_id,
                user_auth_sub="constraint-user",
                chat_kind=ASSISTANT_CHAT_KIND,
                reading_customized=False,
                reading_document_id=None,
                reading_file_ids=[],
            )
        )
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_session_reading_lifecycle_reconciliation_and_readable_files_enforcement(reading_fixture):
    owner_sub = reading_fixture["owner_sub"]
    doc_a = reading_fixture["doc_a"]
    doc_b = reading_fixture["doc_b"]
    main_a = reading_fixture["main_a"]
    supp1_a = reading_fixture["supp1_a"]
    pending_a = reading_fixture["pending_a"]
    main_b = reading_fixture["main_b"]
    other_main = reading_fixture["other_main"]
    session_id = f"reading-sess-{uuid4().hex}"

    # 1) New session defaults to uncustomized ALL_READY_FILES.
    with SessionLocal() as db, db.begin():
        repo = ChatHistoryRepository(db)
        session = repo.create_session(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            active_document_id=doc_a,
        )
        assert session.reading_customized is False
        assert session.reading_document_id is None
        assert session.reading_file_ids is None

        resolved = resolve_session_reading(db, session=session, document_id=doc_a, user_auth_sub=owner_sub)
        assert resolved.scope is ReadingScope.ALL_READY_FILES
        with reading_scope(resolved.scope):
            readable = readable_files_in_session(db, str(doc_a), owner_sub)
        assert [f.file_id for f in readable.files] == [str(main_a), str(supp1_a)]

        # Validation rejects pending, other-paper, and other-user file IDs.
        for invalid_id in (str(pending_a), str(main_b), str(other_main), "not-a-uuid"):
            with pytest.raises(ValueError):
                validate_and_order_selected_file_ids(
                    db,
                    document_id=doc_a,
                    user_auth_sub=owner_sub,
                    requested_file_ids=[invalid_id],
                )

        # Customize to [supp1_a] only (canonical order + deduplication).
        ordered = validate_and_order_selected_file_ids(
            db,
            document_id=doc_a,
            user_auth_sub=owner_sub,
            requested_file_ids=[str(supp1_a), str(supp1_a)],
        )
        assert [item.file_id for item in ordered] == [str(supp1_a)]
        updated = repo.update_session_reading_files(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            reading_customized=True,
            reading_document_id=doc_a,
            reading_file_ids=[item.file_id for item in ordered],
        )
        assert updated is not None
        assert updated.reading_customized is True
        assert updated.reading_file_ids == (str(supp1_a),)

    # 2) Newly ready supplement (pending_a -> ready) stays UNTICKED when session is customized!
    with SessionLocal() as db, db.begin():
        pending_row = db.get(PDFDocumentFile, pending_a)
        assert pending_row is not None
        pending_row.status = FILE_STATUS_READY
        pending_row.chunk_index_start = 20
        pending_row.chunk_index_end = 29
        pending_row.chunk_count = 10
        db.flush()

        repo = ChatHistoryRepository(db)
        session = repo.get_session(session_id=session_id, user_auth_sub=owner_sub)
        assert session is not None
        resolved = resolve_session_reading(db, session=session, document_id=doc_a, user_auth_sub=owner_sub)
        assert resolved.customized is True
        assert resolved.file_ids == (str(supp1_a),)
        assert resolved.scope == SelectedFilesScope(str(doc_a), frozenset({str(supp1_a)}))
        with reading_scope(resolved.scope):
            readable = readable_files_in_session(db, str(doc_a), owner_sub)
        assert [f.file_id for f in readable.files] == [str(supp1_a)]

        # Batch ready-file lookup matches single-document reconciliation.
        batched = list_ready_file_ids_by_document(db, document_ids=[doc_a], user_auth_sub=owner_sub)
        assert reconcile_session_reading_summary(
            db,
            session=session,
            user_auth_sub=owner_sub,
            ready_ids_by_document=batched,
        ) == (True, str(doc_a), [str(supp1_a)])

        # Switching to doc_b cleanly resolves as uncustomized ALL_READY_FILES.
        switched = resolve_session_reading(db, session=session, document_id=doc_b, user_auth_sub=owner_sub)
        assert switched.customized is False
        assert switched.scope is ReadingScope.ALL_READY_FILES

    # 3) Removing the only ticked supplement reconciles cleanly to [] (never falls back to all files!).
    with SessionLocal() as db, db.begin():
        supp1_row = db.get(PDFDocumentFile, supp1_a)
        assert supp1_row is not None
        supp1_row.status = FILE_STATUS_REMOVED
        db.flush()

        repo = ChatHistoryRepository(db)
        session = repo.get_session(session_id=session_id, user_auth_sub=owner_sub)
        assert session is not None
        resolved_after_removal = resolve_session_reading(
            db,
            session=session,
            document_id=doc_a,
            user_auth_sub=owner_sub,
        )
        assert resolved_after_removal.customized is True
        assert resolved_after_removal.file_ids == ()
        assert resolved_after_removal.removed_file_ids == (str(supp1_a),)
        assert resolved_after_removal.is_empty_selection is True
        assert reconcile_session_reading_summary(db, session=session, user_auth_sub=owner_sub) == (
            True,
            str(doc_a),
            [],
        )

    # 4) Deleting the customized paper executes ON DELETE SET NULL without violating constraints.
    with SessionLocal() as db, db.begin():
        doc_row = db.get(PDFDocument, doc_a)
        assert doc_row is not None
        db.delete(doc_row)
        db.flush()

        repo = ChatHistoryRepository(db)
        session = repo.get_session(session_id=session_id, user_auth_sub=owner_sub)
        assert session is not None
        assert session.active_document_id is None
        assert session.reading_document_id is None
        assert reconcile_session_reading_summary(db, session=session, user_auth_sub=owner_sub) == (
            False,
            None,
            None,
        )


@pytest.mark.asyncio
async def test_reading_changed_notice_persists_without_entering_llm_context(reading_fixture):
    owner_sub = reading_fixture["owner_sub"]
    doc_a = reading_fixture["doc_a"]
    main_a = reading_fixture["main_a"]
    session_id = f"reading-notice-{uuid4().hex}"

    t0 = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)
    with SessionLocal() as db, db.begin():
        repo = ChatHistoryRepository(db)
        repo.create_session(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            active_document_id=doc_a,
        )
        repo.append_message(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="user",
            content="First question",
            turn_id="turn-1",
            created_at=t0,
        )
        repo.append_message(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="assistant",
            content="First answer",
            turn_id="turn-1",
            created_at=t0 + timedelta(seconds=1),
        )
        content, payload = build_reading_changed_notice(
            document_id=doc_a,
            reading_customized=True,
            selected_files=validate_and_order_selected_file_ids(
                db,
                document_id=doc_a,
                user_auth_sub=owner_sub,
                requested_file_ids=[str(main_a)],
            ),
        )
        repo.append_message(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="assistant",
            message_type=READING_CHANGED_MESSAGE_TYPE,
            content=content,
            payload_json=payload,
            created_at=t0 + timedelta(seconds=2),
        )

    durable_session = DurableChatHistorySession(
        session_id=session_id,
        user_id=owner_sub,
        chat_kind=ASSISTANT_CHAT_KIND,
    )
    items = await durable_session.get_items()
    assert items == [
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
    ]

    with SessionLocal() as db:
        report = build_chat_context_report(
            repository=ChatHistoryRepository(db),
            session_id=session_id,
            user_auth_sub=owner_sub,
        )
        assert report is not None
        notice_rows = [
            row for row in report["messages"] if row["message_type"] == READING_CHANGED_MESSAGE_TYPE
        ]
        assert len(notice_rows) == 1
        assert notice_rows[0]["model_live"] is False
        assert notice_rows[0]["replay_content_chars"] == 0

        # Agent Studio search_chat_history must NOT match tokens appearing only in reading_changed dividers.
        from src.lib.agent_studio.chat_session import get_chat_session_page_payload

        divider_only_token = f"DividerOnlyFilename_{uuid4().hex[:8]}"
        repo = ChatHistoryRepository(db)
        repo.append_message(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="assistant",
            message_type=READING_CHANGED_MESSAGE_TYPE,
            content=f"Now reading: {divider_only_token}.xlsx",
            payload_json={"reading_customized": True, "reading_file_ids": [str(main_a)]},
            created_at=t0 + timedelta(seconds=3),
        )
        db.flush()

        hidden_search = get_chat_session_page_payload(
            repository=repo,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            cursor=None,
            limit=20,
            query=divider_only_token,
        )
        assert hidden_search["sessions"] == []
        assert hidden_search["total_sessions"] == 0

        visible_search = get_chat_session_page_payload(
            repository=repo,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            cursor=None,
            limit=20,
            query="First question",
        )
        assert [s["session_id"] for s in visible_search["sessions"]] == [session_id]
        assert visible_search["total_sessions"] == 1
        db.rollback()


def test_reset_reading_selection_writes_sql_null_and_reloads_uncustomized(reading_fixture):
    """Regression: JSONB(none_as_null=True) writes SQL NULL (not JSON 'null') on reset."""

    owner_sub = reading_fixture["owner_sub"]
    doc_a = reading_fixture["doc_a"]
    main_a = reading_fixture["main_a"]
    session_id = f"reading-reset-{uuid4().hex}"

    # 1) Create session and customize Reading to [main_a].
    with SessionLocal() as db, db.begin():
        repo = ChatHistoryRepository(db)
        repo.create_session(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            active_document_id=doc_a,
        )
        locked = repo.lock_session_for_update(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
        )
        assert locked is not None
        updated = repo.update_session_reading_files(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            reading_customized=True,
            reading_document_id=doc_a,
            reading_file_ids=[str(main_a)],
        )
        assert updated is not None
        assert updated.reading_customized is True
        assert updated.reading_file_ids == (str(main_a),)

    # 2) Reset to default -> must write SQL NULL (not JSONB 'null') and pass DB check constraints.
    with SessionLocal() as db, db.begin():
        repo = ChatHistoryRepository(db)
        reset = repo.update_session_reading_files(
            session_id=session_id,
            user_auth_sub=owner_sub,
            chat_kind=ASSISTANT_CHAT_KIND,
            reading_customized=False,
            reading_document_id=None,
            reading_file_ids=None,
        )
        assert reset is not None
        assert reset.reading_customized is False
        assert reset.reading_document_id is None
        assert reset.reading_file_ids is None

    # 3) Reload in a fresh session and verify raw SQL IS NULL + ALL_READY_FILES behavior.
    with SessionLocal() as db:
        is_sql_null = db.scalar(
            text(
                "SELECT reading_file_ids IS NULL FROM chat_sessions WHERE session_id = :sid"
            ),
            {"sid": session_id},
        )
        assert is_sql_null is True
        reloaded = ChatHistoryRepository(db).get_session(
            session_id=session_id,
            user_auth_sub=owner_sub,
        )
        assert reloaded is not None
        assert reloaded.reading_customized is False
        assert reloaded.reading_document_id is None
        assert reloaded.reading_file_ids is None
        resolved = resolve_session_reading(
            db,
            session=reloaded,
            document_id=doc_a,
            user_auth_sub=owner_sub,
        )
        assert resolved.customized is False
        assert resolved.scope is ReadingScope.ALL_READY_FILES


def test_frozen_benchmark_document_is_excluded_from_chat_reading_visibility(reading_fixture):
    from fastapi import HTTPException

    owner_sub = reading_fixture["owner_sub"]
    owner_id = reading_fixture["owner_id"]
    suffix = uuid4().hex
    frozen_doc_id = uuid4()
    frozen_file_id = uuid4()

    with SessionLocal() as db, db.begin():
        frozen_doc = PDFDocument(
            id=frozen_doc_id,
            filename="frozen-paper.pdf",
            user_id=owner_id,
            status="completed",
            document_kind=DOCUMENT_KIND_BENCHMARK_FROZEN,
            next_chunk_index=10,
        )
        db.add(frozen_doc)
        db.flush()
        db.add(
            PDFDocumentFile(
                id=frozen_file_id,
                document_id=frozen_doc_id,
                role=FILE_ROLE_MAIN,
                display_name="frozen-paper.pdf",
                status=FILE_STATUS_READY,
                tab_order=0,
                display_mode=DISPLAY_MODE_LOCAL_PDF,
                file_path=f"/tmp/{suffix}-frozen.pdf",
                file_hash=f"{suffix}99"[:64].ljust(64, "f"),
                file_size=1024,
                page_count=2,
                chunk_index_start=0,
                chunk_index_end=9,
                chunk_count=10,
            )
        )

    with SessionLocal() as db:
        repo = ChatHistoryRepository(db)
        assert (
            repo.get_visible_document_id(
                document_id=frozen_doc_id,
                user_auth_sub=owner_sub,
            )
            is None
        )
        with pytest.raises(HTTPException) as exc_info:
            exclude_benchmark_document(db, frozen_doc_id)
        assert exc_info.value.status_code == 404
        with pytest.raises(ValueError, match="ready files"):
            validate_and_order_selected_file_ids(
                db,
                document_id=frozen_doc_id,
                user_auth_sub=owner_sub,
                requested_file_ids=[str(frozen_file_id)],
            )

