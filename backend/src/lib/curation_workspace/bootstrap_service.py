"""Bootstrap and manual-create orchestration for curation workspace sessions."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
import logging
from typing import Any, Sequence
from uuid import UUID

from fastapi import HTTPException, status
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
from src.lib.curation_workspace.curation_prep_invocation import (
    _build_prep_completion_summary,
    run_chat_curation_prep,
    validate_chat_curation_prep_request,
)
from src.lib.curation_workspace.curation_prep_service import (
    CommittedPrepSources,
    CurationPrepPersistenceContext,
    build_flow_scope_confirmation,
    run_curation_prep,
    summarize_curation_prep_scope,
)
from src.lib.curation_workspace.extraction_results import list_extraction_results
from src.lib.curation_workspace.models import (
    CurationCandidate as CandidateModel,
    CurationExtractionResultRecord as ExtractionResultModel,
    CurationReviewSession as ReviewSessionModel,
    DomainEnvelopeModel,
)
from src.lib.curation_workspace.pipeline import (
    PipelineExecutionMode,
    PostCurationPipelineRequest,
    run_post_curation_pipeline,
)
from src.lib.http_errors import raise_sanitized_http_exception
from src.lib.curation_workspace.removed_file_gate import require_quoted_files_ready
from src.lib.curation_workspace.session_service import (
    PreparedSessionUpsertRequest,
    find_reusable_prepared_session,
    get_session_detail,
    upsert_prepared_session,
)
from src.lib.context import get_current_trace_id
from src.lib.observability.sentry import (
    gen_ai_invoke_agent_span,
    set_redacted_ai_span_data,
    set_sentry_span_status,
)
from src.models.sql.pdf_document import PDFDocument
from src.schemas.curation_prep import (
    CurationPrepAgentOutput,
    CurationPrepChatRunRequest,
    CurationPrepChatRunResponse,
    CurationPrepPreparedSession,
)
from src.schemas.curation_workspace import (
    CurationActorType,
    CurationDocumentBootstrapAvailabilityResponse,
    CurationDocumentBootstrapRequest,
    CurationDocumentBootstrapResponse,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
    CurationSessionCreateRequest,
    CurationSessionCreateResponse,
    CurationSessionStatus,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FlowCurationHandoffResult:
    review_session_ids: list[str]
    adapter_keys: list[str]


def create_manual_session(
    request: CurationSessionCreateRequest,
    *,
    current_user_id: str,
    actor_claims: dict[str, str | None],
    db: Session,
) -> CurationSessionCreateResponse:
    """Create an empty manual session without replaying the prep pipeline."""

    _require_document(db, request.document_id)

    prepared_at = datetime.now(timezone.utc)
    result = upsert_prepared_session(
        db,
        PreparedSessionUpsertRequest(
            document_id=request.document_id,
            adapter_key=request.adapter_key,
            created_by_id=current_user_id,
            notes=request.notes,
            tags=list(request.tags),
            prepared_at=prepared_at,
            status=CurationSessionStatus.NEW,
            candidates=[],
            session_created_actor_type=CurationActorType.USER,
            session_created_actor=_actor_payload(actor_claims),
            session_created_message="Manual review session created via curation workspace API",
        ),
    )

    return CurationSessionCreateResponse(
        created=result.created,
        session=get_session_detail(db, result.session_id, owner_sub=current_user_id),
    )


async def prepare_chat_curation_sessions(
    request: CurationPrepChatRunRequest,
    *,
    current_user_id: str,
    active_groups: tuple[str, ...] | None = None,
    db: Session,
) -> CurationPrepChatRunResponse:
    """Prepare chat findings and bootstrap one review session per adapter in scope."""

    try:
        prep_response = await run_chat_curation_prep(
            request,
            user_id=current_user_id,
            db=db,
        )
        prepared_sessions: list[CurationPrepPreparedSession] = []
        visible_candidate_count = 0

        for adapter_key in prep_response.adapter_keys:
            bootstrap_response = await bootstrap_document_session(
                prep_response.document_id,
                CurationDocumentBootstrapRequest(
                    adapter_key=adapter_key,
                    origin_session_id=request.session_id,
                ),
                current_user_id=current_user_id,
                active_groups=active_groups,
                db=db,
                manage_transaction=False,
            )
            visible_candidate_count += bootstrap_response.session.progress.total_candidates
            prepared_sessions.append(
                CurationPrepPreparedSession(
                    session_id=bootstrap_response.session.session_id,
                    adapter_key=adapter_key,
                    created=bootstrap_response.created,
                )
            )

        db.commit()
        updates: dict[str, Any] = {
            "prepared_sessions": prepared_sessions,
        }
        if visible_candidate_count != prep_response.candidate_count:
            updates["candidate_count"] = visible_candidate_count
            updates["summary_text"] = _build_prep_completion_summary(
                candidate_count=visible_candidate_count,
                adapter_keys=prep_response.adapter_keys,
            )
        return prep_response.model_copy(update=updates)
    except Exception:
        if db.in_transaction():
            db.rollback()
        raise


async def run_flow_curation_handoff(
    *,
    extraction_results: Sequence[CurationExtractionResultRecord],
    document_id: str,
    runner_user_id: str,
    active_groups: tuple[str, ...] | None = None,
    flow_run_id: str | None,
    origin_session_id: str | None,
    conversation_summary: str | None,
    curation_layout: Any = None,
    db: Session,
    manage_transaction: bool = True,
    committed_sources: CommittedPrepSources | None = None,
) -> FlowCurationHandoffResult:
    """Run curation prep and bootstrap one runner-owned session per adapter."""

    adapter_keys = _handoff_adapter_keys(extraction_results)
    trace_id = get_current_trace_id()
    with gen_ai_invoke_agent_span(
        agent_name="Curation Handoff",
        model="deterministic_curation_handoff_v1",
        conversation_id=origin_session_id or flow_run_id or trace_id or document_id,
        provider_name="ai_curation",
        response_streaming=False,
        workflow="curation_handoff",
        agent_key="curation_handoff",
        agent_source="deterministic",
        trace_id=trace_id,
        flow_run_id=flow_run_id,
        document_id=document_id,
        document_present=True,
        candidate_count=sum(
            max(int(record.candidate_count), 0) for record in extraction_results
        ),
        span_data={
            "ai_curation.curation_handoff.adapter_count": len(adapter_keys),
            "ai_curation.curation_prep.extraction_result_count": len(extraction_results),
        },
    ) as sentry_span:
        try:
            result = await _run_flow_curation_handoff_impl(
                extraction_results=extraction_results,
                document_id=document_id,
                runner_user_id=runner_user_id,
                active_groups=active_groups,
                flow_run_id=flow_run_id,
                origin_session_id=origin_session_id,
                conversation_summary=conversation_summary,
                curation_layout=curation_layout,
                db=db,
                adapter_keys=adapter_keys,
                committed_sources=committed_sources,
                trace_id=trace_id,
                manage_transaction=manage_transaction,
            )
        except Exception as exc:
            if sentry_span is not None:
                set_sentry_span_status(
                    sentry_span,
                    "invalid_argument" if isinstance(exc, ValueError) else "internal_error",
                )
                set_redacted_ai_span_data(
                    sentry_span,
                    "ai_curation.curation_handoff.status",
                    "error",
                )
                set_redacted_ai_span_data(
                    sentry_span,
                    "ai_curation.error.detail",
                    {
                        "phase": "curation_handoff",
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
            raise

        if sentry_span is not None:
            set_sentry_span_status(sentry_span, "ok")
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_handoff.status",
                "success",
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_handoff.review_session_count",
                len(result.review_session_ids),
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.agent.output",
                {
                    "review_session_count": len(result.review_session_ids),
                    "adapter_keys": result.adapter_keys,
                },
            )
        return result


@dataclass(frozen=True)
class _HandoffPrepGroup:
    adapter_key: str
    records: tuple[CurationExtractionResultRecord, ...]
    apply_layout: bool


def _is_custom_profile_extraction_record(
    db: Session,
    record: CurationExtractionResultRecord,
) -> bool:
    """True when an extraction record came from a custom-profile extraction step."""

    if not str(record.agent_key or "").startswith("ca_"):
        return False

    raw_receipt: Any = None
    if isinstance(record.metadata, Mapping):
        raw_receipt = record.metadata.get("execution_receipt")
    if not isinstance(raw_receipt, Mapping) and record.extraction_result_id:
        try:
            row = db.get(ExtractionResultModel, UUID(str(record.extraction_result_id)))
        except (ValueError, TypeError):
            row = None
        candidate_receipt = getattr(row, "execution_receipt", None)
        if isinstance(candidate_receipt, Mapping):
            raw_receipt = candidate_receipt

    if isinstance(raw_receipt, Mapping):
        output_contract = raw_receipt.get("output_contract")
        if isinstance(output_contract, Mapping):
            return (
                output_contract.get("output_mode") == "profile_bound_generic"
                and output_contract.get("generic_profile_ref") is not None
            )
        return False

    return record.adapter_key == "generic"


def _layout_source_node_ids(curation_layout: Any) -> set[str]:
    if curation_layout is None:
        return set()
    sources = (
        curation_layout.get("sources")
        if isinstance(curation_layout, Mapping)
        else getattr(curation_layout, "sources", None)
    )
    if not sources:
        return set()
    ids: set[str] = set()
    for source in sources:
        raw_id = (
            source.get("source_node_id")
            if isinstance(source, Mapping)
            else getattr(source, "source_node_id", None)
        )
        if isinstance(raw_id, str) and raw_id.strip():
            ids.add(raw_id.strip())
    return ids


def _record_step_id(db: Session, record: CurationExtractionResultRecord) -> str | None:
    if isinstance(record.metadata, Mapping):
        ec = record.metadata.get("execution_context")
        if isinstance(ec, Mapping):
            step_id = ec.get("step_id")
            if isinstance(step_id, str) and step_id.strip():
                return step_id.strip()
    if record.extraction_result_id:
        try:
            row = db.get(ExtractionResultModel, UUID(str(record.extraction_result_id)))
        except (ValueError, TypeError):
            row = None
        meta = getattr(row, "extraction_metadata", None)
        if isinstance(meta, Mapping):
            ec = meta.get("execution_context")
            if isinstance(ec, Mapping):
                step_id = ec.get("step_id")
                if isinstance(step_id, str) and step_id.strip():
                    return step_id.strip()
    return None


def _handoff_prep_groups(
    db: Session,
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    adapter_keys: Sequence[str],
    curation_layout: Any,
) -> list[_HandoffPrepGroup]:
    """Partition handoff records into session groups.

    When a curation_layout is configured:
    - For ``generic`` records, separate custom-profile steps (apply_layout=True) from
      unprofiled generic steps like General PDF Extraction (apply_layout=False).
    - For built-in domain adapters (including custom clones with domain schemas),
      set apply_layout=True when at least one record's source step is configured in
      curation_layout.sources; unconfigured built-in steps keep apply_layout=False.
    """

    configured_source_ids = _layout_source_node_ids(curation_layout)
    groups: list[_HandoffPrepGroup] = []
    for adapter_key in adapter_keys:
        adapter_records = [
            record for record in extraction_results if record.adapter_key == adapter_key
        ]
        if curation_layout is not None and adapter_key == "generic":
            custom_profile_records = [
                record
                for record in adapter_records
                if _is_custom_profile_extraction_record(db, record)
            ]
            other_generic_records = [
                record
                for record in adapter_records
                if not _is_custom_profile_extraction_record(db, record)
            ]
            if custom_profile_records and other_generic_records:
                groups.append(
                    _HandoffPrepGroup(
                        adapter_key=adapter_key,
                        records=tuple(custom_profile_records),
                        apply_layout=True,
                    )
                )
                groups.append(
                    _HandoffPrepGroup(
                        adapter_key=adapter_key,
                        records=tuple(other_generic_records),
                        apply_layout=False,
                    )
                )
            elif custom_profile_records:
                groups.append(
                    _HandoffPrepGroup(
                        adapter_key=adapter_key,
                        records=tuple(custom_profile_records),
                        apply_layout=True,
                    )
                )
            else:
                groups.append(
                    _HandoffPrepGroup(
                        adapter_key=adapter_key,
                        records=tuple(other_generic_records),
                        apply_layout=False,
                    )
                )
        elif curation_layout is not None and configured_source_ids:
            has_configured_step = any(
                (_record_step_id(db, record) in configured_source_ids)
                for record in adapter_records
            )
            groups.append(
                _HandoffPrepGroup(
                    adapter_key=adapter_key,
                    records=tuple(adapter_records),
                    apply_layout=has_configured_step,
                )
            )
        else:
            groups.append(
                _HandoffPrepGroup(
                    adapter_key=adapter_key,
                    records=tuple(adapter_records),
                    apply_layout=False,
                )
            )
    return groups


_EMPTY_PREP_GROUP_ERROR_TEXT = (
    "No evidence-verified candidates were available to prepare for curation review."
)


def _is_empty_prep_group_error(exc: ValueError) -> bool:
    return str(exc).strip() == _EMPTY_PREP_GROUP_ERROR_TEXT


def _layout_requests_column_selection(
    curation_layout: Any,
    *,
    step_ids: set[str] | None = None,
) -> bool:
    if curation_layout is None:
        return False
    sources = (
        curation_layout.get("sources")
        if isinstance(curation_layout, Mapping)
        else getattr(curation_layout, "sources", None)
    )
    if not sources:
        return False
    for source in sources:
        if step_ids is not None:
            source_id = (
                source.get("source_node_id")
                if isinstance(source, Mapping)
                else getattr(source, "source_node_id", None)
            )
            if not isinstance(source_id, str) or source_id.strip() not in step_ids:
                continue
        visible_fields = (
            source.get("visible_fields")
            if isinstance(source, Mapping)
            else getattr(source, "visible_fields", None)
        )
        if visible_fields is not None:
            return True
    return False


def _is_untouched_reusable_session(session_row: ReviewSessionModel | None) -> bool:
    if session_row is None:
        return False
    return (
        session_row.status == CurationSessionStatus.NEW
        and int(session_row.reviewed_candidates or 0) == 0
        and not session_row.submissions
        and not any(
            entry.candidate_id is not None or entry.draft_id is not None
            for entry in session_row.action_log_entries
        )
    )


async def _run_flow_curation_handoff_impl(
    *,
    extraction_results: Sequence[CurationExtractionResultRecord],
    document_id: str,
    runner_user_id: str,
    active_groups: tuple[str, ...] | None,
    flow_run_id: str | None,
    origin_session_id: str | None,
    conversation_summary: str | None,
    curation_layout: Any = None,
    db: Session,
    adapter_keys: Sequence[str],
    trace_id: str | None,
    manage_transaction: bool = True,
    committed_sources: CommittedPrepSources | None = None,
) -> FlowCurationHandoffResult:
    try:
        if not adapter_keys:
            raise ValueError(
                "Curation handoff requires extraction results for at least one adapter key."
            )

        prep_groups = _handoff_prep_groups(
            db,
            extraction_results,
            adapter_keys=adapter_keys,
            curation_layout=curation_layout,
        )

        reusable_session_ids = _find_reusable_flow_handoff_sessions(
            db,
            extraction_results=extraction_results,
            document_id=document_id,
            runner_user_id=runner_user_id,
            flow_run_id=flow_run_id,
            adapter_keys=adapter_keys,
            prep_groups=prep_groups,
            curation_layout=curation_layout,
        )
        if reusable_session_ids is not None:
            if committed_sources is not None:
                # Adopting an existing flow session bypasses the bootstrap pipeline.
                # Its first publication on a batch paper still needs the file gate.
                require_quoted_files_ready(
                    db,
                    document_id=document_id,
                    envelope_jsons=db.scalars(
                        select(DomainEnvelopeModel.envelope_json).where(
                            DomainEnvelopeModel.session_id.in_([UUID(sid) for sid in reusable_session_ids])
                        )
                    ),
                )
            if curation_layout is not None:
                from src.lib.curation_workspace.workspace_layout import (
                    apply_default_supporting_row_layout_to_session,
                    apply_flow_curation_layout_to_session,
                )

                # Apply layout only to matched untouched sessions
                # (e.g., a configured handoff following an earlier plain handoff),
                # matching by canonical source extraction IDs rather than position.
                reusable_uuids = [
                    _parse_uuid(sid, field_name="session_id")
                    for sid in reusable_session_ids
                ]
                source_ids_by_reusable_session: dict[str, set[str]] = {}
                for session_uuid, source_extraction_result_id in db.execute(
                    select(
                        CandidateModel.session_id,
                        DomainEnvelopeModel.source_extraction_result_id,
                    )
                    .join(
                        DomainEnvelopeModel,
                        DomainEnvelopeModel.envelope_id == CandidateModel.envelope_id,
                    )
                    .where(CandidateModel.session_id.in_(reusable_uuids))
                ).all():
                    if source_extraction_result_id is not None:
                        source_ids_by_reusable_session.setdefault(
                            str(session_uuid), set()
                        ).add(str(source_extraction_result_id))

                group_by_source_ids = {
                    frozenset(str(record.extraction_result_id) for record in group.records): group
                    for group in prep_groups
                }
                fetched_reusable_rows = db.scalars(
                    select(ReviewSessionModel).where(
                        ReviewSessionModel.id.in_(reusable_uuids)
                    )
                ).all()
                reusable_rows = (
                    {str(row.id): row for row in fetched_reusable_rows}
                    if isinstance(fetched_reusable_rows, Sequence)
                    else {}
                )
                for session_id in reusable_session_ids:
                    matched_group = group_by_source_ids.get(
                        frozenset(source_ids_by_reusable_session.get(session_id, ()))
                    )
                    if matched_group is None:
                        continue
                    session_row = reusable_rows.get(session_id)
                    if not _is_untouched_reusable_session(session_row):
                        continue
                    if matched_group.apply_layout:
                        apply_flow_curation_layout_to_session(
                            db,
                            session_id=session_id,
                            curation_layout=curation_layout,
                            extraction_results=matched_group.records,
                        )
                    elif getattr(session_row, "adapter_key", None) not in {None, "generic"}:
                        apply_default_supporting_row_layout_to_session(
                            db,
                            session_id=session_id,
                        )
            elif hasattr(db, "scalars"):
                from src.lib.curation_workspace.workspace_layout import (
                    apply_default_supporting_row_layout_to_session,
                )

                reusable_uuids = [
                    _parse_uuid(sid, field_name="session_id")
                    for sid in reusable_session_ids
                ]
                fetched_reusable_rows = db.scalars(
                    select(ReviewSessionModel).where(
                        ReviewSessionModel.id.in_(reusable_uuids)
                    )
                ).all()
                reusable_rows = (
                    {str(row.id): row for row in fetched_reusable_rows}
                    if isinstance(fetched_reusable_rows, Sequence)
                    else {}
                )
                for session_id in reusable_session_ids:
                    session_row = reusable_rows.get(session_id)
                    if (
                        _is_untouched_reusable_session(session_row)
                        and getattr(session_row, "adapter_key", None) not in {None, "generic"}
                    ):
                        apply_default_supporting_row_layout_to_session(
                            db,
                            session_id=session_id,
                        )
            if manage_transaction:
                db.commit()
            else:
                db.flush()
            return FlowCurationHandoffResult(
                review_session_ids=reusable_session_ids,
                adapter_keys=list(adapter_keys),
            )

        async def _prep_group(group: _HandoffPrepGroup) -> str | None:
            records = list(group.records)
            persisted_ids: list[str] = []
            await run_curation_prep(
                records,
                scope_confirmation=build_flow_scope_confirmation(
                    records,
                    flow_name="curation handoff",
                ),
                persistence_context=CurationPrepPersistenceContext(
                    document_id=document_id,
                    source_kind=CurationExtractionSourceKind.FLOW,
                    origin_session_id=origin_session_id,
                    trace_id=trace_id,
                    flow_run_id=flow_run_id,
                    user_id=runner_user_id,
                    conversation_summary=conversation_summary,
                    workflow="curation_handoff",
                    committed_sources=committed_sources,
                    on_persisted=persisted_ids.append,
                ),
                db=db,
            )
            return persisted_ids[-1] if persisted_ids else None

        async def _bootstrap_group(
            group: _HandoffPrepGroup,
            *,
            exclude_session_ids: Sequence[str] = (),
            prep_extraction_result_id: str | None = None,
        ) -> str:
            apply_custom_layout = bool(group.apply_layout and curation_layout is not None)
            bootstrap_kwargs: dict[str, Any] = {
                "current_user_id": runner_user_id,
                "active_groups": active_groups,
                "db": db,
                "manage_transaction": False,
            }
            if exclude_session_ids:
                bootstrap_kwargs["exclude_session_ids"] = tuple(exclude_session_ids)
            if prep_extraction_result_id is not None:
                bootstrap_kwargs["prep_extraction_result_id"] = prep_extraction_result_id
            if apply_custom_layout:
                bootstrap_kwargs["apply_default_supporting_layout"] = False
            bootstrap_response = await bootstrap_document_session(
                document_id,
                CurationDocumentBootstrapRequest(
                    adapter_key=group.adapter_key,
                    flow_run_id=flow_run_id,
                    origin_session_id=origin_session_id,
                ),
                **bootstrap_kwargs,
            )
            if apply_custom_layout:
                from src.lib.curation_workspace.workspace_layout import (
                    apply_flow_curation_layout_to_session,
                )

                apply_flow_curation_layout_to_session(
                    db,
                    session_id=bootstrap_response.session.session_id,
                    curation_layout=curation_layout,
                    extraction_results=group.records,
                )
            else:
                from src.lib.curation_workspace.workspace_layout import (
                    clear_flow_curation_layout_from_session,
                )

                clear_flow_curation_layout_from_session(
                    db,
                    session_id=bootstrap_response.session.session_id,
                )
            return bootstrap_response.session.session_id

        review_session_ids: list[str] = []
        prepared_adapter_keys: list[str] = []
        has_split_adapter = len(prep_groups) > len(adapter_keys)
        if has_split_adapter:
            empty_group_errors: list[ValueError] = []
            for group in prep_groups:
                try:
                    prep_id = await _prep_group(group)
                except ValueError as exc:
                    if _is_empty_prep_group_error(exc):
                        empty_group_errors.append(exc)
                        continue
                    raise
                session_id = await _bootstrap_group(
                    group,
                    exclude_session_ids=review_session_ids,
                    prep_extraction_result_id=prep_id,
                )
                review_session_ids.append(session_id)
                if group.adapter_key not in prepared_adapter_keys:
                    prepared_adapter_keys.append(group.adapter_key)
            if not review_session_ids and empty_group_errors:
                raise empty_group_errors[0]
        else:
            empty_group_errors = []
            prepared_groups: list[tuple[_HandoffPrepGroup, str | None]] = []
            for group in prep_groups:
                try:
                    prep_id = await _prep_group(group)
                except ValueError as exc:
                    if _is_empty_prep_group_error(exc):
                        empty_group_errors.append(exc)
                        continue
                    raise
                prepared_groups.append((group, prep_id))
            if not prepared_groups and empty_group_errors:
                raise empty_group_errors[0]
            for group, prep_id in prepared_groups:
                session_id = await _bootstrap_group(
                    group,
                    prep_extraction_result_id=prep_id,
                )
                review_session_ids.append(session_id)
                if group.adapter_key not in prepared_adapter_keys:
                    prepared_adapter_keys.append(group.adapter_key)

        if manage_transaction:
            db.commit()
        else:
            db.flush()
        return FlowCurationHandoffResult(
            review_session_ids=review_session_ids,
            adapter_keys=prepared_adapter_keys or list(adapter_keys),
        )
    except Exception:
        if manage_transaction and db.in_transaction():
            db.rollback()
        raise


def _find_reusable_flow_handoff_sessions(
    db: Session,
    *,
    extraction_results: Sequence[CurationExtractionResultRecord],
    document_id: str,
    runner_user_id: str,
    flow_run_id: str | None,
    adapter_keys: Sequence[str],
    prep_groups: Sequence[_HandoffPrepGroup] | None = None,
    curation_layout: Any = None,
) -> list[str] | None:
    """Return the already-committed handoff for this exact canonical source set."""

    if flow_run_id is None:
        return None

    groups: list[_HandoffPrepGroup]
    if prep_groups is not None:
        groups = list(prep_groups)
    else:
        groups = [
            _HandoffPrepGroup(
                adapter_key=adapter_key,
                records=tuple(
                    record
                    for record in extraction_results
                    if record.adapter_key == adapter_key
                ),
                apply_layout=False,
            )
            for adapter_key in adapter_keys
        ]
    expected_groups = [
        (group, {str(record.extraction_result_id) for record in group.records})
        for group in groups
    ]
    if any(not source_ids for _, source_ids in expected_groups):
        return None

    rows = db.execute(
        select(
            ReviewSessionModel.id,
            ReviewSessionModel.adapter_key,
            DomainEnvelopeModel.source_extraction_result_id,
        )
        .join(CandidateModel, CandidateModel.session_id == ReviewSessionModel.id)
        .join(
            DomainEnvelopeModel,
            DomainEnvelopeModel.envelope_id == CandidateModel.envelope_id,
        )
        .where(ReviewSessionModel.document_id == document_id)
        .where(ReviewSessionModel.flow_run_id == flow_run_id)
        .where(ReviewSessionModel.created_by_id == runner_user_id)
        .where(ReviewSessionModel.adapter_key.in_(adapter_keys))
    ).all()

    source_ids_by_session: dict[tuple[str, UUID], set[str]] = {}
    for session_id, adapter_key, source_extraction_result_id in rows:
        if source_extraction_result_id is None:
            continue
        source_ids_by_session.setdefault((adapter_key, session_id), set()).add(
            str(source_extraction_result_id)
        )

    has_split_adapter = len(groups) > len(adapter_keys)
    reusable_session_ids: list[str] = []
    for group, expected_source_ids in expected_groups:
        matching_session_uuids = [
            session_id
            for (row_adapter_key, session_id), source_ids in source_ids_by_session.items()
            if row_adapter_key == group.adapter_key and source_ids == expected_source_ids
        ]
        if not matching_session_uuids and has_split_adapter:
            summary = summarize_curation_prep_scope(
                group.records,
                adapter_keys=[group.adapter_key],
            )
            if not summary.adapter_keys:
                continue
        if len(matching_session_uuids) != 1:
            return None
        matched_id = matching_session_uuids[0]
        if hasattr(db, "scalars"):
            session_row = db.scalars(
                select(ReviewSessionModel)
                .where(ReviewSessionModel.id == matched_id)
                .options(selectinload(ReviewSessionModel.candidates))
            ).first()
            if session_row is not None:
                from src.lib.curation_workspace.workspace_layout import (
                    has_custom_flow_layout_state,
                )

                has_layout_state = has_custom_flow_layout_state(session_row)
                is_untouched = (
                    session_row.status == CurationSessionStatus.NEW
                    and int(session_row.reviewed_candidates or 0) == 0
                )
                if group.apply_layout and curation_layout is not None:
                    group_step_ids = {
                        step_id
                        for record in group.records
                        if (step_id := _record_step_id(db, record))
                    }
                    group_requires_columns = _layout_requests_column_selection(
                        curation_layout,
                        step_ids=group_step_ids if group_step_ids else None,
                    )
                    # A reviewed session that never had required columns applied cannot be
                    # reused for a configured layout handoff; untouched sessions will have
                    # the requested layout applied before committing.
                    if (
                        not is_untouched
                        and group_requires_columns
                        and session_row.workspace_layout is None
                    ):
                        return None
                elif has_layout_state:
                    # A plain (non-layout) group must never short-circuit onto a session
                    # that still carries custom flow layout columns or hide-rule hidden rows.
                    return None
        reusable_session_ids.append(str(matched_id))

    return reusable_session_ids or None


async def bootstrap_document_session(
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    *,
    current_user_id: str,
    active_groups: tuple[str, ...] | None = None,
    db: Session,
    manage_transaction: bool = True,
    exclude_session_ids: Sequence[str | UUID] = (),
    prep_extraction_result_id: str | UUID | None = None,
    apply_default_supporting_layout: bool = True,
) -> CurationDocumentBootstrapResponse:
    """Replay the newest matching persisted prep result into a review session."""

    _require_document(db, document_id)
    ensure_kwargs: dict[str, Any] = {
        "document_id": document_id,
        "request": request,
        "current_user_id": current_user_id,
    }
    if prep_extraction_result_id is not None:
        ensure_kwargs["prep_extraction_result_id"] = prep_extraction_result_id
    extraction_result = await _ensure_bootstrap_extraction_result(
        db,
        **ensure_kwargs,
    )
    prep_output = _replayable_prep_output(extraction_result)
    adapter_key = _resolved_adapter_key(extraction_result)
    reusable_kwargs: dict[str, Any] = {
        "document_id": document_id,
        "adapter_key": adapter_key,
        "flow_run_id": extraction_result.flow_run_id,
        "prep_extraction_result_id": str(extraction_result.id),
        "owner_id": current_user_id,
    }
    if exclude_session_ids:
        reusable_kwargs["exclude_session_ids"] = exclude_session_ids
    raw_metadata = getattr(extraction_result, "extraction_metadata", None)
    if isinstance(raw_metadata, Mapping):
        raw_source_ids = raw_metadata.get("source_extraction_result_ids")
        if isinstance(raw_source_ids, Sequence) and not isinstance(raw_source_ids, (str, bytes)):
            source_ids = [
                str(source_id).strip()
                for source_id in raw_source_ids
                if str(source_id).strip()
            ]
            if source_ids:
                reusable_kwargs["expected_source_extraction_result_ids"] = source_ids
    prep_envelope_ids = [
        str(ref.envelope_id).strip()
        for ref in (getattr(prep_output, "envelope_refs", None) or ())
        if str(getattr(ref, "envelope_id", "")).strip()
    ]
    if prep_envelope_ids:
        reusable_kwargs["preferred_envelope_ids"] = prep_envelope_ids
    reusable_session = find_reusable_prepared_session(db, **reusable_kwargs)

    prepared_at = datetime.now(timezone.utc)
    try:
        pipeline_result = await run_post_curation_pipeline(
            PostCurationPipelineRequest(
                prep_output=prep_output,
                document_id=document_id,
                source_kind=extraction_result.source_kind,
                adapter_key=adapter_key,
                flow_run_id=extraction_result.flow_run_id,
                origin_session_id=extraction_result.origin_session_id,
                trace_id=extraction_result.trace_id,
                user_id=current_user_id,
                active_groups=active_groups,
                created_by_id=current_user_id,
                notes=reusable_session.notes if reusable_session else None,
                tags=tuple(reusable_session.tags) if reusable_session else (),
                prepared_at=prepared_at,
                review_session_id=reusable_session.session_id if reusable_session else None,
                prep_extraction_result_id=str(extraction_result.id),
                execution_mode=PipelineExecutionMode.SYNC,
            ),
            db=db,
        )

        if pipeline_result.session_id is None:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Bootstrap pipeline did not return a review session identifier",
            )

        if apply_default_supporting_layout and adapter_key not in {None, "generic"}:
            from src.lib.curation_workspace.workspace_layout import (
                apply_default_supporting_row_layout_to_session,
            )

            apply_default_supporting_row_layout_to_session(
                db,
                session_id=pipeline_result.session_id,
            )

        response = CurationDocumentBootstrapResponse(
            created=bool(pipeline_result.created),
            session=get_session_detail(
                db, pipeline_result.session_id, owner_sub=current_user_id
            ),
        )
        if manage_transaction:
            db.commit()
        else:
            db.flush()
        return response
    except Exception:
        if manage_transaction and db.in_transaction():
            db.rollback()
        raise


def get_document_bootstrap_availability(
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    *,
    current_user_id: str,
    db: Session,
) -> CurationDocumentBootstrapAvailabilityResponse:
    """Return whether the current bootstrap selectors can resolve a prep result."""

    _require_document(db, document_id)

    try:
        _select_bootstrap_extraction_result(
            db,
            document_id=document_id,
            request=request,
            current_user_id=current_user_id,
        )
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            flow_run_id = _normalized_optional_str(request.flow_run_id)
            if flow_run_id is not None:
                flow_results = _list_flow_bootstrap_extraction_results(
                    db,
                    document_id=document_id,
                    request=request,
                    current_user_id=current_user_id,
                )
                distinct_adapter_keys = _handoff_adapter_keys(flow_results)
                return CurationDocumentBootstrapAvailabilityResponse(
                    eligible=bool(flow_results) and len(distinct_adapter_keys) == 1,
                )

            origin_session_id = _normalized_optional_str(request.origin_session_id)
            if origin_session_id is None:
                return CurationDocumentBootstrapAvailabilityResponse(eligible=False)

            adapter_key = _normalized_optional_str(request.adapter_key)
            try:
                context, _ = validate_chat_curation_prep_request(
                    session_id=origin_session_id,
                    user_id=current_user_id,
                    db=db,
                    requested_adapter_keys=[adapter_key] if adapter_key is not None else [],
                )
            except ValueError:
                return CurationDocumentBootstrapAvailabilityResponse(eligible=False)

            if not _chat_prep_matches_bootstrap_request(
                document_id=document_id,
                request=request,
                context=context,
            ):
                return CurationDocumentBootstrapAvailabilityResponse(eligible=False)

            return CurationDocumentBootstrapAvailabilityResponse(eligible=True)
        raise

    return CurationDocumentBootstrapAvailabilityResponse(eligible=True)


def _handoff_adapter_keys(
    extraction_results: Sequence[CurationExtractionResultRecord],
) -> list[str]:
    return sorted(
        {
            str(record.adapter_key).strip()
            for record in extraction_results
            if str(record.adapter_key or "").strip()
        }
    )


def _list_flow_bootstrap_extraction_results(
    db: Session,
    *,
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    current_user_id: str,
) -> list[CurationExtractionResultRecord]:
    adapter_key = _normalized_optional_str(request.adapter_key)
    results = list_extraction_results(
        db=db,
        document_id=document_id,
        flow_run_id=_normalized_optional_str(request.flow_run_id),
        origin_session_id=_normalized_optional_str(request.origin_session_id),
        user_id=current_user_id,
        source_kind=CurationExtractionSourceKind.FLOW,
        exclude_agent_keys=[CURATION_PREP_AGENT_ID],
    )
    if adapter_key is not None:
        return [result for result in results if result.adapter_key == adapter_key]
    return results


def _require_document(db: Session, document_id: str) -> PDFDocument:
    document_uuid = _parse_uuid(document_id, field_name="document_id")
    document = db.get(PDFDocument, document_uuid)
    if document is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Document {document_id} not found",
        )
    return document


def _select_bootstrap_extraction_result(
    db: Session,
    *,
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    current_user_id: str,
    prep_extraction_result_id: str | UUID | None = None,
) -> ExtractionResultModel:
    statement = (
        select(ExtractionResultModel)
        .where(ExtractionResultModel.document_id == _parse_uuid(document_id, field_name="document_id"))
        .where(ExtractionResultModel.agent_key == CURATION_PREP_AGENT_ID)
        .where(ExtractionResultModel.user_id == current_user_id)
        .order_by(ExtractionResultModel.created_at.desc(), ExtractionResultModel.id.desc())
    )

    adapter_key = _normalized_optional_str(request.adapter_key)
    flow_run_id = _normalized_optional_str(request.flow_run_id)
    origin_session_id = _normalized_optional_str(request.origin_session_id)

    if prep_extraction_result_id is not None:
        statement = statement.where(
            ExtractionResultModel.id
            == _parse_uuid(
                str(prep_extraction_result_id),
                field_name="prep_extraction_result_id",
            )
        )
    if adapter_key is not None:
        statement = statement.where(ExtractionResultModel.adapter_key == adapter_key)
    if flow_run_id is not None:
        statement = statement.where(ExtractionResultModel.flow_run_id == flow_run_id)
    if origin_session_id is not None:
        statement = statement.where(ExtractionResultModel.origin_session_id == origin_session_id)

    matching_results = list(db.scalars(statement).all())
    if not matching_results:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "No persisted curation prep extraction results were found for "
                f"document {document_id}"
            ),
        )

    if adapter_key is None:
        distinct_adapter_keys = {
            str(result.adapter_key).strip()
            for result in matching_results
            if str(result.adapter_key or "").strip()
        }
        if len(distinct_adapter_keys) > 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Multiple prepared curation sessions are available for this document. "
                    "Choose an adapter-specific entry point or open Curation Inventory to select one."
                ),
            )

    return matching_results[0]


def _chat_prep_matches_bootstrap_request(
    *,
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    context: Any,
) -> bool:
    extraction_results = getattr(context, "extraction_results", None) or []
    if not extraction_results:
        return False

    primary_extraction_result = extraction_results[0]
    if _normalized_optional_str(getattr(primary_extraction_result, "document_id", None)) != str(document_id).strip():
        return False

    requested_flow_run_id = _normalized_optional_str(request.flow_run_id)
    if requested_flow_run_id is None:
        return True

    return _normalized_optional_str(getattr(primary_extraction_result, "flow_run_id", None)) == requested_flow_run_id


async def _ensure_bootstrap_extraction_result(
    db: Session,
    *,
    document_id: str,
    request: CurationDocumentBootstrapRequest,
    current_user_id: str,
    prep_extraction_result_id: str | UUID | None = None,
) -> ExtractionResultModel:
    select_kwargs: dict[str, Any] = {
        "document_id": document_id,
        "request": request,
        "current_user_id": current_user_id,
    }
    if prep_extraction_result_id is not None:
        select_kwargs["prep_extraction_result_id"] = prep_extraction_result_id
    try:
        return _select_bootstrap_extraction_result(
            db,
            **select_kwargs,
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_404_NOT_FOUND or prep_extraction_result_id is not None:
            raise

    flow_run_id = _normalized_optional_str(request.flow_run_id)
    if flow_run_id is not None:
        adapter_key = _normalized_optional_str(request.adapter_key)
        flow_results = _list_flow_bootstrap_extraction_results(
            db,
            document_id=document_id,
            request=request,
            current_user_id=current_user_id,
        )

        if not flow_results:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=(
                    "No persisted flow extraction results were found for "
                    f"document {document_id} and flow run {flow_run_id}"
                ),
            )
        if adapter_key is None and len(_handoff_adapter_keys(flow_results)) > 1:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Multiple flow extraction adapters are available for this document. "
                    "Choose an adapter-specific entry point."
                ),
            )

        await run_curation_prep(
            flow_results,
            scope_confirmation=build_flow_scope_confirmation(
                flow_results,
                flow_name="Review & Curate",
            ),
            persistence_context=CurationPrepPersistenceContext(
                document_id=document_id,
                source_kind=CurationExtractionSourceKind.FLOW,
                origin_session_id=_normalized_optional_str(request.origin_session_id),
                trace_id=flow_results[0].trace_id,
                flow_run_id=flow_run_id,
                user_id=current_user_id,
                conversation_summary=flow_results[0].conversation_summary,
                workflow="curation_bootstrap_flow",
            ),
            db=db,
        )
        return _select_bootstrap_extraction_result(
            db,
            document_id=document_id,
            request=request,
            current_user_id=current_user_id,
        )

    origin_session_id = _normalized_optional_str(request.origin_session_id)
    if origin_session_id is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "No persisted curation prep extraction results were found for "
                f"document {document_id}"
            ),
        )

    adapter_key = _normalized_optional_str(request.adapter_key)
    try:
        context, _ = validate_chat_curation_prep_request(
            session_id=origin_session_id,
            user_id=current_user_id,
            db=db,
            requested_adapter_keys=[adapter_key] if adapter_key is not None else [],
        )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Bootstrap origin session could not be validated",
            log_message="Bootstrap origin session validation failed",
            exc=exc,
            level=logging.WARNING,
        )

    if not _chat_prep_matches_bootstrap_request(
        document_id=document_id,
        request=request,
        context=context,
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=(
                "No persisted curation prep extraction results were found for "
                f"document {document_id}"
            ),
        )

    try:
        await run_chat_curation_prep(
            CurationPrepChatRunRequest(
                session_id=origin_session_id,
                adapter_keys=[adapter_key] if adapter_key is not None else [],
            ),
            user_id=current_user_id,
            db=db,
        )
    except ValueError as exc:
        raise_sanitized_http_exception(
            logger,
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Bootstrap curation prep could not be prepared",
            log_message="Bootstrap curation prep failed",
            exc=exc,
            level=logging.WARNING,
        )

    return _select_bootstrap_extraction_result(
        db,
        document_id=document_id,
        request=request,
        current_user_id=current_user_id,
    )


def _replayable_prep_output(extraction_result: ExtractionResultModel) -> CurationPrepAgentOutput:
    payload = extraction_result.payload_json
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored curation prep extraction payload is not replayable",
        )

    metadata = dict(extraction_result.extraction_metadata or {})
    run_metadata = metadata.get("final_run_metadata", payload.get("run_metadata"))
    replay_payload = dict(payload)
    if run_metadata is not None:
        replay_payload["run_metadata"] = run_metadata
    try:
        return CurationPrepAgentOutput.model_validate(replay_payload)
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Stored curation prep extraction payload is not replayable",
        ) from exc


def _resolved_adapter_key(extraction_result: ExtractionResultModel) -> str:
    adapter_key = _normalized_optional_str(extraction_result.adapter_key)
    if adapter_key is not None:
        return adapter_key

    raise HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        detail="Bootstrap requires a persisted prep result with adapter ownership",
    )


def _actor_payload(actor_claims: dict[str, str | None]) -> dict[str, str]:
    actor_id = str(actor_claims.get("sub") or actor_claims.get("uid") or "").strip()
    payload: dict[str, str] = {}
    if actor_id:
        payload["actor_id"] = actor_id

    display_name = str(
        actor_claims.get("name")
        or actor_claims.get("preferred_username")
        or actor_claims.get("email")
        or ""
    ).strip()
    if display_name:
        payload["display_name"] = display_name

    email = str(actor_claims.get("email") or "").strip()
    if email:
        payload["email"] = email

    return payload


def _parse_uuid(value: str, *, field_name: str) -> UUID:
    try:
        return UUID(str(value))
    except (TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid {field_name}: {value}",
        ) from exc


def _normalized_optional_str(value: str | None) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


__all__ = [
    "bootstrap_document_session",
    "create_manual_session",
    "prepare_chat_curation_sessions",
]
