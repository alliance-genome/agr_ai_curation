"""Records with no validators can still be reviewed and signed off (ALL-1461).

A topic-tag review waits for one explicit acceptance of the extraction itself.
PDF extractor records take the same Accept path, and export still needs a published review.
"""

import csv
import io
import json
from pathlib import Path
import sys
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.domain_envelope_normalization import (
    domain_envelope_from_extraction_result,
)
from src.lib.domain_packs.validator_dispatch import (
    ValidatorRuntimeContext,
    prepare_validator_dispatch,
)
from src.lib.openai_agents.extraction_builder_workspace import ExtractionBuilderWorkspace
from src.lib.domain_envelopes.persistence import DomainEnvelopeCheckpointRequest
from src.lib.validation_history import runtime, selections, store
from src.lib.validation_history.projection import latest_publication_reference
from src.lib.validation_review import admission, decisions
from src.lib.validation_review.validator_adapter import ValidatorAdapter, save_plan
from src.schemas.domain_envelope import DomainEnvelope
from tests.cancellation_test_support import install_cancel_reader
from tests.integration.persistence.test_validation_history import (
    migrated as migrated,
    scope as scope,
)

BACKEND_ROOT = Path(__file__).resolve().parents[3]
ALLIANCE_PYTHON_SRC = BACKEND_ROOT.parent / "packages" / "alliance" / "python" / "src"
if str(ALLIANCE_PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PYTHON_SRC))

from agr_ai_curation_alliance.tools import topic_entity_tag_builder_tools as tools  # noqa: E402


async def _publish_reviewed_extraction(scope, envelope, row, scope_id, *, predecessor=None):
    pack = resolve_curation_domain_pack_by_id(envelope.domain_pack_id)
    context = ValidatorRuntimeContext(
        user_id=scope.owner_id, document_id=scope.document_id, authenticated_groups=("WB",),
        review_episode_key=uuid4().hex,
    )
    plan = prepare_validator_dispatch(envelope, pack, runtime_context=context)
    plan_ref = save_plan(plan, context=context)
    artifact_id = plan.history_binding.artifact_id
    episode_id = plan.envelope.metadata["review_episode_id"]
    admission.attach_episode(
        scope, artifact_id=artifact_id, episode_id=episode_id, scope_id=scope_id,
        predecessor_id=predecessor, renewal_actor_id=scope.owner_id if predecessor else None,
        renewal_reason="Review the edited tag" if predecessor else None,
    )
    adapter = ValidatorAdapter(scope, artifact_id, episode_id, plan_ref, authenticated_groups=("WB",))

    assert adapter.plan["initial_requests"] == []
    await adapter.initial()
    manifest = selections.read_manifest(scope, artifact_id, episode_id=episode_id)
    assert [blocker["code"] for blocker in manifest["blockers"]] == ["unreviewed"]
    assert admission.status(scope, episode_id)["ready"] is False

    unit = manifest["units"][0]
    with store.SessionLocal() as db:
        baseline = store._artifact(db, artifact_id, scope).baseline_sha
    response = decisions.record_decisions(
        decisions.ReviewContext(scope, episode_id, "supervisor"),
        checkpoint_request=DomainEnvelopeCheckpointRequest(
            project_key=row.project_key,
            envelope=plan.envelope,
            expected_revision=row.revision,
            flow_run_id=row.flow_run_id,
            session_id=row.session_id,
            document_id=scope.document_id,
            adapter_key="topic_entity_tag",
            source_extraction_result_id=row.source_extraction_result_id,
        ),
        operation_id=uuid4().hex,
        entries=[
            {
                "target_id": unit["target_id"],
                "decision_unit_id": unit["target_id"],
                "expected_version": unit["version"],
                "action": "accept",
                "reason": "The proposal reflects the paper.",
                "extraction_ref": baseline,
            }
        ],
    )

    assert response["ready"] is True
    assert admission.status(scope, episode_id)["ready"] is True
    assert latest_publication_reference(scope, artifact_id) is not None
    return episode_id


