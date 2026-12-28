"""Unit tests for manual supplement upload options, upload routes, and background workers."""

from __future__ import annotations

import asyncio
import errno
import hashlib
import io
import logging
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import httpx
import openpyxl
import pytest
from fastapi import BackgroundTasks, FastAPI, HTTPException, UploadFile
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from sqlalchemy.exc import SQLAlchemyError

from src.api import documents as documents_api
from src.lib.config import groups_loader
from src.lib.document_files import supplement_upload as upload_mod
from src.lib.document_sources import access, supplement_add
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_assessment import FileCheckLimits
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceUnavailable,
    DocumentSourceUploadRejected,
    ProviderBearerKind,
    SourceAccessPolicy,
    SourceAccessScope,
    SourceArtifact,
    SourceArtifactFormat,
    SourceArtifactRole,
    SourceArtifactStatus,
    SourceConversionFileStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
    SourceSupplementUploadResult,
    SupplementFileCategory,
)
from src.lib.observability.runtime import report_runtime_exception
from src.schemas.pdf_jobs import PdfJobResponse
from src.schemas.viewer_files import ViewerFileRef

# This API test also runs independently of the document-source provider suite.
ALLIANCE_PACKAGE_SRC = Path(__file__).resolve().parents[4] / "packages/alliance/python/src"
if str(ALLIANCE_PACKAGE_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PACKAGE_SRC))

from agr_ai_curation_alliance.document_sources.abc_literature import (  # noqa: E402
    ABCLiteratureDocumentSourceProvider,
)
from agr_ai_curation_alliance.literature.client import (  # noqa: E402
    ABCLiteratureClient,
    ABCLiteratureClientConfig,
    ABCLiteratureHTTPError,
)


def _make_xlsx_bytes() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Data"
    ws.append(["Identifier", "Score"])
    ws.append(["ITEM_1", 95])
    ws.append(["ITEM_2", 88])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def _make_pdf_bytes(pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _fake_limits() -> FileCheckLimits:
    return FileCheckLimits(
        max_bytes=1_000_000,
        few_characters_below=10,
        row_token_limit=8000,
        count_tokens=lambda text: len(text.split()),
        token_encoding="test",
    )


def _fake_job(document_id: UUID, *, job_id: UUID | None = None) -> PdfJobResponse:
    now = datetime.now(timezone.utc)
    return PdfJobResponse(
        job_id=str(job_id or uuid4()),
        document_id=str(document_id),
        user_id=7,
        filename="paper.pdf",
        status="pending",
        current_stage="pending",
        progress_percentage=0,
        message="Queued for background processing",
        cancel_requested=False,
        metadata={"job_kind": "supplement_add"},
        created_at=now,
        updated_at=now,
    )


def _build_test_client(monkeypatch, *, groups: tuple[str, ...] = ()) -> TestClient:
    app = FastAPI()
    app.include_router(documents_api.router, prefix="/api")

    async def _provision(_principal: Any):
        return SimpleNamespace(id=7, auth_sub="user-sub-7")

    monkeypatch.setattr(documents_api, "provision_user_async", _provision)
    app.dependency_overrides[documents_api.get_auth_dependency().dependency] = lambda: {
        "sub": "user-sub-7",
        "email": "curator@example.org",
        "groups": groups,
    }
    return TestClient(app)


def _snapshot(
    *,
    status: str = "completed",
    live_file_count: int = 1,
    reference_curie: str | None = "REF:1001",
    reference_source: str | None = "imported",
    reference_provider: str | None = "example_literature",
    live_provider_file_ids: frozenset[str] = frozenset(),
    removed_provider_file_ids: frozenset[str] = frozenset(),
    has_active_job: bool = False,
) -> upload_mod._PaperUploadSnapshot:
    return upload_mod._PaperUploadSnapshot(
        status=status,
        filename="paper.pdf",
        live_file_count=live_file_count,
        ready_text_bytes=1000,
        reference_curie=reference_curie,
        reference_source=reference_source,
        reference_provider=reference_provider,
        live_provider_file_ids=live_provider_file_ids,
        removed_provider_file_ids=removed_provider_file_ids,
        has_active_job=has_active_job,
    )


class _FakeUploadProvider:
    provider_id = "example_literature"

    def __init__(
        self,
        *,
        upload_error: Exception | None = None,
        convertible_exts: frozenset[str] = frozenset({"pdf", "xlsx", "docx"}),
        returned_artifact_id: str = "48001",
    ) -> None:
        self.upload_error = upload_error
        self.convertible_exts = convertible_exts
        self.returned_artifact_id = returned_artifact_id
        self.upload_calls: list[dict[str, Any]] = []
        self.closed = False

    def will_convert_uploaded_supplement(self, file_extension: str) -> bool:
        return file_extension.strip().lower().lstrip(".") in self.convertible_exts

    def supplement_file_category(self, artifact: SourceArtifact) -> SupplementFileCategory | None:
        ext = str(artifact.metadata.get("file_extension") or "").lower()
        if ext in self.convertible_exts:
            return SupplementFileCategory.CONVERTIBLE
        return SupplementFileCategory.UNSUPPORTED_TYPE

    async def upload_supplement_artifact(self, **kwargs: Any) -> SourceSupplementUploadResult:
        self.upload_calls.append(kwargs)
        if self.upload_error is not None:
            raise self.upload_error
        ext = str(kwargs["file_extension"]).lower()
        return SourceSupplementUploadResult(
            provider=self.provider_id,
            reference_curie=kwargs["reference_curie"],
            group_id=kwargs["group_id"],
            will_provider_convert=self.will_convert_uploaded_supplement(ext),
            artifact=SourceArtifact(
                provider=self.provider_id,
                artifact_id=self.returned_artifact_id,
                role=(
                    SourceArtifactRole.SOURCE_PDF
                    if ext == "pdf"
                    else SourceArtifactRole.SOURCE_SUPPLEMENT
                ),
                artifact_format=(
                    SourceArtifactFormat.PDF if ext == "pdf" else SourceArtifactFormat.UNKNOWN
                ),
                status=SourceArtifactStatus.AVAILABLE,
                reference_curie=kwargs["reference_curie"],
                display_name=kwargs["display_name"],
                md5sum="a" * 32,
                access_policy=SourceAccessPolicy(
                    scope=SourceAccessScope.RESTRICTED,
                    group_ids=(kwargs["group_id"],),
                ),
                metadata={
                    "file_class": "supplement",
                    "file_extension": ext,
                    "file_publication_status": "final",
                },
            ),
        )

    async def aclose(self) -> None:
        self.closed = True


def _patch_provider_env(monkeypatch, *, supported: bool = True, enabled: bool = True) -> None:
    monkeypatch.setattr(upload_mod, "external_document_source_import_enabled", lambda: enabled)
    monkeypatch.setattr(upload_mod, "get_document_source_provider", lambda: "example_literature")
    monkeypatch.setattr(
        upload_mod,
        "get_document_source_provider_capabilities",
        lambda _pid: {"supplement_upload": supported},
    )
    monkeypatch.setattr(
        upload_mod,
        "get_document_source_provider_metadata",
        lambda _pid: {"short_label": "ExampleLit", "display_label": "Example Literature"},
    )


@pytest.fixture
def upload_groups(tmp_path):
    groups_path = tmp_path / "groups.yaml"
    groups_path.write_text(
        "identity_provider: {type: oidc, group_claim: groups}\n"
        "groups:\n"
        "  ORG_A: {provider_groups: [org-a-curators]}\n"
        "  ORG_B: {provider_groups: [org-b-curators]}\n",
        encoding="utf-8",
    )
    groups_loader.load_groups(groups_path, force_reload=True)
    yield
    groups_loader.reset_cache()


def test_upload_options_endpoint_reflects_reference_link_groups_and_token(monkeypatch, upload_groups) -> None:
    monkeypatch.setenv("DEV_MODE", "false")
    client = _build_test_client(monkeypatch, groups=("org-a-curators",))
    client.cookies.set("auth_token", "curator-jwt")
    doc_id = uuid4()
    _patch_provider_env(monkeypatch)

    # 1. Curator-linked paper with sole active group & curator token -> default_checked=True.
    monkeypatch.setattr(
        upload_mod,
        "_load_paper_upload_snapshot",
        lambda *_a, **_kw: _snapshot(
            reference_curie="REF:2002",
            reference_source="curator_link",
            reference_provider="example_literature",
        ),
    )

    resp = client.get(f"/api/weaviate/documents/{doc_id}/files/upload-options")
    assert resp.status_code == 200
    body = resp.json()
    assert body["can_upload"] is True
    assert body["provider_upload"]["available"] is True
    assert body["provider_upload"]["default_checked"] is True
    assert body["provider_upload"]["default_group"] == "ORG_A"
    assert body["provider_upload"]["reference_curie"] == "REF:2002"
    assert body["provider_upload"]["reference_source"] == "curator_link"
    assert ".xlsx" in body["allowed_extensions"]
    assert ".xls" in body["rejected_legacy_extensions"]

    # 2. Paper without reference link -> can_upload=True locally, provider_upload unavailable.
    monkeypatch.setattr(
        upload_mod,
        "_load_paper_upload_snapshot",
        lambda *_a, **_kw: _snapshot(reference_curie=None, reference_source=None, reference_provider=None),
    )
    resp_unlinked = client.get(f"/api/weaviate/documents/{doc_id}/files/upload-options")
    assert resp_unlinked.status_code == 200
    assert resp_unlinked.json()["can_upload"] is True
    assert resp_unlinked.json()["provider_upload"]["available"] is False
    assert resp_unlinked.json()["provider_upload"]["unavailable_reason"] == "no_reference_link"

    # 3. Multiple active groups -> available=True, default_group=None, default_checked=False.
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())

    multi_client = _build_test_client(monkeypatch, groups=("org-a-curators", "org-b-curators"))
    multi_client.cookies.set("auth_token", "curator-jwt")
    resp_multi = multi_client.get(f"/api/weaviate/documents/{doc_id}/files/upload-options")
    assert resp_multi.status_code == 200
    assert resp_multi.json()["provider_upload"]["available"] is True
    assert resp_multi.json()["provider_upload"]["default_group"] is None
    assert resp_multi.json()["provider_upload"]["default_checked"] is False
    assert resp_multi.json()["provider_upload"]["eligible_groups"] == ["ORG_A", "ORG_B"]


def test_upload_endpoint_rejects_legacy_xls_doc_ownership_and_incomplete_paper(monkeypatch) -> None:
    client = _build_test_client(monkeypatch)
    doc_id = uuid4()

    # Legacy .xls on a completed owned paper -> 422 with exact code.
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    resp_xls = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("OldTable.xls", b"legacy", "application/vnd.ms-excel")},
    )
    assert resp_xls.status_code == 422
    assert resp_xls.json()["detail"]["code"] == "legacy_format_unsupported"
    assert ".xlsx, .docx, or .pdf" in resp_xls.json()["detail"]["message"]

    # Ownership error -> 404 propagated cleanly BEFORE reading upload bytes.
    def _not_found(*_a, **_kw):
        raise HTTPException(status_code=404, detail="Document not found")

    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", _not_found)
    resp_404 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Notes.txt", b"hello world", "text/plain")},
    )
    assert resp_404.status_code == 404

    # Incomplete paper -> 409 paper_not_completed.
    monkeypatch.setattr(
        upload_mod,
        "_load_paper_upload_snapshot",
        lambda *_a, **_kw: _snapshot(status="processing"),
    )
    resp_409 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Notes.txt", b"hello world", "text/plain")},
    )
    assert resp_409.status_code == 409
    assert resp_409.json()["detail"]["code"] == "paper_not_completed"


