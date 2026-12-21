"""The supplement stage of an import (KANBAN-1976 / ALL-1460, P7b).

ABC's answers are its own response shapes at ``3d3ae96``, sent through the real
ABC adapter; the paper's files come from the real listing over ``show_all``
rows. The add (P7c1), the job service and the clock are fakes. All values are
made up.
"""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from collections.abc import Callable
from typing import Any
from uuid import uuid4

import pytest

from src.lib.document_sources import supplement_wait as stage
from src.lib.document_sources.access import DocumentSourceRequestContext
from src.lib.document_sources.file_reasons import FileReason
from src.lib.document_sources.models import (
    DocumentSourceLoginExpired,
    DocumentSourceUnavailable,
    ProviderBearerKind,
)
from src.lib.document_sources.supplement_add import AddResult, FileOutcome
from src.lib.document_sources.supplement_plan import ChosenSupplement, SupplementPlan
from tests.unit.lib.document_sources.test_abc_literature_provider import (
    FakeABCLiteratureClient,
    _abc_reference_record,
    _abc_show_all_main_pdf,
    provider_from_fake,
)
from tests.unit.lib.document_sources.test_file_listing import GOOD_TABLE, _listing, _pair
from tests.unit.lib.document_sources.test_supplement_wait import (
    _answer_payload,
    _job_entry,
    _unconverted,
)

NOT_CONVERTED = FileReason.PROVIDER_NOT_CONVERTED.value
FAILED = FileReason.PROVIDER_CONVERSION_FAILED.value
IN_TIME = FileReason.NOT_CONVERTED_IN_TIME.value
DOCUMENT_ID = str(uuid4())
JOB_ID = str(uuid4())


class _Clock:
    def __init__(self, now: float = 1_000_000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        await asyncio.sleep(0)


class _AbcClient(FakeABCLiteratureClient):
    """ABC as the stage sees it: ``show_all`` serves the paper's rows as they are now.

    Counts the conversion requests (the stage must send none) and the
    ``show_all`` reads. ``on_read`` runs before read N (1-based) to change the
    paper, as ABC storing a converted file would; ``read_error`` makes every
    read fail as the client would.
    """

    def __init__(self, answers: list[Any] | None = None, *, paper: "_Paper | None" = None,
                 on_read: dict[int, Callable[[], None]] | None = None,
                 read_error: Exception | None = None, failing_reads: set[int] | None = None):
        super().__init__()
        self.answers = answers or [_answer_payload("running", [])]
        self.status_reads = 0
        self.requests = 0
        self.reads = 0
        self.reference_reads = 0
        self.paper = paper
        self.on_read = on_read or {}
        self.read_error = read_error
        self.failing_reads = failing_reads  # None: every read fails when read_error is set

    async def show_reference(self, reference, *, request_bearer_token=None):
        self.reference_reads += 1
        if self.paper is not None:
            return _abc_reference_record(
                copyright_license_open_access=self.paper.licence_open,
                copyright_license_name=self.paper.licence_name,
            )
        return _abc_reference_record()

    async def request_referencefile_conversion(self, reference, *, wait=False, dry_run=False, request_bearer_token=None):
        if dry_run:
            self.status_reads += 1
        else:
            self.requests += 1
        answer = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def show_referencefiles(self, reference, *, request_bearer_token=None):
        self.reads += 1
        if self.read_error is not None and (self.failing_reads is None or self.reads in self.failing_reads):
            raise self.read_error
        if self.reads in self.on_read:
            self.on_read[self.reads]()
        return self.paper.rows if self.paper is not None else []

    async def download_referencefile(self, artifact_id, *, request_bearer_token=None, max_bytes=None):
        if self.paper is not None and artifact_id in self.paper.payloads:
            payload = self.paper.payloads[artifact_id]
            if isinstance(payload, Exception):
                raise payload
            return payload
        return await super().download_referencefile(
            artifact_id, request_bearer_token=request_bearer_token, max_bytes=max_bytes,
        )


class _Paper:
    """The paper's ABC rows as the listing would show them now."""

    def __init__(self, rows, payloads=None, *, groups=("WB",), licence_open=None, licence_name=None):
        self.rows = rows
        self.payloads = payloads or {}
        self.groups = groups
        self.licence_open = licence_open
        self.licence_name = licence_name
        self.listings = 0
        self.reused_listings = 0
        self.store = None

    async def list_files(
        self,
        document_id,
        *,
        owner_user_id,
        provider,
        context,
        caller_reports_download_outages,
        conversion_result=None,
    ):
        from tests.unit.lib.document_sources.test_file_listing import _Store

        self.listings += 1
        if self.store is None:
            self.store = _Store()
        listing, _ = await _listing(
            self.rows,
            groups=self.groups,
            payloads=self.payloads,
            store=self.store,
            licence_open=self.licence_open,
            licence_name=self.licence_name,
            in_paper=("10",),
            caller_reports_download_outages=caller_reports_download_outages,
        )
        return listing

    async def list_files_from_artifacts(
        self, document_id, *, owner_user_id, provider, context, reference, artifacts,
        caller_reports_download_outages, check_unchecked=True, conversion_result=None,
    ):
        from src.lib.document_sources.file_listing import ListingRoute, list_reference_files
        from tests.unit.lib.document_sources.test_file_listing import _Store, _limits

        self.reused_listings += 1
        if self.store is None:
            self.store = _Store()
        return await list_reference_files(
            provider=provider,
            reference=reference,
            authorized_group_ids=tuple(context.authorized_group_ids),
            bearer_kind=context.bearer_kind,
            request_bearer_token=context.curator_token or "",
            files_in_paper=("10",),
            limits=_limits(),
            check_limit=20,
            load_stored=self.store.load,
            save_assessment=self.store.save,
            route=ListingRoute.PAPER,
            provider_observations={},
            find_paper_in_library=None,
            artifacts=artifacts,
            check_unchecked=check_unchecked,
            caller_reports_download_outages=caller_reports_download_outages,
            conversion_result=conversion_result,
        )


class _Add:
    def __init__(self):
        self.calls: list[list[Any]] = []
        self.listings: list[Any] = []

    async def __call__(
        self, document_id, owner_user_id, request_context, files, *, listing, job_id,
        provider, weaviate_client, stage_checkpoint, settled_outcomes=None, display_names=None,
    ):
        await stage_checkpoint("checking_files")
        self.calls.append(list(files))
        self.listings.append(listing)
        return AddResult(files=tuple(
            FileOutcome(provider_file_id=chosen.provider_file_id, outcome="added", file_id=uuid4())
            for chosen in files
        ))


class _Outcomes:
    def __init__(self, *, complete_persisted: bool = True):
        self.ended: list[str] = []
        self.complete_persisted = complete_persisted

    async def completed(self) -> bool:
        self.ended.append("completed")
        return self.complete_persisted

    async def cancelled(self):
        self.ended.append("cancelled")

    async def failed(self, message):
        self.ended.append(f"failed: {message}")


class _Job:
    def __init__(self):
        self.status = "running"
        self.cancel_requested = False
        self.progress: list[dict[str, Any]] = []


@pytest.fixture
def job(monkeypatch):
    state = _Job()
    monkeypatch.setattr(
        stage.pdf_job_service, "get_job_by_id",
        lambda **_kwargs: SimpleNamespace(status=state.status, cancel_requested=state.cancel_requested),
    )
    monkeypatch.setattr(
        stage.pdf_job_service, "update_progress",
        lambda **kwargs: state.progress.append(kwargs),
    )
    def pause(*, job_id, reason, supplements, outage_counts=None):
        assert job_id == JOB_ID and reason == "auth_expired"
        state.status = "paused"
        state.progress.append(
            {"stage": "paused", "metadata": {"supplements": supplements, "outage_counts": outage_counts}}
        )

    monkeypatch.setattr(stage.pdf_job_service, "pause_supplement_wait", pause)
    for name in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS",
        "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS",
        "DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS",
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    return state


def _context():
    return DocumentSourceRequestContext(
        provider_groups=("WBStaff",), authorized_group_ids=("WB",),
        bearer_kind=ProviderBearerKind.CURATOR, curator_token="curator-token",
    )


GOOD_TABLE_MD5 = hashlib.md5(GOOD_TABLE).hexdigest()


def _chosen(provider_file_id, *, converted_md5=None, display_name=None):
    return ChosenSupplement(
        provider_file_id=provider_file_id,
        md5=f"md5-{provider_file_id}",
        converted_md5=converted_md5,
        display_name=display_name,
    )


async def _run(*, chosen, paper, last_answer_payload, clock, add=None, abc_answers=None,
               conversion_requested=True, login_expires_in=24 * 3600, on_read=None,
               read_error=None, failing_reads=None, sleep=None, context=None, request_for_add=False):
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result

    client = _AbcClient(abc_answers, paper=paper, on_read=on_read, read_error=read_error,
                        failing_reads=failing_reads)
    provider = provider_from_fake(client)
    # The main phase's last answer, mapped as the adapter maps it; the stage's own
    # polls get the scripted answers.
    last_answer = (
        _map_conversion_result(last_answer_payload, provider="abc_literature")
        if last_answer_payload is not None
        else None
    )
    outcomes = _Outcomes()
    add = add or _Add()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
        plan=SupplementPlan(
            chosen=tuple(chosen), request_context=context or _context(),
            login_expires_at=clock() + login_expires_in, owner_user_id=7,
        ),
        conversion_requested=conversion_requested, last_answer=last_answer,
        main_ready_at=clock(), provider=provider, weaviate_client=object(),
        outcomes=outcomes, list_files=paper.list_files,
        list_files_from_artifacts=paper.list_files_from_artifacts, add_files=add,
        clock=clock, sleep=sleep or clock.sleep, request_for_add=request_for_add,
    )
    return client, add, outcomes


def _final_entries(job):
    return {
        entry["provider_file_id"]: (entry["state"], entry["reason_code"])
        for entry in job.progress[-1]["metadata"]["supplements"]
    }


RUNNING = _answer_payload("running", [_job_entry(30, "supplement", "pending")])


@pytest.mark.asyncio
async def test_converted_supplements_are_added_without_asking_abc(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})

    client, add, outcomes = await _run(
        chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper,
        last_answer_payload=None, conversion_requested=False, clock=clock,
    )

    assert (client.requests, client.reads) == (0, 0)
    assert [file.provider_file_id for file in add.calls[0]] == ["20"]
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"20": ("added", None)}


@pytest.mark.asyncio
async def test_a_file_abc_converts_during_the_wait_joins_without_any_conversion_request(job):
    """The stage observes a converted file without submitting a job."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx")])

    def _abc_stores_the_converted_file():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB")]
        paper.payloads = {"31": GOOD_TABLE}

    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        on_read={3: _abc_stores_the_converted_file},
    )

    assert client.requests == 0  # the stage never sends the conversion request
    assert client.reads == 3  # one show_all read per poll until the converted row appears
    assert paper.listings == 1  # only the stage's first full listing
    assert paper.reused_listings == 1  # built from the poll's rows and resolved reference
    assert clock.now == 1_000_000.0 + 3 * 60  # DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS default
    assert [(file.provider_file_id, file.converted_md5) for file in add.calls[0]] == [("30", GOOD_TABLE_MD5)]
    assert add.listings[0].reference is not None
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"30": ("added", None)}


@pytest.mark.asyncio
async def test_the_full_listing_runs_only_when_a_chosen_file_gets_a_new_converted_text(job):
    clock = _Clock()
    # 40 is converted but not chosen; 30 (chosen) is not converted yet.
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(40, "WB"), _unconverted(30, "pdf")],
                   payloads={"41": GOOD_TABLE})

    def _abc_stores_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(40, "WB"), *_pair(30, "WB")]
        paper.payloads = {"41": GOOD_TABLE, "31": GOOD_TABLE}

    client, add, _outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        on_read={5: _abc_stores_30},
    )

    assert (client.requests, client.reads, paper.listings, paper.reused_listings) == (0, 5, 1, 1)
    assert [file.provider_file_id for file in add.calls[0]] == ["30"]


@pytest.mark.asyncio
async def test_a_paper_whose_supplements_abc_does_not_convert_reports_them_at_once(job):
    """The main phase already had ABC's final answer: classified once, nothing read again."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(60, "docx")])

    client, add, outcomes = await _run(
        chosen=[_chosen("60")], paper=paper,
        last_answer_payload=_answer_payload("converted", [_job_entry(10, "main", "success", converted_id=11)]),
        clock=clock,
    )

    assert (client.requests, client.reads) == (0, 0)
    assert add.calls == []
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"60": ("left_out", NOT_CONVERTED)}


@pytest.mark.asyncio
async def test_a_failure_in_the_main_phases_final_answer_is_still_reported_at_once(job):
    """The main phase already holds ABC's final answer, so no status poll is needed."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf"), *_pair(50, "WB")],
                   payloads={"51": GOOD_TABLE})
    failed = _answer_payload("failed", [
        _job_entry(30, "supplement", "failed", error="Supplemental PDF exceeds 5 MB limit"),
        _job_entry(50, "supplement", "success", converted_id=51),
    ], error_message="1 file failed")

    client, add, _outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50")], paper=paper, last_answer_payload=failed, clock=clock,
    )

    assert (client.requests, client.reads) == (0, 0)
    assert [file.provider_file_id for file in add.calls[0]] == ["50"]
    assert _final_entries(job) == {"30": ("left_out", FAILED), "50": ("added", None)}


@pytest.mark.asyncio
async def test_status_outage_adds_newly_listed_supplement_and_exhausts_retries_for_missing_file(job):
    paper = _Paper([_unconverted(30, "pdf"), _unconverted(40, "pdf")], payloads={"31": GOOD_TABLE})

    def publish_first_supplement():
        paper.rows = [*_pair(30, "WB"), _unconverted(40, "pdf")]

    client, add, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("40")], paper=paper, last_answer_payload=RUNNING,
        clock=_Clock(), abc_answers=[_http(503)], on_read={1: publish_first_supplement},
    )

    assert (client.requests, client.status_reads, client.reads) == (0, 3, 3)
    assert [file.provider_file_id for file in add.calls[0]] == ["30"]
    assert _final_entries(job) == {"30": ("added", None), "40": ("left_out", IN_TIME)}
    assert outcomes.ended == ["completed"]


@pytest.mark.asyncio
async def test_a_failed_dry_run_ends_the_wait_for_that_file_and_keeps_ready_files(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "pdf")],
                   payloads={"21": GOOD_TABLE})

    client, add, outcomes = await _run(
        chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")],
        paper=paper, last_answer_payload=RUNNING, clock=clock,
        abc_answers=[_answer_payload("failed", [_job_entry(30, "supplement", "failed")], error_message="Worker exited")],
    )

    assert client.requests == 0
    assert client.reads == client.status_reads == 1
    assert [file.provider_file_id for file in add.calls[0]] == ["20"]
    assert _final_entries(job) == {"20": ("added", None), "30": ("left_out", FAILED)}
    assert outcomes.ended == ["completed"]


@pytest.mark.asyncio
async def test_the_login_reserve_ends_the_wait_before_the_limit(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING,
        clock=clock, login_expires_in=900 + 600,  # 10 minutes of wait left before the reserve
    )

    assert (client.requests, client.reads) == (0, 9)  # 600 s at 60 s; none at the limit itself
    assert job.status == "paused"
    assert _final_entries(job) == {"30": ("waiting", None)}
    assert job.progress[-2]["metadata"]["supplement_wait_ends_at"] == stage._iso(1_000_000.0 + 600)


def _http(status: int):
    from agr_ai_curation_alliance.literature.client import ABCLiteratureHTTPError

    return ABCLiteratureHTTPError(
        f"ABC Literature returned HTTP {status}", status_code=status,
        endpoint="/reference/referencefile/show_all/AGRKB:101",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reads", "expected"), [
    # Any other ABC error: three failed reads in a row (DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS)
    # end the wait; the waiting file is not converted in time; the converted one joins.
    (502, 3, {"20": ("added", None), "30": ("left_out", IN_TIME)}),
    # The login was refused: nothing more can be asked of ABC with it, the add included.
    (401, 1, {"20": ("added", None), "30": ("waiting", None)}),
], ids=["abc_502", "login_expired"])
async def test_failed_reads_end_the_wait_after_the_tolerated_count_a_refused_login_at_once(
    job, status, reads, expected,
):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "pdf")],
                   payloads={"21": GOOD_TABLE})

    client, _add, outcomes = await _run(
        chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")], paper=paper,
        last_answer_payload=RUNNING, clock=clock, read_error=_http(status),
    )

    assert (client.requests, client.reads) == (0, reads)
    assert _final_entries(job) == expected
    assert outcomes.ended == ([] if status == 401 else ["completed"])


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "reporter_fails"), [
    (ProviderBearerKind.CURATOR, False),
    (ProviderBearerKind.SERVICE, False),
    (ProviderBearerKind.SERVICE, True),
])
async def test_poll_401_pauses_and_reports_only_service_rejection(job, monkeypatch, caplog, kind, reporter_fails):
    from dataclasses import replace
    from unittest.mock import Mock

    from tests.unit.api.test_document_source_file_listing_endpoints import _capture_sentry_events

    reporter = Mock(wraps=stage.report_runtime_exception)
    if reporter_fails:
        reporter.side_effect = RuntimeError("private-reporter-detail")
    monkeypatch.setattr(stage, "report_runtime_exception", reporter)
    rejection = _http(401)
    rejection.__cause__ = RuntimeError("private-poll-payload Authorization: Bearer private-poll-header")
    with _capture_sentry_events(monkeypatch, "/private/wait/request") as events:
        client, add, outcomes = await _run(
            chosen=[_chosen("30")], paper=_Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")]),
            last_answer_payload=RUNNING, clock=_Clock(), read_error=rejection,
            context=replace(_context(), bearer_kind=kind, curator_token="private-poll-token"),
        )

    assert client.reads == 1 and not add.calls
    assert job.status == "paused" and not outcomes.ended
    assert _final_entries(job) == {"30": ("waiting", None)}
    for marker in ("private-poll-", "private-reporter-detail", "AGRKB:101", "/private/", DOCUMENT_ID, JOB_ID):
        assert marker not in repr((reporter.call_args_list, events, caplog.text))
    if kind is ProviderBearerKind.CURATOR:
        reporter.assert_not_called()
        assert events == []
        return
    reporter.assert_called_once()
    error, = reporter.call_args.args
    assert str(error) == "Document-source service bearer was rejected"
    assert error.__cause__ is None and error.__context__ is None
    assert reporter.call_args.kwargs["include_request"] is False
    if reporter_fails:
        assert events == []
    else:
        event, = events
        assert "request" not in event and event["level"] == "error"
        assert event["contexts"]["runtime_exception"] == {
            "component": "document_sources", "operation": "supplement_stage_service_bearer_rejected",
            "bearer_kind": "service",
        }


@pytest.mark.asyncio
async def test_a_cancel_during_the_wait_ends_the_job_cancelled_and_adds_nothing(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    async def _sleep_then_cancel(seconds):
        await clock.sleep(seconds)
        job.cancel_requested = True

    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        sleep=_sleep_then_cancel,
    )

    assert (client.requests, client.reads) == (0, 0)
    assert add.calls == []
    assert outcomes.ended == ["cancelled"]
    assert _final_entries(job) == {"30": ("left_out", "import_cancelled")}


@pytest.mark.asyncio
async def test_a_wait_finalized_elsewhere_writes_nothing_more(job):
    """A dead-wait cancel finalized the job while this stage was still sleeping."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    async def _sleep_then_finalize(seconds):
        await clock.sleep(seconds)
        job.status = "cancelled"

    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        sleep=_sleep_then_finalize,
    )
    progress_after_start = len(job.progress)

    assert (client.requests, client.reads) == (0, 0)
    assert add.calls == []
    assert outcomes.ended == []
    assert progress_after_start == 2  # the two "waiting" records before the first sleep


