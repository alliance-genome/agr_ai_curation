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
from src.schemas.agent_execution_revision import AgentExecutionReceipt, AgentOutputContract
from src.schemas.curation_workspace import (
    CurationCandidateAction,
    CurationCandidateDecisionRequest,
    CurationCandidateDraftUpdateRequest,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationCandidateSubmissionReadiness,
    CurationDraftFieldChange,
    CurationEnvelopeFieldPatchOperation,
    CurationEnvelopeFieldPatchRequest,
    CurationEvidenceRecomputeRequest,
    CurationEvidenceResolveRequest,
    CurationExtractionResultRecord,
    CurationExtractionSourceKind,
    CurationManualEvidenceCreateRequest,
    CurationSessionUpdateRequest,
    CurationSubmissionExecuteRequest,
    CurationSubmissionPreviewRequest,
    CurationValidationCounts,
    CurationValidationFindingWaiveRequest,
    CurationValidationScope,
    CurationValidationSnapshot,
    CurationValidationSnapshotState,
    CurationValidationSummary,
    CurationBulkAcceptRequest,
    EvidenceAnchor,
    EvidenceAnchorKind,
    EvidenceLocatorQuality,
    EvidenceSupportsDecision,
    SubmissionMode,
)
from src.schemas.generic_extraction_profile import GenericProfileContract
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    DomainEnvelope,
    FieldRef,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
)


def _now() -> datetime:
    return datetime.now(timezone.utc)


class _FakeResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None

    def __iter__(self):
        return iter(self._rows)


def _widget_profile_contract() -> GenericProfileContract:
    return GenericProfileContract.model_validate(
        {
            "name": "Widget Layout Profile",
            "semantic_class": "widget",
            "fields": [
                {
                    "key": "widget_type",
                    "display_name": "Widget type",
                    "required": True,
                    "nullable": True,
                    "value_schema": {"kind": "enum", "values": ["Gear", "Gadget"]},
                },
                {
                    "key": "source",
                    "display_name": "Source",
                    "required": False,
                    "nullable": True,
                    "value_schema": {"kind": "string"},
                },
            ],
        }
    )


