"""Run-scoped workspace for staged extraction builder candidates."""

from __future__ import annotations

import json
import logging
from contextvars import ContextVar, Token
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import wraps
from threading import RLock
from typing import Any, Iterable, Mapping
from uuid import uuid4

from .evidence_summary import (
    canonicalize_structured_result_payload,
    extract_evidence_records_from_structured_result,
)
from .event_types import INTERNAL_EXTRACTION_RESULT_EVENT_TYPE
from .extraction_trace_events import write_extraction_trace_event

logger = logging.getLogger(__name__)


def _synchronized_workspace(method):
    """Keep a mutation, its exact journal record and revision publication atomic."""
    @wraps(method)
    def synchronized(self, *args, **kwargs):
        with self._mutation_lock:
            return method(self, *args, **kwargs)
    return synchronized

BUILDER_STATE_ACTIVE = "active"
BUILDER_STATE_FINALIZED = "finalized"
BUILDER_STATE_VALIDATION_FAILED = "validation_failed"
BUILDER_STATE_CANCELLED = "cancelled"
BUILDER_STATE_ABORTED = "aborted"

CANDIDATE_STATUS_DRAFT = "draft"
CANDIDATE_STATUS_VALID = "valid"
CANDIDATE_STATUS_NEEDS_PATCH = "needs_patch"
CANDIDATE_STATUS_DISCARDED = "discarded"
CANDIDATE_STATUS_FINALIZED = "finalized"


class ExtractionBuilderError(RuntimeError):
    """Base class for extraction builder workspace failures."""


class ExtractionBuilderFinalizedError(ExtractionBuilderError):
    """Raised when a finalized workspace receives a mutation."""


class ExtractionBuilderFinalizationConflict(ExtractionBuilderError):
    """Raised when duplicate finalization changes candidate membership."""


class ExtractionBuilderValidationError(ExtractionBuilderError):
    """Raised when finalization is attempted with validation errors."""


class ExtractionBuilderPlanningError(ExtractionBuilderError):
    """Raised when a candidate mutation arrives while the run is still planning."""


class ExtractionBuilderOwnershipError(ExtractionBuilderError):
    """Raised when a parallel writer would overwrite another writer's draft."""


class ExtractionBuilderClosedOwnerError(ExtractionBuilderError):
    """Raised when a removed fan-out writer attempt tries to change records."""


_ACTIVE_EXTRACTION_BUILDER_WORKSPACE: ContextVar[
    "ExtractionBuilderWorkspace | None"
] = ContextVar(
    "active_extraction_builder_workspace",
    default=None,
)

# Fan-out extraction runs several writers at once. Each writer task binds its own
# owner label here; asyncio.to_thread copies it into the staging tool's thread.
_STAGING_OWNER: ContextVar[str | None] = ContextVar("extraction_builder_staging_owner", default=None)


