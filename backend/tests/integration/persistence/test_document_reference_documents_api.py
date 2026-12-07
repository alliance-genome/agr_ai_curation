"""PostgreSQL persistence tests for Documents API ABC reference linking/unlinking, migration, and audit log (KANBAN-2241)."""

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi import HTTPException
from sqlalchemy import event, inspect, select, text
from sqlalchemy.orm import selectinload

from src.api import curation_workspace as curation_api
from src.api import documents as documents_api
from src.lib.curation_workspace import document_reference as ref_service
from src.lib.curation_workspace.models import CurationActionLogEntry, CurationReviewSession
from src.lib.curation_workspace.session_queries import get_session_detail
from src.lib.document_sources.models import NormalizedSourceIdentifier, SourceReference
from src.models.sql.database import SessionLocal, engine
from src.models.sql.pdf_document import (
    DocumentReferenceAuditLog,
    DocumentReferenceLink,
    PDFDocument,
)
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationDocumentReferenceRequest,
    CurationDocumentReferenceSource,
    CurationDocumentReferenceStatus,
    CurationSessionStatus,
)
from tests.pdf_document_test_support import ensure_test_pdf_owner, new_paper


CURIE = "AGR:AGR-Reference-0002241"
TITLE = "Curation reference linking persistence paper"
EXTERNAL_IDS = {"pmid": "22410001", "doi": "10.1234/kanban.2241"}


class _FakeProvider:
    provider_id = "abc"

    def __init__(self, outcome: SourceReference | Exception):
        self.outcome = outcome
        self.calls = 0

    def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
        return NormalizedSourceIdentifier(original=identifier, normalized=identifier.upper())

    async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
        self.calls += 1
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def aclose(self) -> None:
        return None


@pytest.fixture(scope="module")
def alembic_config() -> Config:
    config = Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))
    command.upgrade(config, "head")
    return config


@pytest.fixture
def owner_and_doc(alembic_config):
    owner_sub = "doc-ref-owner-" + uuid4().hex
    other_sub = "doc-ref-other-" + uuid4().hex
    doc_id = uuid4()
    with SessionLocal.begin() as db:
        owner_id = ensure_test_pdf_owner(db, auth_sub=owner_sub)
        other_id = ensure_test_pdf_owner(db, auth_sub=other_sub)
        db.add(
            new_paper(
                id=doc_id,
                user_id=owner_id,
                filename="uploaded.pdf",
                title="Uploaded Paper",
                file_path=f"{doc_id}/uploaded.pdf",
                file_hash=doc_id.hex * 2,
                file_size=2048,
                page_count=3,
                status="completed",
            )
        )
    return SimpleNamespace(
        document_id=doc_id,
        owner_id=owner_id,
        owner_claims={"sub": owner_sub, "email": f"{owner_sub}@example.invalid"},
        other_id=other_id,
        other_claims={"sub": other_sub, "email": f"{other_sub}@example.invalid"},
    )


@pytest.fixture
def wired_provider(monkeypatch):
    provider = _FakeProvider(
        SourceReference(
            provider="abc",
            reference_curie=CURIE,
            title=TITLE,
            external_ids=EXTERNAL_IDS,
        )
    )

    async def fake_context(*, request, user_claims):
        return SimpleNamespace(curator_token="curator-token")

    monkeypatch.setattr(ref_service, "build_document_source_request_context", fake_context)
    monkeypatch.setattr(ref_service, "get_configured_document_source_provider", lambda: provider)
    monkeypatch.setattr(documents_api, "external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(curation_api, "external_document_source_import_enabled", lambda: True)
    return provider


def _create_review_session(document_id, owner_sub: str) -> str:
    session_id = uuid4()
    with SessionLocal.begin() as db:
        db.add(
            CurationReviewSession(
                id=session_id,
                status=CurationSessionStatus.NEW,
                adapter_key="generic",
                document_id=document_id,
                created_by_id=owner_sub,
                session_version=1,
                prepared_at=datetime.now(timezone.utc),
            )
        )
    return str(session_id)


def _audit_rows(document_id):
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(DocumentReferenceAuditLog)
                .where(DocumentReferenceAuditLog.document_id == document_id)
                .order_by(DocumentReferenceAuditLog.created_at.asc(), DocumentReferenceAuditLog.id.asc())
            )
        )


