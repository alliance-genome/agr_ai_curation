"""Frozen preparation through real SQL, artifacts and normal chunking.

Hierarchy/figure model calls and Weaviate network operations are synthetic.
Normal chunk serialization, persistence verification, and runtime reads are real.
No original source, model provider, or identity service is contacted.
"""

import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

from alembic import command  # pyright: ignore[reportAttributeAccessIssue]
from alembic.config import Config  # pyright: ignore[reportMissingImports]
import pytest
from sqlalchemy import delete, select

from src.lib.benchmarks import document_preparation as preparation
from src.lib.benchmarks import preparation_service
from src.lib.benchmarks import runtime as benchmark_runtime
from src.lib.benchmarks.models import BenchmarkExecutionTarget
from src.lib.document_context import DocumentContext
from src.lib.cost_ledger.facts import TokenUsage
from src.lib.openai_agents.provider_usage import (
    ProviderUsageRecord, begin_provider_invocation, complete_provider_invocation,
)
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.benchmarks.persistence import BenchmarkRepository
from src.lib.benchmarks.snapshots import FileSystemBenchmarkSnapshotStore
from src.lib.benchmarks.worker import BenchmarkWorker
from src.models.sql.benchmark import BenchmarkCell, BenchmarkCellStatus, BenchmarkEvent, BenchmarkInputSnapshot, BenchmarkInvocation, BenchmarkJob
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import PDFDocument
from src.models.sql.user import User
from tests.integration.persistence.test_benchmark_repository import _digest
from tests.integration.persistence.test_benchmark_worker import _plan_with_input_digest


@pytest.fixture(scope="module", autouse=True)
def migrated_database():
    command.upgrade(Config(str(Path(__file__).resolve().parents[3] / "alembic.ini")), "head")


