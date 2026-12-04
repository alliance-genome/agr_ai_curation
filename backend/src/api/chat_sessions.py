# ruff: noqa: F403,F405
"""Durable chat session and conversation endpoints."""

from .chat_common import *
from ..lib.chat_context_report import build_chat_context_report
from ..lib.openai_agents.chat_compaction_session import CHAT_CONTEXT_COMPACTION_MESSAGE_TYPE
from ..lib.agent_studio.application_events import APPLICATION_EVENT_MESSAGE_TYPE
from ..lib.chat_history_repository import BENCHMARK_ASSISTANT_CHAT_KIND
from ..services.document_access import exclude_benchmark_document


class _ChatReadingFilesDatabaseError(RuntimeError):
    """Sanitized database failure safe for logs and Sentry."""


def _sanitized_reading_files_db_error(exc: Exception) -> _ChatReadingFilesDatabaseError:
    orig = getattr(exc, "orig", None)
    orig_type_name = type(orig).__name__ if orig is not None else type(exc).__name__
    try:
        raise _ChatReadingFilesDatabaseError(
            f"Chat reading-file selection update failed ({orig_type_name})"
        ) from None
    except _ChatReadingFilesDatabaseError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


@router.post("/chat/session", response_model=SessionResponse)
async def create_session(
    request: CreateSessionRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
):
    """Create and persist one durable chat session for the authenticated user."""

    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)
    session_id = str(uuid.uuid4())
    active_document_id, active_document = _resolve_session_create_active_document(
        repository=repository,
        user_id=user_id,
    )

    try:
        session = repository.create_session(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=request.chat_kind,
            active_document_id=active_document_id,
        )
        db.commit()
    except Exception as exc:
        logger.error(
            "Failed to create durable chat session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to create chat session",
            exc=exc,
        )

    logger.info(
        "Created durable chat session: %s",
        session_id,
        extra={"session_id": session_id, "user_id": user_id},
    )
    return SessionResponse(
        session_id=session.session_id,
        created_at=session.created_at,
        updated_at=session.updated_at,
        title=session.title,
        active_document_id=str(session.active_document_id) if session.active_document_id else None,
        active_document=active_document,
        reading_customized=session.reading_customized,
        reading_document_id=(
            str(session.reading_document_id) if session.reading_document_id else None
        ),
        reading_file_ids=(
            list(session.reading_file_ids)
            if session.reading_customized and session.reading_file_ids is not None
            else None
        ),
    )

@router.get("/chat/status")
async def chat_status(user: Dict[str, Any] = get_auth_dependency()):
    """Check the status of the chat service."""
    import os
    return {
        "service": "chat",
        "status": "ready",
        "engine": "openai-agents-sdk",
        "openai_key_configured": bool(os.getenv("OPENAI_API_KEY"))
    }


# Conversation History Endpoints

@router.get("/chat/conversation", response_model=ConversationStatusResponse)
async def get_conversation_status(
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
) -> ConversationStatusResponse:
    """Get the current conversation status and memory statistics for the authenticated user."""
    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)

    try:
        latest_session = _latest_visible_chat_session(repository, user_id=user_id)
        stats = _build_durable_conversation_stats(
            repository,
            user_id=user_id,
            current_session=latest_session,
        )
        return ConversationStatusResponse(
            is_active=latest_session is not None,
            conversation_id=latest_session.session_id if latest_session is not None else None,
            memory_stats=stats,
            message="Conversation status retrieved successfully",
        )
    except Exception as e:
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to retrieve conversation status",
            log_message="Failed to get conversation status",
            exc=e,
        )


@router.post("/chat/conversation/reset", response_model=ConversationResetResponse)
async def reset_conversation(
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
) -> ConversationResetResponse:
    """Reset the conversation memory for the authenticated user and start a new conversation."""
    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)

    try:
        active_document_id, _active_document = _resolve_session_create_active_document(
            repository=repository,
            user_id=user_id,
        )
        new_session_id = str(uuid.uuid4())
        new_session = repository.create_session(
            session_id=new_session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
            active_document_id=active_document_id,
        )
        db.commit()
        stats = _build_durable_conversation_stats(
            repository,
            user_id=user_id,
            current_session=new_session,
        )
        return ConversationResetResponse(
            success=True,
            message="Conversation reset successfully. Use the provided session_id for the next message.",
            memory_stats=stats,
            session_id=new_session_id,
        )
    except Exception as e:
        db.rollback()
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to reset conversation",
            log_message="Failed to reset conversation",
            exc=e,
        )


