"""PostgreSQL persistence & migration tests for batch Review & Curate handoff."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from importlib.util import module_from_spec, spec_from_file_location
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
from sqlalchemy import create_engine, event, inspect, select, text
from sqlalchemy.orm import sessionmaker

from src.lib.batch import curation_handoff as handoff_module
from src.lib.batch.curation_handoff import prepare_batch_curation_sessions
from src.lib.curation_workspace import bootstrap_service, curation_prep_service, pipeline
from src.lib.curation_workspace.bootstrap_service import FlowCurationHandoffResult
from src.lib.curation_workspace.curation_prep_constants import CURATION_PREP_AGENT_ID
from src.lib.curation_workspace.models import (
    CurationCandidate,
    CurationExtractionResultRecord,
    CurationReviewSession,
    DomainEnvelopeModel,
)
from src.lib.curation_workspace.removed_file_gate import ResultQuotesRemovedFile
from src.lib.curation_workspace.session_queries import list_flow_runs
from src.lib.document_cleanup import cleanup_document_curation_dependencies
from src.models.sql.batch import Batch, BatchDocument, BatchDocumentStatus, BatchStatus
from src.models.sql.curation_flow import CurationFlow
from src.models.sql.pdf_document import PDFDocument, PDFDocumentFile
from src.models.sql.user import User
from src.schemas.curation_workspace import (
    CurationExtractionSourceKind,
    CurationFlowRunListRequest,
    CurationSessionStatus,
)
from tests.pdf_document_test_support import new_paper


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

                with pytest.raises(RuntimeError, match="forward-only"):
                    module.downgrade()
            finally:
                connection.rollback()
                connection.execute(text(f'DROP SCHEMA IF EXISTS "{schema_name}" CASCADE'))
                connection.commit()
    finally:
        engine.dispose()


@pytest.fixture(scope="module")
def migrated_batch_database():
    alembic_cfg = Config(str(BACKEND_ROOT / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    command.upgrade(alembic_cfg, "head")


@pytest.fixture
def batch_paper(request, monkeypatch, migrated_batch_database):
    engine = create_engine(
        os.environ["DATABASE_URL"], pool_size=request.param, max_overflow=0, pool_timeout=2,
    )
    SessionFactory = sessionmaker(bind=engine, autocommit=False, autoflush=False, expire_on_commit=False)
    owner_sub = f"sub-batch-handoff-{uuid4().hex[:8]}"
    monkeypatch.setattr(curation_prep_service, "SessionLocal", SessionFactory)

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
        status="completed",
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
    db.add(doc)
    db.flush()
    extraction = CurationExtractionResultRecord(
        id=uuid4(),
        document_id=doc.id,
        adapter_key="generic",
        agent_key="pdf_extraction",
        source_kind=CurationExtractionSourceKind.FLOW,
        origin_session_id=f"batch-{batch.id}-doc-{str(doc.id)[:8]}",
        flow_run_id=str(batch.id),
        user_id=owner_sub,
        candidate_count=1,
        payload_json={
            "envelope_id": f"batch-{uuid4()}",
            "domain_pack_id": "generic",
            "extracted_objects": [{
                "object_type": "generic_object", "object_role": "generic_object",
                "pending_ref_id": "object-1", "model_ref": "GenericExtractedObjectPayload",
                "payload": {
                    "class_key": "generic:generic_object", "semantic_class": "record",
                    "label": "Fixture", "attributes": {"name": "Fixture"},
                    "classification_notes": [], "rationale": "Fixture record.",
                },
                "evidence_record_ids": ["ev-1"],
            }],
            "metadata": {"evidence_records": [{
                "evidence_record_id": "ev-1", "verified_quote": "Fixture record.",
                "page": 1, "chunk_id": "chunk-1", "file_id": str(doc.files[0].id),
            }]},
        },
    )
    db.add_all([flow, batch, batch_doc, extraction])
    db.commit()
    db.close()
    try:
        yield SimpleNamespace(
            factory=SessionFactory, batch=batch, paper=batch_doc, doc=doc,
            flow=flow, owner=owner_sub, extraction=extraction,
        )
    finally:
        with SessionFactory.begin() as cleanup_db:
            cleanup_document_curation_dependencies(cleanup_db, doc.id)
            cleanup_db.query(BatchDocument).filter(BatchDocument.id == batch_doc.id).delete()
            cleanup_db.query(Batch).filter(Batch.id == batch.id).delete()
            cleanup_db.query(CurationFlow).filter(CurationFlow.id == flow.id).delete()
            cleanup_db.query(PDFDocument).filter(PDFDocument.id == doc.id).delete()
            cleanup_db.query(User).filter(User.id == user.id).delete()
        engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [2], indirect=True)
async def test_postgres_post_batch_handoff_persists_session_ids_and_enriches_flow_run_label(
    monkeypatch, batch_paper,
):
    batch, batch_doc, doc = batch_paper.batch, batch_paper.paper, batch_paper.doc
    created_session_id = uuid4()

    async def _fake_handoff(*, db, manage_transaction=True, **_kwargs):
        assert manage_transaction is False
        review_session = CurationReviewSession(
            id=created_session_id,
            document_id=doc.id,
            adapter_key="generic",
            status=CurationSessionStatus.NEW,
            flow_run_id=str(batch.id),
            created_by_id=batch_paper.owner,
            prepared_at=datetime(2026, 12, 8, 12, 5, tzinfo=timezone.utc),
        )
        db.add(review_session)
        db.flush()
        return FlowCurationHandoffResult(
            review_session_ids=[str(created_session_id)],
            adapter_keys=["generic"],
        )

    handoff_spy = AsyncMock(side_effect=_fake_handoff)
    monkeypatch.setattr(handoff_module, "run_flow_curation_handoff", handoff_spy)

    # Concurrent calls under PostgreSQL FOR UPDATE converge atomically with handoff called ONCE.
    first, concurrent = await asyncio.gather(_prepare(batch_paper), _prepare(batch_paper))
    assert sorted([first.created_count, concurrent.created_count]) == [0, 1]
    assert sorted([first.reused_count, concurrent.reused_count]) == [0, 1]
    assert first.prepared_session_ids == [str(created_session_id)]
    assert concurrent.prepared_session_ids == [str(created_session_id)]
    assert handoff_spy.await_count == 1

    # Subsequent call reuses persisted batch_documents.review_session_ids directly without calling handoff!
    second = await _prepare(batch_paper)
    assert second.created_count == 0
    assert second.reused_count == 1
    assert second.prepared_session_ids == [str(created_session_id)]
    assert handoff_spy.await_count == 1

    # Inventory flow-run summary displays friendly '<flow name> · <date>' label.
    with batch_paper.factory() as read_db:
        persisted_doc = read_db.get(BatchDocument, batch_doc.id)
        assert persisted_doc is not None
        assert persisted_doc.review_session_ids == [str(created_session_id)]
        persisted_batch = read_db.get(Batch, batch.id)
        assert persisted_batch is not None
        assert persisted_batch.send_to_curation is True

        flow_runs = list_flow_runs(
            read_db,
            CurationFlowRunListRequest(),
            current_user_id=batch_paper.owner,
        )
        matching = [fr for fr in flow_runs.flow_runs if fr.flow_run_id == str(batch.id)]
        assert len(matching) == 1
        assert matching[0].display_label == "Allele Batch Flow · Dec 8, 2026"


def _prepare(case, *, single=True):
    return prepare_batch_curation_sessions(
        batch_id=case.batch.id,
        target_documents=[(case.paper.id, case.doc.id)],
        runner_user_id=case.owner,
        active_groups=("GROUP_A",),
        flow_name=case.flow.name,
        single_document_request=single,
        session_factory=case.factory,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [1], indirect=True)
async def test_real_handoff_with_one_connection(batch_paper, monkeypatch):
    original = pipeline._refresh_domain_envelope_validation_for_ref
    visible = []
    failures = []
    monkeypatch.setattr(handoff_module, "_report_handoff_failure", lambda **kw: failures.append(kw["exc"]))

    def observe_validation(db, ref, **kwargs):
        # A separate PostgreSQL connection sees only committed sources.
        from src.models.sql.database import SessionLocal
        with SessionLocal() as reader:
            source = reader.get(DomainEnvelopeModel, ref.envelope_id)
            visible.append(source.source_extraction_result_id)
        return original(db, ref, **kwargs)

    monkeypatch.setattr(pipeline, "_refresh_domain_envelope_validation_for_ref", observe_validation)
    result = await _prepare(batch_paper)
    assert not failures
    assert result.created_count == 1, result
    assert visible == [str(batch_paper.extraction.id)]
    _assert_publication(batch_paper, result.prepared_session_ids, source_count=1)


def _assert_publication(case, ids, *, source_count):
    with case.factory() as db:
        paper = db.get(BatchDocument, case.paper.id)
        assert (paper.review_session_ids or []) == ids
        sessions = db.scalars(select(CurationReviewSession.id).filter_by(document_id=case.doc.id)).all()
        assert sorted(map(str, sessions)) == sorted(ids)
        prep = db.scalars(select(CurationExtractionResultRecord).filter_by(
            document_id=case.doc.id, agent_key=CURATION_PREP_AGENT_ID,
        )).all()
        assert len(prep) == len(ids)
        sources = db.scalars(select(DomainEnvelopeModel).filter_by(document_id=case.doc.id)).all()
        assert len(sources) == source_count
        if ids:
            assert sorted(str(row.session_id) for row in sources) == sorted(ids)
            candidates = db.scalars(select(CurationCandidate).where(CurationCandidate.session_id.in_(sessions))).all()
            assert {row.envelope_id for row in candidates} == {row.envelope_id for row in sources}
        else:
            assert all(row.session_id is None for row in sources)


@pytest.fixture
def split_sources(batch_paper, monkeypatch):
    case = batch_paper
    source = case.extraction
    with case.factory.begin() as db:
        db.add(CurationExtractionResultRecord(
            id=uuid4(), document_id=case.doc.id, adapter_key=source.adapter_key,
            agent_key="ca_fixture", source_kind=source.source_kind,
            origin_session_id=source.origin_session_id, flow_run_id=source.flow_run_id,
            user_id=case.owner, candidate_count=1,
            payload_json={**source.payload_json, "envelope_id": f"batch-{uuid4()}"},
        ))

    # Batch does not currently supply a layout. Exercise the real mixed-profile
    # partition and split bootstrap path without configuring display columns.
    partition = bootstrap_service._handoff_prep_groups

    def mixed_groups(db, records, *, adapter_keys, curation_layout):
        return partition(db, records, adapter_keys=adapter_keys, curation_layout={})

    monkeypatch.setattr(bootstrap_service, "_handoff_prep_groups", mixed_groups)
    return case


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [2], indirect=True)
async def test_simultaneous_source_inserts_publish_one_split_set(split_sources):
    case = split_sources
    both_inserting = Barrier(2, timeout=10)

    def synchronize(_mapper, _connection, row):
        if row.source_extraction_result_id == str(case.extraction.id):
            both_inserting.wait()

    event.listen(DomainEnvelopeModel, "before_insert", synchronize)
    try:
        first, other = await asyncio.gather(_prepare(case), _prepare(case))
    finally:
        event.remove(DomainEnvelopeModel, "before_insert", synchronize)
    assert sorted([first.created_count, other.created_count]) == [0, 1], (first, other)
    assert first.reused_count + other.reused_count == 1
    ids = first.prepared_session_ids
    assert len(ids) == 2
    assert other.prepared_session_ids == ids
    retry = await _prepare(case)
    assert retry.reused_count == 1
    assert retry.prepared_session_ids == ids
    _assert_publication(case, ids, source_count=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [1], indirect=True)
async def test_second_split_failure_rolls_back_publication(split_sources, monkeypatch):
    case = split_sources
    original = bootstrap_service.bootstrap_document_session
    flushed = []

    async def fail_second(*args, **kwargs):
        result = await original(*args, **kwargs)
        flushed.append(result.session.session_id)
        if len(flushed) == 2:
            raise RuntimeError("publication interrupted")
        return result

    monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", fail_second)
    failed = await _prepare(case)
    assert failed.failed_count == 1
    assert len(flushed) == 2
    _assert_publication(case, [], source_count=2)
    monkeypatch.setattr(bootstrap_service, "bootstrap_document_session", original)
    retry = await _prepare(case)
    assert retry.created_count == 1
    _assert_publication(case, retry.prepared_session_ids, source_count=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [1], indirect=True)
@pytest.mark.parametrize("change", ["paper", "source", "changed_source", "removed_file", "removed_file_single"])
async def test_change_before_publication(batch_paper, monkeypatch, change):
    case = batch_paper
    materialize = handoff_module.materialize_curation_sources

    def change_after_commit(records):
        sources = materialize(records)
        with case.factory.begin() as db:
            if change == "paper":
                db.get(BatchDocument, case.paper.id).status = BatchDocumentStatus.FAILED
            elif change == "source":
                db.get(CurationExtractionResultRecord, case.extraction.id).candidate_count = 0
            elif change == "changed_source":
                db.get(CurationExtractionResultRecord, case.extraction.id).candidate_count = 2
            else:
                db.delete(db.get(PDFDocumentFile, case.doc.files[0].id))
        return sources

    monkeypatch.setattr(handoff_module, "materialize_curation_sources", change_after_commit)
    if change == "removed_file_single":
        with pytest.raises(ResultQuotesRemovedFile):
            await _prepare(case)
    else:
        result = await _prepare(case, single=False)
        if change == "removed_file":
            assert result.failed_count == 1
            assert result.documents[0].error_code == ResultQuotesRemovedFile.code
        elif change == "changed_source":
            assert result.failed_count == 1
            assert result.documents[0].error_code == "handoff_validation_failed"
        else:
            assert result.skipped_count == 1
    _assert_publication(case, [], source_count=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [2], indirect=True)
async def test_source_committed_before_checkpoint_lock_is_reused(batch_paper, monkeypatch):
    case = batch_paper
    write = curation_prep_service.write_domain_envelope_checkpoint
    winners = []

    def competing_create(db, request):
        # The initial get saw no row. A different writer commits before FOR UPDATE.
        with case.factory.begin() as creator:
            winners.append(write(creator, request))
        return write(db, request)

    monkeypatch.setattr(curation_prep_service, "write_domain_envelope_checkpoint", competing_create)
    result = await _prepare(case)
    assert result.created_count == 1
    assert len(winners) == 1
    assert winners[0].revision == 1
    _assert_publication(case, result.prepared_session_ids, source_count=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("batch_paper", [1], indirect=True)
async def test_adopting_existing_flow_session_checks_quoted_files(batch_paper):
    case = batch_paper
    created = await _prepare(case)
    assert created.created_count == 1
    with case.factory.begin() as db:
        # Model an exact flow session that has not been linked to this paper.
        db.get(BatchDocument, case.paper.id).review_session_ids = None
        db.delete(db.get(PDFDocumentFile, case.doc.files[0].id))

    with pytest.raises(ResultQuotesRemovedFile):
        await _prepare(case)
    with case.factory() as db:
        paper = db.get(BatchDocument, case.paper.id)
        assert not paper.review_session_ids
        assert paper.review_details["curation_handoff"]["error_code"] == ResultQuotesRemovedFile.code
