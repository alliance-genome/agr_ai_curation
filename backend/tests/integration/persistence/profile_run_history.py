"""Opt-in pre-call profile. See docs/developer/investigations/run-history-cost.md."""

from collections import Counter, defaultdict
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from math import ceil
from statistics import median
from time import perf_counter
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from agents.run import CallModelData, ModelInputData
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.lib.context import agent_request_scope
from src.lib.openai_agents import document_references as refs
from src.lib.openai_agents.evidence_spans import build_evidence_spans
from src.lib.openai_agents.model_context_view import run_config_with_history
from src.lib.openai_agents.run_history import (
    HistoryRequestError, HistoryScope, HistoryStore, RunHistory, exact_json,
)
from src.lib.weaviate_client import chunks
from src.models.sql.agent_run_history import AgentHistoryEvent, AgentHistoryPayload
from src.models.sql.database import engine
from tests.integration.persistence.test_document_references import source_record as source_record
from tests.readable_files_support import single_file

CALLS = 20
REPEATS = 20
INSTRUCTIONS = "Use the supplied test records."


def workload(mode, repeat, document_id, file):
    """Vary payload identity independently of call identity and source identity."""
    sources, items, expected = {}, [], []
    for i in range(CALLS):
        index = i if mode == "distinct" else 0
        record = 0 if mode == "identical" else i
        chunk_id = str(UUID(int=index + 1))
        text = f"Synthetic passage {index:02d}."
        sources[chunk_id] = dict(id=chunk_id, chunk_index=index, document_id=document_id, text=text)
        span, = build_evidence_spans(chunk_id=chunk_id, chunk_text=text)
        args = {"entity": f"item-{record:02d}", "selections": [{"chunk_index": index, "span_index": 0}]}
        # Give even the projected items fresh payload hashes across samples.
        call_id = f"{mode}-{repeat:02d}-{i:02d}"
        call = dict(type="function_call", name="record_evidence", call_id=call_id, arguments=exact_json(args))
        visible = dict(status="verified", evidence_record_id=f"record-{record:02d}", verified_quote=text)
        source = dict(document_id=document_id, chunk_id=chunk_id, file_id=file.file_id, file_name=file.display_name)
        payload = dict(**visible, **source, entity=args["entity"], chunk_ids=[chunk_id],
                       source_span_ids=[span.span_id], span_ids=[span.span_id],
                       source_fragments=[{**source, **span.to_dict()}])
        output = dict(type="function_call_output", call_id=call_id, output=exact_json(payload))
        items.extend([call, output])
        expected.extend([call, {**output, "output": exact_json({**visible, "chunk_index": index})}])
    return sources, items, expected


@contextmanager
def elapsed(times, key):
    start = perf_counter()
    yield
    times[key] += (perf_counter() - start) * 1000


@contextmanager
def measure_sql(db, times, counts):
    """Time driver executions for both history writes and readable-file queries."""
    def before(conn, cursor, statement, parameters, context, executemany):
        context.profile_start = perf_counter()

    def after(conn, cursor, statement, parameters, context, executemany):
        times["sql"] += (perf_counter() - context.profile_start) * 1000
        counts["statements"] += 1

    event.listen(db, "before_cursor_execute", before)
    event.listen(db, "after_cursor_execute", after)
    try:
        yield
    finally:
        event.remove(db, "after_cursor_execute", after)
        event.remove(db, "before_cursor_execute", before)


def instrument(monkeypatch, history, sources, times, counts, saved):
    """Observe the existing filter, including its worker-thread and commit boundaries."""
    def time_async(obj, name, key):
        original = getattr(obj, name)

        async def measured(*args, **kwargs):
            with elapsed(times, key):
                return await original(*args, **kwargs)

        monkeypatch.setattr(obj, name, measured)

    time_async(history, "capture_input", "capture")
    time_async(history, "checkpoint", "checkpoint")
    time_async(refs, "project_model_source_items", "projection")
    record = history.record
    append = history.store.append
    resolve = refs.resolve_readable_files

    async def measured_record(kind, *args, **kwargs):
        if kind in {"model_input_manifest", "context_view"}:
            with elapsed(times, kind):
                return await record(kind, *args, **kwargs)
        return await record(kind, *args, **kwargs)

    def measured_append(scope, kind, *args, **kwargs):
        counts["attempts"] += 1
        with elapsed(times, "store"):
            ref = append(scope, kind, *args, **kwargs)
        saved[kind] = ref
        return ref

    @event.listens_for(history.store.session_factory, "after_commit")
    def committed(session):
        counts["commits"] += 1

    async def lookup(*, chunk_id, user_id, document_id):
        counts["chunks"] += 1
        with elapsed(times, "chunk"):
            chunk = sources[chunk_id]
            assert (user_id, document_id) == (history.scope.owner_id, chunk["document_id"])
            return chunk

    def files(document_id, user_id):
        counts["files"] += 1
        with elapsed(times, "files"):
            return resolve(document_id, user_id)

    monkeypatch.setattr(history, "record", measured_record)
    monkeypatch.setattr(history.store, "append", measured_append)
    monkeypatch.setattr(chunks, "get_chunk_by_id", lookup)
    monkeypatch.setattr(refs, "resolve_readable_files", files)


async def offline_stream(model_data):
    assert model_data.input
    yield "ok"


