"""Unit tests for workspace curator envelope field patches."""

from __future__ import annotations

from datetime import datetime, timezone
from copy import deepcopy
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.lib.curation_workspace import session_mutation_service as module
from src.lib.curation_workspace import session_validation_service as validation_module
from src.lib.agent_studio.profile_conformance import ProfileConformanceError, ProfileIdentityError, ResolvedGenericProfile
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.schemas.generic_extraction_profile import GenericProfileContract
from src.lib.curation_workspace.models import (
    CurationSessionAgentRevision,
    CurationActionLogEntry,
    CurationCandidate,
    CurationDraft,
    CurationEvidenceRecord,
    CurationExtractionResultRecord,
    CurationReviewSession,
    CurationSubmissionRecord,
    CurationValidationSnapshot,
    DomainEnvelopeHistory,
    DomainEnvelopeModel,
    DomainEnvelopeObject,
    DomainEnvelopeProjectionIndex,
    DomainValidationFinding,
)
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    write_domain_envelope_checkpoint,
)
from src.lib.domain_packs.loader import load_domain_pack_metadata
from src.lib.domain_packs.registry import LoadedDomainPack
from src.models.sql.validation_history import ValidationBody, ValidationCheckpoint
from src.models.sql.database import Base
from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
from src.models.sql.pdf_document import PDFDocumentFile
from src.models.sql.pdf_processing_job import PdfProcessingJob
from src.models.sql.user import User
from src.schemas.curation_workspace import (
    CurationCandidateDraftUpdateRequest,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationDraftFieldChange,
    CurationEnvelopeFieldPatchRequest,
    CurationSessionStatus,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    DomainEnvelopeStatus,
    HistoryEventKind,
)
from tests.pdf_document_test_support import new_paper

pytestmark = pytest.mark.usefixtures("isolated_validation_history")


@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"



TEST_TABLES = [
    ValidationBody.__table__,
    ValidationCheckpoint.__table__,
    User.__table__,
    PDFDocument.__table__,
    PDFDocumentFile.__table__,
    PdfProcessingJob.__table__,
    DocumentReferenceLink.__table__,
    CurationReviewSession.__table__,
    CurationSessionAgentRevision.__table__,
    CurationExtractionResultRecord.__table__,
    DomainEnvelopeModel.__table__,
    DomainEnvelopeObject.__table__,
    DomainValidationFinding.__table__,
    DomainEnvelopeHistory.__table__,
    DomainEnvelopeProjectionIndex.__table__,
    CurationCandidate.__table__,
    CurationEvidenceRecord.__table__,
    CurationDraft.__table__,
    CurationSubmissionRecord.__table__,
    CurationValidationSnapshot.__table__,
    CurationActionLogEntry.__table__,
]


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    restored_defaults = []
    restored_indexes = []
    for table in TEST_TABLES:
        restored_indexes.append((table, set(table.indexes)))
        table.indexes.clear()
        for column in table.columns:
            restored_defaults.append((column, column.server_default))
            if table.name == "validation_checkpoints" and column.name == "created_at":
                continue
            if table.name.startswith("domain_") and column.name in {
                "created_at",
                "updated_at",
            }:
                continue
            column.server_default = None

    Base.metadata.create_all(bind=engine, tables=TEST_TABLES)
    session_local = sessionmaker(
        bind=engine,
        autocommit=False,
        autoflush=False,
        expire_on_commit=False,
    )
    session = session_local()

    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine, tables=TEST_TABLES)
        for table, indexes in restored_indexes:
            table.indexes.update(indexes)
        for column, server_default in restored_defaults:
            column.server_default = server_default


def _now() -> datetime:
    return datetime(2026, 5, 10, 12, 30, tzinfo=timezone.utc)


def _pack_text() -> str:
    return """
pack_id: fixture.curator_patch
display_name: Fixture Curator Patch Pack
version: 0.1.0
metadata_api_version: 1.0.0
status: active
object_definitions:
  - object_type: GeneAssertion
    display_name: Gene assertion
    fields:
      - field_path: gene.symbol
        field_type: string
        metadata:
          editable: true
          materializes_to_field_paths:
            - experiment.entity_assayed.symbol
      - field_path: experiment.entity_assayed.symbol
        field_type: string
        metadata:
          derived_from_field_path: gene.symbol
      - field_path: reference.reference_id
        field_type: integer
        metadata:
          editable: true
          materializes_to_field_paths:
            - experiment.single_reference.reference_id
      - field_path: experiment.single_reference.reference_id
        field_type: integer
        metadata:
          derived_from_field_path: reference.reference_id
      - field_path: protected_note
        field_type: string
        metadata:
          protected: true
""".strip()


def _loaded_pack(tmp_path: Path) -> LoadedDomainPack:
    pack_path = tmp_path / "fixture.curator_patch"
    pack_path.mkdir()
    metadata_path = pack_path / "domain_pack.yaml"
    metadata_path.write_text(_pack_text(), encoding="utf-8")
    metadata = load_domain_pack_metadata(metadata_path)
    return LoadedDomainPack(
        pack_id=metadata.pack_id,
        display_name=metadata.display_name,
        version=metadata.version,
        pack_path=pack_path,
        metadata_path=metadata_path,
        metadata=metadata,
    )