@pytest.mark.asyncio
async def test_negated_proposal_can_be_reviewed_accepted_and_downloaded(
    scope, migrated, monkeypatch
):
    from sqlalchemy import select

    from src.lib.curation_workspace.bootstrap_service import run_flow_curation_handoff
    from src.lib.curation_workspace.extraction_results import persist_extraction_result
    from src.lib.curation_workspace.models import CurationCandidate
    from src.lib.curation_workspace.session_mutation_service import (
        create_manual_candidate, decide_candidate, patch_envelope_field,
    )
    from src.lib.curation_workspace.session_submission_service import submission_preview
    from src.models.sql.database import SessionLocal
    from src.schemas.curation_workspace import (
        CurationCandidateAction,
        CurationCandidateDecisionRequest,
        CurationEnvelopeFieldPatchRequest,
        CurationManualCandidateCreateRequest,
        CurationExtractionPersistenceRequest,
        CurationExtractionSourceKind,
        CurationSubmissionPreviewRequest,
        SubmissionMode,
    )

    install_cancel_reader(monkeypatch, AsyncMock(return_value=False))
    workspace = ExtractionBuilderWorkspace(
        run_id=f"topic-tag-{uuid4()}", agent_id="gene_expression_topic_tag"
    )
    monkeypatch.setattr(tools, "get_active_extraction_builder_workspace", lambda: workspace)
    monkeypatch.setattr(tools, "get_current_active_groups", lambda: ("WB",))
    monkeypatch.setattr(tools, "get_active_evidence_records_snapshot", lambda: [])
    monkeypatch.setattr(tools, "write_extraction_trace_event", lambda **_event: None)
    staged = tools._stage_topic_entity_tag_impl(negated=True, rationale="No expression data.")
    assert tools._finalize_topic_entity_tag_extraction_impl([staged.data["candidate_id"]]).status == "ok"

    flow_run_id = str(uuid4())
    origin_session_id = str(uuid4())
    with SessionLocal() as db:
        record = persist_extraction_result(
            CurationExtractionPersistenceRequest(
                document_id=scope.document_id,
                agent_key="gene_expression_topic_tag",
                adapter_key="topic_entity_tag",
                source_kind=CurationExtractionSourceKind.FLOW,
                flow_run_id=flow_run_id,
                origin_session_id=origin_session_id,
                user_id=scope.owner_id,
                candidate_count=1,
                payload_json=workspace.finalization.payload,
            ),
            db=db,
        ).extraction_result
        db.commit()

        result = await run_flow_curation_handoff(
            extraction_results=[record],
            document_id=scope.document_id,
            runner_user_id=scope.owner_id,
            active_groups=("WB",),
            flow_run_id=flow_run_id,
            origin_session_id=origin_session_id,
            conversation_summary="One negated proposal",
            db=db,
        )

        assert len(result.review_session_ids) == 1
        session_id = result.review_session_ids[0]
        candidates = list(
            db.scalars(select(CurationCandidate).where(CurationCandidate.session_id == session_id))
        )
        assert len(candidates) == 1

        from src.lib.curation_workspace.session_queries import get_session_workspace

        workspace_payload = get_session_workspace(db, session_id, owner_sub=scope.owner_id)
        assert workspace_payload.workspace.candidates[0].has_active_validators is False

        formats = workspace_payload.workspace.session.workspace_download_formats
        assert list(formats.values()) == ["JSON", "TSV"]

        def export(target):
            return submission_preview(
                db, session_id,
                CurationSubmissionPreviewRequest(
                    session_id=str(session_id), mode=SubmissionMode.EXPORT, target_key=target,
                ),
                actor_claims={"sub": scope.owner_id},
            ).submission

        row = candidates[0].domain_envelope
        db.commit()
        envelope = domain_envelope_from_extraction_result(record, stored=False)
        envelope = runtime.capture_extraction(
            scope=scope,
            producer_id=uuid4().hex,
            typed=envelope.model_dump(mode="json"),
            envelope=envelope,
            provenance={},
        )
        scope_id = admission.create_scope(
            scope, operation_id=uuid4().hex, kind="discovered_document_run", targets=0, episodes=0
        )
        original_episode = await _publish_reviewed_extraction(scope, envelope, row, scope_id)
        db.expire_all()
        assert export("review_export_bundle").payload is None  # still pending in workspace
        note = 'Curator note with a tab\tand a newline\n"quoted"'
        edit = patch_envelope_field(
            db, session_id,
            CurationEnvelopeFieldPatchRequest(
                session_id=str(session_id), envelope_id=row.envelope_id, expected_revision=row.revision,
                object_id=candidates[0].object_id, field_path="note", value=note,
            ),
            {"sub": scope.owner_id},
        )
        assert edit.accepted
        decision = decide_candidate(
            db,
            candidates[0].id,
            CurationCandidateDecisionRequest(
                session_id=str(session_id),
                candidate_id=str(candidates[0].id),
                action=CurationCandidateAction.ACCEPT,
            ),
            {"sub": scope.owner_id},
        )
        # A curator edit invalidates the prior publication. Confirm the edited source.
        assert export("review_export_bundle").payload is None
        db.commit()
        envelope = DomainEnvelope.model_validate(row.envelope_json)
        await _publish_reviewed_extraction(scope, envelope, row, scope_id, predecessor=original_episode)
        db.expire_all()
        for label in ("Pending tag", "Rejected tag"):
            record = create_manual_candidate(
                db, session_id,
                CurationManualCandidateCreateRequest(
                    session_id=str(session_id), adapter_key="topic_entity_tag",
                    display_label=label, draft=decision.candidate.draft,
                ),
                actor_claims={"sub": scope.owner_id},
            ).candidate
            if label == "Rejected tag":
                decide_candidate(
                    db, record.candidate_id,
                    CurationCandidateDecisionRequest(
                        session_id=str(session_id), candidate_id=record.candidate_id,
                        action=CurationCandidateAction.REJECT,
                    ),
                    {"sub": scope.owner_id},
                )
        bundle = export("review_export_bundle")
        assert [item.ready for item in bundle.readiness] == [True], [item.blocking_reasons for item in bundle.readiness]
        assert bundle.payload.candidate_ids == [decision.candidate.candidate_id]
        assert "Pending tag" not in bundle.payload.payload_text
        assert "Rejected tag" not in bundle.payload.payload_text
        exported = json.loads(bundle.payload.payload_text)
        candidate, = exported["domain_envelope_candidates"]
        snapshot, = exported["domain_envelopes"]
        published_object, = snapshot["extracted_objects"]
        assert candidate["projection_ref"]["envelope_revision"] == snapshot["envelope_revision"] == row.revision
        assert "candidate_metadata" not in candidate["metadata"]
        assert "display_label" not in candidate
        assert "secondary_label" not in candidate
        assert candidate["payload"] == candidate["object"]["payload"] == published_object["payload"]
        tag = candidate["payload"]
        assert tag["note"] == note
        assert tag["negated"] is True
        assert tag["rationale"] == "No expression data."
        tsv = export("topic_entity_tag_tsv").payload
        assert list(csv.reader(io.StringIO(tsv.payload_text), dialect="excel-tab")) == [
            ["topic", "mod", "negated", "note", "rationale", "evidence"],
            [tag["topic"], "WB", "true", note, tag["rationale"], "[]"],
        ]

        # Guarded ABC direct submit accepts the same published IN_DEVELOPMENT
        # domain-envelope record (no definition_state blocker).
        import httpx
        from agr_ai_curation_alliance.domain_packs.topic_entity_tag import (
            TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            TopicTagAbcSubmissionAdapter,
        )
        from src.lib.curation_workspace import session_submission_service as sub_service
        from src.lib.curation_workspace.submission_adapters import (
            SubmissionAdapterRegistry,
            SubmissionAuthContext,
        )
        from src.models.sql.pdf_document import PDFDocument
        from src.schemas.curation_workspace import (
            CurationSubmissionExecuteRequest,
            CurationSubmissionStatus,
        )

        doc = db.get(PDFDocument, scope.document_id)
        assert doc is not None
        doc.source_provider_reference_curie = "AGRKB:101000000055784"
        db.add(doc)
        db.commit()

        monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "true")
        monkeypatch.setenv(
            "ABC_TOPIC_TAG_SUBMISSION_BASE_URL",
            "https://stage-literature-rest.alliancegenome.org",
        )
        abc_posts: list[dict] = []

        def _abc_handler(req: httpx.Request) -> httpx.Response:
            if req.method == "GET":
                return httpx.Response(
                    200,
                    json={
                        "mod_corpus_associations": [
                            {"mod_abbreviation": "WB", "corpus": True}
                        ]
                    },
                )
            body = json.loads(req.content.decode("utf-8"))
            abc_posts.append(body)
            return httpx.Response(
                201,
                json={
                    "topic_entity_tag_id": 5234999,
                    "outcome": "created",
                    "replaced": False,
                    "deleted_tag_ids": [],
                    "tag": {
                        "topic_entity_tag_id": 5234999,
                        "reference_curie": body["reference_curie"],
                        "topic": body["topic"],
                        "negated": body["negated"],
                        "note": body.get("note"),
                    },
                },
            )

        transport = httpx.MockTransport(_abc_handler)
        abc_adapter = TopicTagAbcSubmissionAdapter(
            http_client_factory=lambda timeout: httpx.Client(
                transport=transport,
                timeout=httpx.Timeout(timeout),
                follow_redirects=False,
            )
        )
        monkeypatch.setattr(
            sub_service,
            "_submission_adapter_registry",
            lambda: SubmissionAdapterRegistry(adapters=(abc_adapter,)),
        )

        auth_ctx = SubmissionAuthContext(
            bearer_token="curator-lifecycle-token",
            authorized_group_ids=("WB",),
        )
        wb_claims = {"sub": scope.owner_id, "cognito:groups": ["WormBaseCurator"]}
        direct_preview = submission_preview(
            db,
            session_id,
            CurationSubmissionPreviewRequest(
                session_id=str(session_id),
                mode=SubmissionMode.DIRECT_SUBMIT,
                candidate_ids=[decision.candidate.candidate_id],
            ),
            actor_claims=wb_claims,
            auth_context=auth_ctx,
        )
        assert direct_preview.submission.target_key == TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY
        assert direct_preview.submission.status is CurationSubmissionStatus.PREVIEW_READY
        assert direct_preview.submission.readiness[0].ready is True

        executed = sub_service.execute_submission(
            db,
            session_id,
            CurationSubmissionExecuteRequest(
                session_id=str(session_id),
                idempotency_key=direct_preview.submission.submission_id,
                preview_proof=direct_preview.preview_proof,
                target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
                candidate_ids=[decision.candidate.candidate_id],
            ),
            actor_claims=wb_claims,
            auth_context=auth_ctx,
        )
        assert executed.submission.status is CurationSubmissionStatus.ACCEPTED
        assert executed.submission.external_reference == "5234999"
        assert abc_posts == [
            {
                "reference_curie": "AGRKB:101000000055784",
                "topic": tag["topic"],
                "mod_abbreviation": "WB",
                "negated": True,
                "note": note,
            }
        ]
        db.rollback()

    assert decision.candidate.status.value == "accepted"
    assert decision.candidate.has_active_validators is False