@pytest.mark.asyncio
@pytest.mark.parametrize("content_type,content", [
    ("application/json", b'[{"text":"Frozen scientific evidence.","metadata":{"page_number":2}}]'),
    ("text/markdown", b"# Results\n\nFrozen scientific evidence."),
    ("text/plain", b"Frozen scientific evidence."),
    ("application/xml", b"<article><body><sec><title>Results</title><p>Frozen scientific evidence.</p></sec></body></article>"),
])
async def test_frozen_copy_uses_normal_owned_ingestion_and_preserves_source(
    monkeypatch, tmp_path, content_type, content,
):
    subject = f"preparation-test-{uuid4()}"
    document_id = uuid4()
    with SessionLocal() as session:
        user = User(auth_sub=subject, is_active=True)
        session.add(user)
        session.commit()
        user_id = user.id
    curator = BenchmarkCuratorContext(
        subject=subject, auth_provider="oidc", db_user_id=user_id, active_groups=("group-alpha",),
    )
    monkeypatch.setattr(preparation, "get_pdf_storage_path", lambda: str(tmp_path))
    create = AsyncMock(return_value={"success": True})
    async def require_committed_start(user_subject, vector_document):
        nonlocal document_id
        document_id = UUID(vector_document.id)
        # An independent transaction must see the start before any vector or
        # model work. A flush in the coordinator transaction is insufficient.
        with SessionLocal() as observer:
            started = observer.scalar(select(BenchmarkEvent).where(
                BenchmarkEvent.job_id == job_id,
                BenchmarkEvent.event_type == "document_preparation.started",
            ))
            assert started is not None
            assert started.payload["document_id"] == vector_document.id
        return {"success": True}
    create.side_effect = require_committed_start
    monkeypatch.setattr(preparation, "create_document", create)

    async def hierarchy(elements):
        return elements, {}

    async def figures(chunks, **kwargs):
        return chunks

    monkeypatch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy", hierarchy)
    monkeypatch.setattr("src.lib.pipeline.figure_locator_resolution.resolve_figure_locators", figures)
    from src.lib.pipeline import store as storage
    from src.lib.weaviate_client import chunks as chunk_reader
    vector_objects = {}
    collection = MagicMock()
    batch = collection.batch.rate_limit.return_value.__enter__.return_value
    batch.number_errors = 0
    batch.failed_objects = []

    def insert(*, properties, uuid):
        vector_objects[str(uuid)] = SimpleNamespace(uuid=uuid, properties=properties)

    def matches(properties, condition):
        if hasattr(condition, "filters"):
            return all(matches(properties, item) for item in condition.filters)
        return properties.get(condition.target) == condition.value

    def fetch(*, filters, **kwargs):
        return SimpleNamespace(objects=[obj for obj in vector_objects.values() if matches(obj.properties, filters)])

    def satisfies(properties, condition):
        if hasattr(condition, "filters"):
            return all(satisfies(properties, item) for item in condition.filters)
        value = properties.get(condition.target)
        return {
            "Equal": value == condition.value,
            "GreaterThanEqual": value >= condition.value,
            "LessThanEqual": value <= condition.value,
        }[condition.operator.value]

    def count(*, filters, total_count):
        assert total_count is True
        return SimpleNamespace(total_count=sum(
            1 for obj in vector_objects.values() if satisfies(obj.properties, filters)
        ))

    batch.add_object.side_effect = insert
    collection.query.fetch_objects.side_effect = fetch
    collection.aggregate.over_all.side_effect = count
    collection.query.fetch_object_by_id.side_effect = lambda identifier: vector_objects.get(identifier)
    raw_client = SimpleNamespace()  # A raw SDK client has no connection.session().

    class SyntheticConnection:
        @contextmanager
        def session(self, *, caller_reports_failure=False):
            yield raw_client

    connection = SyntheticConnection()
    paper_collection = MagicMock()

    def owned_collections(client, user_subject):
        assert client is raw_client
        assert user_subject == subject
        return collection, paper_collection

    monkeypatch.setattr("src.lib.weaviate_helpers.get_user_collections", owned_collections)
    monkeypatch.setattr(chunk_reader, "get_connection", lambda: connection)
    monkeypatch.setattr(storage, "update_document_status_detailed", AsyncMock())
    store = AsyncMock(wraps=storage.store_to_weaviate)
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", store)
    digest = f"sha256:{hashlib.sha256(content).hexdigest()}"
    kwargs: dict[str, Any] = dict(
        document_id=document_id, content=content, content_type=content_type,
        snapshot_digest=digest, curator=curator, weaviate_client=object(),
        stage_checkpoint=AsyncMock(),
    )
    snapshot_store = FileSystemBenchmarkSnapshotStore(tmp_path / "frozen")
    monkeypatch.setattr(preparation_service, "configured_benchmark_snapshot_store", lambda: snapshot_store)
    authorization = AsyncMock(return_value=curator)
    monkeypatch.setattr(preparation_service, "authorize_benchmark_curator", authorization)
    monkeypatch.setattr("src.lib.benchmarks.worker.authorize_benchmark_curator", authorization)
    monkeypatch.setattr(preparation_service, "get_connection", lambda: connection)
    owner = f"service:preparation-{uuid4()}"
    lease_owner = uuid4()
    from src.lib.config import models_loader
    monkeypatch.setattr(models_loader, "_model_registry", {
        "model-a": models_loader.ModelDefinition(
            model_id="model-a", name="Model A", provider="provider-a",
            supports_reasoning=True, reasoning_options=["low", "high"],
        ),
        "model-b": models_loader.ModelDefinition(
            model_id="model-b", name="Model B", provider="provider-a",
            supports_reasoning=False, reasoning_options=[],
        ),
    })
    monkeypatch.setattr(models_loader, "_initialized", True)
    suite, plan = _plan_with_input_digest(content)
    target = BenchmarkExecutionTarget(kind="agent", id="extractor")
    query = "Extract records from the frozen paper."
    routes = {"agent:extractor": plan.cells[0].routes["supervisor"]}
    case_updates = {"target": target, "user_query": query}
    suite = suite.model_copy(update={
        "cases": (suite.cases[0].model_copy(update=case_updates),),
        "configurations": (suite.configurations[0].model_copy(update={"routes": routes}),),
    })
    plan = plan.model_copy(update={
        "cases": (plan.cases[0].model_copy(update=case_updates),),
        "cells": (plan.cells[0].model_copy(update={**case_updates, "routes": routes}),),
    })
    with SessionLocal() as session:
        source = plan.cases[0].input
        snapshot = BenchmarkInputSnapshot(
            id=uuid4(), digest=digest, source_version=source.version,
            content_type=content_type, content_bytes=len(content), resolver_id=source.resolver,
            source_reference=source.reference, sanitized_provenance={
                "resolver": source.resolver, "reference": source.reference,
                "version": source.version, "digest": digest,
            }, owner_subject=owner, service_principal=owner,
            blob_reference=snapshot_store.put(digest=digest, content=content),
        )
        session.add(snapshot)
        session.flush()
        snapshot_id = snapshot.id
        job = BenchmarkRepository(session).create_job(
            owner_subject=owner, curator_context=curator, suite=suite, plan=plan,
            config_digest=_digest("e"), code_digest=_digest("f"), inputs_digest=digest,
            snapshot_ids_by_case={plan.cases[0].case_id: snapshot_id},
        )
        job_id = job.id
        claimed = BenchmarkRepository(session).claim_next_job(
            lease_owner=lease_owner, lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert claimed is not None and claimed.id == job_id
        cell = BenchmarkRepository(session).claim_next_cell(
            job_id=job_id, lease_owner=lease_owner,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert cell is not None
        cell_id = cell.id
        session.commit()
    try:
        def build_agent(agent_id, **runtime_input):
            assert agent_id == "extractor"
            assert runtime_input["active_groups"] == ["group-alpha"]
            assert runtime_input["authenticated_groups"] == ["group-alpha"]
            assert runtime_input["db_user_id"] == user_id
            return SimpleNamespace(model=SimpleNamespace())

        # Metadata-only network reads are empty; use the actual DocumentContext.
        monkeypatch.setattr("src.lib.weaviate_client.chunks.get_document_sections_hierarchical", AsyncMock(return_value=None))
        monkeypatch.setattr(benchmark_runtime, "get_agent_by_id", build_agent)

        async def stream_target(**runtime_input):
            from src.lib.context import get_current_user_id, get_current_session_id, get_current_trace_id
            assert get_current_user_id() == curator.subject
            assert get_current_session_id() == runtime_input["session_id"]
            assert get_current_trace_id()
            assert runtime_input["user_id"] == curator.subject
            assert runtime_input["active_groups"] == list(curator.active_groups)
            assert runtime_input["document_id"] == create.call_args.args[1].id
            assert runtime_input["context_messages"] == [{"role": "user", "content": query}]
            assert isinstance(runtime_input["doc_context"], DocumentContext)
            # Read through the normal runtime bridge using the properties emitted
            # by real storage, rather than constructing a separate reader fixture.
            from agr_ai_curation_runtime.weaviate_chunks import get_chunk_by_id  # pyright: ignore[reportMissingImports]
            from agr_ai_curation_alliance.tools.documents import create_read_chunk_tool  # pyright: ignore[reportMissingImports]
            from src.lib.packages.package_runner_entrypoint import _build_tool_context
            chunk_id = next(iter(vector_objects))
            chunk = await get_chunk_by_id(
                chunk_id, runtime_input["user_id"], document_id=runtime_input["document_id"],
            )
            assert chunk is not None and "Frozen scientific evidence." in chunk["text"]
            assert await get_chunk_by_id(
                chunk_id, runtime_input["user_id"], document_id=str(uuid4()),
            ) is None
            tool = create_read_chunk_tool(runtime_input)
            payload = {"chunk_index": chunk["chunk_index"]}
            read = await tool.on_invoke_tool(
                _build_tool_context(tool.name, payload), json.dumps(payload),
            )
            assert read.chunk is not None
            assert "Frozen scientific evidence." in read.chunk.content
            assert read.chunk.evidence_spans
            pending = begin_provider_invocation(
                route_slot="agent:extractor", requested_provider="provider-a",
                requested_model="model-a", reasoning_effort="high", started_at=1.0,
            )
            complete_provider_invocation(pending, ProviderUsageRecord(
                requested_provider="provider-a", requested_model="model-a",
                actual_provider="provider-a", actual_model="model-a",
                routing_attempt=0, latency_ms=10, input_tokens=2, output_tokens=3,
                total_tokens=5, billed_cost=None,
                accounting_usage=TokenUsage(input_tokens=2, output_tokens=3, total_tokens=5),
            ))
            yield {"type": "STRUCTURED_RESULT", "data": {"result": {"records": [{"text": read.chunk.content}]}}}
            yield {"type": "RUN_FINISHED", "data": {"response": "Not the extraction envelope"}}

        monkeypatch.setattr(benchmark_runtime, "run_agent_streamed", stream_target)
        worker = BenchmarkWorker(
            worker_id=lease_owner, agent_executor=benchmark_runtime.execute_resolved_agent_cell,
        )
        from src.lib.context import agent_request_scope, get_current_user_id, get_current_session_id, get_current_trace_id
        with agent_request_scope(user_id="outer-owner", session_id="outer-session", trace_id="outer-trace"):
            await worker._execute_cell(cell_id)
            assert get_current_user_id() == "outer-owner"
            assert get_current_session_id() == "outer-session"
            assert get_current_trace_id() == "outer-trace"
        with SessionLocal() as session:
            executed = session.get(BenchmarkCell, cell_id)
            assert executed is not None and executed.status == BenchmarkCellStatus.SUCCEEDED
            assert "Frozen scientific evidence." in executed.generated_envelope["records"][0]["text"]
            invocation = session.scalar(select(BenchmarkInvocation).where(BenchmarkInvocation.cell_id == cell_id))
            assert invocation is not None and invocation.route_slot == "agent:extractor"
            from src.lib.cost_ledger.benchmark_reads import read_benchmark_accounting
            accounting = read_benchmark_accounting(
                session, job_id=job_id, cell_id=cell_id, invocation_id=invocation.id,
                owner_subject=session.get(BenchmarkJob, job_id).owner_subject,
            )
            assert accounting.usage.total_tokens == 5
            assert accounting.recorded_charge is None
        receipt, execution_context = await preparation_service.prepare_job_document(
            job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
        )
        assert execution_context == curator
        document_id = receipt.document_id
        kwargs["document_id"] = document_id
        with SessionLocal() as session:
            stages = list(session.scalars(select(BenchmarkEvent).where(
                BenchmarkEvent.job_id == job_id,
                BenchmarkEvent.event_type == "document_preparation.stage",
            ).order_by(BenchmarkEvent.sequence)))
        assert [event.payload["stage"] for event in stages] == [
            "artifacts", "vector_document", "hierarchy", "chunking", "figure_locators",
            "vector_storage", "ready",
        ]
        assert receipt.document_id == document_id
        assert receipt.chunk_count > 0
        paper_collection.data.update.assert_called_with(
            uuid=str(document_id),
            properties={
                "chunkCount": receipt.chunk_count,
                "vectorCount": receipt.chunk_count,
                "processingStatus": "completed",
                "embeddingStatus": "completed",
            },
        )
        from src.lib.pipeline.text_preparation import TEXT_PREPARATION_VERSION

        assert receipt.text_preparation_version == TEXT_PREPARATION_VERSION
        assert (tmp_path / receipt.source_path).read_bytes() == content
        parsed = json.loads((tmp_path / receipt.processed_json_path).read_text())
        assert any("Frozen scientific evidence." in element["text"] for element in parsed)
        args = store.call_args.args
        assert args[1] == str(document_id)
        assert args[3] == subject
        assert len(args[0]) == receipt.chunk_count
        assert create.call_args.args[0] == subject
        assert create.call_args.args[1].metadata.checksum == digest.removeprefix("sha256:")
        if content_type == "application/json":
            assert create.call_args.args[1].metadata.page_count == 2
        with SessionLocal() as session:
            document = session.get(PDFDocument, document_id)
            assert document is not None
            assert document.user_id == user_id
            assert document.status == "completed"
            assert document.document_kind == "benchmark_frozen"
            assert document.next_chunk_index == receipt.chunk_count
            main_file = document.main_file
            assert [file_row.role for file_row in document.files] == ["main"]
            assert main_file.status == "ready"
            assert main_file.display_mode == "text" and main_file.page_count is None
            assert main_file.file_size == len(content)
            assert main_file.file_path == receipt.source_path
            assert (main_file.chunk_index_start, main_file.chunk_index_end) == (0, receipt.chunk_count - 1)
            assert main_file.chunk_count == receipt.chunk_count
            assert main_file.text_bytes == sum(
                len(element["text"].encode("utf-8")) for element in parsed
                if element.get("metadata", {}).get("doc_item_label") != "page_footer"
            )
        with pytest.raises(ValueError, match="already exists"):
            await preparation.prepare_frozen_document(**kwargs)
        reused, _ = await preparation_service.prepare_job_document(
            job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
        )
        assert reused == receipt
        assert authorization.await_count == 4
        # Replay a journal entry in the pre-0.12 shape. Reuse must verify
        # the stored range without re-running ingestion to obtain a version.
        with SessionLocal() as session:
            event = session.scalars(select(BenchmarkEvent).where(
                BenchmarkEvent.job_id == job_id,
                BenchmarkEvent.event_type == "document_preparation.completed",
            )).one()
            historic = dict(event.payload["receipt"])
            del historic["text_preparation_version"]
            event.payload = {**event.payload, "receipt": historic}
            session.commit()
        reused, _ = await preparation_service.prepare_job_document(
            job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
        )
        assert reused == receipt.model_copy(update={"text_preparation_version": None})
        # Reuse must verify both artifacts, not merely find a completed event.
        for relative in (receipt.source_path, receipt.processed_json_path):
            artifact = tmp_path / relative
            original_bytes = artifact.read_bytes()
            artifact.write_bytes(b"synthetic tampering")
            try:
                with pytest.raises(ValueError, match="integrity verification"):
                    await preparation_service.prepare_job_document(
                        job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
                    )
            finally:
                artifact.write_bytes(original_bytes)
        # Even identical bytes behind a replacement symlink are not the
        # isolated regular artifact recorded by preparation.
        artifact = tmp_path / receipt.processed_json_path
        original_bytes = artifact.read_bytes()
        replacement = tmp_path / "synthetic-replacement.json"
        replacement.write_bytes(original_bytes)
        artifact.unlink()
        artifact.symlink_to(replacement)
        try:
            with pytest.raises(ValueError, match="isolated regular file"):
                await preparation_service.prepare_job_document(
                    job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
                )
        finally:
            artifact.unlink()
            artifact.write_bytes(original_bytes)
        artifact.unlink()
        try:
            with pytest.raises(FileNotFoundError):
                await preparation_service.prepare_job_document(
                    job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
                )
        finally:
            artifact.write_bytes(original_bytes)
        case = plan.cells[0].model_copy(update={"reading_scope": "main_only"})
        with SessionLocal() as session:
            stored_cell = session.get_one(BenchmarkCell, cell_id)
            session.expunge(stored_cell)
        for status, start in [("failed", 0), ("ready", 1)]:
            with SessionLocal() as session:
                main = session.get_one(PDFDocument, document_id).main_file
                main.status = status
                main.chunk_index_start = start
                main.chunk_index_end = start + receipt.chunk_count - 1
                session.commit()
            target = AsyncMock()
            with pytest.raises(ValueError, match="recorded chunk range"):
                await worker._execute_authorized_target(target, case, "run", stored_cell)
            target.assert_not_awaited()
        authorization.side_effect = PermissionError("synthetic revocation")
        with pytest.raises(PermissionError, match="revocation"):
            await preparation_service.prepare_job_document(
                job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
            )
        create.assert_awaited_once()
        store.assert_awaited_once()
    finally:
        with SessionLocal() as session:
            repository = BenchmarkRepository(session)
            now = datetime.now(timezone.utc)
            repository.request_cancellation(job_id=job_id, owner_subject=owner, requested_at=now)
            repository.cancel_queued_cells(job_id=job_id, lease_owner=lease_owner, cancelled_at=now)
            repository.complete_job(job_id=job_id, lease_owner=lease_owner, completed_at=now)
            # Exact test-owned resources; all synthetic writes have been awaited,
            # vectors are in memory, and pytest owns the temporary artifacts.
            session.execute(delete(BenchmarkJob).where(BenchmarkJob.id == job_id))
            session.execute(delete(BenchmarkInputSnapshot).where(BenchmarkInputSnapshot.id == snapshot_id))
            session.execute(delete(PDFDocument).where(PDFDocument.id == document_id))
            session.execute(delete(User).where(User.id == user_id))
            session.commit()


@pytest.mark.asyncio
async def test_blocked_snapshot_read_allows_worker_heartbeats_and_timeout(monkeypatch):
    import asyncio
    import threading

    from src.lib.benchmarks.preparation_repository import (
        BenchmarkPreparationRepository, BenchmarkPreparationUncertainError,
    )
    from tests.integration.persistence.test_benchmark_repository import _create_job

    lease_owner = uuid4()
    with SessionLocal() as session:
        job = _create_job(session, owner=f"blocked-preparation-{uuid4()}", cells=1)
        job_id = job.id
        repository = BenchmarkRepository(session)
        claimed = repository.claim_next_job(
            lease_owner=lease_owner,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert claimed is not None and claimed.id == job_id
        cell = repository.claim_next_cell(
            job_id=job_id, lease_owner=lease_owner,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert cell is not None
        cell_id, snapshot_id = cell.id, cell.input_snapshot_id
        session.commit()

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    heartbeat_count = 0
    heartbeat_leases = BenchmarkRepository.heartbeat_leases

    def heartbeat(self, **kwargs):
        nonlocal heartbeat_count
        owned = heartbeat_leases(self, **kwargs)
        if entered.is_set() and not release.is_set():
            heartbeat_count += int(owned)
        return owned

    class BlockedStore:
        def read(self, **kwargs):
            entered.set()
            try:
                assert release.wait(5), "test failed to release snapshot storage"
                return b"[]"
            finally:
                finished.set()

    monkeypatch.setattr(BenchmarkRepository, "heartbeat_leases", heartbeat)
    monkeypatch.setattr(preparation_service, "configured_benchmark_snapshot_store", BlockedStore)
    monkeypatch.setattr(preparation_service, "authorize_benchmark_curator", AsyncMock())
    paid_preparation = AsyncMock(side_effect=AssertionError("paid work must not start"))
    monkeypatch.setattr(preparation_service, "prepare_frozen_document", paid_preparation)
    worker = BenchmarkWorker(worker_id=lease_owner)
    monkeypatch.setattr(worker, "heartbeat_seconds", 0.02)
    worker.cell_timeout_seconds = 0.3
    # Independent watchdog makes the pre-fix event-loop deadlock fail boundedly.
    watchdog = threading.Timer(2, release.set)
    watchdog.start()
    try:
        await worker._execute_cell(cell_id)
        assert entered.is_set()
        assert not release.is_set(), "cell timeout waited for blocked storage"
        assert heartbeat_count > 0
        with SessionLocal() as session:
            cell = session.get(BenchmarkCell, cell_id)
            assert cell.status == BenchmarkCellStatus.FAILED
            assert cell.failure["category"] == "timeout"
            with pytest.raises(BenchmarkPreparationUncertainError):
                BenchmarkPreparationRepository(session).begin(
                    job_id=job_id, snapshot_id=snapshot_id, lease_owner=lease_owner,
                )
        paid_preparation.assert_not_awaited()
    finally:
        release.set()
        watchdog.cancel()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 5)
        with SessionLocal() as session:
            BenchmarkRepository(session).complete_job(
                job_id=job_id, lease_owner=lease_owner, completed_at=datetime.now(timezone.utc),
            )
            session.execute(delete(BenchmarkJob).where(BenchmarkJob.id == job_id))
            session.execute(delete(BenchmarkInputSnapshot).where(BenchmarkInputSnapshot.id == snapshot_id))
            session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint,during_body", [
    ("start_pipeline", False), ("finish_pipeline", False),
    ("append_stage", False), ("finish_stage", False),
    ("finish_pipeline", True), ("finish_stage", True),
])
async def test_blocked_checkpoint_sql_allows_heartbeat_timeout_and_fences_late_write(
    monkeypatch, checkpoint, during_body,
):
    import asyncio
    import threading
    from sqlalchemy import text
    from src.lib.benchmarks.persistence import BenchmarkLeaseLostError
    from src.lib.benchmarks.stage_measurements import StageIdentity, measure_stage
    from src.models.sql.benchmark import BenchmarkStage
    from tests.integration.persistence.test_benchmark_repository import _create_job

    lease_owner = uuid4()
    with SessionLocal() as session:
        job = _create_job(session, owner=f"blocked-checkpoint-{uuid4()}", cells=1)
        job_id = job.id
        repository = BenchmarkRepository(session)
        claimed = repository.claim_next_job(
            lease_owner=lease_owner,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert claimed is not None and claimed.id == job_id
        cell = repository.claim_next_cell(
            job_id=job_id, lease_owner=lease_owner,
            lease_expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        )
        assert cell is not None
        cell_id, snapshot_id = cell.id, cell.input_snapshot_id
        session.commit()

    entered, released, closed = threading.Event(), threading.Event(), threading.Event()
    lock_id = uuid4().int % (2**63)
    original = getattr(BenchmarkRepository, checkpoint)
    heartbeat_leases = BenchmarkRepository.heartbeat_leases
    heartbeat_count = 0
    late_errors = []
    checkpoint_thread = None
    loop_thread = threading.get_ident()

    @contextmanager
    def session_factory():
        owner_thread = threading.get_ident()
        assert owner_thread != loop_thread
        try:
            with SessionLocal() as session:
                yield session
        finally:
            assert threading.get_ident() == owner_thread
            if checkpoint_thread == owner_thread:
                closed.set()

    def blocked(self, **kwargs):
        nonlocal checkpoint_thread
        checkpoint_thread = threading.get_ident()
        entered.set()
        # Deliberately block real PostgreSQL before taking the row locks. Lease
        # heartbeats/terminalization remain independently eligible to commit.
        self.session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
        try:
            return original(self, **kwargs)
        except BenchmarkLeaseLostError as exc:
            late_errors.append(exc)
            raise

    def heartbeat(self, **kwargs):
        nonlocal heartbeat_count
        owned = heartbeat_leases(self, **kwargs)
        if (during_body or entered.is_set()) and not released.is_set():
            heartbeat_count += int(owned)
        return owned

    monkeypatch.setattr(BenchmarkRepository, checkpoint, blocked)
    monkeypatch.setattr(BenchmarkRepository, "heartbeat_leases", heartbeat)
    curator = BenchmarkCuratorContext(subject="synthetic", auth_provider="oidc", db_user_id=1, active_groups=())
    monkeypatch.setattr("src.lib.benchmarks.worker.prepare_job_document", AsyncMock(
        return_value=(SimpleNamespace(document_id=uuid4()), curator),
    ))
    monkeypatch.setattr("src.lib.benchmarks.worker.authorize_benchmark_curator", AsyncMock(return_value=curator))

    async def execute(*args):
        async with measure_stage(StageIdentity("extractor", "extraction")):
            if during_body:
                await asyncio.Event().wait()
            return SimpleNamespace(output={}, invocations=())

    worker = BenchmarkWorker(
        worker_id=lease_owner, session_factory=session_factory,
        agent_executor=execute, flow_executor=execute,
    )
    monkeypatch.setattr(worker, "heartbeat_seconds", 0.02)
    worker.cell_timeout_seconds = 0.4

    # Own and release the blocking transaction in one dedicated thread, with a
    # bounded watchdog so a regression cannot hang the test process.
    locked = threading.Event()

    def hold_lock():
        with SessionLocal() as session:
            session.execute(text("SELECT pg_advisory_xact_lock(:lock_id)"), {"lock_id": lock_id})
            locked.set()
            released.wait(3)
            released.set()
            session.rollback()

    blocker = asyncio.create_task(asyncio.to_thread(hold_lock))
    try:
        assert await asyncio.to_thread(locked.wait, 2)
        await worker._execute_cell(cell_id)
        assert not released.is_set(), "timeout waited for blocked SQL"
        assert entered.is_set() is not during_body
        assert heartbeat_count > 0
        with SessionLocal() as session:
            cell = session.get(BenchmarkCell, cell_id)
            assert cell.status == BenchmarkCellStatus.FAILED
            assert cell.failure["category"] == "timeout"
        released.set()
        await blocker
        if not during_body:
            assert await asyncio.to_thread(closed.wait, 5)
        assert len(late_errors) == (0 if during_body else 1)
        with SessionLocal() as session:
            stages = list(session.scalars(select(BenchmarkStage).where(BenchmarkStage.cell_id == cell_id)))
            assert all(stage.status != "running" for stage in stages)
            if checkpoint in ("start_pipeline", "append_stage"):
                assert stages == []
            if checkpoint == "finish_stage" or during_body:
                assert stages[0].status == "interrupted"
            if during_body:
                assert stages[0].failure_type == "CellTerminated"
                assert stages[0].completed_at is None
                assert stages[0].elapsed_ms is None
                cell = session.get(BenchmarkCell, cell_id)
                assert cell.pipeline_completed_at is None
                assert cell.pipeline_elapsed_ms is None
    finally:
        released.set()
        await blocker
        if entered.is_set():
            assert await asyncio.to_thread(closed.wait, 5)
        with SessionLocal() as session:
            BenchmarkRepository(session).complete_job(
                job_id=job_id, lease_owner=lease_owner, completed_at=datetime.now(timezone.utc),
            )
            session.execute(delete(BenchmarkJob).where(BenchmarkJob.id == job_id))
            session.execute(delete(BenchmarkInputSnapshot).where(BenchmarkInputSnapshot.id == snapshot_id))
            session.commit()


@pytest.mark.asyncio
async def test_bundle_worker_reads_verified_file_ranges_and_detects_drift(monkeypatch, tmp_path):
    from src.lib.benchmarks.document_inputs import BUNDLE_MEDIA_TYPE, BenchmarkDocumentError
    from src.lib.benchmarks.worker import _bounded_failure
    from src.lib.document_files.readable import resolve_readable_files
    from src.lib.document_sources.file_assessment import FileCheckLimits
    from src.lib.pipeline.text_preparation import TEXT_PREPARATION_VERSION
    from src.models.sql.pdf_document import PDFDocumentFile

    subject = f"bundle-{uuid4()}"
    document_id = uuid4()
    with SessionLocal.begin() as session:
        user = User(auth_sub=subject, is_active=True)
        session.add(user)
        session.flush()
        user_id = user.id
    curator = BenchmarkCuratorContext(subject=subject, auth_provider="oidc", db_user_id=user_id, active_groups=())
    monkeypatch.setattr(preparation, "get_pdf_storage_path", lambda: str(tmp_path))
    monkeypatch.setattr(preparation, "current_file_check_limits", lambda: FileCheckLimits(
        max_bytes=1000, few_characters_below=10, row_token_limit=1000, count_tokens=len, token_encoding="test",
    ))
    monkeypatch.setattr(preparation, "create_document", AsyncMock(return_value={"success": True}))
    monkeypatch.setattr("src.lib.pipeline.hierarchy_resolution.resolve_document_hierarchy",
                        AsyncMock(side_effect=lambda elements: (elements, {})))
    monkeypatch.setattr("src.lib.pipeline.figure_locator_resolution.resolve_figure_locators",
                        AsyncMock(side_effect=lambda chunks, **kwargs: chunks))
    monkeypatch.setattr("src.lib.pipeline.store.store_to_weaviate", AsyncMock())
    monkeypatch.setattr("src.lib.pipeline.store.store_added_file_pieces", AsyncMock())
    monkeypatch.setattr("src.lib.pipeline.store.update_document_metadata", AsyncMock())

    ids = ["paper/9", "../opaque", "table:seven"]
    members = []
    for order, file_id in enumerate(ids):
        content = f"Distinct text from file {order}."
        members.append(dict(
            file_id=file_id, file_name=f"../display-{order}", role="main" if order == 0 else "supplement",
            checksum="sha256:" + hashlib.sha256(content.encode()).hexdigest(), content_type="text/plain",
            content=content, text_preparation_version=TEXT_PREPARATION_VERSION,
        ))
    raw = json.dumps({"files": members}).encode()
    try:
        receipt = await preparation.prepare_frozen_document(
            document_id=document_id, curator=curator, weaviate_client=object(), stage_checkpoint=AsyncMock(),
            content=raw, content_type=BUNDLE_MEDIA_TYPE, snapshot_digest="sha256:" + hashlib.sha256(raw).hexdigest(),
        )
        preparation.verify_prepared_document(receipt, curator)
        assert [f.file_id for f in receipt.files] == ids
        assert [f.chunk_index_start for f in receipt.files] == [0, 1, 2]
        assert all(f.chunk_index_end == f.chunk_index_start for f in receipt.files)
        assert receipt.chunk_count == 3
        for member, file in zip(members, receipt.files, strict=True):
            assert file.source_path == f"benchmark_documents/{document_id}/{file.document_file_id}/source"
            assert (tmp_path / file.source_path).read_text() == member["content"]
            assert file.checksum == member["checksum"]
            assert file.file_name == member["file_name"]
            assert file.text_preparation_version == TEXT_PREPARATION_VERSION

        monkeypatch.setattr("src.lib.benchmarks.worker.prepare_job_document",
                            AsyncMock(return_value=(receipt, curator)))
        monkeypatch.setattr("src.lib.benchmarks.worker.authorize_benchmark_curator", AsyncMock())
        worker = BenchmarkWorker()
        cell = BenchmarkCell(id=uuid4(), job_id=uuid4(), input_snapshot_id=uuid4(), attempt_count=1,
                             input_digest=receipt.snapshot_digest)
        _, plan = _plan_with_input_digest(raw)

        async def execute(resolved, runtime, run_id):
            readable = resolve_readable_files(runtime["document_id"], runtime["user_id"])
            return [index for index in range(receipt.chunk_count) if readable.contains(index)]

        for scope, expected in [
            ("all", [0, 1, 2]), ("main_only", [0]), ("supplements_only", [1, 2]),
            (("table:seven", "paper/9"), [0, 2]),
        ]:
            case = plan.cells[0].model_copy(update={"reading_scope": scope})
            assert await worker._execute_authorized_target(execute, case, "run", cell) == expected
        assert len(resolve_readable_files(str(document_id), subject).files) == 3
        for scope in [(), ("missing",), ("paper/9", "missing")]:
            target = AsyncMock()
            with pytest.raises(BenchmarkDocumentError, match="invalid_file_selection"):
                await worker._execute_authorized_target(
                    target, plan.cells[0].model_copy(update={"reading_scope": scope}), "run", cell,
                )
            target.assert_not_awaited()
        with pytest.raises(BenchmarkDocumentError, match="no_supplements") as failure:
            benchmark_runtime.resolve_benchmark_reading_scope("supplements_only", receipt.model_copy(
                update={"files": receipt.files[:1]},
            ))
        assert _bounded_failure("configuration_error", failure.value)["reason"] == "no_supplements"
        for path in (receipt.files[1].source_path, receipt.files[2].processed_json_path):
            artifact = tmp_path / path
            original = artifact.read_bytes()
            artifact.write_bytes(b"changed")
            with pytest.raises(ValueError, match="integrity verification"):
                preparation.verify_prepared_document(receipt, curator)
            artifact.write_bytes(original)
        with SessionLocal.begin() as session:
            session.get(PDFDocumentFile, receipt.files[2].document_file_id).status = "failed"
        with pytest.raises(ValueError, match="differs from its frozen receipt"):
            preparation.verify_prepared_document(receipt, curator)
    finally:
        with SessionLocal.begin() as session:
            session.execute(delete(PDFDocument).where(PDFDocument.id == document_id))
            session.execute(delete(User).where(User.id == user_id))
