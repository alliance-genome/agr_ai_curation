"""Persistence helpers for structured extraction envelopes."""

from __future__ import annotations

import copy
import json
import hashlib
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping, Optional, Sequence
from uuid import UUID
from weakref import WeakKeyDictionary, WeakSet

from sqlalchemy import event, select
from sqlalchemy.engine import Connection
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from pydantic import ValidationError

from src.lib.openai_agents.evidence_summary import (
    extract_evidence_records_from_structured_result,
)
from src.lib.persistence_sanitization import (
    sanitize_persisted_json_value,
    sanitize_persisted_text,
)
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord as CurationExtractionResultRecordModel,
)
from src.lib.document_files.files_read import (
    files_read_for_result,
    read_pending_keys_for_result,
    union_files_read,
)
from src.lib.document_files.pending_supplements import (
    PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY,
    READ_SUPPLEMENT_PENDING_KEYS_KEY,
    pending_supplements_for_document,
    read_supplement_pending_keys_for_files,
    serialize_pending_supplements,
)
from src.lib.document_files.readable import current_pending_supplements_snapshot
from src.lib.openai_agents.extraction_trace_events import write_extraction_trace_event
from src.models.sql.database import SessionLocal
from src.schemas.curation_workspace import (
    CurationExtractionPersistenceRequest,
    CurationExtractionPersistenceResponse,
    CurationExtractionResultRecord,
)
from src.schemas.domain_envelope import DomainEnvelope
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.lib.curation_workspace.execution_contracts import require_extraction_conformance

logger = logging.getLogger(__name__)

_EXTRACTION_TOOL_NAME_PATTERN = re.compile(
    r"^ask_(?P<tool_segment>.+?)(?:_step\d+)?_specialist$"
)
_ENVELOPE_EXTRACTION_KEYS = frozenset(
    {"curatable_objects", "items", "raw_mentions", "exclusions", "ambiguities"}
)
_DOMAIN_ENVELOPE_KEYS = frozenset(
    {"envelope_id", "domain_pack_id", "extracted_objects"}
)


@dataclass(frozen=True)
class ExtractionEnvelopeCandidate:
    """Parsed extraction envelope that is ready for persistence."""

    agent_key: str
    payload_json: dict[str, Any] | list[Any]
    candidate_count: int = 0
    adapter_key: Optional[str] = None
    conversation_summary: Optional[str] = None
    metadata: dict[str, Any] = field(default_factory=dict)
    execution_receipt: AgentExecutionReceipt | None = None
    # The producing agent invocations (agent plus fan-out writers), when known; their
    # reads become the result's files read. files_read_unrecorded: they cannot be
    # known with certainty, so nothing is recorded (NULL).
    history_invocation_ids: Optional[list[str]] = None
    files_read_unrecorded: bool = False


@dataclass(frozen=True)
class InlineExtractionPersistenceResult:
    """Stable identifiers returned after inline validated extraction persistence."""

    extraction_result_id: str
    result_ref: str
    created_new: bool
    idempotency_key: str
    payload_hash: str
    extraction_result: CurationExtractionResultRecord


class ExtractionResultPayloadMismatchError(ValueError):
    """Raised when one persistence identity is reused for different payloads."""