@dataclass
class ExtractionBuilderCandidate:
    """One staged extraction candidate owned by the backend builder."""

    candidate_id: str
    revision: int = 0
    staged_fields: dict[str, Any] = field(default_factory=dict)
    pending_ref_ids: list[str] = field(default_factory=list)
    evidence_record_ids: list[str] = field(default_factory=list)
    validation_errors: list[dict[str, Any]] = field(default_factory=list)
    status: str = CANDIDATE_STATUS_DRAFT
    created_at: str = field(default_factory=lambda: _now_iso())
    updated_at: str = field(default_factory=lambda: _now_iso())

    def snapshot(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "revision": self.revision,
            "status": self.status,
            "pending_ref_ids": list(self.pending_ref_ids),
            "evidence_record_ids": list(self.evidence_record_ids),
            "validation_errors": deepcopy(self.validation_errors),
            "staged_fields": deepcopy(self.staged_fields),
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class ExtractionBuilderFinalization:
    """Canonical payload and summary produced by builder finalization."""

    status: str
    payload: dict[str, Any]
    candidate_ids: tuple[str, ...]
    finalized_candidate_count: int
    validation_errors: tuple[dict[str, Any], ...]
    evidence_record_ids: tuple[str, ...]
    builder_run_id: str
    builder_invocation_id: str
    source_candidate_ids: tuple[str, ...] = ()

    def summary(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "finalized_candidate_count": self.finalized_candidate_count,
            "validation_errors": [dict(error) for error in self.validation_errors],
            "evidence_record_ids": list(self.evidence_record_ids),
            "builder_run_id": self.builder_run_id,
            "builder_invocation_id": self.builder_invocation_id,
            "candidate_ids": list(self.candidate_ids),
            "source_candidate_ids": list(self.source_candidate_ids),
        }


class ExtractionBuilderWorkspace:
    """Run-scoped, domain-pack-agnostic owner for extraction assembly state."""

    def __init__(
        self,
        *,
        run_id: str,
        document_id: str | None = None,
        domain_pack_id: str | None = None,
        agent_id: str | None = None,
        builder_invocation_id: str | None = None,
        generic_profile: Any = None,
        execution_receipt: dict[str, Any] | None = None,
    ) -> None:
        self._mutation_lock = RLock()
        self.run_id = _optional_string(run_id) or _new_builder_run_id()
        self.document_id = _optional_string(document_id)
        self.domain_pack_id = _optional_string(domain_pack_id)
        self.agent_id = _optional_string(agent_id)
        self.generic_profile = generic_profile
        self.execution_receipt = deepcopy(execution_receipt)
        self.builder_invocation_id = (
            _optional_string(builder_invocation_id) or f"builder-invocation-{uuid4()}"
        )
        self.revision = 0
        self.state = BUILDER_STATE_ACTIVE
        # Set by fan-out extraction while its planner reads the paper: candidate
        # mutations are refused until the plan is submitted.
        self.planning = False
        self.candidates: dict[str, ExtractionBuilderCandidate] = {}
        # Runtime bookkeeping for fan-out writers; never part of the snapshot.
        self._staged_by: dict[str, str] = {}
        # IDs of records removed with a failed writer attempt; never allocated again.
        self._removed_ids: set[str] = set()
        # Staging owners whose records were removed; they may not change records again.
        self._closed_owners: set[str] = set()
        self.validation_errors: list[dict[str, Any]] = []
        self.finalization: ExtractionBuilderFinalization | None = None
        self.finalized_candidate_ids: tuple[str, ...] = ()
        self._mutation_observer: Any | None = None
        self.created_at = _now_iso()
        self.updated_at = self.created_at

    def set_mutation_observer(self, observer: Any | None) -> None:
        """Attach an optional non-blocking observer for candidate staging mutations."""
        with self._mutation_lock:
            self._mutation_observer = observer

    def _notify_observer(self, method_name: str, *args: Any) -> None:
        observer = self._mutation_observer
        if observer is None:
            return
        callback = getattr(observer, method_name, None)
        if not callable(callback):
            return
        try:
            callback(*args)
        except Exception:
            logger.debug("Builder mutation observer %s failed", method_name, exc_info=True)

    @_synchronized_workspace
    def stage_candidate(
        self,
        *,
        id_prefix: str,
        pending_ref_id: str | None,
        staged_fields: Mapping[str, Any],
        evidence_record_ids: Iterable[Any] | None = None,
        status: str = CANDIDATE_STATUS_DRAFT,
    ) -> ExtractionBuilderCandidate:
        """Allocate and upsert a draft under the same lock as its journal write."""
        self._ensure_mutable()
        self._ensure_owner_open()
        prefix = _required_string(id_prefix, "id_prefix")
        owner = _STAGING_OWNER.get()
        candidate_id = None
        if pending_ref_id:
            for candidate in self.candidates.values():
                if pending_ref_id in candidate.pending_ref_ids:
                    candidate_id = candidate.candidate_id
                    break
        if candidate_id is not None and owner is not None and self._staged_by.get(candidate_id) != owner:
            raise ExtractionBuilderOwnershipError(
                f"The pending_ref_id {pending_ref_id!r} already belongs to a record another "
                "writer staged. Stage your record again with a different pending_ref_id, "
                "or leave pending_ref_id out."
            )
        is_new = candidate_id is None
        if candidate_id is None:
            number = len(self.candidates) + 1
            candidate_id = f"{prefix}-{number}"
            while candidate_id in self.candidates or candidate_id in self._removed_ids:
                number += 1
                candidate_id = f"{prefix}-{number}"
        candidate = self.upsert_candidate(
            candidate_id=candidate_id,
            staged_fields=staged_fields,
            pending_ref_ids=[pending_ref_id] if pending_ref_id else [],
            evidence_record_ids=evidence_record_ids,
            status=status,
        )
        if is_new and owner is not None:
            self._staged_by[candidate.candidate_id] = owner
        return candidate

    @_synchronized_workspace
    def candidates_staged_by(self, owner: str) -> list[str]:
        """Candidate IDs a fan-out writer created, in staging order."""
        return [candidate_id for candidate_id, staged_by in self._staged_by.items() if staged_by == owner]

    @_synchronized_workspace
    def remove_candidates_staged_by(self, owner: str, *, reason: str) -> list[str]:
        """Remove every record a fan-out writer created, before that writer runs again.

        Ownership bookkeeping only (ALL-1558): a writer attempt that failed leaves
        nothing behind, so its next attempt starts on a clean slate and can never
        revive one of these records through a pending_ref_id. Each removal is
        emitted as a candidate mutation, as upserts and discards are, so the trace
        and run history show the record leaving. A removed ID is never allocated
        again, and the owner is closed: any later change from it (a stage call of
        the failed attempt that lands after the clean-up) raises
        ExtractionBuilderClosedOwnerError and leaves no record. Returns the removed
        IDs in staging order.
        """
        self._ensure_mutable()
        self._closed_owners.add(owner)
        removed = self.candidates_staged_by(owner)
        for candidate_id in removed:
            del self.candidates[candidate_id]
            del self._staged_by[candidate_id]
            self._removed_ids.add(candidate_id)
            self.revision += 1
            self.updated_at = _now_iso()
            self._emit(
                "extraction_builder.candidate_mutation",
                output_summary={
                    "action": "remove",
                    "candidate_id": candidate_id,
                    "reason": reason,
                },
            )
        if removed:
            self._notify_observer("on_candidates_removed", tuple(removed))
        return removed

    @_synchronized_workspace
    def upsert_candidate(
        self,
        *,
        candidate_id: str,
        staged_fields: Mapping[str, Any],
        pending_ref_ids: Iterable[Any] | None = None,
        evidence_record_ids: Iterable[Any] | None = None,
        status: str = CANDIDATE_STATUS_DRAFT,
    ) -> ExtractionBuilderCandidate:
        self._ensure_mutable()
        self._ensure_owner_open()
        normalized_candidate_id = _required_string(candidate_id, "candidate_id")
        if self.generic_profile is not None:
            if "curatable_objects" in staged_fields:
                self.generic_profile.require_envelope(dict(staged_fields),
                    execution_receipt=self.execution_receipt, agent_key=self.agent_id)
            else:
                self.generic_profile.require_candidate(dict(staged_fields), candidate_id=normalized_candidate_id)
        candidate = self.candidates.get(normalized_candidate_id)
        now = _now_iso()
        if candidate is None:
            candidate = ExtractionBuilderCandidate(candidate_id=normalized_candidate_id)
            self.candidates[normalized_candidate_id] = candidate
        candidate.staged_fields = deepcopy(dict(staged_fields))
        candidate.pending_ref_ids = _string_list(pending_ref_ids)
        candidate.evidence_record_ids = _string_list(evidence_record_ids)
        candidate.status = status
        self._touch_candidate(candidate)
        candidate.updated_at = now
        self.updated_at = now
        self._emit(
            "extraction_builder.candidate_mutation",
            output_summary={
                "action": "upsert",
                "candidate": candidate.snapshot(),
            },
        )
        # Skip materialized finalize envelopes (they carry extracted_objects / curatable_objects).
        # Note: builder staging tools legitimately stage accepted candidates with CANDIDATE_STATUS_VALID.
        if (
            "extracted_objects" not in candidate.staged_fields
            and "curatable_objects" not in candidate.staged_fields
        ):
            self._notify_observer("on_candidate_mutated", candidate.candidate_id, candidate.revision)
        return candidate

    @_synchronized_workspace
    def apply_scope_metadata(
        self,
        *,
        document_id: str | None = None,
        domain_pack_id: str | None = None,
    ) -> None:
        self._ensure_mutable()
        self._ensure_scope_value("document_id", document_id)
        self._ensure_scope_value("domain_pack_id", domain_pack_id)

    @_synchronized_workspace
    def discard_candidate(self, candidate_id: str, *, reason: str | None = None) -> None:
        self._ensure_mutable()
        self._ensure_owner_open()
        candidate = self._candidate(candidate_id)
        candidate.status = CANDIDATE_STATUS_DISCARDED
        self._touch_candidate(candidate)
        candidate.updated_at = _now_iso()
        self.updated_at = candidate.updated_at
        self._emit(
            "extraction_builder.candidate_mutation",
            output_summary={
                "action": "discard",
                "candidate_id": candidate.candidate_id,
                "reason": reason,
            },
        )
        self._notify_observer("on_candidate_discarded", candidate.candidate_id)

    @_synchronized_workspace
    def record_validation_failure(
        self,
        *,
        errors: Iterable[Mapping[str, Any]],
        candidate_ids: Iterable[str] | None = None,
    ) -> None:
        finalized_workspace = (
            self.finalization is not None or self.state == BUILDER_STATE_FINALIZED
        )
        if not finalized_workspace:
            self._ensure_mutable()
        normalized_errors = [dict(error) for error in errors]
        if not normalized_errors:
            return
        target_ids = tuple(candidate_ids or self.candidates.keys())
        for candidate_id in target_ids:
            candidate = self.candidates.get(candidate_id)
            if candidate is None:
                continue
            if not finalized_workspace:
                candidate.status = CANDIDATE_STATUS_NEEDS_PATCH
            candidate.validation_errors = deepcopy(normalized_errors)
            self._touch_candidate(candidate)
            candidate.updated_at = _now_iso()
        self.validation_errors = deepcopy(normalized_errors)
        self.state = BUILDER_STATE_VALIDATION_FAILED
        self.updated_at = _now_iso()
        if finalized_workspace:
            logger.warning(
                "Recorded validation failure after builder finalization "
                "run_id=%s invocation_id=%s",
                self.run_id,
                self.builder_invocation_id,
                extra={
                    "builder_run_id": self.run_id,
                    "builder_invocation_id": self.builder_invocation_id,
                    "candidate_ids": list(target_ids),
                    "operation": "extraction_builder_post_finalization_validation_failure",
                },
            )
        self._emit(
            "extraction_builder.validation_failure",
            validation={"status": "failed", "errors": normalized_errors},
            output_summary=self.snapshot(redact_payload=False),
        )

    @_synchronized_workspace
    def mark_cancelled(self, *, reason: str | None = None) -> None:
        self._mark_terminal(BUILDER_STATE_CANCELLED, reason=reason)

    @_synchronized_workspace
    def mark_aborted(self, *, reason: str | None = None) -> None:
        self._mark_terminal(BUILDER_STATE_ABORTED, reason=reason)

    @_synchronized_workspace
    def finalize(
        self,
        *,
        candidate_ids: Iterable[str],
        source_candidate_ids: Iterable[str] | None = None,
        validation_errors: Iterable[Mapping[str, Any]] | None = None,
    ) -> ExtractionBuilderFinalization:
        normalized_candidate_ids = tuple(
            _unique_strings(_required_string(value, "candidate_id") for value in candidate_ids)
        )
        normalized_source_candidate_ids = (
            tuple(
                _unique_strings(
                    _required_string(value, "source_candidate_id")
                    for value in source_candidate_ids
                )
            )
            if source_candidate_ids is not None
            else ()
        )
        requested_identity_ids = normalized_source_candidate_ids or normalized_candidate_ids
        if not normalized_candidate_ids:
            raise ValueError("At least one candidate_id is required for builder finalization")

        if self.finalization is not None:
            existing_identity_ids = (
                self.finalization.source_candidate_ids or self.finalized_candidate_ids
            )
            if set(requested_identity_ids) == set(existing_identity_ids):
                logger.info(
                    "Extraction builder finalization reused for run_id=%s invocation_id=%s",
                    self.run_id,
                    self.builder_invocation_id,
                    extra={
                        "builder_run_id": self.run_id,
                        "builder_invocation_id": self.builder_invocation_id,
                        "builder_state": self.state,
                        "candidate_ids": list(self.finalization.candidate_ids),
                        "source_candidate_ids": list(
                            self.finalization.source_candidate_ids
                        ),
                        "operation": "extraction_builder_finalization_reused",
                    },
                )
                self._emit(
                    "extraction_builder.finalization_decision",
                    output_summary={
                        "decision": "duplicate_idempotent",
                        "finalization": self.finalization.summary(),
                    },
                )
                return self.finalization
            raise ExtractionBuilderFinalizationConflict(
                "Builder run already finalized with different candidate membership "
                f"(existing={list(existing_identity_ids)}, requested={list(requested_identity_ids)})."
            )

        if self.state in {BUILDER_STATE_CANCELLED, BUILDER_STATE_ABORTED}:
            raise ExtractionBuilderError(f"Cannot finalize builder workspace after {self.state}.")

        normalized_errors = [dict(error) for error in validation_errors or []]
        if normalized_errors:
            self.record_validation_failure(
                errors=normalized_errors,
                candidate_ids=normalized_candidate_ids,
            )
            raise ExtractionBuilderValidationError("Builder finalization failed validation.")

        selected = [self._candidate(candidate_id) for candidate_id in normalized_candidate_ids]
        payload = _assemble_payload(selected)
        if self.generic_profile is not None:
            self.generic_profile.require_envelope(payload,
                execution_receipt=self.execution_receipt, agent_key=self.agent_id)
        evidence_record_ids = _unique_strings(
            evidence_id
            for candidate in selected
            for evidence_id in candidate.evidence_record_ids
        )
        for candidate in selected:
            candidate.status = CANDIDATE_STATUS_FINALIZED
            self._touch_candidate(candidate)
            candidate.updated_at = _now_iso()

        self.state = BUILDER_STATE_FINALIZED
        self.finalized_candidate_ids = normalized_candidate_ids
        self.updated_at = _now_iso()
        self.finalization = ExtractionBuilderFinalization(
            status=BUILDER_STATE_FINALIZED,
            payload=payload,
            candidate_ids=normalized_candidate_ids,
            source_candidate_ids=normalized_source_candidate_ids,
            finalized_candidate_count=len(selected),
            validation_errors=(),
            evidence_record_ids=tuple(evidence_record_ids),
            builder_run_id=self.run_id,
            builder_invocation_id=self.builder_invocation_id,
        )
        logger.info(
            "Extraction builder finalized run_id=%s invocation_id=%s candidates=%s",
            self.run_id,
            self.builder_invocation_id,
            list(normalized_candidate_ids),
            extra={
                "builder_run_id": self.run_id,
                "builder_invocation_id": self.builder_invocation_id,
                "builder_state": self.state,
                "candidate_ids": list(normalized_candidate_ids),
                "source_candidate_ids": list(normalized_source_candidate_ids),
                "evidence_record_ids": list(evidence_record_ids),
                "payload_top_level_keys": sorted(payload.keys()),
                "operation": "extraction_builder_finalized",
            },
        )
        self._emit(
            "extraction_builder.finalization_decision",
            output_summary={
                "decision": "finalized",
                "finalization": self.finalization.summary(),
                "payload": self.finalization.payload,
            },
        )
        return self.finalization

    @_synchronized_workspace
    def snapshot(self, *, redact_payload: bool = True) -> dict[str, Any]:
        candidates = [candidate.snapshot() for candidate in self.candidates.values()]
        if redact_payload:
            for candidate in candidates:
                candidate["staged_fields"] = {
                    "keys": sorted(candidate.get("staged_fields", {}).keys()),
                    "field_count": len(candidate.get("staged_fields", {})),
                }
        return {
            "run_id": self.run_id,
            "workspace_revision": self.revision,
            "document_id": self.document_id,
            "domain_pack_id": self.domain_pack_id,
            "agent_id": self.agent_id,
            "generic_profile_ref": self.generic_profile.receipt if self.generic_profile is not None else None,
            "execution_receipt": deepcopy(self.execution_receipt),
            "builder_invocation_id": self.builder_invocation_id,
            "state": self.state,
            "candidate_count": len(self.candidates),
            "candidate_ids": list(self.candidates.keys()),
            "pending_ref_ids": _unique_strings(
                ref
                for candidate in self.candidates.values()
                for ref in candidate.pending_ref_ids
            ),
            "evidence_record_ids": _unique_strings(
                evidence_id
                for candidate in self.candidates.values()
                for evidence_id in candidate.evidence_record_ids
            ),
            "validation_errors": deepcopy(self.validation_errors),
            "candidates": candidates,
            "finalization": self.finalization.summary() if self.finalization else None,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    def _touch_candidate(self, candidate: ExtractionBuilderCandidate) -> None:
        candidate.revision += 1
        self.revision += 1

    def get_candidate(self, candidate_id: str) -> ExtractionBuilderCandidate:
        """Return a staged candidate by ID."""
        return self._candidate(candidate_id)

    def _candidate(self, candidate_id: str) -> ExtractionBuilderCandidate:
        normalized_candidate_id = _required_string(candidate_id, "candidate_id")
        try:
            return self.candidates[normalized_candidate_id]
        except KeyError as exc:
            raise KeyError(f"Unknown extraction builder candidate: {normalized_candidate_id}") from exc

    def _ensure_mutable(self) -> None:
        if self.finalization is not None or self.state == BUILDER_STATE_FINALIZED:
            raise ExtractionBuilderFinalizedError(
                "Extraction builder workspace is finalized; candidate mutations are rejected."
            )
        if self.state in {BUILDER_STATE_CANCELLED, BUILDER_STATE_ABORTED}:
            raise ExtractionBuilderError(
                f"Extraction builder workspace is {self.state}; candidate mutations are rejected."
            )
        if self.planning:
            raise ExtractionBuilderPlanningError(
                "Staging and corrections are disabled during planning. Do not stage records "
                "now: finish reading and submit your plan with submit_extraction_plan."
            )

    def _ensure_owner_open(self) -> None:
        owner = _STAGING_OWNER.get()
        if owner is not None and owner in self._closed_owners:
            raise ExtractionBuilderClosedOwnerError(
                f"Staging owner {owner!r} was removed after its writer attempt failed; "
                "its records cannot be changed."
            )

    def _ensure_scope_value(self, field_name: str, value: str | None) -> None:
        normalized = _optional_string(value)
        if normalized is None:
            return
        current = getattr(self, field_name)
        if current is None:
            setattr(self, field_name, normalized)
            self.revision += 1
            self.updated_at = _now_iso()
            return
        if current != normalized:
            raise ExtractionBuilderError(
                f"Extraction builder workspace {field_name} conflict "
                f"(existing={current!r}, requested={normalized!r})."
            )

    def _mark_terminal(self, state: str, *, reason: str | None = None) -> None:
        if self.state == BUILDER_STATE_FINALIZED:
            raise ExtractionBuilderFinalizedError(
                "Extraction builder workspace is finalized; cancellation/abort is rejected."
            )
        self.state = state
        self.revision += 1
        self.updated_at = _now_iso()
        self._emit(
            f"extraction_builder.{state}",
            output_summary={
                "state": state,
                "reason": reason,
                "workspace": self.snapshot(),
            },
        )

    def _emit(
        self,
        event_type: str,
        *,
        output_summary: Any = None,
        validation: Mapping[str, Any] | None = None,
    ) -> None:
        from .run_history import record_builder_history
        # The journal retains exact changed candidate revisions separately. Avoid
        # serializing them again in trace-oriented cumulative workspace outputs.
        history_output = output_summary
        if event_type == "extraction_builder.validation_failure":
            history_output = None
        elif isinstance(output_summary, dict) and "workspace" in output_summary:
            history_output = {key: value for key, value in output_summary.items() if key != "workspace"}
        elif isinstance(output_summary, dict) and "candidate" in output_summary:
            history_output = {key: value for key, value in output_summary.items() if key != "candidate"}
            history_output["candidate_id"] = output_summary["candidate"]["candidate_id"]
        record_builder_history(event_type, self, output=history_output, validation=validation)
        write_extraction_trace_event(
            event_type=event_type,
            trace_id=self.run_id,
            domain_pack_id=self.domain_pack_id,
            output_summary=output_summary if output_summary is not None else self.snapshot(),
            validation=validation,
            metadata={
                "builder_run_id": self.run_id,
                "builder_invocation_id": self.builder_invocation_id,
                "document_id": self.document_id,
                "agent_id": self.agent_id,
                "builder_state": self.state,
            },
        )


def set_active_extraction_builder_workspace(
    workspace: ExtractionBuilderWorkspace | None,
) -> Token[ExtractionBuilderWorkspace | None]:
    return _ACTIVE_EXTRACTION_BUILDER_WORKSPACE.set(workspace)


def reset_active_extraction_builder_workspace(
    token: Token[ExtractionBuilderWorkspace | None],
) -> None:
    _ACTIVE_EXTRACTION_BUILDER_WORKSPACE.reset(token)


def set_staging_owner(owner: str | None) -> Token[str | None]:
    """Attribute candidates staged in this context to one fan-out writer."""
    return _STAGING_OWNER.set(owner)


def reset_staging_owner(token: Token[str | None]) -> None:
    _STAGING_OWNER.reset(token)


def get_active_extraction_builder_workspace() -> ExtractionBuilderWorkspace:
    workspace = _ACTIVE_EXTRACTION_BUILDER_WORKSPACE.get()
    if workspace is None:
        raise RuntimeError("No active extraction builder workspace is bound to this run")
    return workspace


def stage_extraction_payload(
    payload: Mapping[str, Any],
    *,
    workspace: ExtractionBuilderWorkspace,
    candidate_id: str,
    evidence_records: Iterable[Mapping[str, Any]] | None = None,
    reported_drop_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Stage one canonical payload candidate without finalizing the workspace."""

    preferred_evidence_records = list(evidence_records or [])
    canonical_payload = canonicalize_structured_result_payload(
        dict(payload),
        preferred_evidence_records=preferred_evidence_records,
        payload_evidence="model_written",
        reported_drop_ids=reported_drop_ids,
    )
    workspace.apply_scope_metadata(
        document_id=_scope_value_from_payload(
            canonical_payload,
            "document_id",
            extra_payloads=preferred_evidence_records,
        ),
        domain_pack_id=_scope_value_from_payload(canonical_payload, "domain_pack_id"),
    )
    evidence_record_ids = _evidence_record_ids(canonical_payload, preferred_evidence_records)
    workspace.upsert_candidate(
        candidate_id=candidate_id,
        staged_fields=canonical_payload,
        evidence_record_ids=evidence_record_ids,
        status=CANDIDATE_STATUS_VALID,
    )
    return canonical_payload


def build_internal_extraction_result_event(
    *,
    tool_name: str,
    specialist_name: str,
    finalization: ExtractionBuilderFinalization,
    agent_key: str | None = None,
    adapter_key: str | None = None,
    execution_receipt: Mapping[str, Any] | None = None,
    extraction_result_id: str | None = None,
    result_ref: str | None = None,
    persistence_status: Mapping[str, Any] | None = None,
    timestamp: str | None = None,
) -> dict[str, Any]:
    """Build the backend-only chat/persistence event from a finalized payload."""

    canonical_output = json.dumps(finalization.payload)
    details: dict[str, Any] = {
        "toolName": tool_name,
        "friendlyName": f"{specialist_name}: Internal Extraction Result",
        "success": True,
        "isSpecialistInternal": True,
        "builderFinalization": finalization.summary(),
    }
    internal: dict[str, Any] = {
        "tool_output": canonical_output,
        "canonical_payload": deepcopy(finalization.payload),
        "builder_finalization": finalization.summary(),
        "output_length": len(canonical_output),
    }
    if agent_key is not None:
        details["agent_key"] = agent_key
        internal["agent_key"] = agent_key
    if adapter_key is not None:
        internal["adapter_key"] = adapter_key
    if execution_receipt is not None:
        internal["execution_receipt"] = deepcopy(dict(execution_receipt))
    if extraction_result_id:
        details["extraction_result_id"] = extraction_result_id
        internal["extraction_result_id"] = extraction_result_id
    if result_ref:
        details["result_ref"] = result_ref
        internal["result_ref"] = result_ref
    if persistence_status:
        details["persistence"] = dict(persistence_status)
        internal["persistence"] = dict(persistence_status)
    return {
        "type": INTERNAL_EXTRACTION_RESULT_EVENT_TYPE,
        "timestamp": timestamp or _now_iso(),
        "details": details,
        "internal": internal,
    }


def _assemble_payload(candidates: list[ExtractionBuilderCandidate]) -> dict[str, Any]:
    if len(candidates) == 1:
        return deepcopy(candidates[0].staged_fields)
    return {
        "candidates": [deepcopy(candidate.staged_fields) for candidate in candidates],
        "run_summary": {
            "candidate_count": len(candidates),
            "kept_count": len(candidates),
            "excluded_count": 0,
            "ambiguous_count": 0,
            "warnings": [],
        },
    }


def _evidence_record_ids(
    payload: Mapping[str, Any],
    evidence_records: Iterable[Mapping[str, Any]] | None,
) -> list[str]:
    ids = [
        record.get("evidence_record_id")
        for record in extract_evidence_records_from_structured_result(
            dict(payload), payload_evidence="persisted",
        )
        if isinstance(record, Mapping)
    ]
    if evidence_records:
        ids.extend(record.get("evidence_record_id") for record in evidence_records)
    return _unique_strings(ids)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_builder_run_id() -> str:
    return f"builder-{uuid4()}"


def _optional_string(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None


def _scope_value_from_payload(
    payload: Any,
    key: str,
    *,
    extra_payloads: Iterable[Any] | None = None,
) -> str | None:
    values: list[str] = []

    def visit(value: Any) -> None:
        if hasattr(value, "model_dump"):
            value = value.model_dump(mode="json")
        if isinstance(value, Mapping):
            direct = _optional_string(value.get(key))
            if direct:
                values.append(direct)
            for nested in value.values():
                visit(nested)
        elif isinstance(value, Iterable) and not isinstance(value, (str, bytes, bytearray)):
            for item in value:
                visit(item)

    visit(payload)
    if extra_payloads is not None:
        visit(extra_payloads)
    unique_values = _unique_strings(values)
    if len(unique_values) == 1:
        return unique_values[0]
    return None


def _required_string(value: Any, field_name: str) -> str:
    text = _optional_string(value)
    if not text:
        raise ValueError(f"{field_name} is required")
    return text


def _string_list(values: Iterable[Any] | None) -> list[str]:
    return _unique_strings(values or [])


def _unique_strings(values: Iterable[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        text = _optional_string(value)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


__all__ = [
    "BUILDER_STATE_ABORTED",
    "BUILDER_STATE_ACTIVE",
    "BUILDER_STATE_CANCELLED",
    "BUILDER_STATE_FINALIZED",
    "BUILDER_STATE_VALIDATION_FAILED",
    "CANDIDATE_STATUS_DISCARDED",
    "CANDIDATE_STATUS_DRAFT",
    "CANDIDATE_STATUS_FINALIZED",
    "CANDIDATE_STATUS_NEEDS_PATCH",
    "CANDIDATE_STATUS_VALID",
    "ExtractionBuilderCandidate",
    "ExtractionBuilderClosedOwnerError",
    "ExtractionBuilderError",
    "ExtractionBuilderFinalization",
    "ExtractionBuilderFinalizationConflict",
    "ExtractionBuilderFinalizedError",
    "ExtractionBuilderOwnershipError",
    "ExtractionBuilderPlanningError",
    "ExtractionBuilderValidationError",
    "ExtractionBuilderWorkspace",
    "build_internal_extraction_result_event",
    "get_active_extraction_builder_workspace",
    "reset_active_extraction_builder_workspace",
    "reset_staging_owner",
    "set_active_extraction_builder_workspace",
    "set_staging_owner",
    "stage_extraction_payload",
]
