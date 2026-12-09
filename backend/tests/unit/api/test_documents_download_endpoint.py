"""Unit tests for document file download endpoint."""

import importlib
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException
from fastapi.responses import FileResponse

from src.api import documents
from src.lib.pdf_viewer import artifact_failures


_DOC_ID = "11111111-1111-1111-1111-111111111111"

_FILE_FIELDS = (
    "file_path", "file_hash", "file_size", "page_count", "pdfx_json_path", "processed_json_path",
    "hierarchy_metadata", "source_provider_source_file_id", "source_provider_converted_artifact_id",
    "source_provider_pdf_artifact_id", "source_md5", "source_converted_artifact_sha256",
    "source_file_class", "source_file_extension", "source_artifact_status", "source_import_status",
    "source_imported_at", "source_payload_path", "source_markdown_path", "source_access_scope",
    "source_access_group_ids",
)
_PAPER_PROVENANCE_FIELDS = (
    "source_provider", "source_provider_reference_id", "source_provider_reference_curie",
    "source_external_ids",
)


def _doc(*, display_mode="local_pdf", status="ready", document_kind="library", **values):
    """A paper record whose per-file values live on its main file."""
    file_values = {field: values.pop(field, None) for field in _FILE_FIELDS}
    file_values["display_mode"] = display_mode
    if display_mode == "text":
        file_values["page_count"] = None
    paper_values = {field: values.pop(field, None) for field in _PAPER_PROVENANCE_FIELDS}
    main_file = SimpleNamespace(id="main-file", role="main", status=status, **file_values)
    return SimpleNamespace(
        document_kind=document_kind, main_file=main_file, main_file_or_none=main_file, files=[main_file],
        **paper_values, **values,
    )


class _FakeResult:
    def __init__(self, doc):
        self._doc = doc

    def scalar_one_or_none(self):
        return self._doc


class _FakeSession:
    def __init__(self, doc):
        self._doc = doc
        self.closed = False

    def execute(self, _statement):
        return _FakeResult(self._doc)

    def close(self):
        self.closed = True


def _mock_session(monkeypatch, doc, user_id=1):
    session = _FakeSession(doc)
    monkeypatch.setattr(documents, "SessionLocal", lambda: session)
    monkeypatch.setattr(documents, "principal_from_claims", lambda _claims: SimpleNamespace(subject="user123"))
    monkeypatch.setattr(documents, "provision_user", lambda _session, _principal: SimpleNamespace(id=user_id))
    return session


def _patch_runtime_pdf_storage_path(monkeypatch, path):
    """Patch whichever src.config module instance is currently active."""
    runtime_config = importlib.import_module("src.config")
    monkeypatch.setattr(runtime_config, "get_pdf_storage_path", lambda: str(path))


