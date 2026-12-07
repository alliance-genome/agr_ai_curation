"""End-to-end submission workflow coverage for the curation workspace substrate."""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
from collections.abc import Mapping
from pathlib import Path
from uuid import UUID, uuid4

import pytest
import yaml
from tests.pdf_document_test_support import new_paper
from fastapi.testclient import TestClient

from conftest import MOCK_USERS


REPO_ROOT = Path(__file__).resolve().parents[3]
ALLIANCE_PYTHON_SRC = REPO_ROOT / "packages" / "alliance" / "python" / "src"
if str(ALLIANCE_PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PYTHON_SRC))

FORBIDDEN_LEGACY_SEMANTIC_KEYS = {
    "items",
    "annotations",
    "genes",
    "alleles",
    "diseases",
    "chemicals",
    "phenotypes",
    "CurationPrepCandidate",
    "NormalizedCandidate",
    "normalized_payload",
    "annotation_drafts",
}


def _hash(char: str) -> str:
    return char * 64


def _patch_submission_transport_adapter(monkeypatch, adapter_factory):
    from src.lib.curation_workspace import session_service, session_submission_service

    # The public facade re-exports functions owned by session_submission_service.
    # Patch the owning module deliberately so endpoint tests still exercise the
    # real facade import path.
    assert session_service.execute_submission is session_submission_service.execute_submission
    assert session_service.retry_submission is session_submission_service.retry_submission
    monkeypatch.setattr(
        session_submission_service,
        "_resolve_submission_transport_adapter",
        adapter_factory,
    )


def _fixture_yaml(*parts: str) -> dict:
    fixture_path = REPO_ROOT / "backend" / "tests" / "fixtures" / "domain_packs"
    for part in parts:
        fixture_path /= part
    return yaml.safe_load(fixture_path.read_text(encoding="utf-8"))


def _iter_mapping_keys(value):
    if isinstance(value, Mapping):
        yield from value.keys()
        for child in value.values():
            yield from _iter_mapping_keys(child)
    elif isinstance(value, list):
        for child in value:
            yield from _iter_mapping_keys(child)


def _retag_envelope(envelope, *, envelope_id: str):
    metadata = dict(envelope.metadata or {})
    metadata["semantic_source"] = "domain_envelope.extracted_objects"
    return envelope.model_copy(
        update={"envelope_id": envelope_id + "-" + uuid4().hex, "metadata": metadata}
    )


def _alliance_gate_case(case_key: str):
    if case_key == "gene":
        from agr_ai_curation_alliance.domain_packs import load_alliance_domain_pack_registry
        from agr_ai_curation_alliance.domain_packs.gene import (
            GENE_DOMAIN_PACK_ID,
            GENE_MENTION_EVIDENCE_OBJECT_TYPE,
            GENE_VALIDATED_REFERENCE_EXPORT_TARGET_KEY,
        )
        from src.lib.domain_packs.loader import load_domain_fixture_pack
        from src.lib.domain_packs.resolvable_values import resolved_value

        registry = load_alliance_domain_pack_registry()
        fixture_ref = registry.get_fixture_pack_ref(GENE_DOMAIN_PACK_ID, "daf16_builder_pending")
        envelope = load_domain_fixture_pack(
            registry.get_pack(GENE_DOMAIN_PACK_ID).metadata_path.parent / fixture_ref.path
        ).fixtures[0].envelope
        # The builder's daf-16 envelope after the gene validator wrote its identity back.
        domain_object = envelope.extracted_objects[0]
        validated_payload = {
            **domain_object.payload,
            **resolved_value(
                domain_object.payload["mention"],
                {
                    "primary_external_id": "WB:WBGene00000912",
                    "gene_symbol": "daf-16",
                    "taxon": "NCBITaxon:6239",
                },
            ),
        }
        envelope = envelope.model_copy(
            update={
                "extracted_objects": [
                    domain_object.model_copy(update={"payload": validated_payload})
                ]
            }
        )
        return {
            "adapter_key": "gene",
            "envelope": _retag_envelope(
                envelope,
                envelope_id="gene-alliance-e2e-envelope",
            ),
            "target_key": GENE_VALIDATED_REFERENCE_EXPORT_TARGET_KEY,
            "target_object_type": GENE_MENTION_EVIDENCE_OBJECT_TYPE,
            # The gene builder materializes an in_development object (as in production),
            # so curation-screen export stays blocked on its definition state.
            "expected_ready": False,
            "expected_blocker_codes": {"domain_envelope.definition_state_blocked"},
            "expected_blocker_messages": {
                "Domain envelope object definition is not stable for export.",
            },
        }

    elif case_key == "gene_expression":
        from agr_ai_curation_alliance.domain_packs.gene_expression import (
            GENE_EXPRESSION_OBJECT_TYPE,
            GENE_EXPRESSION_TARGET_KEY,
        )

        return {
            "adapter_key": "gene_expression",
            "envelope": _retag_envelope(
                _tmem67_gene_expression_envelope(
                    envelope_id="gene-expression-alliance-e2e-envelope"
                ),
                envelope_id="gene-expression-alliance-e2e-envelope",
            ),
            "target_key": GENE_EXPRESSION_TARGET_KEY,
            "target_object_type": GENE_EXPRESSION_OBJECT_TYPE,
            "expected_ready": True,
        }

    elif case_key == "allele":
        from agr_ai_curation_alliance.domain_packs.allele import (
            ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
        )
        from src.lib.domain_packs.loader import load_domain_fixture_pack

        # The allele pack's declared fixture: a pending, unvalidated allele association.
        envelope = load_domain_fixture_pack(
            REPO_ROOT / "packages" / "alliance" / "domain_packs" / "allele" / "fixtures" / "tool_verified.yaml"
        ).fixtures[0].envelope
        return {
            "adapter_key": "allele",
            "envelope": _retag_envelope(
                envelope,
                envelope_id="allele-alliance-e2e-envelope",
            ),
            "target_key": ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
            "target_object_type": "AllelePaperEvidenceAssociation",
            "expected_ready": False,
            "expected_blocker_codes": {
                "domain_envelope.definition_state_blocked",
                "domain_envelope.export_behavior_blocked",
                "alliance.allele.write_blocked",
            },
        }

    elif case_key == "disease":
        from agr_ai_curation_alliance.domain_packs.disease import (
            DISEASE_EXPORT_TARGET_ID,
            DISEASE_OBJECT_TYPE,
        )
        from src.lib.domain_packs.loader import load_domain_fixture_pack

        # The disease pack's declared fixture: a pending, unvalidated disease annotation.
        envelope = load_domain_fixture_pack(
            REPO_ROOT / "packages" / "alliance" / "domain_packs" / "disease" / "fixtures" / "tool_verified.yaml"
        ).fixtures[0].envelope
        return {
            "adapter_key": "disease",
            "envelope": _retag_envelope(
                envelope,
                envelope_id="disease-alliance-e2e-envelope",
            ),
            "target_key": DISEASE_EXPORT_TARGET_ID,
            "target_object_type": DISEASE_OBJECT_TYPE,
            "expected_ready": False,
            "expected_blocker_codes": {
                "domain_envelope.definition_state_blocked",
                "domain_envelope.export_behavior_blocked",
            },
        }

    elif case_key == "phenotype":
        from agr_ai_curation_alliance.domain_packs.phenotype import (
            PHENOTYPE_EXPORT_TARGET_ID,
            PHENOTYPE_OBJECT_TYPE,
        )
        from src.schemas.domain_envelope import DomainEnvelope

        # A pending, unvalidated phenotype annotation with its term and subject.
        envelope = DomainEnvelope.model_validate(
            _fixture_yaml("phenotype", "tool_verified_pending_envelope.yaml")["envelope"]
        )
        return {
            "adapter_key": "phenotype",
            "envelope": _retag_envelope(
                envelope,
                envelope_id="phenotype-alliance-e2e-envelope",
            ),
            "target_key": PHENOTYPE_EXPORT_TARGET_ID,
            "target_object_type": PHENOTYPE_OBJECT_TYPE,
            "expected_ready": False,
            "expected_blocker_codes": {
                "domain_envelope.pack_export_policy_blocked",
                "domain_envelope.definition_state_blocked",
                "domain_envelope.export_behavior_blocked",
            },
        }

    raise AssertionError(f"Unhandled domain-envelope gate case: {case_key}")


