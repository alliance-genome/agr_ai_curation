"""Authorization regression tests for PDF viewer metadata and bytes."""

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from src.api import pdf_viewer
from src.models.sql.database import get_db


DOCUMENT_ID = UUID("22222222-2222-2222-2222-222222222222")


class _Result:
    def __init__(self, *, record=None, scalar=None, records=None):
        self._record = record
        self._scalar = scalar
        self._records = records or []

    def scalar_one_or_none(self):
        return self._record

    def scalar_one(self):
        return self._scalar

    def scalars(self):
        return self

    def all(self):
        return self._records


class _Db:
    def __init__(self, *results):
        self.results = list(results)
        self.statements = []
        self.commits = 0

    def execute(self, statement):
        self.statements.append(statement)
        return self.results.pop(0)

    def commit(self):
        self.commits += 1

    def refresh(self, _record):
        return None


def _record(
    *,
    owner_id=7,
    display_mode="local_pdf",
    file_path="owner/pdf/paper.pdf",
    status="ready",
):
    timestamp = datetime(2026, 7, 11, tzinfo=timezone.utc)
    return SimpleNamespace(
        id=DOCUMENT_ID,
        filename="paper.pdf",
        upload_timestamp=timestamp,
        last_accessed=timestamp,
        user_id=owner_id,
        document_kind="library",
        main_file_or_none=SimpleNamespace(
            page_count=None if display_mode == "text" else 3,
            file_size=512,
            file_hash="a" * 64,
            file_path=file_path,
            display_mode=display_mode,
            status=status,
        ),
    )


@pytest.fixture(autouse=True)
def _principal(monkeypatch):
    monkeypatch.setattr(pdf_viewer, "principal_from_claims", lambda claims: claims)
    monkeypatch.setattr(
        pdf_viewer,
        "provision_user",
        lambda _db, principal: SimpleNamespace(id=7, auth_sub=principal["sub"]),
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/pdf-viewer/documents",
        f"/api/pdf-viewer/documents/{DOCUMENT_ID}",
        f"/api/pdf-viewer/documents/{DOCUMENT_ID}/url",
        f"/api/pdf-viewer/documents/{DOCUMENT_ID}/content",
    ],
)
def test_pdf_viewer_document_routes_require_authentication(monkeypatch, path):
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    app = FastAPI()
    app.include_router(pdf_viewer.router)
    app.dependency_overrides[get_db] = lambda: _Db()

    response = TestClient(app).get(path)

    assert response.status_code == 401


def test_pdf_viewer_evidence_fuzzy_match_requires_authentication(monkeypatch):
    monkeypatch.setenv("DEV_MODE", "false")
    monkeypatch.delenv("AUTH_PROVIDER", raising=False)
    monkeypatch.delenv("TESTING_API_KEY", raising=False)
    app = FastAPI()
    app.include_router(pdf_viewer.router)

    def _matcher_must_not_run(*_args, **_kwargs):
        raise AssertionError("anonymous request reached the matcher")

    monkeypatch.setattr(pdf_viewer, "match_quote_to_pdf_pages", _matcher_must_not_run)

    response = TestClient(app).post(
        "/api/pdf-viewer/evidence/fuzzy-match",
        json={
            "quote": "short quote",
            "pages": [{"page_number": 1, "text": "page text with a short quote in it"}],
        },
    )

    assert response.status_code == 401


def test_list_is_scoped_to_authenticated_owner_at_query_boundary():
    own_record = _record()
    db = _Db(_Result(scalar=1), _Result(records=[own_record]))

    response = pdf_viewer.list_documents(
        limit=100,
        offset=0,
        db=db,
        user={"sub": "owner"},
    )

    assert response.total == 1
    assert [document.id for document in response.documents] == [DOCUMENT_ID]
    assert all("pdf_documents.user_id" in str(statement) for statement in db.statements)


@pytest.mark.parametrize("owner_id", [8, None])
@pytest.mark.parametrize(
    "operation",
    [
        pdf_viewer.get_document_detail,
        pdf_viewer.get_document_viewer_url,
        pdf_viewer.get_document_pdf_content,
    ],
)
def test_cross_user_and_legacy_unowned_documents_are_consistently_forbidden(
    owner_id,
    operation,
):
    db = _Db(_Result(record=_record(owner_id=owner_id)))

    with pytest.raises(HTTPException) as exc_info:
        operation(document_id=DOCUMENT_ID, db=db, user={"sub": "owner"})

    assert exc_info.value.status_code == 403


@pytest.mark.parametrize(
    "operation",
    [
        pdf_viewer.get_document_detail,
        pdf_viewer.get_document_viewer_url,
        pdf_viewer.get_document_pdf_content,
    ],
)
def test_missing_document_status_is_consistent(operation):
    db = _Db(_Result(record=None))

    with pytest.raises(HTTPException) as exc_info:
        operation(document_id=DOCUMENT_ID, db=db, user={"sub": "owner"})

    assert exc_info.value.status_code == 404


