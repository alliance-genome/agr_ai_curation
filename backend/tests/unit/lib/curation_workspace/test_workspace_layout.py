"""Unit tests for workspace layout application, hidden-record visibility, and curator-only 409 guards."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

import src.lib.curation_workspace.bootstrap_service as bootstrap_service
import src.lib.curation_workspace.evidence_service as evidence_service
import src.lib.curation_workspace.record_retirement_service as record_retirement_service
import src.lib.curation_workspace.review_history_service as review_history_service
import src.lib.curation_workspace.session_mutation_service as session_mutation_service
import src.lib.curation_workspace.session_queries as session_queries
import src.lib.curation_workspace.session_submission_service as session_submission_service
import src.lib.curation_workspace.workspace_layout as workspace_layout
import src.lib.validation_history.projection as validation_projection
from src.schemas.curation_workspace import (
    CurationCandidateAction,
    CurationCandidateDecisionRequest,
    CurationCandidateDraftUpdateRequest,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationDraftFieldChange,
    CurationEnvelopeFieldPatchOperation,
    CurationEnvelopeFieldPatchRequest,
    CurationEvidenceResolveRequest,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
    CurationManualEvidenceCreateRequest,
    CurationSessionUpdateRequest,
    CurationValidationCounts,
    CurationValidationFindingWaiveRequest,
    CurationValidationScope,
    CurationValidationSnapshotState,
    CurationValidationSummary,
    CurationBulkAcceptRequest,
    EvidenceAnchor,
    EvidenceAnchorKind,
    EvidenceLocatorQuality,
    EvidenceSupportsDecision,
    SubmissionMode,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _make_candidate(
    *,
    session_id=None,
    order: int = 0,
    display_label: str = "Widget-1",
    status: CurationCandidateStatus = CurationCandidateStatus.PENDING,
    source: CurationCandidateSource = CurationCandidateSource.EXTRACTED,
    envelope_id: str | None = "env-1",
    object_id: str | None = "obj-1",
    envelope_revision: int = 1,
    metadata: dict | None = None,
    draft_fields: list[dict] | None = None,
    validation_counts: dict[str, int] | None = None,
):
    cid = uuid4()
    sid = session_id or uuid4()
    now = _now()
    draft = SimpleNamespace(
        id=uuid4(),
        candidate_id=cid,
        adapter_key="generic",
        version=1,
        title=display_label,
        summary=None,
        fields=draft_fields or [],
        notes=None,
        created_at=now,
        updated_at=now,
        last_saved_at=now,
        draft_metadata={},
    )
    snapshots = []
    if validation_counts is not None:
        snapshots.append(
            SimpleNamespace(
                id=uuid4(),
                scope=CurationValidationScope.CANDIDATE,
                session_id=sid,
                candidate_id=cid,
                adapter_key="generic",
                envelope_id=envelope_id,
                envelope_revision=envelope_revision,
                state=CurationValidationSnapshotState.COMPLETED,
                field_results={},
                summary=CurationValidationSummary(
                    state=CurationValidationSnapshotState.COMPLETED,
                    counts=CurationValidationCounts(**validation_counts),
                    last_validated_at=now,
                ).model_dump(mode="json"),
                warnings=[],
                requested_at=now,
                completed_at=now,
            )
        )
    return SimpleNamespace(
        id=cid,
        session_id=sid,
        source=source,
        status=status,
        order=order,
        adapter_key="generic",
        display_label=display_label,
        secondary_label=None,
        conversation_summary=None,
        extraction_result_id=None,
        envelope_id=envelope_id,
        object_id=object_id,
        envelope_revision=envelope_revision,
        agent_revision_id=None,
        execution_receipt=None,
        normalized_payload={},
        candidate_metadata=dict(metadata or {}),
        draft=draft,
        evidence_anchors=[],
        validation_snapshots=snapshots,
        domain_envelope=None,
        created_at=now,
        updated_at=now,
        last_reviewed_at=None,
    )


def _make_session(candidates: list, *, adapter_key: str = "generic", workspace_layout_val=None, hidden_candidates: int = 0):
    now = _now()
    sid = candidates[0].session_id if candidates else uuid4()
    return SimpleNamespace(
        id=sid,
        status="new",
        adapter_key=adapter_key,
        profile_key=None,
        document_id=uuid4(),
        flow_run_id="run-1",
        current_candidate_id=candidates[0].id if candidates else None,
        created_by_id="curator-1",
        session_version=1,
        current_candidate_intent_owner=None,
        current_candidate_intent_generation=None,
        notes=None,
        tags=[],
        total_candidates=len(candidates),
        reviewed_candidates=0,
        pending_candidates=len(candidates),
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        hidden_candidates=hidden_candidates,
        workspace_layout=workspace_layout_val,
        rejection_reason=None,
        warnings=[],
        prepared_at=now,
        last_worked_at=None,
        submitted_at=None,
        paused_at=None,
        created_at=now,
        updated_at=now,
        candidates=candidates,
        validation_snapshots=[],
        submissions=[],
        action_log_entries=[],
        execution_revisions=[],
    )


class TestHandoffLayoutApplication:
    @pytest.mark.asyncio
    async def test_run_flow_curation_handoff_forwards_layout_and_skips_reusable_sessions(self, monkeypatch):
        db = Mock()
        db.execute.return_value.all.return_value = []
        record = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id="doc-1",
            adapter_key="generic",
            agent_key="ca_widget",
            source_kind=CurationExtractionSourceKind.FLOW,
            origin_session_id="sess-1",
            trace_id="trace-1",
            flow_run_id="run-1",
            user_id="curator-1",
            candidate_count=2,
            payload_json={"curatable_objects": []},
            created_at=_now(),
            metadata={"execution_context": {"step_id": "step_1"}},
        )
        layout = {"sources": [{"source_node_id": "step_1", "visible_fields": ["object.attribute.source"], "hide_rules": []}]}
        applied_calls = []

        @contextmanager
        def _fake_span(**kwargs):
            yield None

        async def _fake_prep(*args, **kwargs):
            return SimpleNamespace(envelope_refs=[])

        async def _fake_bootstrap(*args, **kwargs):
            return SimpleNamespace(session=SimpleNamespace(session_id="sess-new"))

        monkeypatch.setattr(bootstrap_service, "gen_ai_invoke_agent_span", _fake_span)
        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _fake_prep)
        monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", _fake_bootstrap)
        monkeypatch.setattr(
            workspace_layout,
            "apply_flow_curation_layout_to_session",
            lambda db, *, session_id, curation_layout, extraction_results: applied_calls.append(
                (session_id, curation_layout, len(extraction_results))
            ),
        )

        # Fresh handoff applies layout
        await bootstrap_service.run_flow_curation_handoff(
            extraction_results=[record],
            document_id="doc-1",
            runner_user_id="curator-1",
            flow_run_id="run-1",
            origin_session_id="sess-1",
            conversation_summary=None,
            curation_layout=layout,
            db=db,
        )
        assert applied_calls == [("sess-new", layout, 1)]

        # Reusable handoff skips layout application
        applied_calls.clear()
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: ["sess-reused"],
        )
        res = await bootstrap_service.run_flow_curation_handoff(
            extraction_results=[record],
            document_id="doc-1",
            runner_user_id="curator-1",
            flow_run_id="run-1",
            origin_session_id="sess-1",
            conversation_summary=None,
            curation_layout=layout,
            db=db,
        )
        assert res.review_session_ids == ["sess-reused"]
        assert applied_calls == []

    def test_apply_layout_two_custom_steps_shared_session_scoping_and_counts(self, monkeypatch):
        sid = uuid4()
        res_step1_id = uuid4()
        res_step2_id = uuid4()

        # Candidate 0 (step 1): Widget type = Gadget -> HIDDEN
        c0 = _make_candidate(
            session_id=sid,
            order=0,
            display_label="Hidden Gadget",
            envelope_id="env-step1",
            object_id="obj-0",
            metadata={
                "review_row_metadata": {
                    "workspace_fields": [
                        {"field_path": "attributes.widget_type", "label": "Widget type", "value": "gadget"},
                        {"field_path": "attributes.source", "label": "Source", "value": "Acme"},
                    ]
                }
            },
            validation_counts={"validated": 0, "invalid_format": 1},
        )
        # Candidate 1 (step 1): Widget type = Gear -> VISIBLE
        c1 = _make_candidate(
            session_id=sid,
            order=1,
            display_label="Visible Gear",
            envelope_id="env-step1",
            object_id="obj-1",
            metadata={
                "review_row_metadata": {
                    "workspace_fields": [
                        {"field_path": "attributes.widget_type", "label": "Widget type", "value": "Gear"},
                        {"field_path": "attributes.source", "label": "Source", "value": "Depot"},
                    ]
                }
            },
            validation_counts={"validated": 2, "invalid_format": 0},
        )
        # Candidate 2 (step 2 — NOT in layout.sources): Widget type = Gadget -> STAYS VISIBLE!
        c2 = _make_candidate(
            session_id=sid,
            order=2,
            display_label="Step2 Gadget",
            envelope_id="env-step2",
            object_id="obj-2",
            metadata={
                "review_row_metadata": {
                    "workspace_fields": [
                        {"field_path": "attributes.widget_type", "label": "Widget type", "value": "Gadget"},
                        {"field_path": "attributes.extra_step2", "label": "Extra", "value": "val"},
                    ]
                }
            },
            draft_fields=[
                {"field_key": "attributes.source", "order": 0},
                {"field_key": "attributes.extra_step2", "order": 1},
            ],
            validation_counts={"validated": 1, "invalid_format": 0},
        )
        session = _make_session([c0, c1, c2])
        assert session.current_candidate_id == c0.id

        db = Mock()
        added_rows = []
        db.add.side_effect = added_rows.append
        # scalars call 1: load session; scalars call 2: load extraction results
        ext1_row = SimpleNamespace(
            id=res_step1_id,
            extraction_metadata={"execution_context": {"step_id": "step_1"}},
            execution_receipt=None,
        )
        ext2_row = SimpleNamespace(
            id=res_step2_id,
            extraction_metadata={"execution_context": {"step_id": "step_2"}},
            execution_receipt=None,
        )
        db.scalars.side_effect = [
            SimpleNamespace(first=lambda: session),
            SimpleNamespace(all=lambda: [ext1_row, ext2_row]),
        ]
        db.execute.return_value.all.return_value = [
            ("env-step1", str(res_step1_id)),
            ("env-step2", str(res_step2_id)),
        ]

        extraction_results = [
            CurationExtractionResultRecord(
                extraction_result_id=str(res_step1_id),
                document_id=str(session.document_id),
                adapter_key="generic",
                agent_key="ca_step1",
                source_kind=CurationExtractionSourceKind.FLOW,
                candidate_count=2,
                payload_json={},
                created_at=_now(),
                metadata={"execution_context": {"step_id": "step_1"}},
            ),
            CurationExtractionResultRecord(
                extraction_result_id=str(res_step2_id),
                document_id=str(session.document_id),
                adapter_key="generic",
                agent_key="ca_step2",
                source_kind=CurationExtractionSourceKind.FLOW,
                candidate_count=1,
                payload_json={},
                created_at=_now(),
                metadata={"execution_context": {"step_id": "step_2"}},
            ),
        ]

        layout = {
            "sources": [
                {
                    "source_node_id": "step_1",
                    "visible_fields": [
                        "object.attribute.associated_item",
                        "object.attribute.source",
                    ],
                    "hide_rules": [
                        {
                            "field": "object.attribute.widget_type",
                            "values": ["Gadget"],
                        }
                    ],
                }
            ]
        }

        workspace_layout.apply_flow_curation_layout_to_session(
            db,
            session_id=sid,
            curation_layout=layout,
            extraction_results=extraction_results,
        )

        # Step 1 candidate 0 hidden with exact rule metadata; status remains pending
        assert c0.candidate_metadata["layout_hidden"] is True
        assert c0.candidate_metadata["layout_hidden_by"] == {
            "field_label": "Widget type",
            "value": "Gadget",
        }
        assert c0.status == CurationCandidateStatus.PENDING

        # Step 1 candidate 1 visible; Step 2 candidate 2 NOT hidden by Step 1's rule!
        assert not c1.candidate_metadata.get("layout_hidden")
        assert not c2.candidate_metadata.get("layout_hidden")

        # Columns follow step order (step_1 chosen, then step_2 all fields), deduplicated
        assert session.workspace_layout == {
            "columns": [
                "attributes.associated_item",
                "attributes.source",
                "attributes.extra_step2",
            ]
        }

        # Progress counts visible only; hidden_candidates = 1; current_candidate_id moved to c1
        assert session.total_candidates == 2
        assert session.pending_candidates == 2
        assert session.reviewed_candidates == 0
        assert session.hidden_candidates == 1
        assert session.current_candidate_id == c1.id

        # Visible-only session validation snapshot excludes c0's invalid_format=1
        session_snaps = [row for row in added_rows if getattr(row, "scope", None) == CurationValidationScope.SESSION]
        assert len(session_snaps) == 1
        assert session_snaps[0].summary["counts"]["validated"] == 3
        assert session_snaps[0].summary["counts"]["invalid_format"] == 0

    def test_apply_layout_skips_builtin_adapter_sessions(self):
        c0 = _make_candidate(order=0)
        session = _make_session([c0], adapter_key="gene_expression")
        db = Mock()
        db.scalars.return_value.first.return_value = session

        workspace_layout.apply_flow_curation_layout_to_session(
            db,
            session_id=session.id,
            curation_layout={"sources": [{"source_node_id": "step_1", "visible_fields": [], "hide_rules": []}]},
        )
        assert session.workspace_layout is None
        assert session.hidden_candidates == 0
        assert not c0.candidate_metadata.get("layout_hidden")


class TestCuratorOnly409GuardsAndNavigation:
    def _hidden_candidate(self):
        return _make_candidate(
            order=0,
            display_label="Hidden Widget",
            envelope_id="env-1",
            object_id="obj-hidden",
            metadata={
                "layout_hidden": True,
                "layout_hidden_by": {"field_label": "Widget type", "value": "Gadget"},
            },
        )

    def test_decide_candidate_returns_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_lock_candidate_mutation_session",
            lambda db, sid, cids, owner: session,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.decide_candidate(
                Mock(),
                hidden.id,
                CurationCandidateDecisionRequest(
                    session_id=str(session.id),
                    candidate_id=str(hidden.id),
                    action=CurationCandidateAction.ACCEPT,
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_bulk_accept_candidates_returns_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_lock_candidate_mutation_session",
            lambda db, sid, cids, owner: session,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.bulk_accept_candidates(
                Mock(),
                session.id,
                CurationBulkAcceptRequest(expected_updated_at={hidden.id: hidden.updated_at}),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_update_candidate_draft_returns_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()
        monkeypatch.setattr(
            session_mutation_service,
            "_load_candidate_for_write",
            lambda db, **kwargs: hidden,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.update_candidate_draft(
                Mock(),
                hidden.session_id,
                hidden.id,
                CurationCandidateDraftUpdateRequest(
                    session_id=str(hidden.session_id),
                    candidate_id=str(hidden.id),
                    draft_id=str(hidden.draft.id),
                    field_changes=[CurationDraftFieldChange(field_key="attributes.source", value="New")],
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_delete_candidate_returns_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_lock_candidate_mutation_session",
            lambda db, sid, cids, owner: session,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.delete_candidate(
                Mock(),
                session.id,
                hidden.id,
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_patch_envelope_field_returns_409_for_hidden_object(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_load_sessions_by_ids",
            lambda db, ids, **kwargs: [session],
        )
        monkeypatch.setattr(
            session_mutation_service,
            "load_domain_envelope_row_for_patch",
            lambda db, env_id: SimpleNamespace(session_id=session.id, revision=1, envelope_json={}),
        )
        monkeypatch.setattr(
            session_mutation_service,
            "load_envelope_candidates_for_patch",
            lambda db, **kwargs: [hidden],
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.patch_envelope_field(
                Mock(),
                session.id,
                CurationEnvelopeFieldPatchRequest(
                    session_id=str(session.id),
                    envelope_id="env-1",
                    expected_revision=1,
                    object_id="obj-hidden",
                    field_path="attributes.source",
                    operation=CurationEnvelopeFieldPatchOperation.REPLACE,
                    before="Acme",
                    value="Depot",
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_waive_validation_finding_returns_409_for_hidden_object(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        finding = ValidationFinding(
            finding_id="f-1",
            severity=ValidationFindingSeverity.WARNING,
            status=ValidationFindingStatus.OPEN,
            message="Needs review",
            object_ref=ObjectRef(object_type="widget", object_id="obj-hidden"),
            details={"validation_metadata": {"curator_override": {"allowed": True}}},
        )
        envelope = DomainEnvelope(
            envelope_id="env-1",
            domain_pack_id="generic",
            domain_pack_version="1.0.0",
            extracted_objects=[
                CuratableObjectEnvelope(
                    object_id="obj-hidden",
                    object_type="widget",
                    payload={"attributes": {"widget_type": "Gadget"}},
                )
            ],
            validation_findings=[finding],
        )
        monkeypatch.setattr(
            session_mutation_service,
            "_load_sessions_by_ids",
            lambda db, ids, **kwargs: [session],
        )
        monkeypatch.setattr(
            session_mutation_service,
            "load_domain_envelope_row_for_patch",
            lambda db, env_id: SimpleNamespace(
                session_id=session.id,
                revision=1,
                envelope_json=envelope.model_dump(mode="json"),
            ),
        )
        monkeypatch.setattr(
            session_mutation_service,
            "load_envelope_candidates_for_patch",
            lambda db, **kwargs: [hidden],
        )
        monkeypatch.setattr(
            session_mutation_service,
            "_finding_review_target",
            lambda env, f: {"object_id": "obj-hidden", "object_type": "widget", "field_path": None},
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.waive_validation_finding(
                Mock(),
                session.id,
                CurationValidationFindingWaiveRequest(
                    session_id=str(session.id),
                    envelope_id="env-1",
                    expected_revision=1,
                    finding_id="f-1",
                    comment="Waiving",
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_review_history_decide_returns_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()

        @contextmanager
        def _fake_session_local():
            yield Mock()

        monkeypatch.setattr(review_history_service.store, "SessionLocal", _fake_session_local)
        monkeypatch.setattr(
            review_history_service,
            "candidate_binding",
            lambda db, cid, owner_id: (hidden, Mock(), Mock(), Mock(), "art-1"),
        )
        with pytest.raises(HTTPException) as exc:
            review_history_service.decide(
                hidden.id,
                owner_id="curator-1",
                request=SimpleNamespace(request_id=uuid4(), episode_id=uuid4(), entries=[]),
                groups=(),
            )
        assert exc.value.status_code == 409

    def test_create_manual_evidence_and_resolve_evidence_return_409_for_hidden(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        anchor = EvidenceAnchor(
            anchor_kind=EvidenceAnchorKind.SNIPPET,
            locator_quality=EvidenceLocatorQuality.EXACT_QUOTE,
            supports_decision=EvidenceSupportsDecision.SUPPORTS,
            snippet_text="Acme quote",
        )
        monkeypatch.setattr(
            evidence_service,
            "_load_session_for_mutation",
            lambda db, sid, owner_sub: session,
        )

        with pytest.raises(HTTPException) as exc_manual:
            evidence_service.create_manual_evidence(
                CurationManualEvidenceCreateRequest(
                    session_id=str(session.id),
                    candidate_id=str(hidden.id),
                    field_keys=["attributes.source"],
                    file_id=str(uuid4()),
                    anchor=anchor,
                ),
                actor_claims={"sub": "curator-1"},
                db=Mock(),
            )
        assert exc_manual.value.status_code == 409

        with pytest.raises(HTTPException) as exc_resolve:
            evidence_service.resolve_evidence(
                CurationEvidenceResolveRequest(
                    session_id=str(session.id),
                    candidate_id=str(hidden.id),
                    field_key="attributes.source",
                    file_id=str(uuid4()),
                    anchor=anchor,
                ),
                current_user_id="curator-1",
                db=Mock(),
            )
        assert exc_resolve.value.status_code == 409

    def test_update_session_rejects_focusing_hidden_candidate(self, monkeypatch):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_load_sessions_by_ids",
            lambda db, ids, **kwargs: [session],
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.update_session(
                Mock(),
                session.id,
                CurationSessionUpdateRequest(
                    session_id=str(session.id),
                    current_candidate_id=str(hidden.id),
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_require_active_candidate_for_write_allows_hidden_for_supervisor_and_revalidate(self):
        hidden = self._hidden_candidate()
        hidden.envelope_id = None
        # Must NOT raise 409 — supervisor review and Revalidate all records rely on this!
        record_retirement_service.require_active_candidate_for_write(Mock(), hidden)

    def test_navigation_helpers_skip_hidden_candidates(self):
        sid = uuid4()
        c_vis_1 = _make_candidate(session_id=sid, order=0, display_label="Vis 1")
        c_hid = _make_candidate(
            session_id=sid,
            order=1,
            display_label="Hidden",
            metadata={"layout_hidden": True},
        )
        c_vis_2 = _make_candidate(session_id=sid, order=2, display_label="Vis 2")
        session = _make_session([c_vis_1, c_hid, c_vis_2])

        # Next pending from c_vis_1 skips c_hid and lands on c_vis_2
        assert session_mutation_service._next_pending_candidate_id(session, c_vis_1.id) == c_vis_2.id

        # Deleting c_vis_1 moves focus to c_vis_2, skipping c_hid
        assert (
            session_mutation_service._current_candidate_id_after_delete(
                session=session,
                deleted_candidate=c_vis_1,
                remaining_candidates=[c_hid, c_vis_2],
            )
            == c_vis_2.id
        )

        # Deleting last visible leaves None (never focuses hidden)
        assert (
            session_mutation_service._current_candidate_id_after_delete(
                session=session,
                deleted_candidate=c_vis_2,
                remaining_candidates=[c_hid],
            )
            is None
        )

    def test_submission_readiness_marks_hidden_candidate_blocked(self):
        hidden = self._hidden_candidate()
        hidden.status = CurationCandidateStatus.ACCEPTED
        readiness = session_submission_service._candidate_submission_readiness(hidden, None)
        assert readiness.ready is False
        assert any("hidden by this flow's Curation window layout" in r for r in readiness.blocking_reasons)

    def test_retired_wins_over_hidden_and_restore_returns_candidate_to_hidden(self):
        c_vis = _make_candidate(order=0, display_label="Visible")
        c_hid = _make_candidate(
            order=1,
            display_label="Hidden",
            metadata={
                "layout_hidden": True,
                "layout_hidden_by": {"field_label": "Widget type", "value": "Gadget"},
            },
        )
        assert workspace_layout.count_hidden_candidates([c_vis, c_hid]) == 1
        assert len(workspace_layout.hidden_records_payload([c_vis, c_hid])) == 1

        # Supervisor retires the hidden record -> retired wins!
        c_hid.candidate_metadata = {**c_hid.candidate_metadata, "record_retired": True}
        assert workspace_layout.is_layout_hidden(c_hid) is False
        assert workspace_layout.is_visible_candidate(c_hid) is False
        assert workspace_layout.count_hidden_candidates([c_vis, c_hid]) == 0
        assert workspace_layout.hidden_records_payload([c_vis, c_hid]) == []

        # Restoring clears record_retired while preserving layout_hidden -> returns to hidden!
        c_hid.candidate_metadata = {**c_hid.candidate_metadata, "record_retired": False}
        assert workspace_layout.is_layout_hidden(c_hid) is True
        assert workspace_layout.is_visible_candidate(c_hid) is False
        assert workspace_layout.count_hidden_candidates([c_vis, c_hid]) == 1
        hidden_list = workspace_layout.hidden_records_payload([c_vis, c_hid])
        assert len(hidden_list) == 1
        assert hidden_list[0].candidate_id == str(c_hid.id)
        assert hidden_list[0].layout_hidden_by.field_label == "Widget type"
        assert hidden_list[0].layout_hidden_by.value == "Gadget"