def _tmem67_gene_expression_envelope(*, envelope_id: str):
    from agr_ai_curation_alliance.domain_packs.gene_expression import (
        gene_expression_extraction_output_to_pending_envelope,
    )

    raw_fixture = _fixture_yaml(
        "gene_expression",
        "tmem67_gene_expression_output.yaml",
    )
    context = raw_fixture["envelope_context"]
    envelope = gene_expression_extraction_output_to_pending_envelope(
        raw_fixture["output"],
        envelope_id=envelope_id,
        document_id=context["document_id"],
        produced_by=context["produced_by"],
        produced_at=context["produced_at"],
    )
    return envelope


def _with_tmem67_validator_results(envelope):
    """The extracted values as their validators resolve them (ALL-1283).

    The extractor stages every value as paper wording (extraction never searches);
    export needs each one resolved, as the data-provider, gene, reference,
    vocabulary and ontology validators do in a real run.
    """

    from src.lib.domain_packs.resolvable_values import mark_resolved

    annotation = envelope.extracted_objects[0]
    payload = copy.deepcopy(annotation.payload)
    experiment = payload["expression_experiment"]
    resolved = [
        (payload["data_provider"], {"abbreviation": "MGI"}),
        (payload["relation"], {"name": "is_expressed_in", "vocabulary": "Expression Relation", "id": 200000200}),
        (
            experiment["expression_assay_used"],
            {"curie": "MMO:0000655", "name": "reverse transcription polymerase chain reaction assay"},
        ),
        (
            payload["expression_pattern"]["where_expressed"]["anatomical_structure"],
            {"curie": "EMAPA:17373", "name": "metanephros"},
        ),
        (payload["expression_annotation_subject"], {"primary_external_id": "MGI:1923928", "gene_symbol": "Tmem67"}),
        (experiment["entity_assayed"], {"primary_external_id": "MGI:1923928", "gene_symbol": "Tmem67"}),
        (payload["single_reference"], {"reference_id": 203506, "curie": "AGRKB:101000000232912",
                                         "title": "Synthetic reference title for submission testing"}),
        (experiment["single_reference"], {"reference_id": 203506}),
        (
            payload["expression_pattern"]["where_expressed"]["anatomical_structure_uberon_terms"][0],
            {"curie": "UBERON:0001008", "name": "renal system"},
        ),
        (
            payload["expression_pattern"]["when_expressed"]["developmental_stage_start"],
            {"curie": "FIXTURE_STAGE:00026", "name": "TS26"},
        ),
    ]
    for value, identity in resolved:
        mark_resolved(value, identity, explanation="Fixture validator result.")
    # The stage validator also fills the stage name from the resolved term.
    payload["when_expressed_stage_name"] = "TS26"
    return envelope.model_copy(
        update={"extracted_objects": [annotation.model_copy(update={"payload": payload})]}
    )


def _tmem67_missing_where_statement_envelope(*, envelope_id: str):
    from agr_ai_curation_alliance.domain_packs.gene_expression import (
        GENE_EXPRESSION_OBJECT_TYPE,
    )

    envelope = _tmem67_gene_expression_envelope(envelope_id=envelope_id)
    objects = []
    for domain_object in envelope.extracted_objects:
        if domain_object.object_type != GENE_EXPRESSION_OBJECT_TYPE:
            objects.append(domain_object)
            continue
        payload = dict(domain_object.payload)
        payload.pop("where_expressed_statement", None)
        objects.append(domain_object.model_copy(update={"payload": payload}))
    return envelope.model_copy(update={"extracted_objects": objects, "validation_findings": []})


def _domain_envelope_extraction_record(
    submission_e2e_context,
    *,
    envelope,
    adapter_key: str,
    case_key: str,
):
    from src.schemas.curation_workspace import (
        CurationExtractionResultRecord,
        CurationExtractionSourceKind,
    )

    return CurationExtractionResultRecord.model_validate(
        {
            "extraction_result_id": f"extract-{case_key}",
            "document_id": submission_e2e_context["document_id"],
            "adapter_key": adapter_key,
            "agent_key": f"{adapter_key}_extractor",
            "source_kind": CurationExtractionSourceKind.CHAT,
            "origin_session_id": f"chat-session-{case_key}",
            "trace_id": f"trace-{case_key}",
            "flow_run_id": f"flow-{case_key}",
            "user_id": submission_e2e_context["current_user_auth_sub"],
            "candidate_count": len(envelope.extracted_objects),
            "conversation_summary": (
                f"Prepared {adapter_key} domain-envelope gate fixture."
            ),
            "payload_json": envelope.model_dump(mode="json"),
            "created_at": "2026-05-10T12:00:00Z",
            "metadata": {
                "envelope_id": envelope.envelope_id,
                "project_key": "agr",
            },
        }
    )


