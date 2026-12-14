"""What the cancel endpoint tells the curator (KANBAN-1976 / ALL-1460, P7w).

A cancel of a provider wait that no task is polling is finalized in the same
call, so the endpoint must report the curator's own cancel, not "already
terminal". All values are made up.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest

from src.api import pdf_jobs as api
from src.schemas.pdf_jobs import PdfJobResponse


def _job(status: str) -> PdfJobResponse:
    now = datetime.now(timezone.utc)
    return PdfJobResponse(
        job_id=str(uuid4()), document_id=str(uuid4()), user_id=7, status=status,
        created_at=now, updated_at=now,
    )


async def _cancel(monkeypatch, before: str, after: str):
    async def _user_id(_user):
        return 7

    monkeypatch.setattr(api, "_resolve_db_user_id", _user_id)
    monkeypatch.setattr(api.job_service, "get_job", lambda **_kwargs: _job(before))
    monkeypatch.setattr(api.job_service, "request_cancel", lambda **_kwargs: _job(after))
    return await api.cancel_pdf_job(job_id=str(uuid4()), user={"sub": "curator"})


@pytest.mark.asyncio
async def test_a_cancel_that_ended_a_stopped_wait_is_reported_as_a_cancel(monkeypatch):
    response = await _cancel(monkeypatch, before="running", after="cancelled")

    assert response.message == "Import cancelled. It had already stopped running, so it was ended now."


@pytest.mark.asyncio
async def test_a_cancel_of_a_living_job_is_still_a_request(monkeypatch):
    response = await _cancel(monkeypatch, before="running", after="cancel_requested")

    assert response.message == (
        "Cancellation requested; background processing termination is best-effort"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_a_job_that_was_already_terminal_still_says_so(monkeypatch, status):
    response = await _cancel(monkeypatch, before=status, after=status)

    assert response.message == f"Job already terminal ({status}); no cancellation needed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_commit", ["cancellation", "cleanup"])
async def test_cancel_propagates_database_errors_even_when_they_are_oserrors(monkeypatch, failed_commit):
    from src.models.sql.pdf_processing_job import PdfProcessingJob

    job = PdfProcessingJob(
        id=uuid4(), document_id=uuid4(), user_id=7, status="paused",
        created_at=datetime.now(timezone.utc), metadata_json={"upload_mode": "provider_conversion"},
    )
    session = Mock()
    session.execute.return_value.scalar_one_or_none.side_effect = [job, None]
    session.scalar.return_value = job.id
    failure = OSError("database unavailable")
    session.commit.side_effect = [failure] if failed_commit == "cancellation" else [None, failure]
    monkeypatch.setattr(api, "_resolve_db_user_id", AsyncMock(return_value=7))
    monkeypatch.setattr(api.job_service, "get_job", Mock(return_value=_job("paused")))
    monkeypatch.setattr(api.job_service, "SessionLocal", Mock(return_value=session))
    unlink = Mock()
    report = Mock()
    monkeypatch.setattr(api.job_service, "unlink_wait_spool", unlink)
    monkeypatch.setattr(api.job_service, "report_runtime_exception", report)

    with pytest.raises(OSError, match="database unavailable"):
        await api.cancel_pdf_job(job_id=str(job.id), user={"sub": "curator"})
    if failed_commit == "cancellation":
        unlink.assert_not_called()
    else:
        unlink.assert_called_once_with(job.id)
    report.assert_not_called()


@pytest.mark.asyncio
async def test_resume_requires_a_curator_bearer_before_claiming(monkeypatch):
    from fastapi import BackgroundTasks, HTTPException, Request
    from src.lib.document_sources.access import DocumentSourceRequestContext
    from src.lib.document_sources.models import ProviderBearerKind

    monkeypatch.setattr("src.lib.pdf_jobs.upload_intake_service.external_document_source_import_enabled", lambda: True)
    monkeypatch.setattr(api, "_resolve_db_user_id", AsyncMock(return_value=7))
    monkeypatch.setattr("src.lib.document_sources.access.build_document_source_request_context",
                        AsyncMock(return_value=DocumentSourceRequestContext((), (), ProviderBearerKind.CURATOR)))
    claim = Mock()
    monkeypatch.setattr(api.job_service, "claim_paused_wait", claim)
    with pytest.raises(HTTPException) as error:
        await api.resume_pdf_job(Request({"type": "http", "headers": []}), BackgroundTasks(), str(uuid4()), {"sub": "user"})
    assert error.value.status_code == 401
    claim.assert_not_called()
    assert api._normalize_status_filters(["paused"]) == ["paused"]
