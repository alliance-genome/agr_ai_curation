"""Resume an owned supplement selection with the current request's authorization."""

from uuid import UUID

from fastapi import BackgroundTasks

from src.lib.document_files.supplement_upload import (
    ProviderUploadedSupplementJobRequest,
    run_provider_uploaded_supplement_job,
)
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.registry import get_configured_document_source_provider
from src.lib.document_sources.supplement_add import start_add_wait
from src.lib.document_sources.supplement_plan import ChosenSupplement, SupplementPlan
from src.lib.observability.background_tasks import add_observed_background_task
from src.lib.openai_agents.config import (
    get_document_supplement_wait_max_lifetime_seconds,
)
from src.lib.pdf_jobs.service import ResumedWait, uploaded_wait_spool_path, wait_attempt


def schedule_resumed_wait(
    claim: ResumedWait,
    context: DocumentSourceRequestContext,
    login_expires_at: float | None,
    subject: str,
    background_tasks: BackgroundTasks,
) -> None:
    job = claim.job
    metadata = job.metadata
    assert metadata is not None
    entries = metadata["supplements"]
    deadline = (
        job.created_at.timestamp() + get_document_supplement_wait_max_lifetime_seconds()
    )
    uploaded = claim.uploaded_supplement
    if uploaded is not None:
        (entry,) = entries
        job_id = UUID(job.job_id)
        request = ProviderUploadedSupplementJobRequest(
            job_id=job_id,
            document_id=UUID(job.document_id),
            user_id=subject,
            owner_user_id=job.user_id,
            context=context,
            display_name=entry["display_name"],
            provider_file_id=entry["provider_file_id"],
            spooled_pdf_path=uploaded_wait_spool_path(job_id)
            if uploaded["file_extension"] == "pdf"
            else None,
            **{**uploaded, "file_id": UUID(uploaded["file_id"])},
        )
        add_observed_background_task(
            background_tasks,
            run_provider_uploaded_supplement_job,
            request,
            resume_attempt=claim.attempt,
            lifetime_ends_at=deadline,
            provider_factory=lambda: get_configured_document_source_provider(
                metadata["document_source"]["provider"]
            ),
            task_name="manual_supplement_provider_conversion",
        )
        return

    chosen = tuple(
        ChosenSupplement(provider_file_id=key, **value)
        for key, value in claim.selection_checksums.items()
    )
    plan = SupplementPlan(
        chosen=chosen,
        request_context=context,
        login_expires_at=login_expires_at,
        owner_user_id=job.user_id,
    )
    token = wait_attempt.set(claim.attempt)
    try:
        start_add_wait(
            job.job_id,
            job.document_id,
            plan,
            resume_entries=entries,
            resume_outage_counts=claim.outage_counts,
            lifetime_ends_at=deadline,
        )
    finally:
        wait_attempt.reset(token)