def canonical_extraction_payload_hash(payload: Any) -> str:
    """Return a deterministic hash for one JSON-compatible extraction payload."""

    serialized = json.dumps(
        sanitize_persisted_json_value(payload),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def build_flow_extraction_idempotency_key(
    *,
    document_id: str,
    user_id: str,
    origin_session_id: str,
    flow_run_id: str | None,
    adapter_key: str,
    agent_key: str,
    source_kind: Any,
    candidate_identity: str,
) -> str:
    """Build the stable source-scope identity for one FLOW extraction candidate."""

    material = {
        "document_id": _required_idempotency_text(document_id, "document_id"),
        "user_id": _required_idempotency_text(user_id, "user_id"),
        "origin_session_id": _required_idempotency_text(
            origin_session_id,
            "origin_session_id",
        ),
        "flow_run_id": _optional_idempotency_text(flow_run_id),
        "adapter_key": _required_idempotency_text(adapter_key, "adapter_key"),
        "agent_key": _required_idempotency_text(agent_key, "agent_key"),
        "source_kind": _source_kind_value(source_kind),
        "candidate_identity": _required_idempotency_text(
            candidate_identity,
            "candidate_identity",
        ),
    }
    serialized = json.dumps(
        material,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    return f"flow-extraction:{digest}"


def build_safe_agent_key_map(agent_keys: Iterable[str]) -> dict[str, str]:
    """Map tool-safe agent-key segments back to canonical agent keys."""

    safe_key_map: dict[str, str] = {}
    for agent_key in agent_keys:
        canonical_key = str(agent_key or "").strip()
        if not canonical_key:
            continue
        safe_key_map[canonical_key.replace("-", "_")] = canonical_key
    return safe_key_map


def resolve_agent_key_from_tool_name(
    tool_name: str,
    *,
    safe_agent_key_map: Mapping[str, str],
) -> Optional[str]:
    """Resolve a specialist tool name back to the originating agent key."""

    match = _EXTRACTION_TOOL_NAME_PATTERN.match(str(tool_name or "").strip())
    if not match:
        return None
    return safe_agent_key_map.get(match.group("tool_segment"))


def build_extraction_envelope_candidate(
    raw_output: Any,
    *,
    agent_key: Optional[str],
    conversation_summary: Optional[str] = None,
    adapter_key: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    execution_receipt: AgentExecutionReceipt | Mapping[str, Any] | None = None,
    history_invocation_ids: Optional[list[str]] = None,
    files_read_unrecorded: bool = False,
) -> Optional[ExtractionEnvelopeCandidate]:
    """Convert a tool output payload into a persistable extraction candidate."""

    payload = _coerce_tool_output_payload(raw_output)
    if payload is None or not _is_extraction_envelope_payload(payload):
        return None

    canonical_agent_key = str(agent_key or "").strip()
    if not canonical_agent_key:
        return None

    envelope_metadata = dict(metadata or {})
    if _is_domain_envelope_payload(payload):
        extracted_objects = (
            payload.get("extracted_objects", []) if isinstance(payload, dict) else []
        )
        candidate_count = (
            len(extracted_objects) if isinstance(extracted_objects, list) else 0
        )
    else:
        run_summary = payload.get("run_summary", {}) if isinstance(payload, dict) else {}
        candidate_count_raw = run_summary.get("candidate_count", 0)
        candidate_count = candidate_count_raw if isinstance(candidate_count_raw, int) else 0
    resolved_adapter_key = str(adapter_key or "").strip() or None
    agent_curation = None
    if resolved_adapter_key is None:
        agent_curation = _get_agent_curation_metadata(canonical_agent_key)
        if agent_curation is not None and not agent_curation["launchable"]:
            return None
        if agent_curation is not None:
            resolved_adapter_key = agent_curation["adapter_key"]

    if isinstance(payload, dict):
        actor = payload.get("actor")
        destination = payload.get("destination")
        envelope_destination = (
            destination.strip() or None if isinstance(destination, str) else None
        )

        if actor:
            envelope_metadata.setdefault("envelope_actor", actor)
        if envelope_destination is not None:
            envelope_metadata.setdefault("envelope_destination", envelope_destination)

    if agent_curation is not None and resolved_adapter_key is None:
        raise ValueError(
            "Launchable curation extraction agents must declare curation.adapter_key "
            f"(agent_key={canonical_agent_key})."
        )
    if resolved_adapter_key is None:
        return None

    if isinstance(payload, dict):
        payload = _normalize_extraction_payload_for_adapter(
            payload,
            adapter_key=resolved_adapter_key,
        )

    return ExtractionEnvelopeCandidate(
        agent_key=canonical_agent_key,
        execution_receipt=_normalized_execution_receipt(execution_receipt, canonical_agent_key),
        payload_json=payload,
        candidate_count=max(candidate_count, 0),
        adapter_key=resolved_adapter_key,
        conversation_summary=str(conversation_summary).strip() or None
        if conversation_summary is not None
        else None,
        metadata=envelope_metadata,
        history_invocation_ids=history_invocation_ids,
        files_read_unrecorded=files_read_unrecorded,
    )


def _normalize_extraction_payload_for_adapter(
    payload: dict[str, Any],
    *,
    adapter_key: str,
) -> dict[str, Any]:
    normalizer = _extraction_payload_normalizer_for_adapter(adapter_key)
    if normalizer is None:
        return payload
    normalized = normalizer(payload)
    if not isinstance(normalized, dict):
        raise ValueError(
            "Curation extraction payload normalizers must return a JSON object "
            f"(adapter_key={adapter_key})."
        )
    return normalized


def _extraction_payload_normalizer_for_adapter(adapter_key: str) -> Any | None:
    from src.lib.curation_workspace.adapter_registry import (
        load_curation_adapter_registry,
    )

    return load_curation_adapter_registry().get_extraction_payload_normalizer(adapter_key)


def build_extraction_envelope_candidate_with_evidence(
    raw_output: Any,
    *,
    agent_key: Optional[str],
    conversation_summary: Optional[str] = None,
    adapter_key: Optional[str] = None,
    metadata: Optional[Mapping[str, Any]] = None,
    execution_receipt: AgentExecutionReceipt | Mapping[str, Any] | None = None,
    history_invocation_ids: Optional[list[str]] = None,
    files_read_unrecorded: bool = False,
) -> tuple[Optional[ExtractionEnvelopeCandidate], dict[str, Any]]:
    """Build one extraction candidate plus normalized evidence metadata."""

    candidate = build_extraction_envelope_candidate(
        raw_output,
        agent_key=agent_key,
        conversation_summary=conversation_summary,
        adapter_key=adapter_key,
        metadata=metadata,
        execution_receipt=execution_receipt,
        history_invocation_ids=history_invocation_ids,
        files_read_unrecorded=files_read_unrecorded,
    )
    evidence_source = candidate.payload_json if candidate is not None else raw_output
    evidence_records = extract_evidence_records_from_structured_result(
        evidence_source, payload_evidence="persisted",
    )

    return candidate, {
        "evidence_records": evidence_records,
        "evidence_count": len(evidence_records),
    }


def persist_extraction_result(
    request: CurationExtractionPersistenceRequest,
    *,
    db: Optional[Session] = None,
) -> CurationExtractionPersistenceResponse:
    """Persist one extraction envelope without committing a caller-owned session.

    When ``db`` is omitted, this helper owns and completes its transaction. A
    supplied session is only flushed; its caller owns commit and rollback.
    """

    owns_session = db is None
    session = db or SessionLocal()

    try:
        require_extraction_conformance(session, request.execution_receipt, request.payload_json, agent_key=request.agent_key)
        record = _build_extraction_result_record(request, session=session)
        session.add(record)
        if owns_session:
            session.commit()
            _emit_or_defer_after_session_commit(session, (record,))
            session.refresh(record)
        else:
            session.flush()
            session.refresh(record)
            _defer_trace_files_read(session, record)

        return CurationExtractionPersistenceResponse(
            extraction_result=_record_to_schema(record)
        )
    except Exception:
        if owns_session:
            session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def persist_inline_validated_extraction_result(
    *,
    payload_json: Mapping[str, Any],
    document_id: str,
    agent_key: str,
    adapter_key: str,
    tool_name: str,
    source_kind: Any,
    origin_session_id: str | None = None,
    trace_id: str | None = None,
    flow_run_id: str | None = None,
    user_id: str | None = None,
    builder_finalization: Any | None = None,
    metadata: Mapping[str, Any] | None = None,
    execution_receipt: AgentExecutionReceipt | Mapping[str, Any] | None = None,
    history_invocation_ids: list[str] | None = None,
    files_read_unrecorded: bool = False,
    db: Optional[Session] = None,
) -> InlineExtractionPersistenceResult:
    """Persist a validated canonical domain envelope and return its stable ref.

    This helper is intentionally stricter than the candidate builder:
    builder-backed chat extractions must persist canonical ``extracted_objects`` envelopes
    only, never old row sources or prose-derived artifacts.

    A supplied ``db`` remains caller-owned. The insert is isolated in a
    savepoint so an idempotency conflict does not roll back unrelated work in
    the caller's transaction.
    """

    receipt = _normalized_execution_receipt(execution_receipt, agent_key)
    canonical_payload = _validated_inline_domain_envelope_payload(payload_json)
    from src.lib.validation_history.runtime import require_captured_envelope
    require_captured_envelope(canonical_payload, user_id=user_id, document_id=document_id)
    payload_hash = _canonical_payload_hash(canonical_payload)
    builder_summary = _builder_finalization_summary(builder_finalization)
    idempotency_key = _inline_extraction_idempotency_key(
        baseline_artifact_id=canonical_payload["metadata"]["validation_history"]["artifact_id"],
    )
    candidate_count = len(canonical_payload.get("extracted_objects", []))

    owns_session = db is None
    session = db or SessionLocal()

    try:
        require_extraction_conformance(session, receipt, dict(payload_json), agent_key=agent_key)
        existing = _load_extraction_result_by_idempotency_key(
            session,
            idempotency_key,
        )
        if existing is not None:
            _assert_matching_execution_receipt(receipt, getattr(existing, "execution_receipt", None))
            return _inline_persistence_result(
                existing,
                created_new=False,
                idempotency_key=idempotency_key,
                payload_hash=payload_hash,
            )

        persistence_metadata = dict(metadata or {})
        persistence_metadata.update(
            {
                "persistence_phase": "inline_validated_extraction",
                "tool_name": str(tool_name or "").strip(),
                "builder_finalization": builder_summary,
                "payload_hash": payload_hash,
                "idempotency_key": idempotency_key,
            }
        )
        request = CurationExtractionPersistenceRequest(
            document_id=document_id,
            execution_receipt=receipt,
            adapter_key=adapter_key,
            agent_key=agent_key,
            source_kind=source_kind,
            origin_session_id=origin_session_id,
            trace_id=trace_id,
            flow_run_id=flow_run_id,
            user_id=user_id,
            candidate_count=max(candidate_count, 0),
            conversation_summary=None,
            payload_json=canonical_payload,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
            metadata=persistence_metadata,
            history_invocation_ids=history_invocation_ids,
            files_read_unrecorded=files_read_unrecorded,
        )
        record = _build_extraction_result_record(request, session=session)
        try:
            with session.begin_nested():
                session.add(record)
                session.flush()
        except IntegrityError:
            existing = _load_extraction_result_by_idempotency_key(
                session,
                idempotency_key,
            )
            if existing is not None:
                _assert_matching_execution_receipt(receipt, getattr(existing, "execution_receipt", None))
                return _inline_persistence_result(
                    existing,
                    created_new=False,
                    idempotency_key=idempotency_key,
                    payload_hash=payload_hash,
                )
            raise

        if owns_session:
            session.commit()
            _emit_or_defer_after_session_commit(session, (record,))
            session.refresh(record)
        else:
            session.refresh(record)
            _defer_trace_files_read(session, record)
        return _inline_persistence_result(
            record,
            created_new=True,
            idempotency_key=idempotency_key,
            payload_hash=payload_hash,
        )
    except Exception:
        if owns_session:
            session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def persist_extraction_results(
    requests: Sequence[CurationExtractionPersistenceRequest],
    *,
    db: Optional[Session] = None,
) -> list[CurationExtractionPersistenceResponse]:
    """Persist envelopes, flushing but never committing a supplied session."""

    if not requests:
        return []

    owns_session = db is None
    session = db or SessionLocal()
    records: list[CurationExtractionResultRecordModel] = []

    try:
        for request in requests:
            require_extraction_conformance(session, request.execution_receipt, request.payload_json, agent_key=request.agent_key)
        for request in requests:
            record = _build_extraction_result_record(request, session=session)
            session.add(record)
            records.append(record)

        if owns_session:
            session.commit()
            _emit_or_defer_after_session_commit(session, records)
            for record in records:
                session.refresh(record)
        else:
            session.flush()
            for record in records:
                session.refresh(record)
            for record in records:
                _defer_trace_files_read(session, record)

        return [
            CurationExtractionPersistenceResponse(
                extraction_result=_record_to_schema(record)
            )
            for record in records
        ]
    except Exception:
        if owns_session:
            session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def persist_idempotent_extraction_results(
    requests: Sequence[CurationExtractionPersistenceRequest],
    *,
    db: Optional[Session] = None,
) -> list[CurationExtractionPersistenceResponse]:
    """Persist keyed envelopes once and return authoritative rows in input order.

    Every request must carry both an idempotency key and a canonical payload
    hash. Duplicate keys are collapsed before database work. Inserts use
    savepoints so a concurrent unique-index winner can be reloaded without
    rolling back unrelated caller-owned transaction work.
    """

    if not requests:
        return []

    unique_requests: list[CurationExtractionPersistenceRequest] = []
    request_by_key: dict[str, CurationExtractionPersistenceRequest] = {}
    for request in requests:
        idempotency_key = _required_idempotent_request_field(
            request.idempotency_key,
            field_name="idempotency_key",
        )
        payload_hash = _validated_idempotent_payload_hash(
            request,
            idempotency_key=idempotency_key,
        )
        existing_request = request_by_key.get(idempotency_key)
        if existing_request is not None:
            _assert_matching_execution_receipt(request.execution_receipt, existing_request.execution_receipt)
            _assert_matching_payload_hash(
                idempotency_key=idempotency_key,
                requested_payload_hash=payload_hash,
                authoritative_payload_hash=existing_request.payload_hash,
            )
            continue
        request_by_key[idempotency_key] = request
        unique_requests.append(request)

    owns_session = db is None
    session = db or SessionLocal()
    authoritative_records: list[CurationExtractionResultRecordModel] = []
    created_records: list[CurationExtractionResultRecordModel] = []

    try:
        for request in unique_requests:
            require_extraction_conformance(session, request.execution_receipt, request.payload_json, agent_key=request.agent_key)
        for request in unique_requests:
            idempotency_key = _required_idempotent_request_field(
                request.idempotency_key,
                field_name="idempotency_key",
            )
            payload_hash = _validated_idempotent_payload_hash(
                request,
                idempotency_key=idempotency_key,
            )
            authoritative = _load_extraction_result_by_idempotency_key(
                session,
                idempotency_key,
            )
            created_new = False
            if authoritative is None:
                record = _build_extraction_result_record(request, session=session)
                try:
                    with session.begin_nested():
                        session.add(record)
                        session.flush()
                    authoritative = record
                    created_new = True
                except IntegrityError:
                    authoritative = _load_extraction_result_by_idempotency_key(
                        session,
                        idempotency_key,
                    )
                    if authoritative is None:
                        raise

            _assert_matching_payload_hash(
                idempotency_key=idempotency_key,
                requested_payload_hash=payload_hash,
                authoritative_payload_hash=authoritative.payload_hash,
            )
            _assert_matching_execution_receipt(request.execution_receipt, getattr(authoritative, "execution_receipt", None))
            authoritative_records.append(authoritative)
            if created_new:
                created_records.append(authoritative)
                if not owns_session:
                    _defer_trace_files_read(session, authoritative)

        if owns_session:
            session.commit()
            _emit_or_defer_after_session_commit(session, created_records)

        for record in authoritative_records:
            session.refresh(record)

        return [
            CurationExtractionPersistenceResponse(
                extraction_result=_record_to_schema(record)
            )
            for record in authoritative_records
        ]
    except Exception:
        if owns_session:
            session.rollback()
        raise
    finally:
        if owns_session:
            session.close()


def list_extraction_results(
    *,
    db: Optional[Session] = None,
    document_id: str | None = None,
    flow_run_id: str | None = None,
    origin_session_id: str | None = None,
    user_id: str | None = None,
    source_kind: Any | None = None,
    source_kinds: Sequence[Any] | None = None,
    exclude_agent_keys: Sequence[str] | None = None,
) -> list[CurationExtractionResultRecord]:
    """List persisted extraction-result records using the shared schema contract."""
    if source_kind is not None and source_kinds is not None:
        raise ValueError("Pass either source_kind or source_kinds, not both.")

    owns_session = db is None
    session = db or SessionLocal()

    try:
        statement = select(CurationExtractionResultRecordModel).order_by(
            CurationExtractionResultRecordModel.created_at.asc(),
            CurationExtractionResultRecordModel.id.asc(),
        )

        if document_id:
            try:
                document_uuid = UUID(str(document_id).strip())
            except (AttributeError, TypeError, ValueError):
                logger.warning(
                    "Ignoring invalid document_id filter for extraction results: %r",
                    document_id,
                )
                return []
            statement = statement.where(CurationExtractionResultRecordModel.document_id == document_uuid)
        if flow_run_id:
            statement = statement.where(
                CurationExtractionResultRecordModel.flow_run_id == str(flow_run_id).strip()
            )
        if origin_session_id:
            statement = statement.where(
                CurationExtractionResultRecordModel.origin_session_id == origin_session_id
            )
        if user_id:
            statement = statement.where(CurationExtractionResultRecordModel.user_id == user_id)
        if source_kind is not None:
            statement = statement.where(CurationExtractionResultRecordModel.source_kind == source_kind)
        elif source_kinds is not None:
            normalized_source_kinds = [kind for kind in source_kinds if kind is not None]
            if not normalized_source_kinds:
                return []
            statement = statement.where(
                CurationExtractionResultRecordModel.source_kind.in_(normalized_source_kinds)
            )
        if exclude_agent_keys:
            statement = statement.where(
                CurationExtractionResultRecordModel.agent_key.notin_(
                    [str(agent_key) for agent_key in exclude_agent_keys if str(agent_key).strip()]
                )
            )

        records = session.execute(statement).scalars().all()
        return [_record_to_schema(record) for record in records]
    finally:
        if owns_session:
            session.close()


def _coerce_tool_output_payload(raw_output: Any) -> Optional[dict[str, Any] | list[Any]]:
    """Best-effort decode of specialist tool output into JSON-compatible payload."""

    if isinstance(raw_output, (dict, list)):
        return raw_output

    if isinstance(raw_output, str):
        payload_text = raw_output.strip()
        if not payload_text:
            return None
        try:
            decoded = json.loads(payload_text)
        except json.JSONDecodeError:
            return None
        if isinstance(decoded, (dict, list)):
            return decoded

    return None


def _is_extraction_envelope_payload(payload: Any) -> bool:
    """Return True when the payload looks like a structured extraction envelope."""

    if not isinstance(payload, dict):
        return False

    if _is_domain_envelope_payload(payload):
        return True

    run_summary = payload.get("run_summary")
    if not isinstance(run_summary, dict):
        return False

    candidate_count = run_summary.get("candidate_count")
    if candidate_count is not None and not isinstance(candidate_count, int):
        return False

    return any(key in payload for key in _ENVELOPE_EXTRACTION_KEYS)


def _is_domain_envelope_payload(payload: Any) -> bool:
    """Return True when the payload already uses the persisted domain-envelope shape."""

    if not isinstance(payload, dict):
        return False
    if not _DOMAIN_ENVELOPE_KEYS.issubset(payload):
        return False
    return isinstance(payload.get("extracted_objects"), list)


def _is_strict_canonical_domain_envelope_payload(payload: Any) -> bool:
    """Return True only for canonical domain envelopes accepted by inline persistence."""

    if not _is_domain_envelope_payload(payload):
        return False
    if any(key in payload for key in _ENVELOPE_EXTRACTION_KEYS):
        return False
    return True


def _validated_inline_domain_envelope_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    """Validate and normalize the canonical envelope persisted from inline chat."""

    if not _is_strict_canonical_domain_envelope_payload(payload):
        raise ValueError(
            "Inline extraction persistence requires a strict canonical domain envelope "
            "that validates as DomainEnvelope and includes extracted_objects."
        )

    try:
        envelope = DomainEnvelope.model_validate(dict(payload))
    except ValidationError as exc:
        raise ValueError(
            "Inline extraction persistence DomainEnvelope schema validation failed: "
            f"{exc}"
        ) from exc

    return sanitize_persisted_json_value(envelope.model_dump(mode="json"))


def _canonical_payload_hash(payload: Mapping[str, Any]) -> str:
    return canonical_extraction_payload_hash(payload)


def _inline_extraction_idempotency_key(*, baseline_artifact_id: str) -> str:
    """One producer artifact stays one extraction even when validation changes."""
    identity = _required_idempotency_text(baseline_artifact_id, "baseline_artifact_id")
    return "inline-extraction:" + hashlib.sha256(identity.encode("utf-8")).hexdigest()


def _source_kind_value(source_kind: Any) -> str:
    return _required_idempotency_text(
        getattr(source_kind, "value", source_kind),
        "source_kind",
    )


def _required_idempotency_text(value: Any, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"Extraction persistence requires {field_name}.")
    return text


def _optional_idempotency_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _builder_finalization_summary(builder_finalization: Any | None) -> dict[str, Any]:
    if builder_finalization is None:
        return {}
    summary = getattr(builder_finalization, "summary", None)
    if callable(summary):
        value = summary()
        if isinstance(value, Mapping):
            return dict(value)
    if isinstance(builder_finalization, Mapping):
        return dict(builder_finalization)
    return {}


def _load_extraction_result_by_idempotency_key(
    session: Session,
    idempotency_key: str,
) -> CurationExtractionResultRecordModel | None:
    statement = select(CurationExtractionResultRecordModel).where(
        CurationExtractionResultRecordModel.idempotency_key == idempotency_key
    )
    return session.execute(statement).scalars().first()


def _required_idempotent_request_field(value: str | None, *, field_name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(
            f"Idempotent extraction persistence requires {field_name}."
        )
    return text


def _validated_idempotent_payload_hash(
    request: CurationExtractionPersistenceRequest,
    *,
    idempotency_key: str,
) -> str:
    payload_hash = _required_idempotent_request_field(
        request.payload_hash,
        field_name="payload_hash",
    )
    canonical_hash = canonical_extraction_payload_hash(request.payload_json)
    if payload_hash != canonical_hash:
        raise ExtractionResultPayloadMismatchError(
            "Extraction result payload_hash does not match the canonical payload "
            f"for key {idempotency_key!r}: supplied {payload_hash!r}, "
            f"canonical {canonical_hash!r}."
        )
    return payload_hash


def _assert_matching_payload_hash(
    *,
    idempotency_key: str,
    requested_payload_hash: str,
    authoritative_payload_hash: str | None,
) -> None:
    actual_hash = str(authoritative_payload_hash or "").strip()
    if actual_hash == requested_payload_hash:
        return
    raise ExtractionResultPayloadMismatchError(
        "Extraction result idempotency payload mismatch "
        f"for key {idempotency_key!r}: requested {requested_payload_hash!r}, "
        f"authoritative {actual_hash or '<missing>'!r}."
    )


def _inline_persistence_result(
    record: CurationExtractionResultRecordModel,
    *,
    created_new: bool,
    idempotency_key: str,
    payload_hash: str,
) -> InlineExtractionPersistenceResult:
    if not created_new:
        _assert_matching_payload_hash(idempotency_key=idempotency_key,
            requested_payload_hash=payload_hash, authoritative_payload_hash=record.payload_hash)
    schema = _record_to_schema(record)
    extraction_result_id = schema.extraction_result_id
    return InlineExtractionPersistenceResult(
        extraction_result_id=extraction_result_id,
        result_ref=f"extraction-result:{extraction_result_id}",
        created_new=created_new,
        idempotency_key=idempotency_key,
        payload_hash=payload_hash,
        extraction_result=schema,
    )


def get_agent_curation_metadata(agent_key: str) -> dict[str, Any] | None:
    from src.lib.agent_studio.catalog_service import get_agent_metadata

    try:
        metadata = get_agent_metadata(agent_key)
    except ValueError:
        return None

    curation = metadata.get("curation")
    if not isinstance(curation, Mapping):
        return None

    adapter_key = str(curation.get("adapter_key") or "").strip() or None
    launchable = bool(curation.get("launchable", False))
    return {
        "adapter_key": adapter_key,
        "launchable": launchable,
    }


def _get_agent_curation_metadata(agent_key: str) -> dict[str, Any] | None:
    return get_agent_curation_metadata(agent_key)


def _record_to_schema(
    record: CurationExtractionResultRecordModel,
) -> CurationExtractionResultRecord:
    """Convert ORM extraction-result records into API schema models."""

    created_at = record.created_at
    if not isinstance(created_at, datetime):
        raise TypeError("Persisted extraction result record is missing a valid created_at timestamp")

    return CurationExtractionResultRecord(
        extraction_result_id=str(record.id),
        execution_receipt=getattr(record, "execution_receipt", None),
        document_id=str(record.document_id),
        adapter_key=record.adapter_key,
        agent_key=record.agent_key,
        source_kind=record.source_kind,
        origin_session_id=record.origin_session_id,
        trace_id=record.trace_id,
        flow_run_id=record.flow_run_id,
        user_id=record.user_id,
        candidate_count=record.candidate_count,
        conversation_summary=record.conversation_summary,
        payload_json=record.payload_json,
        idempotency_key=getattr(record, "idempotency_key", None),
        payload_hash=getattr(record, "payload_hash", None),
        created_at=created_at,
        metadata=dict(record.extraction_metadata or {}),
        files_read=record.files_read,
    )


def _files_read(
    session: Session,
    request: CurationExtractionPersistenceRequest,
) -> list[dict[str, Any]] | None:
    """The files read for a new result.

    A result derived from saved results takes the union of theirs. Otherwise the
    producing invocations' reads, or the whole run's; None when the producing
    invocations cannot be known with certainty or the run cannot be identified.
    """

    if request.input_files_read is not None:
        return union_files_read(
            session,
            document_id=str(request.document_id),
            inputs=[
                None if entries is None else [entry.model_dump(mode="json") for entry in entries]
                for entries in request.input_files_read
            ],
        )
    if request.files_read_unrecorded:
        return None
    if not request.user_id or not request.trace_id:
        return None
    return files_read_for_result(
        session,
        owner_id=request.user_id,
        run_id=request.trace_id,
        document_id=str(request.document_id),
        invocation_ids=request.history_invocation_ids,
    )


_PENDING_FILES_READ_TRACE_KEY = "_extraction_files_read_pending_traces"
_FILES_READ_TRACE_LISTENERS_KEY = "_extraction_files_read_trace_listeners"
_PENDING_CONNECTION_FILES_READ_TRACES: WeakKeyDictionary[
    Connection, list[tuple[Any, _FilesReadTracePayload]]
] = WeakKeyDictionary()
_CONNECTION_FILES_READ_LISTENERS: WeakSet[Connection] = WeakSet()


@dataclass(frozen=True)
class _FilesReadTracePayload:
    extraction_result_id: str
    trace_id: str | None
    files_read: list[dict[str, Any]]


def _files_read_trace_payload(
    record: CurationExtractionResultRecordModel,
) -> _FilesReadTracePayload | None:
    if record.files_read is None:
        return None
    return _FilesReadTracePayload(
        extraction_result_id=str(record.id),
        trace_id=record.trace_id,
        files_read=copy.deepcopy(record.files_read),
    )


def _emit_files_read_trace(payload: _FilesReadTracePayload) -> None:
    write_extraction_trace_event(
        event_type="extraction.files_read",
        trace_id=payload.trace_id,
        output_summary={
            "extraction_result_id": payload.extraction_result_id,
            "files_read": payload.files_read,
        },
    )


def _active_external_connection(session: Session) -> Connection | None:
    bind = session.get_bind(mapper=CurationExtractionResultRecordModel)
    if isinstance(bind, Connection) and bind.in_transaction():
        return bind
    return None


def _discard_pending_connection_traces(connection: Connection, transaction: Any) -> None:
    pending = _PENDING_CONNECTION_FILES_READ_TRACES.get(connection)
    if not pending:
        return
    remaining = [
        (entry_tx, payload)
        for entry_tx, payload in pending
        if entry_tx is not transaction
    ]
    if remaining:
        _PENDING_CONNECTION_FILES_READ_TRACES[connection] = remaining
    else:
        _PENDING_CONNECTION_FILES_READ_TRACES.pop(connection, None)


def _ensure_connection_files_read_trace_listeners(connection: Connection) -> None:
    if connection in _CONNECTION_FILES_READ_LISTENERS:
        return
    _CONNECTION_FILES_READ_LISTENERS.add(connection)

    @event.listens_for(connection, "commit")
    def _on_connection_commit(committed_connection: Connection) -> None:
        root = committed_connection.get_transaction()
        pending = _PENDING_CONNECTION_FILES_READ_TRACES.pop(committed_connection, None) or []
        for entry_tx, payload in pending:
            if entry_tx is root:
                _emit_files_read_trace(payload)

    @event.listens_for(connection, "rollback")
    def _on_connection_rollback(rolled_back_connection: Connection) -> None:
        _PENDING_CONNECTION_FILES_READ_TRACES.pop(rolled_back_connection, None)

    @event.listens_for(connection, "release_savepoint")
    def _on_connection_release_savepoint(
        released_connection: Connection,
        _name: str,
        _context: Any,
    ) -> None:
        nested = released_connection.get_nested_transaction()
        if nested is None:
            return
        pending = _PENDING_CONNECTION_FILES_READ_TRACES.get(released_connection)
        if not pending:
            return
        parent = getattr(nested, "_previous_nested", None) or released_connection.get_transaction()
        _PENDING_CONNECTION_FILES_READ_TRACES[released_connection] = [
            (parent if entry_tx is nested else entry_tx, payload)
            for entry_tx, payload in pending
        ]

    @event.listens_for(connection, "rollback_savepoint")
    def _on_connection_rollback_savepoint(
        rolled_back_connection: Connection,
        _name: str,
        _context: Any,
    ) -> None:
        nested = rolled_back_connection.get_nested_transaction()
        if nested is not None:
            _discard_pending_connection_traces(rolled_back_connection, nested)


def _defer_trace_payloads_on_connection(
    connection: Connection,
    payloads: Sequence[_FilesReadTracePayload],
) -> None:
    transaction = connection.get_nested_transaction() or connection.get_transaction()
    if transaction is None:
        return
    _ensure_connection_files_read_trace_listeners(connection)
    pending = _PENDING_CONNECTION_FILES_READ_TRACES.setdefault(connection, [])
    for payload in payloads:
        pending.append((transaction, payload))


def _emit_or_defer_after_session_commit(
    session: Any,
    records: Sequence[CurationExtractionResultRecordModel],
) -> None:
    payloads = [
        payload
        for record in records
        if (payload := _files_read_trace_payload(record)) is not None
    ]
    if not payloads:
        return

    if isinstance(session, Session):
        connection = _active_external_connection(session)
        if connection is not None:
            _defer_trace_payloads_on_connection(connection, payloads)
            return

    for payload in payloads:
        _emit_files_read_trace(payload)


def _discard_pending_files_read_traces(session: Session, transaction: Any) -> None:
    pending = session.info.get(_PENDING_FILES_READ_TRACE_KEY)
    if not pending:
        return
    remaining = [
        (entry_tx, payload)
        for entry_tx, payload in pending
        if entry_tx is not transaction
    ]
    if remaining:
        session.info[_PENDING_FILES_READ_TRACE_KEY] = remaining
    else:
        session.info.pop(_PENDING_FILES_READ_TRACE_KEY, None)


def _ensure_files_read_trace_listeners(session: Session) -> None:
    if session.info.get(_FILES_READ_TRACE_LISTENERS_KEY):
        return
    session.info[_FILES_READ_TRACE_LISTENERS_KEY] = True

    @event.listens_for(session, "after_commit")
    def _on_after_commit(committed_session: Session) -> None:
        nested = committed_session.get_nested_transaction()
        if nested is not None:
            pending = committed_session.info.get(_PENDING_FILES_READ_TRACE_KEY)
            if pending:
                parent = nested.parent
                committed_session.info[_PENDING_FILES_READ_TRACE_KEY] = [
                    (parent if entry_tx is nested else entry_tx, payload)
                    for entry_tx, payload in pending
                ]
            return

        root = committed_session.get_transaction()
        pending = committed_session.info.pop(_PENDING_FILES_READ_TRACE_KEY, None) or []
        committed_payloads = [
            payload
            for entry_tx, payload in pending
            if entry_tx is root
        ]
        if not committed_payloads:
            return

        connection = _active_external_connection(committed_session)
        if connection is not None:
            _defer_trace_payloads_on_connection(connection, committed_payloads)
            return

        for payload in committed_payloads:
            _emit_files_read_trace(payload)

    @event.listens_for(session, "after_rollback")
    def _on_after_rollback(rolled_back_session: Session) -> None:
        nested = rolled_back_session.get_nested_transaction()
        if nested is not None:
            _discard_pending_files_read_traces(rolled_back_session, nested)
            return
        rolled_back_session.info.pop(_PENDING_FILES_READ_TRACE_KEY, None)

    @event.listens_for(session, "after_transaction_end")
    def _on_after_transaction_end(ended_session: Session, transaction: Any) -> None:
        _discard_pending_files_read_traces(ended_session, transaction)


def _defer_trace_files_read(
    session: Session,
    record: CurationExtractionResultRecordModel,
) -> None:
    """Queue ``extraction.files_read`` until the owning outer transaction commits."""

    payload = _files_read_trace_payload(record)
    if payload is None or not isinstance(session, Session):
        return

    transaction = session.get_nested_transaction() or session.get_transaction()
    if transaction is None:
        return

    _ensure_files_read_trace_listeners(session)
    pending = session.info.setdefault(_PENDING_FILES_READ_TRACE_KEY, [])
    pending.append((transaction, payload))


def _trace_files_read(record: CurationExtractionResultRecordModel) -> None:
    """A durable trace event naming the files a saved result read (ids and names only)."""

    payload = _files_read_trace_payload(record)
    if payload is not None:
        _emit_files_read_trace(payload)


def _build_extraction_result_record(
    request: CurationExtractionPersistenceRequest,
    *,
    session: Session,
) -> CurationExtractionResultRecordModel:
    """Construct an ORM extraction-result record from a validated request."""

    from src.lib.curation_workspace.domain_envelope_normalization import (
        require_recorded_resolution_states,
    )

    # A new row is fresh output: none of its declared values may pass as legacy.
    require_recorded_resolution_states(request.payload_json, adapter_key=request.adapter_key)
    metadata = dict(request.metadata)
    files_read = _files_read(session, request)
    if request.input_files_read is None and PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY not in metadata:
        if request.pending_supplements_at_extraction is not None:
            pending = request.pending_supplements_at_extraction
        else:
            captured = current_pending_supplements_snapshot(request.document_id)
            if captured is not None:
                pending = list(captured)
            else:
                pending = pending_supplements_for_document(session, UUID(str(request.document_id)))
        if pending:
            metadata[PENDING_SUPPLEMENTS_AT_EXTRACTION_KEY] = serialize_pending_supplements(pending)
    if files_read and READ_SUPPLEMENT_PENDING_KEYS_KEY not in metadata:
        read_keys = set(
            read_supplement_pending_keys_for_files(
                session,
                UUID(str(request.document_id)),
                files_read,
            )
        )
        if request.input_files_read is None and not request.files_read_unrecorded:
            if request.user_id and request.trace_id:
                read_keys.update(
                    read_pending_keys_for_result(
                        session,
                        owner_id=request.user_id,
                        run_id=request.trace_id,
                        document_id=str(request.document_id),
                        invocation_ids=request.history_invocation_ids,
                    )
                )
        if read_keys:
            metadata[READ_SUPPLEMENT_PENDING_KEYS_KEY] = sorted(read_keys)
    return CurationExtractionResultRecordModel(
        agent_revision_id=request.execution_receipt.agent_revision_id if request.execution_receipt else None,
        execution_receipt=request.execution_receipt.model_dump(mode="json") if request.execution_receipt else None,
        document_id=UUID(str(request.document_id)),
        adapter_key=request.adapter_key,
        agent_key=request.agent_key,
        source_kind=request.source_kind,
        origin_session_id=request.origin_session_id,
        trace_id=request.trace_id,
        flow_run_id=request.flow_run_id,
        user_id=request.user_id,
        candidate_count=request.candidate_count,
        conversation_summary=sanitize_persisted_text(request.conversation_summary),
        payload_json=sanitize_persisted_json_value(request.payload_json),
        idempotency_key=sanitize_persisted_text(request.idempotency_key),
        payload_hash=sanitize_persisted_text(request.payload_hash),
        extraction_metadata=sanitize_persisted_json_value(metadata),
        files_read=files_read,
    )


def _normalized_execution_receipt(value: Any, agent_key: str) -> AgentExecutionReceipt | None:
    if value is None:
        return None
    receipt = AgentExecutionReceipt.model_validate(value)
    if not agent_key.startswith("ca_") or receipt.agent_key != agent_key:
        raise ValueError("Extraction receipt must identify the producing custom agent")
    return receipt


def _assert_matching_execution_receipt(requested: Any, authoritative: Any) -> None:
    def normalized(value: Any) -> dict[str, Any] | None:
        return AgentExecutionReceipt.model_validate(value).model_dump(mode="json") if value is not None else None
    if normalized(requested) != normalized(authoritative):
        raise ExtractionResultPayloadMismatchError("Extraction idempotency key reused with a different execution receipt")


__all__ = [
    "ExtractionEnvelopeCandidate",
    "ExtractionResultPayloadMismatchError",
    "InlineExtractionPersistenceResult",
    "build_flow_extraction_idempotency_key",
    "build_extraction_envelope_candidate",
    "build_extraction_envelope_candidate_with_evidence",
    "build_safe_agent_key_map",
    "canonical_extraction_payload_hash",
    "get_agent_curation_metadata",
    "list_extraction_results",
    "persist_inline_validated_extraction_result",
    "persist_extraction_result",
    "persist_extraction_results",
    "persist_idempotent_extraction_results",
    "resolve_agent_key_from_tool_name",
]