def _review_expression_fixture(envelope, context, case_key, *, expected_revision=0, source_payload_hash=None, review_session_id=None):
    """Exercise capture, candidate retention and explicit publication before prep.

    Only validator answers and the reviewer's acceptance are scripted. This is
    submission coverage, not proof of the supervisor model/tool execution path.
    """
    from sqlalchemy import select
    from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
    from src.lib.domain_envelopes.persistence import (
        DomainEnvelopeCheckpointRequest, domain_envelope_payload_hash,
    )
    from src.lib.domain_packs.validator_dispatch import (
        ValidatorRuntimeContext, dispatch_active_validator_bindings,
    )
    from src.lib.validation_history import runtime, store, selections
    from src.lib.validation_history.projection import publish_decisions
    from src.models.sql.validation_history import ValidationFact
    from src.schemas.domain_envelope import parse_field_path
    from tests.unit.lib.domain_packs.test_validator_dispatch import _result_payload

    scope = store.HistoryScope(context["current_user_auth_sub"], context["document_id"],
                               f"chat-session-{case_key}")
    expected = _with_tmem67_validator_results(envelope).extracted_objects[0].payload
    if "validation_history" in envelope.metadata:
        captured = envelope
        original = store.read_baseline(scope, envelope.metadata["validation_history"]["artifact_id"])["normalized"]
    else:
        original = envelope.model_dump(mode="json")
        captured = runtime.capture_extraction(scope=scope, producer_id=uuid4().hex,
            typed=original, envelope=envelope, provenance={"test": "submission"})

    def answer(request, *, binding, **kwargs):
        values = {}
        for output, path in request.expected_result_fields.items():
            value = expected
            for part in parse_field_path(path):
                value = value[part]
            values[output] = value
        return {**_result_payload(request, resolved_values=values), "resolved_objects": []}

    # This submission fixture explicitly opts out of an inapplicable optional
    # lookup. Missing input itself never satisfies a required review obligation.
    from src.lib.domain_packs.flow_validator_selection import (
        set_flow_validator_selections, reset_flow_validator_selections,
    )
    choice = set_flow_validator_selections([{
        "binding_id": "expression_cellular_component_validation", "state": "skipped",
    }])
    try:
        result = dispatch_active_validator_bindings(captured,
            resolve_curation_domain_pack_by_id(envelope.domain_pack_id), runner=answer,
            runtime_context=ValidatorRuntimeContext(user_id=scope.owner_id,
                document_id=scope.document_id, authenticated_groups=()))
    finally:
        reset_flow_validator_selections(choice)
    aid = captured.metadata["validation_history"]["artifact_id"]
    ep = result.envelope.metadata["review_episode_id"]
    before = selections.read_manifest(scope, aid, episode_id=ep)
    assert not before["ready"]
    assert any(item["binding_id"] == "expression_cellular_component_validation"
               and item["reason"] == "configured_opt_out"
               for item in before["excluded_bindings"])
    with store.SessionLocal() as db:
        completions = {}
        for fact in db.scalars(select(ValidationFact).where(
            ValidationFact.artifact_id == aid, ValidationFact.kind == "completion").order_by(ValidationFact.sequence)):
            assert store._content(db, fact)["state"] == "completed", store._content(db, fact)
            attempt = store._fact(db, aid, fact.parent_id, kind="attempt")
            for target in store._content(db, attempt)["coverage"]:
                completions[target] = fact.id
        entries = []
        for unit in before["units"]:
            tid = unit["target_id"]
            assert tid in completions, unit
            subject = completions[tid]
            reason = "Scripted reviewer accepts this fixture answer."
            entries.append({"target_id": tid,
                "expected_version": store._current(db, aid, tid)["version"],
                "action": "accept", "subject": subject, "reason": reason})
    from src.lib.curation_workspace.domain_envelope_normalization import domain_envelope_from_extraction_result
    normalized_source = domain_envelope_from_extraction_result(
        _domain_envelope_extraction_record(context, envelope=result.envelope,
            adapter_key="gene_expression", case_key=case_key), stored=True)
    published, manifest, _ = publish_decisions(scope,
        checkpoint_request=DomainEnvelopeCheckpointRequest(project_key="agr",
            envelope=result.envelope, expected_revision=expected_revision, document_id=scope.document_id,
            adapter_key="gene_expression", source_extraction_result_id=f"extract-{case_key}",
            flow_run_id=f"flow-{case_key}", session_id=review_session_id,
            source_payload_hash=source_payload_hash or domain_envelope_payload_hash(normalized_source)),
        episode_id=ep, operation_id=uuid4().hex,
        actor={"type": "agent", "id": "fixture-supervisor"}, entries=entries)
    assert manifest["ready"]
    assert store.read_baseline(scope, aid)["normalized"] == original
    # The extraction record retains its source payload. Prep reads the selected
    # checkpoint for review rows instead of rewriting that source record.
    return result.envelope


def _run_prep_and_bootstrap_domain_envelope(
    client: TestClient,
    submission_e2e_context,
    test_db,
    *,
    envelope,
    adapter_key: str,
    case_key: str,
):
    from src.lib.curation_workspace.curation_prep_service import (
        CurationPrepPersistenceContext,
        run_curation_prep,
    )
    from src.schemas.curation_prep import CurationPrepScopeConfirmation
    from src.schemas.curation_workspace import CurationExtractionSourceKind

    if adapter_key == "gene_expression":
        envelope = _review_expression_fixture(envelope, submission_e2e_context, case_key)

    extraction_result = _domain_envelope_extraction_record(
        submission_e2e_context,
        envelope=envelope,
        adapter_key=adapter_key,
        case_key=case_key,
    )
    prep_output = asyncio.run(
        run_curation_prep(
            [extraction_result],
            scope_confirmation=CurationPrepScopeConfirmation(
                confirmed=True,
                adapter_keys=[adapter_key],
                notes=[f"Confirmed {case_key} domain-envelope gate fixture."],
            ),
            db=test_db,
            persistence_context=CurationPrepPersistenceContext(
                origin_session_id=f"chat-session-{case_key}",
                trace_id=f"trace-{case_key}",
                flow_run_id=f"flow-{case_key}",
                user_id=submission_e2e_context["current_user_auth_sub"],
                source_kind=CurationExtractionSourceKind.CHAT,
            ),
        )
    )
    assert prep_output.candidates == []
    assert prep_output.review_row_count > 0
    assert prep_output.envelope_refs[0].envelope_id == envelope.envelope_id

    # A request reads committed state; route guards end their own read.
    test_db.commit()
    bootstrap_response = client.post(
        (
            "/api/curation-workspace/documents/"
            f"{submission_e2e_context['document_id']}/bootstrap"
        ),
        json={
            "adapter_key": adapter_key,
            "origin_session_id": f"chat-session-{case_key}",
        },
    )
    assert bootstrap_response.status_code == 200, bootstrap_response.text
    bootstrap_payload = bootstrap_response.json()
    session_id = bootstrap_payload["session"]["session_id"]
    workspace_response = client.get(
        f"/api/curation-workspace/sessions/{session_id}",
        params={"include_workspace": "true"},
    )
    assert workspace_response.status_code == 200, workspace_response.text
    return prep_output, bootstrap_payload, workspace_response.json()["workspace"]


def _assert_workspace_candidates_use_persisted_envelopes(workspace_payload):
    assert workspace_payload["candidates"]
    for candidate in workspace_payload["candidates"]:
        assert candidate["projection_ref"] is not None
        assert candidate["normalized_payload"] == {}
        assert candidate["metadata"]["semantic_source"] == "domain_envelope.extracted_objects"
        assert candidate["metadata"]["object_type"]
        assert candidate["metadata"]["object_role"]


def _candidate_for_object_type(workspace_payload, object_type: str) -> dict:
    matches = [
        candidate
        for candidate in workspace_payload["candidates"]
        if candidate["metadata"].get("object_type") == object_type
    ]
    assert len(matches) == 1
    return matches[0]


