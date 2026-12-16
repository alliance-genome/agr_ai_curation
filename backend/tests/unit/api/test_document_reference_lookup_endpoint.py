"""Unit tests for DB-first single-reference lookup and source-provider batch limit."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.dialects.postgresql import JSONB, UUID as PostgresUUID
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import src.api.auth as auth_api
import src.api.documents as documents_api
from src.lib.document_sources.models import NormalizedSourceIdentifier
from src.models.sql.pdf_document import (
    DOCUMENT_KIND_BENCHMARK_FROZEN,
    DOCUMENT_KIND_LIBRARY,
    DocumentReferenceLink,
    PDFDocument,
    PDFDocumentFile,
)
from src.models.sql.user import User


@compiles(PostgresUUID, "sqlite")
def _compile_pg_uuid_for_sqlite(_type, _compiler, **_kwargs):
    return "CHAR(36)"


@compiles(JSONB, "sqlite")
def _compile_jsonb_for_sqlite(_type, _compiler, **_kwargs):
    return "JSON"


@pytest.fixture
def sqlite_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    User.__table__.create(bind=engine)
    PDFDocument.__table__.create(bind=engine)
    PDFDocumentFile.__table__.create(bind=engine)
    DocumentReferenceLink.__table__.create(bind=engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        engine.dispose()


def _make_app() -> FastAPI:
    app = FastAPI()
    app.include_router(documents_api.router)
    return app


def _seed_document(
    session,
    *,
    user_id: int,
    filename: str,
    title: str | None = None,
    status: str = "completed",
    document_kind: str = DOCUMENT_KIND_LIBRARY,
    source_provider: str | None = "abc_literature",
    source_provider_reference_id: str | None = None,
    source_provider_reference_curie: str | None = None,
    source_external_ids: dict | None = None,
    upload_timestamp: datetime | None = None,
) -> PDFDocument:
    ts = upload_timestamp or datetime.now(timezone.utc)
    doc = PDFDocument(
        id=uuid4(),
        user_id=user_id,
        filename=filename,
        title=title,
        status=status,
        document_kind=document_kind,
        source_provider=source_provider,
        source_provider_reference_id=source_provider_reference_id,
        source_provider_reference_curie=source_provider_reference_curie,
        source_external_ids=source_external_ids,
        upload_timestamp=ts,
        last_accessed=ts,
    )
    session.add(doc)
    session.commit()
    return doc


def test_lookup_by_reference_requires_authentication(monkeypatch):
    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    monkeypatch.setattr(auth_api, "is_dev_mode", lambda: False)
    monkeypatch.setattr(auth_api, "is_auth_configured", lambda: True)

    with TestClient(_make_app()) as client:
        response = client.get("/weaviate/documents/lookup-by-reference", params={"reference": "AGRKB:101"})

    assert response.status_code == 401


def test_lookup_by_reference_rejects_blank_reference(monkeypatch):
    app = _make_app()
    app.dependency_overrides[auth_api._get_user_from_cookie_impl] = lambda: {
        "sub": "curator-1",
        "email": "curator1@example.org",
    }
    monkeypatch.setattr(documents_api, "external_document_source_import_enabled", lambda: False)

    with TestClient(app) as client:
        response = client.get("/weaviate/documents/lookup-by-reference", params={"reference": "   "})

    assert response.status_code == 400


def test_lookup_by_reference_matches_owned_agrkb_pmid_and_linked_papers_without_provider_calls(
    monkeypatch,
    sqlite_session_factory,
):
    now = datetime.now(timezone.utc)
    with sqlite_session_factory() as session:
        agrkb_doc = _seed_document(
            session,
            user_id=101,
            filename="agrkb-paper.pdf",
            title="AGRKB Paper",
            source_provider_reference_id="203506",
            source_provider_reference_curie="AGRKB:101000001310396",
            source_external_ids={
                "pmid": "12345678",
                "cross_references": ["PMID:12345678", "DOI:10.1000/example"],
            },
            upload_timestamp=now,
        )
        pmid_collision_doc = _seed_document(
            session,
            user_id=101,
            filename="pmid-203506-paper.pdf",
            title="PMID 203506 Paper",
            source_provider_reference_id="999999",
            source_provider_reference_curie="AGRKB:101000007777777",
            source_external_ids={
                "pmid": "203506",
                "cross_references": ["PMID:203506"],
            },
            upload_timestamp=now - timedelta(minutes=2),
        )
        linked_doc = _seed_document(
            session,
            user_id=101,
            filename="manual-linked.pdf",
            title="Manually Linked Paper",
            source_provider=None,
            upload_timestamp=now - timedelta(minutes=5),
        )
        session.add(
            DocumentReferenceLink(
                document_id=linked_doc.id,
                provider="abc_literature",
                reference_curie="AGRKB:101000009999999",
                reference_title="Linked Title",
                external_ids={
                    "pmid": "87654321",
                    "cross_references": ["PMID:87654321"],
                },
                linked_by_user_id=101,
                linked_at=now,
            )
        )
        # Another user's paper with a unique AGRKB curie must never be visible.
        _seed_document(
            session,
            user_id=202,
            filename="other-user-paper.pdf",
            source_provider_reference_curie="AGRKB:101000002222222",
            source_external_ids={"pmid": "55555555", "cross_references": ["PMID:55555555"]},
        )
        # Non-completed and frozen-benchmark documents owned by user 101 must not match.
        _seed_document(
            session,
            user_id=101,
            filename="pending-paper.pdf",
            status="pending",
            source_provider_reference_curie="AGRKB:101000003333333",
        )
        _seed_document(
            session,
            user_id=101,
            filename="frozen-paper.pdf",
            status="completed",
            document_kind=DOCUMENT_KIND_BENCHMARK_FROZEN,
            source_provider_reference_curie="AGRKB:101000004444444",
        )
        session.commit()

    class _LocalNormalizerProvider:
        def __init__(self) -> None:
            self.closed = False

        def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
            stripped = identifier.strip()
            if stripped.isdigit():
                return NormalizedSourceIdentifier(original=stripped, normalized=f"PMID:{stripped}")
            upper = stripped.upper()
            for prefix in ("AGRKB:", "PMID:", "ABC:"):
                if upper.startswith(prefix):
                    return NormalizedSourceIdentifier(
                        original=stripped,
                        normalized=f"{prefix}{stripped.split(':', 1)[1].strip()}",
                    )
            return NormalizedSourceIdentifier(original=stripped, normalized=None)

        async def resolve_reference(self, *_args, **_kwargs):
            raise AssertionError("DB-first lookup must never call upstream resolve_reference")

        async def aclose(self) -> None:
            self.closed = True

    created_providers: list[_LocalNormalizerProvider] = []

    def _provider_factory():
        provider = _LocalNormalizerProvider()
        created_providers.append(provider)
        return provider

    monkeypatch.setattr(documents_api, "SessionLocal", sqlite_session_factory)
    monkeypatch.setattr(documents_api, "external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(documents_api, "get_configured_document_source_provider", _provider_factory)
    monkeypatch.setattr(
        documents_api,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=101, auth_sub="curator-1")),
    )

    app = _make_app()
    app.dependency_overrides[auth_api._get_user_from_cookie_impl] = lambda: {
        "sub": "curator-1",
        "email": "curator1@example.org",
    }

    with TestClient(app) as client:
        # Direct AGRKB match (case-insensitive)
        res_agrkb = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "agrkb:101000001310396"},
        )
        assert res_agrkb.status_code == 200
        assert res_agrkb.json() == {
            "found": True,
            "reference": "agrkb:101000001310396",
            "normalized_reference": "AGRKB:101000001310396",
            "document_id": str(agrkb_doc.id),
            "filename": "agrkb-paper.pdf",
            "title": "AGRKB Paper",
            "status": "completed",
        }

        # PMID lookup matches AGRKB-imported paper via source_external_ids
        res_pmid = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "PMID:12345678"},
        )
        assert res_pmid.status_code == 200
        assert res_pmid.json()["found"] is True
        assert res_pmid.json()["document_id"] == str(agrkb_doc.id)

        # Bare numeric PMID normalizes locally and matches PMID:203506, NOT the paper
        # whose internal source_provider_reference_id happens to be "203506".
        res_collision = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "203506"},
        )
        assert res_collision.status_code == 200
        assert res_collision.json()["found"] is True
        assert res_collision.json()["normalized_reference"] == "PMID:203506"
        assert res_collision.json()["document_id"] == str(pmid_collision_doc.id)
        assert res_collision.json()["document_id"] != str(agrkb_doc.id)

        # Bare numeric PMID normalizes locally and matches
        res_digits = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "12345678"},
        )
        assert res_digits.status_code == 200
        assert res_digits.json()["found"] is True
        assert res_digits.json()["document_id"] == str(agrkb_doc.id)

        # Partial PMID must NOT false-positive match 12345678
        res_partial_pmid = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "PMID:1234"},
        )
        assert res_partial_pmid.status_code == 200
        assert res_partial_pmid.json()["found"] is False

        # Curator-linked uploaded paper matches by CURIE and linked external PMID
        res_linked = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000009999999"},
        )
        assert res_linked.status_code == 200
        assert res_linked.json()["found"] is True
        assert res_linked.json()["document_id"] == str(linked_doc.id)

        res_linked_pmid = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "PMID:87654321"},
        )
        assert res_linked_pmid.status_code == 200
        assert res_linked_pmid.json()["found"] is True
        assert res_linked_pmid.json()["document_id"] == str(linked_doc.id)

        # User scoping: user 202's paper must NOT leak to user 101
        res_other_user = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000002222222"},
        )
        assert res_other_user.status_code == 200
        assert res_other_user.json()["found"] is False

        res_other_user_pmid = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "PMID:55555555"},
        )
        assert res_other_user_pmid.status_code == 200
        assert res_other_user_pmid.json()["found"] is False

        # Pending and benchmark_frozen documents are not ready for Chat fast-path
        res_pending = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000003333333"},
        )
        assert res_pending.status_code == 200
        assert res_pending.json()["found"] is False

        res_frozen = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000004444444"},
        )
        assert res_frozen.status_code == 200
        assert res_frozen.json()["found"] is False

        # Missing paper returns found=False
        res_missing = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000000000000"},
        )
        assert res_missing.status_code == 200
        assert res_missing.json() == {
            "found": False,
            "reference": "AGRKB:101000000000000",
            "normalized_reference": "AGRKB:101000000000000",
            "document_id": None,
            "filename": None,
            "title": None,
            "status": None,
        }

    assert created_providers and all(provider.closed for provider in created_providers)


def test_source_provider_configuration_exposes_import_batch_limit(monkeypatch):
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_BATCH_LIMIT", "7")
    monkeypatch.setattr(documents_api, "external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(documents_api, "get_document_source_provider", lambda: "abc_literature")
    monkeypatch.setattr(
        documents_api,
        "get_document_source_provider_metadata",
        lambda _provider: {"display_label": "ABC Literature"},
    )

    app = _make_app()
    app.dependency_overrides[auth_api._get_user_from_cookie_impl] = lambda: {
        "sub": "curator-1",
    }

    with TestClient(app) as client:
        response = client.get("/weaviate/documents/source-provider")

    assert response.status_code == 200
    assert response.json()["import_batch_limit"] == 7


def test_lookup_by_reference_does_not_fallback_when_provider_returns_none_and_surfaces_provider_errors(
    monkeypatch,
    sqlite_session_factory,
):
    with sqlite_session_factory() as session:
        _seed_document(
            session,
            user_id=101,
            filename="unrelated.pdf",
            source_provider_reference_id="12345678",
            source_provider_reference_curie="AGRKB:101000001310396",
            source_external_ids={"pmid": "12345678", "cross_references": ["PMID:12345678"]},
        )

    class _RejectingNormalizerProvider:
        def normalize_identifier(self, identifier: str) -> NormalizedSourceIdentifier:
            return NormalizedSourceIdentifier(original=identifier, normalized=None, error="unsupported")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(documents_api, "SessionLocal", sqlite_session_factory)
    monkeypatch.setattr(documents_api, "external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(
        documents_api,
        "get_configured_document_source_provider",
        lambda: _RejectingNormalizerProvider(),
    )
    monkeypatch.setattr(
        documents_api,
        "provision_user_async",
        AsyncMock(return_value=SimpleNamespace(id=101, auth_sub="curator-1")),
    )

    app = _make_app()
    app.dependency_overrides[auth_api._get_user_from_cookie_impl] = lambda: {
        "sub": "curator-1",
    }

    with TestClient(app) as client:
        # Provider explicitly returned normalized=None; endpoint must NOT synthesize PMID:12345678.
        res_unnormalized = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "12345678"},
        )
        assert res_unnormalized.status_code == 200
        assert res_unnormalized.json()["normalized_reference"] is None
        assert res_unnormalized.json()["found"] is False

        # Unexpected provider initialization error surfaces as a sanitized 503 (never swallowed).
        monkeypatch.setattr(
            documents_api,
            "get_configured_document_source_provider",
            lambda: (_ for _ in ()).throw(RuntimeError("provider misconfigured")),
        )
        res_error = client.get(
            "/weaviate/documents/lookup-by-reference",
            params={"reference": "AGRKB:101000001310396"},
        )
        assert res_error.status_code == 503
        assert res_error.json() == {"detail": "Document source reference lookup is unavailable"}
