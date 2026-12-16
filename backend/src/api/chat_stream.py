# ruff: noqa: F403,F405
"""Chat response, streaming, cancellation, and assistant rescue endpoints."""

from contextlib import aclosing

from .chat_common import *
from src.lib.validation_review.stops import ReviewInterrupted
from typing import Annotated
from fastapi import Header
from src.lib.executable_runs import (
    ExecutableRunAccessError,
    ExecutableRunConflictError,
    executable_run_manager,
)
from src.lib.openai_agents.config import get_chat_sse_keepalive_interval_seconds
from agr_ai_curation_runtime.group_errors import REPORTED_GROUP_REFUSAL_CODES
from src.lib.openai_agents.curator_errors import classify_failure, failure_for_event
from src.lib.observability.runtime import sanitized_runtime_error
from src.lib.observability.sentry import (
    gen_ai_workflow_transaction,
    hash_sentry_identifier,
    set_redacted_ai_span_data,
    set_sentry_span_status,
    set_sentry_transaction_identifiers,
)

_LOCAL_NON_STREAM_TURN_OWNERS: Dict[str, str] = {}


def _persist_failure_notice(
    *, session_id: str, user_id: str, turn_id: str, user_message: str,
    message: str, partial_response: str, trace_id: str | None,
    document_id: str | None, persisted_extraction_refs: Any,
    failure_state: str = "turn_failed",
    recovery_files: Sequence[Dict[str, Any]] = (),
) -> tuple[str, str]:
    """Keep the original request and safe failure available after a reload."""
    if persisted_extraction_refs:
        message += (
            " Extraction results were saved. Use Review & Curate to open them; "
            "any unresolved findings still need review."
        )
    # File events identify outputs already created; publish only after this
    # failed-turn transcript is durable. Never replay provisional success text.
    saved_message = message
    if recovery_files:
        saved_message += " Generated files from completed steps remain available below."
    content = saved_message
    if partial_response.strip():
        content += "\n\nPartial response (the request did not finish):\n" + partial_response
    try:
        _persist_completed_chat_stream_turn(
            session_id=session_id, user_id=user_id, turn_id=turn_id,
            user_message=user_message, assistant_message=content,
            trace_id=trace_id, document_id=document_id,
            extraction_candidates=[], persisted_extraction_refs=persisted_extraction_refs,
            failure_message=saved_message, failure_state=failure_state,
            flow_terminal_events=recovery_files,
        )
    except ChatHistorySessionNotFoundError:
        return "session_gone", "Chat session is no longer available. Copy any visible text before leaving."
    except Exception as exc:
        try:
            report_runtime_exception(
                sanitized_runtime_error("Chat partial-result recovery persistence failed"),
                component="chat_stream",
                operation="partial_result_recovery_persistence_failed",
                context={"exception_type": type(exc).__name__},
            )
        except Exception:
            # Reporting cannot interrupt the terminal failure response.
            pass
        logger.error(
            "Failed to preserve saved extraction access after chat error (%s)",
            type(exc).__name__, extra={"sentry_skip_event": True},
        )
        return "turn_save_failed", message + " This notice could not be saved to chat history; copy any visible text before leaving."
    return failure_state, saved_message


class _PreferredFlowContextResolutionError(RuntimeError):
    """Sanitized preferred-flow history failure safe for logs and Sentry."""


def _sanitized_preferred_flow_context_error(
    exc: Exception,
) -> _PreferredFlowContextResolutionError:
    try:
        raise _PreferredFlowContextResolutionError(
            f"Preferred-flow follow-up context resolution failed ({type(exc).__name__})"
        ) from None
    except _PreferredFlowContextResolutionError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        return sanitized