def _accept_candidate(client: TestClient, *, session_id: str, candidate_id: str) -> dict:
    response = client.post(
        f"/api/curation-workspace/candidates/{candidate_id}/decision",
        json={
            "session_id": session_id,
            "candidate_id": candidate_id,
            "action": "accept",
            "advance_queue": False,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _seed_system_agents_for_integration(test_db) -> None:
    """Seed unified system agents used by package validator dispatch."""

    from src.lib.agent_studio.system_agent_sync import sync_system_agents
    from src.models.sql.agent import Agent as UnifiedAgent
    from src.models.sql.agent import Project
    from src.models.sql.database import Base
    from src.models.sql.prompts import PromptExecutionLog, PromptTemplate
    from src.models.sql.user import User

    Base.metadata.create_all(
        bind=test_db.get_bind(),
        tables=[
            User.__table__,
            Project.__table__,
            UnifiedAgent.__table__,
            PromptTemplate.__table__,
            PromptExecutionLog.__table__,
        ],
    )
    sync_system_agents(test_db, force_reload=True)
    test_db.commit()


@pytest.fixture(scope="module", autouse=True)
def submission_schema():
    """This module can run alone against a fresh, disposable PostgreSQL database."""
    from alembic import command
    from alembic.config import Config

    command.upgrade(Config(str(REPO_ROOT / "backend" / "alembic.ini")), "head")


@pytest.fixture
def client(test_db, get_auth_mock, monkeypatch):
    """Create isolated app client with auth and database overrides."""
    monkeypatch.setenv("OPENAI_API_KEY", os.getenv("OPENAI_API_KEY", "test-key"))
    monkeypatch.setenv("GROQ_API_KEY", os.getenv("GROQ_API_KEY", "test-key"))
    monkeypatch.setenv("LLM_PROVIDER_STRICT_MODE", "false")

    get_auth_mock.set_user("curator1")

    from main import create_app
    from src.api.auth import _get_user_from_cookie_impl
    from src.models.sql.database import get_db

    _seed_system_agents_for_integration(test_db)

    app = create_app()

    def override_get_db():
        yield test_db

    app.dependency_overrides[get_db] = override_get_db
    app.dependency_overrides[_get_user_from_cookie_impl] = get_auth_mock.get_user
    try:
        test_client = TestClient(app)
        test_client.current_user_auth_sub = MOCK_USERS["curator1"]["sub"]
        yield test_client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def submission_e2e_context(client: TestClient, test_db):
    """Seed the document and cleanup all curation workspace records after the e2e run."""
    from src.lib.curation_workspace.models import (
        CurationActionLogEntry as SessionActionLogModel,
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
    from src.models.sql.database import Base
    from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
    from src.models.sql.pdf_document import PDFDocumentFile
    from src.models.sql.pdf_processing_job import PdfProcessingJob
    from src.models.sql.user import User

    Base.metadata.create_all(
        bind=test_db.get_bind(),
        tables=[
            User.__table__,
            PDFDocument.__table__,
            PDFDocumentFile.__table__,
            PdfProcessingJob.__table__,
            DocumentReferenceLink.__table__,
            CurationReviewSession.__table__,
            CurationExtractionResultRecord.__table__,
            DomainEnvelopeModel.__table__,
            DomainEnvelopeObject.__table__,
            DomainValidationFinding.__table__,
            DomainEnvelopeHistory.__table__,
            DomainEnvelopeProjectionIndex.__table__,
            CurationCandidate.__table__,
            CurationEvidenceRecord.__table__,
            CurationDraft.__table__,
            CurationValidationSnapshot.__table__,
            CurationSubmissionRecord.__table__,
            SessionActionLogModel.__table__,
        ],
    )

    current_user_auth_sub = client.current_user_auth_sub
    owner = User(
        auth_sub=current_user_auth_sub,
        email="curator1@alliancegenome.org",
        display_name="Curator One",
        is_active=True,
    )
    test_db.add(owner)
    test_db.flush()

    document_id = uuid4()
    test_db.add(
        new_paper(
            id=document_id,
            user_id=owner.id,
            filename="test_submission_e2e.pdf",
            title="Submission E2E Paper",
            file_path=f"{document_id}/submission-e2e.pdf",
            file_hash=_hash("e"),
            file_size=4096,
            page_count=4,
        )
    )
    test_db.commit()

    yield {
        "document_id": str(document_id),
        "current_user_auth_sub": current_user_auth_sub,
    }

    session_ids = [
        row[0]
        for row in (
            test_db.query(CurationReviewSession.id)
            .filter(CurationReviewSession.document_id == document_id)
            .all()
        )
    ]
    candidate_ids = [
        row[0]
        for row in (
            test_db.query(CurationCandidate.id)
            .filter(CurationCandidate.session_id.in_(session_ids))
            .all()
        )
    ] if session_ids else []

    if session_ids:
        test_db.query(SessionActionLogModel).filter(
            SessionActionLogModel.session_id.in_(session_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationSubmissionRecord).filter(
            CurationSubmissionRecord.session_id.in_(session_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationValidationSnapshot).filter(
            CurationValidationSnapshot.session_id.in_(session_ids)
        ).delete(synchronize_session=False)

    if candidate_ids:
        test_db.query(CurationEvidenceRecord).filter(
            CurationEvidenceRecord.candidate_id.in_(candidate_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationDraft).filter(
            CurationDraft.candidate_id.in_(candidate_ids)
        ).delete(synchronize_session=False)
        test_db.query(CurationCandidate).filter(
            CurationCandidate.id.in_(candidate_ids)
        ).delete(synchronize_session=False)

    envelope_ids = [
        row[0]
        for row in (
            test_db.query(DomainEnvelopeModel.envelope_id)
            .filter(DomainEnvelopeModel.document_id == document_id)
            .all()
        )
    ]
    if envelope_ids:
        test_db.query(DomainEnvelopeProjectionIndex).filter(
            DomainEnvelopeProjectionIndex.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeHistory).filter(
            DomainEnvelopeHistory.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainValidationFinding).filter(
            DomainValidationFinding.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeObject).filter(
            DomainEnvelopeObject.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)
        test_db.query(DomainEnvelopeModel).filter(
            DomainEnvelopeModel.envelope_id.in_(envelope_ids)
        ).delete(synchronize_session=False)

    if session_ids:
        test_db.query(CurationReviewSession).filter(
            CurationReviewSession.id.in_(session_ids)
        ).delete(synchronize_session=False)

    test_db.query(CurationExtractionResultRecord).filter(
        CurationExtractionResultRecord.document_id == document_id
    ).delete(synchronize_session=False)
    test_db.query(PDFDocument).filter(PDFDocument.id == document_id).delete(synchronize_session=False)
    test_db.query(User).filter(User.auth_sub == current_user_auth_sub).delete(synchronize_session=False)
    test_db.commit()


def _gene_envelope_extraction_payload(
    submission_e2e_context,
    *,
    extraction_result_id: str,
    origin_session_id: str,
    trace_id: str,
    flow_run_id: str | None,
    envelope_id: str,
) -> dict[str, object]:
    return {
        "extraction_result_id": extraction_result_id,
        "document_id": submission_e2e_context["document_id"],
        "adapter_key": "gene",
        "agent_key": "gene_extractor",
        "source_kind": "chat",
        "origin_session_id": origin_session_id,
        "trace_id": trace_id,
        "flow_run_id": flow_run_id,
        "user_id": submission_e2e_context["current_user_auth_sub"],
        "candidate_count": 1,
        "conversation_summary": "Conversation focused on evidence-backed extraction findings.",
        "payload_json": {
            "summary": "Prepared one domain-envelope fixture object.",
            "curatable_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "pending_ref_id": f"{envelope_id}-object-1",
                    "payload": {
                        "gene_symbol": "alpha-1",
                        "entity_type": "gene",
                        "normalized_id": "FB:FBgn0000008",
                        "source_mentions": ["Alpha mention"],
                    },
                    "field_refs": [
                        {
                            "object_ref": {
                                "pending_ref_id": f"{envelope_id}-object-1",
                                "object_type": "gene_mention_evidence",
                            },
                            "field_path": "gene_symbol",
                        },
                        {
                            "object_ref": {
                                "pending_ref_id": f"{envelope_id}-object-1",
                                "object_type": "gene_mention_evidence",
                            },
                            "field_path": "entity_type",
                        },
                        {
                            "object_ref": {
                                "pending_ref_id": f"{envelope_id}-object-1",
                                "object_type": "gene_mention_evidence",
                            },
                            "field_path": "normalized_id",
                        },
                        {
                            "object_ref": {
                                "pending_ref_id": f"{envelope_id}-object-1",
                                "object_type": "gene_mention_evidence",
                            },
                            "field_path": "source_mentions[0]",
                        },
                    ],
                    "evidence_record_ids": ["alpha-1-evidence-1"],
                    "metadata": {
                        "semantic_source": "curatable_objects",
                        "workspace_display": {
                            "primary_label_field": "gene_symbol",
                            "secondary_label_field": "normalized_id",
                            "summary_fields": [
                                "gene_symbol",
                                "entity_type",
                                "normalized_id",
                                "source_mentions[0]",
                            ],
                            "projection_key": f"{envelope_id}-object-1",
                        },
                    },
                }
            ],
            "metadata": {
                "evidence_records": [
                    {
                        "evidence_record_id": "alpha-1-evidence-1",
                        "entity": "alpha-1",
                        "verified_quote": "alpha-1 was supported by a verified observation.",
                        "page": 6,
                        "section": "Results",
                        "subsection": "Observation set",
                        "chunk_id": "chunk-alpha-1",
                        "figure_reference": "Figure 3B",
                    }
                ],
                "provenance": {"semantic_source": "curatable_objects"},
            },
            "run_summary": {"candidate_count": 1, "kept_count": 1},
        },
        "created_at": "2026-03-28T12:00:00Z",
        "metadata": {"envelope_id": envelope_id},
    }


@pytest.mark.asyncio
async def test_deterministic_prep_bootstrap_materializes_domain_envelope_review_rows(
    submission_e2e_context,
    test_db,
):
    from src.lib.curation_workspace.bootstrap_service import bootstrap_document_session
    from src.lib.curation_workspace.curation_prep_service import (
        CurationPrepPersistenceContext,
        run_curation_prep,
    )
    from src.lib.curation_workspace.session_service import get_session_workspace
    from src.schemas.curation_prep import CurationPrepScopeConfirmation
    from src.schemas.curation_workspace import (
        CurationDocumentBootstrapRequest,
        CurationExtractionResultRecord,
        CurationExtractionSourceKind,
    )

    envelope_id = "gene-fixture-review-envelope-" + uuid4().hex
    extraction_result = CurationExtractionResultRecord.model_validate(
        {
            "extraction_result_id": "extract-observation-1",
            "document_id": submission_e2e_context["document_id"],
            "adapter_key": "gene",
            "agent_key": "gene_extractor",
            "source_kind": CurationExtractionSourceKind.CHAT,
            "origin_session_id": "chat-session-1",
            "trace_id": "trace-observation-1",
            "flow_run_id": None,
            "user_id": submission_e2e_context["current_user_auth_sub"],
            "candidate_count": 1,
            "conversation_summary": "Conversation focused on evidence-backed extraction findings.",
            "payload_json": {
                "summary": "Prepared one domain-envelope fixture object.",
                "curatable_objects": [
                    {
                        "object_type": "gene_mention_evidence",
                        "object_role": "validated_reference",
                        "pending_ref_id": "gene-fixture-review-object-1",
                        # Staged as extraction produces it (extraction never searches):
                        # the paper wording, unresolved and not yet validated.
                        "payload": {
                            "mention": "alpha-1",
                            "gene_symbol": None,
                            "primary_external_id": None,
                            "taxon": None,
                            "resolution_state": "unresolved",
                            "lookup_outcome": "not_validated",
                            "validator_explanation": "Not validated yet.",
                            "identity_resolution_notes": ["The paper studies alpha-1 in Drosophila."],
                            "entity_type": "gene",
                            "normalized_id": "FB:FBgn0000008",
                            "source_mentions": ["Alpha mention"],
                        },
                        "field_refs": [
                            {
                                "object_ref": {
                                    "pending_ref_id": "gene-fixture-review-object-1",
                                    "object_type": "gene_mention_evidence",
                                },
                                "field_path": "gene_symbol",
                            },
                            {
                                "object_ref": {
                                    "pending_ref_id": "gene-fixture-review-object-1",
                                    "object_type": "gene_mention_evidence",
                                },
                                "field_path": "entity_type",
                            },
                            {
                                "object_ref": {
                                    "pending_ref_id": "gene-fixture-review-object-1",
                                    "object_type": "gene_mention_evidence",
                                },
                                "field_path": "normalized_id",
                            },
                            {
                                "object_ref": {
                                    "pending_ref_id": "gene-fixture-review-object-1",
                                    "object_type": "gene_mention_evidence",
                                },
                                "field_path": "source_mentions[0]",
                            },
                        ],
                        "evidence_record_ids": ["alpha-1-evidence-1"],
                        "metadata": {
                            "semantic_source": "curatable_objects",
                            "workspace_display": {
                                "primary_label_field": "gene_symbol",
                                "secondary_label_field": "normalized_id",
                                "summary_fields": [
                                    "gene_symbol",
                                    "entity_type",
                                    "normalized_id",
                                    "source_mentions[0]",
                                ],
                                "projection_key": "gene-fixture-review-object-1",
                            }
                        },
                    }
                ],
                "metadata": {
                    "evidence_records": [
                        {
                            "evidence_record_id": "alpha-1-evidence-1",
                            "entity": "alpha-1",
                            "verified_quote": "alpha-1 was supported by a verified observation.",
                            "page": 6,
                            "section": "Results",
                            "subsection": "Observation set",
                            "chunk_id": "chunk-alpha-1",
                            "figure_reference": "Figure 3B",
                        }
                    ],
                    "provenance": {"semantic_source": "curatable_objects"},
                },
                "run_summary": {"candidate_count": 1, "kept_count": 1},
            },
            "created_at": "2026-03-28T12:00:00Z",
            "metadata": {"envelope_id": envelope_id},
        }
    )


    prep_output = await run_curation_prep(
        [extraction_result],
        scope_confirmation=CurationPrepScopeConfirmation(
            confirmed=True,
            adapter_keys=["gene"],
            notes=["Confirmed from chat session bootstrap test."],
        ),
        db=test_db,
        persistence_context=CurationPrepPersistenceContext(
            origin_session_id="chat-session-1",
            user_id=submission_e2e_context["current_user_auth_sub"],
            source_kind=CurationExtractionSourceKind.CHAT,
        ),
    )

    assert prep_output.candidates == []
    assert prep_output.review_row_count == 1
    assert len(prep_output.envelope_refs) == 1

    bootstrap_response = await bootstrap_document_session(
        submission_e2e_context["document_id"],
        CurationDocumentBootstrapRequest(origin_session_id="chat-session-1"),
        current_user_id=submission_e2e_context["current_user_auth_sub"],
        db=test_db,
    )

    assert bootstrap_response.created is True
    assert bootstrap_response.session.adapter.adapter_key == "gene"
    assert bootstrap_response.session.progress.total_candidates == 1

    workspace = get_session_workspace(
        test_db,
        bootstrap_response.session.session_id,
        owner_sub=submission_e2e_context["current_user_auth_sub"],
    )
    candidate = workspace.workspace.candidates[0]
    assert candidate.adapter_key == "gene"
    assert candidate.projection_ref.envelope_id == envelope_id
    assert candidate.projection_ref.envelope_revision >= (
        prep_output.envelope_refs[0].envelope_revision
    )
    assert candidate.projection_ref.object_id == "gene-fixture-review-object-1"
    assert candidate.normalized_payload == {}
    assert candidate.metadata["semantic_source"] == "domain_envelope.extracted_objects"
    assert candidate.metadata["projection_key"] == "gene-fixture-review-object-1"
    label_field = next(
        field for field in candidate.draft.fields if field.field_key == "gene_symbol"
    )
    # Bootstrap preserves extraction; validation requires an explicit review run.
    assert label_field.value is None
    assert [field.field_key for field in candidate.draft.fields] == [
        "gene_symbol",
        "entity_type",
        "normalized_id",
        "source_mentions[0]",
    ]
    assert candidate.evidence_anchors == []


def test_submission_workflow_e2e_with_retry_and_history(
    client: TestClient,
    submission_e2e_context,
    test_db,
    monkeypatch,
):
    from src.lib.curation_workspace import session_service
    from src.lib.curation_workspace.models import CurationReviewSession, CurationSubmissionRecord
    from src.lib.curation_workspace.submission_adapters import NoOpSubmissionAdapter
    from src.schemas.curation_workspace import (
        CurationActionType,
        CurationSessionStatus,
        CurationSubmissionStatus,
    )

    # Scripted validator answers are explicitly selected before submission.
    # The original extracted fixture remains immutable.
    gate_case = _alliance_gate_case("gene_expression")
    _prep_output, bootstrap_payload, workspace_payload = (
        _run_prep_and_bootstrap_domain_envelope(
            client,
            submission_e2e_context,
            test_db,
            envelope=gate_case["envelope"],
            adapter_key=gate_case["adapter_key"],
            case_key="submission-e2e",
        )
    )
    session_id = bootstrap_payload["session"]["session_id"]
    assert bootstrap_payload["session"]["adapter"]["adapter_key"] == gate_case["adapter_key"]
    assert bootstrap_payload["session"]["progress"]["total_candidates"] == len(
        workspace_payload["candidates"]
    )
    assert workspace_payload["session"]["session_id"] == session_id
    assert workspace_payload["submission_history"] == []

    candidate = _candidate_for_object_type(
        workspace_payload,
        gate_case["target_object_type"],
    )
    candidate_id = candidate["candidate_id"]

    decision_response = client.post(
        f"/api/curation-workspace/candidates/{candidate_id}/decision",
        json={
            "session_id": session_id,
            "candidate_id": candidate_id,
            "action": "accept",
            "advance_queue": True,
        },
    )
    assert decision_response.status_code == 200, decision_response.text
    decision_payload = decision_response.json()
    assert decision_payload["candidate"]["status"] == "accepted"

    preview_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submission-preview",
        json={
            "session_id": session_id,
            "mode": "export",
            "target_key": gate_case["target_key"],
            "include_payload": True,
        },
    )
    assert preview_response.status_code == 200, preview_response.text
    preview_payload = preview_response.json()
    assert preview_payload["submission"]["status"] == "export_ready"
    assert preview_payload["submission"]["payload"]["candidate_ids"] == [candidate_id]
    assert preview_payload["submission"]["payload"]["payload_json"]["candidate_count"] == 1

    _patch_submission_transport_adapter(
        monkeypatch,
        lambda _target_key: NoOpSubmissionAdapter(
            target_key=gate_case["target_key"],
            response_status=CurationSubmissionStatus.FAILED,
        ),
    )
    failed_submit_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submit",
        json={
            "session_id": session_id,
            "idempotency_key": str(uuid4()),
            "target_key": gate_case["target_key"],
        },
    )
    assert failed_submit_response.status_code == 200, failed_submit_response.text
    failed_submit_payload = failed_submit_response.json()
    failed_submission_id = failed_submit_payload["submission"]["submission_id"]
    assert failed_submit_payload["submission"]["status"] == "failed"
    assert failed_submit_payload["action_log_entry"]["action_type"] == "submission_executed"

    session_row = test_db.get(CurationReviewSession, UUID(session_id))
    assert session_row is not None
    assert session_row.status != CurationSessionStatus.SUBMITTED

    persisted_failed_submission = test_db.get(
        CurationSubmissionRecord,
        UUID(failed_submission_id),
    )
    assert persisted_failed_submission is not None
    assert persisted_failed_submission.status == CurationSubmissionStatus.FAILED

    _patch_submission_transport_adapter(
        monkeypatch,
        lambda _target_key: NoOpSubmissionAdapter(
            target_key=gate_case["target_key"]
        ),
    )
    retry_response = client.post(
        (
            "/api/curation-workspace/sessions/"
            f"{session_id}/submissions/{failed_submission_id}/retry"
        ),
        json={
            "submission_id": failed_submission_id,
            "reason": "Retry after downstream transport recovered.",
        },
    )
    assert retry_response.status_code == 200, retry_response.text
    retry_payload = retry_response.json()
    retried_submission_id = retry_payload["submission"]["submission_id"]
    assert retried_submission_id == failed_submission_id
    assert retry_payload["submission"]["status"] == "accepted"
    assert retry_payload["action_log_entry"]["action_type"] == "submission_retried"
    assert retry_payload["action_log_entry"]["metadata"]["original_submission_id"] == failed_submission_id

    history_response = client.get(
        (
            "/api/curation-workspace/sessions/"
            f"{session_id}/submissions/{retried_submission_id}"
        )
    )
    assert history_response.status_code == 200, history_response.text
    history_payload = history_response.json()
    assert history_payload["submission"]["submission_id"] == retried_submission_id
    assert history_payload["submission"]["status"] == "accepted"
    assert history_payload["submission"]["external_reference"] == (
        f"noop:{gate_case['target_key']}:1"
    )

    final_workspace_response = client.get(
        f"/api/curation-workspace/sessions/{session_id}",
        params={"include_workspace": "true"},
    )
    assert final_workspace_response.status_code == 200, final_workspace_response.text
    final_workspace_payload = final_workspace_response.json()["workspace"]
    assert [entry["status"] for entry in final_workspace_payload["submission_history"]] == [
        "accepted",
    ]
    attempt_states = final_workspace_payload["submission_history"][0][
        "attempt_state_history"
    ]
    assert [event["state"] for event in attempt_states] == [
        "pending",
        "sending",
        "failed",
        "sending",
        "succeeded",
    ]

    final_session_row = test_db.get(CurationReviewSession, UUID(session_id))
    assert final_session_row is not None
    assert final_session_row.status == CurationSessionStatus.SUBMITTED

    action_types = [
        row.action_type.value
        for row in (
            test_db.query(session_service.SessionActionLogModel)
            .filter(session_service.SessionActionLogModel.session_id == UUID(session_id))
            .order_by(session_service.SessionActionLogModel.occurred_at.asc())
            .all()
        )
    ]
    assert CurationActionType.SUBMISSION_EXECUTED.value in action_types
    assert CurationActionType.SUBMISSION_RETRIED.value in action_types


@pytest.mark.parametrize(
    "case_key",
    (
        "gene",
        "gene_expression",
        "allele",
        "disease",
        "phenotype",
    ),
)
def test_alliance_domain_pack_gate_materializes_review_and_export_from_envelopes(
    client: TestClient,
    submission_e2e_context,
    test_db,
    case_key: str,
):
    from src.lib.curation_workspace.models import (
        DomainEnvelopeModel,
        DomainEnvelopeObject,
    )

    gate_case = _alliance_gate_case(case_key)
    envelope = gate_case["envelope"]
    _prep_output, bootstrap_payload, workspace_payload = (
        _run_prep_and_bootstrap_domain_envelope(
            client,
            submission_e2e_context,
            test_db,
            envelope=envelope,
            adapter_key=gate_case["adapter_key"],
            case_key=case_key,
        )
    )

    session_id = bootstrap_payload["session"]["session_id"]
    _assert_workspace_candidates_use_persisted_envelopes(workspace_payload)
    expected_envelope_revision = workspace_payload["candidates"][0]["projection_ref"][
        "envelope_revision"
    ]

    envelope_row = test_db.get(DomainEnvelopeModel, envelope.envelope_id)
    assert envelope_row is not None
    assert envelope_row.revision == expected_envelope_revision
    assert envelope_row.envelope_json["metadata"]["semantic_source"] == (
        "domain_envelope.extracted_objects"
    )
    # Capability metadata includes JSON-schema keys such as `items`. Guard
    # the envelope root and extracted semantic records, not schema definitions.
    assert FORBIDDEN_LEGACY_SEMANTIC_KEYS.isdisjoint(envelope_row.envelope_json)
    assert FORBIDDEN_LEGACY_SEMANTIC_KEYS.isdisjoint(
        set(_iter_mapping_keys(envelope_row.envelope_json["extracted_objects"]))
    )
    assert (
        test_db.query(DomainEnvelopeObject)
        .filter(DomainEnvelopeObject.envelope_id == envelope.envelope_id)
        .count()
        == len(envelope.extracted_objects)
    )

    target_candidate = _candidate_for_object_type(
        workspace_payload,
        gate_case["target_object_type"],
    )
    candidate_id = target_candidate["candidate_id"]
    _accept_candidate(client, session_id=session_id, candidate_id=candidate_id)

    preview_request = {
        "session_id": session_id,
        "candidate_ids": [candidate_id],
        "mode": "export",
        "target_key": gate_case["target_key"],
        "include_payload": True,
    }
    preview_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submission-preview",
        json=preview_request,
    )
    assert preview_response.status_code == 200, preview_response.text
    preview_payload = preview_response.json()
    readiness = preview_payload["submission"]["readiness"]
    assert len(readiness) == 1
    assert readiness[0]["candidate_id"] == candidate_id
    assert readiness[0]["ready"] is gate_case["expected_ready"], readiness[0]

    blocker_codes = {
        blocker["code"]
        for readiness_item in readiness
        for blocker in readiness_item["blockers"]
    }
    if gate_case["expected_ready"]:
        assert blocker_codes == set()
        assert preview_payload["submission"]["payload"]["candidate_ids"] == [candidate_id]
        assert preview_payload["submission"]["payload"]["payload_json"]["candidate_count"] == 1
    else:
        assert blocker_codes & gate_case["expected_blocker_codes"]
        assert gate_case.get("expected_blocker_messages", set()) <= {
            blocker["message"]
            for readiness_item in readiness
            for blocker in readiness_item["blockers"]
        }
        assert preview_payload["submission"]["payload"]["payload_json"][
            "readiness_blockers"
        ]
        if case_key == "allele":
            submit_response = client.post(
                f"/api/curation-workspace/sessions/{session_id}/submit",
                json={
                    "session_id": session_id,
                    "candidate_ids": [candidate_id],
                    "mode": "direct_submit",
                    "target_key": gate_case["target_key"],
                    "idempotency_key": str(uuid4()),
                },
            )
            assert submit_response.status_code == 400, submit_response.text
            submit_detail = submit_response.json()["detail"]
            assert submit_detail["message"] == (
                "Domain-envelope readiness blockers prevent direct submission"
            )
            assert {
                blocker["code"] for blocker in submit_detail["blockers"]
            } & gate_case["expected_blocker_codes"]


def test_tmem67_gene_expression_e2e_repairs_exports_and_records_submission_history(
    client: TestClient,
    submission_e2e_context,
    test_db,
):
    from agr_ai_curation_alliance.domain_packs.gene_expression import (
        GENE_EXPRESSION_MODEL_ID,
        GENE_EXPRESSION_OBJECT_TYPE,
        GENE_EXPRESSION_TARGET_KEY,
    )
    from src.lib.curation_workspace.models import (
        CurationCandidate,
        CurationReviewSession,
        DomainEnvelopeHistory,
        DomainEnvelopeModel,
    )
    from src.schemas.curation_workspace import CurationSessionStatus

    envelope_id = "gene-expression-tmem67-repair-e2e-envelope-" + uuid4().hex
    envelope = _tmem67_missing_where_statement_envelope(envelope_id=envelope_id)
    _prep_output, bootstrap_payload, workspace_payload = (
        _run_prep_and_bootstrap_domain_envelope(
            client,
            submission_e2e_context,
            test_db,
            envelope=envelope,
            adapter_key="gene_expression",
            case_key="tmem67-repair",
        )
    )
    session_id = bootstrap_payload["session"]["session_id"]
    _assert_workspace_candidates_use_persisted_envelopes(workspace_payload)

    target_candidate = _candidate_for_object_type(
        workspace_payload,
        GENE_EXPRESSION_OBJECT_TYPE,
    )
    candidate_id = target_candidate["candidate_id"]
    object_id = target_candidate["projection_ref"]["object_id"]
    initial_envelope_revision = target_candidate["projection_ref"]["envelope_revision"]
    _accept_candidate(client, session_id=session_id, candidate_id=candidate_id)

    blocked_preview_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submission-preview",
        json={
            "session_id": session_id,
            "candidate_ids": [candidate_id],
            "mode": "direct_submit",
            "target_key": GENE_EXPRESSION_TARGET_KEY,
            "include_payload": True,
        },
    )
    assert blocked_preview_response.status_code == 200, blocked_preview_response.text
    blocked_readiness = blocked_preview_response.json()["submission"]["readiness"][0]
    assert blocked_readiness["ready"] is False
    assert {
        (blocker["code"], blocker["field_path"])
        for blocker in blocked_readiness["blockers"]
    } >= {("domain_envelope.required_field_missing", "where_expressed_statement")}

    envelope_row = test_db.get(DomainEnvelopeModel, envelope_id)
    assert envelope_row is not None
    assert envelope_row.revision >= initial_envelope_revision
    expected_envelope_revision = envelope_row.revision

    repaired_statement = "Tmem67 expression was detected in the metanephros."
    patch_response = client.patch(
        f"/api/curation-workspace/sessions/{session_id}/envelopes/{envelope_id}/field",
        json={
            "session_id": session_id,
            "envelope_id": envelope_id,
            "expected_revision": expected_envelope_revision,
            "object_id": object_id,
            "field_path": "where_expressed_statement",
            "operation": "replace",
            "before": None,
            "value": repaired_statement,
            "reason": "Curator resolved the required expression statement.",
        },
    )
    assert patch_response.status_code == 200, patch_response.text
    patch_payload = patch_response.json()
    repaired_envelope_revision = expected_envelope_revision + 1
    assert patch_payload["accepted"] is True
    assert patch_payload["previous_revision"] == expected_envelope_revision
    assert patch_payload["envelope_revision"] == repaired_envelope_revision
    repaired_candidate = _candidate_for_object_type(patch_payload, GENE_EXPRESSION_OBJECT_TYPE)
    assert repaired_candidate["candidate_id"] == candidate_id
    assert repaired_candidate["projection_ref"]["envelope_revision"] == repaired_envelope_revision
    assert repaired_candidate["normalized_payload"] == {}
    assert patch_payload["history_event_ids"]

    # A source edit invalidates affected ancestry; it does not silently rerun
    # validators or approve old answers. Exercise an explicit new review round.
    pending = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submission-preview",
        json={"session_id": session_id, "candidate_ids": [candidate_id],
              "mode": "direct_submit", "target_key": GENE_EXPRESSION_TARGET_KEY,
              "include_payload": True})
    assert pending.status_code == 200, pending.text
    assert any(blocker["code"] == "domain_envelope.machine_review_pending"
               for row in pending.json()["submission"]["readiness"] for blocker in row["blockers"])
    test_db.expire_all()
    envelope_row = test_db.get(DomainEnvelopeModel, envelope_id)
    from src.schemas.domain_envelope import DomainEnvelope
    _review_expression_fixture(DomainEnvelope.model_validate(envelope_row.envelope_json),
        submission_e2e_context, "tmem67-repair", expected_revision=envelope_row.revision,
        source_payload_hash=envelope_row.source_payload_hash, review_session_id=envelope_row.session_id)
    test_db.expire_all()

    poisoned_normalized_payload = {
        "source_payload": {
            "where_expressed_statement": "POISONED STALE NORMALIZED PAYLOAD"
        }
    }
    candidate_row = test_db.get(CurationCandidate, UUID(candidate_id))
    assert candidate_row is not None
    candidate_row.normalized_payload = poisoned_normalized_payload
    test_db.add(candidate_row)
    test_db.commit()

    submit_response = client.post(
        f"/api/curation-workspace/sessions/{session_id}/submit",
        json={
            "session_id": session_id,
            "idempotency_key": str(uuid4()),
            "candidate_ids": [candidate_id],
            "mode": "direct_submit",
            "target_key": GENE_EXPRESSION_TARGET_KEY,
        },
    )
    assert submit_response.status_code == 200, submit_response.text
    submit_payload = submit_response.json()
    submission = submit_payload["submission"]
    assert submission["status"] == "manual_review_required"
    assert submission["payload"]["candidate_ids"] == [candidate_id]
    assert "POISONED" not in json.dumps(submission["payload"]["payload_json"])
    assert submission["payload"]["payload_json"]["domain_pack_id"] == (
        envelope.domain_pack_id
    )
    assert submission["payload"]["payload_json"]["domain_pack_version"] == (
        envelope.domain_pack_version
    )
    assert submission["payload"]["payload_json"]["schema_ref"] == {
        "class": "GeneExpressionAnnotation",
        "name": "GeneExpressionAnnotation",
        "provider": "alliance_linkml",
        "schema_id": "alliance.linkml.GeneExpressionAnnotation",
        "source_file": "model/schema/expression.yaml",
        "uri": (
            "https://github.com/alliance-genome/agr_curation_schema/blob/"
            "1b11d0888f19eba4ca72022200bb7d96b30d4a52/model/schema/expression.yaml"
        ),
        "version": "1b11d0888f19eba4ca72022200bb7d96b30d4a52",
    }
    annotation = submission["payload"]["payload_json"]["gene_expression_annotations"][0]
    assert annotation["envelope"]["domain_pack_id"] == envelope.domain_pack_id
    assert annotation["envelope"]["domain_pack_version"] == envelope.domain_pack_version
    assert annotation["envelope"]["envelope_id"] == envelope_id
    exported_envelope_revision = annotation["envelope"]["envelope_revision"]
    assert exported_envelope_revision >= repaired_envelope_revision
    assert annotation["envelope"]["model_ref"] == GENE_EXPRESSION_MODEL_ID
    assert annotation["envelope"]["object_id"] == object_id
    assert annotation["envelope"]["object_type"] == GENE_EXPRESSION_OBJECT_TYPE
    assert annotation["envelope"]["schema_ref"]["schema_id"] == (
        "alliance.linkml.GeneExpressionAnnotation"
    )
    assert annotation["source_payload"]["where_expressed_statement"] == repaired_statement
    assert submission["submission_state"]["write_mode"] == "read_only_handoff"
    assert submission["submission_state"]["envelope_revisions"] == [
        {"envelope_id": envelope_id, "envelope_revision": exported_envelope_revision}
    ]

    envelope_row = test_db.get(DomainEnvelopeModel, envelope_id)
    assert envelope_row is not None
    assert envelope_row.revision == exported_envelope_revision
    persisted_object = next(
        item
        for item in envelope_row.envelope_json["extracted_objects"]
        if item["object_type"] == GENE_EXPRESSION_OBJECT_TYPE
    )
    assert persisted_object["payload"]["where_expressed_statement"] == repaired_statement

    candidate_row = test_db.get(CurationCandidate, UUID(candidate_id))
    assert candidate_row is not None
    assert candidate_row.envelope_revision == exported_envelope_revision
    assert candidate_row.normalized_payload == poisoned_normalized_payload

    history_event_types = [
        row.event_type.value
        for row in (
            test_db.query(DomainEnvelopeHistory)
            .filter(DomainEnvelopeHistory.envelope_id == envelope_id)
            .order_by(DomainEnvelopeHistory.event_index.asc())
            .all()
        )
    ]
    assert "field_updated" in history_event_types
    assert "curator_field_patch_accepted" in history_event_types
    assert "submitted" in history_event_types

    session_row = test_db.get(CurationReviewSession, UUID(session_id))
    assert session_row is not None
    assert session_row.status == CurationSessionStatus.SUBMITTED


