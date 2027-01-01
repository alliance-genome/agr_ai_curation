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
import src.lib.curation_workspace.session_submission_service as session_submission_service
import src.lib.curation_workspace.workspace_layout as workspace_layout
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
            return SimpleNamespace(created=True, session=SimpleNamespace(session_id="sess-new"))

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

    def test_apply_layout_supports_builtin_disease_supporting_rows_and_cross_subtype_hide_rules(self):
        sid = uuid4()
        res_id = uuid4()
        c_gene = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-d",
            object_id="obj-gene",
            display_label="Parkinson's disease — Lrrk2",
            draft_fields=[
                {"field_key": "disease_annotation_object.curie", "label": "Disease term", "value": "DOID:14330", "order": 0},
                {"field_key": "disease_annotation_subject.subject_type", "label": "Subject type", "value": "gene", "order": 1},
            ],
        )
        c_gene.candidate_metadata = {
            "object_type": "GeneDiseaseAnnotation",
            "object_role": "curatable_unit",
            "review_row_metadata": {
                "workspace_fields": [
                    {
                        "field_path": "disease_annotation_object.curie",
                        "label": "Disease term",
                        "value": "DOID:14330",
                        "resolution": {
                            "display_text": "Parkinson's disease (DOID:14330)",
                            "values": [
                                {
                                    "resolution_state": "resolved",
                                    "value_path": "disease_annotation_object",
                                    "id_key": "curie",
                                    "label_key": "name",
                                    "stored_identity": {"curie": "DOID:14330", "name": "Parkinson's disease"},
                                }
                            ],
                        },
                    },
                    {"field_path": "disease_annotation_subject.subject_type", "label": "Subject type", "value": "gene"},
                ],
            },
        }
        c_agm = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-d",
            object_id="obj-agm",
            display_label="Parkinson's disease — B6 strain",
            draft_fields=[
                {"field_key": "disease_annotation_subject.subject_type", "label": "Subject type", "value": "agm", "order": 1},
            ],
        )
        c_agm.candidate_metadata = {
            "object_type": "AGMDiseaseAnnotation",
            "object_role": "curatable_unit",
            "review_row_metadata": {
                "workspace_fields": [
                    {"field_path": "disease_annotation_subject.subject_type", "label": "Subject type", "value": "agm"},
                ],
            },
        }
        c_supp_clean = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id="env-d",
            object_id="obj-supp-clean",
            display_label="DOID:14330",
        )
        c_supp_clean.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
        }
        # Supporting row with NO field snapshots, but an open object-level BLOCKER finding
        # in the live DomainEnvelope (outside projected draft fields) must stay visible!
        c_supp_blocking = _make_candidate(
            session_id=sid,
            order=3,
            envelope_id="env-d",
            object_id="obj-supp-blocking",
            display_label="Ambiguous Subject",
        )
        c_supp_blocking.candidate_metadata = {
            "object_type": "DiseaseAnnotationSubject",
            "object_role": "validated_reference",
        }
        envelope_json = DomainEnvelope(
            envelope_id="env-d",
            domain_pack_id="agr.alliance.disease",
            domain_pack_version="1.0.0",
            extracted_objects=[
                CuratableObjectEnvelope(object_id="obj-gene", object_type="GeneDiseaseAnnotation", payload={}),
                CuratableObjectEnvelope(object_id="obj-agm", object_type="AGMDiseaseAnnotation", payload={}),
                CuratableObjectEnvelope(object_id="obj-supp-clean", object_type="DOTerm", payload={}),
                CuratableObjectEnvelope(object_id="obj-supp-blocking", object_type="DiseaseAnnotationSubject", payload={}),
            ],
            validation_findings=[
                ValidationFinding(
                    finding_id="f-omitted-blocker",
                    code="subject_unresolved",
                    severity=ValidationFindingSeverity.BLOCKER,
                    status=ValidationFindingStatus.OPEN,
                    message="Subject identifier could not be resolved.",
                    object_ref=ObjectRef(object_id="obj-supp-blocking"),
                )
            ],
        ).model_dump(mode="json")

        session = _make_session([c_gene, c_agm, c_supp_clean, c_supp_blocking], adapter_key="disease")
        ext_row = SimpleNamespace(
            id=res_id,
            extraction_metadata={"execution_context": {"step_id": "step_disease"}},
            execution_receipt=None,
        )
        db = Mock()
        db.scalars.side_effect = [
            SimpleNamespace(first=lambda: session),
            SimpleNamespace(all=lambda: [ext_row]),
        ]
        db.execute.return_value.all.return_value = [
            ("env-d", str(res_id), "agr.alliance.disease", envelope_json)
        ]

        workspace_layout.apply_flow_curation_layout_to_session(
            db,
            session_id=sid,
            curation_layout={
                "sources": [
                    {
                        "source_node_id": "step_disease",
                        "visible_fields": [
                            "object.pack.DiseaseAnnotation.disease_annotation_object.curie",
                            "object.pack.DiseaseAnnotation.disease_annotation_subject.subject_type",
                        ],
                        "hide_rules": [
                            {
                                "field": "object.pack.DiseaseAnnotation.disease_annotation_subject.subject_type",
                                "values": ["agm"],
                            }
                        ],
                    }
                ]
            },
        )
        assert session.workspace_layout == {
            "columns": [
                "disease_annotation_object.curie",
                "disease_annotation_subject.subject_type",
            ]
        }
        # Gene primary row visible; AGM subtype hidden by rule; clean supporting row hidden; blocking supporting row stays visible!
        assert not workspace_layout.is_layout_hidden(c_gene)
        assert workspace_layout.is_layout_hidden(c_agm)
        assert not workspace_layout.is_supporting_layout_hidden(c_agm)
        assert workspace_layout.is_layout_hidden(c_supp_clean)
        assert workspace_layout.is_supporting_layout_hidden(c_supp_clean)
        assert workspace_layout.is_supporting_layout_managed(c_supp_clean)
        assert c_supp_clean.candidate_metadata["layout_hidden_by"]["field_label"] == "Supporting reference"
        assert not workspace_layout.is_layout_hidden(c_supp_blocking)
        assert workspace_layout.is_supporting_layout_managed(c_supp_blocking)
        assert session.hidden_candidates == 2

    def test_apply_layout_fails_loudly_when_builtin_step_lacks_authoritative_domain_pack_id(self):
        sid = uuid4()
        res_id = uuid4()
        c_primary = _make_candidate(session_id=sid, order=0, envelope_id="env-no-pack", object_id="obj-p")
        session = _make_session([c_primary], adapter_key="disease")
        ext_row = SimpleNamespace(
            id=res_id,
            extraction_metadata={"execution_context": {"step_id": "step_disease"}},
            execution_receipt=None,
        )
        db = Mock()
        db.scalars.side_effect = [
            SimpleNamespace(first=lambda: session),
            SimpleNamespace(all=lambda: [ext_row]),
        ]
        # Missing domain_pack_key on envelope & metadata must fail loudly (no adapter-registry fallback)
        db.execute.return_value.all.return_value = [("env-no-pack", str(res_id), None, None)]
        with pytest.raises(RuntimeError, match="could not resolve the domain pack"):
            workspace_layout.apply_flow_curation_layout_to_session(
                db,
                session_id=sid,
                curation_layout={
                    "sources": [
                        {
                            "source_node_id": "step_disease",
                            "visible_fields": None,
                            "hide_rules": [],
                        }
                    ]
                },
            )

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
            return SimpleNamespace(created=True, session=SimpleNamespace(session_id=sid))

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
            return SimpleNamespace(created=True, session=SimpleNamespace(session_id=pdf_session_id))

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

    def test_sync_supporting_row_layout_visibility_unhides_on_new_blocker_and_rehides_when_clean(self):
        sid = uuid4()
        c_primary = _make_candidate(session_id=sid, order=0, envelope_id="env-d", object_id="obj-p")
        c_primary.candidate_metadata = {
            "object_type": "GeneDiseaseAnnotation",
            "object_role": "curatable_unit",
        }
        # Managed supporting row on a rules-only/default-columns session (workspace_layout is None!)
        c_supp = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-d",
            object_id="obj-s",
            validation_counts={"not_found": 1},
        )
        c_supp.candidate_metadata = {
            "object_type": "DiseaseAnnotationSubject",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Disease Subject",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Disease Subject"},
        }
        # Unconfigured sibling step's supporting row (no layout_supporting_managed) must NEVER be touched
        c_unconfigured_supp = _make_candidate(session_id=sid, order=2, envelope_id="env-other", object_id="obj-u")
        c_unconfigured_supp.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
        }
        session = _make_session([c_primary, c_supp, c_unconfigured_supp], adapter_key="disease")
        session.workspace_layout = None

        db = Mock()
        db.scalars.return_value.all.return_value = []

        changed = workspace_layout.sync_supporting_row_layout_visibility(
            db, session, write_session_snapshot=False
        )
        assert changed is True
        assert not workspace_layout.is_layout_hidden(c_supp)
        assert workspace_layout.is_supporting_layout_managed(c_supp)
        assert not workspace_layout.is_layout_hidden(c_unconfigured_supp)
        assert session.hidden_candidates == 0

        # Clearing the blocker re-hides c_supp EVEN THOUGH workspace_layout is None and 0 rows were hidden!
        c_supp.validation_snapshots = [
            SimpleNamespace(
                state=SimpleNamespace(value="completed"),
                field_results={"subject_identifier": {"status": "validated"}},
                summary={"counts": {"validated": 1}},
                completed_at=None,
                requested_at=None,
            )
        ]
        changed_back = workspace_layout.sync_supporting_row_layout_visibility(
            db, session, write_session_snapshot=False
        )
        assert changed_back is True
        assert workspace_layout.is_supporting_layout_hidden(c_supp)
        assert not workspace_layout.is_layout_hidden(c_unconfigured_supp)
        assert session.hidden_candidates == 1

    def test_validate_candidate_syncs_supporting_row_visibility_for_review_operations(self, monkeypatch):
        import src.lib.curation_workspace.session_validation_service as validation_service
        from src.schemas.curation_workspace import CurationCandidateValidationRequest

        sid = uuid4()
        c_primary = _make_candidate(session_id=sid, order=0, envelope_id="env-d", object_id="obj-p")
        c_supp = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-d",
            object_id="obj-s",
            validation_counts={"ambiguous": 1},
        )
        c_supp.candidate_metadata = {
            "object_type": "DiseaseAnnotationSubject",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Disease Subject",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Disease Subject"},
        }
        session = _make_session([c_primary, c_supp], adapter_key="disease")
        c_supp.session = session

        fake_snap = CurationValidationSnapshot(
            snapshot_id=str(uuid4()),
            scope=CurationValidationScope.CANDIDATE,
            session_id=str(sid),
            candidate_id=str(c_supp.id),
            adapter_key="disease",
            state=CurationValidationSnapshotState.COMPLETED,
            field_results={},
            summary=CurationValidationSummary(
                state=CurationValidationSnapshotState.COMPLETED,
                counts=CurationValidationCounts(ambiguous=1),
                last_validated_at=_now(),
            ),
            warnings=[],
            requested_at=_now(),
            completed_at=_now(),
        )
        monkeypatch.setattr(validation_service, "_load_candidate_for_write", lambda *a, **k: c_supp)
        monkeypatch.setattr(validation_service, "_load_session_for_validation", lambda *a, **k: session)
        monkeypatch.setattr(validation_service, "_validator_runtime_context_for_candidate", lambda *a, **k: None)
        monkeypatch.setattr(validation_service, "_apply_candidate_validation", lambda *a, **k: (fake_snap, True))
        monkeypatch.setattr(validation_service, "_candidate_payload", lambda cand: SimpleNamespace(candidate_id=str(cand.id)))

        db = Mock()
        db.scalars.return_value.all.return_value = []

        # Bypass Pydantic validation on CurationCandidateValidationResponse for minimal candidate stub
        monkeypatch.setattr(
            validation_service,
            "CurationCandidateValidationResponse",
            lambda **kwargs: SimpleNamespace(**kwargs),
        )
        validation_service.validate_candidate(
            db,
            c_supp.id,
            CurationCandidateValidationRequest(session_id=str(sid), candidate_id=str(c_supp.id), force=True),
            user_id="curator-1",
        )
        # Revalidate via validate_candidate revealed the newly blocking supporting row and updated counts
        assert not workspace_layout.is_layout_hidden(c_supp)
        assert session.hidden_candidates == 0

    def test_submission_preserves_hidden_supporting_reference_links_while_excluding_rule_hidden(self, monkeypatch):
        sid = uuid4()
        env_id = "env-disease-submit"
        c_primary = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="obj-primary",
            display_label="Gene-Disease",
            metadata={"object_type": "GeneDiseaseAnnotation", "object_role": "curatable_unit"},
        )
        c_supp_hidden = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id=env_id,
            object_id="obj-supp",
            display_label="DOID:14330",
            metadata={
                "object_type": "DOTerm",
                "object_role": "validated_reference",
                "layout_supporting_managed": True,
                "layout_hidden": True,
                "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            },
        )
        c_rule_hidden = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id=env_id,
            object_id="obj-rule",
            display_label="Hidden AGM Row",
            metadata={
                "object_type": "AGMDiseaseAnnotation",
                "object_role": "curatable_unit",
                "layout_hidden": True,
                "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_HIDE_RULE,
            },
        )
        envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.disease",
            domain_pack_version="1.0.0",
            extracted_objects=[
                CuratableObjectEnvelope(
                    object_id="obj-primary",
                    object_type="GeneDiseaseAnnotation",
                    payload={},
                    object_refs=[ObjectRef(object_id="obj-supp"), ObjectRef(object_id="obj-rule")],
                ),
                CuratableObjectEnvelope(object_id="obj-supp", object_type="DOTerm", payload={}),
                CuratableObjectEnvelope(object_id="obj-rule", object_type="AGMDiseaseAnnotation", payload={}),
            ],
        )
        env_row = SimpleNamespace(
            envelope_id=env_id,
            revision=1,
            document_id=uuid4(),
            envelope_json=envelope.model_dump(mode="json"),
            schema_provider="linkml",
            schema_ref_json={},
            object_model_ref_json={},
            model_field_ref_json={},
        )
        db = Mock()
        db.scalars.side_effect = [
            SimpleNamespace(all=lambda: [env_row]),
            SimpleNamespace(all=lambda: []),
        ]

        from dataclasses import dataclass

        @dataclass(frozen=True)
        class _StubObjCtx:
            candidate_id: str
            envelope_id: str
            object_id: str
            status: str = "ready"
            blockers: tuple = ()
            warnings: tuple = ()

        monkeypatch.setattr(
            session_submission_service,
            "_build_domain_envelope_object_context",
            lambda **kwargs: _StubObjCtx(
                candidate_id=str(kwargs["candidate"].id),
                envelope_id=env_id,
                object_id=kwargs["candidate"].object_id,
            ),
        )

        candidates_map = {
            str(c_primary.id): c_primary,
            str(c_supp_hidden.id): c_supp_hidden,
            str(c_rule_hidden.id): c_rule_hidden,
        }
        ctx = session_submission_service._build_domain_envelope_submission_context(
            db=db,
            candidates=candidates_map,
            target_candidate_ids=[str(c_primary.id)],
            user_id="curator-1",
        )
        snapshot = ctx.envelope_snapshots[env_id]
        assert snapshot["selected_object_ids"] == ["obj-primary"]
        included_ids = [obj["object_id"] for obj in snapshot["extracted_objects"]]
        assert "obj-primary" in included_ids
        assert "obj-supp" in included_ids
        assert "obj-rule" not in included_ids

    def test_mixed_adapter_reuse_checks_column_requirements_per_group(self):
        from src.schemas.curation_workspace import CurationSessionStatus

        doc_id = uuid4()
        generic_sid = uuid4()
        disease_sid = uuid4()
        ext_generic = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=str(doc_id),
            adapter_key="generic",
            agent_key="ca_custom",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_custom"}},
            created_at=_now(),
        )
        ext_disease = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=str(doc_id),
            adapter_key="disease",
            agent_key="disease_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_disease"}},
            created_at=_now(),
        )
        curation_layout_payload = {
            "sources": [
                {
                    "source_node_id": "step_custom",
                    "visible_fields": ["object.attribute.source"],
                    "hide_rules": [],
                },
                {
                    "source_node_id": "step_disease",
                    "visible_fields": None,
                    "hide_rules": [],
                },
            ]
        }
        # Reviewed disease session legitimately has workspace_layout=None (columns requested ONLY on generic step!)
        generic_session = SimpleNamespace(
            id=generic_sid,
            adapter_key="generic",
            status=CurationSessionStatus.IN_PROGRESS,
            reviewed_candidates=1,
            workspace_layout={"columns": ["attributes.source"]},
            hidden_candidates=0,
            candidates=[],
        )
        disease_session = SimpleNamespace(
            id=disease_sid,
            adapter_key="disease",
            status=CurationSessionStatus.IN_PROGRESS,
            reviewed_candidates=1,
            workspace_layout=None,
            hidden_candidates=1,
            candidates=[],
        )
        db = Mock()
        db.execute.return_value.all.return_value = [
            (generic_sid, "generic", ext_generic.extraction_result_id),
            (disease_sid, "disease", ext_disease.extraction_result_id),
        ]
        db.scalars.side_effect = [
            SimpleNamespace(first=lambda: generic_session),
            SimpleNamespace(first=lambda: disease_session),
        ]
        groups = [
            bootstrap_service._HandoffPrepGroup(
                adapter_key="generic", records=[ext_generic], apply_layout=True
            ),
            bootstrap_service._HandoffPrepGroup(
                adapter_key="disease", records=[ext_disease], apply_layout=True
            ),
        ]
        reusable = bootstrap_service._find_reusable_flow_handoff_sessions(
            db,
            extraction_results=[ext_generic, ext_disease],
            document_id=str(doc_id),
            flow_run_id="run-mixed",
            runner_user_id="curator-1",
            adapter_keys=["generic", "disease"],
            prep_groups=groups,
            curation_layout=curation_layout_payload,
        )
        assert reusable == [str(generic_sid), str(disease_sid)]

    def test_stale_selected_projection_never_hides_supporting_reference_row(self, monkeypatch):
        from src.lib.validation_history.store import HistoryConflict
        import src.lib.validation_history.projection as projection_mod

        sid = uuid4()
        c_supp = _make_candidate(session_id=sid, order=0, envelope_id="env-stale", object_id="obj-supp")
        c_supp.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "DO Term",
        }
        stale_env = DomainEnvelope(
            envelope_id="env-stale",
            domain_pack_id="agr.alliance.disease",
            domain_pack_version="1.0.0",
            extracted_objects=[CuratableObjectEnvelope(object_id="obj-supp", object_type="DOTerm", payload={})],
            metadata={
                "selected_projection": {"revision": 1},
                "validation_history": {"session_id": "hist-1"},
            },
        )
        c_supp.domain_envelope = SimpleNamespace(
            envelope_id="env-stale",
            document_id=uuid4(),
            envelope_json=stale_env.model_dump(mode="json"),
        )
        session = _make_session([c_supp], adapter_key="disease")
        session.created_by_id = "curator-1"

        def _raise_conflict(*_args, **_kwargs):
            raise HistoryConflict("projection stale")

        monkeypatch.setattr(projection_mod, "read_published_projection_in_transaction", _raise_conflict)
        changed = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session, write_session_snapshot=False, user_id="curator-1"
        )
        assert changed is False
        assert not workspace_layout.is_layout_hidden(c_supp)

    def test_unconfigured_same_adapter_sibling_preserves_supporting_draft_columns(self):
        sid = uuid4()
        res_cfg = uuid4()
        res_uncfg = uuid4()
        c_cfg = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-cfg",
            object_id="obj-cfg",
            draft_fields=[{"field_key": "negated", "label": "Negated", "value": False, "order": 0}],
        )
        c_cfg.candidate_metadata = {"object_type": "PhenotypeAnnotation", "object_role": "curatable_unit"}
        c_uncfg_supp = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-uncfg",
            object_id="obj-uncfg-supp",
            draft_fields=[
                {"field_key": "subject_identifier", "label": "Subject ID", "value": "WB:WBVar1", "order": 0},
                {"field_key": "subject_name", "label": "Subject Name", "value": "e1370", "order": 1},
            ],
        )
        c_uncfg_supp.candidate_metadata = {"object_type": "PhenotypeSubject", "object_role": "validated_reference"}
        session = _make_session([c_cfg, c_uncfg_supp], adapter_key="phenotype")
        ext_cfg = SimpleNamespace(
            id=res_cfg,
            extraction_metadata={"execution_context": {"step_id": "step_pheno_cfg"}},
            execution_receipt=None,
        )
        ext_uncfg = SimpleNamespace(
            id=res_uncfg,
            extraction_metadata={"execution_context": {"step_id": "step_pheno_uncfg"}},
            execution_receipt=None,
        )
        db = Mock()
        db.scalars.side_effect = [
            SimpleNamespace(first=lambda: session),
            SimpleNamespace(all=lambda: [ext_cfg, ext_uncfg]),
        ]
        env_cfg_json = DomainEnvelope(
            envelope_id="env-cfg",
            domain_pack_id="agr.alliance.phenotype",
            domain_pack_version="1.0.0",
            extracted_objects=[CuratableObjectEnvelope(object_id="obj-cfg", object_type="PhenotypeAnnotation", payload={})],
        ).model_dump(mode="json")
        env_uncfg_json = DomainEnvelope(
            envelope_id="env-uncfg",
            domain_pack_id="agr.alliance.phenotype",
            domain_pack_version="1.0.0",
            extracted_objects=[CuratableObjectEnvelope(object_id="obj-uncfg-supp", object_type="PhenotypeSubject", payload={})],
        ).model_dump(mode="json")
        db.execute.return_value.all.return_value = [
            ("env-cfg", str(res_cfg), "agr.alliance.phenotype", env_cfg_json),
            ("env-uncfg", str(res_uncfg), "agr.alliance.phenotype", env_uncfg_json),
        ]

        workspace_layout.apply_flow_curation_layout_to_session(
            db,
            session_id=sid,
            curation_layout={
                "sources": [
                    {
                        "source_node_id": "step_pheno_cfg",
                        "visible_fields": ["object.pack.PhenotypeAnnotation.negated"],
                        "hide_rules": [],
                    }
                ]
            },
        )
        cols = session.workspace_layout["columns"]
        assert cols[0] == "negated"
        assert "subject_identifier" in cols
        assert "subject_name" in cols
        # Unconfigured sibling supporting row remains visible and unmanaged
        assert not workspace_layout.is_layout_hidden(c_uncfg_supp)
        assert not workspace_layout.is_supporting_layout_managed(c_uncfg_supp)

    def test_bulk_refresh_operation_snapshots_defers_sync_until_all_candidates_refresh(self, monkeypatch):
        import src.lib.curation_workspace.review_operations as review_ops
        import src.lib.curation_workspace.session_validation_service as validation_service

        sid = uuid4()
        c_supp = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-d",
            object_id="obj-s",
            validation_counts={"ambiguous": 1},
        )
        c_supp.candidate_metadata = {
            "object_type": "DiseaseAnnotationSubject",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Disease Subject",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
        }
        c_primary = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-d",
            object_id="obj-p",
            validation_counts={"validated": 1},
        )
        session = _make_session([c_supp, c_primary], adapter_key="disease")

        op_row = SimpleNamespace(
            id="op-1",
            artifacts=[
                {
                    "candidate_id": str(c_supp.id),
                    "intents": [{"object_id": "obj-s"}, {"object_id": "obj-p"}],
                }
            ],
        )
        db = Mock()
        db.scalars.side_effect = [
            [c_supp.id, c_primary.id],
            SimpleNamespace(all=lambda: []),
        ]

        @contextmanager
        def _fake_begin():
            yield db

        monkeypatch.setattr(review_ops.store, "SessionLocal", SimpleNamespace(begin=_fake_begin))
        monkeypatch.setattr(review_ops, "get", lambda *_a, **_k: op_row)
        monkeypatch.setattr(
            review_ops,
            "candidate_binding",
            lambda *_a, **_k: (c_supp, None, None, None, None),
        )
        monkeypatch.setattr(validation_service, "_load_session_for_validation", lambda *_a, **_k: session)

        refresh_calls: list[tuple[str, bool]] = []

        def _fake_refresh_candidate(_db, cand_id, *, owner_id, groups, sync_supporting_visibility=True):
            refresh_calls.append((str(cand_id), sync_supporting_visibility))
            if cand_id == c_primary.id:
                # Primary candidate gains a new not_found count AFTER c_supp refreshed
                c_primary.validation_snapshots[0].summary = CurationValidationSummary(
                    state=CurationValidationSnapshotState.COMPLETED,
                    counts=CurationValidationCounts(not_found=2),
                    last_validated_at=_now(),
                ).model_dump(mode="json")

        monkeypatch.setattr(review_ops, "refresh_candidate_snapshot", _fake_refresh_candidate)

        review_ops.refresh_operation_snapshots("op-1", owner_id="curator-1", groups=())

        # Both candidate refreshes ran with sync deferred; final session snapshot includes BOTH updates!
        assert refresh_calls == [(str(c_supp.id), False), (str(c_primary.id), False)]
        assert not workspace_layout.is_layout_hidden(c_supp)
        assert len(session.validation_snapshots) == 1
        final_counts = session.validation_snapshots[-1].summary["counts"]
        assert final_counts["ambiguous"] == 1
        assert final_counts["not_found"] == 2

        # Even when supporting visibility does NOT change, bulk refresh still updates the session aggregate
        c_supp_clean = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-d",
            object_id="obj-s-clean",
            validation_counts={"validated": 1},
        )
        c_supp_clean.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "DO Term",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
        }
        c_primary_1 = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-d",
            object_id="obj-p1",
            validation_counts={"validated": 1},
        )
        c_primary_2 = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id="env-d",
            object_id="obj-p2",
            validation_counts={"not_found": 3},
        )
        session_unchanged = _make_session(
            [c_supp_clean, c_primary_1, c_primary_2], adapter_key="disease"
        )
        # Curator is positioned on the second visible record; bulk revalidation must preserve it!
        session_unchanged.current_candidate_id = c_primary_2.id
        db_unchanged = Mock()
        db_unchanged.scalars.return_value.all.return_value = []
        updated = workspace_layout.sync_supporting_row_layout_visibility(
            db_unchanged,
            session_unchanged,
            write_session_snapshot=True,
            always_recompute_session_snapshot=True,
            user_id="curator-1",
        )
        assert updated is True
        assert workspace_layout.is_supporting_layout_hidden(c_supp_clean)
        assert session_unchanged.current_candidate_id == c_primary_2.id
        assert len(session_unchanged.validation_snapshots) == 1
        assert session_unchanged.validation_snapshots[-1].summary["counts"]["not_found"] == 3

    def test_missing_object_in_verified_envelope_and_malformed_envelope_reporting(self, monkeypatch):
        import src.lib.observability.runtime as obs_runtime

        sid = uuid4()
        # 1) Verified envelope missing the supporting candidate's object_id keeps row visible
        #    even when cached candidate_metadata["validation_state"] is "clear"
        c_missing = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-verified",
            object_id="obj-dangling",
        )
        c_missing.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "validation_state": "clear",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "DO Term",
        }
        valid_env = DomainEnvelope(
            envelope_id="env-verified",
            domain_pack_id="agr.alliance.disease",
            domain_pack_version="1.0.0",
            extracted_objects=[CuratableObjectEnvelope(object_id="obj-other", object_type="DOTerm", payload={})],
        )
        c_missing.domain_envelope = SimpleNamespace(
            envelope_id="env-verified",
            document_id=uuid4(),
            envelope_json=valid_env.model_dump(mode="json"),
        )
        session_missing = _make_session([c_missing], adapter_key="disease")
        changed_missing = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session_missing, write_session_snapshot=False, user_id="curator-1"
        )
        assert changed_missing is False
        assert not workspace_layout.is_layout_hidden(c_missing)

        # 2) Malformed persisted envelope reports a sanitized exception (no raw payload text) and keeps row visible
        reported: list[tuple[Exception, dict]] = []
        monkeypatch.setattr(
            obs_runtime,
            "report_runtime_exception",
            lambda exc, **kwargs: reported.append((exc, kwargs)),
        )
        c_bad = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-corrupt",
            object_id="obj-s",
        )
        c_bad.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "validation_state": "clear",
            "layout_supporting_managed": True,
        }
        c_bad.domain_envelope = SimpleNamespace(
            envelope_id="env-corrupt",
            document_id=uuid4(),
            envelope_json={"envelope_id": "env-corrupt", "secret_text": "SENSITIVE_PAPER_EXCERPT"},
        )
        session_bad = _make_session([c_bad], adapter_key="disease")
        changed_bad = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session_bad, write_session_snapshot=False, user_id="curator-1"
        )
        assert changed_bad is False
        assert not workspace_layout.is_layout_hidden(c_bad)
        assert len(reported) == 1
        exc, kwargs = reported[0]
        assert "SENSITIVE_PAPER_EXCERPT" not in str(exc)
        assert kwargs["component"] == "curation_workspace"
        assert kwargs["operation"] == "supporting_row_envelope_validation"
        assert kwargs["include_request"] is False

        # 3) Malformed non-object (list) persisted envelope is also validated, reported, and NOT hidden
        c_list_bad = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-list",
            object_id="obj-s",
        )
        c_list_bad.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "validation_state": "clear",
            "layout_supporting_managed": True,
        }
        c_list_bad.domain_envelope = SimpleNamespace(
            envelope_id="env-list",
            document_id=uuid4(),
            envelope_json=[],
        )
        session_list_bad = _make_session([c_list_bad], adapter_key="disease")
        changed_list = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session_list_bad, write_session_snapshot=False, user_id="curator-1"
        )
        assert changed_list is False
        assert not workspace_layout.is_layout_hidden(c_list_bad)
        assert len(reported) == 2

        # 4) Persisted JSON null (None) is validated, reported, and NOT hidden on revalidation OR handoff
        c_null_reval = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-null-reval",
            object_id="obj-s",
        )
        c_null_reval.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "validation_state": "clear",
            "layout_supporting_managed": True,
        }
        c_null_reval.domain_envelope = SimpleNamespace(
            envelope_id="env-null-reval",
            document_id=uuid4(),
            envelope_json=None,
        )
        session_null_reval = _make_session([c_null_reval], adapter_key="disease")
        assert (
            workspace_layout.sync_supporting_row_layout_visibility(
                Mock(), session_null_reval, write_session_snapshot=False, user_id="curator-1"
            )
            is False
        )
        assert not workspace_layout.is_layout_hidden(c_null_reval)
        assert len(reported) == 3

        res_null_id = uuid4()
        c_null_handoff = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-null-handoff",
            object_id="obj-s",
        )
        c_null_handoff.candidate_metadata = {
            "object_type": "DOTerm",
            "object_role": "validated_reference",
            "validation_state": "clear",
        }
        session_null_handoff = _make_session([c_null_handoff], adapter_key="disease")
        ext_null = SimpleNamespace(
            id=res_null_id,
            extraction_metadata={"execution_context": {"step_id": "step_disease"}},
            execution_receipt=None,
        )
        db_null = Mock()
        db_null.scalars.side_effect = [
            SimpleNamespace(first=lambda: session_null_handoff),
            SimpleNamespace(all=lambda: [ext_null]),
        ]
        db_null.execute.return_value.all.return_value = [
            ("env-null-handoff", str(res_null_id), "agr.alliance.disease", None)
        ]
        workspace_layout.apply_flow_curation_layout_to_session(
            db_null,
            session_id=sid,
            curation_layout={
                "sources": [
                    {"source_node_id": "step_disease", "visible_fields": None, "hide_rules": []}
                ]
            },
        )
        assert not workspace_layout.is_layout_hidden(c_null_handoff)
        assert workspace_layout.is_supporting_layout_managed(c_null_handoff)
        assert len(reported) == 4