@router.post("/chat", response_model=ChatResponse)
async def chat_endpoint(
    chat_message: ChatMessage,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
    background_tasks: BackgroundTasks = None,
):
    """Process a chat message and return a response (non-streaming)."""
    session_id = chat_message.session_id or str(uuid.uuid4())
    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)
    requested_turn_id = chat_message.turn_id
    turn_id = requested_turn_id or str(uuid.uuid4())

    # Set context variables for file output tools
    set_current_session_id(session_id)
    set_current_user_id(user_id)
    set_sentry_transaction_identifiers(session_id=session_id)

    # Group claim key is aliased by auth.py; see _with_group_claim_aliases.
    provider_groups = user.get("cognito:groups", [])
    active_groups = get_groups_from_provider_groups(provider_groups)
    db_user = await provision_user_async(principal_from_claims(user))
    effective_user_message = chat_message.message
    document_id: Optional[str] = None
    document_name: Optional[str] = None
    turn_claim_key: Optional[str] = None
    turn_claim_token: Optional[str] = None
    turn_claim_acquired = False

    async def _release_non_stream_turn_claim() -> None:
        nonlocal turn_claim_acquired

        if not turn_claim_acquired or turn_claim_key is None or turn_claim_token is None:
            return

        turn_claim_acquired = False
        if _LOCAL_NON_STREAM_TURN_OWNERS.get(turn_claim_key) == turn_claim_token:
            _LOCAL_NON_STREAM_TURN_OWNERS.pop(turn_claim_key, None)
        await unregister_active_stream(turn_claim_key, user_id=turn_claim_token)

    if active_groups:
        logger.info(
            "User has active groups: %s (from provider groups: %s)",
            active_groups,
            provider_groups,
            extra={"session_id": session_id, "user_id": user_id},
        )

    try:
        if requested_turn_id:
            turn_claim_key = f"non-stream-turn:{session_id}:{requested_turn_id}"
            # Use a per-request claim token so same-turn retries stay exclusive across workers.
            turn_claim_token = uuid.uuid4().hex

            if turn_claim_key in _LOCAL_NON_STREAM_TURN_OWNERS:
                raise HTTPException(status_code=409, detail="Chat turn is already in progress")

            _LOCAL_NON_STREAM_TURN_OWNERS[turn_claim_key] = turn_claim_token
            if not await register_active_stream(turn_claim_key, user_id=turn_claim_token):
                _LOCAL_NON_STREAM_TURN_OWNERS.pop(turn_claim_key, None)
                turn_claim_key = None
                turn_claim_token = None
                raise HTTPException(status_code=409, detail="Chat turn is already in progress")

            turn_claim_acquired = True

        # Capture one owner-validated document snapshot after awaits so reading
        # resolution, runner execution, and trace metadata always agree.
        active_document_id, active_document = _resolve_session_create_active_document(
            repository=repository,
            user_id=user_id,
        )
        document_id = str(active_document_id) if active_document_id is not None else None
        document_name = active_document.filename if active_document is not None else None
        set_sentry_transaction_identifiers(document_id=document_id)
        prepared_turn = _prepare_chat_stream_turn(
            repository=repository,
            db=db,
            session_id=session_id,
            user_id=user_id,
            user_message=chat_message.message,
            requested_turn_id=requested_turn_id,
            active_document_id=active_document_id,
            db_user_id=db_user.id,
            active_groups=active_groups,
        )
        turn_id = prepared_turn.turn_id
        effective_user_message = prepared_turn.effective_user_message
    except HTTPException:
        if hasattr(db, "rollback"):
            db.rollback()
        await _release_non_stream_turn_claim()
        raise
    except ValueError as exc:
        await _release_non_stream_turn_claim()
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid chat request",
            exc=exc,
            log_message=f"Failed to persist durable non-stream user turn for session {session_id}",
            level=logging.WARNING,
        )
    except Exception as exc:
        await _release_non_stream_turn_claim()
        logger.error(
            "Failed to persist durable non-stream user turn for session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to persist chat request",
            exc=exc,
        )

    if requested_turn_id and not prepared_turn.user_turn_created:
        assistant_turn = prepared_turn.replay_assistant_turn

        if assistant_turn is not None:
            saved_payload = getattr(assistant_turn, "payload_json", None)
            if isinstance(saved_payload, dict) and saved_payload.get("terminal_state") in {"turn_failed", "turn_interrupted"}:
                await _release_non_stream_turn_claim()
                raise HTTPException(status_code=500, detail=saved_payload.get("terminal_message") or assistant_turn.content)
            _queue_chat_title_backfill(
                background_tasks,
                session_id=session_id,
                user_id=user_id,
                preferred_generated_title=_generate_title_from_turn(
                    user_message=effective_user_message,
                    assistant_message=assistant_turn.content,
                ),
            )
            logger.info(
                "Returning durable replay for non-stream chat turn %s",
                requested_turn_id,
                extra={"session_id": session_id, "user_id": user_id, "turn_id": requested_turn_id},
            )
            await _release_non_stream_turn_claim()
            review_status = _refresh_turn_review(assistant_turn, user_id, session_id)
            return ChatResponse(response=_refresh_turn_response(assistant_turn, user_id, session_id, review_status),
                                session_id=session_id, validation_review=review_status)

        logger.info(
            "Retrying incomplete non-stream chat turn %s after prior request ended",
            requested_turn_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": requested_turn_id},
        )
        if effective_user_message != chat_message.message:
            logger.info(
                "Reusing stored user content for retried non-stream turn %s",
                requested_turn_id,
                extra={"session_id": session_id, "user_id": user_id, "turn_id": requested_turn_id},
            )

    resolved_route = prepared_turn.route
    if resolved_route is None:
        raise RuntimeError("Prepared executable chat turn is missing its resolved route")

    try:
        inspection_context = (
            _preferred_flow_inspection_context(
                repository=repository,
                session_id=session_id,
                user_id=user_id,
                flow_id=resolved_route.target_id or "",
                document_id=document_id,
            )
            if resolved_route.mode == "flow"
            else None
        )
    except Exception as exc:
        await _release_non_stream_turn_claim()
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to process chat request",
            log_message="Preferred-flow follow-up context resolution failed",
            exc=_sanitized_preferred_flow_context_error(exc),
        )

    tool_agent_map: Dict[str, str] = {}
    if resolved_route.mode == "automatic":
        try:
            tool_agent_map = get_supervisor_tool_agent_map(active_groups)
        except Exception as exc:
            await _release_non_stream_turn_claim()
            raise_sanitized_http_exception(
                logger,
                status_code=500,
                detail="Internal configuration error: unable to process chat request",
                log_message="Supervisor tool-map resolution failed; aborting chat run",
                exc=exc,
            )

    try:
        context_messages = [{"role": "user", "content": effective_user_message}]

        # Collect full response from streaming generator
        full_response = ""
        error_message = None
        trace_id = None
        run_finished = False
        sentry_error_event_count = 0
        extraction_candidates: List[ExtractionEnvelopeCandidate] = []
        persisted_extraction_refs: List[PersistedExtractionResultRef] = []
        validation_review = None
        flow_outcome = FlowRunOutcome()
        evidence_records: List[Dict[str, Any]] = []
        evidence_curation_metadata: Dict[str, Any] = {}
        evidence_summary_event_received = False
        reviewable_extractions: List[Dict[str, Any]] = []

        from contextlib import nullcontext
        from src.lib.document_files.readable import pending_supplements_snapshot_scope

        pending_ctx = (
            pending_supplements_snapshot_scope(document_id, prepared_turn.pending_supplements)
            if document_id and prepared_turn.pending_supplements is not None
            else nullcontext()
        )
        with gen_ai_workflow_transaction(
            name="/api/chat",
            workflow="assistant_chat",
            conversation_id=session_id,
            document_id=document_id,
            document_present=bool(document_id),
            input_preview=effective_user_message,
        ) as sentry_transaction:
            with reading_scope(prepared_turn.reading_scope), pending_ctx:
                async with aclosing(_run_resolved_chat_route(
                    route=resolved_route,
                    outcome=flow_outcome,
                    db=db,
                    db_user_id=db_user.id,
                    context_messages=context_messages,
                    user_id=user_id,
                    session_id=session_id,
                    turn_id=turn_id,
                    document_id=document_id,
                    document_name=document_name,
                    active_groups=active_groups,
                    supervisor_model=chat_message.model,
                    specialist_model=chat_message.specialist_model,
                    supervisor_temperature=chat_message.supervisor_temperature,
                    specialist_temperature=chat_message.specialist_temperature,
                    supervisor_reasoning=chat_message.supervisor_reasoning,
                    specialist_reasoning=chat_message.specialist_reasoning,
                    inspection_context=inspection_context,
                )) as route_events:
                    async for event in route_events:
                        event_type = event.get("type")
                        event_data = event.get("data", {}) or {}

                        if event_type == "RUN_STARTED" and "trace_id" in event_data:
                            trace_id = event_data.get("trace_id")
                            set_sentry_transaction_identifiers(trace_id=trace_id)
                            trace_id_hash = hash_sentry_identifier(trace_id)
                            if trace_id_hash:
                                set_redacted_ai_span_data(
                                    sentry_transaction,
                                    "ai_curation.trace.id_hash",
                                    trace_id_hash,
                                )

                        if str(event_type or "").endswith("_ERROR"):
                            sentry_error_event_count += 1
                            set_redacted_ai_span_data(
                                sentry_transaction,
                                "ai_curation.error.detail",
                                {
                                    "event_type": event_type,
                                    "details": event.get("details") or event_data,
                                },
                            )

                        if event_type == "evidence_summary":
                            raw_evidence_records = event.get("evidence_records")
                            if raw_evidence_records is None and isinstance(event.get("details"), dict):
                                raw_evidence_records = event["details"].get("evidence_records")
                            event_evidence_records = _extract_evidence_records(raw_evidence_records)
                            event_curation_metadata = _build_evidence_curation_metadata(
                                event=event,
                                tool_agent_map=tool_agent_map,
                            ) or _resolve_fallback_evidence_curation_metadata(
                                extraction_candidates,
                                reviewable_extractions,
                            )
                            if isinstance(raw_evidence_records, list):
                                evidence_records = event_evidence_records
                                evidence_curation_metadata = event_curation_metadata
                                evidence_summary_event_received = True
                            continue

                        reviewable_extraction = _reviewable_extraction_curation_metadata(event)
                        if reviewable_extraction is not None:
                            reviewable_extractions.append(reviewable_extraction)

                        persisted_ref = _build_persisted_extraction_result_ref_from_tool_event(
                            event,
                            tool_agent_map=tool_agent_map,
                            fallback_agent_key=(
                                resolved_route.target_id
                                if resolved_route.mode == "agent"
                                else None
                            ),
                        )
                        if persisted_ref:
                            persisted_extraction_refs.append(persisted_ref)

                        candidate = _build_extraction_candidate_from_tool_event(
                            event,
                            tool_agent_map=tool_agent_map,
                            conversation_summary=effective_user_message,
                            metadata={"document_name": document_name} if document_name else None,
                            fallback_agent_key=(
                                resolved_route.target_id
                                if resolved_route.mode == "agent"
                                else None
                            ),
                        )
                        if candidate:
                            extraction_candidates.append(candidate)

                        if not evidence_summary_event_received:
                            evidence_record = _build_evidence_record_from_tool_event(event)
                            if evidence_record:
                                evidence_records.append(evidence_record)

                        if event_type == "TEXT_MESSAGE_CONTENT" and not run_finished:
                            # Match the visible turn buffer. On failure no RUN_FINISHED
                            # arrives, so these deltas are the only recoverable text.
                            delta = event_data.get("content") or event_data.get("delta")
                            if isinstance(delta, str):
                                full_response = delta if event_data.get("observer_reconcile") else full_response + delta

                        if event_type == "RUN_FINISHED":
                            validation_review = event_data.get("validation_review")
                            full_response = event_data.get("response", "")
                            run_finished = True
                            continue
                        elif event_type == "RUN_ERROR":
                            # Capture error and stop processing
                            error_message = failure_for_event(event_data).message
                            logger.error(
                                "Agent error during non-streaming chat: %s",
                                event_data.get("message", event_data.get("error_type")),
                                extra={
                                    "session_id": session_id,
                                    "user_id": user_id,
                                    "sentry_skip_event": (
                                        resolved_route.mode == "flow"
                                        or event_data.get("error_type") in REPORTED_GROUP_REFUSAL_CODES
                                        or event_data.get("error_type") == "PaperRunBudgetExceededError"
                                        or event_data.get("failure_category") == "paper_run_budget_exceeded"
                                    ),
                                },
                            )
                            break

            set_redacted_ai_span_data(
                sentry_transaction,
                "ai_curation.error.event_count",
                sentry_error_event_count,
            )

            # If we got an error, raise it
            if error_message:
                set_sentry_span_status(sentry_transaction, "internal_error")
                _, error_message = _persist_failure_notice(
                    session_id=session_id, user_id=user_id, turn_id=turn_id,
                    user_message=effective_user_message, message=error_message,
                    partial_response=full_response, trace_id=trace_id, document_id=document_id,
                    persisted_extraction_refs=persisted_extraction_refs,
                    recovery_files=flow_outcome.retained_file_events(),
                )
                raise HTTPException(status_code=500, detail=error_message)

            if run_finished:
                flow_terminal_events = flow_outcome.events_for_persistence()
                set_sentry_span_status(sentry_transaction, "ok")
                set_redacted_ai_span_data(
                    sentry_transaction,
                    "ai_curation.finalization.status",
                    "completed",
                )
                set_redacted_ai_span_data(
                    sentry_transaction,
                    "ai_curation.agent.output",
                    full_response,
                )
                try:
                    _persist_extraction_candidates(
                        candidates=extraction_candidates,
                        document_id=document_id,
                        user_id=user_id,
                        session_id=session_id,
                        trace_id=trace_id,
                        source_kind=CurationExtractionSourceKind.CHAT,
                        pending_supplements=prepared_turn.pending_supplements,
                        db=db,
                    )
                    _append_preferred_flow_transcript_rows(
                        repository=repository,
                        session_id=session_id,
                        user_id=user_id,
                        turn_id=turn_id,
                        trace_id=trace_id,
                        flow_terminal_events=flow_terminal_events,
                    )
                    persisted_evidence_records, persisted_curation_metadata, _ = _resolve_post_run_evidence_summary(
                        evidence_records=evidence_records,
                        evidence_curation_metadata=evidence_curation_metadata,
                        evidence_summary_event_received=evidence_summary_event_received,
                        extraction_candidates=extraction_candidates,
                        reviewable_extractions=reviewable_extractions,
                    )
                    assistant_turn = repository.append_message(
                        session_id=session_id,
                        user_auth_sub=user_id,
                        chat_kind=ASSISTANT_CHAT_KIND,
                        role="assistant",
                        content=full_response,
                        turn_id=turn_id,
                        trace_id=trace_id,
                        payload_json=_build_assistant_turn_payload(
                            flow_terminal_events=flow_terminal_events,
                            validation_review=validation_review,
                            evidence_records=persisted_evidence_records,
                            evidence_curation_metadata=persisted_curation_metadata,
                        ),
                    )
                    if requested_turn_id and not assistant_turn.created:
                        db.rollback()
                        _link_persisted_extraction_results_to_chat_turn(
                            refs=persisted_extraction_refs,
                            session_id=session_id,
                            turn_id=requested_turn_id,
                            trace_id=trace_id,
                            assistant_message_id=str(assistant_turn.message.message_id),
                            db=db,
                        )
                        db.commit()
                        logger.info(
                            "Discarding duplicate non-stream completion for replayed turn %s",
                            requested_turn_id,
                            extra={"session_id": session_id, "user_id": user_id, "turn_id": requested_turn_id},
                        )
                        _queue_chat_title_backfill(
                            background_tasks,
                            session_id=session_id,
                            user_id=user_id,
                            preferred_generated_title=_generate_title_from_turn(
                                user_message=effective_user_message,
                                assistant_message=assistant_turn.message.content,
                            ),
                        )
                        winning_status = _refresh_turn_review(assistant_turn.message, user_id, session_id)
                        return ChatResponse(
                            response=_refresh_turn_response(assistant_turn.message, user_id, session_id, winning_status),
                            session_id=session_id, validation_review=winning_status)
                    _link_persisted_extraction_results_to_chat_turn(
                        refs=persisted_extraction_refs,
                        session_id=session_id,
                        turn_id=assistant_turn.message.turn_id or turn_id,
                        trace_id=trace_id,
                        assistant_message_id=str(assistant_turn.message.message_id),
                        db=db,
                    )
                    db.commit()
                    _queue_chat_title_backfill(
                        background_tasks,
                        session_id=session_id,
                        user_id=user_id,
                        preferred_generated_title=_generate_title_from_turn(
                            user_message=effective_user_message,
                            assistant_message=assistant_turn.message.content,
                        ),
                    )
                except ValueError as exc:
                    set_sentry_span_status(sentry_transaction, "invalid_argument")
                    _rollback_and_raise(
                        db,
                        status_code=400,
                        detail="Invalid chat response state",
                        exc=exc,
                        log_message=f"Failed to persist durable non-stream assistant turn for session {session_id}",
                        level=logging.WARNING,
                    )
                except Exception as exc:
                    set_sentry_span_status(sentry_transaction, "internal_error")
                    logger.error(
                        "Failed to persist durable non-stream assistant turn for session %s",
                        session_id,
                        extra={"session_id": session_id, "user_id": user_id, "turn_id": turn_id},
                        exc_info=True,
                    )
                    _rollback_and_raise(
                        db,
                        status_code=500,
                        detail="Failed to persist chat response",
                        exc=exc,
                    )
            else:
                set_sentry_span_status(sentry_transaction, "internal_error")
                _, error_message = _persist_failure_notice(
                    session_id=session_id, user_id=user_id, turn_id=turn_id,
                    user_message=effective_user_message,
                    message="The request ended before completion. You can send the request again later.",
                    partial_response=full_response, trace_id=trace_id, document_id=document_id,
                    persisted_extraction_refs=persisted_extraction_refs,
                    recovery_files=flow_outcome.retained_file_events(),
                )
                raise HTTPException(status_code=500, detail=error_message)

        return ChatResponse(response=full_response, session_id=session_id, validation_review=validation_review)

    except HTTPException:
        raise
    except ReviewInterrupted:
        _, notice = _persist_failure_notice(
            session_id=session_id, user_id=user_id, turn_id=turn_id,
            user_message=effective_user_message,
            message="Validation review was stopped. Saved results and history remain available for continued review.",
            partial_response=full_response, trace_id=trace_id, document_id=document_id,
            persisted_extraction_refs=persisted_extraction_refs, failure_state="turn_interrupted",
            recovery_files=flow_outcome.retained_file_events(include_queued=True),
        )
        return ChatResponse(response=notice, session_id=session_id)
    except Exception as e:
        _, error_message = _persist_failure_notice(
            session_id=session_id, user_id=user_id, turn_id=turn_id,
            user_message=effective_user_message, message=classify_failure(e).message,
            partial_response=full_response, trace_id=trace_id, document_id=document_id,
            persisted_extraction_refs=persisted_extraction_refs,
            recovery_files=flow_outcome.retained_file_events(),
        )
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail=error_message,
            log_message="Chat error while processing non-stream request",
            exc=e,
        )
    finally:
        await _release_non_stream_turn_claim()