@pytest.mark.asyncio
async def test_upload_checks_ownership_and_readiness_before_reading_upload_bytes(monkeypatch) -> None:
    doc_id = uuid4()
    read_called = False

    class _FailIfReadUpload:
        filename = "Table_S1.xlsx"

        async def read(self, _size: int = -1) -> bytes:
            nonlocal read_called
            read_called = True
            raise AssertionError("file.read() must not run before ownership/readiness checks")

    monkeypatch.setattr(
        upload_mod,
        "_load_paper_upload_snapshot",
        lambda *_a, **_kw: _snapshot(status="processing"),
    )
    with pytest.raises(upload_mod.ManualSupplementUploadError) as exc_info:
        await upload_mod.upload_manual_supplement(
            document_id=doc_id,
            owner_user_id=7,
            owner_subject="user-sub-7",
            file=_FailIfReadUpload(),  # type: ignore[arg-type]
            save_to_provider=False,
            group_id=None,
            context=DocumentSourceRequestContext((), (), ProviderBearerKind.CURATOR, None),
            background_tasks=BackgroundTasks(),
        )
    assert exc_info.value.code == "paper_not_completed"
    assert read_called is False


@pytest.fixture
def login_free_upload_client(monkeypatch, upload_groups):
    monkeypatch.setenv("DEV_MODE", "true")
    monkeypatch.setattr("src.config._ec2_detection_cache", False)
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_ENABLED", "true")
    monkeypatch.setenv("DOCUMENT_SOURCE_PROVIDER", "example_literature")
    monkeypatch.setenv("DEV_USER_GROUPS", "ORG_A")
    _patch_provider_env(monkeypatch)
    reader = AsyncMock(side_effect=AssertionError("Unexpected machine-reader credential lookup"))
    monkeypatch.setattr(access, "get_development_reader_credentials", reader)
    client = _build_test_client(monkeypatch)
    client.app.dependency_overrides.clear()
    # Login-free development does not authenticate a leftover browser cookie.
    client.cookies.set("auth_token", "stale-browser-cookie")
    yield client
    reader.assert_not_called()


def test_login_free_upload_options_and_provider_write_require_curator(monkeypatch, login_free_upload_client):
    client = login_free_upload_client
    files_url = f"/api/weaviate/documents/{uuid4()}/files"
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())

    options = client.get(f"{files_url}/upload-options")
    assert options.status_code == 200
    assert options.json()["can_upload"] is True
    provider = options.json()["provider_upload"]
    assert provider["eligible_groups"] == ["ORG_A"]
    assert provider["available"] is False
    assert provider["unavailable_reason"] == "curator_token_unavailable"

    refused = client.post(
        f"{files_url}/upload",
        files={"file": ("counts.csv", b"id,count\n1,1\n", "text/csv")},
        data={"save_to_provider": "true", "group_id": "ORG_A"},
    )
    assert refused.status_code == 401
    assert refused.json()["detail"]["code"] == "document_source_curator_token_unavailable"


def test_login_free_upload_endpoint_local_xlsx_returns_201_ready_and_local_pdf_returns_202(
    monkeypatch, tmp_path, login_free_upload_client
) -> None:
    client = login_free_upload_client
    doc_id = uuid4()
    file_id = uuid4()

    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(upload_mod, "get_connection", lambda **_kw: object())

    async def _fake_commit(**kwargs: Any):
        assert kwargs["provider_upload"] is None
        assert kwargs["name"].extension == "xlsx"
        return (
            ViewerFileRef(
                file_id=file_id,
                role="supplement",
                display_name="Table_S1.xlsx",
                display_mode="text",
                status="ready",
                tab_order=1,
                page_count=None,
                content_url=None,
                download_url=f"/api/weaviate/documents/{doc_id}/files/{file_id}/download",
                text_url=f"/api/pdf-viewer/documents/{doc_id}/files/{file_id}/text",
            ),
            (),
        )

    monkeypatch.setattr(upload_mod, "_commit_text_supplement_sync", _fake_commit)
    resp_xlsx = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", _make_xlsx_bytes(), "application/octet-stream")},
        data={"save_to_provider": "false"},
    )
    assert resp_xlsx.status_code == 201
    payload = resp_xlsx.json()
    assert payload["status"] == "ready"
    assert payload["saved_to_provider"] is False
    assert payload["conversion_source"] == "local_markdown"
    assert payload["file"]["file_id"] == str(file_id)
    assert payload["file"]["page_count"] is None

    # Local PDF -> 202 processing + dispatches background job.
    scheduled: list[Any] = []
    monkeypatch.setattr(upload_mod, "_spool_directory", lambda: tmp_path)
    monkeypatch.setattr(
        upload_mod,
        "_start_manual_supplement_job",
        lambda **_kw: _fake_job(doc_id),
    )
    monkeypatch.setattr(
        upload_mod,
        "add_observed_background_task",
        lambda _bg, fn, req, **_kw: scheduled.append((fn, req)),
    )
    resp_pdf = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Figure_S1.pdf", _make_pdf_bytes(2), "application/pdf")},
        data={"save_to_provider": "false"},
    )
    assert resp_pdf.status_code == 202
    pdf_body = resp_pdf.json()
    assert pdf_body["status"] == "processing"
    assert pdf_body["conversion_source"] == "local_pdfx"
    assert pdf_body["job_id"] is not None
    assert len(scheduled) == 1
    assert scheduled[0][0] is upload_mod.run_local_pdf_supplement_job
    assert scheduled[0][1].page_count == 2


def test_upload_endpoint_save_to_provider_handles_422_401_convertible_and_raw_formats(
    monkeypatch, tmp_path, upload_groups
) -> None:
    monkeypatch.setenv("DEV_MODE", "false")
    client = _build_test_client(monkeypatch, groups=("org-a-curators",))
    client.cookies.set("auth_token", "curator-jwt")
    doc_id = uuid4()
    _patch_provider_env(monkeypatch)
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(upload_mod, "_spool_directory", lambda: tmp_path)

    unauthorized = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("counts.csv", b"id,count\n1,1\n", "text/csv")},
        data={"save_to_provider": "true", "group_id": "ORG_B"},
    )
    assert unauthorized.status_code == 403
    assert unauthorized.json()["detail"]["code"] == "unauthorized_group"
    started_jobs: list[dict[str, Any]] = []
    failed_jobs: list[dict[str, Any]] = []
    updated_jobs: list[dict[str, Any]] = []

    def _start_job(**kwargs: Any) -> PdfJobResponse:
        started_jobs.append(kwargs)
        return _fake_job(doc_id)

    monkeypatch.setattr(upload_mod, "_start_manual_supplement_job", _start_job)
    monkeypatch.setattr(
        upload_mod.pdf_job_service,
        "mark_failed",
        lambda **kwargs: failed_jobs.append(kwargs),
    )
    monkeypatch.setattr(
        upload_mod.pdf_job_service,
        "update_progress",
        lambda **kwargs: (updated_jobs.append(kwargs) or _fake_job(doc_id, job_id=kwargs["job_id"])),
    )

    # 1. Upstream HTTP 422 -> reserves job first, marks job failed, returns 422 with can_retry_local_only=True.
    rejected_provider = _FakeUploadProvider(
        upload_error=DocumentSourceUploadRejected(
            "Upstream rejected upload for this paper.",
            status_code=422,
            can_retry_local_only=True,
        )
    )
    monkeypatch.setattr(upload_mod, "get_configured_document_source_provider", lambda: rejected_provider)
    resp_422 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", _make_xlsx_bytes(), "application/octet-stream")},
        data={"save_to_provider": "true"},
    )
    assert resp_422.status_code == 422
    detail = resp_422.json()["detail"]
    assert detail["code"] == "provider_upload_rejected"
    assert detail["can_retry_local_only"] is True
    assert detail["provider_status_code"] == 422
    assert rejected_provider.closed is True
    assert len(started_jobs) == 1
    assert started_jobs[0]["expected_reference_curie"] == "REF:1001"
    assert len(failed_jobs) == 1
    assert failed_jobs[0]["reconcile_document"] is False

    # 2. Upstream HTTP 401 -> reserves job first, marks job failed, returns 401 login_expired.
    expired_provider = _FakeUploadProvider(upload_error=DocumentSourceLoginExpired("expired"))
    monkeypatch.setattr(upload_mod, "get_configured_document_source_provider", lambda: expired_provider)
    resp_401 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", _make_xlsx_bytes(), "application/octet-stream")},
        data={"save_to_provider": "true"},
    )
    assert resp_401.status_code == 401
    assert resp_401.json()["detail"]["code"] == "login_expired"
    assert len(failed_jobs) == 2

    # 3. Upstream 201 for provider-convertible .xlsx -> 202 + provider conversion background task.
    ok_provider = _FakeUploadProvider(returned_artifact_id="77001")
    scheduled: list[Any] = []
    monkeypatch.setattr(upload_mod, "get_configured_document_source_provider", lambda: ok_provider)
    monkeypatch.setattr(
        upload_mod,
        "add_observed_background_task",
        lambda _bg, fn, req, **_kw: scheduled.append((fn, req)),
    )
    original_upload = _make_xlsx_bytes()
    resp_202 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", original_upload, "application/octet-stream")},
        data={"save_to_provider": "true"},
    )
    assert resp_202.status_code == 202
    body_202 = resp_202.json()
    assert body_202["saved_to_provider"] is True
    assert body_202["provider_file_id"] == "77001"
    assert body_202["conversion_source"] == "provider_conversion"
    assert len(scheduled) == 1
    assert scheduled[0][0] is upload_mod.run_provider_uploaded_supplement_job
    assert scheduled[0][1].provider_file_id == "77001"
    assert scheduled[0][1].context.curator_token == "curator-jwt"
    assert scheduled[0][1].context.authorized_group_ids == ("ORG_A",)
    original_md5 = hashlib.md5(original_upload).hexdigest()
    assert scheduled[0][1].uploaded_md5 == original_md5
    assert updated_jobs[-1]["metadata"]["uploaded_supplement"]["uploaded_md5"] == original_md5

    # 4. Upstream 201 for non-provider-converted .csv -> 201 ready locally WITH provider provenance!
    csv_provider = _FakeUploadProvider(returned_artifact_id="77002")
    file_id = uuid4()
    captured_commit: list[dict[str, Any]] = []

    async def _commit_csv(**kwargs: Any):
        captured_commit.append(kwargs)
        return (
            ViewerFileRef(
                file_id=file_id,
                role="supplement",
                display_name="Counts.csv",
                display_mode="text",
                status="ready",
                tab_order=1,
                page_count=None,
                content_url=None,
                download_url=f"/api/weaviate/documents/{doc_id}/files/{file_id}/download",
                text_url=f"/api/pdf-viewer/documents/{doc_id}/files/{file_id}/text",
            ),
            (),
        )

    monkeypatch.setattr(upload_mod, "get_configured_document_source_provider", lambda: csv_provider)
    monkeypatch.setattr(upload_mod, "_commit_text_supplement_sync", _commit_csv)
    monkeypatch.setattr(upload_mod, "get_connection", lambda **_kw: object())
    resp_csv = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Counts.csv", b"ID,Val\n1,10\n2,20\n", "text/csv")},
        data={"save_to_provider": "true", "group_id": "ORG_A"},
    )
    assert resp_csv.status_code == 201
    csv_body = resp_csv.json()
    assert csv_body["status"] == "ready"
    assert csv_body["saved_to_provider"] is True
    assert csv_body["provider_file_id"] == "77002"
    assert csv_body["conversion_source"] == "local_markdown"
    assert captured_commit[0]["provider_upload"].artifact.artifact_id == "77002"
    assert captured_commit[0]["reserved_job"] is not None
    assert captured_commit[0]["pre_prepared"] is not None
    assert started_jobs[-1]["additional_text_bytes"] == captured_commit[0]["pre_prepared"].prepared.text_bytes

    # 5. Raw non-convertible file exceeding paper_text_limit is refused BEFORE calling provider!
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "1005")
    never_called_provider = _FakeUploadProvider(returned_artifact_id="77003")
    monkeypatch.setattr(
        upload_mod, "get_configured_document_source_provider", lambda: never_called_provider
    )
    resp_text_limit = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Big.csv", b"ID,Val\n1,100000\n2,200000\n", "text/csv")},
        data={"save_to_provider": "true", "group_id": "ORG_A"},
    )
    assert resp_text_limit.status_code == 422
    assert resp_text_limit.json()["detail"]["code"] == "paper_text_limit"
    assert never_called_provider.upload_calls == []