@pytest.mark.asyncio
async def test_every_poll_records_activity_in_the_supplement_wait_stage(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    client, _add, _outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING,
        clock=clock, login_expires_in=900 + 300,
    )

    waiting = [p for p in job.progress if p["stage"] == "waiting_for_supplements"]
    assert client.reads == 4  # 300 s at 60 s; none at the limit itself
    assert len(waiting) >= client.reads + 1


@pytest.mark.asyncio
async def test_the_jobs_panel_says_how_many_supplements_abc_is_converting(job):
    """Approved wording (Chris, 23 Nov 2026, card 39)."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf"), _unconverted(50, "pdf")])

    await _run(
        chosen=[_chosen("30"), _chosen("50")], paper=paper, last_answer_payload=RUNNING,
        clock=clock, login_expires_in=900 + 60,
    )

    messages = [p["message"] for p in job.progress if p["stage"] == "waiting_for_supplements"]
    assert messages[0] == (
        "Main paper ready. Waiting for ABC to convert 2 supplements; "
        "you can use the paper and leave this page."
    )


@pytest.mark.asyncio
async def test_the_jobs_panel_uses_the_singular_for_one_supplement(job):
    """Chris approved the singular form for one file (23 Nov 2026)."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING,
        clock=clock, login_expires_in=900 + 60,
    )

    messages = [p["message"] for p in job.progress if p["stage"] == "waiting_for_supplements"]
    assert messages[0] == (
        "Main paper ready. Waiting for ABC to convert 1 supplement; "
        "you can use the paper and leave this page."
    )


# --- The stage as its own task


class _StageOutcomes(_Outcomes):
    pass


@pytest.mark.asyncio
async def test_a_failing_stage_ends_the_job_by_name_and_is_reported(job, monkeypatch):
    reported = []
    monkeypatch.setattr(stage, "report_runtime_exception", lambda exc, **kwargs: reported.append(kwargs))
    outcomes = _Outcomes()

    async def _boom():
        raise KeyError("made-up bug")

    task = stage.start_supplement_stage(job_id=JOB_ID, run=_boom, outcomes=outcomes)
    await task

    assert outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
    assert reported and reported[0]["operation"] == "supplement_stage"
    assert task not in stage._stage_tasks


@pytest.mark.asyncio
async def test_waits_beyond_the_limit_queue_and_keep_recording_activity(job, monkeypatch):
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    release = asyncio.Event()
    order = []

    async def _first():
        order.append("first starts")
        await release.wait()
        order.append("first ends")

    async def _second():
        order.append("second starts")

    first = stage.start_supplement_stage(job_id="job-1", run=_first, outcomes=_Outcomes())
    second = stage.start_supplement_stage(job_id="job-2", run=_second, outcomes=_Outcomes())
    await asyncio.sleep(0.05)
    queued_heartbeats = [p for p in job.progress if p["job_id"] == "job-2"]
    release.set()
    await asyncio.gather(first, second)

    assert order == ["first starts", "first ends", "second starts"]
    assert queued_heartbeats and queued_heartbeats[0]["stage"] == "waiting_for_supplements"


@pytest.mark.asyncio
async def test_shutdown_cancels_running_stages_cleanly(job):
    started = asyncio.Event()
    outcomes = _Outcomes()

    async def _long():
        started.set()
        await asyncio.sleep(3600)

    task = stage.start_supplement_stage(job_id=JOB_ID, run=_long, outcomes=outcomes)
    await started.wait()
    await stage.stop_supplement_stages()

    assert task.cancelled()
    assert outcomes.ended == []  # the job stays active; the stale sweep ends it later
    assert stage._stage_tasks == set()


@pytest.mark.asyncio
async def test_the_stage_task_inherits_the_import_cost_context(job):
    from src.lib.observability.cost_context import cost_scope, current_cost_context, execution_context

    seen = []

    async def _look():
        seen.append(current_cost_context().get("job_id"))

    with cost_scope(execution_context(activity="background", document_id=DOCUMENT_ID, user_id="u",
                                      run_id=JOB_ID, job_id=JOB_ID)):
        task = stage.start_supplement_stage(job_id=JOB_ID, run=_look, outcomes=_Outcomes())
    await task

    assert seen == [JOB_ID]


@pytest.mark.asyncio
async def test_the_stage_failure_report_carries_no_paper_or_curator_content(job, monkeypatch):
    """The Sentry contract: a fixed, chain-free message and a type-name tag only."""

    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )
    secret_title = "Private paper title about made-up-gene-1"
    secret_token = "curator-token-" + "0123456789"

    async def _boom():
        raise RuntimeError(f"{secret_title} {secret_token}")

    await stage.start_supplement_stage(job_id=JOB_ID, run=_boom, outcomes=_Outcomes())

    (exc, kwargs), = reported
    assert str(exc) == "Supplement stage failed"
    assert exc.__cause__ is None and exc.__context__ is None
    assert kwargs["tags"] == {"failure_type": "RuntimeError"}
    assert kwargs["include_request"] is False
    flattened = repr((str(exc), kwargs))
    assert secret_title not in flattened and secret_token not in flattened


@pytest.mark.asyncio
@pytest.mark.parametrize("content_redaction", ["false", "true"])
async def test_stage_failure_report_preserves_failure_type_through_sentry_serialization(
    job, monkeypatch, caplog, content_redaction,
):
    """End-to-end check through report_runtime_exception + before_send and JSON log formatter."""
    import json

    import sentry_sdk
    from sentry_sdk.transport import Transport

    from src.lib.logging_config import JsonFormatter
    from src.lib.observability.sentry import before_send

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", content_redaction)
    secret_title = "Private paper title about made-up-gene-2"
    secret_token = "curator-token-" + "9876543210"
    secret_filename = "Confidential_supplement_table_9.xlsx"
    events = []

    class _MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(
                item.get_event() for item in envelope.items if item.headers["type"] == "event"
            )

    class _FailingOutcomes(_Outcomes):
        async def failed(self, message):
            raise KeyError(f"db params with {secret_filename}")

    async def _boom():
        raise KeyError(f"{secret_title} {secret_token}")

    with caplog.at_level("ERROR"), sentry_sdk.Client(
        dsn="http://public@localhost/1",
        transport=_MemoryTransport,
        before_send=before_send,
        default_integrations=False,
        include_local_variables=False,
    ) as client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(client)
        await stage.start_supplement_stage(job_id=JOB_ID, run=_boom, outcomes=_FailingOutcomes())

    primary_event, terminal_event = events
    for event in (primary_event, terminal_event):
        assert event["tags"]["runtime_component"] == "document_sources"
        assert event["tags"]["operation"] == "supplement_stage"
        assert event["tags"]["failure_type"] == "KeyError"
        assert "request" not in event
        assert len(event["exception"]["values"]) == 1

    assert "phase" not in primary_event["tags"]
    assert terminal_event["tags"]["phase"] == "terminal_write"
    if content_redaction == "false":
        assert primary_event["exception"]["values"][0]["value"] == "Supplement stage failed"
        assert (
            terminal_event["exception"]["values"][0]["value"]
            == "Supplement stage terminal write failed"
        )

    serialized = json.dumps(events)
    assert secret_title not in serialized
    assert secret_token not in serialized
    assert secret_filename not in serialized

    formatter = JsonFormatter()
    formatted_logs = "\n".join(formatter.format(rec) for rec in caplog.records)
    assert secret_title not in formatted_logs
    assert secret_token not in formatted_logs
    assert secret_filename not in formatted_logs


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_point", ["read", "write"])
async def test_queued_sql_failure_ends_job_reports_once_and_preserves_slot_accounting(
    job, monkeypatch, failure_point,
):
    """A DB read or heartbeat write failure while queued ends the job by name without
    over-releasing the concurrency semaphore."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    if failure_point == "read":
        orig_get = stage.pdf_job_service.get_job_by_id

        def _failing_get(**kwargs):
            if kwargs["job_id"] == "job-queued":
                raise RuntimeError("db read failed")
            return orig_get(**kwargs)

        monkeypatch.setattr(stage.pdf_job_service, "get_job_by_id", _failing_get)
    else:
        orig_update = stage.pdf_job_service.update_progress

        def _failing_update(**kwargs):
            if kwargs["job_id"] == "job-queued":
                raise ValueError("db write failed")
            return orig_update(**kwargs)

        monkeypatch.setattr(stage.pdf_job_service, "update_progress", _failing_update)

    holder_started = asyncio.Event()
    release_holder = asyncio.Event()
    third_started = asyncio.Event()
    ran: list[str] = []

    async def _holder():
        holder_started.set()
        await release_holder.wait()

    async def _queued():
        ran.append("queued")

    async def _third():
        ran.append("third")
        third_started.set()

    holder_task = stage.start_supplement_stage(job_id="job-holder", run=_holder, outcomes=_Outcomes())
    await holder_started.wait()

    queued_outcomes = _Outcomes()
    queued_task = stage.start_supplement_stage(job_id="job-queued", run=_queued, outcomes=queued_outcomes)
    await asyncio.wait_for(queued_task, timeout=5)

    expected_type = "RuntimeError" if failure_point == "read" else "ValueError"
    assert queued_outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
    assert len(reported) == 1
    assert str(reported[0][0]) == "Supplement stage failed"
    assert reported[0][1]["component"] == "document_sources"
    assert reported[0][1]["operation"] == "supplement_stage"
    assert reported[0][1]["tags"] == {"failure_type": expected_type}
    assert reported[0][1]["include_request"] is False
    assert "queued" not in ran

    # Slot accounting must remain 1-in-use (0 available) while holder still runs.
    third_task = stage.start_supplement_stage(job_id="job-third", run=_third, outcomes=_Outcomes())
    await asyncio.sleep(0.05)
    assert not third_started.is_set()

    release_holder.set()
    await asyncio.wait_for(asyncio.gather(holder_task, third_task), timeout=5)
    assert third_started.is_set()
    assert stage._slots()._value == 1


@pytest.mark.asyncio
async def test_queued_sql_failure_when_slot_granted_simultaneously_releases_slot_once(
    job, monkeypatch,
):
    """If the active holder releases the slot while the queued worker's SQL call is in flight
    and that SQL call raises, the worker releases the just-granted slot once (not zero or twice)."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    import threading

    loop = asyncio.get_running_loop()
    in_sql = asyncio.Event()
    unblock_sql = threading.Event()
    orig_get = stage.pdf_job_service.get_job_by_id

    def _blocking_failing_get(**kwargs):
        if kwargs["job_id"] == "job-queued":
            loop.call_soon_threadsafe(in_sql.set)
            unblock_sql.wait(timeout=5)
            raise RuntimeError("db read failed right after slot grant")
        return orig_get(**kwargs)

    monkeypatch.setattr(stage.pdf_job_service, "get_job_by_id", _blocking_failing_get)

    holder_started = asyncio.Event()
    release_holder = asyncio.Event()

    async def _holder():
        holder_started.set()
        await release_holder.wait()

    holder_task = stage.start_supplement_stage(job_id="job-holder", run=_holder, outcomes=_Outcomes())
    await holder_started.wait()

    queued_outcomes = _Outcomes()
    queued_task = stage.start_supplement_stage(
        job_id="job-queued", run=lambda: asyncio.sleep(0), outcomes=queued_outcomes,
    )
    await asyncio.wait_for(in_sql.wait(), timeout=5)
    assert in_sql.is_set()

    # Holder releases the slot while queued task is blocked inside get_job_by_id;
    # let the event loop grant the semaphore to queued task's acquiring future.
    release_holder.set()
    await asyncio.wait_for(holder_task, timeout=5)
    await asyncio.sleep(0.02)

    unblock_sql.set()
    await asyncio.wait_for(queued_task, timeout=5)

    assert queued_outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
    assert len(reported) == 1
    assert stage._slots()._value == 1


@pytest.mark.asyncio
async def test_shutdown_cancellation_during_queued_sql_cleanup_is_not_swallowed(job, monkeypatch):
    """If shutdown cancels a queued worker right as a queued SQL read raises,
    semaphore cleanup must not suspend and swallow CancelledError."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    monkeypatch.setattr(stage, "report_runtime_exception", lambda _exc, **_kwargs: True)

    holder_started = asyncio.Event()
    release_holder = asyncio.Event()

    async def _holder():
        holder_started.set()
        await release_holder.wait()

    holder_task = stage.start_supplement_stage(job_id="job-holder", run=_holder, outcomes=_Outcomes())
    await holder_started.wait()

    class _YieldingOutcomes(_Outcomes):
        async def failed(self, message):
            await asyncio.sleep(0)
            await super().failed(message)

    queued_outcomes = _YieldingOutcomes()
    queued_task_ref: list[asyncio.Task] = []
    orig_to_thread = asyncio.to_thread

    async def _to_thread_cancel_then_fail(func, *args, **kwargs):
        if func is stage.pdf_job_service.get_job_by_id and kwargs.get("job_id") == "job-queued":
            asyncio.get_running_loop().call_soon(queued_task_ref[0].cancel)
            raise RuntimeError("db read failed during shutdown")
        return await orig_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(stage.asyncio, "to_thread", _to_thread_cancel_then_fail)

    queued_task = stage.start_supplement_stage(
        job_id="job-queued", run=lambda: asyncio.sleep(0), outcomes=queued_outcomes,
    )
    queued_task_ref.append(queued_task)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(queued_task, timeout=5)

    assert queued_task.cancelled()
    assert queued_outcomes.ended == []
    await asyncio.sleep(0)
    assert stage._slots()._value == 0

    release_holder.set()
    await asyncio.wait_for(holder_task, timeout=5)
    assert stage._slots()._value == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["running", "queued"])
async def test_reporter_failure_does_not_skip_terminal_failed_write_or_break_slots(
    job, monkeypatch, caplog, phase,
):
    """Best-effort Sentry delivery raising must never skip outcomes.failed or corrupt slots."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)

    def _broken_reporter(_exc, **_kwargs):
        raise RuntimeError("sentry transport down")

    monkeypatch.setattr(stage, "report_runtime_exception", _broken_reporter)

    if phase == "running":
        outcomes = _Outcomes()

        async def _boom():
            raise KeyError("stage bug")

        with caplog.at_level("WARNING"):
            await stage.start_supplement_stage(job_id=JOB_ID, run=_boom, outcomes=outcomes)

        assert outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
        assert stage._slots()._value == 1
    else:
        orig_get = stage.pdf_job_service.get_job_by_id

        def _failing_get(**kwargs):
            if kwargs["job_id"] == "job-queued":
                raise RuntimeError("db read failed")
            return orig_get(**kwargs)

        monkeypatch.setattr(stage.pdf_job_service, "get_job_by_id", _failing_get)
        holder_started = asyncio.Event()
        release_holder = asyncio.Event()

        async def _holder():
            holder_started.set()
            await release_holder.wait()

        holder_task = stage.start_supplement_stage(job_id="job-holder", run=_holder, outcomes=_Outcomes())
        await holder_started.wait()
        outcomes = _Outcomes()
        with caplog.at_level("WARNING"):
            queued_task = stage.start_supplement_stage(
                job_id="job-queued", run=lambda: asyncio.sleep(0), outcomes=outcomes,
            )
            await asyncio.wait_for(queued_task, timeout=5)

        assert outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
        assert stage._slots()._value == 0
        release_holder.set()
        await asyncio.wait_for(holder_task, timeout=5)
        assert stage._slots()._value == 1

    reporter_warnings = [
        rec for rec in caplog.records
        if "Failed to report supplement stage failure" in rec.getMessage()
    ]
    assert reporter_warnings and all(getattr(rec, "sentry_skip_event", False) for rec in reporter_warnings)