def _session_logs(session_id):
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(CurationActionLogEntry)
                .where(CurationActionLogEntry.session_id == session_id)
                .order_by(CurationActionLogEntry.occurred_at.asc(), CurationActionLogEntry.id.asc())
            )
        )


def test_migration_f2241_schema_and_forward_only_downgrade(alembic_config):
    scripts = ScriptDirectory.from_config(alembic_config)
    assert scripts.get_revision("f2241a1b2c3d") is not None
    assert len(scripts.get_heads()) == 1
    with pytest.raises(RuntimeError, match="forward-only"):
        scripts.get_revision("f2241a1b2c3d").module.downgrade()

    inspector = inspect(engine)
    link_columns = {col["name"] for col in inspector.get_columns("pdf_document_reference_links")}
    assert {"reference_title", "external_ids", "linked_by_user_id"} <= link_columns

    link_user_fks = [
        fk
        for fk in inspector.get_foreign_keys("pdf_document_reference_links")
        if fk["constrained_columns"] == ["linked_by_user_id"]
    ]
    assert len(link_user_fks) == 1
    assert link_user_fks[0]["referred_table"] == "users"
    assert link_user_fks[0]["referred_columns"] == ["user_id"]
    assert link_user_fks[0]["options"].get("ondelete") == "SET NULL"

    audit_columns = {col["name"] for col in inspector.get_columns("document_reference_audit_log")}
    assert {
        "id",
        "document_id",
        "action",
        "provider",
        "reference_curie",
        "external_ids",
        "actor_user_id",
        "created_at",
    } <= audit_columns

    audit_indexes = {
        idx["name"]: idx["column_names"]
        for idx in inspector.get_indexes("document_reference_audit_log")
    }
    assert audit_indexes.get("ix_document_reference_audit_log_document_created") == [
        "document_id",
        "created_at",
    ]

    audit_checks = {
        chk["name"]
        for chk in inspector.get_check_constraints("document_reference_audit_log")
    }
    assert "ck_document_reference_audit_log_action" in audit_checks

    audit_user_fks = [
        fk
        for fk in inspector.get_foreign_keys("document_reference_audit_log")
        if fk["constrained_columns"] == ["actor_user_id"]
    ]
    assert len(audit_user_fks) == 1
    assert audit_user_fks[0]["referred_table"] == "users"
    assert audit_user_fks[0]["referred_columns"] == ["user_id"]
    assert audit_user_fks[0]["options"].get("ondelete") == "SET NULL"