@pytest.fixture
def provider_upload(monkeypatch, tmp_path):
    doc_id = uuid4()
    file_id = uuid4()
    job_id = uuid4()
    monkeypatch.setattr(
        "src.lib.observability.cost_context.execution_context",
        lambda **_: {"activity": "background", "run_id": str(job_id)},
    )

    converted_md = b"# Table_S1\n\n## Sheet1\n\n| ColA | ColB |\n| --- | --- |\n| X | 1 |\n"
    source_artifact = SourceArtifact(
        provider="example_literature",
        artifact_id="88001",
        role=SourceArtifactRole.SOURCE_SUPPLEMENT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1",
        md5sum="b" * 32,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "supplement", "file_extension": "xlsx", "file_publication_status": "final"},
    )
    converted_artifact = SourceArtifact(
        provider="example_literature",
        artifact_id="88002",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1_merged",
        parent_artifact_id="88001",
        md5sum=hashlib.md5(converted_md).hexdigest(),
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={
            "file_class": "converted_merged_supplement",
            "file_extension": "md",
            "file_publication_status": "final",
        },
    )

    class _ConversionProvider:
        provider_id = "example_literature"

        def __init__(self) -> None:
            self.expected_token = "curator-jwt"
            self.request_status = SourceConversionStatus.RUNNING
            self.status = SourceConversionStatus.RUNNING
            self.publish_on_read = 1
            self.conversion_requests: list[str] = []
            self.status_calls = 0
            self.list_calls = 0
            self.closed = False

        async def request_conversion(self, reference: Any, *, wait: bool = False, request_bearer_token: str | None = None):
            assert wait is False
            assert request_bearer_token == self.expected_token
            self.conversion_requests.append(str(reference))
            return SourceConversionResult(
                provider=self.provider_id,
                status=self.request_status,
                reference_curie="REF:101",
                job_id="conv-1",
            )

        async def check_conversion_status(self, reference, *, request_bearer_token=None):
            assert request_bearer_token == self.expected_token
            assert reference.reference_curie == "REF:101"
            self.status_calls += 1
            if isinstance(self.status, DocumentSourceUnavailable):
                raise self.status
            return SourceConversionResult(provider=self.provider_id, status=self.status)

        async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
            return SourceReference(provider=self.provider_id, reference_id="101", reference_curie=identifier)

        async def list_artifacts(self, _ref: Any, *, request_bearer_token: str | None = None):
            self.list_calls += 1
            if self.publish_on_read is None or self.list_calls < self.publish_on_read:
                return [source_artifact]
            return [source_artifact, converted_artifact]

        def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
            return artifact.role is SourceArtifactRole.CONVERTED_TEXT

        def supplement_text_artifact_sort_key(self, _artifact: SourceArtifact) -> tuple[int, ...]:
            return (0,)

        def converted_text_has_single_title(self, _original: SourceArtifact) -> bool:
            return True

        def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
            return str(original.metadata.get("file_extension") or "").strip().lower() in {"xlsx", "xlsm"}

        def validate_markdown(self, _markdown: str) -> tuple[str, ...]:
            return ()

        def conversion_file_statuses(self, _result: SourceConversionResult) -> dict[str, SourceConversionFileStatus]:
            return {"88001": SourceConversionFileStatus.FAILED} if _result.status is SourceConversionStatus.FAILED else {}

        async def download_artifact(self, artifact_id: str, *, request_bearer_token: str | None = None, max_bytes: int | None = None) -> bytes:
            assert artifact_id == "88002"
            return converted_md

        async def aclose(self) -> None:
            self.closed = True

    failures = []
    reports = []
    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "1")
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", lambda exc, **kw: reports.append((exc, kw)))
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_failed", lambda **kwargs: failures.append(kwargs))
    provider = _ConversionProvider()
    inserted_rows: list[Any] = []
    marked_ready: list[dict[UUID, int]] = []
    stored_pieces: list[Any] = []
    after_add_calls: list[UUID] = []

    monkeypatch.setattr(upload_mod, "get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr("src.config.get_pdf_storage_path", lambda: tmp_path)
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    monkeypatch.setattr(upload_mod, "_load_failed_supplement_leftovers", lambda *_a, **_kw: ())
    monkeypatch.setattr(
        upload_mod,
        "_insert_supplement_row_atomic",
        lambda **kwargs: inserted_rows.append(kwargs["row"]),
    )

    async def _fake_store_pieces(prepared: Any, **_kw):
        stored_pieces.append(prepared)
        return (10, 10 + len(prepared.chunks) - 1)

    monkeypatch.setattr(upload_mod, "store_file_pieces", _fake_store_pieces)
    monkeypatch.setattr(
        upload_mod,
        "mark_files_ready",
        lambda sizes, **_kw: marked_ready.append(dict(sizes)),
    )

    async def _fake_after_add(doc_uuid: UUID, *_a):
        after_add_calls.append(doc_uuid)

    monkeypatch.setattr(upload_mod, "_after_add", _fake_after_add)

    async def _noop_sleep(_seconds: float) -> None:
        return None

    request = upload_mod.ProviderUploadedSupplementJobRequest(
        job_id=job_id,
        document_id=doc_id,
        file_id=file_id,
        user_id="user-sub-7",
        owner_user_id=7,
        display_name="Table_S1.xlsx",
        file_extension="xlsx",
        reference_curie="REF:101",
        provider_file_id="88001",
        uploaded_md5="b" * 32,
        context=DocumentSourceRequestContext(
            ("org-a-curators",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
        ),
    )

    async def run(*, resuming=True, job_request=request, sleep=_noop_sleep, job_provider=provider, **kwargs):
        await upload_mod.run_provider_uploaded_supplement_job(
            job_request, resume_attempt="second-attempt" if resuming else None,
            provider_factory=lambda: job_provider, weaviate_client_factory=lambda: object(),
            sleep=sleep, **kwargs,
        )

    return SimpleNamespace(
        run=run, provider=provider, request=request, inserted_rows=inserted_rows,
        failures=failures, reports=reports, stored_pieces=stored_pieces,
        marked_ready=marked_ready, after_add_calls=after_add_calls,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "published", "reason"), [
    (SourceConversionStatus.RUNNING, True, None),
    (SourceConversionStatus.UNKNOWN, True, None),
    (SourceConversionStatus.NOT_CONVERTED, True, None),
    (SourceConversionStatus.NOT_CONVERTED, False, "provider_not_converted"),
    (SourceConversionStatus.FAILED, False, "provider_conversion_failed"),
    (DocumentSourceUnavailable("private-token-and-filename"), False, "source_unavailable"),
    (DocumentSourceUnavailable("private-token-and-filename"), True, None),
])
@pytest.mark.parametrize("resuming", [False, True])
async def test_run_provider_uploaded_supplement_job_submits_once_and_confirms_status(
    provider_upload, status, published, reason, resuming
) -> None:
    provider = provider_upload.provider
    provider.status = status
    provider.publish_on_read = (1 if resuming else 2) if published else None
    await provider_upload.run(resuming=resuming)
    confirmed = resuming and not published and status in (SourceConversionStatus.FAILED, SourceConversionStatus.NOT_CONVERTED)
    assert provider.conversion_requests == ([] if resuming else ["REF:101"])
    assert provider.status_calls == (2 if confirmed else 1)
    assert provider.closed is True
    assert provider.list_calls == (provider.status_calls if resuming else 2)
    if isinstance(status, DocumentSourceUnavailable) and not published:
        assert [kw["operation"] for _, kw in provider_upload.reports] == ["manual_supplement_conversion_poll_unavailable"]
        assert "private-token-and-filename" not in repr(provider_upload.reports)
    else:
        assert not provider_upload.reports
    if reason:
        assert [failure["metadata"]["error_code"] for failure in provider_upload.failures] == [reason]
        assert not provider_upload.inserted_rows
        return
    assert not provider_upload.failures
    assert len(provider_upload.inserted_rows) == 1
    row = provider_upload.inserted_rows[0]
    assert row.source_provider_source_file_id == "88001"
    assert row.source_provider_converted_artifact_id == "88002"
    assert row.source_file_extension == "xlsx"
    assert row.display_mode == "text"
    assert row.page_count is None
    assert len(provider_upload.stored_pieces) == 1
    assert all(el["metadata"]["page_number"] is None for el in provider_upload.stored_pieces[0].elements)
    assert len(provider_upload.marked_ready) == 1
    assert provider_upload.request.file_id in provider_upload.marked_ready[0]
    assert provider_upload.after_add_calls == [provider_upload.request.document_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403, 422, 503])