@pytest.mark.asyncio
async def test_terminal_failed_write_error_reports_sanitized_without_crashing_task(job, monkeypatch):
    """If outcomes.failed raises after a stage crash, both failures report sanitized and
    the acquired slot is still released cleanly."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    class _FailingOutcomes(_Outcomes):
        async def failed(self, message):
            raise ConnectionError("db unavailable during mark_failed")

    async def _boom():
        raise KeyError("stage bug")

    await stage.start_supplement_stage(job_id=JOB_ID, run=_boom, outcomes=_FailingOutcomes())

    assert len(reported) == 2
    assert str(reported[0][0]) == "Supplement stage failed"
    assert reported[0][1]["tags"] == {"failure_type": "KeyError"}
    assert str(reported[1][0]) == "Supplement stage terminal write failed"
    assert reported[1][1]["tags"] == {"failure_type": "ConnectionError", "phase": "terminal_write"}
    assert all(
        item[1]["component"] == "document_sources"
        and item[1]["operation"] == "supplement_stage"
        and item[1]["include_request"] is False
        for item in reported
    )
    assert stage._slots()._value == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("exit_kind", ["cancel_requested", "terminal_elsewhere", "shutdown_cancel"])
async def test_queued_ordinary_and_shutdown_cancellations_stay_quiet_and_preserve_slots(
    job, monkeypatch, exit_kind,
):
    """Curator cancel, external terminalization, and shutdown cancellation while queued do
    not emit Sentry events or over-release slots."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    orig_get = stage.pdf_job_service.get_job_by_id

    def _queued_state_get(**kwargs):
        if kwargs["job_id"] == "job-queued":
            if exit_kind == "cancel_requested":
                return SimpleNamespace(status="cancel_requested", cancel_requested=True)
            if exit_kind == "terminal_elsewhere":
                return SimpleNamespace(status="cancelled", cancel_requested=False)
        return orig_get(**kwargs)

    monkeypatch.setattr(stage.pdf_job_service, "get_job_by_id", _queued_state_get)

    holder_started = asyncio.Event()
    release_holder = asyncio.Event()
    queued_ran = False

    async def _holder():
        holder_started.set()
        await release_holder.wait()

    async def _queued():
        nonlocal queued_ran
        queued_ran = True

    holder_task = stage.start_supplement_stage(job_id="job-holder", run=_holder, outcomes=_Outcomes())
    await holder_started.wait()

    queued_outcomes = _Outcomes()
    queued_task = stage.start_supplement_stage(job_id="job-queued", run=_queued, outcomes=queued_outcomes)

    if exit_kind == "shutdown_cancel":
        await asyncio.sleep(0.03)
        queued_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued_task
        assert queued_outcomes.ended == []
    else:
        await asyncio.wait_for(queued_task, timeout=5)
        expected = ["cancelled"] if exit_kind == "cancel_requested" else []
        assert queued_outcomes.ended == expected

    assert reported == []
    assert queued_ran is False
    assert stage._slots()._value == 0

    release_holder.set()
    await asyncio.wait_for(holder_task, timeout=5)
    assert stage._slots()._value == 1



# --- Review fixes: endings that ask ABC nothing, truthful entries, queue order


def _plain_provider(answers=None):
    client = _AbcClient(answers or [_answer_payload("running", [])])
    return client, provider_from_fake(client)


async def _stage(job, *, chosen, paper, main_ready_at, clock, provider, add=None,
                 conversion_requested=False, last_answer=None, login_expires_at=None):
    outcomes, add = _Outcomes(), add or _Add()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
        plan=SupplementPlan(chosen=tuple(chosen), request_context=_context(),
                            login_expires_at=login_expires_at, owner_user_id=7),
        conversion_requested=conversion_requested, last_answer=last_answer,
        main_ready_at=main_ready_at, provider=provider, weaviate_client=object(),
        outcomes=outcomes, list_files=paper.list_files,
        list_files_from_artifacts=paper.list_files_from_artifacts, add_files=add,
        clock=clock, sleep=clock.sleep,
    )
    return add, outcomes


@pytest.mark.asyncio
async def test_a_stage_whose_wait_time_is_used_up_adds_only_what_abc_already_converted(job):
    """Team lead's ruling of 23 Nov: one read-only listing, no conversion request, no
    polling; converted files are added, the rest end ``wait_limit_reached``."""

    clock = _Clock()
    # 20 was converted at import; 40 has been converted by ABC since; 30 is still not converted.
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), *_pair(40, "WB"), _unconverted(30, "pdf")],
        payloads={"21": GOOD_TABLE, "41": GOOD_TABLE},
    )
    client, provider = _plain_provider()

    add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30"), _chosen("40")], paper=paper,
        main_ready_at=clock() - 10_801, clock=clock, provider=provider,
        conversion_requested=True, last_answer=None, login_expires_at=clock() + 86400,
    )

    assert client.requests == 0  # no conversion request, no polling
    assert paper.listings == 1
    assert [[file.provider_file_id for file in call] for call in add.calls] == [["20"], ["40"]]
    assert _final_entries(job) == {
        "20": ("added", None), "30": ("left_out", "wait_limit_reached"), "40": ("added", None),
    }
    assert outcomes.ended == ["completed"]


@pytest.mark.asyncio
async def test_a_stage_whose_login_is_inside_the_reserve_ends_at_once_asking_abc_nothing(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    client, provider = _plain_provider()

    add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
        clock=clock, provider=provider, login_expires_at=clock() + 300,  # inside the 900 s reserve
    )

    assert (paper.listings, client.requests, add.calls) == (0, 0, [])
    assert _final_entries(job) == {"20": ("queued", None)}
    assert job.status == "paused" and not outcomes.ended


@pytest.mark.asyncio
async def test_an_answer_abc_does_not_send_today_ends_the_wait_with_its_own_reason(job):
    clock = _Clock()
    unknown = _answer_payload("failed", [{**_job_entry(30, "supplement", "pending"), "status": "skipped"}])
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    client, _add, _outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=unknown, clock=clock,
    )

    assert (client.requests, client.reads) == (0, 0)
    assert _final_entries(job) == {"30": ("left_out", "provider_answer_unknown")}


class _RaisingAdd(_Add):
    def __init__(self, error):
        super().__init__()
        self.error = error

    async def __call__(self, *args, stage_checkpoint, **kwargs):
        await stage_checkpoint("checking_files")
        raise self.error


@pytest.mark.asyncio
@pytest.mark.parametrize(("error", "reason"), [
    (DocumentSourceLoginExpired("ABC Literature artifact listing failed"), "login_expired"),
    (DocumentSourceUnavailable("ABC Literature or its file storage could not be reached"), "source_unavailable"),
], ids=["login_expired", "abc_unavailable"])
async def test_an_abc_failure_inside_the_add_ends_with_a_reason_not_a_stage_failure(job, error, reason):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    client, provider = _plain_provider()

    _add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
        clock=clock, provider=provider, add=_RaisingAdd(error),
    )

    if reason == "login_expired":
        assert job.status == "paused" and not outcomes.ended
        assert _final_entries(job) == {"20": ("queued", None)}
    else:
        assert _final_entries(job) == {"20": ("left_out", reason)}
        assert outcomes.ended == ["completed"]


@pytest.mark.asyncio
async def test_a_cancel_during_the_add_leaves_no_entry_adding(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    client, provider = _plain_provider()

    class _CancelledAdd(_Add):
        async def __call__(self, *args, stage_checkpoint, **kwargs):
            job.cancel_requested = True
            await stage_checkpoint("saving_files")

    _add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
        clock=clock, provider=provider, add=_CancelledAdd(),
    )

    assert _final_entries(job) == {"20": ("left_out", "import_cancelled")}
    assert outcomes.ended == ["cancelled"]


@pytest.mark.asyncio
async def test_an_unexpected_failure_leaves_every_open_file_out_by_name_then_reaches_the_guard(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    client, provider = _plain_provider()

    with pytest.raises(KeyError):
        await _stage(
            job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
            clock=clock, provider=provider, add=_RaisingAdd(KeyError("made-up bug")),
        )

    assert _final_entries(job) == {"20": ("left_out", "supplement_stage_failed")}


@pytest.mark.asyncio
async def test_an_add_refusal_keeps_its_measured_and_limit_values(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    client, provider = _plain_provider()

    class _RefusingAdd(_Add):
        async def __call__(self, *args, files, **kwargs):
            return AddResult(files=(FileOutcome(
                provider_file_id="20", outcome="left_out", reason_code=FileReason.TOO_LARGE,
                measured_value=2_000_000, limit_value=1_000_000,
            ),))

    async def _call(document_id, owner_user_id, request_context, files, **kwargs):
        return await _RefusingAdd()(files=files)

    _add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
        clock=clock, provider=provider, add=_call,
    )

    (entry,) = job.progress[-1]["metadata"]["supplements"]
    assert (entry["state"], entry["reason_code"], entry["measured_value"], entry["limit_value"]) == (
        "left_out", "too_large", 2_000_000, 1_000_000,
    )


@pytest.mark.asyncio
async def test_queued_stages_are_served_in_the_order_they_arrived(job, monkeypatch):
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "1")
    monkeypatch.setattr(stage, "get_document_supplement_listing_poll_seconds", lambda: 0.01)
    release = asyncio.Event()
    order = []

    def _run_named(name, wait_for=None):
        async def _run():
            order.append(name)
            if wait_for is not None:
                await wait_for.wait()
        return _run

    tasks = [stage.start_supplement_stage(job_id="job-first", run=_run_named("first", release), outcomes=_Outcomes())]
    await asyncio.sleep(0)
    for name in ("second", "third", "fourth"):
        tasks.append(stage.start_supplement_stage(job_id=f"job-{name}", run=_run_named(name), outcomes=_Outcomes()))
        await asyncio.sleep(0.03)  # several heartbeats each while queued
    release.set()
    await asyncio.wait_for(asyncio.gather(*tasks), timeout=10)

    assert order == ["first", "second", "third", "fourth"]



@pytest.mark.asyncio
async def test_a_stage_ended_by_a_delete_mid_listing_is_not_a_stage_failure(job, monkeypatch):
    """A delete cancels the stage's job; the listing then fails on the missing paper."""

    reported = []
    monkeypatch.setattr(stage, "report_runtime_exception", lambda exc, **kwargs: reported.append(kwargs))
    clock = _Clock()
    client, provider = _plain_provider()

    class _DeletedPaper:
        listings = 0

        async def list_files(
            self,
            document_id,
            *,
            owner_user_id,
            provider,
            context,
            caller_reports_download_outages,
            conversion_result=None,
        ):
            job.status = "cancelled"  # the delete ended the stage's job first
            from fastapi import HTTPException

            raise HTTPException(status_code=404, detail="Document not found")

    outcomes = _Outcomes()
    task = stage.start_supplement_stage(
        job_id=JOB_ID,
        run=lambda: stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5),), request_context=_context(),
                                login_expires_at=None, owner_user_id=7),
            conversion_requested=False, last_answer=None, main_ready_at=clock(), provider=provider,
            weaviate_client=object(), outcomes=outcomes, list_files=_DeletedPaper().list_files,
            list_files_from_artifacts=_DeletedPaper().list_files,
            add_files=_Add(), clock=clock, sleep=clock.sleep,
        ),
        outcomes=outcomes,
    )
    await asyncio.wait_for(task, timeout=10)

    assert reported == []
    assert outcomes.ended == []



@pytest.mark.asyncio
async def test_a_failed_read_is_tried_again_at_the_next_interval(job):
    """Owner, 23 Nov 2026: the listing is a pure read, so up to two failed reads in a
    row are tolerated; the file ABC converts meanwhile still joins."""

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    def _abc_stores_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB")]
        paper.payloads = {"31": GOOD_TABLE}

    client, add, _outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        read_error=_http(502), failing_reads={1, 2}, on_read={3: _abc_stores_30},
    )

    assert (client.requests, client.reads) == (0, 3)
    assert [file.provider_file_id for file in add.calls[0]] == ["30"]
    assert _final_entries(job) == {"30": ("added", None)}


@pytest.mark.asyncio
async def test_a_good_read_resets_the_count_of_failed_reads(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

    def _abc_stores_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB")]
        paper.payloads = {"31": GOOD_TABLE}

    client, add, _outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        read_error=_http(502), failing_reads={1, 2, 4, 5, 7, 8}, on_read={9: _abc_stores_30},
    )

    assert client.reads == 9  # never three failed reads in a row
    assert _final_entries(job) == {"30": ("added", None)}


# --- ALL-1678 + ALL-1751: the polling cap and total HTTP requests per supplement wait, proven
# at the HTTP boundary: the real Alliance ABC adapter and its HTTP client over an
# ``httpx.MockTransport`` counting every request, the real file-listing service (fresh start
# listing + reused-rows poll listings), and the real add (``add_files_to_paper_with_listing``)
# driven for real against fake storage.


def _make_sample_pdf(pages: int = 1, *, title: str = "Made-up supplement") -> bytes:
    import io

    from pypdf import PdfWriter

    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    writer.add_metadata({"/Title": title})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


class _HttpAbc:
    """ABC over HTTP (``httpx.MockTransport``), counting every request and its phase."""

    def __init__(self, *, ids, extension, converts_at, fails):
        self.ids = list(ids)
        self.extension = extension
        self.converts_at = converts_at
        self.fails = fails  # fails(kind, n, in_listing) -> bool | int (HTTP status code)
        self.converted: list[int] = []
        self.calls: list[tuple[str, bool]] = []
        self.in_listing = False
        self.show_reference_payload = _abc_reference_record()
        # Distinct PDF bytes per supplement so MD5 deduplication keeps every file distinct.
        self.pdf_bytes = (
            {file_id: _make_sample_pdf(1, title=f"Made-up S{file_id}") for file_id in self.ids}
            if extension == "pdf"
            else {}
        )
        self.pdf_md5 = {file_id: hashlib.md5(data).hexdigest() for file_id, data in self.pdf_bytes.items()}

    def track_listing(self, list_files):
        """Mark HTTP calls made inside the listing service, forwarding its full arguments."""
        async def tracked(*args, **kwargs):
            self.in_listing = True
            try:
                return await list_files(*args, **kwargs)
            finally:
                self.in_listing = False

        return tracked

    def _rows(self):
        rows = [_abc_show_all_main_pdf(10, "WB")]
        for file_id in self.ids:
            md5 = self.pdf_md5.get(file_id)
            if file_id in self.converted:
                rows.extend(_pair(file_id, "WB", extension=self.extension, md5=md5, content=GOOD_TABLE))
            else:
                row = _unconverted(file_id, self.extension)
                if md5 is not None:
                    row["md5sum"] = md5
                rows.append(row)
        return rows

    def _failure_status(self, kind: str) -> int | None:
        self.calls.append((kind, self.in_listing))
        count = sum(1 for call_kind, _ in self.calls if call_kind == kind)
        failed = self.fails(kind, count, self.in_listing)
        if isinstance(failed, bool):
            return 502 if failed else None
        return int(failed) if failed else None

    def handle(self, request):
        from urllib.parse import unquote

        import httpx

        path = unquote(request.url.path)
        if path == "/reference/AGRKB:101":
            status = self._failure_status("reference")
            if status is not None:
                return httpx.Response(status, json={"detail": "made-up failure"})
            return httpx.Response(200, json=self.show_reference_payload)
        if path == "/reference/referencefile/show_all/AGRKB:101":
            if not self.in_listing:
                new = self.converts_at(self.polls + 1)
                if new is not None and 0 <= new < len(self.ids) and self.ids[new] not in self.converted:
                    self.converted.append(self.ids[new])
            status = self._failure_status("show_all")
            if status is not None:
                return httpx.Response(status, json={"detail": "made-up failure"})
            return httpx.Response(200, json=self._rows())
        if path.startswith("/reference/referencefile/download_file/"):
            status = self._failure_status("download")
            if status is not None:
                return httpx.Response(status, json={"detail": "made-up failure"})
            artifact_id = int(path.rsplit("/", 1)[1])
            body = self.pdf_bytes.get(artifact_id, GOOD_TABLE)
            return httpx.Response(200, stream=httpx.ByteStream(body), headers={"content-length": str(len(body))})
        if path == "/reference/referencefile/conversion_request/AGRKB:101":
            assert request.url.params["dry_run"] == "true"
            status = self._failure_status("status")
            if status is not None:
                return httpx.Response(status, json={"detail": "made-up failure"})
            return httpx.Response(202, json=_answer_payload("running", []))
        return httpx.Response(404, json={"detail": "Not Found"})

    def provider(self):
        import httpx

        from agr_ai_curation_alliance.document_sources.abc_literature import (
            ABCLiteratureDocumentSourceProvider,
        )
        from agr_ai_curation_alliance.literature.client import (
            ABCLiteratureClient,
            ABCLiteratureClientConfig,
        )

        client = ABCLiteratureClient(
            ABCLiteratureClientConfig(base_url="https://abc.example.org"),
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(self.handle)),
        )
        return ABCLiteratureDocumentSourceProvider(client)

    @property
    def polls(self) -> int:
        return sum(1 for kind, in_listing in self.calls if kind == "show_all" and not in_listing)