@pytest.fixture
def loaded_pack(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LoadedDomainPack:
    pack = _loaded_pack(tmp_path)
    monkeypatch.setattr(
        module,
        "resolve_curation_domain_pack_by_id",
        lambda pack_id: pack if pack_id == pack.pack_id else None,
    )
    monkeypatch.setattr(
        validation_module,
        "resolve_curation_domain_pack_by_id",
        lambda pack_id: pack if pack_id == pack.pack_id else None,
    )
    return pack


def _create_document(db_session) -> PDFDocument:
    now = _now()
    document = new_paper(
        id=uuid4(),
        user_id=1,
        filename="paper.pdf",
        title="Paper Title",
        file_path="/tmp/paper.pdf",
        file_hash="b" * 64,
        file_size=1024,
        page_count=2,
        upload_timestamp=now,
        last_accessed=now,
        status="processed",
    )
    db_session.add(document)
    db_session.commit()
    return document


def _create_session_with_envelope_projection(db_session, *, source_agent_key=None) -> tuple[CurationReviewSession, CurationCandidate]:
    now = _now()
    document = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="fixture_adapter",
        document_id=document.id,
        created_by_id="curator-1",
        session_version=1,
        total_candidates=1,
        pending_candidates=1,
        reviewed_candidates=0,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        tags=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session)
    db_session.flush()

    envelope = DomainEnvelope(
        envelope_id="env-1",
        domain_pack_id="fixture.curator_patch",
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                object_id="gene-1",
                payload={
                    "gene": {"symbol": "abc-1"},
                    "reference": {"reference_id": 101},
                    "experiment": {
                        "entity_assayed": {"symbol": "abc-1"},
                        "single_reference": {"reference_id": 101},
                    },
                    "protected_note": "do not edit",
                },
            )
        ],
    )
    source_id = None
    if source_agent_key is not None:
        envelope.metadata["source_agent_key"] = source_agent_key
        source_id = uuid4()
        db_session.add(CurationExtractionResultRecord(
            id=source_id, document_id=document.id, agent_key=source_agent_key,
            source_kind="chat", payload_json=envelope.model_dump(mode="json"),
            candidate_count=1, extraction_metadata={}, created_at=now,
        ))
        db_session.flush()
    checkpoint = write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=document.id,
            session_id=session.id,
            adapter_key="fixture_adapter",
            source_extraction_result_id=source_id,
        ),
    )
    assert checkpoint.revision == 1

    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="fixture_adapter",
        display_label="abc-1",
        envelope_id="env-1",
        object_id="gene-1",
        envelope_revision=1,
        normalized_payload={"gene": {"symbol": "abc-1"}},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        CurationDraft(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="fixture_adapter",
            version=1,
            title="abc-1",
            fields=[
                {
                    "field_key": "gene.symbol",
                    "label": "Gene symbol",
                    "value": "abc-1",
                    "seed_value": "abc-1",
                    "field_type": "string",
                    "group_key": "gene",
                    "group_label": "Gene",
                    "order": 0,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {
                        "source_field_path": "gene.symbol",
                        "materializes_to_field_paths": [
                            "experiment.entity_assayed.symbol"
                        ],
                    },
                },
                {
                    "field_key": "reference.reference_id",
                    "label": "Reference ID",
                    "value": 101,
                    "seed_value": 101,
                    "field_type": "integer",
                    "group_key": "reference",
                    "group_label": "Reference",
                    "order": 1,
                    "required": True,
                    "read_only": False,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {
                        "source_field_path": "reference.reference_id",
                        "materializes_to_field_paths": [
                            "experiment.single_reference.reference_id"
                        ],
                    },
                },
                {
                    "field_key": "experiment.single_reference.reference_id",
                    "label": "Experiment reference ID",
                    "value": 101,
                    "seed_value": 101,
                    "field_type": "integer",
                    "group_key": "experiment",
                    "group_label": "Experiment",
                    "order": 2,
                    "required": True,
                    "read_only": True,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {
                        "source_field_path": "experiment.single_reference.reference_id"
                    },
                },
                {
                    "field_key": "experiment.entity_assayed.symbol",
                    "label": "Entity assayed symbol",
                    "value": "abc-1",
                    "seed_value": "abc-1",
                    "field_type": "string",
                    "group_key": "experiment",
                    "group_label": "Experiment",
                    "order": 3,
                    "required": True,
                    "read_only": True,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {
                        "source_field_path": "experiment.entity_assayed.symbol"
                    },
                },
                {
                    "field_key": "protected_note",
                    "label": "Protected note",
                    "value": "do not edit",
                    "seed_value": "do not edit",
                    "field_type": "string",
                    "group_key": "notes",
                    "group_label": "Notes",
                    "order": 4,
                    "required": False,
                    "read_only": True,
                    "dirty": False,
                    "stale_validation": False,
                    "evidence_anchor_ids": [],
                    "metadata": {
                        "source_field_path": "protected_note",
                        "field_metadata": {
                            "protected": True,
                            "curator_action_note": "Written by the extraction agent; not editable.",
                        },
                    },
                }
            ],
            draft_metadata={},
            created_at=now,
            updated_at=now,
            last_saved_at=now,
        )
    )
    db_session.commit()
    return session, candidate


def _request(
    session_id: UUID,
    *,
    expected_revision: int = 1,
    before: object = "abc-1",
    value: object = "abc-2",
    field_path: str = "gene.symbol",
) -> CurationEnvelopeFieldPatchRequest:
    return CurationEnvelopeFieldPatchRequest(
        session_id=str(session_id),
        envelope_id="env-1",
        expected_revision=expected_revision,
        object_id="gene-1",
        field_path=field_path,
        before=before,
        value=value,
        reason="Curator correction.",
        patch_id=f"curator-field-patch:{uuid4().hex}",
    )