def _profile_receipt(agent_key: str, contract: GenericProfileContract) -> dict:
    return AgentExecutionReceipt(
        agent_id=uuid4(),
        agent_key=agent_key,
        agent_revision_id=uuid4(),
        revision=1,
        fingerprint="sha256:" + ("7" * 64),
        output_contract=AgentOutputContract(
            output_state="structured_extraction",
            output_mode="profile_bound_generic",
            output_schema_key=None,
            generic_profile_ref={
                "profile_id": str(uuid4()),
                "profile_revision_id": str(uuid4()),
                "revision": 1,
                "fingerprint": contract.fingerprint(),
            },
        ),
    ).model_dump(mode="json")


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

        # Already-reviewed reusable handoff skips layout re-application
        applied_calls.clear()
        reused_sid = uuid4()
        db.execute.return_value = _FakeResult([(reused_sid, record.extraction_result_id)])
        db.scalars.return_value = _FakeResult(
            [
                SimpleNamespace(
                    id=reused_sid,
                    status=bootstrap_service.CurationSessionStatus.IN_PROGRESS,
                    reviewed_candidates=1,
                    submissions=[],
                    action_log_entries=[],
                )
            ]
        )
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: [str(reused_sid)],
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
        assert res.review_session_ids == [str(reused_sid)]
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
        step1_receipt = AgentExecutionReceipt(
            agent_id=uuid4(),
            agent_key="ca_step1",
            agent_revision_id=uuid4(),
            revision=1,
            fingerprint="sha256:" + ("1" * 64),
            output_contract=AgentOutputContract(
                output_state="structured_extraction",
                output_mode="profile_bound_generic",
                output_schema_key=None,
                generic_profile_ref={
                    "profile_id": str(uuid4()),
                    "profile_revision_id": str(uuid4()),
                    "revision": 1,
                    "fingerprint": "sha256:" + ("2" * 64),
                },
            ),
        ).model_dump(mode="json")
        step1_profile = GenericProfileContract.model_validate(
            {
                "name": "Step 1 Profile",
                "semantic_class": "widget",
                "fields": [
                    {
                        "key": "widget_type",
                        "display_name": "Widget type",
                        "required": True,
                        "nullable": True,
                        "value_schema": {"kind": "enum", "values": ["Gear", "Gadget"]},
                    },
                    {
                        "key": "associated_item",
                        "display_name": "Associated item",
                        "required": False,
                        "nullable": True,
                        "value_schema": {"kind": "string"},
                    },
                    {
                        "key": "source",
                        "display_name": "Source",
                        "required": False,
                        "nullable": True,
                        "value_schema": {"kind": "string"},
                    },
                ],
            }
        )
        monkeypatch.setattr(
            workspace_layout,
            "resolve_receipt_profile",
            lambda db_arg, receipt: SimpleNamespace(contract=step1_profile),
        )
        # scalars call 1: load session; scalars call 2: load extraction results
        ext1_row = SimpleNamespace(
            id=res_step1_id,
            extraction_metadata={"execution_context": {"step_id": "step_1"}},
            execution_receipt=step1_receipt,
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

    def test_apply_layout_fails_loudly_on_missing_step_linkage_or_missing_pinned_profile(self):
        sid = uuid4()
        c0 = _make_candidate(session_id=sid, order=0, envelope_id="env-unlinked", object_id="obj-0")
        session = _make_session([c0])
        layout = {
            "sources": [
                {
                    "source_node_id": "step_1",
                    "visible_fields": ["object.attribute.source"],
                    "hide_rules": [],
                }
            ]
        }

        # Missing step_id linkage must raise RuntimeError (never silently skip rules)
        db_unlinked = Mock()
        db_unlinked.scalars.side_effect = [SimpleNamespace(first=lambda: session)]
        db_unlinked.execute.return_value.all.return_value = []
        with pytest.raises(RuntimeError, match="could not link candidate"):
            workspace_layout.apply_flow_curation_layout_to_session(
                db_unlinked, session_id=sid, curation_layout=layout
            )

        # Missing pinned profile receipt on configured step must raise RuntimeError
        res_id = uuid4()
        db_no_receipt = Mock()
        ext_row = SimpleNamespace(
            id=res_id,
            extraction_metadata={"execution_context": {"step_id": "step_1"}},
            execution_receipt=None,
        )
        db_no_receipt.scalars.side_effect = [
            SimpleNamespace(first=lambda: session),
            SimpleNamespace(all=lambda: [ext_row]),
        ]
        db_no_receipt.execute.return_value.all.return_value = [("env-unlinked", str(res_id))]
        with pytest.raises(RuntimeError, match="could not resolve the pinned profile"):
            workspace_layout.apply_flow_curation_layout_to_session(
                db_no_receipt, session_id=sid, curation_layout=layout
            )

    @pytest.mark.asyncio
    async def test_mixed_builtin_pdf_and_custom_profile_generic_steps_get_separate_sessions(
        self, monkeypatch
    ):
        db = Mock()
        db.execute.return_value.all.return_value = []
        custom_receipt = AgentExecutionReceipt(
            agent_id=uuid4(),
            agent_key="ca_widget",
            agent_revision_id=uuid4(),
            revision=1,
            fingerprint="sha256:" + ("4" * 64),
            output_contract=AgentOutputContract(
                output_state="structured_extraction",
                output_mode="profile_bound_generic",
                output_schema_key=None,
                generic_profile_ref={
                    "profile_id": str(uuid4()),
                    "profile_revision_id": str(uuid4()),
                    "revision": 1,
                    "fingerprint": "sha256:" + ("5" * 64),
                },
            ),
        ).model_dump(mode="json")
        custom_rec = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id="doc-1",
            adapter_key="generic",
            agent_key="ca_widget",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id="run-mixed",
            user_id="curator-1",
            candidate_count=2,
            payload_json={"curatable_objects": []},
            created_at=_now(),
            metadata={"execution_context": {"step_id": "step_custom"}, "execution_receipt": custom_receipt},
        )
        builtin_pdf_rec = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id="doc-1",
            adapter_key="generic",
            agent_key="pdf_extraction",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id="run-mixed",
            user_id="curator-1",
            candidate_count=1,
            payload_json={"curatable_objects": []},
            created_at=_now(),
            metadata={"execution_context": {"step_id": "step_pdf"}},
        )
        layout = {
            "sources": [
                {
                    "source_node_id": "step_custom",
                    "visible_fields": ["object.attribute.source"],
                    "hide_rules": [],
                }
            ]
        }

        prep_groups_seen = []
        bootstrap_calls = []
        applied_sessions = []

        @contextmanager
        def _fake_span(**kwargs):
            yield None

        async def _fake_prep(records, **kwargs):
            prep_groups_seen.append([r.agent_key for r in records])
            return SimpleNamespace(envelope_refs=[])

        async def _fake_bootstrap(document_id, request, **kwargs):
            idx = len(bootstrap_calls) + 1
            sid = f"sess-generic-{idx}"
            bootstrap_calls.append(
                (request.adapter_key, kwargs.get("exclude_session_ids", ()))
            )
            return SimpleNamespace(session=SimpleNamespace(session_id=sid))

        monkeypatch.setattr(bootstrap_service, "gen_ai_invoke_agent_span", _fake_span)
        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _fake_prep)
        monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", _fake_bootstrap)
        monkeypatch.setattr(
            workspace_layout,
            "apply_flow_curation_layout_to_session",
            lambda db_arg, *, session_id, curation_layout, extraction_results: applied_sessions.append(
                (session_id, [r.agent_key for r in extraction_results])
            ),
        )

        result = await bootstrap_service.run_flow_curation_handoff(
            extraction_results=[custom_rec, builtin_pdf_rec],
            document_id="doc-1",
            runner_user_id="curator-1",
            flow_run_id="run-mixed",
            origin_session_id="sess-origin",
            conversation_summary=None,
            curation_layout=layout,
            db=db,
        )

        # Separate prep + separate sessions for custom-profile vs built-in pdf
        assert prep_groups_seen == [["ca_widget"], ["pdf_extraction"]]
        assert bootstrap_calls == [
            ("generic", ()),
            ("generic", ("sess-generic-1",)),
        ]
        # Layout applied ONLY to the custom-profile session; built-in pdf keeps full view
        assert applied_sessions == [("sess-generic-1", ["ca_widget"])]
        assert result.review_session_ids == ["sess-generic-1", "sess-generic-2"]
        assert result.adapter_keys == ["generic"]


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

    @pytest.mark.parametrize("request_object_id", ["obj-hidden", "pending-hidden-alias"])
    def test_patch_envelope_field_returns_409_for_hidden_object_and_pending_ref_alias(
        self, monkeypatch, request_object_id: str
    ):
        hidden = self._hidden_candidate()
        session = _make_session([hidden])
        envelope = DomainEnvelope(
            envelope_id="env-1",
            domain_pack_id="generic",
            domain_pack_version="1.0.0",
            extracted_objects=[
                CuratableObjectEnvelope(
                    object_id="obj-hidden",
                    pending_ref_id="pending-hidden-alias",
                    object_type="widget",
                    payload={"attributes": {"source": "Acme"}},
                )
            ],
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
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.patch_envelope_field(
                Mock(),
                session.id,
                CurationEnvelopeFieldPatchRequest(
                    session_id=str(session.id),
                    envelope_id="env-1",
                    expected_revision=1,
                    object_id=request_object_id,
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

    def test_delete_candidate_returns_409_even_after_supervisor_retires_hidden_record(self, monkeypatch):
        retired_hidden = _make_candidate(
            order=0,
            display_label="Supervisor-Retired Hidden",
            metadata={
                "layout_hidden": True,
                "layout_hidden_by": {"field_label": "Widget type", "value": "Gadget"},
                "record_retired": True,
            },
        )
        session = _make_session([retired_hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_lock_candidate_mutation_session",
            lambda db, sid, cids, owner: session,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.delete_candidate(
                Mock(),
                session.id,
                retired_hidden.id,
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409

    def test_bulk_accept_prechecks_all_candidates_without_mutating_visible_before_409(self, monkeypatch):
        sid = uuid4()
        visible = _make_candidate(session_id=sid, order=0, display_label="Visible")
        hidden = _make_candidate(
            session_id=sid,
            order=1,
            display_label="Hidden",
            metadata={"layout_hidden": True},
        )
        session = _make_session([visible, hidden])
        monkeypatch.setattr(
            session_mutation_service,
            "_lock_candidate_mutation_session",
            lambda db, session_id, cids, owner: session,
        )
        with pytest.raises(HTTPException) as exc:
            session_mutation_service.bulk_accept_candidates(
                Mock(),
                session.id,
                CurationBulkAcceptRequest(
                    expected_updated_at={
                        visible.id: visible.updated_at,
                        hidden.id: hidden.updated_at,
                    }
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc.value.status_code == 409
        # Visible candidate must remain untouched!
        assert visible.status == CurationCandidateStatus.PENDING

    def test_curator_retire_returns_409_and_retirable_listing_excludes_hidden(self, monkeypatch):
        sid = uuid4()
        target_id = str(uuid4())
        hidden = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-1",
            object_id="obj-hidden",
            metadata={"layout_hidden": True},
        )
        visible = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-1",
            object_id="obj-visible",
        )
        envelope = DomainEnvelope(
            envelope_id="env-1",
            domain_pack_id="generic",
            domain_pack_version="1.0.0",
            extracted_objects=[
                CuratableObjectEnvelope(
                    object_id="obj-hidden",
                    object_type="widget",
                    payload={"attributes": {}},
                    metadata={"validation_history": {"target_id": target_id}},
                )
            ],
        )
        env_row = SimpleNamespace(
            envelope_id="env-1",
            session_id=sid,
            envelope_json={"metadata": {"validation_history": {"artifact_id": "art-1"}}},
        )

        # retirable_listing skips obj-hidden and keeps obj-visible
        db_list = Mock()
        db_list.scalars.side_effect = [
            [hidden, visible],
            [env_row],
        ]
        db_list.get.return_value = SimpleNamespace(subject_kind="extracted")
        db_list.scalar.return_value = "plan-1"
        monkeypatch.setattr(
            record_retirement_service,
            "latest_effective_episode",
            lambda db, art_id: SimpleNamespace(id="ep-1"),
        )
        monkeypatch.setattr(
            record_retirement_service,
            "active_records",
            lambda db, art_id: [
                {"object_id": "obj-hidden", "target_id": target_id, "version": 1, "review": {}},
                {"object_id": "obj-visible", "target_id": "t-vis", "version": 1, "review": {}},
            ],
        )
        retirable = record_retirement_service.retirable_listing(db_list, sid)
        assert [r["object_id"] for r in retirable] == ["obj-visible"]

        # curator retire() rejects hidden target with HTTP 409 before lifecycle mutation
        db_retire = Mock()
        db_retire.scalars.return_value = [hidden]

        @contextmanager
        def _fake_session_local():
            yield db_retire

        monkeypatch.setattr(record_retirement_service.store, "SessionLocal", _fake_session_local)
        monkeypatch.setattr(
            record_retirement_service,
            "binding",
            lambda db, eid, oid: (env_row, envelope, Mock(), "art-1"),
        )
        lifecycle_called = False

        def _fail_lifecycle(*args, **kwargs):
            nonlocal lifecycle_called
            lifecycle_called = True
            raise AssertionError("Lifecycle must not run for hidden record")

        monkeypatch.setattr(record_retirement_service, "_run_curator_lifecycle", _fail_lifecycle)

        with pytest.raises(HTTPException) as exc:
            record_retirement_service.retire(
                "env-1",
                owner_id="curator-1",
                request=SimpleNamespace(
                    request_id=uuid4(),
                    target_id=target_id,
                    expected_version=1,
                    reason="try retire hidden",
                ),
                groups=(),
            )
        assert exc.value.status_code == 409
        assert lifecycle_called is False

    def test_recompute_evidence_blocks_explicit_hidden_and_skips_hidden_by_default(self, monkeypatch):
        sid = uuid4()
        hidden = _make_candidate(
            session_id=sid,
            order=0,
            display_label="Hidden",
            metadata={"layout_hidden": True},
        )
        visible = _make_candidate(session_id=sid, order=1, display_label="Visible")
        session = _make_session([hidden, visible])
        monkeypatch.setattr(
            evidence_service,
            "_load_session_for_mutation",
            lambda db, session_id, owner_sub: session,
        )
        monkeypatch.setattr(
            evidence_service,
            "get_session_detail",
            lambda db, session_id, owner_sub: SimpleNamespace(session_id=str(session_id)),
        )
        monkeypatch.setattr(
            evidence_service,
            "build_action_log_entry",
            lambda row: None,
        )

        # Explicit hidden candidate ID -> HTTP 409
        with pytest.raises(HTTPException) as exc:
            evidence_service.recompute_evidence(
                CurationEvidenceRecomputeRequest(
                    session_id=str(sid),
                    candidate_ids=[str(hidden.id)],
                ),
                current_user_id="curator-1",
                actor_claims={"sub": "curator-1"},
                db=Mock(),
            )
        assert exc.value.status_code == 409

        # Omitted candidate_ids -> skips hidden candidate cleanly (processes only visible)
        db_default = Mock()
        added = []
        db_default.add.side_effect = added.append
        monkeypatch.setattr(
            evidence_service,
            "CurationEvidenceRecomputeResponse",
            lambda **kw: SimpleNamespace(**kw),
        )
        evidence_service.recompute_evidence(
            CurationEvidenceRecomputeRequest(session_id=str(sid), candidate_ids=[]),
            current_user_id="curator-1",
            actor_claims={"sub": "curator-1"},
            db=db_default,
        )
        action_rows = [row for row in added if getattr(row, "action_metadata", None) is not None]
        assert len(action_rows) == 1
        assert action_rows[0].action_metadata["candidate_ids"] == [str(visible.id)]

    def test_submission_preview_and_execute_reject_explicit_hidden_and_mixed_targets(self, monkeypatch):
        sid = uuid4()
        visible = _make_candidate(
            session_id=sid,
            order=0,
            status=CurationCandidateStatus.ACCEPTED,
            object_id="obj-vis",
        )
        hidden = _make_candidate(
            session_id=sid,
            order=1,
            status=CurationCandidateStatus.PENDING,
            object_id="obj-hid",
            metadata={"layout_hidden": True},
        )
        session = _make_session([visible, hidden])
        monkeypatch.setattr(
            session_submission_service,
            "_load_session_for_validation",
            lambda db, session_id, owner_sub: session,
        )
        validate_called = False

        def _fail_validate(*args, **kwargs):
            nonlocal validate_called
            validate_called = True
            raise AssertionError("validate_session must not be called for rejected candidate_ids")

        monkeypatch.setattr(session_submission_service, "validate_session", _fail_validate)

        # Unknown candidate ID still returns 400
        with pytest.raises(HTTPException) as exc_unknown:
            session_submission_service.submission_preview(
                Mock(),
                sid,
                CurationSubmissionPreviewRequest(
                    session_id=str(sid),
                    mode=SubmissionMode.PREVIEW,
                    candidate_ids=[str(uuid4())],
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc_unknown.value.status_code == 400

        # Explicit hidden-only and mixed hidden+accepted-visible both raise 409 before validation/snapshot
        for target_ids in ([str(hidden.id)], [str(visible.id), str(hidden.id)]):
            with pytest.raises(HTTPException) as exc_preview:
                session_submission_service.submission_preview(
                    Mock(),
                    sid,
                    CurationSubmissionPreviewRequest(
                        session_id=str(sid),
                        mode=SubmissionMode.PREVIEW,
                        candidate_ids=target_ids,
                    ),
                    actor_claims={"sub": "curator-1"},
                )
            assert exc_preview.value.status_code == 409

            with pytest.raises(HTTPException) as exc_exec:
                session_submission_service.execute_submission(
                    Mock(),
                    sid,
                    CurationSubmissionExecuteRequest(
                        session_id=str(sid),
                        idempotency_key=f"sub-key-{len(target_ids)}",
                        target_key="generic.json_export",
                        mode=SubmissionMode.DIRECT_SUBMIT,
                        candidate_ids=target_ids,
                    ),
                    actor_claims={"sub": "curator-1"},
                )
            assert exc_exec.value.status_code == 409

        assert validate_called is False

    def test_zero_field_pinned_profile_supports_object_only_visible_fields_without_key_error(self, monkeypatch):
        sid = uuid4()
        ext_id = uuid4()
        zero_field_contract = GenericProfileContract.model_validate(
            {
                "name": "Object Only Profile",
                "semantic_class": "widget",
                "fields": [],
            }
        )
        receipt = _profile_receipt("ca_obj_only", zero_field_contract)
        cand = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-zero",
            object_id="obj-zero",
            draft_fields=[],
            metadata={},
        )
        session = _make_session([cand])
        db = Mock()
        db.scalars.side_effect = [
            _FakeResult([session]),
            _FakeResult(
                [
                    SimpleNamespace(
                        id=ext_id,
                        extraction_metadata={"execution_context": {"step_id": "step_zero"}},
                        execution_receipt=receipt,
                    )
                ]
            ),
        ]
        db.execute.return_value = _FakeResult([("env-zero", str(ext_id))])
        monkeypatch.setattr(
            workspace_layout,
            "resolve_receipt_profile",
            lambda _db, _receipt: SimpleNamespace(contract=zero_field_contract),
        )

        workspace_layout.apply_flow_curation_layout_to_session(
            db,
            session_id=sid,
            curation_layout={
                "sources": [
                    {
                        "source_node_id": "step_zero",
                        "visible_fields": [],
                        "hide_rules": [],
                    }
                ]
            },
            extraction_results=[
                CurationExtractionResultRecord(
                    extraction_result_id=str(ext_id),
                    document_id=str(uuid4()),
                    adapter_key="generic",
                    agent_key="ca_obj_only",
                    source_kind=CurationExtractionSourceKind.FLOW,
                    candidate_count=1,
                    payload_json={},
                    metadata={"execution_context": {"step_id": "step_zero"}},
                    created_at=_now(),
                )
            ],
        )
        assert session.workspace_layout == {"columns": []}
        assert session.total_candidates == 1
        assert session.hidden_candidates == 0

    def test_submission_snapshot_excludes_hidden_objects_referenced_by_visible_object(self):
        visible_obj = CuratableObjectEnvelope(
            object_id="obj-visible",
            object_type="widget",
            payload={"name": "Visible"},
            object_refs=[
                ObjectRef(object_id="obj-hidden"),
                ObjectRef(object_id="obj-support"),
            ],
            field_refs=[
                FieldRef(
                    field_path="name",
                    object_ref=ObjectRef(object_id="obj-hidden"),
                )
            ],
        )
        hidden_obj = CuratableObjectEnvelope(
            object_id="obj-hidden",
            object_type="widget",
            payload={"name": "Hidden Secret"},
            object_refs=[ObjectRef(object_id="obj-only-via-hidden")],
        )
        only_via_hidden_obj = CuratableObjectEnvelope(
            object_id="obj-only-via-hidden",
            object_type="support",
            payload={"name": "Should Not Be Traversed"},
        )
        support_obj = CuratableObjectEnvelope(
            object_id="obj-support",
            object_type="support",
            payload={"name": "Support"},
        )
        envelope = DomainEnvelope(
            envelope_id="env-ref-1",
            domain_pack_id="generic",
            domain_pack_version="1.0.0",
            extracted_objects=[visible_obj, hidden_obj, only_via_hidden_obj, support_obj],
        )
        env_row = SimpleNamespace(
            revision=1,
            schema_provider=None,
            schema_ref_json={},
            object_model_ref_json={},
            model_field_ref_json={},
        )

        snapshot = session_submission_service._domain_envelope_snapshot(
            envelope_row=env_row,
            envelope=envelope,
            selected_object_ids=["obj-visible"],
            excluded_object_ids={"obj-hidden"},
        )
        included_ids = {item["object_id"] for item in snapshot["extracted_objects"]}
        assert included_ids == {"obj-visible", "obj-support"}
        assert "obj-hidden" not in included_ids
        assert "obj-only-via-hidden" not in included_ids

    def test_default_submission_preview_and_execute_validate_only_visible_targets(self, monkeypatch):
        sid = uuid4()
        visible = _make_candidate(
            session_id=sid,
            order=0,
            status=CurationCandidateStatus.ACCEPTED,
            object_id="obj-vis",
        )
        hidden = _make_candidate(
            session_id=sid,
            order=1,
            status=CurationCandidateStatus.PENDING,
            object_id="obj-hid",
            metadata={"layout_hidden": True},
        )
        session = _make_session([visible, hidden])
        monkeypatch.setattr(
            session_submission_service,
            "_load_session_for_validation",
            lambda db, session_id, owner_sub: session,
        )

        validated_calls: list[list[str]] = []

        def _fake_validate_session(db, session_id, request, **kwargs):
            validated_calls.append(list(request.candidate_ids))
            assert str(hidden.id) not in request.candidate_ids
            assert request.candidate_ids == [str(visible.id)]
            return SimpleNamespace(
                session_validation=CurationValidationSnapshot(
                    snapshot_id=str(uuid4()),
                    scope=CurationValidationScope.SESSION,
                    session_id=str(sid),
                    candidate_id=None,
                    adapter_key="generic",
                    state=CurationValidationSnapshotState.COMPLETED,
                    field_results={},
                    summary=CurationValidationSummary(
                        state=CurationValidationSnapshotState.COMPLETED,
                        counts=CurationValidationCounts(validated=1),
                    ),
                    requested_at=_now(),
                    completed_at=_now(),
                    warnings=[],
                ),
                candidate_validations=[],
            )

        monkeypatch.setattr(session_submission_service, "validate_session", _fake_validate_session)
        monkeypatch.setattr(
            session_submission_service,
            "_resolve_submission_preview_target_key",
            lambda **kwargs: (Mock(), "generic.json_export"),
        )
        monkeypatch.setattr(
            session_submission_service,
            "_build_domain_envelope_submission_context",
            lambda **kwargs: session_submission_service._DomainEnvelopeSubmissionContext(),
        )
        monkeypatch.setattr(
            session_submission_service,
            "_candidate_submission_readiness",
            lambda candidate, validation, domain_context=None: CurationCandidateSubmissionReadiness(
                candidate_id=str(candidate.id),
                ready=False,
                blocking_reasons=[],
                warnings=[],
            ),
        )

        # Default preview passes ONLY [visible.id] to validate_session (never empty [] or hidden.id)
        session_submission_service.submission_preview(
            Mock(),
            sid,
            CurationSubmissionPreviewRequest(
                session_id=str(sid),
                mode=SubmissionMode.PREVIEW,
                candidate_ids=[],
                include_payload=False,
            ),
            actor_claims={"sub": "curator-1"},
        )
        assert validated_calls == [[str(visible.id)]]

        # Default execute passes ONLY [visible.id] to validate_session
        with pytest.raises(HTTPException) as exc_not_ready:
            session_submission_service.execute_submission(
                Mock(),
                sid,
                CurationSubmissionExecuteRequest(
                    session_id=str(sid),
                    idempotency_key="sub-key-vis-only",
                    target_key="generic.json_export",
                    mode=SubmissionMode.DIRECT_SUBMIT,
                    candidate_ids=[],
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc_not_ready.value.status_code == 400
        assert validated_calls == [[str(visible.id)], [str(visible.id)]]

        # When ALL candidates are hidden, validate_session is NOT called at all!
        all_hidden_session = _make_session([hidden])
        monkeypatch.setattr(
            session_submission_service,
            "_load_session_for_validation",
            lambda db, session_id, owner_sub: all_hidden_session,
        )
        validated_calls.clear()

        preview_empty = session_submission_service.submission_preview(
            Mock(),
            sid,
            CurationSubmissionPreviewRequest(
                session_id=str(sid),
                mode=SubmissionMode.PREVIEW,
                candidate_ids=[],
                include_payload=False,
            ),
            actor_claims={"sub": "curator-1"},
        )
        assert preview_empty.submission.readiness == []
        assert validated_calls == []

        with pytest.raises(HTTPException) as exc_all_hidden:
            session_submission_service.execute_submission(
                Mock(),
                sid,
                CurationSubmissionExecuteRequest(
                    session_id=str(sid),
                    idempotency_key="sub-key-all-hidden",
                    target_key="generic.json_export",
                    mode=SubmissionMode.DIRECT_SUBMIT,
                    candidate_ids=[],
                ),
                actor_claims={"sub": "curator-1"},
            )
        assert exc_all_hidden.value.status_code == 400
        assert validated_calls == []

    @pytest.mark.asyncio
    async def test_split_adapter_handoff_skips_empty_split_group_and_keeps_productive_sibling(
        self, monkeypatch
    ):
        ext_custom_id = uuid4()
        ext_pdf_id = uuid4()
        doc_id = str(uuid4())
        contract = _widget_profile_contract()
        custom_receipt = _profile_receipt("ca_widget", contract)

        ext_custom = CurationExtractionResultRecord(
            extraction_result_id=str(ext_custom_id),
            document_id=doc_id,
            adapter_key="generic",
            agent_key="ca_widget",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=0,
            payload_json={"curatable_objects": []},
            metadata={"execution_context": {"step_id": "step_custom"}},
            created_at=_now(),
        )
        ext_pdf = CurationExtractionResultRecord(
            extraction_result_id=str(ext_pdf_id),
            document_id=doc_id,
            adapter_key="generic",
            agent_key="pdf",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"curatable_objects": [{"object_id": "pdf-1"}]},
            metadata={"execution_context": {"step_id": "step_pdf"}},
            created_at=_now(),
        )

        db = Mock()
        db.in_transaction.return_value = True
        db.get.side_effect = lambda model, uid: (
            SimpleNamespace(execution_receipt=custom_receipt)
            if str(uid) == str(ext_custom_id)
            else SimpleNamespace(execution_receipt=None)
        )

        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: None,
        )

        async def _fake_prep(records, *, scope_confirmation, persistence_context, db):
            if records[0].agent_key == "ca_widget":
                raise ValueError(
                    "No evidence-verified candidates were available to prepare for curation review."
                )
            if persistence_context.on_persisted is not None:
                persistence_context.on_persisted(str(uuid4()))

        bootstrapped_prep_ids: list[str | None] = []
        pdf_session_id = str(uuid4())

        async def _fake_bootstrap(document_id, request, **kwargs):
            bootstrapped_prep_ids.append(kwargs.get("prep_extraction_result_id"))
            return SimpleNamespace(session=SimpleNamespace(session_id=pdf_session_id))

        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _fake_prep)
        monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", _fake_bootstrap)
        monkeypatch.setattr(
            workspace_layout,
            "clear_flow_curation_layout_from_session",
            lambda *args, **kwargs: None,
        )

        result = await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_custom, ext_pdf],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-split-empty",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout={"sources": [{"source_node_id": "step_custom", "visible_fields": []}]},
            db=db,
            adapter_keys=["generic"],
            trace_id=None,
        )
        assert result.review_session_ids == [pdf_session_id]
        assert len(bootstrapped_prep_ids) == 1
        assert bootstrapped_prep_ids[0] is not None

        # When BOTH split groups are empty, the empty-prep error is still raised
        async def _always_empty(records, *, scope_confirmation, persistence_context, db):
            raise ValueError(
                "No evidence-verified candidates were available to prepare for curation review."
            )

        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _always_empty)
        with pytest.raises(ValueError, match="No evidence-verified candidates"):
            await bootstrap_service._run_flow_curation_handoff_impl(
                extraction_results=[ext_custom, ext_pdf],
                document_id=doc_id,
                runner_user_id="curator-1",
                active_groups=(),
                flow_run_id="run-split-all-empty",
                origin_session_id=None,
                conversation_summary=None,
                curation_layout={"sources": [{"source_node_id": "step_custom", "visible_fields": []}]},
                db=db,
                adapter_keys=["generic"],
                trace_id=None,
            )

    def test_locked_envelope_object_check_blocks_hidden_candidate_with_409(self):
        sid = uuid4()
        hidden = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-lock-1",
            object_id="obj-locked-hidden",
            metadata={"layout_hidden": True},
        )
        env_row = SimpleNamespace(envelope_id="env-lock-1", session_id=sid)
        db = Mock()
        db.scalars.side_effect = [
            _FakeResult([env_row]),
            _FakeResult([hidden]),
        ]
        target_obj = SimpleNamespace(object_id="obj-locked-hidden", pending_ref_id=None)

        with pytest.raises(HTTPException) as exc:
            workspace_layout.require_visible_envelope_object_for_curator_write(
                db,
                envelope_id="env-lock-1",
                target_obj=target_obj,
                lock_envelope=True,
            )
        assert exc.value.status_code == 409

    @pytest.mark.asyncio
    async def test_configured_handoff_following_plain_handoff_applies_layout_to_reused_session(
        self, monkeypatch
    ):
        sid = uuid4()
        ext_id = uuid4()
        doc_id = str(uuid4())
        contract = _widget_profile_contract()
        custom_receipt = _profile_receipt("ca_widget", contract)

        ext_custom = CurationExtractionResultRecord(
            extraction_result_id=str(ext_id),
            document_id=doc_id,
            adapter_key="generic",
            agent_key="ca_widget",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            metadata={"execution_context": {"step_id": "step_1"}},
            created_at=_now(),
        )
        session_row = SimpleNamespace(
            id=sid,
            status=bootstrap_service.CurationSessionStatus.NEW,
            reviewed_candidates=0,
            submissions=[],
            action_log_entries=[],
        )
        db = Mock()
        db.in_transaction.return_value = True
        db.get.return_value = SimpleNamespace(execution_receipt=custom_receipt)
        db.execute.return_value = _FakeResult([(sid, str(ext_id))])
        db.scalars.return_value = _FakeResult([session_row])

        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: [str(sid)],
        )

        applied_calls: list[tuple[str, object]] = []
        monkeypatch.setattr(
            workspace_layout,
            "apply_flow_curation_layout_to_session",
            lambda _db, *, session_id, curation_layout, extraction_results: applied_calls.append(
                (str(session_id), curation_layout)
            ),
        )

        layout_payload = {"sources": [{"source_node_id": "step_1", "visible_fields": []}]}
        result = await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_custom],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-plain-then-cfg",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout=layout_payload,
            db=db,
            adapter_keys=["generic"],
            trace_id=None,
        )
        assert result.review_session_ids == [str(sid)]
        assert applied_calls == [(str(sid), layout_payload)]
        db.commit.assert_called_once()