def _install_fake_add_storage(monkeypatch, store, tmp_path):
    """In-memory storage boundary so the real ``add_files_to_paper_with_listing`` runs."""
    from src.lib.document_sources import file_listing_service, ingestion, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _limits

    inserted = []
    ready = {}
    saved_pdfs = {}
    next_index = [30]
    spool = tmp_path / ".add_spool"
    spool.mkdir(exist_ok=True)

    monkeypatch.setattr(file_listing_service, "_stores", lambda _provider: (store.load, store.save))
    monkeypatch.setattr(file_listing_service, "current_file_check_limits", _limits)
    monkeypatch.setattr(
        file_listing_service, "_paper_lookup",
        lambda *_a, **_k: file_listing_service._PaperSource(
            provider="abc_literature", reference_id="101", reference_curie="AGRKB:101",
            file_ids=("10",), provider_observations={},
        ),
    )
    monkeypatch.setattr(supplement_add, "current_file_check_limits", _limits)
    monkeypatch.setattr(
        supplement_add, "_paper_state",
        lambda *_a, **_k: supplement_add._PaperState(
            owner_subject="owner-subject", status="completed", file_count=1, ready_text_bytes=1_000,
            next_tab_order=1, leftovers=(), source_provider="abc_literature",
            source_provider_reference_id="101", source_provider_reference_curie="AGRKB:101",
            live_provider_file_ids=frozenset({"10"}),
        ),
    )
    monkeypatch.setattr(supplement_add, "_spool_directory", lambda: spool)

    def _save_pdf(spooled, relative):
        spooled.seek(0)
        saved_pdfs[relative] = spooled.read()

    monkeypatch.setattr(supplement_add, "_save_supplement_pdf", _save_pdf)

    async def _save_md(*, markdown, file_id, user_id):
        return f"{user_id}/source_markdown/{file_id}.md"

    async def _save_json(*, elements, file_id, user_id):
        return f"{user_id}/processed_json/{file_id}.json"

    monkeypatch.setattr(ingestion, "_save_source_markdown", _save_md)
    monkeypatch.setattr(ingestion, "_save_processed_json", _save_json)
    def _fake_insert(_doc, rows, _copy_ids=None, _text_bytes=None, on_insert_in_session=None):
        inserted.extend(rows)
        return {}

    monkeypatch.setattr(supplement_add, "_insert_rows", _fake_insert)

    def _reserve(_document_id, file_id, count):
        start = next_index[0]
        next_index[0] += count
        row = next(row for row in inserted if row.id == file_id)
        row.chunk_index_start, row.chunk_index_end = start, start + count - 1
        return start

    async def _store_pieces(*_args, **_kwargs):
        return None

    async def _after_add(*_args, **_kwargs):
        return None

    monkeypatch.setattr("src.lib.document_files.service.reserve_file_chunk_range", _reserve)
    monkeypatch.setattr("src.lib.pipeline.store.store_added_file_pieces", _store_pieces)
    monkeypatch.setattr(
        "src.lib.document_files.service.mark_files_ready",
        lambda items, on_ready_in_session=None: ready.update(items),
    )
    monkeypatch.setattr(supplement_add, "_after_add", _after_add)
    monkeypatch.setattr(
        supplement_add,
        "_rollback_files",
        lambda _doc, ids: [supplement_add._Leftover.from_row(row) for row in inserted if row.id in ids],
    )
    monkeypatch.setattr(supplement_add, "_remove_stored_files", lambda _paths, _subject: None)
    monkeypatch.setattr(supplement_add, "_delete_rows", lambda _doc, _ids: None)

    async def _delete_pieces(*_args, **_kwargs):
        return None

    monkeypatch.setattr(supplement_add, "_delete_pieces", _delete_pieces)
    return inserted, saved_pdfs


async def _one_supplement_wait(
    monkeypatch, job, *, wait, poll, files, converts_at, fails=lambda *_: False,
    extension="xlsx", real_add=False, tmp_path=None,
):
    """One supplement wait on the fake clock over ``httpx.MockTransport`` with the real
    listing service and (when ``real_add``) the real add; returns ``(polls, total, client)``.

    ``converts_at(n)`` is the index of the file ABC has converted by the wait's read ``n``.
    """
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store, _limits

    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", str(wait))
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", str(poll))
    clock = _Clock()
    ids = [30 + 2 * index for index in range(files)]
    client = _HttpAbc(ids=ids, extension=extension, converts_at=converts_at, fails=fails)
    provider = client.provider()
    store = _Store()

    if real_add:
        assert tmp_path is not None
        _install_fake_add_storage(monkeypatch, store, tmp_path)
    else:
        monkeypatch.setattr(file_listing_service, "_stores", lambda _provider: (store.load, store.save))
        monkeypatch.setattr(file_listing_service, "current_file_check_limits", _limits)
        monkeypatch.setattr(
            file_listing_service, "_paper_lookup",
            lambda *_a, **_k: file_listing_service._PaperSource(
                provider="abc_literature", reference_id="101", reference_curie="AGRKB:101",
                file_ids=("10",), provider_observations={},
            ),
        )

    chosen = tuple(
        ChosenSupplement(provider_file_id=str(i), md5=client.pdf_md5.get(i, f"md5-{i}"), converted_md5=None)
        for i in ids
    )
    add_fn = supplement_add.add_files_to_paper_with_listing if real_add else _Add()
    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(chosen=chosen, request_context=_context(),
                                login_expires_at=clock() + 86400, owner_user_id=7),
            conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=_Outcomes(),
            list_files=client.track_listing(file_listing_service.list_files_for_paper),
            list_files_from_artifacts=client.track_listing(file_listing_service.list_files_for_paper_from_artifacts),
            add_files=add_fn, clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()
    assert not any(kind == "conversion" for kind, _ in client.calls)  # never asks ABC to convert
    return client.polls, len(client.calls), client


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("second_file_unavailable", "reporter_fails"),
    [(False, False), (True, False), (True, True)],
    ids=["partial-outage", "all-outage", "all-outage-reporter-fails"],
)
async def test_import_reports_one_add_outage_across_initial_and_poll_listings(
    job, monkeypatch, tmp_path, caplog, second_file_unavailable, reporter_fails,
):
    from unittest.mock import AsyncMock, Mock

    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service, supplement_add
    from src.lib.observability import runtime
    from tests.unit.lib.document_sources.test_file_listing import _Store, _http_error

    _install_fake_add_storage(monkeypatch, _Store(), tmp_path)
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "xlsx")],
        payloads={"21": _http_error(503), "31": _http_error(503) if second_file_unavailable else GOOD_TABLE},
    )

    def convert_second_file():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), *_pair(30, "WB")]

    client = _AbcClient(paper=paper, on_read={2: convert_second_file})
    downloads = AsyncMock(wraps=client.download_referencefile)
    monkeypatch.setattr(client, "download_referencefile", downloads)
    provider = provider_from_fake(client)
    reporter = Mock(side_effect=RuntimeError("private reporter detail") if reporter_fails else None)
    monkeypatch.setattr(runtime, "report_runtime_exception", reporter)
    clock = _Clock()
    outcomes = _Outcomes()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
        plan=SupplementPlan(
            chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")),
            request_context=_context(), login_expires_at=None, owner_user_id=7,
        ),
        conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
        main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=outcomes,
        list_files=file_listing_service.list_files_for_paper,
        list_files_from_artifacts=file_listing_service.list_files_for_paper_from_artifacts,
        add_files=supplement_add.add_files_to_paper_with_listing, clock=clock, sleep=clock.sleep,
    )

    assert client.reads == 2
    # The unavailable text was checked at startup, checked again on the poll, and tried at add.
    assert [call.args[0] for call in downloads.await_args_list].count("21") == 3
    assert outcomes.ended == ["completed"]
    unavailable = ("left_out", "source_unavailable")
    assert _final_entries(job) == {
        "20": unavailable,
        "30": unavailable if second_file_unavailable else ("added", None),
    }
    reporter.assert_called_once()
    operation = "supplement_add_download_unavailable"
    assert reporter.call_args.kwargs == {
        "operation": operation, "component": "document_files", "level": "warning",
        "context": {
            "unavailable_count": 2 if second_file_unavailable else 1,
            "added_count": 0 if second_file_unavailable else 1,
            "chosen_count": 2,
        },
        "fingerprint": [operation], "include_request": False,
    }
    for private_value in (DOCUMENT_ID, "AGRKB:101", "Made_up_S", "curator-token", "made-up error",
                          "private reporter detail"):
        assert private_value not in repr(reporter.call_args)
        assert private_value not in caplog.text


@pytest.mark.asyncio
async def test_at_the_defaults_a_supplement_wait_makes_exactly_its_cap_bound(job, monkeypatch):
    """ABC never converts: 179 paired reads in 10,800 s at 60 s. The stage's first listing (a resolve
    and a show_all) comes on top."""
    from src.lib.openai_agents.config import supplement_wait_max_polls

    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=10800, poll=60, files=1, converts_at=lambda n: None,
    )

    assert 2 * polls == supplement_wait_max_polls(wait_seconds=10800, listing_poll_seconds=60) == 358
    assert total == 360
    kinds = [kind for kind, _ in client.calls]
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download")) == (1, 180, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "expected_downloads", "expected_total"),
    [
        # 19 PDF supplements: 19 check downloads + 19 add text downloads + 19 add PDF downloads = 57.
        # Both scenarios include two initial reads and 179 status/listing pairs.
        ("pdf", 57, 417),
        # 19 Office supplements: 19 check downloads + 19 add text downloads = 38.
        ("xlsx", 38, 398),
    ],
    ids=["19_pdf_supplements", "19_office_supplements"],
)
async def test_worst_case_at_defaults_with_real_add_meets_all_1751_request_budget(
    job, monkeypatch, tmp_path, extension, expected_downloads, expected_total,
):
    """ALL-1751 proof at the HTTP boundary with the real add: 10,800 s / 60 s, 19 files
    converting across the full wait (18 on polls 1..18 and the 19th on poll 179)."""
    from src.lib.openai_agents.config import supplement_wait_max_polls

    def _converts_at(n: int) -> int | None:
        if 1 <= n <= 18:
            return n - 1
        if n == 179:
            return 18
        return None

    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=10800, poll=60, files=19, converts_at=_converts_at,
        extension=extension, real_add=True, tmp_path=tmp_path,
    )

    assert 2 * polls == supplement_wait_max_polls(wait_seconds=10800, listing_poll_seconds=60) == 358
    kinds = [kind for kind, _ in client.calls]
    assert kinds.count("reference") == 1
    assert kinds.count("show_all") == 180  # 1 initial + 179 polls; zero on reused listings or add
    assert kinds.count("download") == expected_downloads
    assert total == expected_total
    final = _final_entries(job)
    assert len(final) == 19 and all(value == ("added", None) for value in final.values())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("poll", "expected_polls", "expected_total"),
    [
        # Defaults: 179 pairs + 2 initial + 1 check + 1 add.
        (60, 179, 362),
        # Cap edge: 200 pairs + 2 initial + 1 check + 1 add.
        (53.74, 200, 404),
    ],
    ids=["defaults_60s", "cap_edge_53_74s"],
)
async def test_alternating_listing_failure_stays_within_the_paired_read_budget(
    job, monkeypatch, tmp_path, poll, expected_polls, expected_total,
):
    """ALL-1751: because the full listing reuses the cheap read's rows, alternating good and
    failed show_all reads stays within the request budget and the converted file still joins."""
    from src.lib.openai_agents.config import supplement_wait_max_polls

    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=10800, poll=poll, files=19,
        converts_at=lambda n: 0 if n == 1 else None,
        fails=lambda kind, n, in_listing: kind == "show_all" and not in_listing and n > 2 and n % 2 == 1,
        real_add=True, tmp_path=tmp_path,
    )

    assert 2 * polls == supplement_wait_max_polls(wait_seconds=10800, listing_poll_seconds=poll) == 2 * expected_polls
    kinds = [kind for kind, _ in client.calls]
    assert kinds.count("reference") == 1
    assert kinds.count("show_all") == expected_polls + 1
    assert kinds.count("download") == 2  # 1 check download + 1 add download for file 0
    assert total == expected_total
    assert _final_entries(job)["30"] == ("added", None)


@pytest.mark.asyncio
async def test_files_converting_one_per_read_reuse_the_listing_and_add_sends_only_downloads(
    job, monkeypatch, tmp_path,
):
    """610 s at 60 s: ten reads, a file converted before each, real add driven for all ten."""
    from src.lib.openai_agents.config import supplement_wait_max_polls

    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=610, poll=60, files=19, converts_at=lambda n: n - 1,
        real_add=True, tmp_path=tmp_path,
    )

    assert 2 * polls == supplement_wait_max_polls(wait_seconds=610, listing_poll_seconds=60) == 20
    kinds = [kind for kind, _ in client.calls]
    # 1 initial resolve + 1 initial show_all + 10 status/listing pairs + 10 check downloads + 10 add downloads = 42
    # (was 42 before even without running the add).
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download"), total) == (1, 11, 20, 42)
    final = _final_entries(job)
    assert sum(1 for state, _ in final.values() if state == "added") == 10


@pytest.mark.asyncio
async def test_failed_read_tolerance_applies_to_reused_listing_errors(job, monkeypatch):
    """HTTP 500 on a check download raises DocumentSourceError inside the reused listing and
    is retried up to DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS (default 3) without extra show_all."""
    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=600, poll=60, files=1,
        converts_at=lambda n: 0 if n == 1 else None,
        fails=lambda kind, n, _in_listing: 500 if kind == "download" and n <= 2 else False,
    )

    assert polls == 3
    kinds = [kind for kind, _ in client.calls]
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download")) == (1, 4, 3)
    assert total == 11
    assert _final_entries(job) == {"30": ("added", None)}


@pytest.mark.asyncio
async def test_three_consecutive_reused_listing_errors_stop_the_wait_at_max_failed_reads(job, monkeypatch):
    """ALL-1751 review: failed_reads resets only after the whole poll succeeds, so 3 consecutive
    HTTP 500s inside list_files_from_artifacts end the wait after 3 polls (not 9)."""
    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=600, poll=60, files=1,
        converts_at=lambda n: 0 if n == 1 else None,
        fails=lambda kind, _n, _in_listing: 500 if kind == "download" else False,
    )

    assert polls == 3
    kinds = [kind for kind, _ in client.calls]
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download")) == (1, 4, 3)
    assert total == 11
    assert _final_entries(job) == {"30": ("left_out", IN_TIME)}


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["disappeared", "lost_access"])
async def test_queued_supplement_revalidated_against_latest_poll_before_add_without_extra_show_all(
    job, monkeypatch, tmp_path, mode,
):
    """ALL-1751 review: a queued Office supplement that disappears or loses original access on
    a later poll is NOT added from a stale listing (0 add downloads, 0 extra show_all)."""
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store

    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "180")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60")
    clock = _Clock()
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)

    class _RevokingHttpAbc(_HttpAbc):
        def _rows(self):
            rows = [_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx")]
            if self.polls < 2:
                rows.extend(_pair(20, "WB", content=GOOD_TABLE))
            elif mode == "lost_access":
                # Original becomes FB-only while converted text stays WB and downloadable.
                rows.extend(_pair(20, "FB", converted_mods=("WB",), content=GOOD_TABLE))
            return rows

    client = _RevokingHttpAbc(ids=[30], extension="xlsx", converts_at=lambda _n: None, fails=lambda *_: False)
    provider = client.provider()

    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(
                chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")),
                request_context=_context(), login_expires_at=clock() + 86400,
                owner_user_id=7,
            ),
            conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=_Outcomes(),
            list_files=client.track_listing(file_listing_service.list_files_for_paper),
            list_files_from_artifacts=client.track_listing(file_listing_service.list_files_for_paper_from_artifacts),
            add_files=supplement_add.add_files_to_paper_with_listing, clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()

    kinds = [kind for kind, _ in client.calls]
    assert kinds.count("reference") == 1
    assert kinds.count("show_all") == 3  # 1 initial + 2 polls; zero extra show_all for add
    # Under one-by-one readiness, pre-converted 20 is added immediately while still valid (1 check + 1 add download).
    assert kinds.count("download") == 2
    assert _final_entries(job) == {
        "20": ("added", None),
        "30": ("left_out", IN_TIME),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("extension", "fail_download_n", "expected_downloads", "expected_polls", "expected_entries"),
    [
        # File 0 converts on poll 1 (check download #1). Immediate add download #2 (text) returns 401 -> stops immediately before poll 2.
        ("xlsx", 2, 2, 1, {"30": ("queued", None), "32": ("waiting", None)}),
        # File 0 PDF converts on poll 1 (check download #1). Immediate add download #2 (text) succeeds, #3 (original PDF) returns 401 -> stops before poll 2.
        ("pdf", 3, 3, 1, {"30": ("queued", None), "32": ("waiting", None)}),
        # File 0 adds on poll 1 (#1 check, #2 text). File 1 converts on poll 2 (#3 check); add download #4 returns 401 -> file 0 stays added, file 1 pauses queued.
        ("xlsx", 4, 4, 2, {"30": ("added", None), "32": ("queued", None)}),
    ],
    ids=[
        "401_on_converted_text_download",
        "401_on_original_pdf_download",
        "401_on_second_file_preserves_first_added",
    ],
)
async def test_401_during_real_add_pauses_without_further_requests(
    job, monkeypatch, tmp_path, extension, fail_download_n, expected_downloads, expected_polls, expected_entries,
):
    """A 401 on converted-text or original-PDF download during an incremental add
    propagates DocumentSourceLoginExpired, preserves already-added siblings, pauses
    unfinished files, and sends zero subsequent requests."""
    polls, total, client = await _one_supplement_wait(
        monkeypatch, job, wait=300, poll=60, files=2,
        converts_at=lambda n: n - 1 if n <= 2 else None,
        fails=lambda kind, n, _in_listing: 401 if kind == "download" and n == fail_download_n else False,
        extension=extension, real_add=True, tmp_path=tmp_path,
    )

    assert polls == expected_polls
    kinds = [kind for kind, _ in client.calls]
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download")) == (
        1, 1 + expected_polls, expected_downloads,
    )
    assert total == 1 + expected_polls + (1 + expected_polls) + expected_downloads
    assert _final_entries(job) == expected_entries


