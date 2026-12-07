"""Following a provider's conversion of the supplements a curator chose.

``classify_conversion_answer`` says, from one conversion answer and a fresh file
listing, where each chosen supplement stands. It reads only structured fields:
the listing's converted texts, the provider's per-file statuses (by provider
file id) and the answer's overall status. The provider's free-text errors are
never read, so a cause the provider states only in words (its group rule, its
size limits) is not known here.

``run_supplement_stage`` is the supplement stage of an import (KANBAN-1976 /
ALL-1460, P7b): after the main paper is ready, it waits for the provider to
convert the chosen supplements, then adds the converted ones in one write. The
poll loop reads conversion status and then the current file listing. An Add Files job may first
request conversion once for its revalidated selection. ``start_supplement_stage`` runs it as its own in-process
task, so the next paper of the request starts meanwhile.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Protocol
from uuid import UUID

from src.lib.document_sources.file_listing import FileListing, FileListingError
from src.lib.document_sources.file_reasons import FileReason, SupplementState
from src.lib.document_sources.import_selection import poll_conversion_status
from src.lib.document_sources.supplement_conversion import reconcile_waiting_choices, request_supplement_conversion
from src.lib.document_sources.supplement_plan import SupplementPlan
from src.lib.document_sources.models import (
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceMarkdownValidatorUnavailable,
    DocumentSourceProvider,
    DocumentSourceUnavailable,
    SourceAccessScope,
    SourceArtifact,
    SourceConversionFileStatus,
    SourceConversionResult,
    SourceConversionStatus,
    SourceReference,
)
from src.lib.document_sources.registry import get_document_source_provider_metadata
from src.lib.exceptions import PDFCancellationError
from src.lib.openai_agents.config import (
    get_document_source_listing_max_failed_reads,
    get_document_source_max_polls_per_wait,
    get_document_source_provider,
    get_document_supplement_add_reserve_seconds,
    get_document_supplement_listing_poll_seconds,
    get_document_supplement_max_concurrent_waits,
    get_document_supplement_wait_timeout_seconds,
    get_document_supplement_wait_max_lifetime_seconds,
)
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error
from src.lib.pdf_jobs import service as pdf_job_service
from src.models.pipeline import ProcessingStage
from src.models.sql.pdf_processing_job import PdfJobStatus
from src.services.processing_status_policy import TERMINAL_PDF_JOB_STATUSES

logger = logging.getLogger(__name__)

# The listing has converted text for the file: it can be added.
CONVERTED = "converted"
# The provider is still working and has not reported on the file.
WAITING = "waiting"

class UnclassifiableConversionAnswer(ValueError):
    """The answer's overall status is neither running nor final."""


def classify_conversion_answer(
    answer: SourceConversionResult,
    file_statuses: Mapping[str, SourceConversionFileStatus],
    chosen_provider_file_ids: Iterable[str],
    listing: FileListing,
) -> dict[str, str]:
    """Per chosen supplement: ``converted``, ``waiting`` or the reason it is not converted.

    ``file_statuses`` is the provider's ``conversion_file_statuses(answer)``;
    ``listing`` is listed after ``answer`` was received.

    - ``converted``: the listing has converted text for the file.
    - ``provider_conversion_failed``: the provider reported a failure for the file.
    - ``waiting``: the provider is still running.
    - ``provider_not_converted``: the answer is final and the file has neither.
    """

    if answer.status is SourceConversionStatus.RUNNING:
        final = False
    elif answer.status.is_final:
        final = True
    else:
        raise UnclassifiableConversionAnswer(
            f"Conversion answer status {answer.status.value!r} is neither running nor final"
        )
    converted = {
        listed.provider_file_id
        for listed in listing.files
        if listed.converted_text_id is not None
    }
    classified: dict[str, str] = {}
    for provider_file_id in chosen_provider_file_ids:
        if provider_file_id in converted:
            classified[provider_file_id] = CONVERTED
        elif file_statuses.get(provider_file_id) is SourceConversionFileStatus.FAILED:
            classified[provider_file_id] = FileReason.PROVIDER_CONVERSION_FAILED.value
        elif not final:
            classified[provider_file_id] = WAITING
        else:
            classified[provider_file_id] = FileReason.PROVIDER_NOT_CONVERTED.value
    return classified


# --- The supplement stage -----------------------------------------------------

# Curator-facing job message when the stage itself fails unexpectedly; the main
# paper stays usable. Approved wording (Chris, 23 Nov 2026, card 39).
SUPPLEMENT_STAGE_FAILED_MESSAGE = "The main paper is ready, but its supplements could not be added."


class StageOutcomes(Protocol):
    """How the stage ends the import's job (the execution service implements it)."""

    async def completed(self) -> bool: ...

    async def cancelled(self) -> None: ...

    async def failed(self, message: str) -> None: ...


@dataclass(frozen=True, slots=True)
class SupplementJobOutcomes:
    job_id: str

    async def completed(self) -> bool:
        completed_job = await asyncio.to_thread(
            pdf_job_service.mark_completed, job_id=self.job_id,
            message="Supplements finished",
        )
        return completed_job is not None and completed_job.status == PdfJobStatus.COMPLETED.value

    async def cancelled(self) -> None:
        await asyncio.to_thread(
            pdf_job_service.mark_cancelled, job_id=self.job_id,
            reason="Processing cancelled by user request",
        )

    async def failed(self, message: str) -> None:
        await asyncio.to_thread(
            pdf_job_service.mark_failed, job_id=self.job_id,
            message=message, stage=ProcessingStage.FAILED.value,
        )


