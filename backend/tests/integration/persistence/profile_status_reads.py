"""Opt-in PostgreSQL scheduling benchmark. See docs/developer/investigations/status-reads.md."""

import asyncio
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from functools import partial
from math import ceil
import os
import platform
from statistics import median
from threading import get_ident
from time import perf_counter, sleep
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.responses import StreamingResponse
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session, sessionmaker

from src.api import batch, pdf_jobs
from src.models.sql import Batch, PDFDocument, PDFDocumentFile, PdfProcessingJob
from src.models.sql.user import User
from tests.pdf_document_test_support import ensure_test_pdf_owner, new_paper

# Fixed synthetic workload, independent of application polling and timeouts.
REPEATS = 20
TICK = 0.002
DELAY = 0.040
ROUTES = (
    pdf_jobs.list_pdf_jobs,
    batch.list_batches,
    batch.get_running_batch_count,
    batch.list_terminal_batches,
)


@pytest.fixture
def database(monkeypatch):
    url = make_url(os.environ["DATABASE_URL"])
    assert url.host == "postgres-test", "Use the disposable backend-persistence-tests service"
    schema = f"status_reads_{uuid4().hex}"
    engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, pool_pre_ping=True)
    opened = set()

    class TrackedSession(Session):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.thread = get_ident()
            opened.add(self)

        def close(self):
            assert self.thread == get_ident()
            super().close()
            opened.remove(self)

    @event.listens_for(TrackedSession, "after_begin")
    def check_thread(session, transaction, connection):
        assert session.thread == get_ident()

    sessions = sessionmaker(bind=engine, class_=TrackedSession, autoflush=False, expire_on_commit=False)

    async def provision(principal):
        return SimpleNamespace(id=int(principal.subject))

    monkeypatch.setattr(pdf_jobs.job_service, "SessionLocal", sessions)
    for api in (pdf_jobs, batch):
        monkeypatch.setattr(api, "provision_user_async", provision)

    try:
        with engine.begin() as conn:
            conn.execute(text(f"CREATE SCHEMA {schema}"))
            for model in (User, PDFDocument, PDFDocumentFile, PdfProcessingJob, Batch):
                model.__table__.create(conn)
            conn.execute(text("CREATE TABLE curation_flows (id uuid PRIMARY KEY, name text)"))
        try:
            yield engine, sessions, opened
        finally:
            with engine.begin() as conn:
                conn.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    finally:
        engine.dispose()


def seed(db, name, count):
    owner = ensure_test_pdf_owner(db, auth_sub=name)
    jobs, running, completed = set(), set(), set()
    flow = uuid4()
    db.execute(text("INSERT INTO curation_flows VALUES (:id, 'Sample')"), {"id": flow})
    for _ in range(count):
        paper = uuid4()
        db.add(
            new_paper(
                id=paper,
                user_id=owner,
                filename="sample.pdf",
                status="processing",
                file_path=f"sample/{paper}",
                file_hash=paper.hex * 2,
                file_size=100,
                page_count=1,
            )
        )
        db.flush()
        job = uuid4()
        jobs.add(str(job))
        db.add(PdfProcessingJob(id=job, document_id=paper, user_id=owner, status="running"))
        for status, ids in (("running", running), ("completed", completed)):
            batch_id = uuid4()
            ids.add(batch_id)
            done = status == "completed"
            db.add(
                Batch(
                    id=batch_id,
                    user_id=owner,
                    flow_id=flow,
                    status=status,
                    total_documents=1,
                    completed_documents=int(done),
                    completed_at=datetime.now(timezone.utc) if done else None,
                )
            )
    return owner, jobs, running, completed


async def request(route, sessions, owner, worker):
    async def invoke():
        user = {"sub": str(owner)}
        if route is pdf_jobs.list_pdf_jobs:
            return await route(user=user, status=None, document_id=None, window_days=7, limit=50, offset=0)
        with sessions() as db:
            if route is batch.list_batches:
                return await route(user=user, db=db, status="active")
            return await route(user=user, db=db)

    if worker:
        # Run the same async handler body, including session lifetime, entirely in the worker.
        return await asyncio.to_thread(lambda: asyncio.run(invoke()))
    return await invoke()


def check_result(route, result, dataset):
    owner, jobs, running, completed = dataset
    if route is pdf_jobs.list_pdf_jobs:
        assert result.total == len(jobs)
        assert {job.job_id for job in result.jobs} == jobs
        assert all(job.user_id == owner and job.status == "running" for job in result.jobs)
    elif route is batch.get_running_batch_count:
        assert result == {"running_count": len(running), "pending_documents": len(running)}
    else:
        if route is batch.list_batches:
            assert result.total == len(running)
        expected = running if route is batch.list_batches else completed
        assert {row.id for row in result.batches} == expected