@pytest.mark.asyncio
async def test_a_sweep_of_legal_settings_never_exceeds_the_supplement_waits_cap(job, monkeypatch):
    """Random settings, file counts, conversions and failures of reads and downloads,
    all sent as real HTTP requests through the adapter and the real listing service."""
    import random

    from src.lib.openai_agents.config import supplement_wait_max_polls

    generator = random.Random(16780)
    equal = 0
    for _ in range(200):
        wait = generator.choice([300, 610, 1800])
        poll = round(generator.uniform(max(5.0, wait / 60), wait / 3), 2)
        seed = generator.random()
        with pytest.MonkeyPatch.context() as each:
            polls, total, client = await _one_supplement_wait(
                each, job, wait=wait, poll=poll, files=generator.choice([1, 5, 19]),
                converts_at=lambda n, s=seed: random.Random(s * 7 + n).randrange(-3, 19),
                fails=lambda kind, n, in_listing, s=seed: random.Random(f"{s}{kind}{n}{in_listing}").random() < 0.3,
            )
        bound = supplement_wait_max_polls(wait_seconds=wait, listing_poll_seconds=poll)
        kinds = [kind for kind, _ in client.calls]
        assert polls + kinds.count("status") <= bound, (wait, poll, polls, bound)
        # Each retry of the initial listing consumes a poll interval and can
        # read the reference and artifacts. The first listing is outside the cap.
        assert kinds.count("reference") <= stage.get_document_source_listing_max_failed_reads()
        assert kinds.count("show_all") <= polls + kinds.count("reference")
        assert sum(kinds.count(kind) for kind in ("reference", "show_all", "status")) <= bound + 2
        assert total >= polls
        equal += polls + kinds.count("status") == bound
    assert equal > 0


def test_queued_entries_use_real_display_name_never_provider_id():
    plan = SupplementPlan(
        chosen=(
            _chosen("30", display_name="Table_S1.xlsx"),
            _chosen("40", converted_md5="md5-41", display_name=None),
            _chosen("50", display_name="   "),
        ),
        request_context=_context(),
        login_expires_at=None,
        owner_user_id=7,
    )

    queued = stage.queued_entries(plan)
    assert [(entry["provider_file_id"], entry["display_name"], entry["state"]) for entry in queued] == [
        ("30", "Table_S1.xlsx", "queued"),
        ("40", None, "queued"),
        ("50", None, "queued"),
    ]
    assert all(entry["display_name"] != entry["provider_file_id"] for entry in queued)


@pytest.mark.asyncio
async def test_login_expired_before_listing_keeps_chosen_display_name_never_provider_id(job):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB")], payloads={"21": GOOD_TABLE})
    _client, provider = _plain_provider()

    await _stage(
        job,
        chosen=[_chosen("20", converted_md5="md5-21", display_name="Table_S20.xlsx"), _chosen("30")],
        paper=paper,
        main_ready_at=clock(),
        clock=clock,
        provider=provider,
        login_expires_at=clock() + 300,
    )

    entries = job.progress[-1]["metadata"]["supplements"]
    assert [(e["provider_file_id"], e["display_name"], e["reason_code"]) for e in entries] == [
        ("20", "Table_S20.xlsx", None),
        ("30", None, None),
    ]


@pytest.mark.asyncio
async def test_whitespace_display_name_in_listing_and_unnamed_add_outcome_preserve_clean_names(job):
    clock = _Clock()
    pair_20 = _pair(20, "WB")
    pair_20[0]["display_name"] = "   "
    pair_30 = _pair(30, "WB")
    pair_30[0]["display_name"] = ""
    rows = [_abc_show_all_main_pdf(10, "WB"), *pair_20, *pair_30]
    paper = _Paper(rows, payloads={"21": GOOD_TABLE, "31": GOOD_TABLE})
    _client, provider = _plain_provider()

    class _UnnamedOutcomeAdd:
        async def __call__(self, document_id, owner_user_id, context, chosen, **kwargs):
            return AddResult(
                files=tuple(
                    FileOutcome(
                        item.provider_file_id,
                        "added",
                        file_id=uuid4(),
                        display_name="   " if item.provider_file_id == "20" else None,
                    )
                    for item in chosen
                )
            )

    await _stage(
        job,
        chosen=[
            _chosen("20", converted_md5="md5-21", display_name="Table_S20.xlsx"),
            _chosen("30", converted_md5="md5-31", display_name=None),
        ],
        paper=paper,
        main_ready_at=clock(),
        clock=clock,
        provider=provider,
        add=_UnnamedOutcomeAdd(),
    )

    entries = job.progress[-1]["metadata"]["supplements"]
    assert [(e["provider_file_id"], e["display_name"], e["state"]) for e in entries] == [
        ("20", "Table_S20.xlsx", "added"),
        ("30", None, "added"),
    ]


def test_waiting_message_uses_registered_provider_short_label_without_hardcoding(monkeypatch):
    plan = SupplementPlan(
        chosen=(_chosen("30", display_name="Table_S1.xlsx"),),
        request_context=_context(),
        login_expires_at=None,
        owner_user_id=7,
    )
    st = stage._Stage(job_id=JOB_ID, plan=plan, main_ready_at=1_000_000.0, clock=_Clock())
    st.entries["30"] = stage._Entry(
        provider_file_id="30",
        display_name="Table_S1.xlsx",
        state=stage.SupplementState.WAITING,
    )

    assert stage._waiting_message(st, provider_id="abc_literature") == (
        "Main paper ready. Waiting for ABC to convert 1 supplement; "
        "you can use the paper and leave this page."
    )

    monkeypatch.setattr(
        stage,
        "get_document_source_provider_metadata",
        lambda provider_id: {"short_label": "EXL", "display_label": "Example Literature"}
        if provider_id == "example_lit"
        else None,
    )
    assert stage._waiting_message(st, provider_id="example_lit") == (
        "Main paper ready. Waiting for EXL to convert 1 supplement; "
        "you can use the paper and leave this page."
    )
    assert stage._waiting_message(st, provider_id="unknown_source") == (
        "Main paper ready. Waiting for the document source to convert 1 supplement; "
        "you can use the paper and leave this page."
    )


@pytest.mark.asyncio
async def test_stage_with_initial_listing_failure_leaves_queued_files_out_without_calling_add(job, monkeypatch):
    """If the stage's initial listing fails with DocumentSourceError, QUEUED files end
    source_unavailable without triggering a fresh listing inside the add."""
    clock = _Clock()
    client, provider = _plain_provider()

    class _UnavailablePaper(_Paper):
        async def list_files(
            self,
            document_id,
            *,
            owner_user_id,
            provider,
            context,
            caller_reports_download_outages,
            conversion_result=None,
        ):
            self.listings += 1
            raise DocumentSourceUnavailable("provider unavailable")

    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "2")
    paper = _UnavailablePaper([])
    add, outcomes = await _stage(
        job, chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)], paper=paper, main_ready_at=clock(),
        clock=clock, provider=provider,
    )

    assert paper.listings == 2
    assert add.calls == []
    assert _final_entries(job) == {"20": ("left_out", "source_unavailable")}
    assert outcomes.ended == ["completed"]


@pytest.mark.asyncio
async def test_poll_reads_use_the_resolved_reference_so_licence_rules_stay_intact(job, monkeypatch):
    """ALL-1751: passing the resolved SourceReference to provider.list_artifacts during polling
    preserves copyright-licence access rules (open access allows no-MOD curators; unset licence
    refuses access)."""
    clock = _Clock()
    # Open-access paper: supplement belongs to FB only, curator has no authorized groups,
    # yet open_access=True grants GLOBAL access when the resolved SourceReference is passed.
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "FB"), _unconverted(30, "xlsx")],
        groups=(), licence_open=True, licence_name="CC BY 4.0",
    )

    def _abc_stores_30():
        paper.rows = [_abc_show_all_main_pdf(10, "FB"), *_pair(30, "FB")]
        paper.payloads = {"31": GOOD_TABLE}

    no_group_context = DocumentSourceRequestContext(
        provider_groups=(), authorized_group_ids=(),
        bearer_kind=ProviderBearerKind.CURATOR, curator_token="curator-token",
    )
    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=clock,
        on_read={1: _abc_stores_30}, context=no_group_context,
    )

    assert (client.reads, client.reference_reads, paper.listings, paper.reused_listings) == (1, 1, 1, 1)
    assert [file.provider_file_id for file in add.calls[0]] == ["30"]
    assert _final_entries(job) == {"30": ("added", None)}
    assert outcomes.ended == ["completed"]

    # Refused licence (licence name set, open_access=None): poll read must NOT grant access
    # even though the supplement lists WB and the curator has WB!
    clock2 = _Clock()
    refused_paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx")],
        groups=("WB",), licence_open=None, licence_name="Restricted License",
    )

    def _abc_stores_30_refused():
        refused_paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB")]
        refused_paper.payloads = {"31": GOOD_TABLE}

    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "120")
    client2, add2, outcomes2 = await _run(
        chosen=[_chosen("30")], paper=refused_paper, last_answer_payload=RUNNING, clock=clock2,
        on_read={1: _abc_stores_30_refused},
    )
    assert add2.calls == []
    assert _final_entries(job) == {"30": ("left_out", IN_TIME)}
    assert outcomes2.ended == ["completed"]


@pytest.mark.asyncio
async def test_poll_without_resolved_reference_fails_with_named_error_no_fallback(job):
    from dataclasses import replace

    from src.lib.document_sources.file_listing import FileListingError

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx")])

    async def _listing_without_reference(*args, **kwargs):
        built = await paper.list_files(*args, **kwargs)
        return replace(built, reference=None)

    client, provider = _plain_provider()
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result

    with pytest.raises(FileListingError):
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(chosen=(_chosen("30"),), request_context=_context(),
                                login_expires_at=clock() + 86400, owner_user_id=7),
            conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=_Outcomes(),
            list_files=_listing_without_reference,
            list_files_from_artifacts=paper.list_files_from_artifacts,
            add_files=_Add(), clock=clock, sleep=clock.sleep,
        )
    assert client.reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["valid", "disappeared", "lost_access"])
async def test_max_failed_reads_on_waiting_file_does_not_retry_a_fourth_time_and_revalidates_queued_file(
    job, monkeypatch, tmp_path, mode,
):
    """ALL-1751 review: 1 QUEUED file A + 1 WAITING file B whose check returns HTTP 500 3 times
    stops at strictly 3 check attempts for B (never 4), ends B not_converted_in_time, and
    revalidates A against the latest poll's rows with zero extra show_all or check downloads."""
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store

    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60")
    clock = _Clock()
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)

    b_check_downloads = 0

    class _FailingWaitingHttpAbc(_HttpAbc):
        def _rows(self):
            rows = [_abc_show_all_main_pdf(10, "WB")]
            if self.polls < 3 or mode == "valid":
                rows.extend(_pair(20, "WB", content=GOOD_TABLE))
            elif mode == "lost_access":
                rows.extend(_pair(20, "FB", converted_mods=("WB",), content=GOOD_TABLE))
            if self.polls >= 1:
                rows.extend(_pair(30, "WB", content=GOOD_TABLE))
            else:
                rows.append(_unconverted(30, "xlsx"))
            return rows

        def handle(self, request):
            nonlocal b_check_downloads
            if request.url.path.endswith("/31"):
                b_check_downloads += 1
            return super().handle(request)

    client = _FailingWaitingHttpAbc(
        ids=[30], extension="xlsx", converts_at=lambda _n: None,
        fails=lambda kind, _n, in_listing: 500 if kind == "download" and in_listing and client.polls >= 1 else False,
    )
    provider = client.provider()

    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(
                chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")),
                request_context=_context(), login_expires_at=clock() + 86400, owner_user_id=7,
            ),
            conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=_Outcomes(),
            list_files=client.track_listing(file_listing_service.list_files_for_paper),
            list_files_from_artifacts=client.track_listing(file_listing_service.list_files_for_paper_from_artifacts),
            add_files=supplement_add.add_files_to_paper_with_listing, clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()

    kinds = [kind for kind, _ in client.calls]
    assert client.polls == 3
    assert kinds.count("reference") == 1
    assert kinds.count("show_all") == 4  # 1 initial + 3 polls; zero extra show_all
    assert b_check_downloads == 3  # strictly max_failed_reads (3), never a 4th attempt
    # Pre-converted A is added immediately at t=0 (1 check + 1 add download) while valid,
    # and B strictly stops at 3 failed check attempts.
    assert kinds.count("download") == 5
    assert _final_entries(job) == {"20": ("added", None), "30": ("left_out", IN_TIME)}