@router.get("/chat/history/{session_id}", response_model=ChatSessionDetailResponse)
async def get_session_history(
    session_id: str,
    message_limit: int = Query(100, ge=1, le=200),
    message_cursor: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
    background_tasks: BackgroundTasks = None,
):
    """Return one durable chat session plus one page of persisted transcript rows."""

    user_id = _require_user_sub(user)
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    repository = _get_chat_history_repository(db)

    try:
        detail = repository.get_session_detail(
            session_id=session_id,
            user_auth_sub=user_id,
            message_limit=message_limit,
            message_cursor=_decode_message_cursor(message_cursor),
            excluded_message_types={CHAT_CONTEXT_COMPACTION_MESSAGE_TYPE, APPLICATION_EVENT_MESSAGE_TYPE},
        )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=400,
            detail="Invalid chat history request",
            log_message=f"Failed to load chat history for session {session_id}",
            exc=exc,
            level=logging.WARNING,
        )
    if detail is None or detail.session.chat_kind == BENCHMARK_ASSISTANT_CHAT_KIND:
        raise HTTPException(status_code=404, detail="Chat session not found")

    active_document = await _load_session_active_document(
        user_id=user_id,
        active_document_id=detail.session.active_document_id,
    )
    generated_title = None
    if detail.session.effective_title is None:
        if message_cursor is None:
            generated_title = _generate_title_from_messages(detail.messages)
        _queue_chat_title_backfill(
            background_tasks,
            session_id=session_id,
            user_id=user_id,
            preferred_generated_title=generated_title,
        )
    reading_override = reconcile_session_reading_summary(
        db,
        session=detail.session,
        user_auth_sub=user_id,
    )
    return ChatSessionDetailResponse(
        session=_serialize_session(
            detail.session,
            title_override=generated_title,
            reading_override=reading_override,
        ),
        active_document=active_document,
        messages=_serialize_transcript_messages(detail.messages, db, user_id),
        message_limit=message_limit,
        next_message_cursor=_encode_message_cursor(detail.next_message_cursor),
    )


@router.get("/chat/sessions/{session_id}/context-report", response_model=ChatContextReportResponse)
async def get_session_context_report(
    session_id: str,
    chat_kind: Literal["assistant_chat", "agent_studio"] = Query("assistant_chat"),
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
) -> ChatContextReportResponse:
    """Return a raw-payload-free size report for durable chat replay context."""

    user_id = _require_user_sub(user)
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    repository = _get_chat_history_repository(db)

    try:
        report = build_chat_context_report(
            repository=repository,
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=chat_kind,
        )
    except ChatHistorySessionNotFoundError:
        raise HTTPException(status_code=404, detail="Chat session not found")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if report is None:
        raise HTTPException(status_code=404, detail="Chat session not found")
    return ChatContextReportResponse(**report)


@router.get("/chat/history", response_model=ChatSessionListResponse)
async def get_all_sessions_stats(
    chat_kind: Literal["assistant_chat", "agent_studio", "all"] = Query(...),
    limit: int = Query(20, ge=1, le=100),
    cursor: Optional[str] = Query(None),
    query: Optional[str] = Query(None),
    document_id: Optional[str] = Query(None),
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
    background_tasks: BackgroundTasks = None,
):
    """Browse or search durable chat sessions visible to the authenticated user."""

    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)
    normalized_query = query.strip() if query is not None else None
    if query is not None and not normalized_query:
        raise HTTPException(status_code=400, detail="query cannot be blank")

    active_document_id = _parse_document_filter(document_id)
    decoded_cursor = _decode_session_cursor(cursor)

    try:
        if normalized_query:
            page = repository.search_sessions(
                require_messages=True,
                user_auth_sub=user_id,
                chat_kind=chat_kind,
                query=normalized_query,
                limit=limit,
                cursor=decoded_cursor,
                active_document_id=active_document_id,
            )
            total_sessions = repository.count_sessions(
                require_messages=True,
                user_auth_sub=user_id,
                chat_kind=chat_kind,
                query=normalized_query,
                active_document_id=active_document_id,
            )
        else:
            page = repository.list_sessions(
                require_messages=True,
                user_auth_sub=user_id,
                chat_kind=chat_kind,
                limit=limit,
                cursor=decoded_cursor,
                active_document_id=active_document_id,
            )
            total_sessions = repository.count_sessions(
                require_messages=True,
                user_auth_sub=user_id,
                chat_kind=chat_kind,
                active_document_id=active_document_id,
            )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=400,
            detail="Invalid chat history query",
            log_message=f"Failed to list chat history for user {user_id}",
            exc=exc,
            level=logging.WARNING,
        )

    for session in page.items:
        if session.effective_title is None:
            _queue_chat_title_backfill(
                background_tasks,
                session_id=session.session_id,
                user_id=user_id,
            )

    customized_document_ids = {
        session.active_document_id
        for session in page.items
        if (
            session.reading_customized
            and session.active_document_id is not None
            and session.reading_document_id == session.active_document_id
            and session.reading_file_ids
        )
    }
    ready_ids_by_document = (
        list_ready_file_ids_by_document(
            db,
            document_ids=customized_document_ids,
            user_auth_sub=user_id,
        )
        if customized_document_ids
        else {}
    )

    return ChatSessionListResponse(
        chat_kind=chat_kind,
        total_sessions=total_sessions,
        limit=limit,
        query=normalized_query,
        document_id=str(active_document_id) if active_document_id else None,
        next_cursor=_encode_session_cursor(page.next_cursor),
        sessions=[
            _serialize_session(
                session,
                reading_override=reconcile_session_reading_summary(
                    db,
                    session=session,
                    user_auth_sub=user_id,
                    ready_ids_by_document=ready_ids_by_document,
                ),
            )
            for session in page.items
        ],
    )