async def test_initial_conversion_http_failure_is_submitted_once(provider_upload, monkeypatch, status):
    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    respond = Mock(return_value=httpx.Response(status, text="private response content"))
    pause = Mock()
    monkeypatch.setattr(upload_mod.pdf_job_service, "pause_supplement_wait", pause)
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report_runtime_exception)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        provider = ABCLiteratureDocumentSourceProvider(ABCLiteratureClient(
            ABCLiteratureClientConfig(base_url="https://private.example"), http_client=http,
        ))
        with _capture_sentry_events(monkeypatch, "/private/upload/request") as events:
            await provider_upload.run(resuming=False, job_provider=provider)

    respond.assert_called_once()
    request = respond.call_args.args[0]
    assert request.url.path.endswith("/conversion_request/REF:101")
    assert "dry_run" not in request.url.params
    assert not provider_upload.marked_ready
    if status == 401:
        pause.assert_called_once_with(job_id=provider_upload.request.job_id, reason="auth_expired")
        assert not provider_upload.failures
    else:
        pause.assert_not_called()
        assert [f["metadata"]["error_code"] for f in provider_upload.failures] == ["source_unavailable"]
    if status == 503:
        (event,) = events
        assert event["tags"]["phase"] == "conversion_request"
        assert event["tags"]["runtime_component"] == "document_files"
        assert event["tags"]["operation"] == "manual_supplement_provider_unavailable"
        assert event["fingerprint"] == ["manual_supplement_provider_unavailable"]
        assert event["level"] == "warning"
        assert len(event["exception"]["values"]) == 1
        assert "request" not in event
        for sensitive in ("private.example", "private response content", "REF:101", "curator-jwt",
                          "/private/upload/request", provider_upload.request.display_name):
            assert sensitive not in repr(event)
    else:
        assert not events


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "phase", "reason"), [
    ("resolve_reference", "reference_lookup", "source_unavailable"),
    ("check_conversion_status", "conversion_status", "source_unavailable"),
    ("list_artifacts", "artifact_listing", "source_unavailable"),
    ("download_artifact", "converted_text_download", "source_unavailable"),
    ("download_provider_file", "converted_text_download", "source_download_failed"),
])
async def test_terminal_provider_outage_reports_phase(provider_upload, monkeypatch, method, phase, reason):
    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    private = "https://private.example/paper.pdf?token=fake-secret"
    provider = provider_upload.provider
    if method == "check_conversion_status":
        provider.publish_on_read = None
    target = upload_mod if method == "download_provider_file" else provider
    monkeypatch.setattr(target, method, AsyncMock(side_effect=DocumentSourceUnavailable(private)))

    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report_runtime_exception)
    with _capture_sentry_events(monkeypatch, "/private/upload/request") as events:
        await provider_upload.run()

    assert [f["metadata"]["error_code"] for f in provider_upload.failures] == [reason]
    assert not provider_upload.marked_ready
    (event,) = events
    assert event["tags"]["runtime_component"] == "document_files"
    assert event["level"] == "warning"
    operation = (
        "manual_supplement_provider_unavailable" if phase == "converted_text_download"
        else "manual_supplement_conversion_poll_unavailable"
    )
    assert event["tags"]["operation"] == operation
    assert event["fingerprint"] == [operation]
    assert event["tags"]["phase"] == phase
    assert len(event["exception"]["values"]) == 1
    assert "request" not in event
    for sensitive in ("private.example", "paper.pdf", "fake-secret", "/private/upload/request",
                      provider_upload.request.display_name, provider.expected_token):
        assert sensitive not in repr(event)


@pytest.mark.asyncio
async def test_conversion_outage_with_failing_reporter_preserves_reason(provider_upload, monkeypatch):
    report = Mock(side_effect=RuntimeError("reporting unavailable"))
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    monkeypatch.setattr(provider_upload.provider, "request_conversion", AsyncMock(side_effect=DocumentSourceUnavailable()))

    await provider_upload.run(resuming=False)

    report.assert_called_once()
    (failure,) = provider_upload.failures
    assert failure["metadata"]["error_code"] == "source_unavailable"
    assert failure["metadata"]["supplements"][0]["reason_code"] == "source_unavailable"
    assert not provider_upload.marked_ready


@pytest.fixture
def poll_clock(monkeypatch):
    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "3")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "5")
    now = 0

    async def advance(seconds):
        nonlocal now
        now += seconds

    return SimpleNamespace(clock=lambda: now, sleep=advance)


def _fail_poll_reporting(monkeypatch, provider_upload):
    def report(exc, **event):
        provider_upload.reports.append((exc, event))
        raise RuntimeError("private reporter failure")

    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)


@pytest.mark.asyncio
@pytest.mark.parametrize(("listing_error", "listing_seconds", "reporter_fails", "expected_phase"), [
    pytest.param(None, 0, False, None, id="recovered"),
    pytest.param(None, 0, False, "conversion_status", id="status-outage"),
    pytest.param(None, 0, True, "conversion_status", id="reporter-fails"),
    pytest.param(DocumentSourceError, 0, False, "conversion_status", id="listing-error-before-sleep"),
    pytest.param(DocumentSourceError, 2, True, "conversion_status", id="listing-error-at-deadline"),
    pytest.param(DocumentSourceUnavailable, 0, False, "artifact_listing", id="newer-listing-outage"),
])
async def test_poll_retry_expiry_preserves_timeout(
    provider_upload, monkeypatch, caplog, poll_clock, listing_error, listing_seconds, reporter_fails, expected_phase,
):
    provider = provider_upload.provider
    provider.publish_on_read = None
    reference = await provider.resolve_reference("REF:101")
    private = "private-provider-response"
    lookup = AsyncMock(side_effect=[DocumentSourceUnavailable(private), reference])
    monkeypatch.setattr(provider, "resolve_reference", lookup)
    if expected_phase is not None:
        provider.status = DocumentSourceUnavailable(private)

    if reporter_fails:
        _fail_poll_reporting(monkeypatch, provider_upload)

    if listing_error is not None:
        async def fail_listing(*args, **kwargs):
            provider.list_calls += 1
            await poll_clock.sleep(listing_seconds)
            raise listing_error("private listing error")

        monkeypatch.setattr(provider, "list_artifacts", fail_listing)

    await provider_upload.run(clock=poll_clock.clock, sleep=poll_clock.sleep, lifetime_ends_at=7)

    assert poll_clock.clock() == 7
    assert (lookup.await_count, provider.status_calls, provider.list_calls) == (2, 1, 1)
    (failure,) = provider_upload.failures
    assert failure["message"] == (
        "The uploaded supplement was not converted before the wait limit elapsed."
        if listing_seconds else "The supplement wait expired."
    )
    assert failure["metadata"]["error_code"] == "not_converted_in_time"
    assert failure["metadata"]["supplements"][0]["reason_code"] == "not_converted_in_time"
    assert not provider_upload.marked_ready
    if expected_phase is None:
        assert not provider_upload.reports
        return

    _assert_poll_outage(provider_upload, expected_phase, caplog, private)


@pytest.mark.asyncio
@pytest.mark.parametrize(("resuming", "published", "reporter_fails"), [
    pytest.param(False, False, False, id="wait-timeout"),
    pytest.param(True, False, False, id="resumed-import-timeout"),
    pytest.param(False, True, False, id="published-at-deadline"),
    pytest.param(False, False, True, id="reporter-fails"),
])
async def test_poll_status_outage_at_shorter_deadline(
    provider_upload, monkeypatch, caplog, poll_clock, resuming, published, reporter_fails,
):
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "60" if resuming else "7")
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "7" if resuming else "60")
    provider = provider_upload.provider
    private = "private-provider-response"
    provider.status = DocumentSourceUnavailable(private)
    provider.publish_on_read = 3
    listing = AsyncMock(wraps=provider.list_artifacts) if published else AsyncMock(return_value=[])
    monkeypatch.setattr(provider, "list_artifacts", listing)
    if reporter_fails:
        _fail_poll_reporting(monkeypatch, provider_upload)

    await provider_upload.run(
        resuming=resuming, clock=poll_clock.clock, sleep=poll_clock.sleep, lifetime_ends_at=86400,
    )

    assert poll_clock.clock() == 7
    assert provider.status_calls == (2 if resuming else 1)
    assert listing.await_count == 3
    if published:
        assert provider_upload.marked_ready and not provider_upload.failures
        assert not provider_upload.reports
        return

    (failure,) = provider_upload.failures
    assert failure["message"] == (
        "The supplement wait expired." if resuming
        else "The uploaded supplement was not converted before the wait limit elapsed."
    )
    assert failure["metadata"]["error_code"] == "not_converted_in_time"
    assert failure["metadata"]["supplements"][0]["reason_code"] == "not_converted_in_time"
    assert not provider_upload.marked_ready
    _assert_poll_outage(provider_upload, "conversion_status", caplog, private)


@pytest.mark.asyncio
async def test_recovered_status_before_shorter_deadline_is_quiet(provider_upload, monkeypatch, poll_clock):
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "7")
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "60")
    provider = provider_upload.provider
    status = AsyncMock(side_effect=[
        DocumentSourceUnavailable(),
        SourceConversionResult(provider=provider.provider_id, status=SourceConversionStatus.RUNNING),
    ])
    # The second status read recovers even though the accompanying listing fails.
    listing = AsyncMock(side_effect=[[], DocumentSourceError(), []])
    monkeypatch.setattr(provider, "check_conversion_status", status)
    monkeypatch.setattr(provider, "list_artifacts", listing)

    await provider_upload.run(clock=poll_clock.clock, sleep=poll_clock.sleep, lifetime_ends_at=86400)

    assert (poll_clock.clock(), status.await_count, listing.await_count) == (7, 2, 3)
    (failure,) = provider_upload.failures
    assert failure["metadata"]["error_code"] == "not_converted_in_time"
    assert not provider_upload.reports


def _assert_poll_outage(provider_upload, expected_phase, caplog, private):
    ((error, event),) = provider_upload.reports
    assert str(error) == "Provider unavailable while checking uploaded supplement conversion"
    assert event["operation"] == "manual_supplement_conversion_poll_unavailable"
    assert event["level"] == "warning"
    assert event["tags"] == {"phase": expected_phase}
    assert event["context"] == {"exception_type": "DocumentSourceUnavailable"}
    assert event["include_request"] is False
    assert error.__context__ is None and error.__cause__ is None
    for sensitive in (private, "private listing error", "private reporter failure",
                      provider_upload.provider.expected_token, provider_upload.request.display_name):
        assert sensitive not in repr(provider_upload.reports) + caplog.text


@pytest.mark.asyncio
async def test_recovered_reference_outage_is_quiet(provider_upload, monkeypatch):
    provider = provider_upload.provider
    reference = await provider.resolve_reference("REF:101")
    lookup = AsyncMock(side_effect=[DocumentSourceUnavailable(), reference])
    monkeypatch.setattr(provider, "resolve_reference", lookup)
    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "2")

    await provider_upload.run()

    assert lookup.await_count == 2
    assert provider_upload.marked_ready and not provider_upload.failures
    assert not provider_upload.reports


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["request_conversion", "resolve_reference", "list_artifacts", "download_artifact"])
async def test_manual_upload_provider_refusals_are_quiet(provider_upload, monkeypatch, method):
    monkeypatch.setattr(provider_upload.provider, method, AsyncMock(side_effect=DocumentSourceAccessDenied()))

    await provider_upload.run(resuming=False)

    assert len(provider_upload.failures) == 1
    assert not provider_upload.reports


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reporter_fails"), [(422, False), (503, False), (503, True)])
async def test_pdf_sidecar_http_failure_attaches_pdf(provider_upload, monkeypatch, tmp_path, status, reporter_fails):
    from tests.unit.lib.document_sources.test_abc_literature_provider import provider_from_fake
    from tests.unit.lib.document_sources.test_file_listing import _Client

    provider = provider_upload.provider
    source, converted = await provider.list_artifacts(None)
    source = replace(source, artifact_format=SourceArtifactFormat.PDF, role=SourceArtifactRole.SOURCE_PDF)
    sidecar = replace(
        converted, artifact_id="private-sidecar", artifact_format=SourceArtifactFormat.JSON,
        role=SourceArtifactRole.PAGE_PROVENANCE,
    )
    monkeypatch.setattr(provider, "list_artifacts", AsyncMock(return_value=[source, converted, sidecar]))
    monkeypatch.setattr(provider, "page_provenance_artifact_for_converted_text", lambda **kw: sidecar, raising=False)
    client = _Client({
        converted.artifact_id: await provider.download_artifact(converted.artifact_id),
        sidecar.artifact_id: ABCLiteratureHTTPError(
            "private provider response", status_code=status,
            endpoint="https://private.example/provenance?token=fake-secret",
        ),
    })

    def report(exc, **event):
        provider_upload.reports.append((exc, event))
        if reporter_fails:
            raise RuntimeError("reporter unavailable")

    monkeypatch.setattr(provider, "download_artifact", provider_from_fake(client).download_artifact)
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    monkeypatch.setattr(upload_mod, "_clean_provider_upload_spool", lambda job_id: None)
    pdf = _make_pdf_bytes(1)
    spool = tmp_path / "upload.pdf"
    spool.write_bytes(pdf)
    request = replace(
        provider_upload.request, spooled_pdf_path=spool, pdf_sha256=hashlib.sha256(pdf).hexdigest(),
        pdf_size=len(pdf), pdf_page_count=1, file_extension="pdf",
    )
    await provider_upload.run(job_request=request)

    assert [args["artifact_id"] for _, args in client.calls] == [converted.artifact_id, sidecar.artifact_id]
    assert not provider_upload.failures
    assert request.file_id in provider_upload.marked_ready[0]
    assert (tmp_path / provider_upload.inserted_rows[0].file_path).read_bytes() == pdf
    assert all(chunk.page_number is None for chunk in provider_upload.stored_pieces[0].chunks)
    if status == 422:
        assert not provider_upload.reports
        return
    (error, event), = provider_upload.reports
    assert event["operation"] == "supplement_page_provenance_download_unavailable"
    assert event["level"] == "warning"
    assert event["include_request"] is False
    assert event["context"] == {"unavailable_count": 1}
    assert error.__context__ is None and error.__cause__ is None
    assert "private" not in repr(provider_upload.reports)