@pytest.mark.asyncio
async def test_cancel_at_wait_expiry_stops_before_final_pre_add_revalidation(job, monkeypatch):
    """stage.checkpoint() runs before pre-add revalidation so a cancel requested as a
    file finishes stops cleanly without rebuilding the listing or adding."""
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60")
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "FB"), _unconverted(30, "xlsx")],
        groups=(), licence_open=True, licence_name="CC BY 4.0",
    )

    def _convert_and_cancel_on_poll():
        paper.rows = [_abc_show_all_main_pdf(10, "FB"), *_pair(30, "FB")]
        paper.payloads = {"31": GOOD_TABLE}
        job.cancel_requested = True

    revalidation_calls = 0
    original_resolve = _AbcClient.show_reference

    async def _counting_resolve(self, *args, **kwargs):
        nonlocal revalidation_calls
        revalidation_calls += 1
        return await original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(_AbcClient, "show_reference", _counting_resolve)
    _client, add, outcomes = await _run(
        chosen=[_chosen("30")],
        paper=paper, last_answer_payload=RUNNING, clock=clock,
        on_read={1: _convert_and_cancel_on_poll},
    )

    assert revalidation_calls == 0
    assert add.calls == []
    assert outcomes.ended == ["cancelled"]
    assert _final_entries(job) == {
        "30": ("left_out", "import_cancelled"),
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["upfront", "raced_under_lock"])
async def test_stage_catches_file_removal_unfinished_cleanly_without_stage_failure(
    job, monkeypatch, tmp_path, when,
):
    """ALL-1751 review: FileRemovalUnfinished raised upfront or under _insert_rows lock is
    caught in run_supplement_stage, preserving error_code='file_removal_unfinished' without
    failing the stage, re-raising, or reporting to Sentry."""
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store

    reported = []
    monkeypatch.setattr(stage, "report_runtime_exception", lambda exc, **kwargs: reported.append(kwargs))
    clock = _Clock()
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)

    client = _HttpAbc(ids=[], extension="xlsx", converts_at=lambda _n: None, fails=lambda *_: False)

    def _rows_with_20():
        return [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB", content=GOOD_TABLE)]

    client._rows = _rows_with_20  # type: ignore[method-assign]
    provider = client.provider()

    if when == "upfront":
        monkeypatch.setattr(
            supplement_add, "_paper_state",
            lambda *_a, **_k: supplement_add._PaperState(
                owner_subject="owner-subject", status="completed", file_count=1, ready_text_bytes=1_000,
                next_tab_order=1, leftovers=(), source_provider="abc_literature",
                source_provider_reference_id="101", source_provider_reference_curie="AGRKB:101",
                live_provider_file_ids=frozenset({"10"}),
                removed_provider_file_ids=frozenset({"20"}),
            ),
        )
    else:
        def _race_removed(doc_id, _rows, _copy_ids=None, _text_bytes=None, on_insert_in_session=None):
            raise supplement_add.FileRemovalUnfinished(doc_id)

        monkeypatch.setattr(supplement_add, "_insert_rows", _race_removed)

    outcomes = _Outcomes()
    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(
                chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5),),
                request_context=_context(), login_expires_at=clock() + 86400, owner_user_id=7,
            ),
            conversion_requested=False, last_answer=None, main_ready_at=clock(),
            provider=provider, weaviate_client=object(), outcomes=outcomes,
            list_files=file_listing_service.list_files_for_paper,
            list_files_from_artifacts=file_listing_service.list_files_for_paper_from_artifacts,
            add_files=supplement_add.add_files_to_paper_with_listing,
            clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()

    assert reported == []
    assert outcomes.ended == ["completed"]
    final_meta = job.progress[-1]["metadata"]
    assert final_meta["error_code"] == "file_removal_unfinished"
    assert _final_entries(job) == {"20": ("left_out", FileReason.PAPER_BUSY_WHEN_READY.value)}
    assert file_listing_service.provider_observations_from_jobs([final_meta]) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "licence_outcome",
    [
        "restricted",
        "unchanged",
        "resolve_error",
        "resolve_401",
    ],
)
async def test_open_access_reference_revalidated_once_before_add_after_polls(
    job, monkeypatch, tmp_path, licence_outcome,
):
    """An open-access (GLOBAL) reference revalidates GET /reference once before adding
    a supplement that converted after wall-clock wait time elapsed. If the licence became
    restricted, show_all is refreshed once with the new reference so the file is NOT added
    (0 add downloads). If GET /reference returns 401, it pauses. If unchanged, 0 extra
    show_all calls are made and the file joins."""
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store

    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60")
    clock = _Clock()
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)

    class _OpenAccessHttpAbc(_HttpAbc):
        def _rows(self):
            # Both main and supplement belong to FB only; the WB curator can read them
            # ONLY while the reference's open copyright licence grants GLOBAL access.
            rows = [_abc_show_all_main_pdf(10, "FB")]
            if self.polls >= 1:
                rows.extend(_pair(30, "FB", content=GOOD_TABLE))
            else:
                rows.append(_unconverted(30, "xlsx"))
            return rows

        def handle(self, request):
            if self.polls >= 1 and licence_outcome == "restricted":
                self.show_reference_payload = _abc_reference_record(
                    copyright_license_open_access=False,
                    copyright_license_name="Restricted License",
                )
            return super().handle(request)

    def _fails(kind: str, n: int, _in_listing: bool):
        if licence_outcome == "resolve_error" and kind == "reference" and n == 2:
            return 500
        if licence_outcome == "resolve_401" and kind == "reference" and n == 2:
            return 401
        return False

    client = _OpenAccessHttpAbc(
        ids=[30],
        extension="xlsx",
        converts_at=lambda _n: None,
        fails=_fails,
    )
    client.show_reference_payload = _abc_reference_record(
        copyright_license_open_access=True,
        copyright_license_name="CC BY 4.0",
    )
    provider = client.provider()

    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(
                chosen=(_chosen("30"),),
                request_context=_context(), login_expires_at=clock() + 86400, owner_user_id=7,
            ),
            conversion_requested=True, last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(), provider=provider, weaviate_client=object(), outcomes=_Outcomes(),
            list_files=client.track_listing(file_listing_service.list_files_for_paper),
            list_files_from_artifacts=client.track_listing(file_listing_service.list_files_for_paper_from_artifacts),
            add_files=supplement_add.add_files_to_paper_with_listing, clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()

    kinds = [kind for kind, _ in client.calls]
    assert kinds.count("reference") == 2  # 1 initial + 1 pre-add open-licence check
    if licence_outcome == "restricted":
        # 1 initial + 1 poll + 1 refresh after licence changed = 3 show_all; 0 add downloads (only 1 poll check)
        assert kinds.count("show_all") == 3
        assert kinds.count("download") == 1
        assert _final_entries(job) == {
            "30": ("left_out", FileReason.FILE_NOT_IN_REFERENCE.value),
        }
    elif licence_outcome == "unchanged":
        # 1 initial + 1 poll; ZERO extra show_all when reference metadata is unchanged
        assert kinds.count("show_all") == 2
        assert kinds.count("download") == 2  # 1 poll check + 1 add download
        assert _final_entries(job) == {"30": ("added", None)}
    elif licence_outcome == "resolve_401":
        # 401 on pre-add resolve_reference maps to DocumentSourceLoginExpired -> paused (0 add downloads)
        assert kinds.count("show_all") == 2
        assert kinds.count("download") == 1
        assert _final_entries(job) == {
            "30": ("queued", None),
        }
    else:
        # Fail closed on pre-add resolve_reference 500: 0 extra show_all, 0 add downloads
        assert kinds.count("show_all") == 2
        assert kinds.count("download") == 1
        assert _final_entries(job) == {
            "30": ("left_out", FileReason.SOURCE_UNAVAILABLE.value),
        }


@pytest.mark.asyncio
async def test_stage_prebuilt_add_401_preserves_earlier_settled_refusal_and_display_name(
    job, monkeypatch, tmp_path,
):
    """ALL-1751 review: in run_supplement_stage's prebuilt-listing add, if file 1 settles as
    file_changed_since_listed before file 2's download returns 401, file 1 keeps its settled
    refusal and display name while file 2 ends login_expired with zero further requests."""
    from src.lib.document_sources import file_listing_service, supplement_add
    from tests.unit.lib.document_sources.test_file_listing import _Store

    clock = _Clock()
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)

    client = _HttpAbc(
        ids=[],
        extension="xlsx",
        converts_at=lambda _n: None,
        # Downloads #1 and #2 are initial listing checks for 21 and 41; #3 is add download of 41 -> 401.
        fails=lambda kind, n, _in_listing: 401 if kind == "download" and n == 3 else False,
    )

    def _two_files():
        return [
            _abc_show_all_main_pdf(10, "WB"),
            *_pair(20, "WB", content=GOOD_TABLE),
            *_pair(40, "WB", content=GOOD_TABLE),
        ]

    client._rows = _two_files  # type: ignore[method-assign]
    provider = client.provider()

    outcomes = _Outcomes()
    try:
        await stage.run_supplement_stage(
            job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
            plan=SupplementPlan(
                chosen=(
                    _chosen("20", converted_md5="0" * 32),  # stale checksum -> file_changed_since_listed
                    _chosen("40", converted_md5=GOOD_TABLE_MD5),
                ),
                request_context=_context(), login_expires_at=clock() + 86400, owner_user_id=7,
            ),
            conversion_requested=False, last_answer=None, main_ready_at=clock(),
            provider=provider, weaviate_client=object(), outcomes=outcomes,
            list_files=client.track_listing(file_listing_service.list_files_for_paper),
            list_files_from_artifacts=file_listing_service.list_files_for_paper_from_artifacts,
            add_files=supplement_add.add_files_to_paper_with_listing,
            clock=clock, sleep=clock.sleep,
        )
    finally:
        await provider.aclose()

    assert job.status == "paused" and not outcomes.ended
    entries = {
        entry["provider_file_id"]: (entry["display_name"], entry["state"], entry["reason_code"])
        for entry in job.progress[-1]["metadata"]["supplements"]
    }
    assert entries == {
        "20": ("Made_up_S20.xlsx", "left_out", FileReason.FILE_CHANGED_SINCE_LISTED.value),
        "40": ("Made_up_S40.xlsx", "queued", None),
    }
    kinds = [kind for kind, _ in client.calls]
    assert (kinds.count("reference"), kinds.count("show_all"), kinds.count("download")) == (1, 1, 3)


@pytest.mark.asyncio
@pytest.mark.parametrize("content_redaction", ["false", "true"])
@pytest.mark.parametrize(
    ("scenario", "expected_phase", "expected_counts", "expected_entries"),
    [
        (
            "initial_show_all_503",
            "initial_listing",
            {"chosen_count": 2, "added_count": 0, "unavailable_count": 2, "failed_read_count": 3},
            {"20": ("left_out", "source_unavailable"), "30": ("left_out", IN_TIME)},
        ),
        (
            "initial_reference_502",
            "initial_listing",
            {"chosen_count": 1, "added_count": 0, "unavailable_count": 1, "failed_read_count": 3},
            {"20": ("left_out", "source_unavailable")},
        ),
        (
            "poll_exhausted_502",
            "poll_exhausted",
            {"chosen_count": 2, "added_count": 1, "unavailable_count": 1, "failed_read_count": 3},
            {"20": ("added", None), "30": ("left_out", IN_TIME)},
        ),
        (
            "status_exhausted_503",
            "poll_exhausted",
            {"chosen_count": 2, "added_count": 1, "unavailable_count": 1, "failed_read_count": 3},
            {"20": ("added", None), "30": ("left_out", IN_TIME)},
        ),
        (
            "listing_deadline_502",
            "poll_exhausted",
            {"chosen_count": 2, "added_count": 1, "unavailable_count": 1, "failed_read_count": 1},
            {"20": ("added", None), "30": ("left_out", IN_TIME)},
        ),
        (
            "status_request_budget_503",
            "poll_exhausted",
            {"chosen_count": 2, "added_count": 1, "unavailable_count": 1, "failed_read_count": 2},
            {"20": ("added", None), "30": ("left_out", IN_TIME)},
        ),
        (
            "pre_add_revalidation_503",
            "pre_add_revalidation",
            {"chosen_count": 2, "added_count": 0, "unavailable_count": 1, "failed_read_count": 1},
            {"20": ("left_out", "source_unavailable"), "30": ("left_out", IN_TIME)},
        ),
        (
            "status_and_revalidation_deadline_503",
            "pre_add_revalidation",
            {"chosen_count": 2, "added_count": 0, "unavailable_count": 2, "failed_read_count": 2},
            {"20": ("left_out", "source_unavailable"), "30": ("left_out", IN_TIME)},
        ),
        (
            "poll_exhausted_and_revalidation_503",
            "pre_add_revalidation",
            {"chosen_count": 2, "added_count": 0, "unavailable_count": 2, "failed_read_count": 3},
            {"20": ("left_out", "source_unavailable"), "30": ("left_out", IN_TIME)},
        ),
    ],
)
async def test_terminal_listing_outage_serialized_capture_reports_once_with_fixed_tags_and_counts(
    job,
    monkeypatch,
    tmp_path,
    caplog,
    content_redaction,
    scenario,
    expected_phase,
    expected_counts,
    expected_entries,
):
    """ALL-1787: terminal listing outages emit one serialized Sentry warning with fixed tags/counts and zero leakage."""
    import json

    import sentry_sdk
    from sentry_sdk.transport import Transport

    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources import file_listing_service
    from src.lib.logging_config import JsonFormatter
    from src.lib.observability.sentry import before_send
    from tests.unit.lib.document_sources.test_file_listing import _Store

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", content_redaction)
    secret_token = "curator-secret-token-777"
    secret_filename = "Confidential_Table_S99.xlsx"
    secret_curie = "AGRKB:101"
    events = []

    class _MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(
                item.get_event() for item in envelope.items if item.headers["type"] == "event"
            )

    _install_fake_add_storage(monkeypatch, _Store(), tmp_path)
    clock = _Clock()
    context = DocumentSourceRequestContext(
        provider_groups=("WBStaff",),
        authorized_group_ids=("WB",),
        bearer_kind=ProviderBearerKind.CURATOR,
        curator_token=secret_token,
    )

    if scenario == "initial_show_all_503":
        client = _HttpAbc(
            ids=[],
            extension="xlsx",
            converts_at=lambda _n: None,
            fails=lambda kind, _n, _in_listing: 503 if kind == "show_all" else False,
        )
        chosen = (_chosen("20", converted_md5=GOOD_TABLE_MD5, display_name=secret_filename), _chosen("30"))
        last_answer = _map_conversion_result(RUNNING, provider="abc_literature")
        conversion_requested = True
        login_expires_in = 86400
    elif scenario == "initial_reference_502":
        client = _HttpAbc(
            ids=[],
            extension="xlsx",
            converts_at=lambda _n: None,
            fails=lambda kind, _n, _in_listing: 502 if kind == "reference" else False,
        )
        chosen = (_chosen("20", converted_md5=GOOD_TABLE_MD5, display_name=secret_filename),)
        last_answer = None
        conversion_requested = False
        login_expires_in = 86400
    elif scenario in (
        "poll_exhausted_502", "status_exhausted_503", "listing_deadline_502", "status_request_budget_503",
    ):
        if scenario == "listing_deadline_502":
            monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "90")
        elif scenario == "status_request_budget_503":
            monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "4")
        client = _HttpAbc(
            ids=[],
            extension="xlsx",
            converts_at=lambda _n: None,
            fails=(
                (lambda kind, _n, _in_listing: 503 if kind == "status" else False)
                if scenario in ("status_exhausted_503", "status_request_budget_503") else
                (lambda kind, n, _in_listing: 502 if kind == "show_all" and n >= 2 else False)
            ),
        )
        client._rows = lambda: [  # type: ignore[method-assign]
            _abc_show_all_main_pdf(10, "WB"),
            *_pair(20, "WB", content=GOOD_TABLE),
            _unconverted(30, "pdf"),
        ]
        chosen = (_chosen("20", converted_md5=GOOD_TABLE_MD5, display_name=secret_filename), _chosen("30"))
        last_answer = _map_conversion_result(RUNNING, provider="abc_literature")
        conversion_requested = True
        login_expires_in = 86400
    elif scenario in ("pre_add_revalidation_503", "status_and_revalidation_deadline_503"):
        def deadline_failure(kind, n, _in_listing):
            if kind == "status" and scenario == "status_and_revalidation_deadline_503":
                return 503
            return 503 if kind == "reference" and n >= 2 else False

        client = _HttpAbc(
            ids=[],
            extension="xlsx",
            converts_at=lambda _n: None,
            fails=deadline_failure,
        )
        client.show_reference_payload = _abc_reference_record(
            copyright_license_open_access=True,
            copyright_license_name="CC BY 4.0",
        )
        client._rows = lambda: [  # type: ignore[method-assign]
            _abc_show_all_main_pdf(10, "WB"),
            *(_pair(20, "WB", content=GOOD_TABLE) if client.polls >= 1 else [_unconverted(20, "xlsx")]),
            _unconverted(30, "pdf"),
        ]
        chosen = (_chosen("20", display_name=secret_filename), _chosen("30"))
        last_answer = _map_conversion_result(RUNNING, provider="abc_literature")
        conversion_requested = True
        # End the wait after 1 poll (when 20 converts and pre-add revalidation fails once at deadline).
        monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "90")
        login_expires_in = 86400
    else:
        # 20 converts on poll 1 and pre-add global reference revalidation exhausts 3x 503 retries,
        # which also exhausts the stage failure budget for waiting sibling 30.
        client = _HttpAbc(
            ids=[],
            extension="xlsx",
            converts_at=lambda _n: None,
            fails=lambda kind, n, _in_listing: (
                503 if kind == "reference" and n >= 2 else False
            ),
        )
        client.show_reference_payload = _abc_reference_record(
            copyright_license_open_access=True,
            copyright_license_name="CC BY 4.0",
        )
        client._rows = lambda: [  # type: ignore[method-assign]
            _abc_show_all_main_pdf(10, "WB"),
            *(_pair(20, "WB", content=GOOD_TABLE) if client.polls >= 1 else [_unconverted(20, "xlsx")]),
            _unconverted(30, "pdf"),
        ]
        chosen = (_chosen("20", display_name=secret_filename), _chosen("30"))
        last_answer = _map_conversion_result(RUNNING, provider="abc_literature")
        conversion_requested = True
        login_expires_in = 86400

    provider = client.provider()
    outcomes = _Outcomes()
    add = _Add()

    with caplog.at_level("WARNING"), sentry_sdk.Client(
        dsn="http://public@localhost/1",
        transport=_MemoryTransport,
        before_send=before_send,
        default_integrations=False,
        include_local_variables=False,
    ) as sentry_client, sentry_sdk.isolation_scope() as scope:
        scope.set_client(sentry_client)
        try:
            await stage.run_supplement_stage(
                job_id=JOB_ID,
                document_id=DOCUMENT_ID,
                owner_user_id=7,
                plan=SupplementPlan(
                    chosen=chosen,
                    request_context=context,
                    login_expires_at=clock() + login_expires_in,
                    owner_user_id=7,
                ),
                conversion_requested=conversion_requested,
                last_answer=last_answer,
                main_ready_at=clock(),
                provider=provider,
                weaviate_client=object(),
                outcomes=outcomes,
                list_files=client.track_listing(file_listing_service.list_files_for_paper),
                list_files_from_artifacts=client.track_listing(
                    file_listing_service.list_files_for_paper_from_artifacts
                ),
                add_files=add,
                clock=clock,
                sleep=clock.sleep,
            )
        finally:
            await provider.aclose()

    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == expected_entries
    assert len(events) == 1
    event = events[0]
    assert event["level"] == "warning"
    assert "request" not in event
    assert event["fingerprint"] == ["supplement_stage_listing_unavailable", expected_phase]
    assert event["tags"]["runtime_component"] == "document_sources"
    assert event["tags"]["operation"] == "supplement_stage_listing_unavailable"
    assert event["tags"]["failure_category"] == "dependency_outage"
    assert event["tags"]["failure_type"] == "DocumentSourceUnavailable"
    assert event["tags"]["phase"] == expected_phase
    assert event["tags"]["provider"] == "abc_literature"
    runtime_ctx = event["contexts"]["runtime_exception"]
    assert runtime_ctx == {
        "component": "document_sources",
        "operation": "supplement_stage_listing_unavailable",
        **expected_counts,
    }
    assert len(event["exception"]["values"]) == 1
    if content_redaction == "false":
        assert (
            event["exception"]["values"][0]["value"]
            == "Document source unavailable while listing supplements"
        )

    serialized = json.dumps(events)
    formatter = JsonFormatter()
    formatted_logs = "\n".join(formatter.format(rec) for rec in caplog.records)
    for private_value in (DOCUMENT_ID, JOB_ID, secret_token, secret_filename, secret_curie, "made-up failure"):
        assert private_value not in serialized
        assert private_value not in formatted_logs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "recovered_retry_then_converted",
        "recovered_retry_then_wait_timeout",
        "recovered_status_then_request_budget",
        "expected_non_conversion_final_answer",
        "expected_non_conversion_wait_limit",
        "expired_login_initial_listing",
        "expired_login_after_transient_502",
        "non_outage_400_listing_error",
        "cancelled_after_initial_outage",
    ],
)
async def test_listing_outage_stays_quiet_for_recovered_retries_expected_outcomes_and_expired_login(
    job, monkeypatch, case,
):
    """ALL-1787: recovered retries, ordinary non-conversion, expired login, 4xx, and cancels emit no outage report."""
    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )
    clock = _Clock()

    if case == "recovered_retry_then_converted":
        paper = _Paper(
            [_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx")],
            payloads={"31": GOOD_TABLE},
        )
        client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=paper,
            last_answer_payload=RUNNING,
            clock=clock,
            read_error=_http(502),
            failing_reads={1, 2},
            on_read={3: lambda: setattr(paper, "rows", [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB")])},
        )
        assert client.reads == 3
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("added", None)}
    elif case == "recovered_retry_then_wait_timeout":
        monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "240")
        paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])
        client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=paper,
            last_answer_payload=RUNNING,
            clock=clock,
            read_error=_http(502),
            failing_reads={1, 2},
            login_expires_in=86400,  # 3 polls total: 2 failed + 1 recovered, then wait ends normally
        )
        assert client.reads == 3
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("left_out", IN_TIME)}
    elif case == "recovered_status_then_request_budget":
        monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "4")
        client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=_Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")]),
            last_answer_payload=RUNNING,
            clock=clock,
            abc_answers=[_http(503), RUNNING],
        )
        assert client.status_reads == client.reads == 2
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("left_out", IN_TIME)}
    elif case == "expected_non_conversion_final_answer":
        paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])
        _client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=paper,
            last_answer_payload=_answer_payload("converted", []),
            clock=clock,
        )
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("left_out", "provider_not_converted")}
    elif case == "expected_non_conversion_wait_limit":
        monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "180")
        paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])
        _client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=paper,
            last_answer_payload=RUNNING,
            clock=clock,
            login_expires_in=86400,
        )
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("left_out", IN_TIME)}
    elif case == "expired_login_initial_listing":
        client, provider = _plain_provider()

        class _ExpiredPaper(_Paper):
            async def list_files(self, *args, **kwargs):
                raise DocumentSourceLoginExpired("token expired")

        _add, outcomes = await _stage(
            job,
            chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)],
            paper=_ExpiredPaper([]),
            main_ready_at=clock(),
            clock=clock,
            provider=provider,
        )
        assert job.status == "paused" and not outcomes.ended
        assert _final_entries(job) == {"20": ("queued", None)}
    elif case == "expired_login_after_transient_502":
        paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])

        class _FlakyThenExpiredClient(_AbcClient):
            async def show_referencefiles(self, reference, *, request_bearer_token=None):
                self.reads += 1
                if self.reads == 1:
                    raise _http(502)
                raise _http(401)

        from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result

        client = _FlakyThenExpiredClient(paper=paper)
        provider = provider_from_fake(client)
        outcomes = _Outcomes()
        await stage.run_supplement_stage(
            job_id=JOB_ID,
            document_id=DOCUMENT_ID,
            owner_user_id=7,
            plan=SupplementPlan(
                chosen=(_chosen("30"),),
                request_context=_context(),
                login_expires_at=clock() + 86400,
                owner_user_id=7,
            ),
            conversion_requested=True,
            last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
            main_ready_at=clock(),
            provider=provider,
            weaviate_client=object(),
            outcomes=outcomes,
            list_files=paper.list_files,
            list_files_from_artifacts=paper.list_files_from_artifacts,
            add_files=_Add(),
            clock=clock,
            sleep=clock.sleep,
        )
        assert client.reads == 2
        assert job.status == "paused" and not outcomes.ended
        assert _final_entries(job) == {"30": ("waiting", None)}
    elif case == "non_outage_400_listing_error":
        paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])
        client, _add, outcomes = await _run(
            chosen=[_chosen("30")],
            paper=paper,
            last_answer_payload=RUNNING,
            clock=clock,
            read_error=_http(400),
        )
        assert client.reads == 3
        assert outcomes.ended == ["completed"]
        assert _final_entries(job) == {"30": ("left_out", IN_TIME)}
    else:
        # Initial listing hits 503, but the curator cancelled before completion.
        _client, provider = _plain_provider()

        class _UnavailableThenCancelledPaper(_Paper):
            async def list_files(self, *args, **kwargs):
                job.cancel_requested = True
                raise DocumentSourceUnavailable("provider unavailable")

        _add, outcomes = await _stage(
            job,
            chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5)],
            paper=_UnavailableThenCancelledPaper([]),
            main_ready_at=clock(),
            clock=clock,
            provider=provider,
        )
        assert outcomes.ended == ["cancelled"]

    assert reported == []


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_cap, expected_reads", [(8, 3), (2, 1)], ids=["failure-limit", "request-budget"])
async def test_listing_outage_reporting_failure_preserves_completed_job_outcome(
    job, monkeypatch, caplog, poll_cap, expected_reads,
):
    """ALL-1787: a Sentry delivery exception never breaks the completed supplement stage outcome."""
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", str(poll_cap))
    secret_reporter_detail = "private-sentry-transport-secret-42"

    def _broken_reporter(*_args, **_kwargs):
        raise RuntimeError(secret_reporter_detail)

    monkeypatch.setattr(stage, "report_runtime_exception", _broken_reporter)
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "pdf")],
        payloads={"21": GOOD_TABLE},
    )

    with caplog.at_level("WARNING"):
        client, add, outcomes = await _run(
            chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")],
            paper=paper,
            last_answer_payload=RUNNING,
            clock=clock,
            read_error=_http(502),
        )

    assert client.reads == expected_reads
    assert [file.provider_file_id for file in add.calls[0]] == ["20"]
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"20": ("added", None), "30": ("left_out", IN_TIME)}
    assert caplog.messages.count("Supplement listing outage reporting unavailable") == 1
    assert secret_reporter_detail not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["normal_completion", "file_removal_unfinished"])
