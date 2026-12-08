"""PostgreSQL persistence & migration tests for batch Review & Curate handoff."""

from __future__ import annotations

from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker

from src.lib.batch.curation_handoff import prepare_batch_curation_sessions
from src.lib.curation_workspace.bootstrap_service import FlowCurationHandoffResult
from src.lib.curation_workspace.models import (
    CurationExtractionResultRecord,
    CurationReviewSession,
)
from src.lib.curation_workspace.session_queries import list_flow_runs
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.pdf_document import PDFDocument
from src.models.sql.user import User
from tests.pdf_document_test_support import new_paper
from src.schemas.curation_workspace import (
    CurationExtractionSourceKind,
    CurationFlowRunListRequest,
    CurationSessionStatus,
)


BACKEND_ROOT = Path(__file__).resolve().parents[3]
MIGRATION_PATH = (
    BACKEND_ROOT
    / "alembic"
    / "versions"
    / "a9c4e7f2b1d0_add_batch_send_to_curation.py"
)


def _load_migration_module():
    spec = spec_from_file_location("batch_send_to_curation_migration", MIGRATION_PATH)
    assert spec is not None and spec.loader is not None
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_send_to_curation_migration_upgrade_and_downgrade():
    engine = create_engine(os.environ["DATABASE_URL"])
    schema_name = f"batch_send_to_curation_{uuid4().hex}"
    module = _load_migration_module()
    try:
        with engine.connect() as connection:
            connection.execute(text(f'CREATE SCHEMA "{schema_name}"'))
            connection.commit()
            try:
                connection.execute(text(f'SET search_path TO "{schema_name}"'))
                connection.execute(
                    text(
                        """
                        CREATE TABLE batches (
                            id uuid PRIMARY KEY,
                            user_id integer NOT NULL
                        )
                        """
                    )
                )
                existing_id = uuid4()
                connection.execute(
                    text("INSERT INTO batches (id, user_id) VALUES (:id, 1)"),
                    {"id": existing_id},
                )
                connection.commit()

                ctx = MigrationContext.configure(connection)
                with Operations.context(ctx):
                    module.upgrade()
                connection.commit()

                cols = {c["name"]: c for c in inspect(connection).get_columns("batches", schema=schema_name)}
                assert "send_to_curation" in cols
                assert cols["send_to_curation"]["nullable"] is False
                val = connection.execute(
                    text("SELECT send_to_curation FROM batches WHERE id = :id"),
                    {"id": existing_id},
                ).scalar_one()
                assert val is False

                with Operations.context(ctx):
                    module.downgrade()
                connection.commit()

                cols_after = {c["name"] for c in inspect(connection).get_columns("batches", schema=schema_name)}
                assert "send_to_curation" not in cols_after
            finally:
                connection.rollback()
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                connection.commit()
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_postgres_post_batch_handoff_persists_session_ids_and_enriches_flow_run_label(
    monkeypatch,
):
    from src.lib.batch import curation_handoff as handoff_module

    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(os.environ["DATABASE_URL"])
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    owner_sub = f"sub-batch-handoff-{uuid4().hex[:8]}"
    created_session_id = uuid4()

    db = SessionFactory()
    user = User(auth_sub=owner_sub, email=f"{owner_sub}@example.org", display_name="Batch Tester")
    db.add(user)
    db.flush()

    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    doc = new_paper(
        id=uuid4(),
        user_id=user.id,
        filename="batch-paper.pdf",
        title="Batch Paper Alpha",
        file_path="/tmp/batch-paper.pdf",
        file_hash=uuid4().hex + uuid4().hex,
        file_size=1234,
        page_count=5,
        upload_timestamp=now,
        last_accessed=now,
        status="processed",
    )
    flow = CurationFlow(
        id=uuid4(),
        user_id=user.id,
        name="Allele Batch Flow",
        flow_definition={"nodes": [], "edges": []},
        is_active=True,
    )
    batch = Batch(
        id=uuid4(),
        user_id=user.id,
        flow_id=flow.id,
        status=BatchStatus.COMPLETED,
        total_documents=1,
        completed_documents=1,
        failed_documents=0,
        send_to_curation=True,
        created_at=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
    )
    batch_doc = BatchDocument(
        id=uuid4(),
        batch_id=batch.id,
        document_id=doc.id,
        position=0,
        status=BatchDocumentStatus.COMPLETED,
    )
    extraction = CurationExtractionResultRecord(
        id=uuid4(),
        document_id=doc.id,
        adapter_key="gene",
        agent_key="gene_extractor",
        source_kind=CurationExtractionSourceKind.FLOW,
        origin_session_id=f"batch-{batch.id}-doc-{str(doc.id)[:8]}",
        flow_run_id=str(batch.id),
        user_id=owner_sub,
        candidate_count=2,
        payload_json={"extracted_objects": [{"id": "obj-1"}, {"id": "obj-2"}]},
    )
    db.add(doc)
    db.flush()
    db.add_all([flow, batch, batch_doc, extraction])
    db.commit()

    async def _fake_handoff(*, db, manage_transaction=True, **_kwargs):
        assert manage_transaction is False
        review_session = CurationReviewSession(
            id=created_session_id,
            document_id=doc.id,
            adapter_key="gene",
            status=CurationSessionStatus.NEW,
            flow_run_id=str(batch.id),
            created_by_id=owner_sub,
            prepared_at=datetime(2026, 12, 8, 12, 5, tzinfo=timezone.utc),
        )
        db.add(review_session)
        db.flush()
        return FlowCurationHandoffResult(
            review_session_ids=[str(created_session_id)],
            adapter_keys=["gene"],
        )

    handoff_spy = AsyncMock(side_effect=_fake_handoff)
    monkeypatch.setattr(handoff_module, "run_flow_curation_handoff", handoff_spy)

    try:
        # Concurrent calls under PostgreSQL FOR UPDATE converge atomically with handoff called ONCE.
        import asyncio
        first, concurrent = await asyncio.gather(
            prepare_batch_curation_sessions(
                batch_id=batch.id,
                target_documents=[(batch_doc.id, doc.id)],
                runner_user_id=owner_sub,
                active_groups=("WB",),
                flow_name=flow.name,
                single_document_request=True,
                session_factory=SessionFactory,
            ),
            prepare_batch_curation_sessions(
                batch_id=batch.id,
                target_documents=[(batch_doc.id, doc.id)],
                runner_user_id=owner_sub,
                active_groups=("WB",),
                flow_name=flow.name,
                single_document_request=True,
                session_factory=SessionFactory,
            ),
        )
        assert sorted([first.created_count, concurrent.created_count]) == [0, 1]
        assert sorted([first.reused_count, concurrent.reused_count]) == [0, 1]
        assert first.prepared_session_ids == [str(created_session_id)]
        assert concurrent.prepared_session_ids == [str(created_session_id)]
        assert handoff_spy.await_count == 1

        # Subsequent call reuses persisted batch_documents.review_session_ids directly without calling handoff!
        second = await prepare_batch_curation_sessions(
            batch_id=batch.id,
            target_documents=[(batch_doc.id, doc.id)],
            runner_user_id=owner_sub,
            active_groups=("WB",),
            flow_name=flow.name,
            single_document_request=True,
            session_factory=SessionFactory,
        )
        assert second.created_count == 0
        assert second.reused_count == 1
        assert second.prepared_session_ids == [str(created_session_id)]
        assert handoff_spy.await_count == 1

        # Inventory flow-run summary displays friendly '<flow name> · <date>' label.
        with SessionFactory() as read_db:
            persisted_doc = read_db.get(BatchDocument, batch_doc.id)
            assert persisted_doc is not None
            assert persisted_doc.review_session_ids == [str(created_session_id)]
            persisted_batch = read_db.get(Batch, batch.id)
            assert persisted_batch is not None
            assert persisted_batch.send_to_curation is True

            flow_runs = list_flow_runs(
                read_db,
                CurationFlowRunListRequest(),
                current_user_id=owner_sub,
            )
            matching = [fr for fr in flow_runs.flow_runs if fr.flow_run_id == str(batch.id)]
            assert len(matching) == 1
            assert matching[0].display_label == "Allele Batch Flow · Dec 8, 2026"
    finally:
        with SessionFactory() as cleanup_db:
            cleanup_db.query(CurationReviewSession).filter(CurationReviewSession.id == created_session_id).delete()
            cleanup_db.query(CurationExtractionResultRecord).filter(CurationExtractionResultRecord.id == extraction.id).delete()
            cleanup_db.query(BatchDocument).filter(BatchDocument.id == batch_doc.id).delete()
            cleanup_db.query(Batch).filter(Batch.id == batch.id).delete()
            cleanup_db.query(CurationFlow).filter(CurationFlow.id == flow.id).delete()
            cleanup_db.query(PDFDocument).filter(PDFDocument.id == doc.id).delete()
            cleanup_db.query(User).filter(User.id == user.id).delete()
            cleanup_db.commit()
        db.close()
        engine.dispose()