@router.post("/chat/stream")
async def chat_stream_endpoint(
    chat_message: ChatMessage,
    user: Dict[str, Any] = get_auth_dependency(),
    db: Session = Depends(get_db),
    observer_recovery: Annotated[bool, Header(alias="X-Observer-Recovery")] = False,
):
    """Stream a chat response using Server-Sent Events."""
    session_id = chat_message.session_id or str(uuid.uuid4())
    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)

    # Set context variables for file output tools
    set_current_session_id(session_id)
    set_current_user_id(user_id)
    set_sentry_transaction_identifiers(session_id=session_id)

    # Group claim key is aliased by auth.py; see _with_group_claim_aliases.
    provider_groups = user.get("cognito:groups", [])
    active_groups = get_groups_from_provider_groups(provider_groups)
    db_user = await provision_user_async(principal_from_claims(user))
    if active_groups:
        logger.info(
            "User has active groups: %s (from provider groups: %s)",
            active_groups,
            provider_groups,
            extra={"session_id": session_id, "user_id": user_id},
        )

    active_executable_run = await executable_run_manager.get_active_session_run(session_id)
    if active_executable_run is not None:
        if active_executable_run.owner_user_id != user_id:
            raise HTTPException(status_code=403, detail="Session is active for a different user")

        expected_run_id = (
            f"assistant_chat_turn:{session_id}:{chat_message.turn_id}"
            if chat_message.turn_id
            else None
        )
        if expected_run_id is not None and active_executable_run.run_id == expected_run_id:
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
        durable_assistant_turn = (
            repository.get_message_by_turn_id(
                session_id=session_id,
                user_auth_sub=user_id,
                turn_id=chat_message.turn_id,
                role="assistant",
            )
            if chat_message.turn_id
            else None
        )
        if durable_assistant_turn is None:
            raise HTTPException(
                status_code=409,
                detail=(
                    "The original executable run is not observable on this worker "
                    "and has not reached durable completion."
                ),
            )

    generated_title_candidate: str | None = None
    stream_lifecycle = await _claim_active_stream_lifecycle(
        session_id=session_id,
        user_id=user_id,
    )

    try:
        # Capture one owner-validated document snapshot after awaits so reading
        # resolution, runner execution, and trace metadata always agree.
        active_document_id, active_document = _resolve_session_create_active_document(
            repository=repository,
            user_id=user_id,
        )
        document_id = str(active_document_id) if active_document_id is not None else None
        document_name = active_document.filename if active_document is not None else None
        set_sentry_transaction_identifiers(document_id=document_id)
        doc_info = f"{document_id[:8]}..." if document_id else "none"
        logger.info(
            "Chat stream request received",
            extra={"session_id": session_id, "user_id": user_id, "document_id": doc_info},
        )
        prepared_turn = _prepare_chat_stream_turn(
            repository=repository,
            db=db,
            session_id=session_id,
            user_id=user_id,
            user_message=chat_message.message,
            requested_turn_id=chat_message.turn_id,
            active_document_id=active_document_id,
            db_user_id=db_user.id,
            active_groups=active_groups,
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
            detail="Invalid chat request",
            exc=exc,
            log_message=f"Failed to prepare durable stream user turn for session {session_id}",
            level=logging.WARNING,
        )
        raise AssertionError("unreachable")
    except Exception as exc:
        await stream_lifecycle.cleanup()
        logger.error(
            "Failed to persist durable stream user turn for session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": chat_message.turn_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to persist chat request",
            exc=exc,
        )

    if prepared_turn.replay_assistant_turn is not None:
        generated_title_candidate = _generate_title_from_turn(
            user_message=prepared_turn.effective_user_message,
            assistant_message=prepared_turn.replay_assistant_turn.content,
        )
        await stream_lifecycle.finalize(generated_title_candidate)

        async def replay_stream():
            review_status = _refresh_turn_review(prepared_turn.replay_assistant_turn, user_id, session_id)
            review_response = _refresh_turn_response(prepared_turn.replay_assistant_turn, user_id, session_id, review_status)
            refreshed_evidence = _refresh_turn_evidence(user_id, session_id, review_status)
            replay_events = _preferred_flow_replay_events(
                prepared_turn.replay_assistant_turn
            )
            has_chat_output = any(
                event.get("type") == "CHAT_OUTPUT_READY" for event in replay_events
            )
            for replay_event in replay_events:
                if replay_event.get("type") == "RUN_FINISHED":
                    continue
                replay_event["session_id"] = session_id
                replay_event["turn_id"] = prepared_turn.turn_id
                replay_event.setdefault(
                    "trace_id", prepared_turn.replay_assistant_turn.trace_id
                )
                yield _stream_event_sse(replay_event)
            if not has_chat_output:
                yield _stream_event_sse(
                    _stream_event_payload(
                        "TEXT_MESSAGE_CONTENT",
                        session_id=session_id,
                        turn_id=prepared_turn.turn_id,
                        trace_id=prepared_turn.replay_assistant_turn.trace_id,
                        content=review_response,
                        observer_reconcile=True,
                    )
                )
            if review_status is not None:
                yield _stream_event_sse(_stream_event_payload(
                    "VALIDATION_REVIEW_STATUS", session_id=session_id, turn_id=prepared_turn.turn_id,
                    validation_review=review_status))
            saved_payload = prepared_turn.replay_assistant_turn.payload_json
            saved_curation_metadata = (
                _build_evidence_curation_metadata(event=saved_payload, tool_agent_map={})
                if isinstance(saved_payload, dict)
                else {}
            )
            if refreshed_evidence is not None:
                replay_evidence_records = _extract_evidence_records(
                    refreshed_evidence.get("evidence_records")
                )
                replay_curation_metadata = (
                    saved_curation_metadata
                    or dict(refreshed_evidence.get("curation_metadata") or {})
                )
                yield _stream_event_sse(
                    _stream_event_payload(
                        "evidence_summary",
                        session_id=session_id,
                        turn_id=prepared_turn.turn_id,
                        trace_id=prepared_turn.replay_assistant_turn.trace_id,
                        timestamp=datetime.now(timezone.utc).isoformat(),
                        evidence_records=replay_evidence_records,
                        **replay_curation_metadata,
                    )
                )
            elif isinstance(saved_payload, dict):
                has_saved_evidence_list = isinstance(
                    saved_payload.get("evidence_records"), list
                )
                saved_evidence_records = _extract_evidence_records(
                    saved_payload.get("evidence_records")
                )
                if has_saved_evidence_list or saved_curation_metadata.get("curation_supported") is True:
                    yield _stream_event_sse(
                        _stream_event_payload(
                            "evidence_summary",
                            session_id=session_id,
                            turn_id=prepared_turn.turn_id,
                            trace_id=prepared_turn.replay_assistant_turn.trace_id,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            evidence_records=saved_evidence_records,
                            **saved_curation_metadata,
                        )
                    )
            saved_terminal = saved_payload.get("terminal_state") if isinstance(saved_payload, dict) else None
            failed_summary = saved_terminal in {"turn_failed", "turn_interrupted"}
            yield _stream_event_sse(
                _build_terminal_turn_event(
                    saved_terminal if failed_summary else "turn_completed",
                    session_id=session_id,
                    turn_id=prepared_turn.turn_id,
                    trace_id=prepared_turn.replay_assistant_turn.trace_id,
                    message=saved_payload.get("terminal_message") if failed_summary else "Chat turn completed.",
                )
            )

        return StreamingResponse(
            replay_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    resolved_route = prepared_turn.route
    if resolved_route is None:
        raise RuntimeError("Prepared executable chat turn is missing its resolved route")

    try:
        inspection_context = (
            _preferred_flow_inspection_context(
                repository=repository,
                session_id=session_id,
                user_id=user_id,
                flow_id=resolved_route.target_id or "",
                document_id=document_id,
            )
            if resolved_route.mode == "flow"
            else None
        )
    except Exception as exc:
        await stream_lifecycle.cleanup()
        raise_sanitized_http_exception(
            logger,
            status_code=500,
            detail="Failed to process chat request",
            log_message="Preferred-flow follow-up context resolution failed",
            exc=_sanitized_preferred_flow_context_error(exc),
        )

    tool_agent_map: Dict[str, str] = {}
    if resolved_route.mode == "automatic":
        try:
            tool_agent_map = get_supervisor_tool_agent_map(active_groups)
        except Exception as exc:
            await stream_lifecycle.cleanup()
            raise_sanitized_http_exception(
                logger,
                status_code=500,
                detail="Internal configuration error: unable to process chat request",
                log_message="Supervisor tool-map resolution failed; aborting chat stream",
                exc=exc,
            )

    async def generate_stream():
        """Generate SSE events from the agent runner."""
        nonlocal generated_title_candidate
        current_session_id = session_id
        current_turn_id = prepared_turn.turn_id
        cancel_event = stream_lifecycle.cancel_event
        full_response = ""
        trace_id = None
        run_finished = False
        runner_error_message: Optional[str] = None
        runner_error_type: Optional[str] = None
        interrupted_message: Optional[str] = None
        extraction_candidates: List[ExtractionEnvelopeCandidate] = []
        persisted_extraction_refs: List[PersistedExtractionResultRef] = []
        validation_review = None
        flow_outcome = FlowRunOutcome()
        evidence_records: List[Dict[str, Any]] = []
        evidence_curation_metadata: Dict[str, Any] = {}
        evidence_summary_event_received = False
        reviewable_extractions: List[Dict[str, Any]] = []
        sentry_error_event_count = 0
        sentry_terminal_status = "incomplete"
        set_sentry_transaction_identifiers(
            session_id=current_session_id,
            document_id=document_id,
        )
        sentry_transaction_context_manager = gen_ai_workflow_transaction(
            name="/api/chat/stream",
            workflow="assistant_chat_stream",
            conversation_id=current_session_id,
            document_id=document_id,
            document_present=bool(document_id),
            input_preview=prepared_turn.effective_user_message,
        )
        sentry_transaction = sentry_transaction_context_manager.__enter__()

        def persist_failure_events(message: str, *, state: str, error_type: str | None = None) -> list[str]:
            recovery_files = flow_outcome.retained_file_events(include_queued=state == "turn_interrupted")
            terminal_type, notice = _persist_failure_notice(
                session_id=current_session_id, user_id=user_id, turn_id=current_turn_id,
                user_message=prepared_turn.effective_user_message, message=message,
                partial_response="" if resolved_route.mode == "flow" else full_response,
                trace_id=trace_id, document_id=document_id,
                persisted_extraction_refs=persisted_extraction_refs, failure_state=state,
                recovery_files=recovery_files,
            )
            events = []
            if terminal_type == state:
                for file_event in recovery_files:
                    events.append(_stream_event_sse({
                        **file_event, "session_id": current_session_id, "turn_id": current_turn_id, "trace_id": trace_id,
                    }))
            events.append(_stream_event_sse(_build_terminal_turn_event(
                terminal_type, assistant_rescue_allowed=False, session_id=current_session_id,
                turn_id=current_turn_id, trace_id=trace_id, message=notice, error_type=error_type,
            )))
            return events

        from contextlib import nullcontext
        from src.lib.document_files.readable import pending_supplements_snapshot_scope

        pending_ctx = (
            pending_supplements_snapshot_scope(document_id, prepared_turn.pending_supplements)
            if document_id and prepared_turn.pending_supplements is not None
            else nullcontext()
        )
        try:
            with reading_scope(prepared_turn.reading_scope), pending_ctx:
                async with aclosing(_run_resolved_chat_route(
                    route=resolved_route,
                    outcome=flow_outcome,
                    db=db,
                    db_user_id=db_user.id,
                    context_messages=[
                        {"role": "user", "content": prepared_turn.effective_user_message}
                    ],
                    user_id=user_id,
                    session_id=current_session_id,
                    turn_id=current_turn_id,
                    document_id=document_id,
                    document_name=document_name,
                    active_groups=active_groups,
                    supervisor_model=chat_message.model,
                    specialist_model=chat_message.specialist_model,
                    supervisor_temperature=chat_message.supervisor_temperature,
                    specialist_temperature=chat_message.specialist_temperature,
                    supervisor_reasoning=chat_message.supervisor_reasoning,
                    specialist_reasoning=chat_message.specialist_reasoning,
                    inspection_context=inspection_context,
                )) as route_events:
                    async for event in route_events:
                        # The runtime may have committed this result before cancellation.
                        # Retain its reference even when this is the first event we stop on.
                        persisted_ref = _build_persisted_extraction_result_ref_from_tool_event(
                            event,
                            tool_agent_map=tool_agent_map,
                            fallback_agent_key=(
                                resolved_route.target_id
                                if resolved_route.mode == "agent"
                                else None
                            ),
                        )
                        if persisted_ref:
                            persisted_extraction_refs.append(persisted_ref)

                        if cancel_event.is_set() or await check_cancel_signal(current_session_id):
                            interrupted_message = "The request was stopped. You can send the request again later."
                            logger.info(
                                "Chat stream cancelled for session %s",
                                current_session_id,
                                extra={
                                    "session_id": current_session_id,
                                    "user_id": user_id,
                                    "trace_id": trace_id,
                                    "turn_id": current_turn_id,
                                    "sentry_skip_event": resolved_route.mode == "flow",
                                },
                            )
                            break

                        event_type = event.get("type")
                        event_data = event.get("data", {}) or {}

                        if "trace_id" in event_data:
                            trace_id = event_data.get("trace_id")
                            set_sentry_transaction_identifiers(trace_id=trace_id)
                            trace_id_hash = hash_sentry_identifier(trace_id)
                            if trace_id_hash:
                                set_redacted_ai_span_data(
                                    sentry_transaction,
                                    "ai_curation.trace.id_hash",
                                    trace_id_hash,
                                )

                        flat_event = _stream_event_payload(
                            str(event_type),
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                        )
                        flat_event.update(event_data)
                        flat_event["session_id"] = current_session_id
                        flat_event["turn_id"] = current_turn_id

                        if "timestamp" in event:
                            flat_event["timestamp"] = event["timestamp"]
                        if "details" in event:
                            flat_event["details"] = event["details"]

                        if str(event_type or "").endswith("_ERROR"):
                            sentry_error_event_count += 1
                            set_redacted_ai_span_data(
                                sentry_transaction,
                                "ai_curation.error.detail",
                                {
                                    "event_type": event_type,
                                    "details": event.get("details") or event_data,
                                },
                            )
                            if event_type == "SPECIALIST_ERROR":
                                set_redacted_ai_span_data(
                                    sentry_transaction,
                                    "ai_curation.validation.status",
                                    "warning",
                                )

                        if event_type == "CHUNK_PROVENANCE":
                            for key in ["chunk_id", "doc_items", "message_id", "source_tool"]:
                                if key in event and key not in flat_event:
                                    flat_event[key] = event[key]

                        if event_type == "evidence_summary":
                            raw_evidence_records = event.get("evidence_records")
                            if raw_evidence_records is None and isinstance(event.get("details"), dict):
                                raw_evidence_records = event["details"].get("evidence_records")
                            event_evidence_records = _extract_evidence_records(raw_evidence_records)
                            event_curation_metadata = _build_evidence_curation_metadata(
                                event=event,
                                tool_agent_map=tool_agent_map,
                            ) or _resolve_fallback_evidence_curation_metadata(
                                extraction_candidates,
                                reviewable_extractions,
                            )
                            if isinstance(raw_evidence_records, list):
                                evidence_records = event_evidence_records
                                evidence_curation_metadata = event_curation_metadata
                                evidence_summary_event_received = True
                            if "evidence_records" not in flat_event:
                                if event_evidence_records:
                                    flat_event["evidence_records"] = event_evidence_records
                                elif "evidence_records" in event:
                                    flat_event["evidence_records"] = event["evidence_records"]
                                elif "evidence_records" in (event.get("details") or {}):
                                    flat_event["evidence_records"] = event["details"]["evidence_records"]
                            for key, value in event_curation_metadata.items():
                                flat_event[key] = value
                            yield _stream_event_sse(flat_event)
                            continue

                        reviewable_extraction = _reviewable_extraction_curation_metadata(event)
                        if reviewable_extraction is not None:
                            reviewable_extractions.append(reviewable_extraction)

                        candidate = _build_extraction_candidate_from_tool_event(
                            event,
                            tool_agent_map=tool_agent_map,
                            conversation_summary=prepared_turn.effective_user_message,
                            metadata={"document_name": document_name} if document_name else None,
                            fallback_agent_key=(
                                resolved_route.target_id
                                if resolved_route.mode == "agent"
                                else None
                            ),
                        )
                        if candidate:
                            extraction_candidates.append(candidate)

                        if event_type == INTERNAL_EXTRACTION_RESULT_EVENT_TYPE:
                            continue

                        if not evidence_summary_event_received:
                            evidence_record = _build_evidence_record_from_tool_event(event)
                            if evidence_record:
                                evidence_records.append(evidence_record)

                        if event_type == "TEXT_MESSAGE_CONTENT" and not run_finished:
                            # Match the visible turn buffer. On failure no RUN_FINISHED
                            # arrives, so these deltas are the only recoverable text.
                            delta = event_data.get("content") or event_data.get("delta")
                            if isinstance(delta, str):
                                full_response = delta if event_data.get("observer_reconcile") else full_response + delta

                        if event_type == "RUN_FINISHED":
                            validation_review = event_data.get("validation_review")
                            if validation_review is not None:
                                yield _stream_event_sse(_stream_event_payload(
                                    "VALIDATION_REVIEW_STATUS", session_id=current_session_id,
                                    turn_id=current_turn_id, trace_id=trace_id,
                                    validation_review=validation_review))
                            full_response = event_data.get("response", "")
                            run_finished = True
                            continue

                        if event_type == "RUN_ERROR":
                            runner_error_message = event_data.get("message")
                            runner_error_type = event_data.get("error_type")
                            if not runner_error_message:
                                logger.error(
                                    "Agent sent RUN_ERROR without message field",
                                    extra={"session_id": current_session_id, "turn_id": current_turn_id},
                                )
                                runner_error_message = "Agent error (no details provided)"
                            if not runner_error_type:
                                logger.error(
                                    "Agent sent RUN_ERROR without error_type field",
                                    extra={"session_id": current_session_id, "turn_id": current_turn_id},
                                )
                            logger.error(
                                "Agent error during streaming chat: %s",
                                runner_error_message,
                                extra={
                                    "session_id": current_session_id,
                                    "user_id": user_id,
                                    "trace_id": trace_id,
                                    "turn_id": current_turn_id,
                                    "sentry_skip_event": (
                                        resolved_route.mode == "flow"
                                        or event_data.get("error_type") in REPORTED_GROUP_REFUSAL_CODES
                                        or event_data.get("error_type") == "PaperRunBudgetExceededError"
                                        or event_data.get("failure_category") == "paper_run_budget_exceeded"
                                    ),
                                },
                            )
                            runner_error_message = failure_for_event(event_data).message
                            break

                        yield _stream_event_sse(flat_event)

            if interrupted_message:
                sentry_terminal_status = "cancelled"
                set_sentry_span_status(sentry_transaction, "cancelled")
                for event in persist_failure_events(interrupted_message, state="turn_interrupted"):
                    yield event
                return

            if runner_error_message:
                sentry_terminal_status = "error"
                set_sentry_span_status(sentry_transaction, "internal_error")
                for event in persist_failure_events(runner_error_message, state="turn_failed", error_type=runner_error_type):
                    yield event
                return

            if run_finished:
                flow_terminal_events = flow_outcome.events_for_persistence()
                sentry_terminal_status = "completed"
                set_sentry_span_status(sentry_transaction, "ok")
                (
                    persisted_evidence_records,
                    persisted_curation_metadata,
                    should_emit_fallback_summary,
                ) = _resolve_post_run_evidence_summary(
                    evidence_records=evidence_records,
                    evidence_curation_metadata=evidence_curation_metadata,
                    evidence_summary_event_received=evidence_summary_event_received,
                    extraction_candidates=extraction_candidates,
                    reviewable_extractions=reviewable_extractions,
                )
                if should_emit_fallback_summary and persisted_evidence_records is not None:
                    yield _stream_event_sse(
                        _stream_event_payload(
                            "evidence_summary",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            evidence_records=persisted_evidence_records,
                            **persisted_curation_metadata,
                        )
                    )

                try:
                    assistant_turn = _persist_completed_chat_stream_turn(
                        session_id=current_session_id,
                        user_id=user_id,
                        turn_id=current_turn_id,
                        user_message=prepared_turn.effective_user_message,
                        assistant_message=full_response,
                        trace_id=trace_id,
                        extraction_candidates=extraction_candidates,
                        persisted_extraction_refs=persisted_extraction_refs,
                        document_id=document_id,
                        flow_terminal_events=flow_terminal_events,
                        validation_review=validation_review,
                        evidence_records=persisted_evidence_records,
                        evidence_curation_metadata=persisted_curation_metadata,
                        pending_supplements=prepared_turn.pending_supplements,
                    )
                except ChatHistorySessionNotFoundError:
                    sentry_terminal_status = "session_gone"
                    set_sentry_span_status(sentry_transaction, "not_found")
                    yield _stream_event_sse(
                        _build_terminal_turn_event(
                            "session_gone",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            message="Chat session is no longer available.",
                        )
                    )
                    return
                except ChatStreamAssistantSaveFailedError as exc:
                    sentry_terminal_status = "save_failed"
                    set_sentry_span_status(sentry_transaction, "internal_error")
                    root_exc = exc.__cause__ or exc
                    logger.error(
                        "Failed to persist durable stream assistant turn for session %s",
                        current_session_id,
                        extra={
                            "session_id": current_session_id,
                            "user_id": user_id,
                            "trace_id": trace_id,
                            "turn_id": current_turn_id,
                        },
                        exc_info=True,
                    )
                    yield _stream_event_sse(
                        _stream_event_payload(
                            "SUPERVISOR_ERROR",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            details=_stream_error_details(
                                error="Failed to save the assistant response.",
                                exc=root_exc,
                                message="The chat response completed, but saving the durable assistant turn failed.",
                            ),
                        )
                    )
                    yield _stream_event_sse(
                        _build_terminal_turn_event(
                            "turn_save_failed",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            message="Chat completed, but the assistant response could not be saved.",
                            error_type=type(root_exc).__name__,
                        )
                    )
                    return
                except Exception as exc:
                    sentry_terminal_status = "error"
                    set_sentry_span_status(sentry_transaction, "internal_error")
                    logger.error(
                        "Failed to persist durable stream completion side effects for session %s",
                        current_session_id,
                        extra={
                            "session_id": current_session_id,
                            "user_id": user_id,
                            "trace_id": trace_id,
                            "turn_id": current_turn_id,
                        },
                        exc_info=True,
                    )
                    yield _stream_event_sse(
                        _stream_event_payload(
                            "SUPERVISOR_ERROR",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            timestamp=datetime.now(timezone.utc).isoformat(),
                            details=_stream_error_details(
                                error="Failed to save chat side effects.",
                                exc=exc,
                                message=(
                                    "The chat response completed, but saving durable stream side effects failed."
                                ),
                            ),
                        )
                    )
                    yield _stream_event_sse(
                        _build_terminal_turn_event(
                            "turn_failed",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=trace_id,
                            message="Chat completed, but durable side effects could not be saved.",
                            error_type=type(exc).__name__,
                        )
                    )
                    return

                generated_title_candidate = _generate_title_from_turn(
                    user_message=prepared_turn.effective_user_message,
                    assistant_message=assistant_turn.content,
                )
                set_redacted_ai_span_data(
                    sentry_transaction,
                    "ai_curation.finalization.status",
                    (
                        "completed_with_warnings"
                        if sentry_error_event_count
                        else "completed"
                    ),
                )
                set_redacted_ai_span_data(
                    sentry_transaction,
                    "ai_curation.agent.output",
                    assistant_turn.content,
                )
                for flow_event in flow_terminal_events:
                    if flow_event.get("type") == "RUN_FINISHED":
                        continue
                    durable_flow_event = dict(flow_event)
                    durable_flow_event["session_id"] = current_session_id
                    durable_flow_event["turn_id"] = current_turn_id
                    if not durable_flow_event.get("trace_id"):
                        durable_flow_event["trace_id"] = assistant_turn.trace_id or trace_id
                    yield _stream_event_sse(durable_flow_event)
                if resolved_route.mode == "flow" and not any(
                    event.get("type") == "CHAT_OUTPUT_READY"
                    for event in flow_terminal_events
                ):
                    yield _stream_event_sse(
                        _stream_event_payload(
                            "TEXT_MESSAGE_CONTENT",
                            session_id=current_session_id,
                            turn_id=current_turn_id,
                            trace_id=assistant_turn.trace_id or trace_id,
                            content=assistant_turn.content,
                            observer_reconcile=True,
                        )
                    )
                yield _stream_event_sse(
                    _build_terminal_turn_event(
                        "turn_completed",
                        session_id=current_session_id,
                        turn_id=current_turn_id,
                        trace_id=assistant_turn.trace_id or trace_id,
                        message="Chat turn completed.",
                    )
                )
                return

            sentry_terminal_status = "incomplete"
            set_sentry_span_status(sentry_transaction, "internal_error")
            terminal_type, incomplete_message = _persist_failure_notice(
                session_id=current_session_id, user_id=user_id, turn_id=current_turn_id,
                user_message=prepared_turn.effective_user_message,
                message="The request ended before completion. You can send the request again later.",
                partial_response=full_response, trace_id=trace_id, document_id=document_id,
                persisted_extraction_refs=persisted_extraction_refs,
            )
            yield _stream_event_sse(
                _build_terminal_turn_event(
                    terminal_type,
                    assistant_rescue_allowed=False,
                    session_id=current_session_id,
                    turn_id=current_turn_id,
                    trace_id=trace_id,
                    message=incomplete_message,
                    error_type="IncompleteRun",
                )
            )
        except ReviewInterrupted:
            sentry_terminal_status = "cancelled"
            set_sentry_span_status(sentry_transaction, "cancelled")
            notice = "Validation review was stopped. Saved results and history remain available for continued review."
            for event in persist_failure_events(notice, state="turn_interrupted"):
                yield event
        except asyncio.CancelledError:
            sentry_terminal_status = "cancelled"
            set_sentry_span_status(sentry_transaction, "cancelled")
            logger.info(
                "Chat stream cancelled for session %s",
                current_session_id,
                extra={
                    "session_id": current_session_id,
                    "user_id": user_id,
                    "trace_id": trace_id,
                    "turn_id": current_turn_id,
                },
            )
            terminal_events = persist_failure_events(
                "The connection was interrupted before the request finished. You can send the request again later.",
                state="turn_interrupted", error_type="StreamCancelled",
            )
            yield _stream_event_sse(
                _stream_event_payload(
                    "SUPERVISOR_ERROR",
                    session_id=current_session_id,
                    turn_id=current_turn_id,
                    trace_id=trace_id,
                    timestamp=datetime.now(timezone.utc).isoformat(),
                    details={
                        "error": "Stream cancelled unexpectedly",
                        "context": "asyncio.CancelledError",
                        "message": (
                            "The request was interrupted. Please provide feedback using the ⋮ menu, then try your query again."
                        ),
                    },
                )
            )
            for event in terminal_events:
                yield event
        except Exception as exc:
            sentry_terminal_status = "error"
            set_sentry_span_status(sentry_transaction, "internal_error")
            setup_failed = getattr(exc, "_preferred_flow_setup_failed", False)
            if setup_failed:
                try:
                    report_runtime_exception(
                        sanitized_runtime_error("Preferred-flow setup failed"),
                        component="preferred_flow_chat_stream",
                        operation="setup_failed",
                        context={"exception_type": type(exc).__name__},
                    )
                except Exception:
                    # Reporting cannot interrupt terminal recovery or replay.
                    pass
            logger.error(
                "Stream error: %s",
                type(exc).__name__ if setup_failed else exc,
                extra={
                    "session_id": current_session_id,
                    "user_id": user_id,
                    "trace_id": trace_id,
                    "turn_id": current_turn_id,
                    "sentry_skip_event": setup_failed,
                },
                exc_info=not setup_failed,
            )
            terminal_type, safe_message = _persist_failure_notice(
                session_id=current_session_id, user_id=user_id, turn_id=current_turn_id,
                user_message=prepared_turn.effective_user_message,
                message=classify_failure(exc).message, partial_response=full_response,
                trace_id=trace_id, document_id=document_id,
                persisted_extraction_refs=persisted_extraction_refs,
            )
            yield _stream_event_sse(
                _stream_event_payload(
                    "SUPERVISOR_ERROR",
                    session_id=current_session_id,
                    turn_id=current_turn_id,
                    trace_id=trace_id,
                    timestamp=datetime.now(timezone.utc).isoformat(),
                    details=_stream_error_details(
                        error=safe_message,
                        exc=exc,
                        message=safe_message,
                    ),
                )
            )
            yield _stream_event_sse(
                _build_terminal_turn_event(
                    terminal_type,
                    assistant_rescue_allowed=False,
                    session_id=current_session_id,
                    turn_id=current_turn_id,
                    trace_id=trace_id,
                    message=safe_message,
                    error_type=type(exc).__name__,
                )
            )
        finally:
            set_redacted_ai_span_data(
                sentry_transaction,
                "ai_curation.error.event_count",
                sentry_error_event_count,
            )
            set_redacted_ai_span_data(
                sentry_transaction,
                "ai_curation.finalization.status",
                (
                    "completed_with_warnings"
                    if sentry_terminal_status == "completed" and sentry_error_event_count
                    else sentry_terminal_status
                ),
            )
            try:
                await stream_lifecycle.finalize(generated_title_candidate)
            finally:
                sentry_transaction_context_manager.__exit__(None, None, None)

    run_id = f"assistant_chat_turn:{session_id}:{prepared_turn.turn_id}"

    def terminal_error_event(exc: Exception) -> str:
        message = classify_failure(exc).message
        return _stream_event_sse(
            _build_terminal_turn_event(
                "turn_failed",
                session_id=session_id,
                turn_id=prepared_turn.turn_id,
                message=message,
                error_type=type(exc).__name__,
            )
        )

    try:
        executable_run, created = await executable_run_manager.get_or_start_stream(
            run_id=run_id,
            kind="assistant_chat_turn",
            owner_user_id=user_id,
            session_id=session_id,
            turn_id=prepared_turn.turn_id,
            stream_factory=generate_stream,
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


@router.post("/chat/stop")
async def stop_chat(request: StopRequest, user: Dict[str, Any] = get_auth_dependency()):
    """Best-effort cancel of a running chat stream for the given session.

    Note: Stop is cooperative - it signals the stream to stop at the next event,
    but cannot interrupt long-running tool calls mid-execution.
    """
    session_id = request.session_id
    requester_id = user.get("sub")
    if not requester_id:
        raise HTTPException(status_code=401, detail="User identifier not found in token")

    owner_id = _LOCAL_SESSION_OWNERS.get(session_id)
    if owner_id is None:
        owner_id = await get_stream_owner(session_id)
    active_run = await executable_run_manager.get_active_session_run(session_id)
    if owner_id is None and active_run is not None:
        owner_id = active_run.owner_user_id
    if owner_id and owner_id != requester_id:
        raise HTTPException(status_code=403, detail="You do not have permission to cancel this session")

    # Check if stream is active (either locally or in Redis)
    local_event = _LOCAL_CANCEL_EVENTS.get(session_id)
    stream_active = await is_stream_active(session_id)

    if stream_active and owner_id is None:
        raise HTTPException(status_code=403, detail="Unable to verify stream ownership for cancellation")

    executable_run_cancel_requested = False
    if active_run is not None:
        try:
            executable_run_cancel_requested = (
                await executable_run_manager.request_cancel_for_session(
                    session_id=session_id,
                    owner_user_id=requester_id,
                )
                is not None
            )
        except ExecutableRunAccessError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc

    if not local_event and not stream_active and not executable_run_cancel_requested:
        return {"status": "ok", "message": "No running chat for this session."}

    # Signal cancellation via Redis (cross-worker) and local event (same-worker)
    await set_cancel_signal(session_id)
    if local_event:
        local_event.set()

    return {"status": "ok", "message": "Cancellation requested (cooperative - may take a moment)."}


@router.post(
    "/chat/{session_id}/assistant-rescue",
    response_model=AssistantRescueResponse,
    responses={
        409: {
            "description": (
                "The referenced user turn is missing, or the retry payload conflicts "
                "with an existing assistant turn for the same turn_id."
            )
        }
    },
)
async def assistant_rescue(
    session_id: str,
    request: AssistantRescueRequest,
    db: Session = Depends(get_db),
    user: Dict[str, Any] = get_auth_dependency(),
    background_tasks: BackgroundTasks = None,
):
    """Backfill one durable assistant turn; retries must reuse the stored payload."""

    user_id = _require_user_sub(user)
    repository = _get_chat_history_repository(db)

    try:
        session = repository.get_session(
            session_id=session_id,
            user_auth_sub=user_id,
        )
        if session is None:
            raise HTTPException(status_code=404, detail="Chat session not found")

        user_turn = repository.get_message_by_turn_id(
            session_id=session_id,
            user_auth_sub=user_id,
            turn_id=request.turn_id,
            role="user",
        )
        if user_turn is None:
            raise HTTPException(status_code=409, detail="Chat user turn not found")

        assistant_turn = repository.append_message(
            session_id=session_id,
            user_auth_sub=user_id,
            chat_kind=ASSISTANT_CHAT_KIND,
            role="assistant",
            content=request.content,
            turn_id=request.turn_id,
            trace_id=request.trace_id,
        )
        if not assistant_turn.created:
            conflicting_fields = _assistant_rescue_conflicting_fields(
                existing_turn=assistant_turn.message,
                content=request.content,
                trace_id=request.trace_id,
            )
            if conflicting_fields:
                db.rollback()
                raise HTTPException(
                    status_code=409,
                    detail=(
                        "Assistant rescue payload conflicts with existing assistant turn "
                        f"for fields: {', '.join(conflicting_fields)}"
                    ),
                )
        db.commit()
        _queue_chat_title_backfill(
            background_tasks,
            session_id=session_id,
            user_id=user_id,
            preferred_generated_title=_generate_title_from_turn(
                user_message=user_turn.content,
                assistant_message=assistant_turn.message.content,
            ),
        )
    except HTTPException:
        raise
    except ValueError as exc:
        _rollback_and_raise(
            db,
            status_code=400,
            detail="Invalid assistant rescue request",
            exc=exc,
            log_message=f"Failed to rescue assistant turn for session {session_id}",
            level=logging.WARNING,
        )
    except ChatHistorySessionNotFoundError as exc:
        _rollback_and_raise(db, status_code=404, detail="Chat session not found", exc=exc)
    except Exception as exc:
        logger.error(
            "Failed to rescue assistant turn for session %s",
            session_id,
            extra={"session_id": session_id, "user_id": user_id, "turn_id": request.turn_id},
            exc_info=True,
        )
        _rollback_and_raise(
            db,
            status_code=500,
            detail="Failed to rescue assistant turn",
            exc=exc,
        )

    return AssistantRescueResponse(
        session_id=session_id,
        turn_id=request.turn_id,
        created=assistant_turn.created,
        trace_id=assistant_turn.message.trace_id,
    )


def _refresh_turn_review(turn, owner_id, session_id):
    from src.lib.validation_review.chat import refresh_saved_status
    payload = getattr(turn, "payload_json", None)
    return refresh_saved_status(owner_id=owner_id, session_id=session_id,
                                saved_status=payload.get("validation_review") if isinstance(payload, dict) else None)


def _refresh_turn_response(turn, owner_id, session_id, status):
    from src.lib.validation_review.chat import refresh_saved_response
    return refresh_saved_response(owner_id=owner_id, session_id=session_id, status=status, original=turn.content)


def _refresh_turn_evidence(owner_id, session_id, status):
    from src.lib.validation_review.chat import refresh_saved_evidence
    return refresh_saved_evidence(owner_id=owner_id, session_id=session_id, status=status)