@pytest.mark.asyncio
async def test_documents_api_find_link_unlink_zero_sessions_audit_log_and_origin_purity(
    owner_and_doc, wired_provider, monkeypatch
):
    doc_id = owner_and_doc.document_id

    found = await documents_api.find_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert found.status is CurationDocumentReferenceStatus.FOUND
    assert found.reference_curie == CURIE
    assert found.reference_title == TITLE
    assert found.external_ids == EXTERNAL_IDS
    assert _audit_rows(doc_id) == []

    linked = await documents_api.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert linked.status is CurationDocumentReferenceStatus.LINKED
    assert linked.external_ids == EXTERNAL_IDS

    with SessionLocal() as db:
        doc = db.scalars(
            select(PDFDocument)
            .options(selectinload(PDFDocument.reference_link))
            .where(PDFDocument.id == doc_id)
        ).one()
        # Origin purity: source_provider* and source_external_ids stay null.
        assert doc.source_provider is None
        assert doc.source_provider_reference_id is None
        assert doc.source_provider_reference_curie is None
        assert doc.source_external_ids is None
        assert doc.reference_link is not None
        assert doc.reference_link.reference_curie == CURIE
        assert doc.reference_link.reference_title == TITLE
        assert doc.reference_link.external_ids == EXTERNAL_IDS
        assert doc.reference_link.linked_by_user_id == owner_and_doc.owner_id

    # Verify GET /weaviate/documents/{document_id} exposes reference_link after session close without polluting provenance.
    monkeypatch.setattr(
        documents_api,
        "get_document",
        AsyncMock(return_value={"document": {"processing_status": "completed", "chunk_count": 4}}),
    )
    monkeypatch.setattr(
        documents_api.pdf_job_service,
        "get_latest_paper_job_for_document",
        lambda **_kw: None,
    )
    doc_response = await documents_api.get_document_endpoint(
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert doc_response.source_provenance is None
    assert doc_response.reference_link is not None
    assert doc_response.reference_link.provider == "abc"
    assert doc_response.reference_link.reference_curie == CURIE
    assert doc_response.reference_link.reference_source == "curator_link"
    assert doc_response.reference_link.reference_title == TITLE
    assert doc_response.reference_link.external_ids == EXTERNAL_IDS

    # Zero sessions exist, yet document_reference_audit_log recorded the link event.
    audit_after_link = _audit_rows(doc_id)
    assert len(audit_after_link) == 1
    assert audit_after_link[0].action == "linked"
    assert audit_after_link[0].provider == "abc"
    assert audit_after_link[0].reference_curie == CURIE
    assert audit_after_link[0].external_ids == EXTERNAL_IDS
    assert audit_after_link[0].actor_user_id == owner_and_doc.owner_id

    unlinked = await documents_api.unlink_document_reference_endpoint(
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert unlinked.status is CurationDocumentReferenceStatus.UNLINKED

    audit_after_unlink = _audit_rows(doc_id)
    assert [row.action for row in audit_after_unlink] == ["linked", "unlinked"]
    assert audit_after_unlink[1].reference_curie == CURIE
    assert audit_after_unlink[1].external_ids == EXTERNAL_IDS
    assert audit_after_unlink[1].actor_user_id == owner_and_doc.owner_id


@pytest.mark.asyncio
async def test_documents_api_link_unlink_propagates_pmid_doi_title_and_fans_out_session_audit_logs(
    owner_and_doc, wired_provider
):
    doc_id = owner_and_doc.document_id
    owner_sub = owner_and_doc.owner_claims["sub"]
    other_sub = owner_and_doc.other_claims["sub"]
    session_one = _create_review_session(doc_id, owner_sub)
    session_two = _create_review_session(doc_id, owner_sub)
    foreign_session = _create_review_session(doc_id, other_sub)

    result = await documents_api.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert result.status is CurationDocumentReferenceStatus.LINKED

    with SessionLocal() as db:
        for sid in (session_one, session_two):
            detail = get_session_detail(db, sid, owner_sub=owner_sub)
            assert detail.document.title == "Uploaded Paper"
            assert detail.document.reference_curie == CURIE
            assert detail.document.reference_source is CurationDocumentReferenceSource.CURATOR_LINK
            assert detail.document.reference_title == TITLE
            assert detail.document.pmid == "22410001"
            assert detail.document.doi == "10.1234/kanban.2241"
            assert detail.session_version == 2

    for sid in (session_one, session_two):
        entries = _session_logs(sid)
        assert len(entries) == 1
        assert entries[0].action_type is CurationActionType.DOCUMENT_REFERENCE_LINKED
        assert entries[0].action_metadata == {
            "reference_curie": CURIE,
            "reference_title": TITLE,
            "provider": "abc",
            "external_ids": EXTERNAL_IDS,
        }
    assert _session_logs(foreign_session) == []
    assert [row.action for row in _audit_rows(doc_id)] == ["linked"]

    unlinked = await documents_api.unlink_document_reference_endpoint(
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert unlinked.status is CurationDocumentReferenceStatus.UNLINKED

    with SessionLocal() as db:
        for sid in (session_one, session_two):
            detail = get_session_detail(db, sid, owner_sub=owner_sub)
            assert detail.document.title == "Uploaded Paper"
            assert detail.document.reference_curie is None
            assert detail.document.reference_source is None
            assert detail.document.reference_title is None
            assert detail.document.pmid is None
            assert detail.document.doi is None
            assert detail.session_version == 3

    for sid in (session_one, session_two):
        entries = _session_logs(sid)
        assert [e.action_type for e in entries] == [
            CurationActionType.DOCUMENT_REFERENCE_LINKED,
            CurationActionType.DOCUMENT_REFERENCE_UNLINKED,
        ]
    assert _session_logs(foreign_session) == []
    assert [row.action for row in _audit_rows(doc_id)] == ["linked", "unlinked"]


@pytest.mark.asyncio
async def test_session_route_delegation_fans_out_without_double_logging(
    owner_and_doc, wired_provider
):
    doc_id = owner_and_doc.document_id
    owner_sub = owner_and_doc.owner_claims["sub"]
    session_one = _create_review_session(doc_id, owner_sub)
    session_two = _create_review_session(doc_id, owner_sub)

    with SessionLocal() as db:
        linked = await curation_api.link_session_document_reference(
            session_id=session_two,
            payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
            request=None,
            user=owner_and_doc.owner_claims,
            db=db,
        )
    assert linked.status is CurationDocumentReferenceStatus.LINKED

    assert len(_audit_rows(doc_id)) == 1
    assert _audit_rows(doc_id)[0].actor_user_id == owner_and_doc.owner_id
    assert len(_session_logs(session_one)) == 1
    assert len(_session_logs(session_two)) == 1


@pytest.mark.asyncio
async def test_session_routes_reject_foreign_document_owner_403(
    owner_and_doc, wired_provider
):
    doc_id = owner_and_doc.document_id
    foreign_session = _create_review_session(doc_id, owner_and_doc.other_claims["sub"])

    with SessionLocal() as db:
        with pytest.raises(HTTPException) as exc_find:
            await curation_api.find_session_document_reference(
                session_id=foreign_session,
                payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
                request=None,
                user=owner_and_doc.other_claims,
                db=db,
            )
        assert exc_find.value.status_code == 403

    with SessionLocal() as db:
        with pytest.raises(HTTPException) as exc_link:
            await curation_api.link_session_document_reference(
                session_id=foreign_session,
                payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
                request=None,
                user=owner_and_doc.other_claims,
                db=db,
            )
        assert exc_link.value.status_code == 403

    # Also verify unlinking a foreign document via a review session returns 403.
    await documents_api.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    calls_before_unlink = wired_provider.calls
    with SessionLocal() as db:
        with pytest.raises(HTTPException) as exc_unlink:
            await curation_api.unlink_session_document_reference(
                session_id=foreign_session,
                user=owner_and_doc.other_claims,
                db=db,
            )
        assert exc_unlink.value.status_code == 403

    assert wired_provider.calls == calls_before_unlink
    assert [row.action for row in _audit_rows(doc_id)] == ["linked"]

    # Reading the foreign session must not leak the document owner's curator link metadata.
    with SessionLocal() as db:
        foreign_detail = get_session_detail(
            db,
            foreign_session,
            owner_sub=owner_and_doc.other_claims["sub"],
        )
        assert foreign_detail.document.reference_curie is None
        assert foreign_detail.document.reference_source is None
        assert foreign_detail.document.reference_title is None
        assert foreign_detail.document.pmid is None
        assert foreign_detail.document.doi is None


@pytest.mark.asyncio
async def test_documents_api_non_owner_403_and_missing_404(owner_and_doc, wired_provider):
    doc_id = owner_and_doc.document_id
    missing_id = uuid4()

    for target_id, claims, expected_status in (
        (doc_id, owner_and_doc.other_claims, 403),
        (missing_id, owner_and_doc.owner_claims, 404),
    ):
        with pytest.raises(HTTPException) as exc_find:
            await documents_api.find_document_reference_endpoint(
                payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
                request=None,
                document_id=str(target_id),
                user=claims,
            )
        assert exc_find.value.status_code == expected_status

        with pytest.raises(HTTPException) as exc_link:
            await documents_api.link_document_reference_endpoint(
                payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
                request=None,
                document_id=str(target_id),
                user=claims,
            )
        assert exc_link.value.status_code == expected_status

        with pytest.raises(HTTPException) as exc_unlink:
            await documents_api.unlink_document_reference_endpoint(
                document_id=str(target_id),
                user=claims,
            )
        assert exc_unlink.value.status_code == expected_status

    assert wired_provider.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["abc_imported", "md5_auto_matched"])
async def test_documents_api_rejects_imported_and_md5_auto_matched_409(
    owner_and_doc, wired_provider, mode
):
    doc_id = owner_and_doc.document_id
    with SessionLocal.begin() as db:
        doc = db.get(PDFDocument, doc_id)
        if mode == "abc_imported":
            doc.source_provider = "abc"
            doc.source_provider_reference_curie = "AGR:AGR-Reference-IMPORTED"
        else:
            doc.main_file.source_md5 = "0123456789abcdef0123456789abcdef"

    with pytest.raises(HTTPException) as exc_find:
        await documents_api.find_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(doc_id),
            user=owner_and_doc.owner_claims,
        )
    assert exc_find.value.status_code == 409

    with pytest.raises(HTTPException) as exc_link:
        await documents_api.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
            request=None,
            document_id=str(doc_id),
            user=owner_and_doc.owner_claims,
        )
    assert exc_link.value.status_code == 409

    with pytest.raises(HTTPException) as exc_unlink:
        await documents_api.unlink_document_reference_endpoint(
            document_id=str(doc_id),
            user=owner_and_doc.owner_claims,
        )
    assert exc_unlink.value.status_code == 409

    assert wired_provider.calls == 0