async def test_listing_outage_stays_quiet_when_job_finalized_after_last_checkpoint(
    job, monkeypatch, path,
):
    """ALL-1787: if a paper delete finalizes the job between the last checkpoint and mark_completed, emit no outage."""
    from uuid import UUID

    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result
    from src.lib.document_sources.supplement_add import FileRemovalUnfinished

    reported = []
    monkeypatch.setattr(
        stage, "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "pdf")],
        payloads={"21": GOOD_TABLE},
    )
    client = _AbcClient(paper=paper, read_error=_http(502))
    provider = provider_from_fake(client)
    outcomes = _Outcomes(complete_persisted=False)

    class _RefusingAdd(_Add):
        async def __call__(self, *args, **kwargs):
            raise FileRemovalUnfinished(UUID(DOCUMENT_ID))

    add = _RefusingAdd() if path == "file_removal_unfinished" else _Add()
    await stage.run_supplement_stage(
        job_id=JOB_ID,
        document_id=DOCUMENT_ID,
        owner_user_id=7,
        plan=SupplementPlan(
            chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")),
            request_context=_context(),
            login_expires_at=clock() + 86400,
            owner_user_id=7,
        ),
        conversion_requested=True,
        last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
        main_ready_at=clock(),
        provider=provider,
        weaviate_client=object(),
        outcomes=outcomes,
        list_files=paper.list_files,
        list_files_from_artifacts=paper.list_files_from_artifacts,
        add_files=add,
        clock=clock,
        sleep=clock.sleep,
    )

    assert client.reads == (0 if path == "file_removal_unfinished" else 3)
    assert outcomes.ended == ["completed"]
    assert reported == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("persisted_job", "expected_reported"),
    [
        (SimpleNamespace(status="completed"), True),
        (SimpleNamespace(status="cancelled"), False),
        (None, False),
    ],
    ids=["completed", "cancelled_by_delete", "deleted_row"],
)
async def test_production_outcomes_completed_gates_listing_outage_on_persisted_status(
    monkeypatch, persisted_job, expected_reported,
):
    """ALL-1787: upload_execution_service._Outcomes.completed returns True only when mark_completed persists completed."""
    from uuid import UUID

    from src.lib.pdf_jobs import upload_execution_service as exec_module
    from src.lib.pdf_jobs.upload_execution_service import UploadExecutionService

    captured_outcomes = []

    def _capture_start(*, job_id, run, outcomes):
        captured_outcomes.append(outcomes)
        return asyncio.create_task(asyncio.sleep(0))

    monkeypatch.setattr(stage, "start_supplement_stage", _capture_start)
    monkeypatch.setattr(
        exec_module.pdf_job_service,
        "complete_import_and_start_supplement_wait",
        lambda **_kwargs: (
            SimpleNamespace(status="completed", message="ready"),
            SimpleNamespace(job_id=JOB_ID),
        ),
    )
    monkeypatch.setattr(
        exec_module.pdf_job_service,
        "mark_completed",
        lambda **_kwargs: persisted_job,
    )

    service = UploadExecutionService(
        pipeline_tracker=SimpleNamespace(),
        document_source_provider_factory=lambda: _plain_provider()[1],
    )
    monkeypatch.setattr(service, "_sync_tracker_from_terminal_job", lambda *_a, **_k: asyncio.sleep(0))
    request = SimpleNamespace(
        job_id=UUID(JOB_ID),
        document_id=UUID(DOCUMENT_ID),
        supplements=SupplementPlan(
            chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5),),
            request_context=_context(),
            login_expires_at=None,
            owner_user_id=7,
        ),
    )

    await service._complete_main_paper(
        request,
        message="Paper ready",
        conversion_requested=False,
        last_answer=None,
        observability_receipt=None,
    )

    assert len(captured_outcomes) == 1
    assert await captured_outcomes[0].completed() is expected_reported


@pytest.mark.asyncio
@pytest.mark.parametrize("report_fails", [False, True])
async def test_supplement_stage_routes_validator_unavailable_to_stage_failure_and_sentry(
    monkeypatch,
    tmp_path,
    report_fails: bool,
) -> None:
    """Caller 2 (wait stage): validator outage must fail the stage and report to Sentry, never complete."""
    from src.lib.document_sources import file_listing_service, supplement_add
    from src.lib.document_sources.models import DocumentSourceMarkdownValidatorUnavailable
    from tests.unit.lib.document_sources.test_file_listing import _Store

    abc = _HttpAbc(
        ids=(20,),
        extension="xlsx",
        converts_at=lambda _poll: None,
        fails=lambda *_args: False,
    )
    abc.converted = [20]
    store = _Store()
    _install_fake_add_storage(monkeypatch, store, tmp_path)
    provider = abc.provider()
    monkeypatch.setattr(
        provider,
        "validate_markdown",
        lambda _md: (_ for _ in ()).throw(
            DocumentSourceMarkdownValidatorUnavailable("ABC validator missing")
        ),
    )

    progress_updates: list[dict] = []
    monkeypatch.setattr(stage.pdf_job_service, "is_cancel_requested", lambda **_k: False)
    monkeypatch.setattr(
        stage.pdf_job_service,
        "get_job_by_id",
        lambda **_k: SimpleNamespace(status="running", cancel_requested=False),
    )
    monkeypatch.setattr(
        stage.pdf_job_service,
        "update_progress",
        lambda **kwargs: progress_updates.append(kwargs),
    )

    report_calls: list[dict] = []

    def _report(exc, **kwargs):
        report_calls.append({"exc": exc, **kwargs})
        if report_fails:
            raise RuntimeError("sentry down")
        return True

    monkeypatch.setattr(stage, "report_runtime_exception", _report)

    outcomes = _Outcomes()
    plan = SupplementPlan(
        chosen=(_chosen("20", converted_md5=GOOD_TABLE_MD5),),
        request_context=_context(),
        login_expires_at=None,
        owner_user_id=7,
    )

    async def _run() -> None:
        await stage.run_supplement_stage(
            job_id=JOB_ID,
            document_id=DOCUMENT_ID,
            owner_user_id=7,
            plan=plan,
            conversion_requested=False,
            last_answer=None,
            main_ready_at=0.0,
            clock=lambda: 0.0,
            provider=provider,
            weaviate_client=object(),
            outcomes=outcomes,
            list_files=file_listing_service.list_files_for_paper,
            list_files_from_artifacts=file_listing_service.list_files_for_paper_from_artifacts,
            add_files=supplement_add.add_files_to_paper_with_listing,
        )

    task = stage.start_supplement_stage(job_id=JOB_ID, run=_run, outcomes=outcomes)
    await task

    assert outcomes.ended == [f"failed: {stage.SUPPLEMENT_STAGE_FAILED_MESSAGE}"]
    assert progress_updates
    last_entries = progress_updates[-1]["metadata"]["supplements"]
    assert last_entries[0]["reason_code"] == FileReason.SUPPLEMENT_STAGE_FAILED.value
    assert last_entries[0]["reason_code"] != FileReason.SOURCE_UNAVAILABLE.value
    assert last_entries[0]["reason_code"] != FileReason.MARKDOWN_INVALID.value
    assert len(report_calls) == 1
    assert report_calls[0]["component"] == "document_sources"
    assert report_calls[0]["operation"] == "supplement_stage"
    assert report_calls[0]["tags"] == {
        "failure_type": "DocumentSourceMarkdownValidatorUnavailable"
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failed,expected", [(True, FAILED), (False, NOT_CONVERTED)])
async def test_add_request_preserves_ready_files_and_provider_refusal_reasons(job, monkeypatch, failed, expected):
    from tests.unit.lib.document_sources.test_file_listing_tickable import _main_text

    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION", "true")
    receipts = []
    def claim(**kwargs):
        receipts.append(kwargs)
        return True

    monkeypatch.setattr(stage.pdf_job_service, "record_provider_conversion_request", claim)
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _main_text(11), _unconverted(30, "pdf"), *_pair(50, "WB")],
                   payloads={"51": GOOD_TABLE})
    answer = _answer_payload("failed", [_job_entry(30, "supplement", "failed")]) if failed else _answer_payload("converted", [])
    client, add, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50", converted_md5=GOOD_TABLE_MD5), _chosen("99")],
        paper=paper, last_answer_payload=None, abc_answers=[answer], clock=_Clock(),
        conversion_requested=False, request_for_add=True,
    )
    assert receipts == [{"job_id": JOB_ID}]
    assert client.requests == 1
    assert outcomes.ended == ["completed"]
    assert [file.provider_file_id for file in add.calls[0]] == ["50"]
    assert _final_entries(job) == {"30": ("left_out", expected), "50": ("added", None),
                                   "99": ("left_out", "file_not_in_reference")}


@pytest.mark.asyncio
async def test_conversion_request_outage_reports_only_fixed_context(monkeypatch, caplog):
    from unittest.mock import AsyncMock, Mock
    from src.lib.document_sources.models import DocumentSourceUnavailable, SourceReference
    from src.lib.document_sources.supplement_conversion import request_supplement_conversion
    from src.lib.document_sources.file_reasons import FileReason

    secret = "fake-private-provider-details"
    provider = Mock(request_conversion=AsyncMock(side_effect=DocumentSourceUnavailable(secret)))
    capture = Mock()
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", capture)
    answer, reason = await request_supplement_conversion(
        provider, SourceReference(provider="test", reference_id="fake-private-id"), _context(),
    )
    assert answer is None and reason is FileReason.SOURCE_UNAVAILABLE
    capture.assert_called_once()
    error, = capture.call_args.args
    assert error.__context__ is error.__cause__ is None
    assert capture.call_args.kwargs["operation"] == "supplement_conversion_request_failed"
    assert capture.call_args.kwargs["include_request"] is False
    for private in [secret, "fake-private-id", _context().curator_token]:
        assert private not in str(capture.call_args) + caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [401, 403])
async def test_conversion_http_refusals_preserve_settled_reasons(job, monkeypatch, status):
    from unittest.mock import Mock
    from tests.unit.lib.document_sources.test_file_listing_tickable import _main_text

    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION", "true")
    monkeypatch.setattr(stage.pdf_job_service, "record_provider_conversion_request", lambda **_: True)
    capture = Mock()
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", capture)
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _main_text(11), _unconverted(30, "pdf"), *_pair(50, "WB")],
                   payloads={"51": GOOD_TABLE})
    client, add, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50", converted_md5=GOOD_TABLE_MD5), _chosen("99")],
        paper=paper, last_answer_payload=None, abc_answers=[_http(status)], clock=_Clock(),
        conversion_requested=False, request_for_add=True,
    )
    assert client.requests == 1
    assert paper.listings == 1 and client.reads == 0
    assert outcomes.ended == ([] if status == 401 else ["completed"])
    entries = _final_entries(job)
    assert entries["99"] == ("left_out", "file_not_in_reference")
    if status == 401:
        assert add.calls == []
        assert entries["30"] == ("waiting", None)
        assert entries["50"] == ("queued", None)
    else:
        assert [[file.provider_file_id for file in files] for files in add.calls] == [["50"]]
        assert entries["30"] == ("left_out", "access_denied")
        assert entries["50"] == ("added", None)
    capture.assert_not_called()


