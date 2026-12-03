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


def test_supervisor_retired_hidden_record_survives_refresh_and_restores_hidden_in_postgres():
    """Real Postgres refresh retains supervisor-retired hidden candidate so restore stays hidden."""

    from src.lib.curation_workspace.record_retirement_service import materialize_restored_candidate
    from src.lib.validation_history.projection import refresh_workspace_projection
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

    db = SessionLocal()
    owner_sub = f"layout-retire-refresh-{uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    flow_run_id = f"run-retire-refresh-{uuid4().hex[:8]}"

    try:
        user = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Retire Refresh Tester")
        db.add(user)
        db.flush()

        doc = new_paper(
            id=uuid4(),
            user_id=user.id,
            filename=f"retire_refresh_{uuid4().hex[:8]}.pdf",
            file_path="/tmp/retire_refresh.pdf",
            file_hash=uuid4().hex,
            file_size=1234,
            page_count=3,
        )
        db.add(doc)
        db.flush()

        session = CurationReviewSession(
            id=uuid4(),
            status=CurationSessionStatus.NEW,
            adapter_key="generic",
            document_id=doc.id,
            flow_run_id=flow_run_id,
            created_by_id=owner_sub,
            workspace_layout={"columns": ["attributes.source"]},
            total_candidates=1,
            pending_candidates=1,
            reviewed_candidates=0,
            hidden_candidates=0,
            prepared_at=now,
            created_at=now,
            updated_at=now,
        )
        db.add(session)
        db.flush()

        env_id = f"env-ret-ref-{uuid4().hex[:8]}"
        target_id = str(uuid4())
        restored_obj = CuratableObjectEnvelope(
            object_id="obj-retired-hidden",
            object_type="widget",
            payload={"attributes": {"widget_type": "Gadget", "source": "Acme"}},
            metadata={"validation_history": {"target_id": target_id}},
        )
        visible_obj = CuratableObjectEnvelope(
            object_id="obj-visible",
            object_type="widget",
            payload={"attributes": {"widget_type": "Gear", "source": "Depot"}},
            metadata={"validation_history": {"target_id": str(uuid4())}},
        )
        env = DomainEnvelopeModel(
            envelope_id=env_id,
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="d" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=session.id,
            flow_run_id=flow_run_id,
            envelope_json={
                "envelope_id": env_id,
                "domain_pack_id": "generic",
                "domain_pack_version": "1.0.0",
                "extracted_objects": [visible_obj.model_dump(mode="json")],
                "metadata": {"validation_history": {"artifact_id": str(uuid4())}},
            },
            created_at=now,
            updated_at=now,
        )
        db.add(env)
        db.flush()

        c_retired_hidden = CurationCandidate(
            id=uuid4(),
            session_id=session.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="generic",
            display_label="Hidden Retired Gadget",
            envelope_id=env_id,
            object_id="obj-retired-hidden",
            envelope_revision=1,
            candidate_metadata={
                "record_retired": True,
                "layout_hidden": True,
                "layout_hidden_by": {
                    "field": "widget_type",
                    "field_label": "Widget type",
                    "operator": "equals",
                    "value": "Gadget",
                },
            },
            created_at=now,
            updated_at=now,
        )
        c_visible = CurationCandidate(
            id=uuid4(),
            session_id=session.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=1,
            adapter_key="generic",
            display_label="Visible Gear",
            envelope_id=env_id,
            object_id="obj-visible",
            envelope_revision=1,
            candidate_metadata={},
            created_at=now,
            updated_at=now,
        )
        db.add_all([c_retired_hidden, c_visible])
        db.flush()
        for cand, label in ((c_retired_hidden, "Hidden Retired Gadget"), (c_visible, "Visible Gear")):
            db.add(
                CurationDraft(
                    id=uuid4(),
                    candidate_id=cand.id,
                    adapter_key="generic",
                    version=1,
                    title=label,
                    fields=[
                        {"field_key": "attributes.widget_type", "label": "Widget type", "value": "Gadget" if "Hidden" in label else "Gear", "order": 0},
                        {"field_key": "attributes.source", "label": "Source", "value": "Acme" if "Hidden" in label else "Depot", "order": 1},
                    ],
                    created_at=now,
                    updated_at=now,
                )
            )
        db.commit()

        # Real prepared-session refresh omits the retired object from request.candidates
        refresh_at = datetime.now(timezone.utc)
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
                    PreparedCandidateInput(
                        source=CurationCandidateSource.EXTRACTED,
                        status=CurationCandidateStatus.PENDING,
                        order=0,
                        adapter_key="generic",
                        display_label="Visible Gear",
                        envelope_id=env_id,
                        object_id="obj-visible",
                        envelope_revision=1,
                        metadata={},
                        draft_fields=[
                            PreparedDraftFieldInput(field_key="attributes.widget_type", label="Widget type", value="Gear", order=0),
                            PreparedDraftFieldInput(field_key="attributes.source", label="Source", value="Depot", order=1),
                        ],
                        draft_title="Visible Gear",
                    )
                ],
            ),
            manage_transaction=True,
        )

        # Retired hidden row is retained (still retired -> hidden_candidates == 0, total_candidates == 1)
        retained = db.get(CurationCandidate, c_retired_hidden.id)
        assert retained is not None
        assert retained.candidate_metadata.get("record_retired") is True
        assert retained.candidate_metadata.get("layout_hidden") is True
        assert retained.candidate_metadata.get("layout_hidden_by", {}).get("value") == "Gadget"
        db.refresh(session)
        assert session.total_candidates == 1
        assert session.hidden_candidates == 0

        # Now restore the retired hidden record: materialize_restored_candidate sees the
        # retained row (no duplicate visible row), and refresh_workspace_projection clears
        # record_retired while preserving layout_hidden=True & incrementing hidden_candidates!
        restored_envelope = DomainEnvelope(
            envelope_id=env_id,
            domain_pack_id="generic",
            domain_pack_version="1.0.0",
            extracted_objects=[restored_obj, visible_obj],
            metadata={"validation_history": {"artifact_id": str(uuid4())}},
        )
        env.revision = 2
        env.envelope_json = restored_envelope.model_dump(mode="json")
        db.add(env)
        db.flush()
        materialize_restored_candidate(db, restored_envelope, 2, target_id, groups=())
        with patch("src.lib.validation_history.record_lifecycle.retired_records", return_value=[]):
            refresh_workspace_projection(db, restored_envelope, 2)
        db.commit()

        ws_restored = None
        with (
            patch("src.lib.curation_workspace.session_queries.require_visible_envelope"),
            patch(
                "src.lib.curation_workspace.session_queries.materialize_persisted_envelope_review_rows",
                return_value=DomainEnvelopeReviewRowsResponse(
                    envelope_id=env_id, envelope_revision=2, rows=[], row_count=0
                ),
            ),
            patch("src.lib.curation_workspace.record_retirement_service.listing", return_value=[]),
            patch("src.lib.curation_workspace.record_retirement_service.retirable_listing", return_value=[]),
        ):
            ws_restored = get_session_workspace(db, session.id, owner_sub=owner_sub).workspace

        assert [c.display_label for c in ws_restored.candidates] == ["Visible Gear"]
        assert len(ws_restored.hidden_records) == 1
        assert ws_restored.hidden_records[0].candidate_id == str(c_retired_hidden.id)
        assert ws_restored.hidden_records[0].layout_hidden_by.value == "Gadget"
        assert ws_restored.session.progress.total_candidates == 1
        assert ws_restored.session.progress.hidden_candidates == 1
    finally:
        db.rollback()
        db.close()