@router.patch("/chat/session/{session_id}", response_model=RenameSessionResponse)
async def rename_session(
    session_id: str,
    request: RenameSessionRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
):
    """Rename one durable chat session visible to the authenticated user."""

    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)

    try:
        session = repository.rename_session(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
            title=request.title,
        )
        if session is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="Chat session not found")
        reading_override = reconcile_session_reading_summary(
            db,
            session=session,
            user_auth_sub=user_id,
        )
        db.commit()
    except HTTPException:
        raise
    except ValueError as exc:
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid chat session update",
            exc=exc,
            log_message=f"Failed to rename chat session {session_id}",
            level=logging.WARNING,
        )
    except Exception as exc:
        logger.error(
            "Failed to rename chat session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to rename chat session",
            exc=exc,
        )

    return RenameSessionResponse(
        session=_serialize_session(session, reading_override=reading_override)
    )


@router.patch(
    "/chat/session/{session_id}/reading-files",
    response_model=UpdateSessionReadingFilesResponse,
)
async def update_session_reading_files(
    session_id: str,
    request: UpdateSessionReadingFilesRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
) -> UpdateSessionReadingFilesResponse:
    """Persist or reset the active paper's Reading file selection for one chat session."""

    user_id = _require_user_sub(user)
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    repository = _get_chat_history_repository(db)

    try:
        existing_session = repository.lock_session_for_update(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
        )
        if existing_session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")

        previous_reading = reconcile_session_reading_summary(
            db,
            session=existing_session,
            user_auth_sub=user_id,
        )

        selected_files = []
        target_document_id: UUID | None = None
        if request.reading_customized:
            if request.document_id is not None:
                parsed_document_id = _parse_document_filter(request.document_id)
                assert parsed_document_id is not None
                if (
                    existing_session.active_document_id is not None
                    and existing_session.active_document_id != parsed_document_id
                ):
                    raise HTTPException(
                        status_code=400,
                        detail="document_id does not match the session's active document",
                    )
                target_document_id = parsed_document_id
            elif existing_session.active_document_id is not None:
                target_document_id = existing_session.active_document_id
            else:
                target_document_id, _ = _resolve_session_create_active_document(
                    repository=repository,
                    user_id=user_id,
                )

            if target_document_id is None:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot set reading files without an active document for this session",
                )

            exclude_benchmark_document(db, target_document_id)
            visible_document_id = repository.get_visible_document_id(
                document_id=target_document_id,
                user_auth_sub=user_id,
            )
            if visible_document_id is None:
                raise HTTPException(status_code=404, detail="Document not found")

            try:
                selected_files = validate_and_order_selected_file_ids(
                    db,
                    document_id=visible_document_id,
                    user_auth_sub=user_id,
                    requested_file_ids=request.reading_file_ids or [],
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

            selected_file_ids = [item.file_id for item in selected_files]
            updated_session = repository.update_session_reading_files(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                reading_customized=True,
                reading_document_id=visible_document_id,
                reading_file_ids=selected_file_ids,
                bind_active_document_id=(
                    visible_document_id
                    if existing_session.active_document_id is None
                    else None
                ),
            )
            new_reading = (True, str(visible_document_id), selected_file_ids)
        else:
            updated_session = repository.update_session_reading_files(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                reading_customized=False,
                reading_document_id=None,
                reading_file_ids=None,
            )
            new_reading = (False, None, None)

        if updated_session is None:
            db.rollback()
            raise HTTPException(status_code=404, detail="Chat session not found")

        notice_record: ChatMessageRecord | None = None
        if request.record_notice and new_reading != previous_reading:
            prior_message_count = repository.count_messages(
                session_id=session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
                excluded_message_types={
                    CHAT_CONTEXT_COMPACTION_MESSAGE_TYPE,
                    APPLICATION_EVENT_MESSAGE_TYPE,
                    READING_CHANGED_MESSAGE_TYPE,
                },
            )
            if prior_message_count > 0:
                notice_content, notice_payload = build_reading_changed_notice(
                    document_id=(
                        target_document_id
                        if request.reading_customized
                        else updated_session.active_document_id
                    ),
                    reading_customized=bool(request.reading_customized),
                    selected_files=selected_files,
                )
                notice_record = repository.append_message(
                    session_id=session_id,
                    user_auth_sub=user_id,
                    chat_kind=ASSISTANT_CHAT_KIND,
                    role="assistant",
                    message_type=READING_CHANGED_MESSAGE_TYPE,
                    content=notice_content,
                    payload_json=notice_payload,
                ).message
                reloaded_session = repository.get_session(
                    session_id=session_id,
                    user_auth_sub=user_id,
                )
                if reloaded_session is not None:
                    updated_session = reloaded_session

        db.commit()
    except HTTPException:
        db.rollback()
        raise
    except ValueError as exc:
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid reading file selection",
            exc=exc,
            log_message="Failed to update reading file selection",
            level=logging.WARNING,
        )
    except Exception as exc:
        db.rollback()
        sanitized_exc = _sanitized_reading_files_db_error(exc)
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to update reading file selection",
            log_message="Failed to update reading file selection",
            exc=sanitized_exc,
        )

    return UpdateSessionReadingFilesResponse(
        session=_serialize_session(updated_session, reading_override=new_reading),
        notice_message=(
            _serialize_message(notice_record) if notice_record is not None else None
        ),
    )