class _StopStage(Exception):
    """The job ended elsewhere or another worker already owns its conversion request."""


_FINAL_STATES = frozenset({SupplementState.ADDED, SupplementState.LEFT_OUT})

_LISTING_OUTAGE_OPERATION = "supplement_stage_listing_unavailable"
_LISTING_OUTAGE_MESSAGE = "Document source unavailable while listing supplements"
_OUTAGE_PHASE_INITIAL_LISTING = "initial_listing"
_OUTAGE_PHASE_POLL_EXHAUSTED = "poll_exhausted"
_OUTAGE_PHASE_PRE_ADD_REVALIDATION = "pre_add_revalidation"


@dataclass(slots=True)
class _ListingOutage:
    """Terminal listing outage evidence accumulated during one supplement stage."""

    phase: str | None = None
    left_out_ids: set[str] = field(default_factory=set)
    failed_reads_by_phase: dict[str, int] = field(default_factory=dict)

    def record(
        self,
        *,
        phase: str,
        left_out_ids: Iterable[str],
        failed_reads: int,
    ) -> None:
        ids = tuple(left_out_ids)
        if not ids:
            return
        if self.phase is None:
            self.phase = phase
        self.left_out_ids.update(ids)
        self.failed_reads_by_phase[phase] = max(
            self.failed_reads_by_phase.get(phase, 0),
            failed_reads,
        )

    @property
    def unavailable_count(self) -> int:
        return len(self.left_out_ids)

    @property
    def failed_read_count(self) -> int:
        return sum(self.failed_reads_by_phase.values())


def _report_listing_outage(
    *,
    phase: str,
    provider_id: str | None,
    chosen_count: int,
    added_count: int,
    unavailable_count: int,
    failed_read_count: int,
) -> None:
    """Best-effort sanitized Sentry warning when a terminal listing outage leaves files out."""
    logger.warning(
        "Supplement stage listing outage left %d of %d chosen file(s) out (phase=%s, failed_reads=%d)",
        unavailable_count,
        chosen_count,
        phase,
        failed_read_count,
        extra={"sentry_skip_event": True},
    )
    tags: dict[str, str] = {
        "failure_category": "dependency_outage",
        "failure_type": DocumentSourceUnavailable.__name__,
        "phase": phase,
    }
    resolved_provider = provider_id.strip() if isinstance(provider_id, str) else ""
    if resolved_provider:
        tags["provider"] = resolved_provider
    try:
        report_runtime_exception(
            sanitized_runtime_error(_LISTING_OUTAGE_MESSAGE),
            component="document_sources",
            operation=_LISTING_OUTAGE_OPERATION,
            level="warning",
            tags=tags,
            context={
                "chosen_count": chosen_count,
                "added_count": added_count,
                "unavailable_count": unavailable_count,
                "failed_read_count": failed_read_count,
            },
            fingerprint=[_LISTING_OUTAGE_OPERATION, phase],
            include_request=False,
        )
    except Exception:
        logger.warning(
            "Supplement listing outage reporting unavailable",
            extra={"sentry_skip_event": True},
        )


def _maybe_report_listing_outage(
    *,
    stage: _Stage,
    provider: DocumentSourceProvider,
    outage: _ListingOutage,
) -> None:
    if outage.phase is None or outage.unavailable_count <= 0:
        return
    _report_listing_outage(
        phase=outage.phase,
        provider_id=getattr(provider, "provider_id", None),
        chosen_count=len(stage.entries),
        added_count=len(stage.ids_in(SupplementState.ADDED)),
        unavailable_count=outage.unavailable_count,
        failed_read_count=outage.failed_read_count,
    )


@dataclass(slots=True)
class _Entry:
    provider_file_id: str
    display_name: str | None
    state: SupplementState
    reason_code: str | None = None
    observed_at: str | None = None
    file_id: str | None = None
    converted_md5: str | None = None
    md5: str | None = None
    measured_value: int | None = None
    limit_value: int | None = None

    def as_metadata(self) -> dict[str, Any]:
        return {
            "provider_file_id": self.provider_file_id,
            "display_name": self.display_name,
            "state": self.state.value,
            "reason_code": self.reason_code,
            "observed_at": self.observed_at,
            "file_id": self.file_id,
            "measured_value": self.measured_value,
            "limit_value": self.limit_value,
        }


def _iso(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).isoformat()


def _clean_display_name(value: str | None) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def queued_entries(plan: SupplementPlan) -> list[dict[str, Any]]:
    """Initial per-file entries recorded when an import with supplements is accepted."""

    return [
        _Entry(
            provider_file_id=chosen.provider_file_id,
            display_name=_clean_display_name(chosen.display_name),
            state=SupplementState.QUEUED,
            reason_code=None,
            observed_at=None,
        ).as_metadata()
        for chosen in plan.chosen
    ]