@pytest.mark.asyncio
async def test_documents_api_concurrent_link_race_rejected_under_row_lock(
    owner_and_doc, wired_provider, monkeypatch
):
    doc_id = owner_and_doc.document_id
    original_resolve = wired_provider.resolve_reference

    async def link_during_lookup(identifier, *, request_bearer_token=None):
        with SessionLocal.begin() as other_db:
            other_db.add(
                DocumentReferenceLink(
                    document_id=doc_id,
                    provider="abc",
                    reference_curie="AGR:AGR-Reference-CONCURRENT",
                    linked_at=datetime.now(timezone.utc),
                )
            )
        return await original_resolve(identifier, request_bearer_token=request_bearer_token)

    monkeypatch.setattr(wired_provider, "resolve_reference", link_during_lookup)

    with pytest.raises(HTTPException) as exc_info:
        await documents_api.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
            request=None,
            document_id=str(doc_id),
            user=owner_and_doc.owner_claims,
        )
    assert exc_info.value.status_code == 409
    assert _audit_rows(doc_id) == []


@pytest.mark.asyncio
async def test_deleting_document_cascades_reference_audit_log_and_selectinload_avoids_n_plus_one(
    owner_and_doc, wired_provider
):
    doc_ids = [owner_and_doc.document_id]
    with SessionLocal.begin() as db:
        for idx in range(3):
            extra_id = uuid4()
            db.add(
                new_paper(
                    id=extra_id,
                    user_id=owner_and_doc.owner_id,
                    filename=f"extra-{idx}.pdf",
                    file_path=f"{extra_id}/extra-{idx}.pdf",
                    file_hash=extra_id.hex * 2,
                    file_size=1024,
                    page_count=1,
                    status="completed",
                )
            )
            doc_ids.append(extra_id)

    for did in doc_ids[:2]:
        await documents_api.link_document_reference_endpoint(
            payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
            request=None,
            document_id=str(did),
            user=owner_and_doc.owner_claims,
        )

    # Verify selectinload loads reference_link in a single batched query across all 4 documents (no N+1).
    executed_sql: list[str] = []

    def _capture(_conn, _cursor, statement, _params, _context, _executemany):
        executed_sql.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        with SessionLocal() as db:
            loaded = db.execute(
                select(PDFDocument)
                .options(selectinload(PDFDocument.reference_link))
                .where(PDFDocument.id.in_(doc_ids))
            ).scalars().all()
            summaries = [ref_service.build_document_reference_link_summary(doc) for doc in loaded]
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    ref_link_queries = [sql for sql in executed_sql if "pdf_document_reference_links" in sql]
    assert len(ref_link_queries) == 1
    assert sum(1 for item in summaries if item is not None) == 2

    # Deleting a document cascades document_reference_audit_log cleanly.
    with SessionLocal.begin() as db:
        db.delete(db.get(PDFDocument, owner_and_doc.document_id))
    with SessionLocal() as db:
        remaining = db.execute(
            text("SELECT count(*) FROM document_reference_audit_log WHERE document_id = :id"),
            {"id": owner_and_doc.document_id},
        ).scalar_one()
    assert remaining == 0


