"""Service layer for deterministic curation prep mapping and persistence."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.schemas.execution_provenance import ExtractionExecutionContext

from src.lib.agent_studio.profile_conformance import EnvelopeIntegrityError
from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
from src.lib.curation_workspace.domain_envelope_normalization import (
    domain_envelope_from_extraction_result,
    normalized_optional_string,
    resolve_extraction_adapter_key,
)
from src.lib.curation_workspace.extraction_results import persist_extraction_result
from src.lib.curation_workspace.models import DomainEnvelopeModel
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    DomainEnvelopePersistenceError,
    StaleDomainEnvelopeRevisionError,
    domain_envelope_payload_hash,
    write_domain_envelope_checkpoint,
)
from src.lib.domain_packs.materialization import DomainEnvelopeMaterializationError
from src.lib.observability.sentry import (
    gen_ai_invoke_agent_span,
    set_redacted_ai_span_data,
    set_sentry_span_status,
)
from src.models.sql.database import SessionLocal
from src.schemas.curation_prep import (
    CurationPrepAgentOutput,
    CurationPrepEnvelopeRef,
    CurationPrepRunMetadata,
    CurationPrepScopeConfirmation,
    CurationPrepTokenUsage,
)
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
)
from src.schemas.domain_envelope import (
    DomainEnvelope,
)


_DETERMINISTIC_PREP_MODEL_NAME = "deterministic_programmatic_mapper_v1"


# Keep each source's reference or skip warning with its extraction, even when
# multiple handoff groups share an adapter.
CommittedPrepSources = dict[str, CurationPrepEnvelopeRef | str]


@dataclass(frozen=True)
class CurationPrepPersistenceContext:
    """Optional persistence metadata overrides for prep execution."""

    document_id: str | None = None
    source_kind: CurationExtractionSourceKind | None = None
    origin_session_id: str | None = None
    trace_id: str | None = None
    flow_run_id: str | None = None
    user_id: str | None = None
    conversation_summary: str | None = None
    workflow: str | None = None
    committed_sources: CommittedPrepSources | None = None
    on_persisted: Callable[[str], None] | None = field(default=None, repr=False, compare=False)


@dataclass(frozen=True)
class _EnvelopeMaterializationResult:
    envelope_refs: list[CurationPrepEnvelopeRef]
    processing_notes: list[str]
    warnings: list[str]
    selected_extraction_results: list[CurationExtractionResultRecord]


@dataclass(frozen=True)
class CurationPrepScopeSummary:
    """Evidence-backed prep availability for a requested extraction scope."""

    candidate_count: int = 0
    retired_record_count: int = 0
    adapter_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def run_curation_prep(
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    scope_confirmation: CurationPrepScopeConfirmation,
    db: Session | None = None,
    persistence_context: CurationPrepPersistenceContext | None = None,
) -> CurationPrepAgentOutput:
    """Prepare durable sources, then save the prep record in the caller transaction.

    Source envelopes commit independently before later validator dispatch. A
    supplied session owns the prep record and is never committed or rolled back
    here. Without one, this function also owns the prep-record transaction.
    """

    persistence_context = persistence_context or CurationPrepPersistenceContext()
    owns_session = db is None
    session = db or SessionLocal()
    initial_document_id = (
        persistence_context.document_id
        or next(
            (
                record.document_id
                for record in extraction_results
                if normalized_optional_string(record.document_id) is not None
            ),
            None,
        )
    )
    source_kind = (
        persistence_context.source_kind.value
        if persistence_context.source_kind is not None
        else None
    )

    with gen_ai_invoke_agent_span(
        agent_name="Curation Prep",
        model=_DETERMINISTIC_PREP_MODEL_NAME,
        conversation_id=(
            persistence_context.origin_session_id
            or persistence_context.flow_run_id
            or persistence_context.trace_id
            or initial_document_id
        ),
        provider_name="ai_curation",
        response_streaming=False,
        workflow=persistence_context.workflow or "curation_prep",
        agent_key=CURATION_PREP_AGENT_ID,
        agent_source="deterministic",
        trace_id=persistence_context.trace_id,
        flow_run_id=persistence_context.flow_run_id,
        document_id=initial_document_id,
        document_present=initial_document_id is not None,
        candidate_count=sum(
            max(int(record.candidate_count), 0) for record in extraction_results
        ),
        span_data={
            "ai_curation.curation_prep.extraction_result_count": len(extraction_results),
            "ai_curation.curation_prep.source_kind": source_kind,
        },
    ) as sentry_span:
        try:
            prep_output = await _run_curation_prep_impl(
                extraction_results,
                scope_confirmation=scope_confirmation,
                db=session,
                persistence_context=persistence_context,
            )
            if owns_session:
                session.commit()
        except Exception as exc:
            if owns_session and session.in_transaction():
                session.rollback()
            if sentry_span is not None:
                set_sentry_span_status(
                    sentry_span,
                    "invalid_argument" if isinstance(exc, ValueError) else "internal_error",
                )
                set_redacted_ai_span_data(
                    sentry_span,
                    "ai_curation.curation_prep.status",
                    "error",
                )
                set_redacted_ai_span_data(
                    sentry_span,
                    "ai_curation.error.detail",
                    {
                        "phase": "curation_prep",
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                    },
                )
            raise
        finally:
            if owns_session:
                session.close()

        if sentry_span is not None:
            set_sentry_span_status(sentry_span, "ok")
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_prep.status",
                "success",
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_prep.envelope_ref_count",
                len(prep_output.envelope_refs),
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_prep.review_row_count",
                prep_output.review_row_count,
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.curation_prep.warning_count",
                len(prep_output.run_metadata.warnings),
            )
            set_redacted_ai_span_data(
                sentry_span,
                "ai_curation.agent.output",
                {
                    "review_row_count": prep_output.review_row_count,
                    "envelope_ref_count": len(prep_output.envelope_refs),
                    "warnings": prep_output.run_metadata.warnings,
                    "processing_notes": prep_output.run_metadata.processing_notes,
                },
            )
        return prep_output


async def _run_curation_prep_impl(
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    scope_confirmation: CurationPrepScopeConfirmation,
    db: Session | None = None,
    persistence_context: CurationPrepPersistenceContext,
) -> CurationPrepAgentOutput:
    scoped_results, scope_notes = _filter_extraction_results_for_scope(
        extraction_results,
        scope_confirmation,
    )
    if not scoped_results:
        raise ValueError("No extraction results matched the confirmed prep scope.")

    primary_extraction_result = _resolve_primary_extraction_result(scoped_results)
    document_id = _resolve_document_id(scoped_results, persistence_context)
    materialization_result = _materialize_extraction_results_to_envelope_refs(
        scoped_results,
        scope_notes=scope_notes,
        persist=True,
        committed_sources=persistence_context.committed_sources,
    )
    if not materialization_result.envelope_refs:
        raise ValueError(
            "No evidence-verified candidates were available to prepare for curation review."
        )

    prep_output = CurationPrepAgentOutput(
        envelope_refs=materialization_result.envelope_refs,
        review_row_count=sum(
            envelope_ref.review_row_count
            for envelope_ref in materialization_result.envelope_refs
        ),
        run_metadata=CurationPrepRunMetadata(
            model_name=_DETERMINISTIC_PREP_MODEL_NAME,
            token_usage=CurationPrepTokenUsage(),
            processing_notes=list(materialization_result.processing_notes),
            warnings=list(materialization_result.warnings),
        ),
    )

    if (
        scope_confirmation.expected_review_row_count is not None
        and prep_output.review_row_count != scope_confirmation.expected_review_row_count
    ):
        raise ValueError("The prepared candidate count changed; preview and confirm the scope again.")

    adapter_key = _resolve_required_adapter_key(
        extraction_results=scoped_results,
        scope_confirmation=scope_confirmation,
    )
    persisted = persist_extraction_result(
        _build_persistence_request(
            prep_output,
            adapter_key=adapter_key,
            extraction_results=scoped_results,
            scope_confirmation=scope_confirmation,
            persistence_context=persistence_context,
            document_id=document_id,
            primary_extraction_result=primary_extraction_result,
            db=db,
        ),
        db=db,
    )
    if persistence_context.on_persisted is not None:
        persistence_context.on_persisted(persisted.extraction_result.extraction_result_id)

    return prep_output


def summarize_curation_prep_scope(
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    adapter_keys: Sequence[str] = (),
) -> CurationPrepScopeSummary:
    """Summarize which adapters currently have evidence-backed prep candidates."""

    requested_adapter_keys = _unique_non_empty(adapter_keys)
    if not requested_adapter_keys:
        requested_adapter_keys = _unique_non_empty(
            record.adapter_key for record in extraction_results
        )

    if not extraction_results or not requested_adapter_keys:
        return CurationPrepScopeSummary()

    total_candidate_count = 0
    total_retired_count = 0
    preparable_adapter_keys: list[str] = []
    warnings: list[str] = []

    for adapter_key in requested_adapter_keys:
        scoped_results, scope_notes = _filter_extraction_results_for_scope(
            extraction_results,
            CurationPrepScopeConfirmation(
                confirmed=True,
                adapter_keys=[adapter_key],
                notes=[],
            ),
        )
        if not scoped_results:
            continue

        materialization_result = _materialize_extraction_results_to_envelope_refs(
            scoped_results,
            scope_notes=scope_notes,
            persist=False,
        )
        candidate_count = sum(
            envelope_ref.review_row_count
            for envelope_ref in materialization_result.envelope_refs
        )
        warnings.extend(materialization_result.warnings)
        if candidate_count > 0 or any(ref.retired_record_count for ref in materialization_result.envelope_refs):
            preparable_adapter_keys.append(adapter_key)
            total_candidate_count += candidate_count
            total_retired_count += sum(ref.retired_record_count for ref in materialization_result.envelope_refs)

    return CurationPrepScopeSummary(
        candidate_count=total_candidate_count,
        retired_record_count=total_retired_count,
        adapter_keys=preparable_adapter_keys,
        warnings=_dedupe_strings(warnings),
    )


def materialize_curation_sources(
    extraction_results: Sequence[CurationExtractionResultRecord],
) -> CommittedPrepSources:
    """Commit sources before the caller starts its publication transaction."""
    return {
        record.extraction_result_id: _materialize_source(record, persist=True)
        for record in extraction_results
    }


def _materialize_source(
    record: CurationExtractionResultRecord, *, persist: bool,
) -> CurationPrepEnvelopeRef | str:
    try:
        ref = ensure_domain_envelope_materialization(record, persist=persist)
    except (ValueError, DomainEnvelopeMaterializationError, EnvelopeIntegrityError) as exc:
        # A single unmappable result must not discard its productive siblings.
        return (
            f"Skipped extraction result {record.extraction_result_id} because it could not be "
            f"materialized as a domain envelope review source: {exc}"
        )
    if ref.review_row_count <= 0 and ref.retired_record_count == 0:
        return (
            f"Skipped extraction result {record.extraction_result_id} because its persisted envelope "
            "did not materialize any review rows."
        )
    return ref


def _materialize_extraction_results_to_envelope_refs(
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    scope_notes: Sequence[str] = (),
    persist: bool,
    committed_sources: CommittedPrepSources | None = None,
) -> _EnvelopeMaterializationResult:
    envelope_refs: list[CurationPrepEnvelopeRef] = []
    warnings: list[str] = list(scope_notes)
    skipped_unmappable = 0

    for extraction_result in extraction_results:
        source = (
            committed_sources[extraction_result.extraction_result_id]
            if committed_sources is not None
            else _materialize_source(extraction_result, persist=persist)
        )
        if isinstance(source, str):
            skipped_unmappable += max(int(extraction_result.candidate_count), 1)
            warnings.append(source)
        else:
            envelope_refs.append(source)

    review_row_count = sum(ref.review_row_count for ref in envelope_refs)
    processing_notes = [
        (
            "Domain-envelope prep selected "
            f"{len(envelope_refs)} persisted envelope revision"
            f"{'s' if len(envelope_refs) != 1 else ''} and materialized "
            f"{review_row_count} review row"
            f"{'s' if review_row_count != 1 else ''} from "
            f"{len(extraction_results)} extraction result"
            f"{'s' if len(extraction_results) != 1 else ''}."
        )
    ]
    if skipped_unmappable:
        warnings.append(
            f"Skipped {skipped_unmappable} extraction candidate"
            f"{'s' if skipped_unmappable != 1 else ''} because persisted domain-envelope "
            "review rows could not be materialized."
        )

    return _EnvelopeMaterializationResult(
        envelope_refs=envelope_refs,
        processing_notes=_dedupe_strings(processing_notes),
        warnings=_dedupe_strings(warnings),
        selected_extraction_results=list(extraction_results),
    )


def ensure_domain_envelope_materialization(
    extraction_result: CurationExtractionResultRecord,
    *,
    persist: bool,
    db: Session | None = None,
) -> CurationPrepEnvelopeRef:
    envelope = domain_envelope_from_extraction_result(extraction_result, stored=True)
    if extraction_result.metadata.get("chat_review") is not None:
        from src.lib.validation_history.store import HistoryScope, SelectionNotReady
        from src.lib.validation_history.projection import latest_publication_reference, read_published_projection
        ref = extraction_result.metadata["chat_review"]
        scope = HistoryScope(extraction_result.user_id, extraction_result.document_id, ref["history_scope_id"])
        selected = latest_publication_reference(scope, ref["artifact_id"])
        if selected is None:
            raise SelectionNotReady("Chat validation review is pending")
        selected_envelope, _ = read_published_projection(scope, selected, finalized=True)
        if not persist:
            envelope = selected_envelope
    materializer = _review_row_materializer_for_extraction_result(
        extraction_result,
        domain_pack_id=envelope.domain_pack_id,
    )

    if not persist:
        review_rows = materializer.materialize(envelope, envelope_revision=1)
        return CurationPrepEnvelopeRef(
            envelope_id=envelope.envelope_id,
            envelope_revision=1,
            source_extraction_result_id=extraction_result.extraction_result_id,
            domain_pack_id=envelope.domain_pack_id,
            review_row_count=len(review_rows),
            retired_record_count=envelope.metadata.get("record_counts", {}).get("retired", 0),
        )

    owns_session = db is None
    session = db or SessionLocal()
    try:
        persisted_envelope, envelope_revision = _load_or_create_source(
            session, extraction_result, envelope, owns_session=owns_session,
        )
        review_rows = materializer.materialize(
            persisted_envelope,
            envelope_revision=envelope_revision,
        )
        result = CurationPrepEnvelopeRef(
            envelope_id=persisted_envelope.envelope_id,
            envelope_revision=envelope_revision,
            source_extraction_result_id=extraction_result.extraction_result_id,
            domain_pack_id=persisted_envelope.domain_pack_id,
            review_row_count=len(review_rows),
            retired_record_count=persisted_envelope.metadata.get("record_counts", {}).get("retired", 0),
        )
        if owns_session:
            session.commit()
        return result
    except Exception:
        if owns_session and session.in_transaction():
            session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def _is_source_insert_conflict(exc: IntegrityError) -> bool:
    constraint = getattr(getattr(exc.orig, "diag", None), "constraint_name", None)
    return constraint in {"domain_envelopes_pkey", "uq_domain_envelopes_source_scope"}


def _load_or_create_source(
    session: Session,
    extraction_result: CurationExtractionResultRecord,
    envelope: DomainEnvelope,
    *,
    owns_session: bool,
) -> tuple[DomainEnvelope, int]:
    """Create revision one or validate the checkpoint that already owns this source."""
    project_key = _checkpoint_project_key(extraction_result, envelope)
    adapter_key = resolve_extraction_adapter_key(extraction_result)
    if adapter_key is None:
        raise DomainEnvelopePersistenceError(
            "Domain-envelope materialization requires an adapter_key"
        )
    source_payload_hash = domain_envelope_payload_hash(envelope)
    envelope_row = session.get(DomainEnvelopeModel, envelope.envelope_id)
    if envelope_row is None:
        try:
            checkpoint = write_domain_envelope_checkpoint(
                session,
                DomainEnvelopeCheckpointRequest(
                    project_key=project_key,
                    envelope=envelope,
                    expected_revision=0,
                    execution_receipt=extraction_result.execution_receipt,
                    document_id=extraction_result.document_id,
                    flow_run_id=extraction_result.flow_run_id,
                    adapter_key=adapter_key,
                    source_extraction_result_id=extraction_result.extraction_result_id,
                    source_payload_hash=source_payload_hash,
                    execution_context=(
                        ExtractionExecutionContext.model_validate(
                            extraction_result.metadata["execution_context"]
                        )
                        if extraction_result.metadata.get("execution_context") is not None
                        else None
                    ),
                ),
            )
        except (StaleDomainEnvelopeRevisionError, IntegrityError) as exc:
            # Another creator can win between the initial read, checkpoint
            # lock and INSERT. Only restart an independently owned transaction.
            if not owns_session:
                raise
            if isinstance(exc, IntegrityError) and not _is_source_insert_conflict(exc):
                raise
            session.rollback()
            envelope_row = session.get(DomainEnvelopeModel, envelope.envelope_id)
            if envelope_row is None:
                raise
        else:
            return envelope, checkpoint.revision

    _validate_existing_materialization_scope(
        envelope_row,
        extraction_result=extraction_result,
        envelope=envelope,
        project_key=project_key,
        adapter_key=adapter_key,
        source_payload_hash=source_payload_hash,
    )
    return DomainEnvelope.model_validate(envelope_row.envelope_json), envelope_row.revision


def _validate_existing_materialization_scope(
    envelope_row: DomainEnvelopeModel,
    *,
    extraction_result: CurationExtractionResultRecord,
    envelope: DomainEnvelope,
    project_key: str,
    adapter_key: str,
    source_payload_hash: str,
) -> None:
    """Reject caller-supplied IDs that collide with another persisted source scope."""

    actual = {
        "project_key": envelope_row.project_key,
        "document_id": str(envelope_row.document_id),
        "flow_run_id": envelope_row.flow_run_id,
        "adapter_key": envelope_row.adapter_key,
        "domain_pack_id": envelope_row.domain_pack_key,
        "domain_pack_version": envelope_row.domain_pack_version,
        "source_extraction_result_id": (
            None
            if envelope_row.source_extraction_result_id is None
            else str(envelope_row.source_extraction_result_id)
        ),
        "source_payload_hash": envelope_row.source_payload_hash,
    }
    expected = {
        "project_key": project_key,
        "document_id": extraction_result.document_id,
        "flow_run_id": extraction_result.flow_run_id,
        "adapter_key": adapter_key,
        "domain_pack_id": envelope.domain_pack_id,
        "domain_pack_version": envelope.domain_pack_version,
        "source_extraction_result_id": (
            None
            if extraction_result.extraction_result_id is None
            else str(extraction_result.extraction_result_id)
        ),
        "source_payload_hash": source_payload_hash,
    }
    mismatches = [
        field_name
        for field_name, expected_value in expected.items()
        if actual[field_name] != expected_value
    ]
    if mismatches:
        raise DomainEnvelopePersistenceError(
            f"Domain envelope {envelope.envelope_id} collides with a different persisted "
            f"scope ({', '.join(mismatches)})"
        )


def _review_row_materializer_for_extraction_result(
    extraction_result: CurationExtractionResultRecord,
    *,
    domain_pack_id: str,
) -> Any:
    registry = load_curation_adapter_registry()
    adapter_key = resolve_extraction_adapter_key(extraction_result)
    materializer = (
        registry.get_review_row_materializer(adapter_key)
        if adapter_key is not None
        else None
    )
    if materializer is None:
        materializer = registry.get_review_row_materializer_for_domain_pack(domain_pack_id)
    if materializer is None:
        raise DomainEnvelopeMaterializationError(
            f"No review-row materializer is registered for domain_pack_id={domain_pack_id!r}"
        )
    return materializer


def _checkpoint_project_key(
    extraction_result: CurationExtractionResultRecord,
    envelope: DomainEnvelope,
) -> str:
    metadata = dict(extraction_result.metadata or {})
    project_key = normalized_optional_string(metadata.get("project_key"))
    if project_key is not None:
        return project_key
    domain_prefix = envelope.domain_pack_id.split(".", 1)[0]
    if domain_prefix:
        return domain_prefix
    adapter_key = resolve_extraction_adapter_key(extraction_result)
    if adapter_key is not None:
        return adapter_key
    raise ValueError("Unable to resolve project_key for domain envelope checkpoint")


def _resolve_primary_extraction_result(
    extraction_results: Sequence[CurationExtractionResultRecord],
) -> CurationExtractionResultRecord:
    if not extraction_results:
        raise ValueError("Curation prep requires at least one extraction result.")
    return extraction_results[0]


def _resolve_document_id(
    extraction_results: Sequence[CurationExtractionResultRecord],
    persistence_context: CurationPrepPersistenceContext,
) -> str:
    document_ids = _unique_non_empty(result.document_id for result in extraction_results)
    if len(document_ids) != 1:
        raise ValueError(
            "Curation prep persistence requires extraction_results for exactly one document."
        )

    resolved_document_id = document_ids[0]
    if (
        persistence_context.document_id is not None
        and persistence_context.document_id != resolved_document_id
    ):
        raise ValueError(
            "Curation prep persistence_context.document_id must match the single "
            "document_id present in extraction_results."
        )

    return resolved_document_id


def _resolve_adapter_key(
    *,
    extraction_results: Sequence[CurationExtractionResultRecord],
    scope_confirmation: CurationPrepScopeConfirmation,
) -> str | None:
    return _resolve_single_value(
        [
            *scope_confirmation.adapter_keys,
            *(record.adapter_key for record in extraction_results if record.adapter_key),
        ]
    )


def _resolve_required_adapter_key(
    *,
    extraction_results: Sequence[CurationExtractionResultRecord],
    scope_confirmation: CurationPrepScopeConfirmation,
) -> str:
    adapter_key = _resolve_adapter_key(
        extraction_results=extraction_results,
        scope_confirmation=scope_confirmation,
    )
    if adapter_key is None:
        raise ValueError("Curation prep requires extraction results for exactly one adapter key.")
    return adapter_key


def _build_persistence_request(
    prep_output: CurationPrepAgentOutput,
    *,
    adapter_key: str,
    extraction_results: Sequence[CurationExtractionResultRecord],
    scope_confirmation: CurationPrepScopeConfirmation,
    persistence_context: CurationPrepPersistenceContext,
    document_id: str,
    primary_extraction_result: CurationExtractionResultRecord,
    db: Session | None = None,
) -> CurationExtractionPersistenceRequest:
    from src.lib.document_files.pending_supplements import (
        PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
        READ_SUPPLEMENT_PENDING_KEYS_KEY,
        collect_extraction_pending_supplements,
        collect_read_supplement_pending_keys,
        filter_pending_supplements_read_in_files,
        read_supplement_pending_keys_for_files,
        serialize_pending_supplements,
    )

    prep_metadata: dict[str, Any] = {
        "final_run_metadata": prep_output.run_metadata.model_dump(mode="json"),
        "scope_confirmed": scope_confirmation.confirmed,
        "scope_adapter_keys": list(scope_confirmation.adapter_keys),
        "source_extraction_result_ids": [
            record.extraction_result_id for record in extraction_results
        ],
        "envelope_refs": [
            envelope_ref.model_dump(mode="json")
            for envelope_ref in prep_output.envelope_refs
        ],
    }
    extraction_pending = collect_extraction_pending_supplements(
        record.metadata for record in extraction_results
    )
    persisted_read_keys = collect_read_supplement_pending_keys(
        record.metadata for record in extraction_results
    )
    all_read_files = [
        entry
        for record in extraction_results
        for entry in (record.files_read or ())
    ]
    combined_read_keys = sorted(
        persisted_read_keys
        | set(read_supplement_pending_keys_for_files(db, document_id, all_read_files))
    )
    if combined_read_keys:
        prep_metadata[READ_SUPPLEMENT_PENDING_KEYS_KEY] = combined_read_keys
    extraction_pending = filter_pending_supplements_read_in_files(
        db,
        document_id,
        extraction_pending,
        all_read_files,
        extra_read_keys=persisted_read_keys,
    )
    if extraction_pending:
        prep_metadata[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY] = serialize_pending_supplements(
            extraction_pending
        )
    return CurationExtractionPersistenceRequest(
        document_id=document_id,
        agent_key=CURATION_PREP_AGENT_ID,
        source_kind=persistence_context.source_kind or primary_extraction_result.source_kind,
        adapter_key=adapter_key,
        origin_session_id=(
            persistence_context.origin_session_id
            or primary_extraction_result.origin_session_id
        ),
        trace_id=persistence_context.trace_id or primary_extraction_result.trace_id,
        flow_run_id=persistence_context.flow_run_id or primary_extraction_result.flow_run_id,
        user_id=persistence_context.user_id or primary_extraction_result.user_id,
        candidate_count=prep_output.review_row_count,
        conversation_summary=_resolve_conversation_summary(
            extraction_results,
            persistence_context,
        ),
        payload_json=prep_output.model_dump(mode="json"),
        # The prepared rows come from these results, so their files are the ones read.
        input_files_read=[record.files_read for record in extraction_results],
        metadata=prep_metadata,
    )


def _resolve_conversation_summary(
    extraction_results: Sequence[CurationExtractionResultRecord],
    persistence_context: CurationPrepPersistenceContext,
) -> str | None:
    if persistence_context.conversation_summary is not None:
        summary = persistence_context.conversation_summary.strip()
        return summary or None

    summaries = _unique_non_empty(
        record.conversation_summary for record in extraction_results
    )
    if summaries:
        return " ".join(summaries)

    return None


def _record_matches_scope(
    record: CurationExtractionResultRecord,
    scope_confirmation: CurationPrepScopeConfirmation,
) -> bool:
    adapter_key = normalized_optional_string(record.adapter_key)

    if scope_confirmation.adapter_keys:
        if adapter_key is None or adapter_key not in scope_confirmation.adapter_keys:
            return False

    return True


def _filter_extraction_results_for_scope(
    extraction_results: Sequence[CurationExtractionResultRecord],
    scope_confirmation: CurationPrepScopeConfirmation,
) -> tuple[list[CurationExtractionResultRecord], list[str]]:
    scoped_results = [
        record
        for record in extraction_results
        if _record_matches_scope(record, scope_confirmation)
    ]
    if scoped_results:
        return scoped_results, []

    return [], []


def _resolve_single_value(values: Iterable[str | None]) -> str | None:
    distinct_values = _unique_non_empty(values)
    if len(distinct_values) == 1:
        return distinct_values[0]
    return None


def build_flow_scope_confirmation(
    extraction_results: Sequence[CurationExtractionResultRecord],
    *,
    flow_name: str,
) -> CurationPrepScopeConfirmation:
    """Build deterministic prep scope from upstream flow extraction results."""

    adapter_keys = _unique_non_empty(record.adapter_key for record in extraction_results)

    return CurationPrepScopeConfirmation(
        confirmed=True,
        adapter_keys=adapter_keys,
        notes=[f"Confirmed from flow '{flow_name}' execution context."],
    )


def _unique_non_empty(values: Iterable[str | None]) -> list[str]:
    unique_values: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = normalized_optional_string(value)
        if normalized is None or normalized in seen:
            continue
        unique_values.append(normalized)
        seen.add(normalized)

    return unique_values


def _dedupe_strings(values: Iterable[str]) -> list[str]:
    deduped: list[str] = []
    seen: set[str] = set()

    for value in values:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        deduped.append(normalized)
        seen.add(normalized)

    return deduped


__all__ = [
    "build_flow_scope_confirmation",
    "CommittedPrepSources",
    "materialize_curation_sources",
    "CurationPrepPersistenceContext",
    "CurationPrepScopeSummary",
    "ensure_domain_envelope_materialization",
    "run_curation_prep",
    "summarize_curation_prep_scope",
]
