"""PostgreSQL persistence tests for Curation window layout migration, refresh, and session behavior."""

from __future__ import annotations

import os
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import HTTPException
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError

from src.lib.agent_studio.execution_revision_service import (
    append_execution_revision,
    current_execution_receipt,
)
from src.lib.agent_studio.execution_snapshot import capture_execution_snapshot
from src.lib.curation_workspace.models import (
    CurationCandidate,
    CurationDraft,
    CurationExtractionResultRecord,
    CurationReviewSession,
    CurationValidationSnapshot,
    DomainEnvelopeModel,
)
from src.lib.curation_workspace.prepared_session_service import (
    find_reusable_prepared_session,
    upsert_prepared_session,
)
from src.lib.curation_workspace.session_mutation_service import decide_candidate
from src.lib.curation_workspace.session_queries import get_session_workspace
from src.lib.curation_workspace.session_types import (
    PreparedCandidateInput,
    PreparedDraftFieldInput,
    PreparedSessionUpsertRequest,
    PreparedValidationSnapshotInput,
)
from src.lib.curation_workspace.workspace_layout import apply_flow_curation_layout_to_session
from src.models.sql.agent import Agent
from src.models.sql.database import SessionLocal
from src.models.sql.generic_extraction_profile import (
    GenericExtractionProfile,
    GenericExtractionProfileRevision,
)
from src.models.sql.user import User
from src.schemas.agent_execution_revision import AgentOutputContract
from src.schemas.curation_workspace import (
    CurationCandidateAction,
    CurationCandidateDecisionRequest,
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationExtractionSourceKind,
    CurationSessionStatus,
    CurationValidationCounts,
    CurationValidationScope,
    CurationValidationSnapshotState,
    CurationValidationSummary,
    DomainEnvelopeReviewRowsResponse,
)
from src.schemas.domain_envelope import DomainEnvelopeStatus
from src.schemas.generic_extraction_profile import GenericProfileContract
from tests.pdf_document_test_support import new_paper

BACKEND_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "f2008a1b2c3d_add_session_workspace_layout_and_hidden_count.py"
)