@pytest.mark.asyncio
async def test_unlink_keeps_provider_supplements_readable_and_removable_and_reports_count(
    owner_and_doc, wired_provider,
):
    from src.lib.document_files.file_removal import removal_check
    from src.lib.document_files.readable import readable_files_in_session
    from src.lib.pdf_viewer.files import viewer_file_refs
    from src.models.sql.pdf_document import (
        DISPLAY_MODE_TEXT,
        FILE_ROLE_SUPPLEMENT,
        FILE_STATUS_READY,
        PDFDocumentFile,
    )

    doc_id = owner_and_doc.document_id
    owner_sub = owner_and_doc.owner_claims["sub"]
    await documents_api.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )

    supplement_id = uuid4()
    with SessionLocal.begin() as db:
        doc = db.get(PDFDocument, doc_id)
        assert doc is not None
        main_file = doc.main_file
        main_file.chunk_index_start = 0
        main_file.chunk_index_end = 2
        main_file.chunk_count = 3
        main_file.text_bytes = 500
        doc.next_chunk_index = 5
        db.add(
            PDFDocumentFile(
                id=supplement_id,
                document_id=doc_id,
                role=FILE_ROLE_SUPPLEMENT,
                display_name="Table_S1.xlsx",
                status=FILE_STATUS_READY,
                tab_order=1,
                display_mode=DISPLAY_MODE_TEXT,
                file_path=f"{owner_sub}/source_markdown/{supplement_id}.md",
                file_hash=supplement_id.hex * 2,
                file_size=256,
                page_count=None,
                processed_json_path=f"{owner_sub}/processed_json/{supplement_id}.json",
                source_markdown_path=f"{owner_sub}/source_markdown/{supplement_id}.md",
                source_provider_source_file_id="20",
                source_provider_converted_artifact_id="21",
                chunk_index_start=3,
                chunk_index_end=4,
                chunk_count=2,
                text_bytes=256,
            )
        )

    with SessionLocal() as db:
        loaded = db.execute(
            select(PDFDocument)
            .options(selectinload(PDFDocument.reference_link))
            .where(PDFDocument.id == doc_id)
        ).scalar_one()
        summary = ref_service.build_document_reference_link_summary(loaded)
        assert summary is not None
        assert summary["provider_supplement_count"] == 1

    # Unlinking is NOT blocked and does NOT remove attached provider supplements.
    unlinked = await documents_api.unlink_document_reference_endpoint(
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    assert unlinked.status.value == "unlinked"

    # Attached supplement remains intact, viewable in mixed tabs, readable by agents, and removable.
    with SessionLocal() as db:
        loaded = db.execute(
            select(PDFDocument)
            .options(selectinload(PDFDocument.reference_link))
            .where(PDFDocument.id == doc_id)
        ).scalar_one()
        assert loaded.reference_link is None
        assert loaded.source_provider is None
        tabs = viewer_file_refs(loaded)
        assert [(tab.role, tab.display_mode, tab.display_name) for tab in tabs] == [
            ("main", "local_pdf", loaded.filename),
            ("supplement", "text", "Table_S1.xlsx"),
        ]
        readable = readable_files_in_session(db, str(doc_id), owner_sub)
        assert [(item.file_id, item.role, item.pages_trusted) for item in readable.files] == [
            (str(loaded.main_file.id), "main", True),
            (str(supplement_id), "supplement", False),
        ]

    check = removal_check(doc_id, owner_and_doc.owner_id, supplement_id)
    assert check["removable"] is True
    assert check["error"] is None


@pytest.mark.asyncio
async def test_insert_rows_aborts_curator_linked_supplement_add_if_unlinked_or_relinked(
    owner_and_doc, wired_provider,
):
    from src.lib.document_sources.file_listing_service import FileListingUnavailable
    from src.lib.document_sources.supplement_add import _insert_rows
    from src.models.sql.pdf_document import (
        DISPLAY_MODE_TEXT,
        DocumentReferenceLink,
        FILE_ROLE_SUPPLEMENT,
        FILE_STATUS_PENDING,
        PDFDocumentFile,
    )

    doc_id = owner_and_doc.document_id
    owner_sub = owner_and_doc.owner_claims["sub"]
    await documents_api.link_document_reference_endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:22410001"),
        request=None,
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )

    with SessionLocal.begin() as db:
        doc = db.get(PDFDocument, doc_id)
        assert doc is not None
        doc.main_file.text_bytes = 500
        link = db.execute(
            select(DocumentReferenceLink).where(DocumentReferenceLink.document_id == doc_id)
        ).scalar_one()
        original_provider = link.provider
        original_curie = link.reference_curie

    def _candidate_row() -> PDFDocumentFile:
        row_id = uuid4()
        return PDFDocumentFile(
            id=row_id,
            document_id=doc_id,
            role=FILE_ROLE_SUPPLEMENT,
            display_name="Table_S9.xlsx",
            status=FILE_STATUS_PENDING,
            tab_order=1,
            display_mode=DISPLAY_MODE_TEXT,
            file_path=f"{owner_sub}/source_markdown/{row_id}.md",
            file_hash=row_id.hex * 2,
            file_size=128,
            page_count=None,
            processed_json_path=f"{owner_sub}/processed_json/{row_id}.json",
            source_markdown_path=f"{owner_sub}/source_markdown/{row_id}.md",
            source_provider_source_file_id="99",
            source_provider_converted_artifact_id="100",
        )

    # 1) Unlink before _insert_rows: insert aborts cleanly with not_imported_from_provider.
    await documents_api.unlink_document_reference_endpoint(
        document_id=str(doc_id),
        user=owner_and_doc.owner_claims,
    )
    with pytest.raises(FileListingUnavailable) as unlinked_exc:
        _insert_rows(
            doc_id,
            [_candidate_row()],
            {"99": ("99",)},
            {"99": 128},
            expected_curator_link=(original_provider, original_curie),
        )
    assert unlinked_exc.value.code == "not_imported_from_provider"

    # 2) Relink to a different CURIE before _insert_rows: insert aborts with paper_reference_mismatch.
    with SessionLocal.begin() as db:
        db.add(
            DocumentReferenceLink(
                document_id=doc_id,
                provider=original_provider,
                reference_curie="AGR:AGR-Reference-999999",
                linked_at=datetime.now(timezone.utc),
            )
        )
    with pytest.raises(FileListingUnavailable) as relinked_exc:
        _insert_rows(
            doc_id,
            [_candidate_row()],
            {"99": ("99",)},
            {"99": 128},
            expected_curator_link=(original_provider, original_curie),
        )
    assert relinked_exc.value.code == "paper_reference_mismatch"

    with SessionLocal() as db:
        supp_count = db.execute(
            select(PDFDocumentFile).where(
                PDFDocumentFile.document_id == doc_id,
                PDFDocumentFile.role == FILE_ROLE_SUPPLEMENT,
            )
        ).scalars().all()
        assert supp_count == []