def test_owned_pdf_content_uses_validated_tenant_path(monkeypatch, tmp_path):
    pdf_path = tmp_path / "owner" / "pdf" / "paper.pdf"
    pdf_path.parent.mkdir(parents=True)
    pdf_path.write_bytes(b"%PDF-1.7\nowned")
    db = _Db(_Result(record=_record()))
    monkeypatch.setattr(pdf_viewer, "get_pdf_storage_path", lambda: tmp_path)

    response = pdf_viewer.get_document_pdf_content(
        document_id=DOCUMENT_ID,
        db=db,
        user={"sub": "owner"},
    )

    assert response.path == pdf_path
    assert response.media_type == "application/pdf"
    assert response.headers["content-disposition"].startswith("inline;")


def test_owned_pdf_content_uses_canonical_provisioned_storage_identity(
    monkeypatch,
    tmp_path,
):
    pdf_path = tmp_path / "canonical-owner" / "pdf" / "paper.pdf"
    pdf_path.parent.mkdir(parents=True)
    pdf_path.write_bytes(b"%PDF-1.7\nowned")
    db = _Db(_Result(record=_record(file_path="canonical-owner/pdf/paper.pdf")))
    monkeypatch.setattr(pdf_viewer, "get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(
        pdf_viewer,
        "provision_user",
        lambda _db, _principal: SimpleNamespace(id=7, auth_sub="canonical-owner"),
    )

    response = pdf_viewer.get_document_pdf_content(
        document_id=DOCUMENT_ID,
        db=db,
        user={"sub": "claims-owner"},
    )

    assert response.path == pdf_path


def test_text_document_never_exposes_pdf_bytes(monkeypatch):
    reports = []
    monkeypatch.setattr(
        pdf_viewer,
        "report_ready_artifact_failure",
        lambda *args, **kwargs: reports.append((args, kwargs)),
    )
    db = _Db(_Result(record=_record(display_mode="text")))

    with pytest.raises(HTTPException) as exc_info:
        pdf_viewer.get_document_pdf_content(
            document_id=DOCUMENT_ID,
            db=db,
            user={"sub": "owner"},
        )

    assert exc_info.value.status_code == 404
    assert reports == []


def test_main_pdf_outside_owner_storage_is_forbidden_without_reporting(monkeypatch, tmp_path):
    reports = []
    monkeypatch.setattr(pdf_viewer, "get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(
        pdf_viewer,
        "report_ready_artifact_failure",
        lambda *args, **kwargs: reports.append((args, kwargs)),
    )
    db = _Db(_Result(record=_record(file_path="other-owner/pdf/paper.pdf")))

    with pytest.raises(HTTPException) as exc_info:
        pdf_viewer.get_document_pdf_content(
            document_id=DOCUMENT_ID,
            db=db,
            user={"sub": "owner"},
        )

    assert exc_info.value.status_code == 403
    assert reports == []


def test_main_application_has_no_public_uploads_route():
    from main import app

    assert not any(getattr(route, "path", None) == "/uploads" for route in app.routes)


def _supplements_only_record(*, owner_id=7):
    from tests.pdf_document_test_support import new_supplements_only_paper

    timestamp = datetime(2026, 7, 11, tzinfo=timezone.utc)
    return new_supplements_only_paper(
        id=UUID("33333333-3333-3333-3333-333333333333"),
        user_id=owner_id,
        filename="supplements-only-paper",
        upload_timestamp=timestamp,
        last_accessed=timestamp,
        document_kind="library",
    )


def test_a_paper_without_a_main_file_is_listed_beside_other_papers():
    db = _Db(_Result(scalar=2), _Result(records=[_record(), _supplements_only_record()]))

    response = pdf_viewer.list_documents(limit=100, offset=0, db=db, user={"sub": "owner"})

    regular, supplements_only = response.documents
    assert regular.viewer_mode == "local_pdf" and regular.page_count == 3
    assert supplements_only.filename == "supplements-only-paper"
    assert (
        supplements_only.viewer_mode,
        supplements_only.viewer_url,
        supplements_only.page_count,
        supplements_only.file_size,
    ) == (None, None, None, None)


def test_a_paper_without_a_main_file_has_detail_and_url_but_no_pdf_bytes():
    record = _supplements_only_record()

    detail = pdf_viewer.get_document_detail(
        document_id=record.id, db=_Db(_Result(record=record)), user={"sub": "owner"}
    )
    url = pdf_viewer.get_document_viewer_url(
        document_id=record.id, db=_Db(_Result(record=record)), user={"sub": "owner"}
    )
    with pytest.raises(HTTPException) as exc_info:
        pdf_viewer.get_document_pdf_content(
            document_id=record.id, db=_Db(_Result(record=record)), user={"sub": "owner"}
        )

    assert (detail.viewer_mode, detail.viewer_url, detail.file_hash, detail.page_count) == (
        None, None, None, None,
    )
    assert (url.viewer_mode, url.viewer_url) == (None, None)
    assert exc_info.value.status_code == 404