@pytest.mark.parametrize(
    "adapter_key",
    ("gene", "gene_expression", "allele", "disease", "chemical", "phenotype"),
)
def test_domain_envelope_prep_rejects_legacy_semantic_payloads_for_current_packs(
    submission_e2e_context,
    test_db,
    adapter_key: str,
):
    from src.lib.curation_workspace.curation_prep_service import (
        CurationPrepPersistenceContext,
        run_curation_prep,
    )
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.schemas.curation_prep import CurationPrepScopeConfirmation
    from src.schemas.curation_workspace import (
        CurationExtractionResultRecord,
        CurationExtractionSourceKind,
    )

    extraction_result = CurationExtractionResultRecord.model_validate(
        {
            "extraction_result_id": f"legacy-{adapter_key}-payload",
            "document_id": submission_e2e_context["document_id"],
            "adapter_key": adapter_key,
            "agent_key": f"{adapter_key}_extractor",
            "source_kind": CurationExtractionSourceKind.CHAT,
            "origin_session_id": f"legacy-chat-{adapter_key}",
            "trace_id": f"legacy-trace-{adapter_key}",
            "user_id": submission_e2e_context["current_user_auth_sub"],
            "candidate_count": 1,
            "conversation_summary": "Legacy semantic-list extraction payload.",
            "payload_json": {
                "summary": "Legacy output must not be materialized.",
                "items": [{"label": "legacy semantic item"}],
                "run_summary": {"candidate_count": 1, "kept_count": 1},
            },
            "created_at": "2026-05-10T13:00:00Z",
            "metadata": {"project_key": "agr"},
        }
    )

    with pytest.raises(
        ValueError,
        match="No evidence-verified candidates were available",
    ):
        asyncio.run(
            run_curation_prep(
                [extraction_result],
                scope_confirmation=CurationPrepScopeConfirmation(
                    confirmed=True,
                    adapter_keys=[adapter_key],
                    notes=["Legacy semantic payload should be rejected."],
                ),
                db=test_db,
                persistence_context=CurationPrepPersistenceContext(
                    origin_session_id=f"legacy-chat-{adapter_key}",
                    user_id=submission_e2e_context["current_user_auth_sub"],
                    source_kind=CurationExtractionSourceKind.CHAT,
                ),
            )
        )

    assert (
        test_db.query(DomainEnvelopeModel)
        .filter(DomainEnvelopeModel.document_id == UUID(submission_e2e_context["document_id"]))
        .count()
        == 0
    )