def verify_recovery(history, saved_pair, original, projected):
    """Read both passes through a new store, with normal authorization and hash checks."""
    store = HistoryStore(history.store.session_factory)
    scope = history.scope
    recovered = {}
    for kind, items in (("model_input_manifest", original), ("model_context_checkpoint", projected)):
        fresh, replay = [store.read(scope, saved[kind])["payload"] for saved in saved_pair]
        assert fresh == replay
        assert fresh["complete"] and fresh["instructions"] == INSTRUCTIONS
        ids = fresh["items"]
        assert len(set(ids)) == len(items)
        assert [store.read(scope, ref)["payload"] for ref in ids] == items
        recovered[kind] = fresh
    manifest = recovered["model_input_manifest"]
    checkpoint = recovered["model_context_checkpoint"]
    for index, item in enumerate(original):
        if item == projected[index]:
            assert manifest["items"][index] == checkpoint["items"][index]
    assert checkpoint["completed_tool_call_ids"] == [
        item["call_id"] for item in original if item.get("type") == "function_call_output"
    ]
    with pytest.raises(HistoryRequestError):
        store.read(replace(scope, owner_id="other"), saved_pair[0]["model_context_checkpoint"])


async def pair(db, scope, sources, original, expected):
    factory = sessionmaker(bind=db, autoflush=False, expire_on_commit=False)
    history = RunHistory(scope, HistoryStore(factory))
    config = run_config_with_history(None, history)
    assert config is not None
    data = ModelInputData(deepcopy(original), INSTRUCTIONS)
    call = CallModelData(data, SimpleNamespace(name="profile"), None)
    times, counts, saved = defaultdict(float), Counter(), {}
    samples, saved_pair = [], []
    with pytest.MonkeyPatch.context() as patches, agent_request_scope(
        user_id=scope.owner_id, session_id=scope.session_id, trace_id=scope.run_id,
    ):
        instrument(patches, history, sources, times, counts, saved)
        for phase in ("fresh", "replay"):
            times.clear()
            counts.clear()
            saved.clear()
            with measure_sql(db, times, counts):
                start = perf_counter()
                model_data = await config.call_model_input_filter(call)
                before_call = perf_counter()
                token = await anext(offline_stream(model_data))
                first_token = perf_counter()
            times["pre_call"] = (before_call - start) * 1000
            times["synthetic_token"] = (first_token - start) * 1000
            times["capture"] -= times["model_input_manifest"]
            assert token == "ok" and history.healthy
            assert counts["attempts"] == counts["commits"]
            assert data.input == original
            assert model_data.input == expected and model_data.instructions == INSTRUCTIONS
            samples.append((phase, counts.copy(), times.copy()))
            saved_pair.append(saved.copy())
    verify_recovery(history, saved_pair, original, expected)
    return samples


def report(label, samples):
    print(f"\n{label} (n={REPEATS}, median/p95 ms)")
    for (mode, phase), rows in samples.items():
        counts = rows[0][0]
        assert all(row_counts == counts for row_counts, _ in rows)
        parts = [f"{key}={counts[key]}" for key in ("attempts", "commits", "chunks", "files", "statements")]
        for key in ("capture", "model_input_manifest", "projection", "context_view", "checkpoint",
                    "store", "chunk", "files", "sql", "pre_call", "synthetic_token"):
            values = sorted(times[key] for _, times in rows)
            parts.append(f"{key}={median(values):.4f}/{values[ceil(.95 * len(values)) - 1]:.4f}")
        print(mode, phase, *parts)


async def profile(db, scope, document_id, file):
    samples = defaultdict(list)
    # Interleave cases so drift in host load does not fall on one workload.
    for repeat in range(REPEATS + 1):
        for mode in ("identical", "shared", "distinct"):
            sources, items, expected = workload(mode, repeat, document_id, file)
            invocation = uuid4().hex
            fresh = replace(scope, invocation_id=invocation, lineage=invocation + "/")
            if repeat == 0:
                # Excluded warm-up also checks two byte-identical occurrences and their replay.
                duplicate = {"role": "user", "content": "Repeated message."}
                await pair(db, fresh, sources, [duplicate, duplicate] + items, [duplicate, duplicate] + expected)
                continue
            for phase, counts, times in await pair(db, fresh, sources, items, expected):
                samples[mode, phase].append((counts, times))
    report(db.dialect.name, samples)


async def test_profile_offline(monkeypatch):
    db = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    try:
        AgentHistoryPayload.__table__.create(db)
        AgentHistoryEvent.__table__.create(db)
        scope = HistoryScope("owner", "run", "inv", "profile", "inv/", "session")
        readable = single_file(str(UUID(int=100)), CALLS)

        def resolve(document_id, user_id):
            assert (document_id, user_id) == (readable.document_id, scope.owner_id)
            return readable

        monkeypatch.setattr(refs, "resolve_readable_files", resolve)
        await profile(db, scope, readable.document_id, readable.files[0])
    finally:
        db.dispose()


async def test_profile_postgres(request):
    # Guard before requesting the fixture, which migrates and seeds its database.
    if engine.url.host != "postgres-test" or engine.dialect.name != "postgresql":
        pytest.fail("Use the disposable backend-persistence-tests service")
    document_id, owner, scope = request.getfixturevalue("source_record")
    binding = refs._load_source_binding(document_id, owner, scope, HistoryStore())
    await profile(engine, scope, document_id, binding.readable.files[0])
    refs._verify_source_generation(binding)