@pytest.mark.asyncio
async def test_download_document_file_rejects_invalid_file_type(monkeypatch):
    _mock_session(monkeypatch, doc=None)

    with pytest.raises(HTTPException, match="Invalid file type") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="invalid",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_download_document_file_returns_404_when_document_missing(monkeypatch):
    _mock_session(monkeypatch, doc=None)

    with pytest.raises(HTTPException, match="not found") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_download_document_file_returns_403_for_cross_user_access(monkeypatch):
    doc = _doc(
        id=_DOC_ID,
        user_id=99,
        file_path="user123/original.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="permission") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


async def _assert_unavailable(route, file_type):
    args = {"document_id": _DOC_ID, "user": {"sub": "user123"}}
    if route == "download-info":
        info = await documents.get_download_info(**args)
        assert info[f"{file_type}_available"] is False
        assert info[f"{file_type}_size"] is None
    else:
        with pytest.raises(HTTPException) as exc:
            await documents.download_document_file(file_type=file_type, **args)
        assert exc.value.status_code == 404
        assert exc.value.detail == f"{file_type} file not available for document {_DOC_ID}"


@pytest.fixture
def reporter(monkeypatch):
    capture = Mock()
    monkeypatch.setattr(artifact_failures.runtime, "report_runtime_exception", capture)
    return capture


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["download-info", "download"])
@pytest.mark.parametrize("reporter_fails", [False, True])
@pytest.mark.parametrize(("mode", "file_type", "markdown_path"), [
    ("local_pdf", "pdf", None),
    ("text", "source_markdown", "user123/private-source.md"),
    ("text", "source_markdown", None),
    ("local_pdf", "source_markdown", "user123/private-source.md"),
])
async def test_missing_ready_download_is_reported(
    monkeypatch, tmp_path, caplog, reporter, route, reporter_fails, mode, file_type, markdown_path,
):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)
    pdf_path = "user123/private-paper.pdf"
    if mode == "local_pdf" and file_type == "source_markdown":
        (tmp_path / "user123").mkdir()
        (tmp_path / pdf_path).write_bytes(b"%PDF")
    doc = _doc(
        id=_DOC_ID, user_id=1, filename="private-title", display_mode=mode,
        file_path=pdf_path, source_markdown_path=markdown_path,
    )
    _mock_session(monkeypatch, doc)
    if reporter_fails:
        reporter.side_effect = RuntimeError("private delivery failure")

    await _assert_unavailable(route, file_type)

    reporter.assert_called_once()
    (error,) = reporter.call_args.args
    assert str(error) == "Local download missing for a ready file"
    assert error.__cause__ is None and error.__context__ is None
    assert reporter.call_args.kwargs == {
        "component": "pdf_viewer", "operation": "paper_download_artifact_missing",
        "include_request": False, "context": {},
    }
    records = [r for r in caplog.records if r.name == artifact_failures.__name__]
    assert records and all(r.sentry_skip_event and r.exc_info is None for r in records)
    diagnostics = repr((reporter.call_args, [vars(r) for r in records]))
    for private in (
        _DOC_ID, "user123", str(tmp_path), doc.filename, "private-source.md",
        "private-paper.pdf", "private delivery failure",
    ):
        assert private not in diagnostics


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["download-info", "download"])
@pytest.mark.parametrize(("mode", "status", "file_type"), [
    ("text", "ready", "pdf"),
    ("local_pdf", "pending", "pdf"),
    ("text", "failed", "source_markdown"),
    ("provider_pdf_proxy", "ready", "pdf"),
    ("local_pdf", "ready", "source_markdown"),
    ("local_pdf", "ready", "pdfx_json"),
    ("local_pdf", "ready", "processed_json"),
])
async def test_absent_optional_download_is_quiet(monkeypatch, tmp_path, reporter, route, mode, status, file_type):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)
    doc = _doc(
        id=_DOC_ID, user_id=1, filename="paper", display_mode=mode, status=status,
        file_path="user123/paper.pdf", source_markdown_path="user123/source.md" if mode == "text" else None,
        pdfx_json_path="user123/pdfx.json", processed_json_path="user123/processed.json",
    )
    if status == "ready":
        (tmp_path / "user123").mkdir()
        if mode == "text":
            (tmp_path / doc.main_file.source_markdown_path).write_text("source")
        elif mode == "local_pdf":
            (tmp_path / doc.main_file.file_path).write_bytes(b"%PDF")
    _mock_session(monkeypatch, doc)

    await _assert_unavailable(route, file_type)
    reporter.assert_not_called()


@pytest.mark.asyncio
async def test_download_document_file_returns_pdf_response(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123"
    user_dir.mkdir(parents=True)
    pdf_path = user_dir / "original.pdf"
    pdf_path.write_bytes(b"%PDF-1.7 test")

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="user123/original.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    response = await documents.download_document_file(
        document_id=_DOC_ID,
        file_type="pdf",
        user={"sub": "user123"},
    )

    assert isinstance(response, FileResponse)
    assert response.media_type == "application/pdf"
    assert response.filename == "paper.pdf"
    assert "attachment" in response.headers.get("content-disposition", "").lower()


