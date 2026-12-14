"""Snapshot a visible workspace picker target before external lookup I/O."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Literal, TypeVar
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy.orm import Session

from src.lib.curation_workspace.session_queries import (
    load_domain_envelope_row_for_patch,
    load_envelope_candidates_for_patch,
)
from src.lib.curation_workspace.workspace_layout import require_visible_candidate_for_curator_write
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, validate_field_path_syntax

_Target = TypeVar("_Target")


def load_lookup_target(
    db: Session,
    session_id: UUID,
    envelope_id: str,
    object_id: str,
    field_path: str,
    *,
    lookup_kind: Literal["vocabulary", "typeahead"],
    resolve_domain_pack: Callable[[str], Any | None],
    require_picker: Callable[[DomainPackValidationRegistry, DomainEnvelope, CuratableObjectEnvelope, str], _Target],
    expected_revision: int | None = None,
    token_revision: Any = None,
    release_read_tx: bool = False,
) -> tuple[int, DomainEnvelope, CuratableObjectEnvelope, _Target]:
    """Only read-only callers may release the request transaction, including on errors."""
    try:
        try:
            validate_field_path_syntax(field_path)
        except ValueError as exc:
            raise HTTPException(422, f"Invalid {lookup_kind} field path") from exc
        row = load_domain_envelope_row_for_patch(db, envelope_id)
        if row is None or row.session_id != session_id:
            raise HTTPException(404, "Domain envelope not found")
        row_revision = int(row.revision)
        if expected_revision is not None and (
            expected_revision != row_revision
            or (token_revision is not None and token_revision != row_revision)
        ):
            raise HTTPException(409, "Envelope revision changed. Please re-run your lookup selection.")

        envelope = DomainEnvelope.model_validate(row.envelope_json)
        obj = next((o for o in envelope.extracted_objects if object_id in (o.object_id, o.pending_ref_id)), None)
        if obj is None:
            raise HTTPException(404, "Review object not found")
        candidates = load_envelope_candidates_for_patch(db, session_id=session_id, envelope_id=envelope_id)
        linked = [c for c in candidates if c.object_id and c.object_id in (obj.object_id, obj.pending_ref_id)]
        if not linked:
            raise HTTPException(404, "Review object not found")
        for candidate in linked:
            require_visible_candidate_for_curator_write(candidate)

        pack = resolve_domain_pack(envelope.domain_pack_id)
        if pack is None:
            raise HTTPException(422, f"Domain pack unavailable for {lookup_kind} lookup")
        target = require_picker(DomainPackValidationRegistry.from_domain_pack(pack), envelope, obj, field_path)
        return row_revision, envelope, obj, target
    finally:
        if release_read_tx:
            db.rollback()
