"""Duplicate verification against real PostgreSQL (1-connection pool) and real Weaviate.

Proves both upload intake and identifier import verify candidate SQL duplicates
against the tenant-scoped Weaviate index without opening a second nested SQL
session, even when the SQL pool has size 1 and zero overflow.
"""

from __future__ import annotations

import hashlib
import os
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi import BackgroundTasks, UploadFile
from sqlalchemy import create_engine, delete, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import QueuePool
from weaviate.classes.tenants import Tenant

from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.identifier_import import (
    IdentifierImportService,
    ReferenceImportCandidate,
    ReferenceImportDecision,
    ReferenceImportDecisionStatus,
)
from src.lib.document_sources.models import (
    NormalizedSourceIdentifier,
    ProviderBearerKind,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceReference,
)
from src.lib.pdf_jobs.upload_intake_service import UploadIntakeDuplicateError, UploadIntakeService
from src.lib.weaviate_client import documents as weaviate_docs
from src.lib.weaviate_helpers import get_tenant_name
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import PDFDocument
from tests.pdf_document_test_support import ensure_test_pdf_owner, new_paper

from .conftest import TEST_TENANT_NAME, TEST_USER_ID

PREFIX = "dup_pool_test_"
OTHER_USER_ID = "test-persistence-other-user"
OTHER_TENANT_NAME = get_tenant_name(OTHER_USER_ID)


@pytest.fixture(scope="module", autouse=True)
def migrated_database():
    command.upgrade(Config(str(Path(__file__).resolve().parents[3] / "alembic.ini")), "head")


@pytest.fixture
def single_connection_pool(monkeypatch):
    """One-connection, zero-overflow PostgreSQL pool shared by intake and get_db."""
    engine = create_engine(
        os.environ["DATABASE_URL"],
        poolclass=QueuePool,
        pool_size=1,
        max_overflow=0,
        pool_timeout=0.2,
    )
    session_factory = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    def _pooled_get_db():
        db = session_factory()
        try:
            yield db
        finally:
            db.close()

    monkeypatch.setattr(weaviate_docs, "get_db", _pooled_get_db)
    try:
        yield session_factory
    finally:
        engine.dispose()


@pytest.fixture
def owner_id(weaviate_connection, setup_collections, monkeypatch):
    with SessionLocal.begin() as db:
        owner = ensure_test_pdf_owner(db, auth_sub=TEST_USER_ID)

    with weaviate_connection.session() as client:
        pdf_col = client.collections.get("PDFDocument")
        existing_tenants = set(pdf_col.tenants.get().keys())
        if OTHER_TENANT_NAME not in existing_tenants:
            pdf_col.tenants.create([Tenant(name=OTHER_TENANT_NAME)])

    monkeypatch.setattr(
        weaviate_docs,
        "get_connection",
        lambda *, caller_reports_failure=False: weaviate_connection,
    )
    yield owner
    with SessionLocal.begin() as db:
        db.execute(delete(PDFDocument).where(PDFDocument.filename.like(f"{PREFIX}%")))
    with weaviate_connection.session() as client:
        for tenant in (TEST_TENANT_NAME, OTHER_TENANT_NAME):
            col = client.collections.get("PDFDocument").with_tenant(tenant)
            for obj in col.query.fetch_objects(limit=1000).objects:
                if (obj.properties or {}).get("filename", "").startswith(PREFIX):
                    col.data.delete_by_id(obj.uuid)


class _StubProvider:
    provider_id = "stub_provider"

    def normalize_identifier(self, raw_identifier):
        return NormalizedSourceIdentifier(
            original=raw_identifier,
            normalized=raw_identifier,
        )

    async def aclose(self):
        return None