@pytest.mark.asyncio
@pytest.mark.parametrize("resuming", [False, True])
async def test_unknown_answer_with_empty_listing_fails_without_another_poll(provider_upload, monkeypatch, resuming):
    provider = provider_upload.provider
    provider.request_status = provider.status = SourceConversionStatus.UNKNOWN
    listing = AsyncMock(return_value=[])
    monkeypatch.setattr(provider, "list_artifacts", listing)
    now = 0

    async def advance(seconds):
        nonlocal now
        now += seconds

    await provider_upload.run(resuming=resuming, clock=lambda: now, sleep=advance)

    assert [failure["metadata"]["error_code"] for failure in provider_upload.failures] == ["provider_answer_unknown"]
    listing.assert_awaited_once()
    assert provider.status_calls == (1 if resuming else 0)
    assert now == 0


@pytest.fixture
async def paused_pdf_upload(provider_upload, monkeypatch, tmp_path):
    provider = provider_upload.provider
    original_download = provider.download_artifact
    tokens = []

    async def download(artifact_id, *, request_bearer_token, max_bytes):
        tokens.append(request_bearer_token)
        if request_bearer_token == "curator-jwt":
            raise DocumentSourceLoginExpired("Sign in again")
        return await original_download(artifact_id, request_bearer_token=request_bearer_token, max_bytes=max_bytes)

    pauses = []
    monkeypatch.setattr(provider, "download_artifact", download)
    monkeypatch.setattr(upload_mod.pdf_job_service, "pause_supplement_wait", lambda **kw: pauses.append(kw))
    monkeypatch.setattr(upload_mod, "_clean_provider_upload_spool", lambda job_id: None)
    pdf = _make_pdf_bytes(1)
    spool = tmp_path / "private-spool.pdf"
    spool.write_bytes(pdf)
    request = replace(
        provider_upload.request, spooled_pdf_path=spool, pdf_sha256=hashlib.sha256(pdf).hexdigest(),
        pdf_size=len(pdf), pdf_page_count=1, file_extension="pdf", display_name="private-upload.pdf",
    )
    await provider_upload.run(job_request=request, resuming=False)
    assert pauses == [{"job_id": request.job_id, "reason": "auth_expired"}]
    assert spool.read_bytes() == pdf
    assert not provider_upload.failures and not provider_upload.inserted_rows

    provider.expected_token = "renewed-curator-token"
    fresh = replace(request.context, curator_token=provider.expected_token)
    return replace(request, context=fresh), pdf, tokens


@pytest.mark.asyncio
async def test_download_auth_expiry_pauses_and_resumes_with_original_pdf(provider_upload, paused_pdf_upload, tmp_path):
    request, pdf, tokens = paused_pdf_upload
    provider = provider_upload.provider
    await provider_upload.run(job_request=request)
    assert tokens == ["curator-jwt", "renewed-curator-token"]
    assert provider.conversion_requests == ["REF:101"]
    assert provider.status_calls == 1
    (row,) = provider_upload.inserted_rows
    assert row.id == request.file_id
    assert row.file_size == len(pdf)
    assert row.file_hash == upload_mod._scoped_file_hash(request.owner_user_id, request.pdf_sha256)
    assert (tmp_path / row.file_path).read_bytes() == pdf
    (ready,) = provider_upload.marked_ready
    assert request.file_id in ready
    assert not provider_upload.failures
    assert not provider_upload.reports


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["truncated", "replaced", "destination", "wrong_size"])
async def test_resume_rejects_changed_pdf_before_vector_storage(
    provider_upload, paused_pdf_upload, monkeypatch, tmp_path, caplog, change,
):
    request, pdf, _ = paused_pdf_upload
    replacement = pdf[:-1] + b"!"
    assert replacement != pdf
    if change == "truncated":
        request.spooled_pdf_path.write_bytes(pdf[:-1])
    elif change == "replaced":
        request.spooled_pdf_path.write_bytes(replacement)
    elif change == "wrong_size":
        # Isolate the size check with a matching SHA-256.
        request = replace(request, pdf_size=len(pdf) + 1)
    elif change == "destination":
        copy_pdf = upload_mod._copy_spooled_pdf_to_storage

        def corrupt_copy(spool, relative_path):
            target = copy_pdf(spool, relative_path)
            target.write_bytes(replacement)
            return target

        monkeypatch.setattr(upload_mod, "_copy_spooled_pdf_to_storage", corrupt_copy)

    def rollback_files(document_id, file_ids):
        (row,) = provider_upload.inserted_rows
        assert document_id == request.document_id and file_ids == [row.id]
        leftover = supplement_add._Leftover.from_row(row)
        assert all((tmp_path / path).is_file() for path in leftover.paths)
        return [leftover]

    def report(exc, **event):
        provider_upload.reports.append((exc, event))
        if change == "replaced":
            raise RuntimeError("private reporter failure")

    delete_rows = Mock()
    checkpoint = AsyncMock()
    monkeypatch.setattr(supplement_add, "_rollback_files", rollback_files)
    monkeypatch.setattr(supplement_add, "_delete_rows", delete_rows)
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *a, **kw: checkpoint)
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    await provider_upload.run(job_request=request)

    (failure,) = provider_upload.failures
    assert failure["stage"] == "failed"
    assert failure["metadata"] == {"error_code": "provider_supplement_upload_failed"}
    delete_rows.assert_called_once_with(request.document_id, [request.file_id])
    assert not any(path.is_file() for path in (tmp_path / request.user_id).rglob("*"))
    assert "vector_storage" not in [call.args[0] for call in checkpoint.await_args_list]
    assert not provider_upload.stored_pieces
    assert not provider_upload.marked_ready
    assert not provider_upload.after_add_calls
    ((error, event),) = provider_upload.reports
    assert event["operation"] == "manual_provider_supplement_failed"
    assert event["context"]["exception_type"] == "_StoredPdfIntegrityError"
    assert event["include_request"] is False
    assert error.__context__ is None and error.__cause__ is None
    diagnostics = repr((failure, error, event)) + caplog.text
    for sensitive in (
        "private", request.context.curator_token, str(tmp_path), request.user_id, request.pdf_sha256,
        hashlib.sha256(replacement).hexdigest(), hashlib.sha256(pdf[:-1]).hexdigest(), "%PDF", request.uploaded_md5,
    ):
        assert sensitive not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("published_at_deadline", [False, True])
async def test_resume_at_deadline_uses_final_listing_without_confirming_cached_status(
    provider_upload, monkeypatch, published_at_deadline,
):
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "10")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60")
    now = 0

    async def advance(seconds):
        nonlocal now
        now += seconds

    provider = provider_upload.provider
    provider.status = SourceConversionStatus.NOT_CONVERTED
    provider.publish_on_read = 2 if published_at_deadline else None
    await provider_upload.run(clock=lambda: now, sleep=advance)
    assert now == 10
    assert (provider.conversion_requests, provider.status_calls, provider.list_calls) == ([], 1, 2)
    if published_at_deadline:
        assert len(provider_upload.marked_ready) == 1
        assert not provider_upload.failures
    else:
        assert [f["metadata"]["error_code"] for f in provider_upload.failures] == ["not_converted_in_time"]


@pytest.mark.asyncio
async def test_resume_rejects_replacement_source_under_same_provider_id(provider_upload):
    request = replace(provider_upload.request, uploaded_md5="e" * 32)
    await provider_upload.run(job_request=request)
    assert provider_upload.provider.conversion_requests == []
    assert [f["metadata"]["error_code"] for f in provider_upload.failures] == ["file_changed_since_listed"]
    assert not provider_upload.inserted_rows


