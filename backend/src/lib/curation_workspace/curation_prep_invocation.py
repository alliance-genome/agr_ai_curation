"""Chat-session orchestration helpers for curation prep preview and execution."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from sqlalchemy.orm import Session

from src.lib.chat_transcript import count_session_text_messages
from src.lib.curation_workspace.curation_prep_constants import (
    CURATION_PREP_AGENT_ID,
)
from src.lib.curation_workspace.curation_prep_service import (
    CurationPrepPersistenceContext,
    run_curation_prep,
    summarize_curation_prep_scope,
)
from src.lib.curation_workspace.extraction_results import (
    list_extraction_results,
)
from src.schemas.curation_prep import (
    CurationPrepChatPreviewResponse,
    CurationPrepChatRunRequest,
    CurationPrepChatRunResponse,
    CurationPrepScopeConfirmation,
)
from src.schemas.curation_workspace import (
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)


@dataclass(frozen=True)
class _ChatPrepContext:
    extraction_results: list[CurationExtractionResultRecord]
    discussed_adapter_keys: list[str]
    adapter_keys: list[str]
    candidate_count: int
    unscoped_candidate_count: int
    preparable_candidate_count: int
    retired_record_count: int = 0
    pending_records: list[dict[str, Any]] = field(default_factory=list)
    retired_records: list[dict[str, Any]] = field(default_factory=list)
    review_pending: bool = False
    envelope_blockers: list[str] = field(default_factory=list)


def build_chat_curation_prep_preview(
    *,
    session_id: str,
    user_id: str,
    db: Session,
) -> CurationPrepChatPreviewResponse:
    """Build a curator-facing prep summary for the current chat session."""
    from uuid import UUID

    from src.lib.document_files.pending_supplements import (
        collect_extraction_pending_supplements,
        collect_read_supplement_pending_keys,
        filter_pending_supplements_read_in_files,
        pending_supplements_for_document,
    )

    context = _load_chat_prep_context(session_id=session_id, user_id=user_id, db=db)
    blocking_reasons = _build_run_blocking_reasons(context)
    pending_supplements = []
    doc_uuid = None
    if context.extraction_results:
        try:
            doc_uuid = UUID(str(context.extraction_results[0].document_id))
        except ValueError:
            doc_uuid = None
        if doc_uuid is not None:
            pending_supplements = pending_supplements_for_document(db, doc_uuid)
    extraction_pending_supplements = collect_extraction_pending_supplements(
        record.metadata for record in context.extraction_results
    )
    persisted_read_keys = collect_read_supplement_pending_keys(
        record.metadata for record in context.extraction_results
    )
    all_read_files = [
        entry
        for record in context.extraction_results
        for entry in (record.files_read or ())
    ]
    extraction_pending_supplements = filter_pending_supplements_read_in_files(
        db,
        doc_uuid,
        extraction_pending_supplements,
        all_read_files,
        extra_read_keys=persisted_read_keys,
    )

    return CurationPrepChatPreviewResponse(
        ready=not blocking_reasons,
        summary_text=_build_summary_text(context, blocking_reasons),
        candidate_count=context.candidate_count,
        unscoped_candidate_count=context.unscoped_candidate_count,
        preparable_candidate_count=context.preparable_candidate_count,
        extraction_result_count=len(context.extraction_results),
        conversation_message_count=_count_conversation_messages(
            session_id=session_id,
            user_id=user_id,
        ),
        adapter_keys=context.adapter_keys,
        discussed_adapter_keys=context.discussed_adapter_keys,
        blocking_reasons=blocking_reasons,
        pending_records=context.pending_records,
        retired_records=context.retired_records,
        document_id=str(doc_uuid) if doc_uuid is not None else None,
        pending_supplements=pending_supplements,
        extraction_pending_supplements=extraction_pending_supplements,
    )


async def run_chat_curation_prep(
    request: CurationPrepChatRunRequest,
    *,
    user_id: str,
    db: Session,
) -> CurationPrepChatRunResponse:
    """Run curation prep for a chat session after explicit confirmation."""

    context, adapter_keys = validate_chat_curation_prep_request(
        session_id=request.session_id,
        user_id=user_id,
        db=db,
        requested_adapter_keys=request.adapter_keys,
    )
    total_candidate_count = 0
    warnings: list[str] = []
    processing_notes: list[str] = []

    for adapter_key in adapter_keys:
        scope_confirmation = CurationPrepScopeConfirmation(
            confirmed=True,
            adapter_keys=[adapter_key],
            notes=[
                f"Confirmed from chat session {request.session_id}.",
                f"Prep requested by user {user_id}.",
            ],
        )

        prep_output = await run_curation_prep(
            context.extraction_results,
            scope_confirmation=scope_confirmation,
            db=db,
            persistence_context=CurationPrepPersistenceContext(
                origin_session_id=request.session_id,
                user_id=user_id,
                source_kind=CurationExtractionSourceKind.CHAT,
                workflow="curation_prep_chat",
            ),
        )
        total_candidate_count += prep_output.review_row_count
        warnings.extend(
            _format_adapter_messages(
                messages=prep_output.run_metadata.warnings,
                adapter_key=adapter_key,
                multi_adapter=len(adapter_keys) > 1,
            )
        )
        processing_notes.extend(
            _format_adapter_messages(
                messages=prep_output.run_metadata.processing_notes,
                adapter_key=adapter_key,
                multi_adapter=len(adapter_keys) > 1,
            )
        )

    return CurationPrepChatRunResponse(
        summary_text=_build_prep_completion_summary(
            candidate_count=total_candidate_count,
            adapter_keys=adapter_keys,
        ),
        document_id=context.extraction_results[0].document_id,
        candidate_count=total_candidate_count,
        warnings=_unique_non_empty(warnings),
        processing_notes=_unique_non_empty(processing_notes),
        adapter_keys=adapter_keys,
    )


def validate_chat_curation_prep_request(
    *,
    session_id: str,
    user_id: str,
    db: Session,
    requested_adapter_keys: Sequence[str] = (),
) -> tuple[_ChatPrepContext, list[str]]:
    """Validate prep prerequisites and resolve the adapter scope for a chat session."""

    context = _load_chat_prep_context(session_id=session_id, user_id=user_id, db=db)
    blocking_reasons = _build_run_blocking_reasons(context)
    if blocking_reasons:
        raise ValueError(blocking_reasons[0])

    adapter_keys = _resolve_scope_values(
        requested_values=requested_adapter_keys,
        available_values=context.adapter_keys,
        scope_name="adapter",
        discussed_values=context.discussed_adapter_keys,
    )
    return context, adapter_keys


_CHAT_PREP_SOURCE_KINDS = (
    CurationExtractionSourceKind.CHAT,
    CurationExtractionSourceKind.FLOW,
)


def _load_chat_prep_context(
    *,
    session_id: str,
    user_id: str,
    db: Session,
) -> _ChatPrepContext:
    extraction_results = list_extraction_results(
        db=db,
        origin_session_id=session_id,
        user_id=user_id,
        source_kinds=_CHAT_PREP_SOURCE_KINDS,
        exclude_agent_keys=[CURATION_PREP_AGENT_ID],
    )
    document_ids = _unique_non_empty(record.document_id for record in extraction_results)
    if len(document_ids) > 1:
        raise ValueError(
            "This chat session contains extraction results for multiple documents. "
            "Reset the chat before preparing for curation."
        )

    discussed_adapter_keys = _unique_non_empty(
        record.adapter_key
        for record in extraction_results
        if record.adapter_key
    )
    unscoped_candidate_count = sum(
        max(int(record.candidate_count), 0)
        for record in extraction_results
        if not record.adapter_key
    )
    from src.lib.curation_workspace.record_retirement_service import (
        pre_prep_records_for_extraction_results,
    )

    pre_prep = pre_prep_records_for_extraction_results(
        db,
        extraction_results,
        owner_id=user_id,
    )
    prep_scope_summary = summarize_curation_prep_scope(
        extraction_results,
        adapter_keys=discussed_adapter_keys,
    )

    return _ChatPrepContext(
        extraction_results=extraction_results,
        discussed_adapter_keys=discussed_adapter_keys,
        adapter_keys=prep_scope_summary.adapter_keys,
        candidate_count=sum(max(int(record.candidate_count), 0) for record in extraction_results),
        unscoped_candidate_count=unscoped_candidate_count,
        preparable_candidate_count=prep_scope_summary.candidate_count,
        retired_record_count=max(prep_scope_summary.retired_record_count, len(pre_prep.retired_records)),
        pending_records=pre_prep.pending_records,
        retired_records=pre_prep.retired_records,
        review_pending=pre_prep.review_pending,
        envelope_blockers=pre_prep.envelope_blockers,
    )


def _build_run_blocking_reasons(context: _ChatPrepContext) -> list[str]:
    if not context.extraction_results:
        return [
            "No candidate annotations are available from this chat yet. Ask the assistant to extract findings before preparing for curation review."
        ]
    if context.envelope_blockers:
        return list(context.envelope_blockers)
    if context.pending_records:
        count = len(context.pending_records)
        return [
            f"{count} extracted record{'s are' if count != 1 else ' is'} still pending review. "
            "Remove any record that does not belong to prepare the remaining records."
        ]
    if context.review_pending:
        return [
            "Validation review is still pending for one or more extracted records."
        ]
    if context.candidate_count <= 0 and context.retired_record_count == 0:
        return [
            "This chat has extraction context, but it did not retain any candidate annotations to prepare yet."
        ]
    if not context.discussed_adapter_keys:
        return [
            "The current chat extraction results do not include adapter scope, so prep cannot determine what to prepare."
        ]
    if context.preparable_candidate_count <= 0 and context.retired_record_count == 0:
        return [
            "No evidence-verified candidates were available to prepare for curation review."
        ]
    return []


def _build_summary_text(context: _ChatPrepContext, blocking_reasons: Sequence[str]) -> str:
    if blocking_reasons:
        return blocking_reasons[0]

    if context.preparable_candidate_count == 0 and context.retired_record_count > 0:
        return (f"All {context.retired_record_count} records were retired after review. "
                "Open the curation workspace to inspect their history or restore a record for review.")

    scope_labels = []
    if context.discussed_adapter_keys:
        scope_labels.append(_format_scope_fragment("adapter", context.discussed_adapter_keys))

    discussed_scope_suffix = ""
    if scope_labels:
        preposition = " across " if len(context.discussed_adapter_keys) > 1 else " in "
        discussed_scope_suffix = f"{preposition}{_humanize_list(scope_labels)}"
    if context.unscoped_candidate_count > 0:
        discussed_scope_suffix = ""

    if (
        context.preparable_candidate_count != context.candidate_count
        or context.adapter_keys != context.discussed_adapter_keys
        or context.unscoped_candidate_count > 0
    ):
        prep_scope_suffix = ""
        if context.adapter_keys:
            prep_scope_fragment = _format_scope_fragment("adapter", context.adapter_keys)
            prep_preposition = " across " if len(context.adapter_keys) > 1 else " in "
            prep_scope_suffix = f"{prep_preposition}{prep_scope_fragment}"

        summary_text = (
            f"You discussed {context.candidate_count} candidate "
            f"annotation{'s' if context.candidate_count != 1 else ''}{discussed_scope_suffix}. "
            f"{context.preparable_candidate_count} evidence-verified candidate "
            f"annotation{'s' if context.preparable_candidate_count != 1 else ''}"
            f"{prep_scope_suffix} {'are' if context.preparable_candidate_count != 1 else 'is'} "
            "ready to prepare for curation review."
        )
        if context.unscoped_candidate_count > 0:
            summary_text += (
                f" {context.unscoped_candidate_count} additional candidate "
                f"annotation{'s' if context.unscoped_candidate_count != 1 else ''} did not "
                "retain adapter scope and cannot be prepared from this chat."
            )
        return summary_text

    return (
        f"You discussed {context.candidate_count} candidate "
        f"annotation{'s' if context.candidate_count != 1 else ''}{discussed_scope_suffix}. "
        "Prepare all for curation review?"
    )


def _resolve_scope_values(
    *,
    requested_values: Sequence[str],
    available_values: Sequence[str],
    scope_name: str,
    discussed_values: Sequence[str] = (),
) -> list[str]:
    normalized_requested = _unique_non_empty(requested_values)
    normalized_available = _unique_non_empty(available_values)
    normalized_discussed = _unique_non_empty(discussed_values)

    if not normalized_requested:
        return normalized_available

    invalid_values = [value for value in normalized_requested if value not in normalized_available]
    if invalid_values:
        discussed_without_prep = [
            value for value in invalid_values if value in normalized_discussed
        ]
        if discussed_without_prep:
            raise ValueError(
                "No evidence-verified candidates were available for adapter scope value(s): "
                f"{', '.join(discussed_without_prep)}."
            )
        raise ValueError(
            f"Unknown {scope_name} scope value(s): {', '.join(invalid_values)}."
        )

    return normalized_requested


def _build_prep_completion_summary(
    *,
    candidate_count: int,
    adapter_keys: Sequence[str],
) -> str:
    if len(adapter_keys) <= 1:
        adapter_scope = _format_scope_fragment("adapter", adapter_keys)
        adapter_suffix = f" in {adapter_scope}" if adapter_scope else ""
        return (
            f"Prepared {candidate_count} candidate "
            f"annotation{'s' if candidate_count != 1 else ''} for curation review{adapter_suffix}."
        )

    adapter_scope = _format_scope_fragment("adapter", adapter_keys)
    return (
        f"Prepared {candidate_count} candidate "
        f"annotation{'s' if candidate_count != 1 else ''} for curation review across "
        f"{adapter_scope}."
    )


def _format_adapter_messages(
    *,
    messages: Sequence[str],
    adapter_key: str,
    multi_adapter: bool,
) -> list[str]:
    normalized_messages = _unique_non_empty(messages)
    if not multi_adapter:
        return normalized_messages

    adapter_label = _display_scope_value(adapter_key).title()
    return [f"{adapter_label}: {message}" for message in normalized_messages]


def _format_scope_fragment(label: str, values: Sequence[str]) -> str:
    display_values = _display_scope_values(values)
    if not display_values:
        return ""
    if _display_values_already_include_label(display_values, label):
        return _humanize_list(display_values)

    plural_suffix = "s" if len(display_values) != 1 else ""
    return f"{_humanize_list(display_values)} {label}{plural_suffix}"


def _humanize_list(values: Sequence[str]) -> str:
    normalized_values = [str(value).strip() for value in values if str(value).strip()]
    if not normalized_values:
        return ""
    if len(normalized_values) == 1:
        return normalized_values[0]
    if len(normalized_values) == 2:
        return f"{normalized_values[0]} and {normalized_values[1]}"
    return f"{', '.join(normalized_values[:-1])}, and {normalized_values[-1]}"


def _display_scope_values(values: Sequence[str]) -> list[str]:
    return [
        _display_scope_value(value)
        for value in values
        if str(value or "").strip()
    ]


def _display_scope_value(value: str) -> str:
    normalized = str(value or "").strip()
    if not normalized:
        return ""
    return normalized.replace("_", " ").replace("-", " ")


def _display_values_already_include_label(values: Sequence[str], label: str) -> bool:
    normalized_label = str(label or "").strip().lower()
    if not normalized_label:
        return False

    return all(
        value.strip().lower() == normalized_label
        or value.strip().lower().endswith(f" {normalized_label}")
        for value in values
    )


def _count_conversation_messages(*, session_id: str, user_id: str) -> int:
    return count_session_text_messages(
        session_id=session_id,
        user_id=user_id,
    )


def _unique_non_empty(values: Iterable[str | None]) -> list[str]:
    unique_values: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        unique_values.append(normalized)

    return unique_values