class TestDefaultSupportingRowLayoutForChatSessions:
    def test_allele_chat_session_with_real_structural_checks_separates_supporting_rows_and_preserves_submit_blocker(
        self, monkeypatch
    ):
        from dataclasses import dataclass

        from agr_ai_curation_alliance.domain_packs.allele.submit import (
            build_allele_association_submission_plan,
        )
        from src.lib.curation_workspace.adapter_registry import (
            resolve_curation_domain_pack_by_id,
        )
        from src.lib.domain_packs.structural_checks import (
            run_domain_envelope_structural_checks,
        )
        from src.schemas.domain_envelope import (
            CuratableObjectEnvelope,
            DomainEnvelope,
            ObjectRef,
        )

        sid = uuid4()
        env_id = "env-allele-chat-1"

        c_assoc_1 = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-1",
            display_label="crb[11A22]",
        )
        c_assoc_1.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_assoc_2 = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-2",
            display_label="crb[p13A9]",
        )
        c_assoc_2.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_assoc_3 = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-3",
            display_label="crb[8F105]",
        )
        c_assoc_3.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_ref = _make_candidate(
            session_id=sid,
            order=3,
            envelope_id=env_id,
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        c_ref.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }
        c_allele_1 = _make_candidate(
            session_id=sid,
            order=4,
            envelope_id=env_id,
            object_id="validated-reference:Allele:7c2ec9fa4af0a295f2c4cb7a",
            display_label="crb[11A22]",
        )
        c_allele_1.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
        }
        c_allele_2 = _make_candidate(
            session_id=sid,
            order=5,
            envelope_id=env_id,
            object_id="validated-reference:Allele:893a4f62e3739db6b0f11904",
            display_label="crb[8F105]",
        )
        c_allele_2.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
        }

        raw_envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=[
                CuratableObjectEnvelope(
                    pending_ref_id="paper-reference-1",
                    object_type="Reference",
                    object_role="validated_reference",
                    payload={},
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="evidence-quote-1",
                    object_type="EvidenceQuote",
                    object_role="metadata_only",
                    payload={"verified_quote": "crb[11A22] is a null allele."},
                ),
                CuratableObjectEnvelope(
                    object_id="validated-reference:Allele:7c2ec9fa4af0a295f2c4cb7a",
                    object_type="Allele",
                    object_role="validated_reference",
                    payload={
                        "allele_symbol": "crb<sup>11A22</sup>",
                        "primary_external_id": "FB:FBal0001817",
                        "taxon": "NCBITaxon:7227",
                    },
                ),
                CuratableObjectEnvelope(
                    object_id="validated-reference:Allele:893a4f62e3739db6b0f11904",
                    object_type="Allele",
                    object_role="validated_reference",
                    payload={
                        "allele_symbol": "crb<sup>8F105</sup>",
                        "primary_external_id": "FB:FBal0001816",
                        "taxon": "NCBITaxon:7227",
                    },
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-1",
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={
                        "association_kind": "allele_paper_evidence",
                        "mention": "crb 11A22",
                        "allele_identifier": "FB:FBal0001817",
                    },
                    object_refs=[
                        ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                        ObjectRef(
                            object_id="validated-reference:Allele:7c2ec9fa4af0a295f2c4cb7a",
                            object_type="Allele",
                        ),
                        ObjectRef(pending_ref_id="evidence-quote-1", object_type="EvidenceQuote"),
                    ],
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-2",
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={
                        "association_kind": "allele_paper_evidence",
                        "mention": "crb p13A9",
                    },
                    object_refs=[
                        ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                        ObjectRef(pending_ref_id="evidence-quote-1", object_type="EvidenceQuote"),
                    ],
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-3",
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={
                        "association_kind": "allele_paper_evidence",
                        "mention": "crb 8F105",
                        "allele_identifier": "FB:FBal0001816",
                    },
                    object_refs=[
                        ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                        ObjectRef(
                            object_id="validated-reference:Allele:893a4f62e3739db6b0f11904",
                            object_type="Allele",
                        ),
                        ObjectRef(pending_ref_id="evidence-quote-1", object_type="EvidenceQuote"),
                    ],
                ),
            ],
        )

        # Run real allele structural checks: KANBAN-2337 aligned Reference.reference_id
        # with phenotype/disease (deferred resolution, enforced at submission time), so
        # paper-reference-1 has no premature structural error while still remaining hidden
        # as a supporting reference and enforced by allele/submit.py.
        allele_pack = resolve_curation_domain_pack_by_id("agr.alliance.allele")
        assert allele_pack is not None
        envelope = run_domain_envelope_structural_checks(raw_envelope, allele_pack).envelope
        assert not any(
            f.code == "domain_pack.required_field_missing"
            and f.field_ref is not None
            and f.field_ref.object_ref.pending_ref_id == "paper-reference-1"
            and f.field_ref.field_path == "reference_id"
            for f in envelope.validation_findings
        )

        all_candidates = [c_assoc_1, c_assoc_2, c_assoc_3, c_ref, c_allele_1, c_allele_2]
        session = _make_session(all_candidates, adapter_key="allele")
        session.flow_run_id = None
        # Point starting candidate at a supporting row to confirm it shifts to a visible primary row
        session.current_candidate_id = c_ref.id

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "agr.alliance.allele", envelope.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(
            db,
            session_id=sid,
        )

        assert changed is True
        assert session.workspace_layout is None
        # 3 primary AllelePaperEvidenceAssociation rows stay visible
        for primary in (c_assoc_1, c_assoc_2, c_assoc_3):
            assert workspace_layout.is_visible_candidate(primary)
            assert not workspace_layout.is_supporting_layout_managed(primary)
        # All 3 supporting records (including paper-reference-1 with its Reference.reference_id
        # structural error) stay separated from the primary grid!
        for supporting, expected_type in (
            (c_ref, "Reference"),
            (c_allele_1, "Allele"),
            (c_allele_2, "Allele"),
        ):
            assert workspace_layout.is_layout_hidden(supporting)
            assert workspace_layout.is_supporting_layout_hidden(supporting)
            assert workspace_layout.is_supporting_layout_managed(supporting)
            assert supporting.candidate_metadata["layout_hidden_by"] == {
                "field_label": "Supporting reference",
                "value": expected_type,
            }

        assert session.total_candidates == 3
        assert session.pending_candidates == 3
        assert session.hidden_candidates == 3
        assert session.current_candidate_id == c_assoc_1.id

        # Second call is idempotent and returns False
        assert (
            workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)
            is False
        )

        # Hidden supporting records expose their validation state cleanly (clear here
        # because Reference.reference_id is deferred to submission time).
        hidden_records = workspace_layout.hidden_records_payload(session.candidates)
        assert [rec.display_label for rec in hidden_records] == [
            "paper-reference-1",
            "crb[11A22]",
            "crb[8F105]",
        ]
        assert hidden_records[0].validation_state == "clear"
        assert hidden_records[0].validation_summary is None
        assert hidden_records[1].validation_state == "clear"
        assert hidden_records[1].validation_summary is None

        # Revalidation on a chat session refreshes supporting validation state/summary
        # without ever popping paper-reference-1 back into the primary grid.
        env_row = SimpleNamespace(
            envelope_id=env_id,
            revision=4,
            document_id=session.document_id,
            envelope_json=envelope.model_dump(mode="json"),
            schema_provider="alliance_linkml",
            schema_ref_json={},
            object_model_ref_json={},
            model_field_ref_json={},
        )
        for cand in (c_ref, c_allele_1, c_allele_2):
            cand.domain_envelope = env_row
        reval_changed = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session, write_session_snapshot=False
        )
        assert reval_changed is False
        assert workspace_layout.is_supporting_layout_hidden(c_ref)
        assert session.total_candidates == 3
        assert session.hidden_candidates == 3

        # Curator write guard & submission readiness use supporting-reference wording (not flow layout)
        with pytest.raises(HTTPException) as write_exc:
            workspace_layout.require_visible_candidate_for_curator_write(c_ref)
        assert write_exc.value.status_code == 409
        assert write_exc.value.detail == workspace_layout.SUPPORTING_HIDDEN_WRITE_ERROR_DETAIL
        assert "Curation Handoff" not in write_exc.value.detail

        readiness = session_submission_service._candidate_submission_readiness(c_ref, None)
        assert readiness.ready is False
        assert any("Supporting reference record" in r for r in readiness.blocking_reasons)
        assert all("Curation window layout" not in r for r in readiness.blocking_reasons)

        # Real session_submission_service context pulls hidden supporting Reference & Allele objects
        # via reference links so allele/submit.py still enforces alliance.allele.reference_id_unresolved!
        for cand in all_candidates:
            cand.envelope_revision = 4

        @dataclass(frozen=True)
        class _StubObjCtx:
            candidate_id: str
            envelope_id: str
            object_id: str
            status: str = "ready"
            blockers: tuple = ()
            warnings: tuple = ()

        monkeypatch.setattr(
            session_submission_service,
            "_build_domain_envelope_object_context",
            lambda **kwargs: _StubObjCtx(
                candidate_id=str(kwargs["candidate"].id),
                envelope_id=env_id,
                object_id=kwargs["candidate"].object_id,
            ),
        )
        submit_db = Mock()
        submit_db.scalars.side_effect = [
            SimpleNamespace(all=lambda: [env_row]),
            SimpleNamespace(all=lambda: []),
        ]
        candidates_map = {str(cand.id): cand for cand in all_candidates}
        ctx = session_submission_service._build_domain_envelope_submission_context(
            db=submit_db,
            candidates=candidates_map,
            target_candidate_ids=[str(c_assoc_1.id), str(c_assoc_2.id), str(c_assoc_3.id)],
            user_id="curator-1",
        )
        snapshot = ctx.envelope_snapshots[env_id]
        assert sorted(snapshot["selected_object_ids"]) == [
            "allele-paper-evidence-association-1",
            "allele-paper-evidence-association-2",
            "allele-paper-evidence-association-3",
        ]
        pulled_types = {obj["object_type"] for obj in snapshot["extracted_objects"]}
        assert "Reference" in pulled_types
        assert "Allele" in pulled_types

        snapshot_envelope = DomainEnvelope.model_validate(
            {
                "envelope_id": snapshot["envelope_id"],
                "domain_pack_id": snapshot["domain_pack_id"],
                "domain_pack_version": snapshot["domain_pack_version"],
                "extracted_objects": snapshot["extracted_objects"],
            }
        )
        plan = build_allele_association_submission_plan(
            snapshot_envelope,
            selected_object_ids=snapshot["selected_object_ids"],
        )
        blocker_codes = {blocker["code"] for blocker in plan["blockers"]}
        assert "alliance.allele.reference_id_unresolved" in blocker_codes

    def test_chat_revalidation_refreshes_supporting_validation_summary_without_unhiding(self):
        from src.schemas.domain_envelope import (
            CuratableObjectEnvelope,
            DomainEnvelope,
            ObjectRef,
            ValidationFinding,
            ValidationFindingSeverity,
            ValidationFindingStatus,
        )

        sid = uuid4()
        env_id = "env-allele-reval-summary"
        c_assoc = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-1",
            display_label="crb[11A22]",
        )
        c_assoc.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_ref = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id=env_id,
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        c_ref.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }

        blocking_env = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=[
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-1",
                    object_type="AllelePaperEvidenceAssociation",
                    payload={},
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="paper-reference-1",
                    object_type="Reference",
                    payload={},
                ),
            ],
            validation_findings=[
                ValidationFinding(
                    finding_id="f-ref-blocker",
                    code="reference_unresolved",
                    severity=ValidationFindingSeverity.BLOCKER,
                    status=ValidationFindingStatus.OPEN,
                    message="Reference identity could not be resolved.",
                    object_ref=ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                )
            ],
        )
        session = _make_session([c_assoc, c_ref], adapter_key="allele")
        session.flow_run_id = None

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "agr.alliance.allele", blocking_env.model_dump(mode="json"))
        ]

        workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)

        assert workspace_layout.is_supporting_layout_hidden(c_ref)
        hidden_before = workspace_layout.hidden_records_payload(session.candidates)
        assert len(hidden_before) == 1
        assert hidden_before[0].validation_state == "blocked"
        assert hidden_before[0].validation_summary == "Reference identity could not be resolved."

        # Once the finding clears, sync refreshes metadata to clear while keeping it separated
        clean_env = blocking_env.model_copy(update={"validation_findings": []})
        c_ref.domain_envelope = SimpleNamespace(
            envelope_id=env_id,
            document_id=session.document_id,
            envelope_json=clean_env.model_dump(mode="json"),
        )
        reval_changed = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session, write_session_snapshot=False
        )
        assert reval_changed is False
        assert workspace_layout.is_supporting_layout_hidden(c_ref)
        hidden_after = workspace_layout.hidden_records_payload(session.candidates)
        assert hidden_after[0].validation_state == "clear"
        assert hidden_after[0].validation_summary is None

    @pytest.mark.parametrize(
        ("adapter_key", "pack_id", "primary_type", "supporting_types"),
        [
            (
                "phenotype",
                "agr.alliance.phenotype",
                "PhenotypeAnnotation",
                ("Reference", "PhenotypeTerm"),
            ),
            (
                "disease",
                "agr.alliance.disease",
                "GeneDiseaseAnnotation",
                ("Reference", "DOTerm"),
            ),
        ],
    )
    def test_separates_phenotype_and_disease_supporting_rows(
        self, adapter_key, pack_id, primary_type, supporting_types
    ):
        from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

        sid = uuid4()
        env_id = f"env-{adapter_key}-chat"
        c_primary = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="primary-1",
            display_label="Primary annotation",
        )
        c_primary.candidate_metadata = {
            "object_type": primary_type,
            "object_role": "curatable_unit",
        }
        supporting_candidates = []
        extracted_objects = [
            CuratableObjectEnvelope(object_id="primary-1", object_type=primary_type, payload={})
        ]
        for idx, supp_type in enumerate(supporting_types, start=1):
            cand = _make_candidate(
                session_id=sid,
                order=idx,
                envelope_id=env_id,
                object_id=f"supp-{idx}",
                display_label=f"Supporting {supp_type}",
            )
            cand.candidate_metadata = {
                "object_type": supp_type,
                "object_role": "validated_reference",
            }
            supporting_candidates.append(cand)
            extracted_objects.append(
                CuratableObjectEnvelope(object_id=f"supp-{idx}", object_type=supp_type, payload={})
            )

        envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id=pack_id,
            domain_pack_version="1.0.0",
            extracted_objects=extracted_objects,
        )
        session = _make_session([c_primary, *supporting_candidates], adapter_key=adapter_key)
        session.flow_run_id = None

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, pack_id, envelope.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)

        assert changed is True
        assert workspace_layout.is_visible_candidate(c_primary)
        for cand in supporting_candidates:
            assert workspace_layout.is_supporting_layout_hidden(cand)
            assert workspace_layout.is_supporting_layout_managed(cand)
        assert session.total_candidates == 1
        assert session.hidden_candidates == len(supporting_candidates)

    @pytest.mark.parametrize("flow_run_id", [None, "flow-run-gene-1"])
    def test_keeps_gene_validated_reference_rows_visible(self, flow_run_id):
        from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

        sid = uuid4()
        env_id = "env-gene-session"
        c_gene = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="gene-mention-evidence-crb-1",
            display_label="crb",
        )
        c_gene.candidate_metadata = {
            "object_type": "gene_mention_evidence",
            "object_role": "validated_reference",
        }
        envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="gene",
            domain_pack_version="0.1.0",
            extracted_objects=[
                CuratableObjectEnvelope(
                    pending_ref_id="gene-mention-evidence-crb-1",
                    object_type="gene_mention_evidence",
                    object_role="validated_reference",
                    payload={},
                )
            ],
        )
        session = _make_session([c_gene], adapter_key="gene")
        session.flow_run_id = flow_run_id

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "gene", envelope.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)

        assert changed is False
        assert workspace_layout.is_visible_candidate(c_gene)
        assert not workspace_layout.is_layout_hidden(c_gene)
        assert not workspace_layout.is_supporting_layout_managed(c_gene)
        assert session.total_candidates == 1
        assert session.hidden_candidates == 0

    @pytest.mark.parametrize(
        ("adapter_key", "flow_run_id"),
        [
            ("generic", None),
            ("generic", "flow-run-123"),
            (None, "flow-run-123"),
        ],
    )
    def test_skips_generic_sessions(self, adapter_key, flow_run_id):
        sid = uuid4()
        c_supp = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-skip-1",
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        c_supp.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }
        session = _make_session([c_supp], adapter_key=adapter_key)
        session.flow_run_id = flow_run_id

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)

        assert changed is False
        assert workspace_layout.is_visible_candidate(c_supp)
        assert not workspace_layout.is_supporting_layout_managed(c_supp)
        db.execute.assert_not_called()

    def test_flow_allele_session_separates_clean_supporting_rows_and_aggregates_visible_only_counts(
        self,
    ):
        from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

        sid = uuid4()
        env_id = "env-allele-flow-sue"

        # 11 primary AllelePaperEvidenceAssociation rows: 1 resolved (3 validated fields) + 10 with findings
        primary_candidates = []
        extracted_objects = []
        for idx in range(11):
            obj_id = f"allele-paper-evidence-association-{idx + 1}"
            counts = {"validated": 3} if idx == 0 else {"not_found": 3}
            cand = _make_candidate(
                session_id=sid,
                order=idx,
                envelope_id=env_id,
                object_id=obj_id,
                display_label="Ptprc[a]" if idx == 0 else f"allele-{idx + 1}",
                validation_counts=counts,
            )
            cand.candidate_metadata = {
                "object_type": "AllelePaperEvidenceAssociation",
                "object_role": "curatable_unit",
            }
            primary_candidates.append(cand)
            extracted_objects.append(
                CuratableObjectEnvelope(
                    pending_ref_id=obj_id,
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={"association_kind": "allele_paper_evidence"},
                )
            )

        # Supporting Reference + resolved Allele (3 validated fields that previously doubled footer counts)
        c_ref = _make_candidate(
            session_id=sid,
            order=11,
            envelope_id=env_id,
            object_id="paper-reference-1",
            display_label="paper-reference-1",
            validation_counts={},
        )
        c_ref.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }
        c_allele = _make_candidate(
            session_id=sid,
            order=12,
            envelope_id=env_id,
            object_id="validated-reference:Allele:ptprca",
            display_label="Ptprc[a]",
            validation_counts={"validated": 3},
        )
        c_allele.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
        }
        extracted_objects.extend(
            [
                CuratableObjectEnvelope(
                    pending_ref_id="paper-reference-1",
                    object_type="Reference",
                    object_role="validated_reference",
                    payload={},
                ),
                CuratableObjectEnvelope(
                    object_id="validated-reference:Allele:ptprca",
                    object_type="Allele",
                    object_role="validated_reference",
                    payload={"allele_symbol": "Ptprc[a]", "primary_external_id": "MGI:4819849"},
                ),
            ]
        )

        envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=extracted_objects,
        )
        session = _make_session([*primary_candidates, c_ref, c_allele], adapter_key="allele")
        session.flow_run_id = "batch-run-40197396"
        session.current_candidate_id = c_allele.id

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "agr.alliance.allele", envelope.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)

        assert changed is True
        assert session.workspace_layout is None
        assert session.total_candidates == 11
        assert session.pending_candidates == 11
        assert session.hidden_candidates == 2
        assert session.current_candidate_id == primary_candidates[0].id
        for primary in primary_candidates:
            assert workspace_layout.is_visible_candidate(primary)
        for supporting, label in ((c_ref, "Reference"), (c_allele, "Allele")):
            assert workspace_layout.is_supporting_layout_hidden(supporting)
            assert workspace_layout.is_supporting_layout_managed(supporting)
            assert supporting.candidate_metadata["layout_hidden_by"] == {
                "field_label": "Supporting reference",
                "value": label,
            }

        # Visible-only session validation snapshot reports 3 validated fields (not 6)
        session_snaps = [s for s in session.validation_snapshots if s.candidate_id is None]
        assert session_snaps
        assert session_snaps[-1].summary["counts"]["validated"] == 3
        assert session_snaps[-1].summary["counts"]["not_found"] == 30

        # Idempotent on second call
        assert (
            workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)
            is False
        )

    def test_flow_default_supporting_layout_keeps_blocking_and_unverified_rows_visible_and_syncs_on_revalidation(
        self, monkeypatch
    ):
        from src.lib.validation_history.store import HistoryConflict
        import src.lib.validation_history.projection as projection_mod
        from src.schemas.domain_envelope import (
            CuratableObjectEnvelope,
            DomainEnvelope,
            ObjectRef,
            ValidationFinding,
            ValidationFindingSeverity,
            ValidationFindingStatus,
        )

        sid = uuid4()
        env_id = "env-allele-flow-blocker"
        c_primary = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-1",
            display_label="Ptprc[a]",
        )
        c_primary.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_ref_blocking = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id=env_id,
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        c_ref_blocking.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }
        c_allele_clean = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id=env_id,
            object_id="validated-reference:Allele:clean",
            display_label="Ptprc[a]",
        )
        c_allele_clean.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
        }

        blocking_env = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=[
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-1",
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={},
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="paper-reference-1",
                    object_type="Reference",
                    object_role="validated_reference",
                    payload={},
                ),
                CuratableObjectEnvelope(
                    object_id="validated-reference:Allele:clean",
                    object_type="Allele",
                    object_role="validated_reference",
                    payload={},
                ),
            ],
            validation_findings=[
                ValidationFinding(
                    finding_id="f-ref-err",
                    code="reference_unresolved",
                    severity=ValidationFindingSeverity.ERROR,
                    status=ValidationFindingStatus.OPEN,
                    message="Reference identity could not be resolved.",
                    object_ref=ObjectRef(pending_ref_id="paper-reference-1", object_type="Reference"),
                )
            ],
        )

        session = _make_session([c_primary, c_ref_blocking, c_allele_clean], adapter_key="allele")
        session.flow_run_id = "flow-run-blocker-1"

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "agr.alliance.allele", blocking_env.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)
        assert changed is True
        # Clean Allele is hidden; blocking Reference stays visible AND layout_supporting_managed!
        assert workspace_layout.is_supporting_layout_hidden(c_allele_clean)
        assert workspace_layout.is_supporting_layout_managed(c_allele_clean)
        assert workspace_layout.is_visible_candidate(c_ref_blocking)
        assert workspace_layout.is_supporting_layout_managed(c_ref_blocking)
        assert session.total_candidates == 2
        assert session.hidden_candidates == 1

        # Revalidation with the same blocking envelope agrees with bootstrap (no flip-flop!)
        env_row = SimpleNamespace(
            envelope_id=env_id,
            document_id=session.document_id,
            envelope_json=blocking_env.model_dump(mode="json"),
        )
        c_ref_blocking.domain_envelope = env_row
        c_allele_clean.domain_envelope = env_row
        assert (
            workspace_layout.sync_supporting_row_layout_visibility(
                Mock(), session, write_session_snapshot=False
            )
            is False
        )
        assert workspace_layout.is_visible_candidate(c_ref_blocking)
        assert workspace_layout.is_supporting_layout_hidden(c_allele_clean)

        # Once the blocker clears, revalidation hides c_ref_blocking automatically
        clean_env = blocking_env.model_copy(update={"validation_findings": []})
        clean_env_row = SimpleNamespace(
            envelope_id=env_id,
            document_id=session.document_id,
            envelope_json=clean_env.model_dump(mode="json"),
        )
        c_ref_blocking.domain_envelope = clean_env_row
        c_allele_clean.domain_envelope = clean_env_row
        assert (
            workspace_layout.sync_supporting_row_layout_visibility(
                Mock(), session, write_session_snapshot=False
            )
            is True
        )
        assert workspace_layout.is_supporting_layout_hidden(c_ref_blocking)
        assert session.total_candidates == 1
        assert session.hidden_candidates == 2

        # Unverified selected_projection on a flow session never hides supporting rows
        sid_unverified = uuid4()
        c_unv = _make_candidate(
            session_id=sid_unverified,
            order=0,
            envelope_id="env-unv",
            object_id="validated-reference:Allele:unv",
            display_label="Ptprc[a]",
        )
        c_unv.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
        }
        unv_env = DomainEnvelope(
            envelope_id="env-unv",
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=[
                CuratableObjectEnvelope(
                    object_id="validated-reference:Allele:unv",
                    object_type="Allele",
                    object_role="validated_reference",
                    payload={},
                )
            ],
            metadata={
                "selected_projection": {"revision": 1},
                "validation_history": {"session_id": "hist-1"},
            },
        )
        unv_session = _make_session([c_unv], adapter_key="allele")
        unv_session.flow_run_id = "flow-run-unverified"
        unv_session.created_by_id = "curator-1"

        def _raise_conflict(*_args, **_kwargs):
            raise HistoryConflict("stale projection")

        monkeypatch.setattr(projection_mod, "read_published_projection_in_transaction", _raise_conflict)
        db_unv = Mock()
        db_unv.scalars.return_value = SimpleNamespace(first=lambda: unv_session)
        db_unv.execute.return_value.all.return_value = [
            ("env-unv", "agr.alliance.allele", unv_env.model_dump(mode="json"))
        ]

        workspace_layout.apply_default_supporting_row_layout_to_session(
            db_unv, session_id=sid_unverified
        )
        assert workspace_layout.is_visible_candidate(c_unv)
        assert workspace_layout.is_supporting_layout_managed(c_unv)
        assert unv_session.hidden_candidates == 0

    def test_plain_flow_reuse_ignores_supporting_reference_hidden_rows_and_clear_preserves_them(self):
        doc_id = str(uuid4())
        ext_allele = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=doc_id,
            adapter_key="allele",
            agent_key="allele_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_allele"}},
            created_at=_now(),
        )
        sid = uuid4()
        c_primary = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-a",
            object_id="assoc-1",
        )
        c_primary.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_supp = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-a",
            object_id="validated-reference:Allele:1",
        )
        c_supp.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Allele"},
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Allele",
        }
        plain_session = _make_session([c_primary, c_supp], adapter_key="allele")
        plain_session.id = sid
        plain_session.status = bootstrap_service.CurationSessionStatus.PAUSED
        plain_session.reviewed_candidates = 1
        plain_session.workspace_layout = None
        plain_session.hidden_candidates = 1

        # Plain flow handoff reuses a session whose only hidden rows are supporting references
        db = Mock()
        db.execute.return_value.all.return_value = [
            (sid, "allele", ext_allele.extraction_result_id)
        ]
        db.scalars.return_value = SimpleNamespace(first=lambda: plain_session)
        plain_group = bootstrap_service._HandoffPrepGroup(
            adapter_key="allele", records=(ext_allele,), apply_layout=False
        )
        reused = bootstrap_service._find_reusable_flow_handoff_sessions(
            db,
            extraction_results=[ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            flow_run_id="run-plain-reuse",
            adapter_keys=["allele"],
            prep_groups=[plain_group],
            curation_layout=None,
        )
        assert reused == [str(sid)]

        # clear_flow_curation_layout_from_session on plain supporting-only session is a no-op
        db_clear = Mock()
        db_clear.scalars.return_value = SimpleNamespace(first=lambda: plain_session)
        workspace_layout.clear_flow_curation_layout_from_session(db_clear, session_id=sid)
        assert workspace_layout.is_supporting_layout_hidden(c_supp)
        assert plain_session.hidden_candidates == 1
        db_clear.flush.assert_not_called()

        # Adding a hide-rule hidden primary row + custom workspace_layout IS custom layout state:
        # plain handoff must NOT short-circuit, and clear strips ONLY custom layout while
        # preserving default supporting separation!
        c_primary_hidden = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id="env-a",
            object_id="assoc-2",
        )
        c_primary_hidden.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_HIDE_RULE,
            "layout_hidden_by": {"field_label": "Mention", "value": "skip"},
        }
        plain_session.candidates = [c_primary, c_supp, c_primary_hidden]
        plain_session.workspace_layout = {"columns": ["mention"]}
        plain_session.hidden_candidates = 2

        db_custom = Mock()
        db_custom.execute.return_value.all.return_value = [
            (sid, "allele", ext_allele.extraction_result_id)
        ]
        db_custom.scalars.return_value = SimpleNamespace(first=lambda: plain_session)
        assert (
            bootstrap_service._find_reusable_flow_handoff_sessions(
                db_custom,
                extraction_results=[ext_allele],
                document_id=doc_id,
                runner_user_id="curator-1",
                flow_run_id="run-plain-reuse",
                adapter_keys=["allele"],
                prep_groups=[plain_group],
                curation_layout=None,
            )
            is None
        )

        db_clear_custom = Mock()
        db_clear_custom.scalars.return_value = SimpleNamespace(first=lambda: plain_session)
        workspace_layout.clear_flow_curation_layout_from_session(db_clear_custom, session_id=sid)
        assert plain_session.workspace_layout is None
        assert workspace_layout.is_visible_candidate(c_primary_hidden)
        assert "layout_hidden" not in c_primary_hidden.candidate_metadata
        assert workspace_layout.is_supporting_layout_hidden(c_supp)
        assert workspace_layout.is_supporting_layout_managed(c_supp)
        assert plain_session.total_candidates == 2
        assert plain_session.hidden_candidates == 1

    @pytest.mark.asyncio
    async def test_plain_flow_reusable_session_applies_default_supporting_layout_only_when_untouched(
        self, monkeypatch
    ):
        doc_id = str(uuid4())
        ext_allele = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=doc_id,
            adapter_key="allele",
            agent_key="allele_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_allele"}},
            created_at=_now(),
        )
        sid_new = uuid4()
        untouched_row = SimpleNamespace(
            id=sid_new,
            adapter_key="allele",
            status=bootstrap_service.CurationSessionStatus.NEW,
            reviewed_candidates=0,
            submissions=[],
            action_log_entries=[],
        )
        applied_ids: list[str] = []
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: [str(sid_new)],
        )
        monkeypatch.setattr(
            workspace_layout,
            "apply_default_supporting_row_layout_to_session",
            lambda _db, *, session_id: applied_ids.append(str(session_id)) or True,
        )

        db = Mock()
        db.in_transaction.return_value = True
        db.scalars.return_value = _FakeResult([untouched_row])

        result = await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-plain-reusable",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout=None,
            db=db,
            adapter_keys=["allele"],
            trace_id=None,
        )
        assert result.review_session_ids == [str(sid_new)]
        assert applied_ids == [str(sid_new)]

        # Already-started reusable session is NOT mutated
        applied_ids.clear()
        started_row = SimpleNamespace(
            id=sid_new,
            adapter_key="allele",
            status=bootstrap_service.CurationSessionStatus.PAUSED,
            reviewed_candidates=1,
            submissions=[],
            action_log_entries=[],
        )
        db.scalars.return_value = _FakeResult([started_row])
        result2 = await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-plain-reusable",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout=None,
            db=db,
            adapter_keys=["allele"],
            trace_id=None,
        )
        assert result2.review_session_ids == [str(sid_new)]
        assert applied_ids == []

    @pytest.mark.asyncio
    async def test_configured_flow_leaves_unconfigured_builtin_adapter_untouched_fresh_and_reusable(
        self, monkeypatch
    ):
        doc_id = str(uuid4())
        ext_pheno = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=doc_id,
            adapter_key="phenotype",
            agent_key="phenotype_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_pheno"}},
            created_at=_now(),
        )
        ext_allele = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=doc_id,
            adapter_key="allele",
            agent_key="allele_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_allele"}},
            created_at=_now(),
        )
        layout_payload = {
            "sources": [
                {
                    "source_node_id": "step_pheno",
                    "visible_fields": ["object.pack.PhenotypeAnnotation.negated"],
                    "hide_rules": [],
                }
            ]
        }

        # 1) Fresh handoff: both groups skip default supporting layout; only phenotype gets custom layout;
        #    unconfigured allele clears with clear_supporting=True and never runs default supporting layout.
        bootstrap_flags: list[tuple[str, object]] = []
        custom_applied: list[str] = []
        cleared_calls: list[tuple[str, bool]] = []
        default_applied: list[str] = []

        async def _fake_prep(*_args, **_kwargs):
            return SimpleNamespace(envelope_refs=[])

        async def _fake_bootstrap(_doc_id, request, **kwargs):
            bootstrap_flags.append(
                (request.adapter_key, kwargs.get("apply_default_supporting_layout"))
            )
            return SimpleNamespace(
                created=True,
                session=SimpleNamespace(session_id=f"sess-{request.adapter_key}"),
            )

        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _fake_prep)
        monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", _fake_bootstrap)
        monkeypatch.setattr(
            workspace_layout,
            "apply_flow_curation_layout_to_session",
            lambda _db, *, session_id, curation_layout, extraction_results: custom_applied.append(
                str(session_id)
            ),
        )
        monkeypatch.setattr(
            workspace_layout,
            "clear_flow_curation_layout_from_session",
            lambda _db, *, session_id, clear_supporting=False: (
                cleared_calls.append((str(session_id), clear_supporting)) or False
            ),
        )
        monkeypatch.setattr(
            workspace_layout,
            "apply_default_supporting_row_layout_to_session",
            lambda _db, *, session_id, **_kw: default_applied.append(str(session_id)) or True,
        )

        db_fresh = Mock()
        db_fresh.in_transaction.return_value = True
        await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_pheno, ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-cfg-mixed-adapters",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout=layout_payload,
            db=db_fresh,
            adapter_keys=["phenotype", "allele"],
            trace_id=None,
        )
        assert bootstrap_flags == [("phenotype", False), ("allele", False)]
        assert custom_applied == ["sess-phenotype"]
        assert cleared_calls == [("sess-allele", True)]
        assert default_applied == []

        # 2) Reusable untouched sessions: only phenotype gets custom layout; unconfigured allele stays untouched.
        custom_applied.clear()
        default_applied.clear()
        sid_pheno = uuid4()
        sid_allele = uuid4()
        row_pheno = SimpleNamespace(
            id=sid_pheno,
            adapter_key="phenotype",
            status=bootstrap_service.CurationSessionStatus.NEW,
            reviewed_candidates=0,
            submissions=[],
            action_log_entries=[],
        )
        row_allele = SimpleNamespace(
            id=sid_allele,
            adapter_key="allele",
            status=bootstrap_service.CurationSessionStatus.NEW,
            reviewed_candidates=0,
            submissions=[],
            action_log_entries=[],
        )
        db_reuse = Mock()
        db_reuse.in_transaction.return_value = True
        db_reuse.scalars.return_value = _FakeResult([row_pheno, row_allele])
        db_reuse.execute.return_value = _FakeResult(
            [
                (sid_pheno, ext_pheno.extraction_result_id),
                (sid_allele, ext_allele.extraction_result_id),
            ]
        )
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: [str(sid_pheno), str(sid_allele)],
        )
        await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_pheno, ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-cfg-mixed-adapters",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout=layout_payload,
            db=db_reuse,
            adapter_keys=["phenotype", "allele"],
            trace_id=None,
        )
        assert custom_applied == [str(sid_pheno)]
        assert default_applied == []

    @pytest.mark.parametrize(
        "scenario",
        [
            "saved_columns",
            "rules_only_with_hidden_primary",
        ],
    )
    def test_default_supporting_layout_skips_sessions_with_custom_flow_layout_state(self, scenario):
        sid = uuid4()
        c_primary = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-cfg",
            object_id="primary-1",
        )
        c_primary.candidate_metadata = {
            "object_type": "PhenotypeAnnotation",
            "object_role": "curatable_unit",
        }
        if scenario == "rules_only_with_hidden_primary":
            c_primary.candidate_metadata.update(
                {
                    "layout_hidden": True,
                    "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_HIDE_RULE,
                    "layout_hidden_by": {"field_label": "Negated", "value": "Yes"},
                }
            )
        c_cfg_supp = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-cfg",
            object_id="supp-cfg",
        )
        c_cfg_supp.candidate_metadata = {
            "object_type": "PhenotypeSubject",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Phenotype Subject",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Phenotype Subject"},
        }
        c_uncfg_sibling = _make_candidate(
            session_id=sid,
            order=2,
            envelope_id="env-uncfg",
            object_id="supp-uncfg",
        )
        c_uncfg_sibling.candidate_metadata = {
            "object_type": "PhenotypeSubject",
            "object_role": "validated_reference",
        }

        session = _make_session([c_primary, c_cfg_supp, c_uncfg_sibling], adapter_key="phenotype")
        session.flow_run_id = "flow-custom-replay"
        session.workspace_layout = {"columns": ["negated"]} if scenario == "saved_columns" else None
        session.hidden_candidates = workspace_layout.count_hidden_candidates(session.candidates)

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(
            db,
            session_id=sid,
        )
        assert changed is False
        assert workspace_layout.is_visible_candidate(c_uncfg_sibling)
        assert not workspace_layout.is_supporting_layout_managed(c_uncfg_sibling)
        assert workspace_layout.is_supporting_layout_hidden(c_cfg_supp)
        db.execute.assert_not_called()

    @pytest.mark.asyncio
    async def test_empty_sources_layout_behaves_as_plain_flow_and_bootstrap_refresh_matches_reuse(
        self, monkeypatch
    ):
        doc_id = str(uuid4())
        ext_allele = CurationExtractionResultRecord(
            extraction_result_id=str(uuid4()),
            document_id=doc_id,
            adapter_key="allele",
            agent_key="allele_extractor",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"items": []},
            metadata={"execution_context": {"step_id": "step_allele"}},
            created_at=_now(),
        )

        # 1) Empty-sources layout {"sources": []} is treated as a plain flow on fresh & bootstrap-refresh
        bootstrap_flags: list[object] = []
        cleared_calls: list[bool] = []
        default_applied: list[str] = []

        async def _fake_prep(*_args, **_kwargs):
            return SimpleNamespace(envelope_refs=[])

        async def _fake_bootstrap_refresh(_doc_id, request, **kwargs):
            bootstrap_flags.append(kwargs.get("apply_default_supporting_layout"))
            # Simulate bootstrap-refresh of an existing untouched session (created=False)
            return SimpleNamespace(
                created=False,
                session=SimpleNamespace(session_id="sess-allele-refresh"),
            )

        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: None,
        )
        monkeypatch.setattr(bootstrap_service, "run_curation_prep", _fake_prep)
        monkeypatch.setattr(
            bootstrap_service, "bootstrap_document_session", _fake_bootstrap_refresh
        )
        monkeypatch.setattr(
            workspace_layout,
            "clear_flow_curation_layout_from_session",
            lambda _db, *, session_id, clear_supporting=False: (
                cleared_calls.append(clear_supporting) or False
            ),
        )
        monkeypatch.setattr(
            workspace_layout,
            "apply_default_supporting_row_layout_to_session",
            lambda _db, *, session_id: default_applied.append(str(session_id)) or True,
        )

        db_refresh = Mock()
        db_refresh.in_transaction.return_value = True
        await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-empty-sources",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout={"sources": []},
            db=db_refresh,
            adapter_keys=["allele"],
            trace_id=None,
        )
        # No apply_default_supporting_layout=False override; clear_supporting=False;
        # and because created=False, default supporting separation runs on bootstrap-refresh too!
        assert bootstrap_flags == [None]
        assert cleared_calls == [False]
        assert default_applied == ["sess-allele-refresh"]

        # 2) Reusable untouched session with {"sources": []} ALSO applies default supporting separation
        default_applied.clear()
        sid_reuse = uuid4()
        row_reuse = SimpleNamespace(
            id=sid_reuse,
            adapter_key="allele",
            status=bootstrap_service.CurationSessionStatus.NEW,
            reviewed_candidates=0,
            submissions=[],
            action_log_entries=[],
        )
        db_reuse = Mock()
        db_reuse.in_transaction.return_value = True
        db_reuse.scalars.return_value = _FakeResult([row_reuse])
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: [str(sid_reuse)],
        )
        await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_allele],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-empty-sources",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout={"sources": []},
            db=db_reuse,
            adapter_keys=["allele"],
            trace_id=None,
        )
        assert default_applied == [str(sid_reuse)]

        # 3) Empty-sources layout {"sources": []} does NOT split mixed generic custom-profile + PDF into 2 sessions
        ext_custom_id = uuid4()
        ext_pdf_id = uuid4()
        custom_receipt = _profile_receipt("ca_widget", _widget_profile_contract())
        ext_custom = CurationExtractionResultRecord(
            extraction_result_id=str(ext_custom_id),
            document_id=doc_id,
            adapter_key="generic",
            agent_key="ca_widget",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            metadata={"execution_context": {"step_id": "step_custom"}},
            created_at=_now(),
        )
        ext_pdf = CurationExtractionResultRecord(
            extraction_result_id=str(ext_pdf_id),
            document_id=doc_id,
            adapter_key="generic",
            agent_key="pdf_extraction",
            source_kind=CurationExtractionSourceKind.FLOW,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            metadata={"execution_context": {"step_id": "step_pdf"}},
            created_at=_now(),
        )
        db_generic = Mock()
        db_generic.in_transaction.return_value = True
        db_generic.get.side_effect = lambda _model, uid: (
            SimpleNamespace(execution_receipt=custom_receipt)
            if str(uid) == str(ext_custom_id)
            else SimpleNamespace(execution_receipt=None)
        )
        monkeypatch.setattr(
            bootstrap_service,
            "_find_reusable_flow_handoff_sessions",
            lambda *args, **kwargs: None,
        )
        generic_bootstraps: list[str] = []

        async def _fake_generic_bootstrap(_doc_id, request, **kwargs):
            sid_gen = f"sess-gen-{len(generic_bootstraps) + 1}"
            generic_bootstraps.append(sid_gen)
            return SimpleNamespace(created=True, session=SimpleNamespace(session_id=sid_gen))

        monkeypatch.setattr(
            bootstrap_service, "bootstrap_document_session", _fake_generic_bootstrap
        )
        res_empty_generic = await bootstrap_service._run_flow_curation_handoff_impl(
            extraction_results=[ext_custom, ext_pdf],
            document_id=doc_id,
            runner_user_id="curator-1",
            active_groups=(),
            flow_run_id="run-empty-generic",
            origin_session_id=None,
            conversation_summary=None,
            curation_layout={"sources": []},
            db=db_generic,
            adapter_keys=["generic"],
            trace_id=None,
        )
        assert res_empty_generic.review_session_ids == ["sess-gen-1"]

    def test_clear_flow_curation_layout_with_clear_supporting_restores_unconfigured_adapter(self):
        sid = uuid4()
        c_primary = _make_candidate(session_id=sid, order=0, envelope_id="env-a", object_id="assoc-1")
        c_supp = _make_candidate(session_id=sid, order=1, envelope_id="env-a", object_id="supp-1")
        c_supp.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Allele"},
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Allele",
        }
        session = _make_session([c_primary, c_supp], adapter_key="allele")
        session.workspace_layout = None
        session.hidden_candidates = 1

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)

        cleared = workspace_layout.clear_flow_curation_layout_from_session(
            db,
            session_id=sid,
            clear_supporting=True,
        )
        assert cleared is True
        assert workspace_layout.is_visible_candidate(c_supp)
        assert not workspace_layout.is_supporting_layout_managed(c_supp)
        assert session.total_candidates == 2
        assert session.hidden_candidates == 0

    def test_upsert_prepared_session_preserves_supporting_layout_metadata_on_refresh(self, monkeypatch):
        import src.lib.curation_workspace.prepared_session_service as prep_svc

        sid = uuid4()
        existing_supp = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-allele-1",
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        existing_supp.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
            "layout_hidden": True,
            "layout_hidden_reason": workspace_layout.LAYOUT_HIDDEN_REASON_SUPPORTING,
            "layout_hidden_by": {"field_label": "Supporting reference", "value": "Reference"},
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Reference",
            "layout_supporting_validation_summary": "Reference.reference_id is required.",
        }
        existing_blocking = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-allele-1",
            object_id="validated-reference:Allele:1",
            display_label="crb[11A22]",
        )
        existing_blocking.candidate_metadata = {
            "object_type": "Allele",
            "object_role": "validated_reference",
            "layout_supporting_managed": True,
            "layout_supporting_display_name": "Allele",
        }
        session = _make_session([existing_supp, existing_blocking], adapter_key="allele")
        session.id = sid
        session.session_version = 1

        recreated_supp = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id="env-allele-1",
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        recreated_supp.candidate_metadata = {"object_type": "Reference"}
        recreated_blocking = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id="env-allele-1",
            object_id="validated-reference:Allele:1",
            display_label="crb[11A22]",
        )
        recreated_blocking.candidate_metadata = {"object_type": "Allele"}

        monkeypatch.setattr(prep_svc, "_load_or_initialize_prepared_session", lambda _db, _req: (session, False))
        monkeypatch.setattr(prep_svc, "_apply_prepared_session_metadata", lambda _s, _req: None)
        monkeypatch.setattr(prep_svc, "_clear_prepared_session_children", lambda *_a, **_kw: None)
        monkeypatch.setattr(
            prep_svc,
            "_persist_prepared_candidates",
            lambda *_a, **_kw: [str(recreated_supp.id), str(recreated_blocking.id)],
        )

        db = Mock()
        db.scalars.return_value = SimpleNamespace(all=lambda: [recreated_supp, recreated_blocking])
        req = SimpleNamespace(
            review_session_id=str(sid),
            replace_existing_candidates=True,
            candidates=[
                SimpleNamespace(envelope_id="env-allele-1", object_id="paper-reference-1"),
                SimpleNamespace(envelope_id="env-allele-1", object_id="validated-reference:Allele:1"),
            ],
            prepared_at=_now(),
            session_validation_snapshot=None,
        )

        prep_svc.upsert_prepared_session(db, req, manage_transaction=False)

        assert workspace_layout.is_supporting_layout_hidden(recreated_supp)
        assert workspace_layout.is_supporting_layout_managed(recreated_supp)
        assert recreated_supp.candidate_metadata["layout_supporting_display_name"] == "Reference"
        assert (
            recreated_supp.candidate_metadata["layout_supporting_validation_summary"]
            == "Reference.reference_id is required."
        )
        assert not workspace_layout.is_layout_hidden(recreated_blocking)
        assert workspace_layout.is_supporting_layout_managed(recreated_blocking)
        assert recreated_blocking.candidate_metadata["layout_supporting_display_name"] == "Allele"

    def test_selected_projection_preserves_persisted_structural_findings_on_bootstrap_and_sync(
        self, monkeypatch
    ):
        import src.lib.validation_history.projection as projection_mod
        from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

        sid = uuid4()
        env_id = "env-allele-selected-proj"
        c_assoc = _make_candidate(
            session_id=sid,
            order=0,
            envelope_id=env_id,
            object_id="allele-paper-evidence-association-1",
            display_label="crb[11A22]",
        )
        c_assoc.candidate_metadata = {
            "object_type": "AllelePaperEvidenceAssociation",
            "object_role": "curatable_unit",
        }
        c_ref = _make_candidate(
            session_id=sid,
            order=1,
            envelope_id=env_id,
            object_id="paper-reference-1",
            display_label="paper-reference-1",
        )
        c_ref.candidate_metadata = {
            "object_type": "Reference",
            "object_role": "validated_reference",
        }

        published_clean_envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="agr.alliance.allele",
            domain_pack_version="0.1.2",
            extracted_objects=[
                CuratableObjectEnvelope(
                    pending_ref_id="allele-paper-evidence-association-1",
                    object_type="AllelePaperEvidenceAssociation",
                    object_role="curatable_unit",
                    payload={"association_kind": "allele_paper_evidence", "mention": "crb 11A22"},
                ),
                CuratableObjectEnvelope(
                    pending_ref_id="paper-reference-1",
                    object_type="Reference",
                    object_role="validated_reference",
                    payload={},
                ),
            ],
            metadata={
                "selected_projection": {"artifact_id": "art-1", "revision": 1},
                "validation_history": {"session_id": "hist-1"},
            },
        )
        persisted_with_structural = published_clean_envelope.model_copy(
            update={
                "validation_findings": [
                    ValidationFinding(
                        finding_id="structural-finding-ref-1",
                        code="domain_pack.required_field_missing",
                        severity=ValidationFindingSeverity.ERROR,
                        status=ValidationFindingStatus.OPEN,
                        message="Reference.reference_id is required by the domain pack but missing from the envelope payload.",
                        field_ref=FieldRef(
                            object_ref=ObjectRef(
                                pending_ref_id="paper-reference-1",
                                object_type="Reference",
                            ),
                            field_path="reference_id",
                        ),
                        details={
                            "validation_metadata": {
                                "validator_id": "domain_pack.required_field_policy",
                            }
                        },
                    )
                ]
            }
        )

        monkeypatch.setattr(
            projection_mod,
            "read_published_projection_in_transaction",
            lambda _db, _scope, _ref, *, current=True: (published_clean_envelope, {"ready": True}),
        )

        session = _make_session([c_assoc, c_ref], adapter_key="allele")
        session.flow_run_id = None
        session.created_by_id = "curator-1"

        db = Mock()
        db.scalars.return_value = SimpleNamespace(first=lambda: session)
        db.execute.return_value.all.return_value = [
            (env_id, "agr.alliance.allele", persisted_with_structural.model_dump(mode="json"))
        ]

        changed = workspace_layout.apply_default_supporting_row_layout_to_session(db, session_id=sid)
        assert changed is True
        assert workspace_layout.is_supporting_layout_hidden(c_ref)
        hidden = workspace_layout.hidden_records_payload(session.candidates)
        assert len(hidden) == 1
        assert hidden[0].validation_state == "error"
        assert hidden[0].validation_summary is not None
        assert "Reference.reference_id" in hidden[0].validation_summary

        # Revalidation sync also preserves persisted structural findings when loading published_envelope
        c_ref.domain_envelope = SimpleNamespace(
            envelope_id=env_id,
            document_id=session.document_id,
            envelope_json=persisted_with_structural.model_dump(mode="json"),
        )
        reval_changed = workspace_layout.sync_supporting_row_layout_visibility(
            Mock(), session, write_session_snapshot=False, user_id="curator-1"
        )
        assert reval_changed is False
        assert workspace_layout.is_supporting_layout_hidden(c_ref)
        hidden_after = workspace_layout.hidden_records_payload(session.candidates)
        assert hidden_after[0].validation_state == "error"
        assert hidden_after[0].validation_summary is not None
        assert "Reference.reference_id" in hidden_after[0].validation_summary