class _Stage:
    """One import's supplement stage: its entries, its job writes and its limits."""

    def __init__(self, *, job_id: str, plan: SupplementPlan, main_ready_at: float,
                 clock: Callable[[], float]):
        self.job_id = job_id
        self.plan = plan
        self.clock = clock
        self.entries: dict[str, _Entry] = {}
        self.login_cutoff = (
            plan.login_expires_at - get_document_supplement_add_reserve_seconds()
            if plan.login_expires_at is not None
            else None
        )
        self.wait_ends_at = main_ready_at + get_document_supplement_wait_timeout_seconds()
        if self.login_cutoff is not None:
            self.wait_ends_at = min(self.wait_ends_at, self.login_cutoff)

    def login_ended(self) -> bool:
        return self.login_cutoff is not None and self.clock() >= self.login_cutoff

    def login_gone(self) -> bool:
        """The login itself has expired: nothing may be asked of the provider with it."""
        return self.plan.login_expires_at is not None and self.clock() >= self.plan.login_expires_at

    async def checkpoint(self, stage: str | None = None) -> None:
        job = await asyncio.to_thread(
            pdf_job_service.get_job_by_id, job_id=self.job_id, reconcile_stale=False
        )
        if job is None or job.status in TERMINAL_PDF_JOB_STATUSES or job.status == PdfJobStatus.PAUSED.value:
            raise _StopStage()
        if job.cancel_requested:
            raise PDFCancellationError("Processing cancelled by user request")

    async def ended_elsewhere(self) -> bool:
        """Whether the job was made terminal outside this stage (a delete, a dead-wait cancel)."""
        job = await asyncio.to_thread(
            pdf_job_service.get_job_by_id, job_id=self.job_id, reconcile_stale=False
        )
        return job is None or job.status in TERMINAL_PDF_JOB_STATUSES or job.status == PdfJobStatus.PAUSED.value

    async def record(self, stage: str, message: str, *, error_code: str | None = None) -> None:
        metadata: dict[str, Any] = {
            "supplements": [entry.as_metadata() for entry in self.entries.values()],
            "supplement_wait_ends_at": _iso(self.wait_ends_at),
        }
        if error_code is not None:
            metadata["error_code"] = error_code
        updated = await asyncio.to_thread(
            pdf_job_service.update_progress,
            job_id=self.job_id,
            stage=stage,
            message=message,
            status="running",
            metadata=metadata,
        )
        if updated is not None and updated.status in TERMINAL_PDF_JOB_STATUSES:
            raise _StopStage()

    def leave_out(self, provider_file_id: str, reason: FileReason | str, *,
                  measured_value: int | None = None, limit_value: int | None = None) -> None:
        entry = self.entries[provider_file_id]
        entry.state = SupplementState.LEFT_OUT
        entry.reason_code = reason.value if isinstance(reason, FileReason) else reason
        entry.observed_at = _iso(self.clock())
        entry.measured_value = measured_value
        entry.limit_value = limit_value

    def ids_in(self, *states: SupplementState) -> list[str]:
        return [key for key, entry in self.entries.items() if entry.state in states]

    def end_unfinished(self, reason: FileReason) -> None:
        for provider_file_id in [
            key for key, entry in self.entries.items() if entry.state not in _FINAL_STATES
        ]:
            self.leave_out(provider_file_id, reason)

    async def request_chosen_conversion(
        self, provider: DocumentSourceProvider, listing: FileListing,
    ) -> SourceConversionResult | None:
        """Revalidate an Add Files selection before its one reference-wide request."""
        choices, refused = reconcile_waiting_choices(self.plan.chosen, listing)
        for file_id, reason in refused.items():
            self.leave_out(file_id, reason)
        for item in choices:
            entry = self.entries[item.provider_file_id]
            if entry.state is SupplementState.WAITING and item.converted_md5 is not None:
                entry.converted_md5 = item.converted_md5
                entry.state = SupplementState.QUEUED
        waiting = self.ids_in(SupplementState.WAITING)
        if not waiting or self.clock() >= self.wait_ends_at:
            return None
        await self.checkpoint()
        assert listing.reference is not None
        claimed = await asyncio.to_thread(
            pdf_job_service.record_provider_conversion_request, job_id=self.job_id,
        )
        if not claimed:
            raise _StopStage()
        answer, refusal = await request_supplement_conversion(provider, listing.reference, self.plan.request_context)
        if refusal is not None:
            for file_id in waiting:
                self.leave_out(file_id, refusal)
        return answer

    def apply_answer(
        self, provider: DocumentSourceProvider, answer: SourceConversionResult, listing: FileListing,
    ) -> None:
        waiting = self.ids_in(SupplementState.WAITING)
        try:
            classified = classify_conversion_answer(answer, provider.conversion_file_statuses(answer), waiting, listing)
        except (DocumentSourceError, UnclassifiableConversionAnswer):
            for file_id in waiting:
                self.leave_out(file_id, FileReason.PROVIDER_ANSWER_UNKNOWN)
        else:
            self.apply(classified, listing)

    def apply(self, classified: Mapping[str, str], listing: FileListing) -> None:
        listed = {item.provider_file_id: item for item in listing.files}
        for provider_file_id, outcome in classified.items():
            if outcome == CONVERTED:
                entry = self.entries[provider_file_id]
                entry.state = SupplementState.QUEUED
                entry.converted_md5 = listed[provider_file_id].converted_md5
            elif outcome != WAITING:
                self.leave_out(provider_file_id, outcome)