def test_patch_envelope_field_refreshes_projection_without_legacy_payload(
    db_session,
    loaded_pack,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    assert candidate.normalized_payload == {"gene": {"symbol": "abc-1"}}

    response = module.patch_envelope_field(
        db_session,
        session.id,
        _request(session.id),
        {"sub": "curator-1", "email": "curator@example.org"},
    )

    assert response.accepted is True
    assert response.previous_revision == 1
    assert response.envelope_revision == 2
    assert response.projection_ref.envelope_revision == 2
    updated, = response.candidates
    assert updated.projection_ref is not None
    assert updated.projection_ref.envelope_revision == 2
    assert updated.normalized_payload == {}
    assert updated.draft.fields[0].value == "abc-2"
    assert updated.draft.fields[0].seed_value == "abc-2"
    assert updated.draft.fields[0].dirty is False
    assert updated.draft.fields[0].stale_validation is True
    assert response.action_log_entry is not None
    assert response.action_log_entry.metadata["accepted"] is True

    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row.revision == 2
    assert envelope_row.envelope_json["extracted_objects"][0]["payload"]["gene"]["symbol"] == "abc-2"

    updated_candidate = db_session.get(CurationCandidate, candidate.id)
    assert updated_candidate.envelope_revision == 2
    assert updated_candidate.normalized_payload == {}

    history_events = db_session.scalars(
        select(DomainEnvelopeHistory).order_by(DomainEnvelopeHistory.event_index)
    ).all()
    assert [event.event_type for event in history_events] == [
        HistoryEventKind.FIELD_UPDATED,
        HistoryEventKind.CURATOR_FIELD_PATCH_ACCEPTED,
    ]


@pytest.mark.parametrize("path,before,value", [
    ("attributes.details.count", 1, "2"),
    ("attributes.details.count", 1, None),
    ("attributes.details.unknown", None, "extra"),
])
def test_profile_patch_service_rejects_before_checkpoint_or_projection_mutation(
    db_session, loaded_pack, monkeypatch, path, before, value,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    contract = GenericProfileContract.model_validate({
        "name": "Records", "semantic_class": "record", "fields": [
            {"key": "details", "value_schema": {"kind": "object", "fields": [
                {"key": "count", "required": True, "value_schema": {"kind": "integer"}},
            ]}},
        ],
    })
    receipt = AgentExecutionReceipt(
        agent_id=uuid4(), agent_key="ca_fixture", agent_revision_id=uuid4(),
        revision=1, fingerprint="sha256:" + "a" * 64,
        output_contract={
            "output_state": "structured_extraction", "output_mode": "profile_bound_generic",
            "generic_profile_ref": {"profile_id": uuid4(), "profile_revision_id": uuid4(),
                                    "revision": 1, "fingerprint": contract.fingerprint()},
        },
    )
    profile = ResolvedGenericProfile(receipt.output_contract.generic_profile_ref, contract)
    resolved = []

    def resolve_saved_profile(db, saved_receipt):
        assert db is db_session
        assert saved_receipt == receipt
        resolved.append(saved_receipt.agent_revision_id)
        return profile

    monkeypatch.setattr(module, "resolve_receipt_profile", resolve_saved_profile)
    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    payload = deepcopy(envelope_row.envelope_json)
    payload["extracted_objects"][0]["payload"]["attributes"] = {"details": {"count": 1}}
    payload["extracted_objects"][0]["metadata"]["generic_profile_ref"] = profile.receipt
    envelope_row.envelope_json = payload
    envelope_row.execution_receipt = receipt.model_dump(mode="json")
    envelope_row.agent_revision_id = receipt.agent_revision_id
    db_session.commit()
    original_draft = deepcopy(candidate.draft.fields)

    with pytest.raises(ProfileConformanceError):
        module.patch_envelope_field(
            db_session, session.id,
            _request(session.id, field_path=path, before=before, value=value),
            {"sub": "curator-1"},
        )

    assert resolved == [receipt.agent_revision_id]
    assert envelope_row.envelope_json == payload
    assert envelope_row.revision == 1
    assert candidate.envelope_revision == 1
    assert candidate.draft.fields == original_draft
    assert session.session_version == 1
    assert db_session.scalars(select(DomainEnvelopeHistory)).all() == []
    assert db_session.scalars(select(CurationActionLogEntry)).all() == []


def test_historical_custom_envelope_remains_editable_without_inventing_receipt(db_session, loaded_pack):
    session, _ = _create_session_with_envelope_projection(
        db_session, source_agent_key="ca_historical")
    row = db_session.get(DomainEnvelopeModel, "env-1")

    response = module.patch_envelope_field(
        db_session, session.id, _request(session.id), {"sub": "curator-1"},
    )
    assert response.accepted
    assert row.revision == 2
    assert row.envelope_json["extracted_objects"][0]["payload"]["gene"]["symbol"] == "abc-2"
    assert row.execution_receipt is None and row.agent_revision_id is None


@pytest.mark.parametrize("source_case", ["historical", "missing", "different_producer", "different_document"])
def test_first_historical_checkpoint_requires_matching_stored_source(db_session, loaded_pack, source_case):
    session, _ = _create_session_with_envelope_projection(db_session)
    source_id = uuid4()
    if source_case != "missing":
        db_session.add(CurationExtractionResultRecord(
            id=source_id, document_id=session.document_id,
            agent_key="ca_other" if source_case == "different_producer" else "ca_historical",
            source_kind="chat", payload_json={}, candidate_count=0,
            extraction_metadata={}, created_at=_now(),
        ))
        db_session.commit()
    old = db_session.get(DomainEnvelopeModel, "env-1")
    payload = deepcopy(old.envelope_json)
    payload["envelope_id"] = "historical-materialization"
    payload["metadata"]["source_agent_key"] = "ca_historical"
    request = DomainEnvelopeCheckpointRequest(
        project_key="agr", envelope=DomainEnvelope.model_validate(payload), expected_revision=0,
        document_id=uuid4() if source_case == "different_document" else session.document_id,
        session_id=session.id, adapter_key="fixture_adapter", source_extraction_result_id=source_id,
    )
    if source_case == "historical":
        result = write_domain_envelope_checkpoint(db_session, request)
        assert result.revision == 1
        row = db_session.get(DomainEnvelopeModel, payload["envelope_id"])
        assert row.execution_receipt is None and row.agent_revision_id is None
        assert row.source_extraction_result_id == str(source_id)
    else:
        with pytest.raises(ProfileIdentityError, match="requires its exact execution receipt"):
            write_domain_envelope_checkpoint(db_session, request)
        assert db_session.get(DomainEnvelopeModel, payload["envelope_id"]) is None


def test_patch_rejects_envelope_without_owning_session(db_session, loaded_pack):
    session, _candidate = _create_session_with_envelope_projection(db_session)
    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    envelope_row.source_extraction_result_id = str(uuid4())
    envelope_row.session_id = None
    db_session.flush()

    with pytest.raises(HTTPException) as exc:
        module.patch_envelope_field(
            db_session,
            session.id,
            _request(session.id),
            {"sub": "curator-1"},
        )

    # Reads as missing so another session's envelope is not revealed (ALL-1547).
    assert exc.value.status_code == 404
    assert exc.value.detail == "Domain envelope env-1 not found"


def _add_sibling_projection(db_session, candidate):
    sibling = CurationCandidate(
        id=uuid4(),
        session_id=candidate.session_id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=1,
        adapter_key="fixture_adapter",
        display_label="abc-1 duplicate projection",
        envelope_id="env-1",
        object_id="gene-1",
        envelope_revision=1,
        normalized_payload={"gene": {"symbol": "abc-1"}},
        candidate_metadata={},
        created_at=candidate.created_at,
        updated_at=candidate.updated_at,
    )
    sibling.draft = CurationDraft(
        id=uuid4(), adapter_key=candidate.adapter_key, version=1, fields=[],
        created_at=candidate.created_at, updated_at=candidate.updated_at,
    )
    db_session.add(sibling)
    db_session.flush()
    return sibling


def test_patch_refreshes_every_candidate_linked_to_owned_envelope(db_session, loaded_pack):
    session, candidate = _create_session_with_envelope_projection(db_session)
    sibling = _add_sibling_projection(db_session, candidate)

    response = module.patch_envelope_field(
        db_session,
        session.id,
        _request(session.id),
        {"sub": "curator-1"},
    )

    assert {row.candidate_id: row.updated_at for row in response.candidates} == {
        str(row.id): row.updated_at for row in (candidate, sibling)
    }
    assert response.envelope_revision == 2
    assert db_session.get(CurationCandidate, candidate.id).envelope_revision == 2
    assert db_session.get(CurationCandidate, sibling.id).envelope_revision == 2


def test_failure_after_checkpoint_rolls_back_envelope_projection_and_audit(
    db_session,
    loaded_pack,
    monkeypatch,
):
    session, candidate = _create_session_with_envelope_projection(db_session)

    monkeypatch.setattr(
        module,
        "build_envelope_field_patch_response",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("fault after checkpoint")
        ),
    )

    with pytest.raises(RuntimeError, match="fault after checkpoint"):
        module.patch_envelope_field(
            db_session,
            session.id,
            _request(session.id),
            {"sub": "curator-1", "email": "curator@example.org"},
        )

    db_session.rollback()
    db_session.expire_all()

    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row.revision == 1
    assert envelope_row.envelope_json["extracted_objects"][0]["payload"]["gene"]["symbol"] == (
        "abc-1"
    )
    assert db_session.get(CurationCandidate, candidate.id).envelope_revision == 1
    assert db_session.get(CurationReviewSession, session.id).session_version == 1
    assert db_session.scalars(select(CurationActionLogEntry)).all() == []


def test_envelope_mutation_flushes_without_committing_caller_session(
    db_session,
    loaded_pack,
    monkeypatch,
):
    session, _candidate = _create_session_with_envelope_projection(db_session)
    commit_calls = 0

    def _commit_spy():
        nonlocal commit_calls
        commit_calls += 1

    monkeypatch.setattr(db_session, "commit", _commit_spy)

    response = module.patch_envelope_field(
        db_session,
        session.id,
        _request(session.id),
        {"sub": "curator-1", "email": "curator@example.org"},
    )

    assert response.envelope_revision == 2
    assert commit_calls == 0
    db_session.rollback()


def test_update_candidate_draft_materializes_envelope_backed_payload(
    db_session,
    loaded_pack,
    monkeypatch,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    draft_id = str(candidate.draft.id)
    real_runtime_context = validation_module._validator_runtime_context_for_candidate
    captured_groups = []

    def _runtime_context(candidate, *, user_id, authenticated_groups=None):
        captured_groups.append(authenticated_groups)
        return real_runtime_context(
            candidate,
            user_id=user_id,
            authenticated_groups=authenticated_groups,
        )

    monkeypatch.setattr(module, "_validator_runtime_context_for_candidate", _runtime_context)

    response = module.update_candidate_draft(
        db_session,
        session.id,
        candidate.id,
        CurationCandidateDraftUpdateRequest(
            session_id=str(session.id),
            candidate_id=str(candidate.id),
            draft_id=draft_id,
            expected_version=1,
            field_changes=[
                CurationDraftFieldChange(
                    field_key="gene.symbol",
                    value="abc-3",
                )
            ],
            autosave=True,
        ),
        {
            "sub": "curator-1",
            "email": "curator@example.org",
            "cognito:groups": ["zfin-curators"],
        },
    )

    assert captured_groups == [["ZFIN"]]

    assert response.candidate.normalized_payload == {}
    assert response.candidate.projection_ref is not None
    assert response.candidate.projection_ref.envelope_revision == 2
    assert response.draft.fields[0].value == "abc-3"
    assert response.draft.fields[0].seed_value == "abc-3"
    assert response.draft.fields[0].dirty is False
    assert response.draft.fields[0].stale_validation is False

    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row.revision == 2
    assert envelope_row.envelope_json["extracted_objects"][0]["payload"]["gene"]["symbol"] == "abc-3"
    assert (
        envelope_row.envelope_json["extracted_objects"][0]["payload"]["experiment"][
            "entity_assayed"
        ]["symbol"]
        == "abc-3"
    )
    assert any(event["details"].get("reason") == "draft_materialization"
               for event in envelope_row.envelope_json["history"])


def test_update_candidate_draft_coerces_integer_and_materializes_projection(
    db_session,
    loaded_pack,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    draft_id = str(candidate.draft.id)

    response = module.update_candidate_draft(
        db_session,
        session.id,
        candidate.id,
        CurationCandidateDraftUpdateRequest(
            session_id=str(session.id),
            candidate_id=str(candidate.id),
            draft_id=draft_id,
            expected_version=1,
            field_changes=[
                CurationDraftFieldChange(
                    field_key="reference.reference_id",
                    value="202",
                )
            ],
            autosave=True,
        ),
        {"sub": "curator-1", "email": "curator@example.org"},
    )

    assert response.draft.fields[1].value == 202
    assert response.draft.fields[1].seed_value == 202
    assert response.draft.fields[2].value == 202
    assert response.draft.fields[2].seed_value == 202

    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    payload = envelope_row.envelope_json["extracted_objects"][0]["payload"]
    assert payload["reference"]["reference_id"] == 202
    assert payload["experiment"]["single_reference"]["reference_id"] == 202


def test_update_candidate_draft_rejects_non_integer_materialization_value(
    db_session,
    loaded_pack,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    draft_id = str(candidate.draft.id)

    with pytest.raises(HTTPException) as exc:
        module.update_candidate_draft(
            db_session,
            session.id,
            candidate.id,
            CurationCandidateDraftUpdateRequest(
                session_id=str(session.id),
                candidate_id=str(candidate.id),
                draft_id=draft_id,
                expected_version=1,
                field_changes=[
                    CurationDraftFieldChange(
                        field_key="reference.reference_id",
                        value="not-an-integer",
                    )
                ],
                autosave=True,
            ),
            {"sub": "curator-1", "email": "curator@example.org"},
        )

    assert exc.value.status_code == 422
    assert "must be an integer" in exc.value.detail


def test_update_candidate_draft_rejects_read_only_projection_field_mutation(
    db_session,
    loaded_pack,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    draft_id = str(candidate.draft.id)

    with pytest.raises(HTTPException) as exc:
        module.update_candidate_draft(
            db_session,
            session.id,
            candidate.id,
            CurationCandidateDraftUpdateRequest(
                session_id=str(session.id),
                candidate_id=str(candidate.id),
                draft_id=draft_id,
                expected_version=1,
                field_changes=[
                    CurationDraftFieldChange(
                        field_key="experiment.single_reference.reference_id",
                        value=202,
                    )
                ],
                autosave=True,
            ),
            {"sub": "curator-1", "email": "curator@example.org"},
        )

    assert exc.value.status_code == 400
    assert "not declared editable" in exc.value.detail


@pytest.mark.parametrize("value", ["curator rewrite", None, ""])
def test_update_candidate_draft_rejects_protected_field_before_any_write(
    db_session,
    loaded_pack,
    value,
):
    session, candidate = _create_session_with_envelope_projection(db_session)
    draft_id = str(candidate.draft.id)

    with pytest.raises(HTTPException) as exc:
        module.update_candidate_draft(
            db_session,
            session.id,
            candidate.id,
            CurationCandidateDraftUpdateRequest(
                session_id=str(session.id),
                candidate_id=str(candidate.id),
                draft_id=draft_id,
                expected_version=1,
                field_changes=[
                    CurationDraftFieldChange(field_key="protected_note", value=value)
                ],
                autosave=True,
            ),
            {"sub": "curator-1", "email": "curator@example.org"},
        )

    assert exc.value.status_code == 400
    assert exc.value.detail == (
        "Draft field protected_note is protected: "
        "Written by the extraction agent; not editable."
    )
    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row.revision == 1
    assert envelope_row.envelope_json["extracted_objects"][0]["payload"]["protected_note"] == (
        "do not edit"
    )


def test_update_candidate_draft_allows_protected_field_revert_to_seed(
    db_session,
    loaded_pack,
):
    session, candidate = _create_session_with_envelope_projection(db_session)

    response = module.update_candidate_draft(
        db_session,
        session.id,
        candidate.id,
        CurationCandidateDraftUpdateRequest(
            session_id=str(session.id),
            candidate_id=str(candidate.id),
            draft_id=str(candidate.draft.id),
            expected_version=1,
            field_changes=[
                CurationDraftFieldChange(field_key="protected_note", revert_to_seed=True)
            ],
            autosave=True,
        ),
        {"sub": "curator-1", "email": "curator@example.org"},
    )

    assert response.action_log_entry is None
    assert response.draft.fields[4].value == "do not edit"


def test_patch_envelope_field_rejects_stale_revision_without_checkpoint(
    db_session,
    loaded_pack,
):
    session, _candidate = _create_session_with_envelope_projection(db_session)

    with pytest.raises(HTTPException) as exc:
        module.patch_envelope_field(
            db_session,
            session.id,
            _request(session.id, expected_revision=2),
            {"sub": "curator-1"},
        )

    assert exc.value.status_code == 409
    assert db_session.get(DomainEnvelopeModel, "env-1").revision == 1
    assert db_session.scalars(select(DomainEnvelopeHistory)).all() == []


def test_patch_envelope_field_rejects_before_mismatch_and_records_history(
    db_session,
    loaded_pack,
):
    session, _candidate = _create_session_with_envelope_projection(db_session)

    with pytest.raises(HTTPException) as exc:
        module.patch_envelope_field(
            db_session,
            session.id,
            _request(session.id, before="stale"),
            {"sub": "curator-1"},
        )

    assert exc.value.status_code == 409
    envelope_row = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row.revision == 2
    assert envelope_row.envelope_json["extracted_objects"][0]["payload"]["gene"]["symbol"] == "abc-1"
    history_events = db_session.scalars(select(DomainEnvelopeHistory)).all()
    assert [event.event_type for event in history_events] == [
        HistoryEventKind.CURATOR_FIELD_PATCH_REJECTED
    ]
    action_log = db_session.scalars(select(CurationActionLogEntry)).one()
    assert action_log.action_metadata["accepted"] is False
    assert "before does not match" in action_log.action_metadata["errors"][0]


@pytest.mark.parametrize("reason,status_code", [("source_projection_invalid", 500),
                                                ("curator_revalidation_required", 409)])
def test_checkpoint_patch_maps_a_review_stop_by_reason(monkeypatch, reason, status_code):
    """ALL-1518: an integrity stop on a curator edit is the system error, not a conflict to refresh."""
    from types import SimpleNamespace
    from src.lib.validation_review.admission import REVIEW_SYSTEM_ERROR_DETAIL, ReviewStopped

    def stop(db, request):
        raise ReviewStopped(reason)

    monkeypatch.setattr(module, "write_domain_envelope_checkpoint", stop)
    row = SimpleNamespace(project_key="fixture", document_id=uuid4(), session_id=None, flow_run_id=None,
                          object_model_ref_json={}, model_field_ref_json={})
    envelope = DomainEnvelope(envelope_id="fixture-envelope", domain_pack_id="fixture")
    with pytest.raises(HTTPException) as raised:
        module._checkpoint_patch_result(None, envelope_row=row, patched_envelope=envelope, expected_revision=1)
    assert raised.value.status_code == status_code
    from src.lib.validation_review.admission import CURATOR_REVALIDATION_WORDING
    assert raised.value.detail == (REVIEW_SYSTEM_ERROR_DETAIL if status_code == 500 else CURATOR_REVALIDATION_WORDING)


@pytest.mark.parametrize(
    "envelope_id, object_id, field_path, status, detail",
    [
        ("missing", "gene-1", "gene.symbol", 404, "Domain envelope not found"),
        ("env-1", "missing", "gene.symbol", 404, "Review object not found"),
        ("env-1", "gene-1", "gene..symbol", 422, "Invalid vocabulary field path"),
        ("env-1", "gene-1", "gene.symbol", 422, "Domain pack unavailable for vocabulary lookup"),
    ],
)
def test_cv_options_releases_read_on_error(
    db_session, monkeypatch, envelope_id, object_id, field_path, status, detail,
):
    from src.lib.curation_workspace import cv_lookup_service as cv

    session, _ = _create_session_with_envelope_projection(db_session)
    monkeypatch.setattr(cv, "resolve_curation_domain_pack_by_id", lambda _: None)
    db_session.begin()  # Even invalid paths must release an existing request read.
    with pytest.raises(HTTPException) as error:
        cv.get_cv_options(db_session, session.id, envelope_id, object_id, field_path)
    assert db_session.in_transaction() is False
    assert (error.value.status_code, error.value.detail) == (status, detail)


@pytest.mark.parametrize("requested_id, hidden_id", [("gene-1", "pending-1"), ("pending-1", "gene-1")])
@pytest.mark.parametrize("retired", [False, True])
def test_cv_options_rejects_hidden_sibling_across_aliases(db_session, requested_id, hidden_id, retired):
    from src.lib.curation_workspace import cv_lookup_service as cv
    from src.lib.curation_workspace.workspace_layout import LAYOUT_HIDDEN_WRITE_ERROR_DETAIL

    session, candidate = _create_session_with_envelope_projection(db_session)
    row = db_session.get(DomainEnvelopeModel, "env-1")
    payload = deepcopy(row.envelope_json)
    payload["extracted_objects"][0]["pending_ref_id"] = "pending-1"
    row.envelope_json = payload
    candidate.object_id = requested_id
    sibling = _add_sibling_projection(db_session, candidate)
    sibling.object_id = hidden_id
    sibling.candidate_metadata = {"layout_hidden": True, "record_retired": retired}
    db_session.commit()
    db_session.expire_all()

    with pytest.raises(HTTPException) as error:
        cv.get_cv_options(db_session, session.id, "env-1", requested_id, "gene.symbol")
    assert db_session.in_transaction() is False
    assert (error.value.status_code, error.value.detail) == (409, LAYOUT_HIDDEN_WRITE_ERROR_DETAIL)


def test_picker_saves_authoritative_identity_and_mirror_in_one_checkpoint(db_session, loaded_pack, monkeypatch):
    from src.lib.curation_workspace import cv_lookup_service as cv
    from src.lib.curation_workspace.adapter_registry import CurationAdapterRegistry
    from src.lib.domain_packs.materialization import (
        DomainPackMetadataReviewRowMaterializer, materialize_persisted_envelope_review_rows,
    )
    from src.lib.domain_packs.resolvable_values import CURATOR_OVERRIDE_METADATA_KEY
    from src.schemas.domain_pack_metadata import DomainPackFieldDefinition

    session, candidate = _create_session_with_envelope_projection(db_session)
    metadata = loaded_pack.metadata
    metadata.object_definitions[0].fields.extend([
        DomainPackFieldDefinition(field_path="gene", field_type="object",
                                  metadata={"display": {"mention": "mention", "label": "symbol",
                                                        "validated": ["catalogue_id"]}}),
        DomainPackFieldDefinition(field_path="gene.catalogue_id", field_type="integer", metadata={"editable": True}),
    ])
    metadata.metadata["validator_bindings"] = {"active": [{
        "binding_id": "symbol_lookup",
        "validator_agent": {"package_id": "fixture", "agent_id": "catalogue"},
        "applies_to": {"object_types": ["GeneAssertion"], "field_paths": ["gene.symbol"]},
        "input_fields": {"list": {"source": "literal", "value": "symbols"}},
        "expected_result_fields": {"name": "gene.symbol", "internal_id": "gene.catalogue_id"},
    }]}
    calls = []
    rows = [{"label": "abc-2", "name": "abc-2", "internal_id": 42}]

    def read(scope, timeout):
        calls.append((scope, db_session.in_transaction()))
        return rows.copy()

    adapters = CurationAdapterRegistry()
    adapters.register_cv_provider("fixture", "catalogue", read)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "resolve_curation_domain_pack_by_id", lambda _: loaded_pack)
    monkeypatch.setattr("src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
                        lambda _: loaded_pack)
    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setenv("WORKSPACE_CV_CACHE_TTL_SECONDS", "300")
    actor = {"sub": "curator-1", "email": "curator@example.org"}
    review = materialize_persisted_envelope_review_rows(
        db_session, "env-1", materializer=DomainPackMetadataReviewRowMaterializer(metadata),
    )
    assert review.rows[0].metadata["cv_picker_paths"] == ["gene"]
    assert not calls
    args = (db_session, session.id, "env-1", "gene-1", "gene.symbol")
    options = cv.get_cv_options(*args)
    assert calls == [({"list": "symbols"}, False)]
    assert db_session.in_transaction() is False
    assert options.envelope_revision == 1
    assert options.current_candidate_key is None
    assert cv.get_cv_options(*args) == options
    assert db_session.in_transaction() is False
    assert len(calls) == 1
    key = options.options[0].candidate_key
    request = CurationEnvelopeFieldPatchRequest(
        session_id=str(session.id), envelope_id="env-1", object_id="gene-1",
        expected_revision=1, operation="replace_identity", field_path="gene.symbol", candidate_key=key,
    )
    with pytest.raises(ValueError, match="candidate_key"):
        CurationEnvelopeFieldPatchRequest.model_validate({**request.model_dump(), "value": {"catalogue_id": 1}})
    for path in ("gene", "gene.symbol", "gene.catalogue_id"):
        with pytest.raises(HTTPException) as error:
            module.patch_envelope_field(db_session, session.id, _request(session.id, field_path=path), actor)
        assert error.value.status_code == 422
    with pytest.raises(HTTPException) as error:
        module.update_candidate_draft(db_session, session.id, candidate.id, CurationCandidateDraftUpdateRequest(
            session_id=str(session.id), candidate_id=str(candidate.id), draft_id=str(candidate.draft.id),
            field_changes=[CurationDraftFieldChange(field_key="gene.symbol", value="forged")],
        ), actor)
    assert error.value.status_code == 422
    rows[0]["internal_id"] = 43
    with pytest.raises(HTTPException) as error:
        module.patch_envelope_field(db_session, session.id, request, actor)
    assert error.value.status_code == 422
    assert db_session.get(DomainEnvelopeModel, "env-1").revision == 1
    rows[0]["internal_id"] = 42
    save_tx = db_session.get_transaction()
    response = module.patch_envelope_field(db_session, session.id, request, actor)
    assert calls[1:] == [({"list": "symbols"}, True), ({"list": "symbols"}, True)]
    assert db_session.get_transaction() is save_tx
    assert response.envelope_revision == 2
    assert response.value == {"symbol": "abc-2", "catalogue_id": 42}
    assert response.candidates[0].draft.fields[0].value == "abc-2"
    db_session.commit()
    refreshed_options = cv.get_cv_options(*args)
    assert db_session.in_transaction() is False
    assert len(calls) == 3
    assert refreshed_options.envelope_revision == 2
    assert refreshed_options.current_candidate_key == key
    # A retired/mismatched canonical ID never falls back to matching by label.
    rows[0]["internal_id"] = 999
    monkeypatch.setattr(cv, "_cache", {})
    retired_options = cv.get_cv_options(*args)
    assert db_session.in_transaction() is False
    assert calls[3:] == [({"list": "symbols"}, False)]
    assert retired_options.current_candidate_key is None
    rows[0]["internal_id"] = 42
    monkeypatch.setattr(cv, "_cache", {})
    stored = db_session.get(DomainEnvelopeModel, "env-1").envelope_json
    obj = stored["extracted_objects"][0]
    assert obj["payload"]["experiment"]["entity_assayed"]["symbol"] == "abc-2"
    assert obj["payload"]["gene"]["curator_override"]["selected_from"] == key
    audit, = obj["metadata"][CURATOR_OVERRIDE_METADATA_KEY]
    assert audit["identity"] == response.value
    assert audit["previous"]["symbol"] == "abc-1"
    assert audit["verified_on_server"] is True
    assert stored["history"][-1]["details"]["patch_id"] == audit["patch_id"]
    assert stored["history"][-1]["details"]["after"] == response.value
    with pytest.raises(HTTPException) as error:
        module.patch_envelope_field(db_session, session.id, request, actor)
    assert error.value.status_code == 409
    assert len(calls) == 4


def test_static_picker_cache_expires_per_scope_and_never_masks_read_errors(monkeypatch):
    from src.lib.curation_workspace import cv_lookup_service as cv

    monkeypatch.setattr(cv, "_cache", {})
    monkeypatch.setenv("WORKSPACE_CV_CACHE_TTL_SECONDS", "5")
    monkeypatch.setenv("WORKSPACE_CV_QUERY_TIMEOUT_SECONDS", "17")
    now = 0
    monkeypatch.setattr(cv, "monotonic", lambda: now)
    calls = []

    def provider(scope, timeout):
        assert timeout == 17
        calls.append(scope)
        if now >= 5:
            raise RuntimeError("catalogue unavailable")
        return [scope]

    for now in (0, 4):
        for scope in ({"subset": ["one", "two"]}, {"subset": "three"}):
            assert cv._rows(provider, scope, fresh=False) == [scope]
    assert len(calls) == 2
    now = 5
    with pytest.raises(RuntimeError, match="catalogue unavailable"):
        cv._rows(provider, {"subset": "three"}, fresh=False)


def test_cv_options_presentation_follows_registered_provider_when_two_packages_share_adapter_key(
    db_session, loaded_pack, monkeypatch
):
    from copy import deepcopy
    from types import SimpleNamespace

    from src.lib.curation_workspace import cv_lookup_service as cv
    from src.lib.curation_workspace.adapter_registry import CurationAdapterRegistry
    from src.schemas.curation_workspace import CurationCVOptionPresentation
    from src.schemas.domain_pack_metadata import DomainPackFieldDefinition

    def _pack_for(pack_id: str, package_id: str):
        metadata = deepcopy(loaded_pack.metadata).model_copy(update={"pack_id": pack_id})
        metadata.object_definitions[0].fields.extend([
            DomainPackFieldDefinition(
                field_path="gene",
                field_type="object",
                metadata={"display": {"mention": "mention", "label": "symbol", "validated": ["catalogue_id"]}},
            ),
            DomainPackFieldDefinition(field_path="gene.catalogue_id", field_type="integer", metadata={"editable": True}),
        ])
        metadata.metadata["validator_bindings"] = {
            "active": [
                {
                    "binding_id": f"{package_id}_symbol_lookup",
                    "validator_agent": {"package_id": package_id, "agent_id": "catalogue"},
                    "applies_to": {"object_types": ["GeneAssertion"], "field_paths": ["gene.symbol"]},
                    "input_fields": {"list": {"source": "literal", "value": "symbols"}},
                    "expected_result_fields": {"name": "gene.symbol", "internal_id": "gene.catalogue_id"},
                }
            ]
        }
        return SimpleNamespace(pack_id=pack_id, metadata=metadata)

    # Both packages register sessions with the same adapter_key ("gene") to prove
    # presentation metadata comes from the registered (package_id, agent_id) provider,
    # never from the shared adapter_key name.
    alliance_like_pack = _pack_for("pkg.alpha.gene", "pkg.alpha")
    third_party_pack = _pack_for("pkg.beta.gene", "pkg.beta")
    packs_by_id = {
        alliance_like_pack.pack_id: alliance_like_pack,
        third_party_pack.pack_id: third_party_pack,
    }

    session_a, candidate_a = _create_session_with_envelope_projection(db_session)
    session_a.adapter_key = "gene"
    candidate_a.adapter_key = "gene"
    envelope_row_a = db_session.get(DomainEnvelopeModel, "env-1")
    assert envelope_row_a is not None
    envelope_row_a.adapter_key = "gene"
    envelope_row_a.envelope_json = {**envelope_row_a.envelope_json, "domain_pack_id": alliance_like_pack.pack_id}
    db_session.commit()

    now = _now()
    session_b = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="gene",
        document_id=session_a.document_id,
        created_by_id="curator-1",
        session_version=1,
        total_candidates=1,
        pending_candidates=1,
        reviewed_candidates=0,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        tags=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session_b)
    db_session.flush()
    envelope_b = DomainEnvelope(
        envelope_id="env-beta",
        domain_pack_id=third_party_pack.pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="gene-beta-1",
                object_type="GeneAssertion",
                payload={"gene": {"symbol": "beta-1"}},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="third_party",
            envelope=envelope_b,
            expected_revision=0,
            document_id=session_a.document_id,
            session_id=session_b.id,
            adapter_key="gene",
        ),
    )
    db_session.add(
        CurationCandidate(
            id=uuid4(),
            session_id=session_b.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="gene",
            display_label="beta-1",
            envelope_id="env-beta",
            object_id="gene-beta-1",
            envelope_revision=1,
            normalized_payload={"gene": {"symbol": "beta-1"}},
            candidate_metadata={},
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    alpha_presentation = CurationCVOptionPresentation(
        primary_label_field="display_name",
        identifier_field="abbreviation",
        description_list_field="species",
        search_fields=["display_name", "abbreviation", "species"],
    )

    def alpha_provider(scope, timeout):
        return [
            {
                "label": "ORG_A",
                "name": "ORG_A",
                "abbreviation": "ORG_A",
                "display_name": "Model Organism Database A",
                "species": ["Species alpha (NCBITaxon:1)"],
                "internal_id": 10,
            }
        ]

    def beta_provider(scope, timeout):
        return [
            {
                "label": "Supplier Label Beta",
                "name": "Supplier Label Beta",
                "display_name": "Should Not Override Supplier Label",
                "internal_id": 20,
            }
        ]

    adapters = CurationAdapterRegistry()
    adapters.register_cv_provider(
        "pkg.alpha",
        "catalogue",
        alpha_provider,
        option_presentation=alpha_presentation,
        scope_label_resolver=lambda scope: f"Allowed values for {scope['list']}",
    )
    adapters.register_cv_provider("pkg.beta", "catalogue", beta_provider)

    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "resolve_curation_domain_pack_by_id", lambda pack_id: packs_by_id.get(pack_id))
    monkeypatch.setattr(cv, "_cache", {})

    alpha_response = cv.get_cv_options(db_session, session_a.id, "env-1", "gene-1", "gene.symbol")
    beta_response = cv.get_cv_options(db_session, session_b.id, "env-beta", "gene-beta-1", "gene.symbol")

    assert alpha_response.option_presentation == alpha_presentation
    assert alpha_response.scope_label == "Allowed values for symbols"
    assert alpha_response.options[0].label == "ORG_A"
    assert beta_response.option_presentation is None
    assert beta_response.scope_label is None
    assert beta_response.options[0].label == "Supplier Label Beta"


def test_cv_option_presentation_rejects_opaque_and_blank_keys_without_mutating_registry():
    from pydantic import ValidationError

    from src.lib.curation_workspace.adapter_registry import CurationAdapterRegistry
    from src.schemas.curation_workspace import CurationCVOptionPresentation

    for invalid_kwargs in (
        {"primary_label_field": "candidate_key"},
        {"identifier_field": "internal_id"},
        {"description_field": "   "},
        {"subtitle_field": "internal_id"},
        {"search_fields": ["term_name", "candidate_key"]},
        {"search_fields": ["  "]},
    ):
        with pytest.raises(ValidationError):
            CurationCVOptionPresentation(**invalid_kwargs)

    registry = CurationAdapterRegistry()
    with pytest.raises(ValidationError):
        registry.register_cv_provider(
            "pkg.invalid",
            "catalogue",
            lambda scope, timeout: [],
            option_presentation={"primary_label_field": "internal_id"},
        )
    assert registry.get_cv_provider("pkg.invalid", "catalogue") is None
    assert registry.get_cv_provider_option_presentation("pkg.invalid", "catalogue") is None
    assert registry.get_cv_provider_scope_label_resolver("pkg.invalid", "catalogue") is None

    with pytest.raises(ValueError, match="scope_label_resolver must be callable"):
        registry.register_cv_provider(
            "pkg.invalid",
            "catalogue",
            lambda scope, timeout: [],
            scope_label_resolver="not-callable",  # type: ignore[arg-type]
        )
    assert registry.get_cv_provider("pkg.invalid", "catalogue") is None
    assert registry.get_cv_provider_scope_label_resolver("pkg.invalid", "catalogue") is None