@pytest.mark.asyncio
async def test_run_provider_uploaded_supplement_job_rejects_converted_md5_mismatch(monkeypatch) -> None:
    doc_id = uuid4()
    file_id = uuid4()
    job_id = uuid4()
    source_artifact = SourceArtifact(
        provider="example_literature",
        artifact_id="99101",
        role=SourceArtifactRole.SOURCE_SUPPLEMENT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1",
        md5sum="b" * 32,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
    )
    converted_artifact = SourceArtifact(
        provider="example_literature",
        artifact_id="99102",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1_merged",
        parent_artifact_id="99101",
        md5sum="a" * 32,  # Does not match downloaded bytes
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
    )

    class _MismatchProvider:
        provider_id = "example_literature"

        async def request_conversion(self, reference: Any, *, wait: bool = False, request_bearer_token: str | None = None):
            return SourceConversionResult(
                provider=self.provider_id,
                status=SourceConversionStatus.CONVERTED,
                reference_curie=str(reference),
            )

        async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
            return SourceReference(provider=self.provider_id, reference_id="101", reference_curie=identifier)

        async def list_artifacts(self, _ref: Any, *, request_bearer_token: str | None = None):
            return [source_artifact, converted_artifact]

        def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
            return artifact.role is SourceArtifactRole.CONVERTED_TEXT

        def supplement_text_artifact_sort_key(self, _artifact: SourceArtifact) -> tuple[int, ...]:
            return (0,)

        def converted_text_has_single_title(self, _original: SourceArtifact) -> bool:
            return True

        def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
            return str(original.metadata.get("file_extension") or "").strip().lower() in {"xlsx", "xlsm"}

        def validate_markdown(self, _markdown: str) -> tuple[str, ...]:
            return ()

        def conversion_file_statuses(self, _result: SourceConversionResult) -> dict[str, SourceConversionFileStatus]:
            return {}

        async def download_artifact(self, _artifact_id: str, *, request_bearer_token: str | None = None, max_bytes: int | None = None) -> bytes:
            return b"# Tampered\n\nDifferent content\n"

        async def aclose(self) -> None:
            return None

    failed_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(
        upload_mod.pdf_job_service,
        "mark_failed",
        lambda **kwargs: failed_calls.append(kwargs),
    )

    await upload_mod.run_provider_uploaded_supplement_job(
        upload_mod.ProviderUploadedSupplementJobRequest(
            job_id=job_id,
            document_id=doc_id,
            file_id=file_id,
            user_id="user-sub-7",
            owner_user_id=7,
            display_name="Table_S1.xlsx",
            file_extension="xlsx",
            reference_curie="REF:101",
            provider_file_id="99101",
            uploaded_md5="b" * 32,
            context=DocumentSourceRequestContext(
                ("org-a-curators",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
            ),
        ),
        provider_factory=_MismatchProvider,
        weaviate_client_factory=lambda: object(),
    )
    assert len(failed_calls) == 1
    assert failed_calls[0]["metadata"]["error_code"] == "file_changed_since_listed"
    assert failed_calls[0]["reconcile_document"] is False


def test_upload_endpoint_sanitizes_unexpected_errors_from_http_logs_and_sentry(
    monkeypatch, caplog
) -> None:
    client = _build_test_client(monkeypatch)
    doc_id = uuid4()
    secret_filename = "secret_private_study_2026.xlsx"
    secret_token = "Bearer super-secret-jwt-999"

    async def _ctx(**_kw):
        return DocumentSourceRequestContext((), ("ORG_A",), ProviderBearerKind.CURATOR, "tok")

    async def _boom(**_kw):
        raise SQLAlchemyError(
            f"DB failure on {secret_filename} with header {secret_token} SELECT * FROM secrets"
        )

    reported: list[dict[str, Any]] = []
    monkeypatch.setattr(documents_api, "build_document_source_request_context", _ctx)
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    monkeypatch.setattr(upload_mod, "upload_manual_supplement", _boom)
    monkeypatch.setattr(
        documents_api,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append({"exc": exc, **kwargs}),
    )

    with caplog.at_level(logging.ERROR):
        resp = client.post(
            f"/api/weaviate/documents/{doc_id}/files/upload",
            files={"file": (secret_filename, _make_xlsx_bytes(), "application/octet-stream")},
        )

    assert resp.status_code == 500
    assert resp.json()["detail"] == "Failed to upload supplementary file"
    assert secret_filename not in resp.text
    assert secret_token not in resp.text

    assert len(reported) == 1
    assert reported[0]["include_request"] is False
    assert reported[0]["operation"] == "manual_supplement_upload_failed"
    assert reported[0]["context"] == {"exception_type": "SQLAlchemyError"}
    assert secret_filename not in str(reported[0]["exc"])
    assert secret_token not in str(reported[0]["exc"])

    log_blob = "\n".join(record.getMessage() for record in caplog.records)
    assert secret_filename not in log_blob
    assert secret_token not in log_blob


@pytest.mark.asyncio
async def test_parse_supplement_pdf_forwards_save_artifacts_false(monkeypatch, tmp_path) -> None:
    captured: list[dict[str, Any]] = []

    async def _stub_parse(
        self: Any,
        file_path: Path,
        document_id: str,
        user_id: str,
        extraction_strategy: str | None = None,
        enable_table_extraction: bool | None = None,
        progress_callback: Any = None,
        process_id_callback: Any = None,
        cancel_requested_callback: Any = None,
        observability_callback: Any = None,
        *,
        save_artifacts: bool = True,
    ) -> dict[str, Any]:
        del self, extraction_strategy, enable_table_extraction
        del progress_callback, process_id_callback, cancel_requested_callback, observability_callback
        captured.append(
            {
                "file_path": file_path,
                "document_id": document_id,
                "user_id": user_id,
                "save_artifacts": save_artifacts,
            }
        )
        return {"elements": []}

    monkeypatch.setenv("PDF_EXTRACTION_SERVICE_URL", "http://pdfx.test")
    monkeypatch.setattr(upload_mod.PDFXParser, "parse_pdf_document", _stub_parse)
    pdf_path = tmp_path / "supp.pdf"
    pdf_path.write_bytes(b"%PDF-1.7")
    result = await upload_mod._parse_supplement_pdf(pdf_path, "doc-1", "user-sub-7")
    assert result == {"elements": []}
    assert captured == [
        {
            "file_path": pdf_path,
            "document_id": "doc-1",
            "user_id": "user-sub-7",
            "save_artifacts": False,
        }
    ]


def test_upload_endpoint_rejects_unauthorized_or_incomplete_paper_before_multipart_parsing(
    monkeypatch,
) -> None:
    client = _build_test_client(monkeypatch)
    doc_id = uuid4()
    form_called = False

    async def _fail_if_form_parsed(self: Any, **_kwargs: Any):
        nonlocal form_called
        form_called = True
        raise AssertionError("request.form() must not parse multipart payload before preflight checks")

    monkeypatch.setattr(documents_api.Request, "form", _fail_if_form_parsed)

    # 1. Unauthorized / missing paper -> 404 without calling request.form().
    def _not_found(*_a, **_kw):
        raise HTTPException(status_code=404, detail="Document not found")

    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", _not_found)
    resp_404 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", _make_xlsx_bytes(), "application/octet-stream")},
    )
    assert resp_404.status_code == 404
    assert form_called is False

    # 2. Incomplete paper -> 409 without calling request.form().
    monkeypatch.setattr(
        upload_mod,
        "_load_paper_upload_snapshot",
        lambda *_a, **_kw: _snapshot(status="processing"),
    )
    resp_409 = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": ("Table_S1.xlsx", _make_xlsx_bytes(), "application/octet-stream")},
    )
    assert resp_409.status_code == 409
    assert resp_409.json()["detail"]["code"] == "paper_not_completed"
    assert form_called is False


def test_upload_endpoint_reports_502_503_provider_outages_sanitized_to_sentry(monkeypatch) -> None:
    client = _build_test_client(monkeypatch)
    doc_id = uuid4()
    _patch_provider_env(monkeypatch)
    secret_filename = "private_outage_study.xlsx"
    secret_token = "Bearer secret-outage-token-777"

    async def _ctx(**_kw):
        return DocumentSourceRequestContext(
            ("org-a",), ("ORG_A",), ProviderBearerKind.CURATOR, secret_token
        )

    async def _raise_503(**_kw):
        raise upload_mod.ManualSupplementUploadError(
            503,
            "provider_unavailable",
            "The upstream document source is temporarily unavailable.",
            can_retry_local_only=True,
        )

    reported: list[dict[str, Any]] = []
    monkeypatch.setattr(documents_api, "build_document_source_request_context", _ctx)
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    monkeypatch.setattr(upload_mod, "upload_manual_supplement", _raise_503)
    monkeypatch.setattr(
        documents_api,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append({"exc": exc, **kwargs}),
    )

    resp = client.post(
        f"/api/weaviate/documents/{doc_id}/files/upload",
        files={"file": (secret_filename, _make_xlsx_bytes(), "application/octet-stream")},
        data={"save_to_provider": "true"},
    )
    assert resp.status_code == 503
    assert resp.json()["detail"]["code"] == "provider_unavailable"
    assert resp.json()["detail"]["can_retry_local_only"] is True
    assert len(reported) == 1
    assert reported[0]["include_request"] is False
    assert reported[0]["operation"] == "manual_supplement_provider_outage"
    assert reported[0]["context"] == {"error_code": "provider_unavailable", "status_code": 503}
    assert secret_filename not in str(reported[0]["exc"])
    assert secret_token not in str(reported[0]["exc"])


def test_spool_cleanup_reports_one_redacted_warning(monkeypatch, tmp_path) -> None:
    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    spool = tmp_path / "private-curator-directory" / "unpublished-result.pdf"
    error = PermissionError(errno.EACCES, "private storage diagnostic", str(spool))
    monkeypatch.setattr(Path, "unlink", Mock(side_effect=error))
    with _capture_sentry_events(monkeypatch, "/private/upload/request") as events:
        upload_mod._safe_unlink(spool, operation=upload_mod._LOCAL_SPOOL_CLEANUP)

    (event,) = events
    assert event["level"] == "warning"
    assert event["tags"]["runtime_component"] == "document_files"
    assert event["tags"]["operation"] == "manual_pdf_supplement_spool_cleanup_failed"
    assert event["fingerprint"] == ["manual_pdf_supplement_spool_cleanup_failed"]
    assert len(event["exception"]["values"]) == 1
    assert "request" not in event
    for private in (spool.parent.name, spool.name, error.strerror, "/private/upload/request"):
        assert private not in repr(event)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["spool_write", "schedule"])
async def test_provider_spool_cleanup(monkeypatch, tmp_path, failure_stage) -> None:
    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    document_id = uuid4()
    job = _fake_job(document_id)
    _patch_provider_env(monkeypatch)
    monkeypatch.setattr(upload_mod, "_start_manual_supplement_job", Mock(return_value=job))
    monkeypatch.setattr(upload_mod, "_spool_directory", lambda: tmp_path)
    monkeypatch.setattr(upload_mod.pdf_job_service, "update_progress", Mock(return_value=job))
    mark_failed = Mock()
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_failed", mark_failed)
    original_error = OSError("private upload failure")
    if failure_stage == "spool_write":
        monkeypatch.setattr(upload_mod.os, "replace", Mock(side_effect=original_error))
        spool = tmp_path / f".{job.job_id}.pdf.tmp"
    else:
        monkeypatch.setattr(upload_mod, "add_observed_background_task", Mock(side_effect=original_error))
        spool = tmp_path / f"{job.job_id}.pdf"

    unlink = Path.unlink

    def deny_spool_unlink(path):
        if path == spool:
            raise PermissionError(errno.EACCES, "private storage diagnostic", str(path))
        unlink(path)

    monkeypatch.setattr(Path, "unlink", deny_spool_unlink)
    with _capture_sentry_events(monkeypatch, "/private/upload/request") as events:
        with pytest.raises(OSError) as raised:
            await upload_mod.upload_manual_supplement(
                document_id=document_id, owner_user_id=7, owner_subject="user-sub-7",
                file=UploadFile(io.BytesIO(_make_pdf_bytes()), filename="private.pdf"),
                save_to_provider=True, group_id="ORG_A",
                context=DocumentSourceRequestContext(
                    ("org-a",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt",
                ),
                background_tasks=BackgroundTasks(), provider_factory=_FakeUploadProvider,
                preloaded_snapshot=_snapshot(),
            )

    assert raised.value is original_error
    mark_failed.assert_called_once()
    assert mark_failed.call_args.kwargs["metadata"]["error_code"] == "provider_upload_aborted"
    (event,) = events
    assert event["level"] == "warning"
    assert event["tags"]["operation"] == "manual_provider_supplement_spool_cleanup_failed"
    assert event["fingerprint"] == ["manual_provider_supplement_spool_cleanup_failed"]
    assert "request" not in event
    for private in (str(tmp_path), spool.name, "private.pdf", "private storage diagnostic", str(original_error)):
        assert private not in repr(event)


def test_spool_cleanup_of_missing_file_is_quiet(monkeypatch, tmp_path) -> None:
    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    with _capture_sentry_events(monkeypatch, "/private/upload/request") as events:
        upload_mod._safe_unlink(tmp_path / "absent.pdf", operation=upload_mod._LOCAL_SPOOL_CLEANUP)

    assert not events


@pytest.mark.asyncio
async def test_spool_cleanup_reporter_failure_preserves_job_cancellation(monkeypatch, tmp_path) -> None:
    request = upload_mod.LocalPdfSupplementJobRequest(
        job_id=uuid4(), document_id=uuid4(), file_id=uuid4(), user_id="user-sub-7",
        owner_user_id=7, display_name="supplement.pdf", spooled_pdf_path=tmp_path / "spool.pdf",
        pdf_sha256="a" * 64, pdf_size=10, page_count=1,
    )
    cancellation = asyncio.CancelledError()
    monkeypatch.setattr(
        "src.lib.observability.cost_context.execution_context",
        Mock(return_value={"activity": "background", "run_id": str(request.job_id)}),
    )
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    mark_cancelled = Mock()
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_cancelled", mark_cancelled)
    monkeypatch.setattr(Path, "unlink", Mock(side_effect=PermissionError("private cleanup error")))
    report = Mock(side_effect=RuntimeError("reporter unavailable"))
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)

    with pytest.raises(asyncio.CancelledError) as raised:
        await upload_mod.run_local_pdf_supplement_job(request, pdf_parser=AsyncMock(side_effect=cancellation))

    assert raised.value is cancellation
    mark_cancelled.assert_called_once_with(
        job_id=request.job_id, document_id=request.document_id, reconcile_document=False,
    )
    report.assert_called_once()
    assert report.call_args.kwargs["operation"] == "manual_pdf_supplement_spool_cleanup_failed"