@router.delete("/chat/session/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_session(
    session_id: str,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
) -> Response:
    """Soft-delete one durable chat session visible to the authenticated user."""

    user_id = _require_user_sub(user)
    if not session_id.strip():
        raise HTTPException(status_code=400, detail="session_id is required")
    repository = _get_chat_history_repository(db)

    try:
        deleted = repository.soft_delete_session(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
        )
        if not deleted:
            db.rollback()
            raise HTTPException(status_code=404, detail="Chat session not found")
        db.commit()
    except HTTPException:
        raise
    except ValueError as exc:
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid chat session request",
            exc=exc,
            log_message=f"Failed to delete chat session {session_id}",
            level=logging.WARNING,
        )
    except Exception as exc:
        logger.error(
            "Failed to delete chat session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to delete chat session",
            exc=exc,
        )

    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/chat/session/bulk-delete", response_model=BulkDeleteSessionsResponse)
async def bulk_delete_sessions(
    request: BulkDeleteSessionsRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
):
    """Soft-delete multiple durable chat sessions visible to the authenticated user."""

    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)
    seen_session_ids: set[str] = set()
    normalized_session_ids: List[str] = []

    for raw_session_id in request.session_ids:
        normalized_session_id = raw_session_id.strip()
        if not normalized_session_id:
            raise HTTPException(status_code=400, detail="session_ids cannot include blank values")
        if normalized_session_id in seen_session_ids:
            continue
        seen_session_ids.add(normalized_session_id)
        normalized_session_ids.append(normalized_session_id)

    deleted_session_ids: List[str] = []
    try:
        for target_session_id in normalized_session_ids:
            if repository.soft_delete_session(
                session_id=target_session_id,
                user_auth_sub=user_id,
                chat_kind=ASSISTANT_CHAT_KIND,
            ):
                deleted_session_ids.append(target_session_id)
        db.commit()
    except Exception as exc:
        logger.error(
            "Failed to bulk delete chat sessions",
            extra={"user_id": user_id, "requested_count": len(normalized_session_ids)},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to delete chat sessions",
            exc=exc,
        )

    return BulkDeleteSessionsResponse(
        requested_count=len(normalized_session_ids),
        deleted_count=len(deleted_session_ids),
        deleted_session_ids=deleted_session_ids,
    )