def _stub_reference_decision() -> ReferenceImportDecision:
    reference = SourceReference(
        provider="stub_provider",
        reference_id="ref-pool-1",
        reference_curie="AGRKB:POOL1",
        title="Pool Test Paper",
    )
    artifact = SourceArtifact(
        provider="stub_provider",
        artifact_id="pdf-pool-1",
        reference_id="ref-pool-1",
        reference_curie="AGRKB:POOL1",
        role=SourceArtifactRole.SOURCE_PDF,
        artifact_format=SourceArtifactFormat.PDF,
        status=SourceArtifactStatus.AVAILABLE,
        display_name=f"{PREFIX}provider.pdf",
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.GLOBAL),
    )
    return ReferenceImportDecision(
        status=ReferenceImportDecisionStatus.READY,
        provider="stub_provider",
        identifier="AGRKB:POOL1",
        reference=reference,
        selected=ReferenceImportCandidate(reference=reference, source_artifact=artifact),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("index_state", ["present", "absent", "other_tenant_only"])
async def test_upload_intake_duplicate_check_works_on_one_connection_postgres_pool(
    tmp_path,
    owner_id,
    weaviate_connection,
    single_connection_pool,
    index_state,
):
    raw_checksum = hashlib.sha256(b"%PDF-1.7 pool test").hexdigest()
    scoped_hash = hashlib.sha256(f"{owner_id}:{raw_checksum}".encode()).hexdigest()
    existing_id = uuid4()

    with SessionLocal.begin() as db:
        db.add(
            new_paper(
                id=existing_id,
                user_id=owner_id,
                filename=f"{PREFIX}upload_{index_state}.pdf",
                status="completed",
                file_path=f"{TEST_USER_ID}/{existing_id}/old.pdf",
                file_hash=scoped_hash,
                file_size=18,
                page_count=1,
            )
        )

    if index_state in {"present", "other_tenant_only"}:
        target_tenant = TEST_TENANT_NAME if index_state == "present" else OTHER_TENANT_NAME
        with weaviate_connection.session() as client:
            client.collections.get("PDFDocument").with_tenant(target_tenant).data.insert(
                properties={"filename": f"{PREFIX}upload_{index_state}.pdf"},
                uuid=str(existing_id),
            )

    class _StubUploadHandler:
        def __init__(self, storage_path: Path):
            self.storage_path = storage_path

        async def save_uploaded_pdf(self, file):
            new_id = str(uuid4())
            doc_dir = self.storage_path / new_id
            doc_dir.mkdir(parents=True, exist_ok=True)
            saved = doc_dir / file.filename
            saved.write_bytes(b"%PDF-1.7 pool test")
            return saved, SimpleNamespace(
                id=new_id,
                filename=file.filename,
                metadata=SimpleNamespace(checksum=raw_checksum, page_count=1),
            )

    dispatch = SimpleNamespace(dispatch_upload_execution=AsyncMock())
    service = UploadIntakeService(
        upload_execution_service=dispatch,
        session_factory=single_connection_pool,
        storage_path_provider=lambda: tmp_path,
        upload_handler_factory=_StubUploadHandler,
        principal_from_claims_fn=lambda _claims: SimpleNamespace(subject=TEST_USER_ID),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=owner_id)),
        create_document_fn=AsyncMock(return_value={"success": True}),
        delete_document_fn=AsyncMock(return_value={"success": True}),
        create_job_fn=lambda **_kwargs: SimpleNamespace(job_id="job-pool-1"),
        tenant_name_resolver=get_tenant_name,
        document_source_import_enabled_fn=lambda: False,
    )

    if index_state == "present":
        with pytest.raises(UploadIntakeDuplicateError) as exc:
            await service.intake_upload(
                background_tasks=BackgroundTasks(),
                file=UploadFile(filename=f"{PREFIX}new.pdf", file=BytesIO(b"%PDF-1.7 pool test")),
                user={"sub": TEST_USER_ID},
            )
        assert exc.value.detail["existing_document_id"] == str(existing_id)
        with SessionLocal() as db:
            assert db.get(PDFDocument, existing_id) is not None
    else:
        result = await service.intake_upload(
            background_tasks=BackgroundTasks(),
            file=UploadFile(filename=f"{PREFIX}new.pdf", file=BytesIO(b"%PDF-1.7 pool test")),
            user={"sub": TEST_USER_ID},
        )
        assert result.job_id == "job-pool-1"
        with SessionLocal() as db:
            assert db.get(PDFDocument, existing_id) is None
            remaining = db.scalars(
                select(PDFDocument).where(PDFDocument.filename == f"{PREFIX}new.pdf")
            ).all()
            assert len(remaining) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("index_state", ["present", "absent", "other_tenant_only"])
