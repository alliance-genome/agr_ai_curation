"""Real PostgreSQL persistence tests for delegated workspace revalidation & history.

Covers KANBAN-2375 / ALL-2029:
- Single-row and session-level Workspace Revalidate on AllelePaperEvidenceAssociation
  traversing declared validation_result_binding_id ownership over object_refs to
  AlleleMention and executing allele_mention_reference_validation with curator guidance.
- Validation History tab surfacing AlleleMention attempts/completions/decisions when
  queried for the parent AllelePaperEvidenceAssociation (active and retired), and
  authorizing curator decisions only on owned targets.
- Sanitized diagnostic failure details preserved in workspace operation outcomes
  and TraceReview events without leaking secrets.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from src.lib.curation_workspace import (
    review_history_service as history,
    review_operations as operations,
)
from src.lib.curation_workspace.adapter_registry import resolve_curation_domain_pack_by_id
from src.lib.curation_workspace.models import (
    CurationCandidate,
    CurationReviewSession,
    DomainEnvelopeModel,
)
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    write_domain_envelope_checkpoint,
)
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.lib.domain_packs.validator_dispatch import (
    ValidatorRuntimeContext,
    dispatch_validator_jobs,
    prepare_validator_dispatch,
)
from src.lib.validation_history import projection, runtime, selections, store as h
from src.lib.validation_review import admission, validator_adapter
from src.models.sql.validation_history import ValidationFact
from src.models.sql.validation_review import WorkspaceReviewOperation
from src.schemas.curation_workspace import CurationCandidateSource
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    DomainEnvelopeStatus,
    ObjectRef,
)
from src.schemas.domain_validator import (
    DomainValidationRequest,
    DomainValidatorResultBase,
    ValidatorCandidate,
)
from src.schemas.workspace_review import WorkspaceReviewDecisionRequest
from tests.integration.persistence.test_validation_history import (
    migrated as migrated,
    scope as scope,
)


def _allele_envelope(envelope_id: str) -> DomainEnvelope:
    return DomainEnvelope(
        envelope_id=envelope_id,
        domain_pack_id="agr.alliance.allele",
        domain_pack_version="0.1.2",
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="Reference",
                object_role="validated_reference",
                pending_ref_id="paper-reference-1",
                payload={"title": "Mouse intestinal Reg isoforms"},
            ),
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                object_role="metadata_only",
                pending_ref_id="allele-mention-il22",
                payload={
                    "mention": {"text": "Il22tm1.1(icre)Stck/J"},
                    "associated_gene": {"symbol": "Il22"},
                    "taxon": {"curie": "NCBITaxon:10090"},
                    "source_mentions": ["Il22tm1.1(icre)Stck/J"],
                    "allele": {
                        "primary_external_id": None,
                        "allele_symbol": None,
                        "taxon": None,
                        "mention": "Il22tm1.1(icre)Stck/J",
                        "resolution_state": "unresolved",
                        "lookup_outcome": "not_validated",
                    },
                },
                evidence_record_ids=["ev-il22"],
            ),
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                object_role="metadata_only",
                pending_ref_id="allele-mention-kras",
                payload={
                    "mention": {"text": "KrasLSL-G12D"},
                    "associated_gene": {"symbol": "Kras"},
                    "taxon": {"curie": "NCBITaxon:10090"},
                    "source_mentions": ["KrasLSL-G12D"],
                    "allele": {
                        "primary_external_id": None,
                        "allele_symbol": None,
                        "taxon": None,
                        "mention": "KrasLSL-G12D",
                        "resolution_state": "unresolved",
                        "lookup_outcome": "not_validated",
                    },
                },
                evidence_record_ids=["ev-kras"],
            ),
            CuratableObjectEnvelope(
                object_type="EvidenceQuote",
                object_role="metadata_only",
                pending_ref_id="evidence-quote-il22",
                payload={
                    "evidence_record_id": "ev-il22",
                    "verified_quote": "Il22tm1.1(icre)Stck/J mice were purchased from JAX.",
                },
                evidence_record_ids=["ev-il22"],
            ),
            CuratableObjectEnvelope(
                object_type="EvidenceQuote",
                object_role="metadata_only",
                pending_ref_id="evidence-quote-kras",
                payload={
                    "evidence_record_id": "ev-kras",
                    "verified_quote": "KrasLSL-G12D mice were purchased from JAX.",
                },
                evidence_record_ids=["ev-kras"],
            ),
            CuratableObjectEnvelope(
                object_type="AllelePaperEvidenceAssociation",
                object_role="curatable_unit",
                pending_ref_id="assoc-il22",
                payload={
                    "association_kind": "allele_paper_evidence",
                    "allele_identifier": None,
                    "allele_label": None,
                    "allele_taxon": None,
                    "mention": "Il22tm1.1(icre)Stck/J",
                    "resolution_state": "unresolved",
                    "lookup_outcome": "not_validated",
                    "evidence_record_ids": ["ev-il22"],
                },
                object_refs=[
                    ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                    ObjectRef(pending_ref_id="allele-mention-il22", object_type="AlleleMention"),
                    ObjectRef(pending_ref_id="evidence-quote-il22", object_type="EvidenceQuote"),
                ],
                evidence_record_ids=["ev-il22"],
            ),
            CuratableObjectEnvelope(
                object_type="AllelePaperEvidenceAssociation",
                object_role="curatable_unit",
                pending_ref_id="assoc-kras",
                payload={
                    "association_kind": "allele_paper_evidence",
                    "allele_identifier": None,
                    "allele_label": None,
                    "allele_taxon": None,
                    "mention": "KrasLSL-G12D",
                    "resolution_state": "unresolved",
                    "lookup_outcome": "not_validated",
                    "evidence_record_ids": ["ev-kras"],
                },
                object_refs=[
                    ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                    ObjectRef(pending_ref_id="allele-mention-kras", object_type="AlleleMention"),
                    ObjectRef(pending_ref_id="evidence-quote-kras", object_type="EvidenceQuote"),
                ],
                evidence_record_ids=["ev-kras"],
            ),
        ],
        metadata={
            "evidence_records": [
                {
                    "evidence_record_id": "ev-il22",
                    "verified_quote": "Il22tm1.1(icre)Stck/J mice were purchased from JAX.",
                    "entity": "Il22tm1.1(icre)Stck/J",
                    "chunk_id": "chunk-il22",
                    "page": 4,
                    "section": "Methods",
                },
                {
                    "evidence_record_id": "ev-kras",
                    "verified_quote": "KrasLSL-G12D mice were purchased from JAX.",
                    "entity": "KrasLSL-G12D",
                    "chunk_id": "chunk-kras",
                    "page": 4,
                    "section": "Methods",
                },
            ]
        },
    )


def _initial_unresolved_runner(request: DomainValidationRequest, **_kwargs) -> DomainValidatorResultBase:
    mention = request.selected_inputs.get("mention")
    if mention == "Il22tm1.1(icre)Stck/J":
        return DomainValidatorResultBase(
            request_id=request.request_id,
            validator_binding_id=request.validator_binding_id,
            validator_agent=request.validator_agent,
            target=request.target,
            status="unresolved",
            resolved_values={},
            resolved_objects=[],
            missing_expected_fields=["curie", "symbol", "taxon"],
            lookup_attempts=[],
            explanation="MGI:5632146 matches symbol apart from /J suffix.",
            curator_message="Plausible candidate: MGI:5632146.",
            candidates=[
                ValidatorCandidate(
                    value="MGI:5632146",
                    label="Il22<tm1.1(icre)Stck>",
                    details={
                        "scientific_assessment": {
                            "disposition": "plausible",
                            "explanation": "Official MGI symbol matches apart from /J suffix.",
                        }
                    },
                )
            ],
        )
    return DomainValidatorResultBase(
        request_id=request.request_id,
        validator_binding_id=request.validator_binding_id,
        validator_agent=request.validator_agent,
        target=request.target,
        status="unresolved",
        resolved_values={},
        resolved_objects=[],
        missing_expected_fields=["curie", "symbol", "taxon"],
        lookup_attempts=[],
        explanation="Multiple Kras LSL-G12D candidates exist.",
        curator_message="Review Kras candidates.",
        candidates=[
            ValidatorCandidate(
                value="MGI:2429948",
                label="Kras<tm4Tyj>",
                details={
                    "scientific_assessment": {
                        "disposition": "plausible",
                        "explanation": "Top Kras LSL-G12D candidate.",
                    }
                },
            )
        ],
    )


@pytest.fixture
def allele_workspace(scope, monkeypatch):
    from auth_runtime.base import AuthPrincipal

    monkeypatch.setattr(
        "src.lib.curation_workspace.review_authorization.get_current_subject_resolver",
        lambda: (
            lambda subject: AuthPrincipal(
                subject=subject, provider="fixture", groups=[]
            )
        ),
    )
    monkeypatch.setattr(
        validator_adapter,
        "binding_contract",
        lambda match: {"binding_id": match.binding.binding_id},
    )

    pack = resolve_curation_domain_pack_by_id("agr.alliance.allele")
    assert pack is not None
    raw = _allele_envelope(f"env-allele-{uuid4().hex[:8]}")
    captured = runtime.capture_extraction(
        scope=scope,
        producer_id="allele_extractor",
        typed=raw.model_dump(mode="json"),
        envelope=raw,
        provenance={"agent_key": "allele_extractor", "source_document": {"document_id": scope.document_id}},
    )
    aid = captured.metadata["validation_history"]["artifact_id"]
    ctx = ValidatorRuntimeContext(
        document_id=scope.document_id,
        user_id=scope.owner_id,
        authenticated_groups=(),
    )
    plan = prepare_validator_dispatch(captured, pack, runtime_context=ctx)
    episode_id = plan.envelope.metadata["review_episode_id"]
    run_scope = admission.create_scope(
        scope,
        operation_id=f"init-scope-{uuid4().hex}",
        kind="document_run",
        targets=len(plan.initial_jobs),
        episodes=1,
    )
    admission.attach_episode(
        scope,
        artifact_id=aid,
        episode_id=episode_id,
        scope_id=run_scope,
    )
    dispatched = dispatch_validator_jobs(
        list(plan.initial_jobs),
        history_binding=plan.history_binding,
        runner=_initial_unresolved_runner,
        runtime_context=ctx,
    )
    from src.lib.validation_history.candidates import retain_candidates

    retained = retain_candidates(
        plan.envelope,
        list(dispatched.materialization_inputs),
        scope=plan.history_binding.scope,
        source_envelope_revision=1,
    )
    dispatched_envelope = retained.envelope

    # Accept all obligations in the initial episode (mirrors completed flow run).
    with h.SessionLocal.begin() as db:
        ep = h._fact(db, aid, episode_id, kind="review_episode")
        body = selections.effective_episode(db, ep)
        completions_by_target = {}
        for attempt in db.scalars(
            select(ValidationFact).where(
                ValidationFact.artifact_id == aid, ValidationFact.kind == "attempt"
            )
        ):
            completion = db.scalar(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == aid,
                    ValidationFact.kind == "completion",
                    ValidationFact.parent_id == attempt.id,
                )
            )
            if completion is not None:
                completions_by_target[attempt.target_id] = completion.id

        entries = []
        for obligation in body["obligations"]:
            tid = obligation["target_id"]
            subject = (
                completions_by_target[tid]
                if obligation["mode"] == "validation"
                else "baseline"
            )
            entries.append(
                {
                    "target_id": tid,
                    "expected_version": h._current(db, aid, tid)["version"],
                    "action": "accept",
                    "subject": subject,
                    "reason": "Initial review accepted",
                }
            )
        selections.decide_episode_in_transaction(
            db,
            scope,
            aid,
            episode_id=episode_id,
            operation_id=f"init-accept-{uuid4().hex}",
            actor={"type": "agent", "id": "supervisor"},
            entries=entries,
        )
        manifest = selections.manifest_in_transaction(db, scope, aid, episode_id=episode_id)
        assert manifest["ready"]
        rebuilt = projection.rebuild_selected_envelope(
            db,
            scope,
            aid,
            envelope=dispatched_envelope,
            manifest=manifest,
            domain_pack=pack,
            history=dispatched_envelope.history,
        )
        pinned = projection.pin_publication_in_transaction(
            db,
            scope,
            aid,
            operation_id=f"init-pub-{uuid4().hex}",
            manifest=manifest,
            envelope=rebuilt,
            envelope_revision=1,
        )
        session = CurationReviewSession(
            adapter_key="allele",
            document_id=UUID(scope.document_id),
            created_by_id=scope.owner_id,
            prepared_at=datetime.now(timezone.utc),
        )
        db.add(session)
        db.flush()
        written = write_domain_envelope_checkpoint(
            db,
            DomainEnvelopeCheckpointRequest(
                project_key="alliance",
                adapter_key="allele",
                envelope=pinned,
                expected_revision=0,
                document_id=UUID(scope.document_id),
                session_id=session.id,
                authenticated_groups=(),
                curator_authority_groups=(),
            ),
        )

        il22_cand = CurationCandidate(
            session=session,
            adapter_key="allele",
            source=CurationCandidateSource.EXTRACTED,
            envelope_id=pinned.envelope_id,
            object_id="assoc-il22",
            envelope_revision=written.revision,
        )
        kras_cand = CurationCandidate(
            session=session,
            adapter_key="allele",
            source=CurationCandidateSource.EXTRACTED,
            envelope_id=pinned.envelope_id,
            object_id="assoc-kras",
            envelope_revision=written.revision,
        )
        db.add_all([il22_cand, kras_cand])
        db.flush()

        # Identify the two AlleleMention binding targets for assertions.
        target_facts = list(
            db.scalars(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
                )
            )
        )
        mention_targets = {}
        for fact in target_facts:
            fbody = h._content(db, fact)
            if fbody.get("binding_id") == "allele_mention_reference_validation":
                obj_target = h._fact(db, aid, fbody["object_target"], kind="target")
                mention_targets[h._content(db, obj_target)["object_ref"]] = fact.id

        return SimpleNamespace(
            aid=aid,
            pack=pack,
            envelope=pinned,
            episode_id=episode_id,
            session_id=str(session.id),
            il22_cid=str(il22_cand.id),
            kras_cid=str(kras_cand.id),
            il22_binding_target=mention_targets["allele-mention-il22"],
            kras_binding_target=mention_targets["allele-mention-kras"],
        )


@pytest.mark.asyncio
async def test_single_row_allele_revalidate_dispatches_mention_validator_with_guidance(
    scope, allele_workspace, monkeypatch
):
    guidance = "If paper wording matches official MGI symbol ignoring superscript, resolve it."
    with h.SessionLocal.begin() as db:
        saved = operations.submit(
            db,
            owner_id=scope.owner_id,
            session_id=allele_workspace.session_id,
            request_id=str(uuid4()),
            candidate_ids=[allele_workspace.il22_cid],
            guidance=guidance,
            groups=[],
        )
        row = db.get(WorkspaceReviewOperation, saved["operation_id"])
        row.state, row.lease_token = "preparing", "lease-il22"

    _, _, prepared = operations.prepare(saved["operation_id"], "lease-il22")
    assert len(prepared) == 1
    assert prepared[0]["targets"] == 1

    episode_id = prepared[0]["episode_id"]
    plan_ref = prepared[0]["plan_ref"]
    with h.SessionLocal() as db:
        ep_body = h._content(db, h._fact(db, allele_workspace.aid, episode_id))
        assert allele_workspace.il22_binding_target in ep_body["review_target_ids"]
        assert allele_workspace.kras_binding_target not in ep_body["review_target_ids"]
        assert allele_workspace.kras_binding_target in ep_body["retained_episode_ids"]
        assert allele_workspace.il22_binding_target not in ep_body["retained_episode_ids"]

        plan_body = h._content(db, h._fact(db, allele_workspace.aid, plan_ref))
        assert len(plan_body["initial_requests"]) == 1
        frozen_req = plan_body["initial_requests"][0]
        assert frozen_req["target_id"] == allele_workspace.il22_binding_target
        assert guidance in (frozen_req["request"].get("validation_guidance") or "")

    # Execute ValidatorAdapter.initial() against a stubbed runner to prove the full
    # specialist_context + workspace_revalidation_request + attempt/completion path works.
    executed_requests: list[DomainValidationRequest] = []

    def resolved_il22_runner(request: DomainValidationRequest, **_kwargs) -> DomainValidatorResultBase:
        executed_requests.append(request)
        reconsideration = validator_adapter.RECONSIDERATION_INPUT.get()
        assert reconsideration is not None
        parent_entries = reconsideration["context"]["specialist_context"]["supervisor_request"][
            "parent_decision"
        ]["entries"]
        assert any(entry["reason"] == guidance for entry in parent_entries)
        return DomainValidatorResultBase(
            request_id=request.request_id,
            validator_binding_id=request.validator_binding_id,
            validator_agent=request.validator_agent,
            target=request.target,
            status="resolved",
            resolved_values={
                "curie": "MGI:5632146",
                "symbol": "Il22<tm1.1(icre)Stck>",
                "taxon": "NCBITaxon:10090",
            },
            resolved_objects=[],
            missing_expected_fields=[],
            candidates=[],
            lookup_attempts=[],
            explanation="Resolved unique official MGI symbol MGI:5632146.",
            curator_message="Resolved to MGI:5632146.",
        )

    monkeypatch.setattr(
        validator_adapter,
        "_default_package_scoped_validator_runner",
        lambda: resolved_il22_runner,
    )
    monkeypatch.setattr(
        validator_adapter,
        "_default_package_scoped_validator_batch_runner",
        lambda: (lambda reqs, **kw: [resolved_il22_runner(r, **kw) for r in reqs]),
    )

    adapter = validator_adapter.ValidatorAdapter(
        scope,
        allele_workspace.aid,
        episode_id,
        plan_ref,
        authenticated_groups=(),
    )
    await adapter.initial()

    assert len(executed_requests) == 1
    assert executed_requests[0].selected_inputs["mention"] == "Il22tm1.1(icre)Stck/J"
    assert guidance in (executed_requests[0].validation_guidance or "")

    # Confirm a new completion was persisted for Il22 only, not Kras.
    with h.SessionLocal() as db:
        il22_attempts = list(
            db.scalars(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == allele_workspace.aid,
                    ValidationFact.kind == "attempt",
                    ValidationFact.target_id == allele_workspace.il22_binding_target,
                )
            )
        )
        kras_attempts = list(
            db.scalars(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == allele_workspace.aid,
                    ValidationFact.kind == "attempt",
                    ValidationFact.target_id == allele_workspace.kras_binding_target,
                )
            )
        )
        assert len(il22_attempts) == 2
        assert len(kras_attempts) == 1


def test_session_level_allele_revalidate_schedules_all_linked_mentions(
    scope, allele_workspace
):
    guidance = "Revalidate every allele in this session."
    with h.SessionLocal.begin() as db:
        saved = operations.submit(
            db,
            owner_id=scope.owner_id,
            session_id=allele_workspace.session_id,
            request_id=str(uuid4()),
            candidate_ids=[],
            guidance=guidance,
            groups=[],
        )
        row = db.get(WorkspaceReviewOperation, saved["operation_id"])
        row.state, row.lease_token = "preparing", "lease-all"

    _, _, prepared = operations.prepare(saved["operation_id"], "lease-all")
    assert len(prepared) == 1
    assert prepared[0]["targets"] == 2

    plan_ref = prepared[0]["plan_ref"]
    with h.SessionLocal() as db:
        plan_body = h._content(db, h._fact(db, allele_workspace.aid, plan_ref))
        scheduled_targets = {req["target_id"] for req in plan_body["initial_requests"]}
        assert scheduled_targets == {
            allele_workspace.il22_binding_target,
            allele_workspace.kras_binding_target,
        }
        assert all(
            guidance in (req["request"].get("validation_guidance") or "")
            for req in plan_body["initial_requests"]
        )


def test_validation_history_surfaces_linked_allele_mention_completions_and_scoping(
    scope, allele_workspace
):
    with h.SessionLocal() as db:
        il22_page = history.history_page(
            db, allele_workspace.il22_cid, owner_id=scope.owner_id
        )
        kras_page = history.history_page(
            db, allele_workspace.kras_cid, owner_id=scope.owner_id
        )

    il22_completions = [
        entry for entry in il22_page["entries"] if entry["kind"] == "completion"
    ]
    kras_completions = [
        entry for entry in kras_page["entries"] if entry["kind"] == "completion"
    ]
    assert len(il22_completions) == 1
    assert len(kras_completions) == 1
    assert "MGI:5632146" in repr(il22_completions[0]["answer"])
    assert "MGI:2429948" not in repr(il22_completions[0]["answer"])
    assert "MGI:2429948" in repr(kras_completions[0]["answer"])
    assert "MGI:5632146" not in repr(kras_completions[0]["answer"])
    assert il22_completions[0]["choices"][0]["decision_unit_id"] == (
        allele_workspace.il22_binding_target
    )
    assert il22_completions[0]["answer_states"][0]["selected"] is True

    # Retired parent association rows still expose linked AlleleMention history via immutable facts.
    retired_envelope = allele_workspace.envelope.model_copy(
        update={
            "extracted_objects": [
                obj
                for obj in allele_workspace.envelope.extracted_objects
                if obj.pending_ref_id != "assoc-il22"
            ]
        }
    )
    with h.SessionLocal() as db:
        retired_targets = history.record_targets(
            db, retired_envelope, allele_workspace.aid, "assoc-il22"
        )
    assert allele_workspace.il22_binding_target in retired_targets
    assert allele_workspace.kras_binding_target not in retired_targets


def test_history_decide_authorizes_owned_allele_mention_and_blocks_sibling(
    scope, allele_workspace, monkeypatch
):
    with h.SessionLocal() as db:
        il22_page = history.history_page(
            db, allele_workspace.il22_cid, owner_id=scope.owner_id
        )
        kras_page = history.history_page(
            db, allele_workspace.kras_cid, owner_id=scope.owner_id
        )

    il22_choice = [
        entry for entry in il22_page["entries"] if entry["kind"] == "completion"
    ][0]["choices"][0]
    kras_choice = [
        entry for entry in kras_page["entries"] if entry["kind"] == "completion"
    ][0]["choices"][0]

    # Attempting to decide Kras's AlleleMention via Il22's association candidate is rejected.
    with pytest.raises(h.HistoryAccessError, match="outside this workspace record"):
        history.decide(
            allele_workspace.il22_cid,
            owner_id=scope.owner_id,
            groups=(),
            request=WorkspaceReviewDecisionRequest(
                episode_id=il22_page["episode_id"],
                request_id=uuid4(),
                entries=[
                    {
                        "target_id": kras_choice["target_id"],
                        "decision_unit_id": kras_choice["decision_unit_id"],
                        "expected_version": kras_choice["expected_version"],
                        "action": "defer",
                        "reason": "Wrong row",
                        "logical_attempt_id": kras_choice["logical_attempt_id"],
                    }
                ],
            ),
        )

    # Deciding Il22's own linked AlleleMention from Il22's association candidate succeeds.
    monkeypatch.setattr(operations, "refresh_candidate_snapshot", lambda *a, **kw: None)
    decision_result = history.decide(
        allele_workspace.il22_cid,
        owner_id=scope.owner_id,
        groups=(),
        request=WorkspaceReviewDecisionRequest(
            episode_id=il22_page["episode_id"],
            request_id=uuid4(),
            entries=[
                {
                    "target_id": il22_choice["target_id"],
                    "decision_unit_id": il22_choice["decision_unit_id"],
                    "expected_version": il22_choice["expected_version"],
                    "action": "accept",
                    "reason": "Confirmed MGI candidate",
                    "logical_attempt_id": il22_choice["logical_attempt_id"],
                }
            ],
        ),
    )
    assert decision_result["applied"]


@pytest.mark.asyncio
async def test_workspace_operation_failure_persists_sanitized_diagnostics(
    scope, allele_workspace, monkeypatch
):
    from src.lib.observability import runtime as reporting

    class _FakeCognitoError(Exception):
        def __init__(self):
            super().__init__("Bearer SECRET-TOKEN arn:aws:iam::999999999999:role/prod")
            self.response = {
                "Error": {"Code": "AccessDeniedException"},
                "ResponseMetadata": {"HTTPStatusCode": 400},
            }
            self.operation_name = "ListUsers"

    def fail_prepare(*_args):
        raise _FakeCognitoError()

    trace_events = []
    sentry_reports = []
    monkeypatch.setattr(operations, "prepare", fail_prepare)
    monkeypatch.setattr(
        reporting,
        "report_runtime_exception",
        lambda exc, **kw: sentry_reports.append((exc, kw)) or True,
    )
    monkeypatch.setattr(
        "src.lib.openai_agents.extraction_trace_events.write_extraction_trace_event",
        lambda **kw: trace_events.append(kw),
    )

    with h.SessionLocal.begin() as db:
        saved = operations.submit(
            db,
            owner_id=scope.owner_id,
            session_id=allele_workspace.session_id,
            request_id=str(uuid4()),
            candidate_ids=[allele_workspace.il22_cid],
            guidance="Check Il22",
            groups=[],
        )
        row = db.get(WorkspaceReviewOperation, saved["operation_id"])
        row.state, row.lease_token = "preparing", "lease-fail"

    await operations._execute(saved["operation_id"], "lease-fail", "trace-fail-diag")

    with h.SessionLocal() as db:
        row = db.get(WorkspaceReviewOperation, saved["operation_id"])
        assert row.state == "failed"
        diag = row.outcome["diagnostics"]
        assert diag["exception_type"] == "_FakeCognitoError"
        assert diag["error_code"] == "AccessDeniedException"
        assert diag["provider_operation"] == "ListUsers"
        assert diag["http_status"] == 400
        assert diag["origin_function"] == "fail_prepare"
        assert "SECRET-TOKEN" not in repr(row.outcome)
        assert "999999999999" not in repr(row.outcome)

    assert len(sentry_reports) == 1
    safe_exc, sentry_kw = sentry_reports[0]
    assert "AccessDeniedException on ListUsers" in str(safe_exc)
    assert sentry_kw["operation"] == "workspace_review_operation"
    assert sentry_kw["context"]["error_code"] == "AccessDeniedException"
    assert "SECRET-TOKEN" not in repr(sentry_reports)

    assert trace_events
    terminal_event = trace_events[-1]
    assert terminal_event["event_type"] == "validation_review.workspace_operation"
    assert terminal_event["output_summary"]["state"] == "failed"
    assert terminal_event["output_summary"]["diagnostics"]["error_code"] == "AccessDeniedException"
    assert "SECRET-TOKEN" not in repr(terminal_event)


def test_record_targets_preserves_object_id_vs_pending_ref_id_namespaces(scope):
    """A parent referencing pending_ref_id='shared' must never match a sibling with object_id='shared'."""
    pack = resolve_curation_domain_pack_by_id("agr.alliance.allele")
    assert pack is not None
    raw = DomainEnvelope(
        envelope_id=f"env-ns-{uuid4().hex[:8]}",
        domain_pack_id="agr.alliance.allele",
        domain_pack_version="0.1.2",
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                object_role="metadata_only",
                object_id="alpha",
                pending_ref_id="shared",
                payload={"mention": {"text": "Il22tm1.1(icre)Stck/J"}},
            ),
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                object_role="metadata_only",
                object_id="shared",
                payload={"mention": {"text": "KrasLSL-G12D"}},
            ),
            CuratableObjectEnvelope(
                object_type="AllelePaperEvidenceAssociation",
                object_role="curatable_unit",
                pending_ref_id="assoc-parent",
                payload={
                    "association_kind": "allele_paper_evidence",
                    "mention": "Il22tm1.1(icre)Stck/J",
                },
                object_refs=[
                    ObjectRef(pending_ref_id="shared", object_type="AlleleMention"),
                ],
            ),
        ],
    )
    captured = runtime.capture_extraction(
        scope=scope,
        producer_id="allele_extractor",
        typed=raw.model_dump(mode="json"),
        envelope=raw,
        provenance={"agent_key": "allele_extractor"},
    )
    aid = captured.metadata["validation_history"]["artifact_id"]
    ctx = ValidatorRuntimeContext(
        document_id=scope.document_id, user_id=scope.owner_id, authenticated_groups=()
    )
    plan = prepare_validator_dispatch(captured, pack, runtime_context=ctx)

    with h.SessionLocal() as db:
        target_facts = list(
            db.scalars(
                select(ValidationFact).where(
                    ValidationFact.artifact_id == aid, ValidationFact.kind == "target"
                )
            )
        )
        binding_by_obj_ref = {}
        for fact in target_facts:
            fbody = h._content(db, fact)
            if fbody.get("binding_id") == "allele_mention_reference_validation":
                obj_target = h._fact(db, aid, fbody["object_target"], kind="target")
                binding_by_obj_ref[h._content(db, obj_target)["object_ref"]] = fact.id

        # Check both live envelope AND retired-parent (baseline fallback) resolution.
        live_targets = history.record_targets(db, plan.envelope, aid, "assoc-parent")
        assert binding_by_obj_ref["alpha"] in live_targets
        assert binding_by_obj_ref["shared"] not in live_targets

        retired_env = plan.envelope.model_copy(
            update={"extracted_objects": []}
        )
        retired_targets = history.record_targets(db, retired_env, aid, "assoc-parent")
        assert binding_by_obj_ref["alpha"] in retired_targets
        assert binding_by_obj_ref["shared"] not in retired_targets


def test_record_targets_prefers_saved_plan_registry_over_live_pack(
    scope, allele_workspace, monkeypatch
):
    """When a review_chat_plan exists, History reads ownership from that pinned plan."""
    with h.SessionLocal.begin() as db:
        saved = operations.submit(
            db,
            owner_id=scope.owner_id,
            session_id=allele_workspace.session_id,
            request_id=str(uuid4()),
            candidate_ids=[allele_workspace.il22_cid],
            guidance=None,
            groups=[],
        )
        row = db.get(WorkspaceReviewOperation, saved["operation_id"])
        row.state, row.lease_token = "preparing", "lease-plan-pin"
    operations.prepare(saved["operation_id"], "lease-plan-pin")

    # Even if live pack resolution returns None (or changes), the pinned plan governs History.
    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _pack_id: None,
    )
    with h.SessionLocal() as db:
        targets = history.record_targets(
            db, allele_workspace.envelope, allele_workspace.aid, "assoc-il22"
        )
    assert allele_workspace.il22_binding_target in targets
    assert allele_workspace.kras_binding_target not in targets


def test_delegated_curator_overlay_scoping_visibility_and_structural_guard(
    scope, allele_workspace
):
    """Delegated revalidation authorizes only owned binding destinations and surfaces mirrored edits."""
    from src.lib.validation_history import curator_authority

    env = allele_workspace.envelope
    mention = next(
        obj for obj in env.extracted_objects if obj.pending_ref_id == "allele-mention-il22"
    )
    assoc = next(
        obj for obj in env.extracted_objects if obj.pending_ref_id == "assoc-il22"
    )
    mention_target = mention.metadata["validation_history"]["target_id"]
    assoc_target = assoc.metadata["validation_history"]["target_id"]

    # 1) Record an overlay on an UNOWNED field of AlleleMention (associated_gene.symbol)
    #    and an overlay on an OWNED destination field (allele.primary_external_id) with a
    #    mirrored change on AllelePaperEvidenceAssociation.
    unowned_body = curator_authority.bind_patch_anchors(
        env,
        {
            "target_id": mention_target,
            "object_id": "allele-mention-il22",
            "value_path": "associated_gene.symbol",
            "action": "override",
            "atomic": False,
            "changes": [
                {
                    "target_id": mention_target,
                    "path": "associated_gene.symbol",
                    "present": True,
                    "value": "Il22-custom",
                }
            ],
        },
    )
    owned_body = curator_authority.bind_patch_anchors(
        env,
        {
            "target_id": mention_target,
            "object_id": "allele-mention-il22",
            "value_path": "allele.primary_external_id",
            "action": "override",
            "atomic": False,
            "changes": [
                {
                    "target_id": mention_target,
                    "path": "allele.primary_external_id",
                    "present": True,
                    "value": "MGI:5632146",
                },
                {
                    "target_id": assoc_target,
                    "path": "allele_identifier",
                    "present": True,
                    "value": "MGI:5632146",
                },
            ],
        },
    )
    with h.SessionLocal.begin() as db:
        unowned_overlay_id = curator_authority.record_patch(
            db,
            scope,
            allele_workspace.aid,
            event_id=f"ev-unowned-{uuid4().hex}",
            actor_id=scope.owner_id,
            body=unowned_body,
        )
        # Note: atomic=True keeps both changes in one curator_value fact so mirrored
        # association change stays attached to the mention overlay.
        owned_body_atomic = {**owned_body, "atomic": True}
        owned_overlay_id = curator_authority.record_patch(
            db,
            scope,
            allele_workspace.aid,
            event_id=f"ev-owned-{uuid4().hex}",
            actor_id=scope.owner_id,
            body=owned_body_atomic,
        )

    # Parent History pages surface the mirrored curator override on AllelePaperEvidenceAssociation.
    def all_history_entries(db_session):
        collected = []
        cursor = 0
        last_page = None
        while True:
            last_page = history.history_page(
                db_session, allele_workspace.il22_cid, owner_id=scope.owner_id, after=cursor
            )
            collected.extend(last_page["entries"])
            if last_page["next_after"] is None:
                return collected, last_page
            cursor = last_page["next_after"]

    with h.SessionLocal() as db:
        entries, page = all_history_entries(db)
    assert any(entry["id"] == owned_overlay_id and entry["kind"] == "curator_value" for entry in entries)
    assert not any(entry["id"] == unowned_overlay_id for entry in entries)
    assert page["record"]["curator_overrides"]

    # Revalidating the parent association authorizes ONLY the owned overlay (not the unowned
    # associated_gene.symbol overlay on the same AlleleMention).
    registry = DomainPackValidationRegistry.from_domain_pack(allele_workspace.pack)
    matches = registry.match_bindings(env)
    with patch.object(
        curator_authority,
        "_atomic_identity_anchors",
        lambda _db, _aid, body, _cp: [body["anchor"]],
    ):
        updated = selections.declare_envelope_episode(
            runtime.CapturedArtifact(scope, allele_workspace.aid),
            env,
            matches,
            episode_key=str(uuid4()),
            review_object_ids=("assoc-il22",),
            curator_revalidation=[
                {
                    "actor_id": scope.owner_id,
                    "object_id": "assoc-il22",
                    "field_paths": [],
                    "guidance": "Revalidate Il22",
                }
            ],
            object_definitions=registry.object_definitions_by_type,
        )
    ep_id = updated.metadata["review_episode_id"]
    with h.SessionLocal() as db:
        intent_fact = db.scalar(
            select(ValidationFact).where(
                ValidationFact.artifact_id == allele_workspace.aid,
                ValidationFact.kind == "curator_revalidation_intent",
                ValidationFact.parent_id == ep_id,
            )
        )
        assert intent_fact is not None
        intent_body = h._content(db, intent_fact)
        assert owned_overlay_id in intent_body["overlay_ids"]
        assert unowned_overlay_id not in intent_body["overlay_ids"]

    # Recording a curator_revalidation_release for owned_overlay_id is visible on parent History.
    with h.SessionLocal.begin() as db:
        release_fact = h._append(
            db,
            allele_workspace.aid,
            operation_id=f"curator-release-test-{uuid4().hex}",
            kind="curator_revalidation_release",
            parent_id=ep_id,
            body={
                "overlay_ids": [owned_overlay_id],
                "reason": "Explicit curator revalidation accepted",
            },
        )
        entries_after, _ = all_history_entries(db)
    assert any(
        entry["id"] == release_fact.id and entry["kind"] == "curator_revalidation_release"
        for entry in entries_after
    )

    # A non-atomic structural edit on a delegated child's owned destination triggers HistoryConflict.
    structural_body = curator_authority.bind_patch_anchors(
        env,
        {
            "target_id": mention_target,
            "object_id": "allele-mention-il22",
            "value_path": "allele.allele_symbol",
            "action": "override",
            "atomic": False,
            "changes": [
                {
                    "target_id": mention_target,
                    "path": "allele.allele_symbol",
                    "present": True,
                    "value": {"nested": "structural"},
                    "structural": True,
                }
            ],
        },
    )
    with h.SessionLocal.begin() as db:
        curator_authority.record_patch(
            db,
            scope,
            allele_workspace.aid,
            event_id=f"ev-structural-{uuid4().hex}",
            actor_id=scope.owner_id,
            body=structural_body,
        )
    with pytest.raises(h.HistoryConflict, match="structural curator edit"):
        selections.declare_envelope_episode(
            runtime.CapturedArtifact(scope, allele_workspace.aid),
            env,
            matches,
            episode_key=str(uuid4()),
            review_object_ids=("assoc-il22",),
            curator_revalidation=[
                {
                    "actor_id": scope.owner_id,
                    "object_id": "assoc-il22",
                    "field_paths": [],
                    "guidance": "Revalidate Il22",
                }
            ],
            object_definitions=registry.object_definitions_by_type,
        )