async def sample(read, phase, metrics):
    """Arm both timers before the read, either before event 0 or just after it."""
    ready = asyncio.Event()
    finished = asyncio.Event()
    sent = []
    frames = [b"data: first\n\n", b"data: second\n\n", b"data: done\n\n"]

    async def tokens():
        for index, frame in enumerate(frames):
            if index == phase:
                ready.set()
            await asyncio.sleep(TICK)
            yield frame

    async def send(message):
        if message.get("body"):
            sent.append((message["body"], perf_counter()))

    async def heartbeat():
        peak = 0.0
        while not finished.is_set():
            due = perf_counter() + TICK
            await asyncio.sleep(TICK)
            peak = max(peak, perf_counter() - due)
        metrics["lag"].append(peak)

    result = None
    response = StreamingResponse(tokens(), media_type="text/event-stream")
    async with asyncio.TaskGroup() as group:
        group.create_task(heartbeat())
        start = perf_counter()
        stream = group.create_task(response.stream_response(send))
        await ready.wait()
        if read is not None:
            read_start = perf_counter()
            result = await read()
            metrics["wall"].append(perf_counter() - read_start)
        await stream
        finished.set()

    assert [body for body, _ in sent] == frames
    if phase == 0:
        metrics["first"].append(sent[0][1] - start)
    else:
        metrics["gap"].append(sent[1][1] - sent[0][1])
    return result


def report(route, workload, mode, metrics):
    def summary(values):
        if not values:
            return "—"
        tail = sorted(values)[ceil(0.95 * len(values)) - 1]
        return f"{median(values) * 1000:.2f}/{tail * 1000:.2f}"

    cells = [summary(metrics[key]) for key in ("wall", "sql", "lag", "first", "gap")]
    print(f"| {route} | {workload} | {mode} | " + " | ".join(cells) + " |")


async def test_profile_status_reads(database):
    engine, sessions, opened = database
    with sessions.begin() as db:
        idle = seed(db, "idle", 0)
        active = seed(db, "active", 10)
        seed(db, "other", 1)
        version = db.scalar(text("SHOW server_version"))

    print(f"\nPython {platform.python_version()} {platform.machine()}, PostgreSQL {version}")
    print(f"{REPEATS} trials per phase, tick={TICK}s, injected={DELAY}s, lock waits unavailable")
    print("Median/p95 milliseconds. Wall, SQL and peak lag pool both phases.")
    print("| Route | Dataset | Mode | Wall | SQL | Peak lag | First | Gap |")
    print("|---|---|---|---|---|---|---|---|")
    control = defaultdict(list)
    for _ in range(REPEATS):
        for phase in (0, 1):
            await sample(None, phase, control)
    report("stream", "control", "—", control)

    # Only one status request is in flight. Exclude the injected wait from cursor time.
    durations = []

    @event.listens_for(engine, "before_cursor_execute")
    def before(conn, cursor, statement, parameters, context, executemany):
        if delay and not durations:
            sleep(delay)
        context.started = perf_counter()

    @event.listens_for(engine, "after_cursor_execute")
    def after(conn, cursor, statement, parameters, context, executemany):
        durations.append(perf_counter() - context.started)

    for route in ROUTES:
        # Warm the query cache and executor outside both phases.
        delay = 0
        for worker in (False, True):
            check_result(route, await request(route, sessions, active[0], worker), active)
        for workload, dataset, delay in (
            ("idle", idle, 0),
            ("active", active, 0),
            ("delayed", active, DELAY),
        ):
            results = {False: defaultdict(list), True: defaultdict(list)}
            for repeat in range(REPEATS):
                for worker in (False, True) if repeat % 2 == 0 else (True, False):
                    read = partial(request, route, sessions, dataset[0], worker)
                    for phase in (0, 1):
                        durations.clear()
                        result = await sample(read, phase, results[worker])
                        assert durations
                        results[worker]["sql"].append(sum(durations))
                        assert not opened and engine.pool.checkedout() == 0
                        check_result(route, result, dataset)
            for worker, measurements in results.items():
                report(route.__name__, workload, "worker" if worker else "inline", measurements)

    event.remove(engine, "before_cursor_execute", before)
    event.remove(engine, "after_cursor_execute", after)
    # Outside the timings, prove both modes still commit stale-job recovery.
    for worker in (False, True):
        with sessions.begin() as db:
            owner, jobs, _, _ = seed(db, f"stale-{worker}", 1)
            db.flush()
            job = db.get(PdfProcessingJob, jobs.pop())
            job.updated_at = datetime.now(timezone.utc) - timedelta(days=1)
        result = await request(pdf_jobs.list_pdf_jobs, sessions, owner, worker)
        assert [row.status for row in result.jobs] == ["failed"]
        with sessions() as db:
            assert db.get(PdfProcessingJob, job.id).status == "failed"
            assert db.get(PDFDocument, job.document_id).status == "failed"
        assert not opened and engine.pool.checkedout() == 0