async def test_identifier_resolve_duplicate_check_works_on_one_connection_postgres_pool(
    tmp_path,
    owner_id,
    weaviate_connection,
    single_connection_pool,
    index_state,
):
    existing_id = uuid4()
    with SessionLocal.begin() as db:
        paper = new_paper(
            id=existing_id,
            user_id=owner_id,
            filename=f"{PREFIX}source_{index_state}.pdf",
            status="completed",
            file_path=f"{TEST_USER_ID}/{existing_id}/old.pdf",
            file_hash=existing_id.hex * 2,
            file_size=18,
            page_count=1,
            source_provider="stub_provider",
            source_provider_reference_id="ref-pool-1",
            source_provider_reference_curie="AGRKB:POOL1",
        )
        db.add(paper)

    if index_state in {"present", "other_tenant_only"}:
        target_tenant = TEST_TENANT_NAME if index_state == "present" else OTHER_TENANT_NAME
        with weaviate_connection.session() as client:
            client.collections.get("PDFDocument").with_tenant(target_tenant).data.insert(
                properties={"filename": f"{PREFIX}source_{index_state}.pdf"},
                uuid=str(existing_id),
            )

    service = IdentifierImportService(
        upload_execution_service=MagicMock(),
        session_factory=single_connection_pool,
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=owner_id)),
        provider_factory=_StubProvider,
        reference_import_selector=AsyncMock(return_value=_stub_reference_decision()),
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.resolve_identifiers(
        identifiers="AGRKB:POOL1",
        user={"sub": TEST_USER_ID},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    if index_state == "present":
        assert result.results[0].status == "duplicate"
        assert result.results[0].existing_document_id == str(existing_id)
        with SessionLocal() as db:
            assert db.get(PDFDocument, existing_id) is not None
    else:
        assert result.results[0].status == "resolved"
        assert result.duplicate_count == 0
        with SessionLocal() as db:
            assert db.get(PDFDocument, existing_id) is None


@pytest.mark.asyncio
async def test_missing_weaviate_collection_preserves_sql_owner_and_reports_once(
    tmp_path,
    owner_id,
    weaviate_connection,
    single_connection_pool,
    monkeypatch,
):
    """A missing Weaviate collection must fail lookup and preserve the SQL row, not delete it."""
    missing_collection_name = f"MissingPDFDocument_{uuid4().hex[:8]}"
    monkeypatch.setattr(
        weaviate_docs,
        "get_user_collections",
        lambda client, user_id: (
            MagicMock(),
            client.collections.get(missing_collection_name).with_tenant(get_tenant_name(user_id)),
        ),
    )
    report_mock = MagicMock()
    monkeypatch.setattr("src.lib.document_cleanup.runtime.report_runtime_exception", report_mock)

    existing_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            new_paper(
                id=existing_id,
                user_id=owner_id,
                filename=f"{PREFIX}missing_collection.pdf",
                status="completed",
                file_path=f"{TEST_USER_ID}/{existing_id}/old.pdf",
                file_hash=existing_id.hex * 2,
                file_size=18,
                page_count=1,
                source_provider="stub_provider",
                source_provider_reference_id="ref-pool-1",
                source_provider_reference_curie="AGRKB:POOL1",
            )
        )

    service = IdentifierImportService(
        upload_execution_service=MagicMock(),
        session_factory=single_connection_pool,
        storage_path_provider=lambda: tmp_path,
        principal_from_claims_fn=lambda claims: SimpleNamespace(subject=claims["sub"]),
        provision_user_fn=AsyncMock(return_value=SimpleNamespace(id=owner_id)),
        provider_factory=_StubProvider,
        reference_import_selector=AsyncMock(return_value=_stub_reference_decision()),
        import_batch_limit_provider=lambda: 10,
    )

    result = await service.resolve_identifiers(
        identifiers="AGRKB:POOL1",
        user={"sub": TEST_USER_ID},
        document_source_context=DocumentSourceRequestContext(
            bearer_kind=ProviderBearerKind.CURATOR,
            provider_groups=("FBStaff",),
            authorized_group_ids=("FB",),
            curator_token="curator-token",
        ),
    )

    assert result.results[0].status == "duplicate"
    assert result.results[0].existing_document_id == str(existing_id)
    with SessionLocal() as db:
        assert db.get(PDFDocument, existing_id) is not None
    report_mock.assert_called_once()
    assert report_mock.call_args.kwargs == {
        "component": "document_sources",
        "operation": "duplicate_index_lookup_failed",
        "context": {"exception_type": "WeaviateQueryError"},
        "fingerprint": ["duplicate_index_lookup_failed", "document_sources", "WeaviateQueryError"],
        "include_request": False,
    }