def _load_migration_module():
    spec = spec_from_file_location("workspace_layout_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_workspace_layout_migration_upgrade_downgrade_and_populated_downgrade_refusal():
    migration = _load_migration_module()
    engine = create_engine(os.environ["DATABASE_URL"])
    schema_name = f"workspace_layout_mig_{uuid4().hex}"
    try:
        with engine.connect() as conn:
            conn.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            conn.commit()
            try:
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                conn.execute(
                    text(
                        """
                        CREATE TABLE curation_review_sessions (
                            id uuid PRIMARY KEY
                        );
                        CREATE TABLE curation_candidates (
                            id uuid PRIMARY KEY,
                            metadata jsonb NOT NULL DEFAULT '{}'::jsonb
                        )
                        """
                    )
                )
                conn.commit()

                ctx = MigrationContext.configure(conn)
                with Operations.context(ctx):
                    migration.upgrade()
                conn.commit()

                cols = {
                    col["name"]: col
                    for col in inspect(conn).get_columns(
                        "curation_review_sessions", schema=schema_name
                    )
                }
                assert "workspace_layout" in cols
                assert cols["workspace_layout"]["nullable"] is True
                assert "hidden_candidates" in cols
                assert cols["hidden_candidates"]["nullable"] is False

                # Check constraint rejects negative hidden_candidates
                with pytest.raises(IntegrityError):
                    conn.execute(
                        text(
                            "INSERT INTO curation_review_sessions (id, hidden_candidates) VALUES (:id, -1)"
                        ),
                        {"id": uuid4()},
                    )
                conn.rollback()

                # Populated workspace_layout refuses downgrade
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                sess_id = uuid4()
                conn.execute(
                    text(
                        "INSERT INTO curation_review_sessions (id, workspace_layout, hidden_candidates) "
                        "VALUES (:id, '{\"columns\": [\"attributes.source\"]}'::jsonb, 0)"
                    ),
                    {"id": sess_id},
                )
                conn.commit()
                with pytest.raises(RuntimeError, match="Cannot downgrade"):
                    with Operations.context(MigrationContext.configure(conn)):
                        migration.downgrade()
                conn.rollback()

                # Populated hidden_candidates refuses downgrade
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                conn.execute(
                    text(
                        "UPDATE curation_review_sessions SET workspace_layout = NULL, hidden_candidates = 2 "
                        "WHERE id = :id"
                    ),
                    {"id": sess_id},
                )
                conn.commit()
                with pytest.raises(RuntimeError, match="Cannot downgrade"):
                    with Operations.context(MigrationContext.configure(conn)):
                        migration.downgrade()
                conn.rollback()

                # Candidate carrying layout_hidden metadata refuses downgrade even when session counts are zero
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                conn.execute(
                    text("UPDATE curation_review_sessions SET hidden_candidates = 0 WHERE id = :id"),
                    {"id": sess_id},
                )
                cand_id = uuid4()
                conn.execute(
                    text(
                        "INSERT INTO curation_candidates (id, metadata) "
                        "VALUES (:id, '{\"layout_hidden\": true}'::jsonb)"
                    ),
                    {"id": cand_id},
                )
                conn.commit()
                with pytest.raises(RuntimeError, match="layout_hidden"):
                    with Operations.context(MigrationContext.configure(conn)):
                        migration.downgrade()
                conn.rollback()

                # Clearing populated layout rows allows clean downgrade
                conn.execute(text(f'SET search_path TO "{schema_name}"'))
                conn.execute(text("DELETE FROM curation_candidates"))
                conn.execute(text("DELETE FROM curation_review_sessions"))
                conn.commit()

                with Operations.context(MigrationContext.configure(conn)):
                    migration.downgrade()
                conn.commit()

                cols_after = {
                    col["name"]
                    for col in inspect(conn).get_columns(
                        "curation_review_sessions", schema=schema_name
                    )
                }
                assert "workspace_layout" not in cols_after
                assert "hidden_candidates" not in cols_after
            finally:
                conn.rollback()
                conn.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                conn.commit()
    finally:
        engine.dispose()


def test_workspace_layout_apply_query_refresh_and_409_guards_in_postgres():
    db = SessionLocal()
    owner_sub = f"layout-persist-{uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    flow_run_id = f"run-layout-{uuid4().hex[:8]}"

    try:
        user = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Layout Tester")
        db.add(user)
        db.flush()

        # Real persisted GenericExtractionProfile + revision for step_1
        profile_contract = GenericProfileContract.model_validate(
            {
                "name": f"Widget Persist Profile {uuid4().hex[:6]}",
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
        profile_id = uuid4()
        profile_rev_id = uuid4()
        db.add(
            GenericExtractionProfile(
                id=profile_id,
                owner_id=user.id,
                visibility="private",
                name=profile_contract.name,
                description="",
                semantic_class=profile_contract.semantic_class,
                head_revision=1,
            )
        )
        db.add(
            GenericExtractionProfileRevision(
                id=profile_rev_id,
                profile_id=profile_id,
                revision=1,
                fingerprint=profile_contract.fingerprint(),
                contract=profile_contract.model_dump(mode="json"),
                creator_id=user.id,
            )
        )
        db.flush()

        agent = Agent(
            id=uuid4(),
            agent_key=f"ca_widget_{uuid4().hex[:10]}",
            user_id=user.id,
            name=f"Widget Persist Agent {uuid4().hex[:6]}",
            instructions="Fixture instructions",
            model_id="test-model",
            model_temperature=0.0,
            visibility="private",
            tool_ids=["stage_generic_object", "finalize_generic_extraction"],
            group_rules_enabled=False,
        )
        db.add(agent)
        db.flush()
        contract = AgentOutputContract.model_validate(
            {
                "output_state": "structured_extraction",
                "output_mode": "profile_bound_generic",
                "generic_profile_ref": {
                    "profile_id": profile_id,
                    "profile_revision_id": profile_rev_id,
                    "revision": 1,
                    "fingerprint": profile_contract.fingerprint(),
                },
            }
        )
        append_execution_revision(
            db,
            agent,
            capture_execution_snapshot(db, agent, contract),
            user_id=user.id,
            expected_revision_id=None,
        )
        step1_receipt_model = current_execution_receipt(
            db,
            agent.agent_key,
            user.id,
            active_group_ids=[],
        )
        step1_receipt = step1_receipt_model.model_dump(mode="json")

        doc = new_paper(
            id=uuid4(),
            user_id=user.id,
            filename=f"layout_persist_{uuid4().hex[:8]}.pdf",
            file_path="/tmp/layout_persist.pdf",
            file_hash=uuid4().hex,
            file_size=1234,
            page_count=5,
        )
        db.add(doc)
        db.flush()

        # Two custom-profile extraction results from different steps
        ext1 = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key=agent.agent_key,
            agent_revision_id=step1_receipt_model.agent_revision_id,
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=2,
            payload_json={"curatable_objects": []},
            execution_receipt=step1_receipt,
            extraction_metadata={"execution_context": {"step_id": "step_1"}},
            created_at=now,
        )
        ext2 = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key="ca_widget_2",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            extraction_metadata={"execution_context": {"step_id": "step_2"}},
            created_at=now,
        )
        prep_ext = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key="curation_prep",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=3,
            payload_json={"candidates": []},
            extraction_metadata={},
            created_at=now,
        )
        db.add_all([ext1, ext2, prep_ext])
        db.flush()

        session = CurationReviewSession(
            id=uuid4(),
            status=CurationSessionStatus.NEW,
            adapter_key="generic",
            document_id=doc.id,
            flow_run_id=flow_run_id,
            created_by_id=owner_sub,
            total_candidates=3,
            pending_candidates=3,
            reviewed_candidates=0,
            prepared_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(session)
        db.flush()

        env1 = DomainEnvelopeModel(
            envelope_id=f"env-1-{uuid4().hex[:8]}",
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="a" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=session.id,
            flow_run_id=flow_run_id,
            source_extraction_result_id=str(ext1.id),
            envelope_json={"envelope_id": "e1", "domain_pack_id": "generic", "domain_pack_version": "1.0.0", "extracted_objects": []},
            created_at=now,
            updated_at=now,
        )
        env2 = DomainEnvelopeModel(
            envelope_id=f"env-2-{uuid4().hex[:8]}",
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="b" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=session.id,
            flow_run_id=flow_run_id,
            source_extraction_result_id=str(ext2.id),
            envelope_json={"envelope_id": "e2", "domain_pack_id": "generic", "domain_pack_version": "1.0.0", "extracted_objects": []},
            created_at=now,
            updated_at=now,
        )
        db.add_all([env1, env2])
        db.flush()

        def _add_candidate(order: int, label: str, env_id: str, obj_id: str, wtype: str, source_val: str, invalid_cnt: int):
            cand = CurationCandidate(
                id=uuid4(),
                session_id=session.id,
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=order,
                adapter_key="generic",
                display_label=label,
                extraction_result_id=prep_ext.id,
                envelope_id=env_id,
                object_id=obj_id,
                envelope_revision=1,
                candidate_metadata={
                    "review_row_metadata": {
                        "workspace_fields": [
                            {"field_path": "attributes.widget_type", "label": "Widget type", "value": wtype},
                            {"field_path": "attributes.source", "label": "Source", "value": source_val},
                        ]
                    }
                },
                created_at=now,
                updated_at=now,
            )
            db.add(cand)
            db.flush()
            draft = CurationDraft(
                id=uuid4(),
                candidate_id=cand.id,
                adapter_key="generic",
                version=1,
                title=label,
                fields=[
                    {"field_key": "attributes.widget_type", "label": "Widget type", "value": wtype, "order": 0},
                    {"field_key": "attributes.source", "label": "Source", "value": source_val, "order": 1},
                ],
                created_at=now,
                updated_at=now,
                last_saved_at=now,
            )
            snap = CurationValidationSnapshot(
                id=uuid4(),
                scope=CurationValidationScope.CANDIDATE,
                session_id=session.id,
                candidate_id=cand.id,
                adapter_key="generic",
                state=CurationValidationSnapshotState.COMPLETED,
                field_results={},
                summary=CurationValidationSummary(
                    state=CurationValidationSnapshotState.COMPLETED,
                    counts=CurationValidationCounts(validated=1 if invalid_cnt == 0 else 0, invalid_format=invalid_cnt),
                    last_validated_at=now,
                ).model_dump(mode="json"),
                warnings=[],
                requested_at=now,
                completed_at=now,
            )
            db.add_all([draft, snap])
            return cand

        c_hidden = _add_candidate(0, "Hidden Gadget", env1.envelope_id, "obj-0", "Gadget", "Acme", invalid_cnt=1)
        c_visible_1 = _add_candidate(1, "Visible Gear", env1.envelope_id, "obj-1", "Gear", "Depot", invalid_cnt=0)
        c_visible_2 = _add_candidate(2, "Step2 Gadget", env2.envelope_id, "obj-2", "Gadget", "Depot", invalid_cnt=0)
        session.current_candidate_id = c_hidden.id
        db.flush()

        # Pre-layout session snapshot counted hidden invalid_format=1
        db.add(
            CurationValidationSnapshot(
                id=uuid4(),
                scope=CurationValidationScope.SESSION,
                session_id=session.id,
                candidate_id=None,
                adapter_key="generic",
                state=CurationValidationSnapshotState.COMPLETED,
                field_results={},
                summary=CurationValidationSummary(
                    state=CurationValidationSnapshotState.COMPLETED,
                    counts=CurationValidationCounts(validated=2, invalid_format=1),
                    last_validated_at=now,
                ).model_dump(mode="json"),
                warnings=[],
                requested_at=now,
                completed_at=now,
            )
        )
        db.flush()

        layout = {
            "sources": [
                {
                    "source_node_id": "step_1",
                    "visible_fields": ["object.attribute.source"],
                    "hide_rules": [{"field": "object.attribute.widget_type", "values": ["Gadget"]}],
                }
            ]
        }
        apply_flow_curation_layout_to_session(db, session_id=session.id, curation_layout=layout)
        db.commit()

        def _fetch_ws():
            with patch(
                "src.lib.curation_workspace.session_queries.materialize_persisted_envelope_review_rows",
                side_effect=lambda db_arg, env_id, **kw: DomainEnvelopeReviewRowsResponse(
                    envelope_id=env_id,
                    envelope_revision=1,
                    row_count=0,
                    rows=[],
                ),
            ):
                return get_session_workspace(db, session.id, owner_sub=owner_sub).workspace

        ws = _fetch_ws()
        assert [c.candidate_id for c in ws.candidates] == [str(c_visible_1.id), str(c_visible_2.id)]
        assert len(ws.hidden_records) == 1
        assert ws.hidden_records[0].candidate_id == str(c_hidden.id)
        assert ws.hidden_records[0].display_label == "Hidden Gadget"
        assert ws.hidden_records[0].layout_hidden_by.field_label == "Widget type"
        assert ws.hidden_records[0].layout_hidden_by.value == "Gadget"
        assert ws.active_candidate_id == str(c_visible_1.id)
        assert ws.session.workspace_layout is not None
        assert ws.session.workspace_layout.columns == ["attributes.source", "attributes.widget_type"]
        assert ws.session.progress.total_candidates == 2
        assert ws.session.progress.pending_candidates == 2
        assert ws.session.progress.reviewed_candidates == 0
        assert ws.session.progress.hidden_candidates == 1
        assert ws.session.validation is not None
        assert ws.session.validation.counts.validated == 2
        assert ws.session.validation.counts.invalid_format == 0

        # Refresh stays allowed because reviewed_candidates == 0 even though 1 candidate is hidden
        reusable = find_reusable_prepared_session(
            db,
            document_id=str(doc.id),
            adapter_key="generic",
            flow_run_id=flow_run_id,
            prep_extraction_result_id=prep_ext.id,
            owner_id=owner_sub,
        )
        assert reusable is not None
        assert reusable.session_id == str(session.id)

        # Execute a REAL prepared-session refresh (recreating candidates without re-running handoff layout):
        # saved layout_hidden decisions, visible progress, hidden_candidates, starting candidate,
        # and visible-only session validation snapshot must ALL stay intact!
        refresh_at = datetime.now(timezone.utc)

        def _prep_candidate(order: int, label: str, env_id: str, obj_id: str, wtype: str, source_val: str, invalid_cnt: int):
            return PreparedCandidateInput(
                source=CurationCandidateSource.EXTRACTED,
                status=CurationCandidateStatus.PENDING,
                order=order,
                adapter_key="generic",
                display_label=label,
                extraction_result_id=str(prep_ext.id),
                envelope_id=env_id,
                object_id=obj_id,
                envelope_revision=1,
                metadata={
                    "review_row_metadata": {
                        "workspace_fields": [
                            {"field_path": "attributes.widget_type", "label": "Widget type", "value": wtype},
                            {"field_path": "attributes.source", "label": "Source", "value": source_val},
                        ]
                    }
                },
                draft_fields=[
                    PreparedDraftFieldInput(field_key="attributes.widget_type", label="Widget type", value=wtype, order=0),
                    PreparedDraftFieldInput(field_key="attributes.source", label="Source", value=source_val, order=1),
                ],
                draft_title=label,
                validation_snapshot=PreparedValidationSnapshotInput(
                    scope=CurationValidationScope.CANDIDATE,
                    adapter_key="generic",
                    state=CurationValidationSnapshotState.COMPLETED,
                    summary=CurationValidationSummary(
                        state=CurationValidationSnapshotState.COMPLETED,
                        counts=CurationValidationCounts(validated=1 if invalid_cnt == 0 else 0, invalid_format=invalid_cnt),
                        last_validated_at=refresh_at,
                    ),
                    requested_at=refresh_at,
                    completed_at=refresh_at,
                ),
            )

        upsert_prepared_session(
            db,
            PreparedSessionUpsertRequest(
                review_session_id=str(session.id),
                document_id=str(doc.id),
                adapter_key="generic",
                flow_run_id=flow_run_id,
                created_by_id=owner_sub,
                prepared_at=refresh_at,
                replace_existing_candidates=True,
                candidates=[
                    _prep_candidate(0, "Hidden Gadget", env1.envelope_id, "obj-0", "Gadget", "Acme", invalid_cnt=1),
                    _prep_candidate(1, "Visible Gear", env1.envelope_id, "obj-1", "Gear", "Depot", invalid_cnt=0),
                    _prep_candidate(2, "Step2 Gadget", env2.envelope_id, "obj-2", "Gadget", "Depot", invalid_cnt=0),
                ],
                session_validation_snapshot=PreparedValidationSnapshotInput(
                    scope=CurationValidationScope.SESSION,
                    adapter_key="generic",
                    state=CurationValidationSnapshotState.COMPLETED,
                    summary=CurationValidationSummary(
                        state=CurationValidationSnapshotState.COMPLETED,
                        counts=CurationValidationCounts(validated=2, invalid_format=1),
                        last_validated_at=refresh_at,
                    ),
                    requested_at=refresh_at,
                    completed_at=refresh_at,
                ),
            ),
            manage_transaction=True,
        )

        ws_after_refresh = _fetch_ws()
        assert [c.display_label for c in ws_after_refresh.candidates] == ["Visible Gear", "Step2 Gadget"]
        assert len(ws_after_refresh.hidden_records) == 1
        assert ws_after_refresh.hidden_records[0].display_label == "Hidden Gadget"
        assert ws_after_refresh.hidden_records[0].layout_hidden_by.field_label == "Widget type"
        assert ws_after_refresh.hidden_records[0].layout_hidden_by.value == "Gadget"
        assert ws_after_refresh.active_candidate_id == ws_after_refresh.candidates[0].candidate_id
        assert ws_after_refresh.session.progress.total_candidates == 2
        assert ws_after_refresh.session.progress.pending_candidates == 2
        assert ws_after_refresh.session.progress.reviewed_candidates == 0
        assert ws_after_refresh.session.progress.hidden_candidates == 1
        assert ws_after_refresh.session.validation is not None
        assert ws_after_refresh.session.validation.counts.validated == 2
        assert ws_after_refresh.session.validation.counts.invalid_format == 0

        # Refreshing a session without layout/hidden decisions resets stale hidden_candidates to 0
        plain_session = CurationReviewSession(
            id=uuid4(),
            status=CurationSessionStatus.NEW,
            adapter_key="generic",
            document_id=doc.id,
            flow_run_id=f"{flow_run_id}-plain",
            created_by_id=owner_sub,
            total_candidates=0,
            pending_candidates=0,
            reviewed_candidates=0,
            hidden_candidates=3,
            prepared_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(plain_session)
        db.flush()
        env_plain = DomainEnvelopeModel(
            envelope_id=f"env-plain-{uuid4().hex[:8]}",
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="c" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=plain_session.id,
            flow_run_id=plain_session.flow_run_id,
            envelope_json={"envelope_id": "ep", "domain_pack_id": "generic", "domain_pack_version": "1.0.0", "extracted_objects": []},
            created_at=now,
            updated_at=now,
        )
        db.add(env_plain)
        db.commit()
        upsert_prepared_session(
            db,
            PreparedSessionUpsertRequest(
                review_session_id=str(plain_session.id),
                document_id=str(doc.id),
                adapter_key="generic",
                flow_run_id=plain_session.flow_run_id,
                created_by_id=owner_sub,
                prepared_at=refresh_at,
                replace_existing_candidates=True,
                candidates=[
                    _prep_candidate(0, "Plain Visible", env_plain.envelope_id, "obj-plain", "Gear", "Depot", invalid_cnt=0),
                ],
            ),
            manage_transaction=True,
        )
        db.refresh(plain_session)
        assert plain_session.hidden_candidates == 0
        assert plain_session.total_candidates == 1

        # Curator decision on recreated hidden candidate returns 409
        refreshed_hidden_id = ws_after_refresh.hidden_records[0].candidate_id
        refreshed_vis_1_id = ws_after_refresh.candidates[0].candidate_id
        refreshed_vis_2_id = ws_after_refresh.candidates[1].candidate_id
        with pytest.raises(HTTPException) as exc:
            decide_candidate(
                db,
                refreshed_hidden_id,
                CurationCandidateDecisionRequest(
                    session_id=str(session.id),
                    candidate_id=refreshed_hidden_id,
                    action=CurationCandidateAction.ACCEPT,
                ),
                actor_claims={"sub": owner_sub},
            )
        assert exc.value.status_code == 409

        # Curator decision on visible candidate succeeds and advances to next visible candidate
        decision = decide_candidate(
            db,
            refreshed_vis_1_id,
            CurationCandidateDecisionRequest(
                session_id=str(session.id),
                candidate_id=refreshed_vis_1_id,
                action=CurationCandidateAction.ACCEPT,
                advance_queue=True,
            ),
            actor_claims={"sub": owner_sub},
        )
        assert decision.next_candidate_id == refreshed_vis_2_id
        assert decision.session.progress.total_candidates == 2
        assert decision.session.progress.accepted_candidates == 1
        assert decision.session.progress.pending_candidates == 1
        assert decision.session.progress.reviewed_candidates == 1
        assert decision.session.progress.hidden_candidates == 1
    finally:
        db.rollback()
        db.close()