async def run_supplement_stage(
    *,
    job_id: str,
    document_id: str,
    owner_user_id: int,
    plan: SupplementPlan,
    conversion_requested: bool,
    last_answer: SourceConversionResult | None,
    main_ready_at: float,
    provider: DocumentSourceProvider,
    weaviate_client: Any,
    outcomes: StageOutcomes,
    list_files: Callable[..., Awaitable[FileListing]],
    list_files_from_artifacts: Callable[..., Awaitable[FileListing]],
    add_files: Callable[..., Awaitable[Any]],
    request_for_add: bool = False,
    resume_entries: list[dict] | None = None,
    lifetime_ends_at: float | None = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Wait for the provider to convert the chosen supplements, then add the converted ones.

    Runs under its own job (the paper is already ``completed``; its status never
    depends on this). Add Files can request conversion once before polling.
    If the provider's last answer was already final, the stage classifies
    the chosen files once from it; otherwise it reads the provider's read-only
    conversion status and file listing every ``DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS``.
    Every entry ends added or left out with a reason.
    """

    stage = _Stage(job_id=job_id, plan=plan, main_ready_at=main_ready_at, clock=clock)
    lifetime_end = (main_ready_at + get_document_supplement_wait_max_lifetime_seconds()
                    if lifetime_ends_at is None else lifetime_ends_at)
    stage.wait_ends_at = min(stage.wait_ends_at, lifetime_end)
    for chosen in plan.chosen:
        stage.entries[chosen.provider_file_id] = _Entry(
            provider_file_id=chosen.provider_file_id,
            display_name=_clean_display_name(chosen.display_name),
            state=(
                SupplementState.QUEUED
                if chosen.converted_md5 is not None
                else SupplementState.WAITING
            ),
            converted_md5=chosen.converted_md5,
            md5=chosen.md5,
        )

    if resume_entries is not None:
        checksums = plan.selection_checksums()
        for saved in resume_entries:
            entry = _Entry(**{**saved, "state": SupplementState(saved["state"])})
            if entry.state not in _FINAL_STATES:
                selected = checksums[entry.provider_file_id]
                entry.md5 = selected["md5"]
                entry.converted_md5 = selected["converted_md5"]
                entry.state = SupplementState.WAITING if entry.converted_md5 is None else SupplementState.QUEUED
            stage.entries[entry.provider_file_id] = entry

    if plan.conversion_refusal not in (None, FileReason.LOGIN_EXPIRED):
        for file_id in stage.ids_in(SupplementState.WAITING):
            stage.leave_out(file_id, plan.conversion_refusal)

    try:
        await stage.checkpoint()
        if clock() >= lifetime_end:
            stage.end_unfinished(FileReason.NOT_CONVERTED_IN_TIME)
            await stage.record(pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE, "Supplement wait expired")
            await outcomes.completed()
            return
        time_used_up = clock() >= stage.wait_ends_at
        if plan.conversion_refusal is FileReason.LOGIN_EXPIRED or (time_used_up and stage.login_ended()):
            raise DocumentSourceLoginExpired("Curator sign-in expired")

        outage = _ListingOutage()
        initial_failed_reads = 0
        initial_listing_unavailable = False
        revalidation_failed_reads = 0

        async def read_listing(answer: SourceConversionResult | None) -> FileListing:
            nonlocal initial_failed_reads
            initial_failed_reads = 0
            while True:
                try:
                    return await list_files(
                        UUID(document_id), owner_user_id=owner_user_id, provider=provider,
                        context=plan.request_context, conversion_result=answer, caller_reports_download_outages=True,
                    )
                except DocumentSourceUnavailable:
                    initial_failed_reads += 1
                    remaining = stage.wait_ends_at - clock()
                    if initial_failed_reads >= get_document_source_listing_max_failed_reads() or remaining <= 0:
                        raise
                    await sleep(min(remaining, get_document_supplement_listing_poll_seconds()))
                    await stage.checkpoint()
                    if stage.login_ended():
                        raise DocumentSourceLoginExpired("Curator sign-in expired") from None
                    if clock() >= stage.wait_ends_at:
                        raise

        try:
            listing = await read_listing(last_answer)
            if request_for_add and resume_entries is None:
                last_answer = await stage.request_chosen_conversion(provider, listing)
                if last_answer is not None:
                    conversion_requested = True
                    listing = await read_listing(last_answer)
                time_used_up = clock() >= stage.wait_ends_at
        except DocumentSourceLoginExpired:
            raise
        except DocumentSourceUnavailable:
            listing = None
            initial_listing_unavailable = True
        except DocumentSourceError:
            listing = None
        if listing is not None:
            names = {
                item.provider_file_id: _clean_display_name(item.display_name)
                for item in listing.files
            }
            for entry in stage.entries.values():
                entry.display_name = names.get(entry.provider_file_id) or entry.display_name
        if stage.ids_in(SupplementState.WAITING):
            await stage.record(
                pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                _waiting_message(stage, provider_id=getattr(provider, "provider_id", None)),
            )

        if time_used_up:
            # The wait time was used up (for example while queued) but the login is
            # valid: no conversion request and no polling; files the provider has
            # already converted (by the one read-only listing above) are added, the
            # rest end ``wait_limit_reached``.
            if listing is not None:
                stage.apply(_converted_in(listing, stage.ids_in(SupplementState.WAITING)), listing)
            else:
                queued = stage.ids_in(SupplementState.QUEUED)
                if initial_listing_unavailable:
                    outage.record(
                        phase=_OUTAGE_PHASE_INITIAL_LISTING,
                        left_out_ids=queued,
                        failed_reads=initial_failed_reads,
                    )
                for provider_file_id in queued:
                    stage.leave_out(provider_file_id, FileReason.SOURCE_UNAVAILABLE)
            waiting = stage.ids_in(SupplementState.WAITING)
            if initial_listing_unavailable:
                outage.record(
                    phase=_OUTAGE_PHASE_INITIAL_LISTING,
                    left_out_ids=waiting,
                    failed_reads=initial_failed_reads,
                )
            for provider_file_id in waiting:
                stage.leave_out(provider_file_id, FileReason.WAIT_LIMIT_REACHED)
        elif resume_entries is not None and listing is not None:
            listing, revalidation_failed_reads = await _poll_until_done(
                stage=stage, provider=provider, document_id=document_id, owner_user_id=owner_user_id,
                listing=listing, sleep=sleep, list_files_from_artifacts=list_files_from_artifacts,
                outage=outage, resuming=True, initial_retries=initial_failed_reads,
            )
        elif stage.ids_in(SupplementState.WAITING):
            if not conversion_requested or last_answer is None or listing is None:
                # Nothing asked the provider to convert them in this import, or the
                # paper's files cannot be listed: they are not converted.
                waiting = stage.ids_in(SupplementState.WAITING)
                if initial_listing_unavailable and (resume_entries is not None or request_for_add or (conversion_requested and last_answer is not None)):
                    outage.record(
                        phase=_OUTAGE_PHASE_INITIAL_LISTING,
                        left_out_ids=waiting,
                        failed_reads=initial_failed_reads,
                    )
                for provider_file_id in waiting:
                    stage.leave_out(
                        provider_file_id,
                        FileReason.NOT_CONVERTED_IN_TIME
                        if listing is None
                        else FileReason.PROVIDER_NOT_CONVERTED,
                    )
            elif last_answer.status is not SourceConversionStatus.RUNNING:
                # The main phase already had the provider's final answer:
                # classify once and never ask again.
                stage.apply_answer(provider, last_answer, listing)
            else:
                listing, revalidation_failed_reads = await _poll_until_done(
                    stage=stage, provider=provider,
                    document_id=document_id, owner_user_id=owner_user_id,
                    listing=listing, sleep=sleep,
                    list_files_from_artifacts=list_files_from_artifacts,
                    last_answer=last_answer,
                    outage=outage, initial_retries=initial_failed_reads,
                )

        if clock() >= lifetime_end:
            stage.end_unfinished(FileReason.NOT_CONVERTED_IN_TIME)
        to_add = [stage.entries[key] for key in stage.ids_in(SupplementState.QUEUED)]
        if to_add and stage.login_gone():
            raise DocumentSourceLoginExpired("Curator sign-in expired")
        if to_add and listing is None:
            if initial_listing_unavailable:
                outage.record(
                    phase=_OUTAGE_PHASE_INITIAL_LISTING,
                    left_out_ids=(entry.provider_file_id for entry in to_add),
                    failed_reads=initial_failed_reads,
                )
            elif revalidation_failed_reads:
                outage.record(
                    phase=_OUTAGE_PHASE_PRE_ADD_REVALIDATION,
                    left_out_ids=(entry.provider_file_id for entry in to_add),
                    failed_reads=revalidation_failed_reads,
                )
            stage.end_unfinished(FileReason.SOURCE_UNAVAILABLE)
            to_add = []
        if to_add:
            await stage.checkpoint()
            for entry in to_add:
                entry.state = SupplementState.ADDING
            await stage.record(pdf_job_service.ADDING_SUPPLEMENTS_STAGE, "Adding supplements")
            from src.lib.document_sources.supplement_add import ChosenFile, FileRemovalUnfinished

            settled_outcomes: dict[str, Any] = {}
            display_names: dict[str, str | None] = {}
            try:
                result = await add_files(
                    UUID(document_id),
                    owner_user_id,
                    plan.request_context,
                    [
                        ChosenFile(
                            provider_file_id=entry.provider_file_id,
                            md5=entry.md5,
                            converted_md5=entry.converted_md5,
                        )
                        for entry in to_add
                    ],
                    listing=listing,
                    job_id=UUID(job_id),
                    provider=provider,
                    weaviate_client=weaviate_client,
                    stage_checkpoint=stage.checkpoint,
                    settled_outcomes=settled_outcomes,
                    display_names=display_names,
                )
            except FileRemovalUnfinished as refused:
                # An earlier removal on this paper has not finished clearing its row;
                # close the open files cleanly and preserve the named stop code on the
                # job metadata without failing/reporting the stage as a crash.
                stage.end_unfinished(FileReason.PAPER_BUSY_WHEN_READY)
                await stage.checkpoint()
                await stage.record(
                    pdf_job_service.ADDING_SUPPLEMENTS_STAGE,
                    "Supplements finished",
                    error_code=refused.code,
                )
                if await outcomes.completed():
                    _maybe_report_listing_outage(stage=stage, provider=provider, outage=outage)
                return
            except DocumentSourceLoginExpired:
                for outcome in settled_outcomes.values():
                    entry = stage.entries.get(outcome.provider_file_id)
                    if entry is None:
                        continue
                    cleaned_name = _clean_display_name(outcome.display_name)
                    if cleaned_name is not None:
                        entry.display_name = cleaned_name
                    stage.leave_out(
                        outcome.provider_file_id,
                        outcome.reason_code,
                        measured_value=outcome.measured_value,
                        limit_value=outcome.limit_value,
                    )
                for file_id, name in display_names.items():
                    entry = stage.entries.get(file_id)
                    cleaned_name = _clean_display_name(name)
                    if entry is not None and cleaned_name is not None:
                        entry.display_name = cleaned_name
                raise
            except DocumentSourceMarkdownValidatorUnavailable:
                raise
            except DocumentSourceError:
                # The provider failed during the add (its listing or downloads):
                # the add wrote nothing; the files are left out.
                stage.end_unfinished(FileReason.SOURCE_UNAVAILABLE)
            else:
                for outcome in result.files:
                    entry = stage.entries[outcome.provider_file_id]
                    cleaned_name = _clean_display_name(outcome.display_name)
                    if cleaned_name is not None:
                        entry.display_name = cleaned_name
                    if outcome.outcome == "added":
                        entry.state = SupplementState.ADDED
                        entry.file_id = str(outcome.file_id)
                    else:
                        stage.leave_out(
                            outcome.provider_file_id, outcome.reason_code,
                            measured_value=outcome.measured_value,
                            limit_value=outcome.limit_value,
                        )
        await stage.checkpoint()
        await stage.record(pdf_job_service.ADDING_SUPPLEMENTS_STAGE, "Supplements finished")
        if await outcomes.completed():
            _maybe_report_listing_outage(stage=stage, provider=provider, outage=outage)
    except DocumentSourceLoginExpired:
        # The add unwinds its anonymous spools before returning a refused login.
        for key in stage.ids_in(SupplementState.ADDING):
            stage.entries[key].state = SupplementState.QUEUED
        await asyncio.to_thread(pdf_job_service.pause_supplement_wait, job_id=job_id,
                                reason="auth_expired", supplements=[e.as_metadata() for e in stage.entries.values()])
    except (_StopStage, pdf_job_service.WaitAttemptEnded):
        logger.info("Supplement stage worker for job %s stopped", job_id)
    except PDFCancellationError:
        stage.end_unfinished(FileReason.IMPORT_CANCELLED)
        await stage.record(pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE, "Cancelled")
        await outcomes.cancelled()
    except Exception:
        if await stage.ended_elsewhere():
            # The curator ended it meanwhile (deleting the paper, which can make a
            # listing fail): not a failure of the stage, and no report.
            logger.info("Supplement stage of job %s ended: the job was finalized elsewhere", job_id)
            return
        # The stage's own failure: every file still open is left out by name, then
        # the task's guard ends the job and reports it.
        stage.end_unfinished(FileReason.SUPPLEMENT_STAGE_FAILED)
        await stage.record(pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE, "Supplements failed")
        raise


async def _poll_until_done(
    *,
    stage: _Stage,
    provider: DocumentSourceProvider,
    document_id: str,
    owner_user_id: int,
    listing: FileListing,
    sleep: Callable[[float], Awaitable[None]],
    list_files_from_artifacts: Callable[..., Awaitable[FileListing]],
    last_answer: SourceConversionResult | None = None,
    outage: _ListingOutage | None = None,
    resuming: bool = False,
    initial_retries: int = 0,
) -> tuple[FileListing | None, int]:
    """Watch the provider's read-only file listing until every chosen file is converted.

    Each poll reads status, then artifacts using the resolved reference. This
    fresh listing confirms files published concurrently with a terminal status.
    Reuse the rows for access and checksum checks and for pre-add revalidation.
    Transient read failures share the existing consecutive-failure budget.

    Returns the current listing and the number of failed reads on a terminal revalidation outage.
    """

    resolved_reference = listing.reference
    if not isinstance(resolved_reference, SourceReference):
        raise FileListingError("Supplement wait requires a resolved provider reference from its initial listing")
    poll_seconds = get_document_supplement_listing_poll_seconds()
    max_failed_reads = get_document_source_listing_max_failed_reads()
    failed_reads = 0
    unavailable_reads = 0
    poll_exhausted_unavailable = False
    waited = False
    latest_artifacts: list[SourceArtifact] | None = None
    token = stage.plan.request_context.curator_token
    stage.apply(_converted_in(listing, stage.ids_in(SupplementState.WAITING)), listing)
    seen_texts: set[str] = set()
    first_resume_read = resuming
    confirming = False
    # Resume reads immediately. Count that pair and any listing retries against
    # the same configured request cap as the timed polling loop.
    remaining_pairs = get_document_source_max_polls_per_wait() // 2 - initial_retries
    while remaining_pairs > 0 and (first_resume_read or stage.ids_in(SupplementState.WAITING)):
        remaining_pairs -= 1
        await stage.record(
            pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
            _waiting_message(stage, provider_id=getattr(provider, "provider_id", None)),
        )
        remaining = stage.wait_ends_at - stage.clock()
        if remaining <= 0:
            break
        if not first_resume_read:
            waited = True
            await sleep(min(poll_seconds, remaining))
        first_resume_read = False
        await stage.checkpoint()
        if stage.clock() >= stage.wait_ends_at:
            break
        waiting = set(stage.ids_in(SupplementState.WAITING))
        try:
            poll_answer = await poll_conversion_status(
                provider, resolved_reference, request_bearer_token=token, job_id=stage.job_id, document_id=document_id,
            )
            if not isinstance(poll_answer, DocumentSourceUnavailable):
                last_answer = poll_answer
            artifacts = await provider.list_artifacts(resolved_reference, request_bearer_token=token)
            latest_artifacts = artifacts
            new_texts = {
                artifact.artifact_id
                for artifact in artifacts
                if provider.is_listed_converted_supplement_text(artifact)
                and artifact.parent_artifact_id in waiting
                and artifact.artifact_id not in seen_texts
            }
            if new_texts or (
                isinstance(poll_answer, SourceConversionResult)
                and poll_answer.status is not SourceConversionStatus.RUNNING
            ):
                listing = await list_files_from_artifacts(
                    UUID(document_id),
                    owner_user_id=owner_user_id,
                    provider=provider,
                    context=stage.plan.request_context,
                    reference=resolved_reference,
                    artifacts=artifacts,
                    conversion_result=last_answer,
                    caller_reports_download_outages=True,
                )
                latest_artifacts = None
                seen_texts |= new_texts
            if isinstance(poll_answer, DocumentSourceUnavailable):
                stage.apply(_converted_in(listing, waiting), listing)
                if stage.ids_in(SupplementState.WAITING):
                    raise poll_answer
            else:
                if resuming and poll_answer.status in (SourceConversionStatus.FAILED, SourceConversionStatus.NOT_CONVERTED) and not confirming:
                    stage.apply(_converted_in(listing, waiting), listing)
                    confirming = True
                else:
                    stage.apply_answer(provider, poll_answer, listing)
                    confirming = False
        except DocumentSourceLoginExpired:
            raise
        except DocumentSourceError as error:
            failed_reads += 1
            if isinstance(error, DocumentSourceUnavailable):
                unavailable_reads += 1
            if failed_reads >= max_failed_reads:
                poll_exhausted_unavailable = unavailable_reads > 0
                break
            continue
        failed_reads = 0
        unavailable_reads = 0
    if stage.login_ended() and stage.ids_in(SupplementState.WAITING):
        raise DocumentSourceLoginExpired("Curator sign-in expired")
    waiting_left_out = stage.ids_in(SupplementState.WAITING)
    if poll_exhausted_unavailable and outage is not None:
        outage.record(
            phase=_OUTAGE_PHASE_POLL_EXHAUSTED,
            left_out_ids=waiting_left_out,
            failed_reads=failed_reads,
        )
    for provider_file_id in waiting_left_out:
        stage.leave_out(provider_file_id, FileReason.NOT_CONVERTED_IN_TIME)
    queued_ids = set(stage.ids_in(SupplementState.QUEUED))
    if queued_ids and not stage.login_gone():
        # A globally-scoped queued file may depend on reference-level licence
        # metadata that per-poll artifact reads do not re-fetch; revalidate the
        # reference once before adding whenever wall-clock wait time elapsed.
        needs_global_ref_check = waited and (
            any(
                item.provider_file_id in queued_ids
                and item.source_artifact.access_policy.scope is SourceAccessScope.GLOBAL
                for item in listing.files
            )
            or any(
                artifact.artifact_id in queued_ids
                and artifact.access_policy.scope is SourceAccessScope.GLOBAL
                for artifact in (latest_artifacts or ())
            )
        )

        async def revalidate(*, refresh_artifacts: bool) -> FileListing | None:
            reference = resolved_reference
            rows = latest_artifacts
            if needs_global_ref_check:
                lookup = (reference.reference_curie or reference.reference_id or "").strip()
                if not lookup:
                    return None
                reference = await provider.resolve_reference(lookup, request_bearer_token=token)
            # Access or file identity may have changed during a retry delay.
            if refresh_artifacts or reference != resolved_reference:
                rows = await provider.list_artifacts(reference, request_bearer_token=token)
            if rows is None:
                return listing
            return await list_files_from_artifacts(
                UUID(document_id),
                owner_user_id=owner_user_id,
                provider=provider,
                context=stage.plan.request_context,
                reference=reference,
                artifacts=rows,
                conversion_result=last_answer,
                check_unchecked=False,
                caller_reports_download_outages=True,
            )

        if latest_artifacts is not None or needs_global_ref_check:
            revalidation_failures = 0
            while True:
                await stage.checkpoint()
                if stage.login_gone():
                    raise DocumentSourceLoginExpired("Curator sign-in expired")
                try:
                    return await revalidate(refresh_artifacts=revalidation_failures > 0), 0
                except DocumentSourceLoginExpired:
                    raise
                except DocumentSourceUnavailable:
                    revalidation_failures += 1
                    remaining = stage.wait_ends_at - stage.clock()
                    if (
                        failed_reads + revalidation_failures >= max_failed_reads
                        or remaining_pairs <= 0
                        or remaining <= 0
                    ):
                        return None, revalidation_failures
                    await sleep(min(poll_seconds, remaining))
                    if stage.clock() >= stage.wait_ends_at:
                        return None, revalidation_failures
                    remaining_pairs -= 1
                except DocumentSourceError:
                    return None, 0
    return listing, 0


def _converted_in(listing: FileListing, provider_file_ids: Iterable[str]) -> dict[str, str]:
    """The given files the listing shows with readable converted text."""

    converted = {item.provider_file_id for item in listing.files if item.converted_text_id is not None}
    return {key: CONVERTED for key in provider_file_ids if key in converted}


def _provider_short_label(provider_id: str | None = None) -> str:
    """Resolve the provider's short label from canonical registration metadata."""
    resolved_id = (provider_id or get_document_source_provider() or "").strip()
    if resolved_id:
        metadata = get_document_source_provider_metadata(resolved_id)
        if isinstance(metadata, Mapping):
            for key in ("short_label", "display_label"):
                raw = metadata.get(key)
                if isinstance(raw, str) and raw.strip():
                    return raw.strip()
    return "the document source"


def _waiting_message(stage: _Stage, *, provider_id: str | None = None) -> str:
    # Approved wording (Chris, 23 Nov 2026, card 39; the singular for one file too).
    count = len(stage.ids_in(SupplementState.WAITING))
    noun = "supplement" if count == 1 else "supplements"
    provider_label = _provider_short_label(provider_id)
    return (
        f"Main paper ready. Waiting for {provider_label} to convert {count} {noun}; "
        "you can use the paper and leave this page."
    )


# --- Running the stage as its own task ------------------------------------------

_stage_tasks: set[asyncio.Task] = set()
# One semaphore per event loop (asyncio primitives belong to one loop).
_stage_slots: dict[asyncio.AbstractEventLoop, tuple[int, asyncio.Semaphore]] = {}


def _slots() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    size = get_document_supplement_max_concurrent_waits()
    current = _stage_slots.get(loop)
    if current is None or current[0] != size:
        current = (size, asyncio.Semaphore(size))
        _stage_slots.clear()
        _stage_slots[loop] = current
    return current[1]


def start_supplement_stage(
    *,
    job_id: str,
    run: Callable[[], Awaitable[None]],
    outcomes: StageOutcomes,
) -> asyncio.Task:
    """Run one import's supplement stage as its own task, kept referenced until it ends.

    At most ``DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS`` stages run at once in
    this process; the rest queue, recording activity at the poll interval so
    the dead-wait rule and the stale sweep do not take them for dead. A queued
    stage's wait limit still counts from its own main paper's ready time. Created
    inside the import's task, it inherits that task's cost and trace context.
    """

    task = asyncio.create_task(
        _run_guarded(job_id=job_id, run=run, outcomes=outcomes),
        name=f"supplement-stage-{job_id}",
    )
    _stage_tasks.add(task)
    task.add_done_callback(_stage_tasks.discard)
    return task


def _report_stage_failure(
    exc: BaseException,
    *,
    message: str = "Supplement stage failed",
    phase: str | None = None,
) -> None:
    """Best-effort sanitized Sentry report for unexpected supplement-stage failures."""
    tags: dict[str, str] = {"failure_type": type(exc).__name__}
    if phase is not None:
        tags["phase"] = phase
    try:
        report_runtime_exception(
            sanitized_runtime_error(message),
            component="document_sources",
            operation="supplement_stage",
            tags=tags,
            include_request=False,
        )
    except Exception:
        logger.warning(
            "Failed to report supplement stage failure (%s)",
            type(exc).__name__,
            extra={"sentry_skip_event": True},
        )


async def _run_guarded(
    *, job_id: str, run: Callable[[], Awaitable[None]], outcomes: StageOutcomes,
) -> None:
    slots: asyncio.Semaphore | None = None
    slot_acquired = False
    try:
        slots = _slots()
        try:
            await _wait_for_slot(slots, job_id=job_id)
        except _StopStage:
            return
        except PDFCancellationError:
            await outcomes.cancelled()
            return
        slot_acquired = True
        await run()
    except pdf_job_service.WaitAttemptEnded:
        return
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # A failure while queued or running ends the job by name; never a silent task death.
        logger.error(
            "Supplement stage of job %s failed (%s)",
            job_id,
            type(exc).__name__,
            extra={"sentry_skip_event": True},
        )
        _report_stage_failure(exc)
        try:
            await outcomes.failed(SUPPLEMENT_STAGE_FAILED_MESSAGE)
        except Exception as mark_exc:
            logger.error(
                "Failed to mark supplement stage job %s failed (%s)",
                job_id,
                type(mark_exc).__name__,
                extra={"sentry_skip_event": True},
            )
            _report_stage_failure(
                mark_exc,
                message="Supplement stage terminal write failed",
                phase="terminal_write",
            )
    finally:
        if slot_acquired and slots is not None:
            slots.release()


async def _wait_for_slot(
    slots: asyncio.Semaphore, *, job_id: str,
) -> None:
    """Wait for a running slot, in order, recording activity at the poll interval meanwhile.

    One ``acquire`` per waiting stage stays in the semaphore's queue for the
    whole wait, so stages are served in the order they arrived.
    """
    poll_seconds = get_document_supplement_listing_poll_seconds()
    acquiring = asyncio.ensure_future(slots.acquire())
    try:
        while True:
            done, _pending = await asyncio.wait({acquiring}, timeout=poll_seconds)
            if done:
                acquiring.result()
                return
            job = await asyncio.to_thread(
                pdf_job_service.get_job_by_id, job_id=job_id, reconcile_stale=False
            )
            if job is None or job.status in TERMINAL_PDF_JOB_STATUSES or job.status == PdfJobStatus.PAUSED.value:
                raise _StopStage()
            if job.cancel_requested:
                raise PDFCancellationError("Processing cancelled by user request")
            await asyncio.to_thread(
                pdf_job_service.update_progress,
                job_id=job_id,
                stage=pdf_job_service.WAITING_FOR_SUPPLEMENTS_STAGE,
                message=f"Waiting for {_provider_short_label()}",
                status="running",
            )
    except BaseException:
        if acquiring.done() and not acquiring.cancelled() and acquiring.exception() is None:
            slots.release()  # granted at the same moment the wait ended
        else:
            acquiring.cancel()
        raise


async def stop_supplement_stages() -> None:
    """Shutdown: cancel every running stage and wait for them to end.

    Recovery pauses interrupted waits on its next eligible sweep. The main
    papers have already completed and remain usable.
    """

    tasks = list(_stage_tasks)
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