@pytest.mark.asyncio
async def test_cancel_requested_during_conversion_claim_finalizes_without_sending(job, monkeypatch):
    from src.lib.exceptions import PDFCancellationError
    from tests.unit.lib.document_sources.test_file_listing_tickable import _main_text

    def cancelled_under_lock(**kwargs):
        job.cancel_requested = True
        raise PDFCancellationError("Processing cancelled by user request")

    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION", "true")
    monkeypatch.setattr(stage.pdf_job_service, "record_provider_conversion_request", cancelled_under_lock)
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _main_text(11), _unconverted(30, "pdf")])
    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=None, clock=_Clock(),
        conversion_requested=False, request_for_add=True,
    )
    assert client.requests == 0 and not add.calls
    assert outcomes.ended == ["cancelled"]
    assert _final_entries(job) == {"30": ("left_out", "import_cancelled")}

@pytest.mark.asyncio
@pytest.mark.parametrize("published", [False, True])
async def test_absent_inline_office_job_checks_one_fresh_listing(job, published):
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "docx")])

    def publish():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB", extension="docx")]
        paper.payloads = {"31": GOOD_TABLE}

    client, _, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING, clock=_Clock(),
        abc_answers=[_answer_payload("not_converted", [_job_entry(30, "supplement", "pending")])],
        on_read={1: publish} if published else {},
    )
    assert (client.requests, client.status_reads, client.reads) == (0, 1, 1)
    assert outcomes.ended == ["completed"]
    assert _final_entries(job)["30"] == (("added", None) if published else ("left_out", NOT_CONVERTED))


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "reason"), [("failed", FAILED), ("not_converted", NOT_CONVERTED)])
async def test_resume_confirms_terminal_status_and_never_submits(job, status, reason):
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "pdf")])
    answer = _answer_payload(status, [_job_entry(30, "supplement", "failed")] if status == "failed" else [])
    client = _AbcClient([RUNNING, answer, answer], paper=paper)
    provider = provider_from_fake(client)
    plan = SupplementPlan(chosen=(_chosen("30"),), request_context=_context(), login_expires_at=None, owner_user_id=7)
    outcomes, add = _Outcomes(), _Add()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7, plan=plan,
        resume_entries=stage.queued_entries(plan), conversion_requested=False, last_answer=None,
        main_ready_at=clock(), provider=provider, weaviate_client=None, outcomes=outcomes,
        list_files=paper.list_files, list_files_from_artifacts=paper.list_files_from_artifacts,
        add_files=add, clock=clock, sleep=clock.sleep,
    )
    assert (client.requests, client.status_reads, client.reads) == (0, 3, 3)
    assert outcomes.ended == ["completed"] and not add.calls
    assert _final_entries(job) == {"30": ("left_out", reason)}


@pytest.mark.asyncio
@pytest.mark.parametrize("poll_cap, unavailable_reads, expected_reads, recovered", [
    pytest.param(6, 1, 2, True, id="one-blip"),
    pytest.param(2, 1, 1, False, id="request-budget-exhausted"),
    pytest.param(10, 5, 3, False, id="consecutive-failure-limit"),
])
async def test_global_pre_add_retries_transient_reference_read_within_budget(
    job, monkeypatch, poll_cap, unavailable_reads, expected_reads, recovered,
):
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "FB"), _unconverted(30, "xlsx")],
        groups=(), licence_open=True, licence_name="CC BY 4.0",
    )

    def publish():
        paper.rows = [_abc_show_all_main_pdf(10, "FB"), *_pair(30, "FB")]
        paper.payloads = {"31": GOOD_TABLE}

    reads = 0
    original_read = _AbcClient.show_reference

    async def reference_after_blip(self, *args, **kwargs):
        nonlocal reads
        reads += 1
        if reads <= unavailable_reads:
            raise DocumentSourceUnavailable("synthetic private upstream error")
        return await original_read(self, *args, **kwargs)

    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "3")
    monkeypatch.setattr(_AbcClient, "show_reference", reference_after_blip)
    monkeypatch.setattr(stage, "get_document_source_max_polls_per_wait", lambda: poll_cap)
    reports = []
    monkeypatch.setattr(stage, "report_runtime_exception", lambda exc, **kwargs: reports.append(kwargs))
    client, add, outcomes = await _run(
        chosen=[_chosen("30")], paper=paper, last_answer_payload=RUNNING,
        clock=_Clock(), on_read={1: publish},
    )
    assert reads == expected_reads
    assert client.reads == (2 if recovered else 1)
    assert client.requests == 0
    assert outcomes.ended == ["completed"]
    if not recovered:
        assert not add.calls
        assert _final_entries(job) == {"30": ("left_out", FileReason.SOURCE_UNAVAILABLE.value)}
        assert len(reports) == 1
        assert reports[0]["operation"] == "supplement_stage_listing_unavailable"
        assert reports[0]["context"]["failed_read_count"] == expected_reads
        assert "synthetic private upstream error" not in repr(reports)
    else:
        assert [chosen.provider_file_id for chosen in add.calls[0]] == ["30"]
        assert _final_entries(job) == {"30": ("added", None)}
        assert not reports


@pytest.mark.asyncio
async def test_supplements_become_readable_one_by_one_as_each_converts(job):
    """Each converted supplement is added immediately instead of waiting for siblings."""
    clock = _Clock()
    paper = _Paper([
        _abc_show_all_main_pdf(10, "WB"),
        _unconverted(30, "xlsx"),
        _unconverted(50, "pdf"),
    ])
    added_at_reads: list[tuple[int, list[str]]] = []

    class _TrackingAdd(_Add):
        async def __call__(self, *args, **kwargs):
            files = args[3]
            added_at_reads.append((client.reads, [f.provider_file_id for f in files]))
            return await super().__call__(*args, **kwargs)

    def _abc_converts_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), _unconverted(50, "pdf")]
        paper.payloads = {"31": GOOD_TABLE}

    def _abc_converts_50():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), *_pair(50, "WB")]
        paper.payloads = {"31": GOOD_TABLE, "51": GOOD_TABLE}

    add = _TrackingAdd()
    client = _AbcClient(
        [RUNNING],
        paper=paper,
        on_read={1: _abc_converts_30, 3: _abc_converts_50},
    )
    provider = provider_from_fake(client)
    from agr_ai_curation_alliance.document_sources.abc_literature import _map_conversion_result

    outcomes = _Outcomes()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7,
        plan=SupplementPlan(
            chosen=(_chosen("30", display_name="Table_S1.xlsx"), _chosen("50", display_name="Table_S2.pdf")),
            request_context=_context(), login_expires_at=clock() + 24 * 3600, owner_user_id=7,
        ),
        conversion_requested=True,
        last_answer=_map_conversion_result(RUNNING, provider="abc_literature"),
        main_ready_at=clock(), provider=provider, weaviate_client=object(),
        outcomes=outcomes, list_files=paper.list_files,
        list_files_from_artifacts=paper.list_files_from_artifacts, add_files=add,
        clock=clock, sleep=clock.sleep,
    )

    assert added_at_reads == [(1, ["30"]), (3, ["50"])]
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"30": ("added", None), "50": ("added", None)}
    # Between poll 1 and poll 2, progress persisted 30 as added while 50 stayed waiting.
    mid_wait = [
        p for p in job.progress
        if p["stage"] == "waiting_for_supplements"
        and any(e["provider_file_id"] == "30" and e["state"] == "added" for e in p["metadata"]["supplements"])
        and any(e["provider_file_id"] == "50" and e["state"] == "waiting" for e in p["metadata"]["supplements"])
    ]
    assert mid_wait


@pytest.mark.asyncio
async def test_already_converted_supplement_added_before_polling_unconverted_sibling(job):
    """Pre-converted supplements become readable right away before sleeping for unconverted ones."""
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), _unconverted(30, "pdf")],
        payloads={"21": GOOD_TABLE},
    )
    add_timestamps: list[tuple[float, list[str]]] = []

    class _TimedAdd(_Add):
        async def __call__(self, *args, **kwargs):
            add_timestamps.append((clock(), [f.provider_file_id for f in args[3]]))
            return await super().__call__(*args, **kwargs)

    def _abc_converts_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(20, "WB"), *_pair(30, "WB")]
        paper.payloads = {"21": GOOD_TABLE, "31": GOOD_TABLE}

    add = _TimedAdd()
    client, _, outcomes = await _run(
        chosen=[_chosen("20", converted_md5=GOOD_TABLE_MD5), _chosen("30")],
        paper=paper, last_answer_payload=RUNNING, clock=clock, add=add,
        on_read={2: _abc_converts_30},
    )

    assert add_timestamps == [(1_000_000.0, ["20"]), (1_000_120.0, ["30"])]
    assert client.reads == 2
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"20": ("added", None), "30": ("added", None)}


@pytest.mark.asyncio
async def test_auth_expiry_after_first_supplement_added_preserves_added_and_pauses_remaining(job):
    """When login expires mid-wait, already-added files stay added and remaining ones pause."""
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx"), _unconverted(50, "pdf")])

    def _abc_converts_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), _unconverted(50, "pdf")]
        paper.payloads = {"31": GOOD_TABLE}

    client, add, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50")],
        paper=paper, last_answer_payload=RUNNING, clock=clock,
        abc_answers=[RUNNING, DocumentSourceLoginExpired("expired")],
        on_read={1: _abc_converts_30},
    )

    assert [[f.provider_file_id for f in call] for call in add.calls] == [["30"]]
    assert job.status == "paused"
    assert not outcomes.ended
    assert _final_entries(job) == {"30": ("added", None), "50": ("waiting", None)}
    assert job.progress[-1]["metadata"]["supplements"][0]["file_id"] is not None


@pytest.mark.asyncio
async def test_cancel_mid_wait_keeps_already_added_supplement_and_cancels_remaining(job):
    """Cancelling after supplement 1 became ready leaves supplement 1 added and cancels supplement 2."""
    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx"), _unconverted(50, "pdf")])

    def _abc_converts_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), _unconverted(50, "pdf")]
        paper.payloads = {"31": GOOD_TABLE}

    async def _sleep_then_cancel(seconds: float) -> None:
        await clock.sleep(seconds)
        if any(
            e["provider_file_id"] == "30" and e["state"] == "added"
            for p in job.progress
            for e in (p.get("metadata") or {}).get("supplements", [])
        ):
            job.cancel_requested = True

    client, add, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50")],
        paper=paper, last_answer_payload=RUNNING, clock=clock,
        on_read={1: _abc_converts_30}, sleep=_sleep_then_cancel,
    )

    assert [[f.provider_file_id for f in call] for call in add.calls] == [["30"]]
    assert outcomes.ended == ["cancelled"]
    assert _final_entries(job) == {"30": ("added", None), "50": ("left_out", "import_cancelled")}


@pytest.mark.asyncio
async def test_single_file_download_error_leaves_only_that_file_out_and_keeps_waiting(job):
    """A provider download error while adding file 1 must not abort still-waiting file 2."""
    from src.lib.document_sources.models import DocumentSourceError

    clock = _Clock()
    paper = _Paper([_abc_show_all_main_pdf(10, "WB"), _unconverted(30, "xlsx"), _unconverted(50, "pdf")])

    def _abc_converts_30():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), _unconverted(50, "pdf")]
        paper.payloads = {"31": GOOD_TABLE}

    def _abc_converts_50():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), *_pair(50, "WB")]
        paper.payloads = {"31": GOOD_TABLE, "51": GOOD_TABLE}

    class _FailFirstAdd(_Add):
        async def __call__(self, *args, **kwargs):
            files = args[3]
            if files[0].provider_file_id == "30":
                raise DocumentSourceError("download failed")
            return await super().__call__(*args, **kwargs)

    add = _FailFirstAdd()
    _, _, outcomes = await _run(
        chosen=[_chosen("30"), _chosen("50")],
        paper=paper, last_answer_payload=RUNNING, clock=clock, add=add,
        on_read={1: _abc_converts_30, 2: _abc_converts_50},
    )

    assert [[f.provider_file_id for f in call] for call in add.calls] == [["50"]]
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {
        "30": ("left_out", FileReason.SOURCE_UNAVAILABLE.value),
        "50": ("added", None),
    }


@pytest.mark.asyncio
async def test_resume_skips_already_added_and_adds_newly_converted_immediately(job):
    """On resume, files already added stay untouched and newly finished files add before polling."""
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), *_pair(40, "WB"), _unconverted(50, "pdf")],
        payloads={"31": GOOD_TABLE, "41": GOOD_TABLE},
    )

    def _abc_converts_50():
        paper.rows = [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), *_pair(40, "WB"), *_pair(50, "WB")]
        paper.payloads = {"31": GOOD_TABLE, "41": GOOD_TABLE, "51": GOOD_TABLE}

    client = _AbcClient([RUNNING], paper=paper, on_read={1: _abc_converts_50})
    provider = provider_from_fake(client)
    plan = SupplementPlan(
        chosen=(_chosen("30"), _chosen("40"), _chosen("50")),
        request_context=_context(), login_expires_at=None, owner_user_id=7,
    )
    saved_entries = [
        {"provider_file_id": "30", "display_name": "S1.xlsx", "state": "added", "reason_code": None, "observed_at": None, "file_id": str(uuid4()), "measured_value": None, "limit_value": None},
        {"provider_file_id": "40", "display_name": "S2.xlsx", "state": "waiting", "reason_code": None, "observed_at": None, "file_id": None, "measured_value": None, "limit_value": None},
        {"provider_file_id": "50", "display_name": "S3.pdf", "state": "waiting", "reason_code": None, "observed_at": None, "file_id": None, "measured_value": None, "limit_value": None},
    ]
    outcomes, add = _Outcomes(), _Add()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7, plan=plan,
        resume_entries=saved_entries, conversion_requested=False, last_answer=None,
        main_ready_at=clock(), provider=provider, weaviate_client=None, outcomes=outcomes,
        list_files=paper.list_files, list_files_from_artifacts=paper.list_files_from_artifacts,
        add_files=add, clock=clock, sleep=clock.sleep,
    )

    assert [[f.provider_file_id for f in call] for call in add.calls] == [["40"], ["50"]]
    assert outcomes.ended == ["completed"]
    assert _final_entries(job) == {"30": ("added", None), "40": ("added", None), "50": ("added", None)}


@pytest.mark.asyncio
async def test_download_outage_counts_survive_pause_and_direct_unavailable_exception(job, monkeypatch):
    """Pre-pause download outages and direct DocumentSourceUnavailable exceptions report once on completion."""
    clock = _Clock()
    paper = _Paper(
        [_abc_show_all_main_pdf(10, "WB"), *_pair(30, "WB"), *_pair(40, "WB")],
        payloads={"31": GOOD_TABLE, "41": GOOD_TABLE},
    )
    reported = []
    monkeypatch.setattr(
        stage,
        "report_download_outage",
        lambda **kwargs: reported.append(kwargs),
    )

    paused_calls = []
    monkeypatch.setattr(
        stage.pdf_job_service,
        "pause_supplement_wait",
        lambda **kwargs: paused_calls.append(kwargs),
    )

    class _UnavailableThenLoginExpired(_Add):
        async def __call__(self, *args, **kwargs):
            files = args[3]
            if files[0].provider_file_id == "30":
                raise DocumentSourceUnavailable("503 while downloading")
            raise DocumentSourceLoginExpired("401 expired")

    client = _AbcClient([RUNNING], paper=paper)
    provider = provider_from_fake(client)
    plan = SupplementPlan(
        chosen=(_chosen("30", converted_md5=GOOD_TABLE_MD5), _chosen("40", converted_md5=GOOD_TABLE_MD5)),
        request_context=_context(), login_expires_at=None, owner_user_id=7,
    )
    outcomes = _Outcomes()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7, plan=plan,
        conversion_requested=False, last_answer=None,
        main_ready_at=clock(), provider=provider, weaviate_client=None, outcomes=outcomes,
        list_files=paper.list_files, list_files_from_artifacts=paper.list_files_from_artifacts,
        add_files=_UnavailableThenLoginExpired(), caller_reports_download_outages=False,
        clock=clock, sleep=clock.sleep,
    )
    assert len(paused_calls) == 1
    assert paused_calls[0]["outage_counts"] == {
        "download_unavailable_count": 1,
        "provenance_unavailable_count": 0,
    }
    assert reported == []

    # Resuming with the persisted outage counts finishes 40 and reports the single aggregate warning.
    outcomes_resumed = _Outcomes()
    await stage.run_supplement_stage(
        job_id=JOB_ID, document_id=DOCUMENT_ID, owner_user_id=7, plan=plan,
        resume_entries=paused_calls[0]["supplements"],
        resume_outage_counts=paused_calls[0]["outage_counts"],
        conversion_requested=False, last_answer=None,
        main_ready_at=clock(), provider=provider, weaviate_client=None, outcomes=outcomes_resumed,
        list_files=paper.list_files, list_files_from_artifacts=paper.list_files_from_artifacts,
        add_files=_Add(), caller_reports_download_outages=False,
        clock=clock, sleep=clock.sleep,
    )
    assert outcomes_resumed.ended == ["completed"]
    assert len(reported) == 1
    assert reported[0]["operation"] == "supplement_add_download_unavailable"
    assert reported[0]["counts"] == {"unavailable_count": 1, "added_count": 1, "chosen_count": 2}