def test_split_adapter_same_tx_prep_selection_reuse_and_plain_configured_transitions_in_postgres():
    """Real Postgres verification of Fixes 1, 2, and 3:
    - Exact prep_extraction_result_id selection when two generic prep rows share the same tx now()
    - Source-matched reusable prepared session selection prevents custom/pdf session swapping
    - Plain -> configured handoff applies layout; configured -> plain does not short-circuit and clears layout
    """

    from datetime import timedelta
    from src.lib.curation_workspace.bootstrap_service import (
        _HandoffPrepGroup,
        _find_reusable_flow_handoff_sessions,
        _select_bootstrap_extraction_result,
    )
    from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
    from src.lib.curation_workspace.workspace_layout import clear_flow_curation_layout_from_session
    from src.schemas.curation_workspace import (
        CurationDocumentBootstrapRequest,
        CurationExtractionResultRecord as CurationExtractionResultRecordSchema,
    )

    db = SessionLocal()
    owner_sub = f"layout-split-pg-{uuid4().hex[:10]}"
    now = datetime.now(timezone.utc)
    flow_run_id = f"run-split-pg-{uuid4().hex[:8]}"

    try:
        user = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Split PG Tester")
        db.add(user)
        db.flush()

        doc = new_paper(
            id=uuid4(),
            user_id=user.id,
            filename=f"split_pg_{uuid4().hex[:8]}.pdf",
            file_path="/tmp/split_pg.pdf",
            file_hash=uuid4().hex,
            file_size=1234,
            page_count=4,
        )
        db.add(doc)
        db.flush()

        # Two upstream generic extractions: custom-profile and built-in pdf
        ext_custom = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key="ca_widget_split",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            extraction_metadata={"execution_context": {"step_id": "step_custom"}},
            created_at=now,
        )
        ext_pdf = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key="pdf",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=1,
            payload_json={"curatable_objects": []},
            extraction_metadata={"execution_context": {"step_id": "step_pdf"}},
            created_at=now,
        )
        db.add_all([ext_custom, ext_pdf])
        db.flush()

        # Insert TWO generic prep rows in the SAME transaction with IDENTICAL created_at!
        prep_custom = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key=CURATION_PREP_AGENT_ID,
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=1,
            payload_json={"envelope_refs": [], "review_row_count": 1, "candidates": []},
            extraction_metadata={"source_extraction_result_ids": [str(ext_custom.id)]},
            created_at=now,
        )
        prep_pdf = CurationExtractionResultRecord(
            id=uuid4(),
            document_id=doc.id,
            adapter_key="generic",
            agent_key=CURATION_PREP_AGENT_ID,
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            user_id=owner_sub,
            candidate_count=1,
            payload_json={"envelope_refs": [], "review_row_count": 1, "candidates": []},
            extraction_metadata={"source_extraction_result_ids": [str(ext_pdf.id)]},
            created_at=now,
        )
        db.add_all([prep_custom, prep_pdf])
        db.flush()

        req = CurationDocumentBootstrapRequest(adapter_key="generic", flow_run_id=flow_run_id)
        # Fix 1: exact prep_extraction_result_id always selects its own row despite identical created_at
        picked_custom = _select_bootstrap_extraction_result(
            db,
            document_id=str(doc.id),
            request=req,
            current_user_id=owner_sub,
            prep_extraction_result_id=prep_custom.id,
        )
        picked_pdf = _select_bootstrap_extraction_result(
            db,
            document_id=str(doc.id),
            request=req,
            current_user_id=owner_sub,
            prep_extraction_result_id=prep_pdf.id,
        )
        assert picked_custom.id == prep_custom.id
        assert picked_pdf.id == prep_pdf.id

        # Create two untouched sessions: s_custom (OLDER prepared_at, has layout) and s_pdf (NEWER prepared_at, plain)
        s_custom = CurationReviewSession(
            id=uuid4(),
            status=CurationSessionStatus.NEW,
            adapter_key="generic",
            document_id=doc.id,
            flow_run_id=flow_run_id,
            created_by_id=owner_sub,
            workspace_layout={"columns": ["attributes.source"]},
            total_candidates=1,
            pending_candidates=1,
            reviewed_candidates=0,
            hidden_candidates=1,
            prepared_at=now,
            created_at=now,
            updated_at=now,
        )
        s_pdf = CurationReviewSession(
            id=uuid4(),
            status=CurationSessionStatus.NEW,
            adapter_key="generic",
            document_id=doc.id,
            flow_run_id=flow_run_id,
            created_by_id=owner_sub,
            workspace_layout=None,
            total_candidates=1,
            pending_candidates=1,
            reviewed_candidates=0,
            hidden_candidates=0,
            prepared_at=now + timedelta(seconds=5),
            created_at=now + timedelta(seconds=5),
            updated_at=now + timedelta(seconds=5),
        )
        db.add_all([s_custom, s_pdf])
        db.flush()

        env_custom = DomainEnvelopeModel(
            envelope_id=f"env-cust-{uuid4().hex[:8]}",
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="e" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=s_custom.id,
            flow_run_id=flow_run_id,
            source_extraction_result_id=str(ext_custom.id),
            envelope_json={"envelope_id": "ec", "domain_pack_id": "generic", "domain_pack_version": "1.0.0", "extracted_objects": []},
            created_at=now,
            updated_at=now,
        )
        env_pdf = DomainEnvelopeModel(
            envelope_id=f"env-pdf-{uuid4().hex[:8]}",
            revision=1,
            project_key="test",
            domain_pack_key="generic",
            domain_pack_version="1.0.0",
            adapter_key="generic",
            source_payload_hash="f" * 64,
            status=DomainEnvelopeStatus.EXTRACTED,
            document_id=doc.id,
            session_id=s_pdf.id,
            flow_run_id=flow_run_id,
            source_extraction_result_id=str(ext_pdf.id),
            envelope_json={"envelope_id": "ep", "domain_pack_id": "generic", "domain_pack_version": "1.0.0", "extracted_objects": []},
            created_at=now,
            updated_at=now,
        )
        db.add_all([env_custom, env_pdf])
        db.flush()

        cand_custom_vis = CurationCandidate(
            id=uuid4(),
            session_id=s_custom.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="generic",
            display_label="Custom Visible",
            extraction_result_id=prep_custom.id,
            envelope_id=env_custom.envelope_id,
            object_id="obj-c1",
            envelope_revision=1,
            candidate_metadata={},
            created_at=now,
            updated_at=now,
        )
        cand_custom_hid = CurationCandidate(
            id=uuid4(),
            session_id=s_custom.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=1,
            adapter_key="generic",
            display_label="Custom Hidden",
            extraction_result_id=prep_custom.id,
            envelope_id=env_custom.envelope_id,
            object_id="obj-c2",
            envelope_revision=1,
            candidate_metadata={"layout_hidden": True, "layout_hidden_by": {"field": "widget_type", "operator": "equals", "value": "Gadget"}},
            created_at=now,
            updated_at=now,
        )
        cand_pdf = CurationCandidate(
            id=uuid4(),
            session_id=s_pdf.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="generic",
            display_label="PDF Record",
            extraction_result_id=prep_pdf.id,
            envelope_id=env_pdf.envelope_id,
            object_id="obj-p1",
            envelope_revision=1,
            candidate_metadata={},
            created_at=now,
            updated_at=now,
        )
        db.add_all([cand_custom_vis, cand_custom_hid, cand_pdf])
        db.commit()

        # Fix 2: find_reusable_prepared_session matches strictly by source IDs (never swaps with newer s_pdf!)
        reused_custom = find_reusable_prepared_session(
            db,
            document_id=str(doc.id),
            adapter_key="generic",
            flow_run_id=flow_run_id,
            prep_extraction_result_id=prep_custom.id,
            owner_id=owner_sub,
            expected_source_extraction_result_ids=[str(ext_custom.id)],
        )
        reused_pdf = find_reusable_prepared_session(
            db,
            document_id=str(doc.id),
            adapter_key="generic",
            flow_run_id=flow_run_id,
            prep_extraction_result_id=prep_pdf.id,
            owner_id=owner_sub,
            expected_source_extraction_result_ids=[str(ext_pdf.id)],
        )
        assert reused_custom is not None and reused_custom.session_id == str(s_custom.id)
        assert reused_pdf is not None and reused_pdf.session_id == str(s_pdf.id)

        # Fix 3: Plain handoff over s_custom (which currently has layout + hidden candidate) MUST NOT short-circuit
        rec_custom = CurationExtractionResultRecordSchema(
            extraction_result_id=str(ext_custom.id),
            document_id=str(doc.id),
            adapter_key="generic",
            agent_key="ca_widget_split",
            source_kind=CurationExtractionSourceKind.FLOW,
            flow_run_id=flow_run_id,
            candidate_count=1,
            payload_json={},
            metadata={},
            created_at=now,
        )
        plain_group = _HandoffPrepGroup(adapter_key="generic", records=(rec_custom,), apply_layout=False)
        assert (
            _find_reusable_flow_handoff_sessions(
                db,
                extraction_results=[rec_custom],
                document_id=str(doc.id),
                runner_user_id=owner_sub,
                flow_run_id=flow_run_id,
                adapter_keys=["generic"],
                prep_groups=[plain_group],
                curation_layout=None,
            )
            is None
        )

        # Clearing layout restores s_custom to a clean full-view plain session (all 2 candidates visible)
        clear_flow_curation_layout_from_session(db, session_id=s_custom.id)
        db.commit()
        db.refresh(s_custom)
        db.refresh(cand_custom_hid)
        assert s_custom.workspace_layout is None
        assert s_custom.hidden_candidates == 0
        assert s_custom.total_candidates == 2
        assert "layout_hidden" not in (cand_custom_hid.candidate_metadata or {})
        assert "layout_hidden_by" not in (cand_custom_hid.candidate_metadata or {})

        # Now plain handoff DOES treat clean s_custom as reusable
        assert _find_reusable_flow_handoff_sessions(
            db,
            extraction_results=[rec_custom],
            document_id=str(doc.id),
            runner_user_id=owner_sub,
            flow_run_id=flow_run_id,
            adapter_keys=["generic"],
            prep_groups=[plain_group],
            curation_layout=None,
        ) == [str(s_custom.id)]
    finally:
        db.rollback()
        db.close()