@pytest.mark.asyncio
async def test_accepting_a_record_with_no_validators_does_not_skip_the_review_export_needs(
    scope, migrated, monkeypatch
):
    from sqlalchemy import select

    from agr_ai_curation_alliance.tools import generic_builder_tools as generic_tools
    from src.lib.curation_workspace.bootstrap_service import run_flow_curation_handoff
    from src.lib.curation_workspace.export_adapters.json_bundle import (
        DEFAULT_JSON_BUNDLE_TARGET_KEY,
    )
    from src.lib.curation_workspace.extraction_results import persist_extraction_result
    from src.lib.curation_workspace.models import CurationCandidate
    from src.lib.curation_workspace.session_mutation_service import decide_candidate
    from src.lib.curation_workspace.session_queries import get_session_workspace
    from src.lib.curation_workspace.session_submission_service import submission_preview
    from src.models.sql.database import SessionLocal
    from src.schemas.curation_workspace import (
        CurationCandidateAction,
        CurationCandidateDecisionRequest,
        CurationExtractionPersistenceRequest,
        CurationExtractionSourceKind,
        CurationSubmissionPreviewRequest,
        SubmissionMode,
    )

    workspace = ExtractionBuilderWorkspace(
        run_id=f"generic-{uuid4()}", domain_pack_id="generic", agent_id="pdf_extraction"
    )
    evidence_id = str(uuid4())
    evidence = [
        {
            "evidence_record_id": evidence_id,
            "entity": "finding",
            "verified_quote": "LAG-2 protein declined within one hour.",
            "page": 1,
            "section": "Results",
            "chunk_id": str(uuid4()),
        }
    ]
    monkeypatch.setattr(generic_tools, "get_active_extraction_builder_workspace", lambda: workspace)
    monkeypatch.setattr(generic_tools, "get_active_evidence_records_snapshot", lambda: evidence)
    monkeypatch.setattr(generic_tools, "write_extraction_trace_event", lambda **_event: None)
    staged = [
        generic_tools._stage_generic_object_impl(
            class_key="generic:generic_claim",
            label=label,
            evidence_record_ids=[evidence_id],
            classification_notes=["A paper-level finding."],
            rationale="The paper states this in its Results.",
            payload={"claim_text": f"{label} was reported."},
        )
        for label in ("first finding", "second finding")
    ]
    assert all(result.status == "ok" for result in staged), staged
    finalized = generic_tools._finalize_generic_extraction_impl(
        [result.data["candidate_id"] for result in staged]
    )
    assert finalized.status == "ok", finalized

    flow_run_id = str(uuid4())
    origin_session_id = str(uuid4())
    with SessionLocal() as db:
        record = persist_extraction_result(
            CurationExtractionPersistenceRequest(
                document_id=scope.document_id,
                agent_key="pdf_extraction",
                adapter_key="generic",
                source_kind=CurationExtractionSourceKind.FLOW,
                flow_run_id=flow_run_id,
                origin_session_id=origin_session_id,
                user_id=scope.owner_id,
                candidate_count=len(staged),
                payload_json=workspace.finalization.payload,
            ),
            db=db,
        ).extraction_result
        db.commit()
        result = await run_flow_curation_handoff(
            extraction_results=[record],
            document_id=scope.document_id,
            runner_user_id=scope.owner_id,
            active_groups=("WB",),
            flow_run_id=flow_run_id,
            origin_session_id=origin_session_id,
            conversation_summary="Two findings",
            db=db,
        )
        session_id = result.review_session_ids[0]
        candidates = list(
            db.scalars(select(CurationCandidate).where(CurationCandidate.session_id == session_id))
        )
        assert len(candidates) == 2
        accepted, pending = candidates
        accepted_id, pending_id = str(accepted.id), str(pending.id)

        payload = get_session_workspace(db, session_id, owner_sub=scope.owner_id)
        assert {item.has_active_validators for item in payload.workspace.candidates} == {False}

        decide_candidate(
            db,
            accepted.id,
            CurationCandidateDecisionRequest(
                session_id=str(session_id),
                candidate_id=accepted_id,
                action=CurationCandidateAction.ACCEPT,
            ),
            {"sub": scope.owner_id},
        )
        response = submission_preview(
            db,
            session_id,
            CurationSubmissionPreviewRequest(
                session_id=str(session_id),
                mode=SubmissionMode.EXPORT,
                target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
                include_payload=True,
            ),
            actor_claims={"sub": scope.owner_id},
        )
        db.rollback()

    # This fixture never runs the validation review, so nothing was published.
    publication = "Explicit review and selected-value publication are required."
    reasons = {item.candidate_id: item.blocking_reasons for item in response.submission.readiness}
    assert reasons[accepted_id] == [publication]
    assert reasons[pending_id] == ["Candidate is still pending curator review.", publication]
    assert not any(item.ready for item in response.submission.readiness)