@pytest.mark.asyncio
async def test_reserved_job_is_finalized_when_handoff_or_commit_prep_fails(monkeypatch) -> None:
    doc_id = uuid4()
    _patch_provider_env(monkeypatch)
    monkeypatch.setattr(upload_mod, "_load_paper_upload_snapshot", lambda *_a, **_kw: _snapshot())
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)

    failed_jobs: list[dict[str, Any]] = []
    reserved = _fake_job(doc_id)
    monkeypatch.setattr(upload_mod, "_start_manual_supplement_job", lambda **_kw: reserved)
    monkeypatch.setattr(
        upload_mod.pdf_job_service,
        "update_progress",
        lambda **_kw: reserved,
    )
    monkeypatch.setattr(
        upload_mod.pdf_job_service,
        "mark_failed",
        lambda **kwargs: failed_jobs.append(kwargs),
    )

    # 1. resolve_weaviate() raising BEFORE _commit_text_supplement_sync must still mark reserved_job failed!
    csv_provider = _FakeUploadProvider(returned_artifact_id="77901")
    csv_upload = SimpleNamespace(
        filename="Counts.csv",
        read=_make_one_shot_reader(b"ID,Val\n1,10\n2,20\n"),
    )
    with pytest.raises(RuntimeError, match="weaviate down"):
        await upload_mod.upload_manual_supplement(
            document_id=doc_id,
            owner_user_id=7,
            owner_subject="user-sub-7",
            file=csv_upload,  # type: ignore[arg-type]
            save_to_provider=True,
            group_id="ORG_A",
            context=DocumentSourceRequestContext(
                ("org-a",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
            ),
            background_tasks=BackgroundTasks(),
            weaviate_client_factory=lambda: (_ for _ in ()).throw(RuntimeError("weaviate down")),
            provider_factory=lambda: csv_provider,
        )
    assert len(failed_jobs) == 1
    assert str(failed_jobs[0]["job_id"]) == reserved.job_id
    assert failed_jobs[0]["reconcile_document"] is False

    # 2. _prepare_local_markdown_supplement() failing inside _commit_text_supplement_sync with reserved_job!
    failed_jobs.clear()
    reserved_two = _fake_job(doc_id)

    async def _boom_prepare(**_kw):
        raise RuntimeError("cleanup boom")

    monkeypatch.setattr(upload_mod, "_prepare_local_markdown_supplement", _boom_prepare)
    from src.lib.document_files.supplement_converter import (
        ConvertedSupplementMarkdown,
        ValidatedSupplementName,
    )

    with pytest.raises(RuntimeError, match="cleanup boom"):
        await upload_mod._commit_text_supplement_sync(
            document_id=doc_id,
            owner_user_id=7,
            owner_subject="user-sub-7",
            name=ValidatedSupplementName("Counts.csv", "Counts", "csv", "text/csv"),
            converted=ConvertedSupplementMarkdown("# Counts\n\n| A |\n| --- |\n| 1 |\n", b"x", "a" * 64, True),
            provider_upload=None,
            raw_content_md5=None,
            weaviate_client=object(),
            reserved_job=reserved_two,
        )
    assert len(failed_jobs) == 1
    assert str(failed_jobs[0]["job_id"]) == reserved_two.job_id
    assert failed_jobs[0]["reconcile_document"] is False


def _make_one_shot_reader(payload: bytes):
    sent = False

    async def _read(_size: int = -1) -> bytes:
        nonlocal sent
        if sent:
            return b""
        sent = True
        return payload

    return _read


async def _noop_checkpoint(_stage: str) -> None:
    return None


@pytest.mark.asyncio
async def test_run_provider_uploaded_supplement_job_routes_markdown_invalid_refusal(
    monkeypatch,
) -> None:
    """Caller 3: invalid Markdown content from provider.validate_markdown refuses file as markdown_invalid."""
    from src.lib.document_sources.models import DocumentSourceMarkdownValidationError

    doc_id = uuid4()
    job_id = uuid4()
    file_id = uuid4()
    converted_md = b"# Table S1\n\n## Sheet 1\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"
    converted_md5 = hashlib.md5(converted_md).hexdigest()

    source_artifact = SourceArtifact(
        provider="fake_provider",
        artifact_id="88011",
        role=SourceArtifactRole.SOURCE_SUPPLEMENT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1",
        md5sum="c" * 32,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "supplement", "file_extension": "xlsx"},
    )
    converted_artifact = SourceArtifact(
        provider="fake_provider",
        artifact_id="88012",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1_merged",
        md5sum=converted_md5,
        parent_artifact_id="88011",
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "converted_merged_supplement", "file_extension": "md"},
    )
    validated: list[str] = []

    class _RejectingProvider:
        provider_id = "fake_provider"

        async def request_conversion(self, _ref: Any, *, wait: bool = False, request_bearer_token: str | None = None):
            return SourceConversionResult(
                provider=self.provider_id,
                status=SourceConversionStatus.CONVERTED,
                reference_curie="REF:101",
                job_id="conv-reject",
            )

        async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
            return SourceReference(provider=self.provider_id, reference_id="101", reference_curie=identifier)

        async def list_artifacts(self, _ref: Any, *, request_bearer_token: str | None = None):
            return [source_artifact, converted_artifact]

        def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
            return artifact.role is SourceArtifactRole.CONVERTED_TEXT

        def supplement_text_artifact_sort_key(self, _artifact: SourceArtifact) -> tuple[int, ...]:
            return (0,)

        def converted_text_has_single_title(self, _original: SourceArtifact) -> bool:
            return True

        def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
            return str(original.metadata.get("file_extension") or "").strip().lower() in {"xlsx", "xlsm"}

        def conversion_file_statuses(self, _result: SourceConversionResult) -> dict[str, SourceConversionFileStatus]:
            return {}

        async def download_artifact(self, _artifact_id: str, *, request_bearer_token: str | None = None, max_bytes: int | None = None) -> bytes:
            return converted_md

        def validate_markdown(self, markdown: str) -> tuple[str, ...]:
            validated.append(markdown)
            raise DocumentSourceMarkdownValidationError("CUSTOM-E1: malformed markdown")

        async def aclose(self) -> None:
            return None

    failed_calls: list[dict[str, Any]] = []
    report_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_failed", lambda **kwargs: failed_calls.append(kwargs))
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: report_calls.append({"exc": exc, **kwargs}),
    )

    await upload_mod.run_provider_uploaded_supplement_job(
        upload_mod.ProviderUploadedSupplementJobRequest(
            job_id=job_id,
            document_id=doc_id,
            file_id=file_id,
            user_id="user-sub-7",
            owner_user_id=7,
            display_name="Table_S1.xlsx",
            file_extension="xlsx",
            reference_curie="REF:101",
            provider_file_id="88011",
            uploaded_md5="c" * 32,
            context=DocumentSourceRequestContext(
                ("org-a-curators",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
            ),
        ),
        provider_factory=_RejectingProvider,
        weaviate_client_factory=lambda: object(),
    )

    assert validated == [converted_md.decode("utf-8")]
    assert len(failed_calls) == 1
    assert failed_calls[0]["metadata"]["error_code"] == "markdown_invalid"
    assert report_calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("report_fails", [False, True])
async def test_run_provider_uploaded_supplement_job_routes_validator_unavailable_operationally(
    monkeypatch,
    report_fails: bool,
) -> None:
    """Caller 3: missing/broken validator reports manual_provider_supplement_failed, NOT markdown_invalid."""
    from src.lib.document_sources.models import DocumentSourceMarkdownValidatorUnavailable

    doc_id = uuid4()
    job_id = uuid4()
    file_id = uuid4()
    converted_md = b"# Table S1\n\n## Sheet 1\n\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"
    converted_md5 = hashlib.md5(converted_md).hexdigest()

    source_artifact = SourceArtifact(
        provider="fake_provider",
        artifact_id="88021",
        role=SourceArtifactRole.SOURCE_SUPPLEMENT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1",
        md5sum="d" * 32,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "supplement", "file_extension": "xlsx"},
    )
    converted_artifact = SourceArtifact(
        provider="fake_provider",
        artifact_id="88022",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_id="101",
        reference_curie="REF:101",
        display_name="Table_S1_merged",
        md5sum=converted_md5,
        parent_artifact_id="88021",
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "converted_merged_supplement", "file_extension": "md"},
    )

    class _UnavailableValidatorProvider:
        provider_id = "fake_provider"

        async def request_conversion(self, _ref: Any, *, wait: bool = False, request_bearer_token: str | None = None):
            return SourceConversionResult(
                provider=self.provider_id,
                status=SourceConversionStatus.CONVERTED,
                reference_curie="REF:101",
                job_id="conv-unavail",
            )

        async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
            return SourceReference(provider=self.provider_id, reference_id="101", reference_curie=identifier)

        async def list_artifacts(self, _ref: Any, *, request_bearer_token: str | None = None):
            return [source_artifact, converted_artifact]

        def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
            return artifact.role is SourceArtifactRole.CONVERTED_TEXT

        def supplement_text_artifact_sort_key(self, _artifact: SourceArtifact) -> tuple[int, ...]:
            return (0,)

        def converted_text_has_single_title(self, _original: SourceArtifact) -> bool:
            return True

        def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
            return str(original.metadata.get("file_extension") or "").strip().lower() in {"xlsx", "xlsm"}

        def conversion_file_statuses(self, _result: SourceConversionResult) -> dict[str, SourceConversionFileStatus]:
            return {}

        async def download_artifact(self, _artifact_id: str, *, request_bearer_token: str | None = None, max_bytes: int | None = None) -> bytes:
            return converted_md

        def validate_markdown(self, _markdown: str) -> tuple[str, ...]:
            raise DocumentSourceMarkdownValidatorUnavailable("Validator dependency missing")

        async def aclose(self) -> None:
            return None

    failed_calls: list[dict[str, Any]] = []
    report_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    monkeypatch.setattr(upload_mod, "current_file_check_limits", _fake_limits)
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_failed", lambda **kwargs: failed_calls.append(kwargs))

    def _report(exc, **kwargs):
        report_calls.append({"exc": exc, **kwargs})
        if report_fails:
            raise RuntimeError("sentry down")
        return True

    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", _report)

    await upload_mod.run_provider_uploaded_supplement_job(
        upload_mod.ProviderUploadedSupplementJobRequest(
            job_id=job_id,
            document_id=doc_id,
            file_id=file_id,
            user_id="user-sub-7",
            owner_user_id=7,
            display_name="Table_S1.xlsx",
            file_extension="xlsx",
            reference_curie="REF:101",
            provider_file_id="88021",
            uploaded_md5="d" * 32,
            context=DocumentSourceRequestContext(
                ("org-a-curators",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
            ),
        ),
        provider_factory=_UnavailableValidatorProvider,
        weaviate_client_factory=lambda: object(),
    )

    assert len(failed_calls) == 1
    assert failed_calls[0]["metadata"] == {"error_code": "provider_supplement_upload_failed"}
    assert "markdown_invalid" not in str(failed_calls[0])
    assert len(report_calls) == 1
    assert report_calls[0]["component"] == "document_files"
    assert report_calls[0]["operation"] == "manual_provider_supplement_failed"
    assert report_calls[0]["context"]["exception_type"] == "DocumentSourceMarkdownValidatorUnavailable"


@pytest.mark.asyncio
async def test_local_markdown_prepare_merges_pre_omitted_and_assessed_sheets_and_refuses_zero_kept(
    monkeypatch,
) -> None:
    from src.lib.document_files.supplement_converter import ConvertedSupplementMarkdown, ValidatedSupplementName
    from src.lib.document_sources.file_assessment import FileCheckLimits, OmittedSheet
    from src.lib.document_sources.file_reasons import FileReason

    monkeypatch.setattr(
        upload_mod,
        "current_file_check_limits",
        lambda: FileCheckLimits(
            max_bytes=500,
            few_characters_below=10,
            row_token_limit=60,
            count_tokens=len,
            token_encoding="test",
            spreadsheet_max_download_bytes=5000,
        ),
    )

    # Sheet 1 passes, Sheet 2 was pre-omitted during conversion (too_large), Sheet 3 fails assessment (wide row).
    md = (
        "# Workbook\n\n"
        "## Summary\n\n| gene | score |\n| --- | --- |\n| g1 | 10 |\n\n"
        "## Wide_Sheet\n\n| gene | notes |\n| --- | --- |\n| g2 | " + ("w" * 80) + " |\n"
    )
    converted = ConvertedSupplementMarkdown(
        markdown=md,
        markdown_bytes=md.encode("utf-8"),
        sha256=hashlib.sha256(md.encode("utf-8")).hexdigest(),
        single_title_required=True,
        per_worksheet_checks=True,
        total_sheets=3,
        sheet_index_map=(1, 3),
        pre_omitted_sheets=(
            OmittedSheet(index=2, name="Huge_Sheet", reason=FileReason.TOO_LARGE, measured_value=900, limit_value=500),
        ),
    )
    name = ValidatedSupplementName(
        filename="Table_S9.xlsx",
        stem="Table_S9",
        extension="xlsx",
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )

    prepared_local = await upload_mod._prepare_local_markdown_supplement(
        document_id=uuid4(),
        name=name,
        converted=converted,
    )
    assert "## Summary" in prepared_local.markdown
    assert "## Wide_Sheet" not in prepared_local.markdown
    assert prepared_local.sheet_summary is not None
    assert prepared_local.sheet_summary.total_sheets == 3
    assert prepared_local.sheet_summary.kept_sheets == 1
    assert [(s.index, s.name, s.reason) for s in prepared_local.sheet_summary.omitted_sheets] == [
        (2, "Huge_Sheet", FileReason.TOO_LARGE),
        (3, "Wide_Sheet", FileReason.TABLE_ROW_TOO_WIDE),
    ]

    # When all remaining converted sheets also fail assessment -> HTTP 422 refusal.
    only_wide = "# Workbook\n\n## Wide_Sheet\n\n| gene | notes |\n| --- | --- |\n| g2 | " + ("w" * 80) + " |\n"
    all_bad_converted = ConvertedSupplementMarkdown(
        markdown=only_wide,
        markdown_bytes=only_wide.encode("utf-8"),
        sha256=hashlib.sha256(only_wide.encode("utf-8")).hexdigest(),
        single_title_required=True,
        per_worksheet_checks=True,
        total_sheets=2,
        sheet_index_map=(2,),
        pre_omitted_sheets=(
            OmittedSheet(index=1, name="Huge_Sheet", reason=FileReason.TOO_LARGE, measured_value=900, limit_value=500),
        ),
    )
    with pytest.raises(upload_mod.ManualSupplementUploadError) as exc_info:
        await upload_mod._prepare_local_markdown_supplement(
            document_id=uuid4(),
            name=name,
            converted=all_bad_converted,
        )
    assert exc_info.value.status_code == 422
    assert exc_info.value.code == "table_row_too_wide"


@pytest.mark.asyncio
async def test_provider_uploaded_xlsx_uses_workbook_download_cap_filters_sheets_and_persists_summary(
    monkeypatch, tmp_path
) -> None:
    from src.lib.document_sources.file_assessment import FileCheckLimits

    doc_id = uuid4()
    file_id = uuid4()
    job_id = uuid4()
    good_sheet = "## Summary\n\n| gene | score |\n| --- | --- |\n| g1 | 42 |\n\n"
    wide_sheet = "## Wide_Tab\n\n| gene | notes |\n| --- | --- |\n| g2 | " + ("w" * 90) + " |\n"
    converted_md = ("# Workbook\n\n" + good_sheet + wide_sheet).encode("utf-8")
    converted_md5 = hashlib.md5(converted_md).hexdigest()

    source_artifact = SourceArtifact(
        provider="abc_literature",
        artifact_id="88031",
        role=SourceArtifactRole.SOURCE_SUPPLEMENT,
        artifact_format=SourceArtifactFormat.UNKNOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="REF:101",
        display_name="Table_S8.xlsx",
        md5sum="e" * 32,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_extension": "xlsx"},
    )
    converted_artifact = SourceArtifact(
        provider="abc_literature",
        artifact_id="88032",
        role=SourceArtifactRole.CONVERTED_TEXT,
        artifact_format=SourceArtifactFormat.MARKDOWN,
        status=SourceArtifactStatus.AVAILABLE,
        reference_curie="REF:101",
        parent_artifact_id="88031",
        md5sum=converted_md5,
        access_policy=SourceAccessPolicy(scope=SourceAccessScope.RESTRICTED, group_ids=("ORG_A",)),
        metadata={"file_class": "converted_merged_supplement", "file_extension": "md"},
    )
    seen_max_bytes: list[int | None] = []

    class _PartialWorkbookProvider:
        provider_id = "abc_literature"

        async def request_conversion(self, _ref, *, wait=False, request_bearer_token=None) -> SourceConversionResult:
            return SourceConversionResult(provider="abc_literature", status=SourceConversionStatus.CONVERTED)

        async def resolve_reference(self, identifier: str, *, request_bearer_token: str | None = None):
            return SourceReference(provider=self.provider_id, reference_id="101", reference_curie=identifier)

        async def check_conversion_status(self, _ref, *, request_bearer_token=None) -> SourceConversionResult:
            return SourceConversionResult(provider="abc_literature", status=SourceConversionStatus.CONVERTED)

        async def list_artifacts(self, _ref, *, request_bearer_token=None) -> list[SourceArtifact]:
            return [source_artifact, converted_artifact]

        def is_listed_converted_supplement_text(self, artifact: SourceArtifact) -> bool:
            return artifact.role is SourceArtifactRole.CONVERTED_TEXT

        def supplement_text_artifact_sort_key(self, _artifact: SourceArtifact) -> tuple[int, ...]:
            return (0,)

        def converted_text_has_single_title(self, _original: SourceArtifact) -> bool:
            return True

        def converted_text_uses_per_worksheet_checks(self, original: SourceArtifact) -> bool:
            return str(original.metadata.get("file_extension") or "").strip().lower() in {"xlsx", "xlsm"}

        def conversion_file_statuses(self, _result: SourceConversionResult) -> dict[str, SourceConversionFileStatus]:
            return {}

        async def download_artifact(
            self, _artifact_id: str, *, request_bearer_token: str | None = None, max_bytes: int | None = None
        ) -> bytes:
            seen_max_bytes.append(max_bytes)
            return converted_md

        def validate_markdown(self, _markdown: str) -> tuple[str, ...]:
            return ()

        async def aclose(self) -> None:
            return None

    inserted_rows: list[Any] = []
    saved_markdowns: list[str] = []
    failures: list[Any] = []

    monkeypatch.setattr(upload_mod, "_cancel_checkpoint", lambda *_a, **_kw: _noop_checkpoint)
    monkeypatch.setattr(upload_mod, "_cleanup_failed_supplement_leftovers", AsyncMock())
    monkeypatch.setattr(upload_mod.pdf_job_service, "mark_failed", lambda **kwargs: failures.append(kwargs))
    monkeypatch.setattr(
        upload_mod,
        "current_file_check_limits",
        lambda: FileCheckLimits(
            max_bytes=500,
            few_characters_below=10,
            row_token_limit=60,
            count_tokens=len,
            token_encoding="test",
            spreadsheet_max_download_bytes=5_000_000,
        ),
    )
    monkeypatch.setattr(upload_mod, "_insert_supplement_row_atomic", lambda *, row, **_kw: inserted_rows.append(row))

    async def _fake_save_md(*, markdown: str, file_id: UUID, user_id: str) -> str:
        saved_markdowns.append(markdown)
        return f"{user_id}/source_markdown/{file_id}.md"

    async def _fake_save_json(*, elements: Any, file_id: UUID, user_id: str) -> str:
        return f"{user_id}/processed_json/{file_id}.json"

    monkeypatch.setattr(upload_mod, "_save_source_markdown", _fake_save_md)
    monkeypatch.setattr(upload_mod, "_save_processed_json", _fake_save_json)
    monkeypatch.setattr(upload_mod, "_store_supplement_pieces_safe", AsyncMock())
    monkeypatch.setattr(upload_mod, "mark_files_ready", lambda *_a, **_kw: None)
    monkeypatch.setattr(upload_mod, "_after_add", AsyncMock())
    monkeypatch.setattr(upload_mod.pdf_job_service, "update_progress", lambda **_kw: None)

    await upload_mod.run_provider_uploaded_supplement_job(
        upload_mod.ProviderUploadedSupplementJobRequest(
            job_id=job_id,
            document_id=doc_id,
            file_id=file_id,
            user_id="user-sub-7",
            owner_user_id=7,
            display_name="Table_S8.xlsx",
            file_extension="xlsx",
            reference_curie="REF:101",
            provider_file_id="88031",
            uploaded_md5="e" * 32,
            context=DocumentSourceRequestContext(
                ("org-a-curators",), ("ORG_A",), ProviderBearerKind.CURATOR, "curator-jwt"
            ),
        ),
        provider_factory=_PartialWorkbookProvider,
        weaviate_client_factory=lambda: object(),
    )

    assert failures == []
    assert seen_max_bytes == [5_000_000]
    assert len(saved_markdowns) == 1
    assert "## Summary" in saved_markdowns[0]
    assert "## Wide_Tab" not in saved_markdowns[0]
    assert len(inserted_rows) == 1
    row = inserted_rows[0]
    assert row.source_converted_artifact_sha256 == hashlib.sha256(converted_md).hexdigest()
    assert row.sheet_summary == {
        "total_sheets": 2,
        "kept_sheets": 1,
        "omitted_sheets": [
            {
                "index": 2,
                "name": "Wide_Tab",
                "reason": "table_row_too_wide",
                "measured_value": len("| g2 | " + ("w" * 90) + " |"),
                "limit_value": 60,
            }
        ],
    }