@pytest.mark.asyncio
async def test_download_document_file_returns_pdfx_json_response(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123" / "pdfx_json"
    user_dir.mkdir(parents=True)
    (user_dir / "doc.json").write_text('{"raw": true}')

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path="user123/pdfx_json/doc.json",
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    response = await documents.download_document_file(
        document_id=_DOC_ID,
        file_type="pdfx_json",
        user={"sub": "user123"},
    )

    assert isinstance(response, FileResponse)
    assert response.media_type == "application/json"
    assert response.filename == "paper_pdfx.json"


@pytest.mark.asyncio
async def test_download_document_file_returns_processed_json_response(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123" / "processed_json"
    user_dir.mkdir(parents=True)
    (user_dir / "doc.json").write_text('{"processed": true}')

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path=None,
        processed_json_path="user123/processed_json/doc.json",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    response = await documents.download_document_file(
        document_id=_DOC_ID,
        file_type="processed_json",
        user={"sub": "user123"},
    )

    assert isinstance(response, FileResponse)
    assert response.media_type == "application/json"
    assert response.filename == "paper_processed.json"


@pytest.mark.asyncio
async def test_download_document_file_returns_source_markdown_response(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123" / "source_markdown"
    user_dir.mkdir(parents=True)
    (user_dir / "doc.md").write_text("# Provider Markdown\n")

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="document_sources/fake_provider/doc.md",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="user123/source_markdown/doc.md",
        display_mode="text",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    response = await documents.download_document_file(
        document_id=_DOC_ID,
        file_type="source_markdown",
        user={"sub": "user123"},
    )

    assert isinstance(response, FileResponse)
    assert response.media_type == "text/markdown; charset=utf-8"
    assert response.filename == "paper_source.md"


@pytest.mark.asyncio
async def test_download_document_file_text_pdf_is_not_available(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="document_sources/fake_provider/doc.md",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="user123/source_markdown/doc.md",
        display_mode="text",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="pdf file not available") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_download_document_file_blocks_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="../outside.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_download_document_file_invalid_uuid_returns_400(monkeypatch):
    _mock_session(monkeypatch, doc=None)

    with pytest.raises(HTTPException, match="Invalid document ID format") as exc:
        await documents.download_document_file(
            document_id="not-a-uuid",
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_get_download_info_returns_404_when_document_missing(monkeypatch):
    _mock_session(monkeypatch, doc=None)

    with pytest.raises(HTTPException, match="not found") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_get_download_info_invalid_uuid_returns_400(monkeypatch):
    _mock_session(monkeypatch, doc=None)

    with pytest.raises(HTTPException, match="Invalid document ID format") as exc:
        await documents.get_download_info(
            document_id="not-a-uuid",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_get_download_info_sanitizes_unexpected_error(monkeypatch, caplog):
    def _raise_session():
        raise RuntimeError("storage exploded")

    monkeypatch.setattr(documents, "SessionLocal", _raise_session)
    caplog.set_level(logging.ERROR, logger=documents.logger.name)

    with pytest.raises(HTTPException) as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 500
    assert exc.value.detail == "Failed to get download info"
    assert "storage exploded" in caplog.text


@pytest.mark.asyncio
async def test_download_document_file_sanitizes_unexpected_error(monkeypatch, caplog):
    def _raise_session():
        raise RuntimeError("download exploded")

    monkeypatch.setattr(documents, "SessionLocal", _raise_session)
    caplog.set_level(logging.ERROR, logger=documents.logger.name)

    with pytest.raises(HTTPException) as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdf",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 500
    assert exc.value.detail == "Failed to download file"
    assert "download exploded" in caplog.text


@pytest.mark.asyncio
async def test_get_download_info_returns_403_for_cross_user_access(monkeypatch):
    doc = _doc(
        id=_DOC_ID,
        user_id=99,
        file_path="user123/original.pdf",
        pdfx_json_path="user123/pdfx_json/doc.json",
        processed_json_path="user123/processed_json/doc.json",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="permission") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_get_download_info_reports_file_availability_and_sizes(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123"
    (user_dir / "pdfx_json").mkdir(parents=True)
    (user_dir / "processed_json").mkdir(parents=True)
    (user_dir / "original.pdf").write_bytes(b"%PDF-1.7")
    (user_dir / "pdfx_json" / "doc.json").write_text('{"raw": true}')
    (user_dir / "processed_json" / "doc.json").write_text('{"processed": true}')

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="user123/original.pdf",
        pdfx_json_path="user123/pdfx_json/doc.json",
        processed_json_path="user123/processed_json/doc.json",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    payload = await documents.get_download_info(
        document_id=_DOC_ID,
        user={"sub": "user123"},
    )

    assert payload["pdf_available"] is True
    assert payload["pdfx_json_available"] is True
    assert payload["processed_json_available"] is True
    assert payload["pdf_size"] > 0
    assert payload["pdfx_json_size"] > 0
    assert payload["processed_json_size"] > 0
    assert payload["filename"] == "paper.pdf"
    assert payload["source_provenance"] is None


@pytest.mark.asyncio
async def test_get_download_info_reports_text_source_markdown(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123" / "source_markdown"
    user_dir.mkdir(parents=True)
    (user_dir / "doc.md").write_text("# Provider Markdown\n")

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="document_sources/fake_provider/doc.md",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="user123/source_markdown/doc.md",
        display_mode="text",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    payload = await documents.get_download_info(
        document_id=_DOC_ID,
        user={"sub": "user123"},
    )

    assert payload["viewer_mode"] == "text"
    assert payload["pdf_available"] is False
    assert payload["pdf_size"] is None
    assert payload["source_markdown_available"] is True
    assert payload["source_markdown_size"] > 0


@pytest.mark.asyncio
async def test_get_download_info_reports_pdf_backed_provider_markdown(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    user_dir = tmp_path / "user123"
    (user_dir / "11111111-1111-1111-1111-111111111111").mkdir(parents=True)
    (user_dir / "source_markdown").mkdir(parents=True)
    (user_dir / "11111111-1111-1111-1111-111111111111" / "paper.pdf").write_bytes(b"%PDF-1.7 provider")
    (user_dir / "source_markdown" / "doc.md").write_text("# Provider Markdown\n")

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="user123/11111111-1111-1111-1111-111111111111/paper.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="user123/source_markdown/doc.md",
        filename="paper.pdf",
        source_provider="abc_literature",
        source_provider_reference_id="ref-123",
        source_provider_reference_curie="AGRKB:101",
        source_provider_source_file_id="source-pdf-1",
        source_provider_pdf_artifact_id="source-pdf-1",
        source_provider_converted_artifact_id="converted-md-1",
        source_external_ids={"pmid": "12345"},
        source_md5="abc123",
        source_file_class="converted_merged_nxml",
        source_file_extension="md",
        source_artifact_status="ready",
        source_import_status="imported",
        source_imported_at=None,
        source_access_scope="restricted",
        source_access_group_ids=["FB"],
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    payload = await documents.get_download_info(
        document_id=_DOC_ID,
        user={"sub": "user123"},
    )

    assert payload["viewer_mode"] == "local_pdf"
    assert payload["pdf_available"] is True
    assert payload["pdf_size"] > 0
    assert payload["source_markdown_available"] is True
    assert payload["source_markdown_size"] > 0
    assert payload["source_provenance"] == {
        "provider": "abc_literature",
        "provider_metadata": {
            "display_label": "ABC Literature",
            "short_label": "ABC",
            "identifier_help_label": (
                "PMID, PubMed ID, AGRKB, or ABC identifiers; comma or newline separated."
            ),
            "identifier_examples": [
                "PMID:23970418",
                "PubMed ID 23970418",
                "AGRKB:101000000055784",
            ],
            "reference_label_priority": [
                "external_ids.fbrf",
                "reference_curie",
                "reference_id",
                "external_ids.pmid",
                "external_ids.pmcid",
                "external_ids.doi",
                "source_md5",
            ],
        },
        "reference_id": "ref-123",
        "reference_curie": "AGRKB:101",
        "source_file_id": "source-pdf-1",
        "pdf_artifact_id": "source-pdf-1",
        "converted_artifact_id": "converted-md-1",
        "source_md5": "abc123",
        "file_class": "converted_merged_nxml",
        "file_extension": "md",
        "artifact_status": "ready",
        "import_status": "imported",
        "access_scope": "restricted",
        "viewer_mode": "local_pdf",
        "external_ids": {"pmid": "12345"},
        "access_group_ids": ["FB"],
    }


@pytest.mark.asyncio
async def test_get_download_info_handles_missing_optional_paths(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path=None,
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    payload = await documents.get_download_info(
        document_id=_DOC_ID,
        user={"sub": "user123"},
    )

    assert payload["pdf_available"] is False
    assert payload["pdfx_json_available"] is False
    assert payload["processed_json_available"] is False
    assert payload["pdf_size"] is None
    assert payload["pdfx_json_size"] is None
    assert payload["processed_json_size"] is None


@pytest.mark.asyncio
async def test_get_download_info_blocks_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="../outside.pdf",
        pdfx_json_path=None,
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_download_document_file_blocks_pdfx_json_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path="../outside.json",
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="pdfx_json",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_download_document_file_blocks_processed_json_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path=None,
        processed_json_path="../outside.json",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="processed_json",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_get_download_info_blocks_pdfx_json_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path="../outside.json",
        processed_json_path=None,
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_get_download_info_blocks_processed_json_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path=None,
        pdfx_json_path=None,
        processed_json_path="../outside.json",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_download_document_file_blocks_source_markdown_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="document_sources/fake_provider/doc.md",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="../outside.md",
        display_mode="text",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID,
            file_type="source_markdown",
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.mark.asyncio
async def test_get_download_info_blocks_source_markdown_path_traversal(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)

    doc = _doc(
        id=_DOC_ID,
        user_id=1,
        file_path="document_sources/fake_provider/doc.md",
        pdfx_json_path=None,
        processed_json_path=None,
        source_markdown_path="../outside.md",
        display_mode="text",
        filename="paper.pdf",
    )
    _mock_session(monkeypatch, doc=doc, user_id=1)

    with pytest.raises(HTTPException, match="Access denied") as exc:
        await documents.get_download_info(
            document_id=_DOC_ID,
            user={"sub": "user123"},
        )

    assert exc.value.status_code == 403


@pytest.fixture(autouse=True)
def async_provisioning_boundary(monkeypatch):
    async def provision(principal):
        return documents.provision_user(None, principal)
    monkeypatch.setattr(documents, "provision_user_async", provision)


def _supplements_only_doc():
    from tests.pdf_document_test_support import new_supplements_only_paper

    return new_supplements_only_paper(
        id=_DOC_ID, user_id=1, filename="supplements-only-paper", document_kind="library"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("file_type", ["pdf", "pdfx_json", "processed_json", "source_markdown"])
async def test_a_paper_without_a_main_file_has_no_main_file_download(monkeypatch, tmp_path, file_type):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)
    _mock_session(monkeypatch, doc=_supplements_only_doc(), user_id=1)

    with pytest.raises(HTTPException, match="file not available") as exc:
        await documents.download_document_file(
            document_id=_DOC_ID, file_type=file_type, user={"sub": "user123"},
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_download_info_of_a_paper_without_a_main_file_lists_nothing(monkeypatch, tmp_path):
    _patch_runtime_pdf_storage_path(monkeypatch, tmp_path)
    _mock_session(monkeypatch, doc=_supplements_only_doc(), user_id=1)

    info = await documents.get_download_info(document_id=_DOC_ID, user={"sub": "user123"})

    assert info["viewer_mode"] is None
    assert info["filename"] == "supplements-only-paper"
    assert not any(value for key, value in info.items() if key.endswith("_available"))
    assert info["source_provenance"] is None
