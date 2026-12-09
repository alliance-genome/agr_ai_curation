"""Unit coverage for durable benchmark worker dispatch controls."""

import asyncio
import logging
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.benchmarks.persistence import BenchmarkLeaseLostError
from src.lib.benchmarks.worker import BenchmarkWorker, _report_failure


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["start_pipeline", "finish_pipeline"])
async def test_blocked_pipeline_checkpoint_allows_heartbeat_and_timeout(monkeypatch, checkpoint):
    import threading
    from src.lib.benchmarks import worker

    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    session_threads = []

    def session_factory():
        session_threads.append(threading.get_ident())
        session = MagicMock()
        session.__enter__.return_value = session
        return session

    def blocked(**kwargs):
        entered.set()
        try:
            assert release.wait(5)
        finally:
            finished.set()

    repository = MagicMock()
    getattr(repository, checkpoint).side_effect = blocked
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    instance = BenchmarkWorker(session_factory=session_factory)
    monkeypatch.setattr(instance, "heartbeat_seconds", 0.01)
    instance.cell_timeout_seconds = 0.2
    instance._execute_authorized_target = AsyncMock(return_value="result")
    heartbeats = []
    monkeypatch.setattr(instance, "_renew_leases", lambda *args: heartbeats.append(entered.is_set() and not release.is_set()))
    cell = MagicMock(id=uuid4(), job_id=uuid4(), attempt_count=2)
    watchdog = threading.Timer(2, release.set)
    watchdog.start()
    try:
        with pytest.raises(TimeoutError):
            await instance._run_with_heartbeat(AsyncMock(), MagicMock(), cell)
        assert entered.is_set() and not release.is_set()
        assert any(heartbeats)
        assert all(thread != loop_thread for thread in session_threads)
        if checkpoint == "start_pipeline":
            instance._execute_authorized_target.assert_not_awaited()
            repository.finish_pipeline.assert_not_called()
    finally:
        release.set()
        watchdog.cancel()
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 5)


@pytest.mark.parametrize("measured", [False, True])
def test_invocation_observer_persists_measured_identity_before_dispatch(monkeypatch, measured):
    from src.lib.benchmarks import worker
    from src.lib.openai_agents.provider_usage import PendingProviderInvocation

    session = MagicMock()
    session.__enter__.return_value = session
    repository = MagicMock()
    repository.cancellation_requested.return_value = False
    row_id, request_id = uuid4(), uuid4()
    repository.append_invocation.return_value.id = row_id
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    observer = worker._DurableInvocationObserver(
        cell=SimpleNamespace(id=uuid4(), job_id=uuid4(), attempt_count=1, input_digest="fixture"),
        lease_owner=uuid4(), session_factory=lambda: session,
    )
    pending = PendingProviderInvocation(
        route_slot="supervisor", requested_provider="openai", requested_model="fixture",
        reasoning_effort=None, sequence=1, started_at=1.0,
        model_request_id=request_id.hex if measured else None,
    )
    observer.started(pending)
    assert repository.append_invocation.call_args.kwargs["model_request_id"] == (
        request_id if measured else None
    )
    session.commit.assert_called_once()
    assert observer.invocation_ids == {1: row_id}


@pytest.mark.parametrize("failed", [False, True])
def test_invocation_observer_passes_canonical_facts_not_display_defaults(monkeypatch, failed):
    from decimal import Decimal
    from src.lib.benchmarks import worker
    from src.lib.cost_ledger.facts import RecordedCharge, TokenUsage
    from src.lib.openai_agents.provider_usage import BilledCost, PendingProviderInvocation, ProviderUsageRecord

    session, repository = MagicMock(), MagicMock()
    session.__enter__.return_value = session
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    observer = worker._DurableInvocationObserver(
        cell=SimpleNamespace(id=uuid4(), job_id=uuid4(), attempt_count=1, input_digest="fixture"),
        lease_owner=uuid4(), session_factory=lambda: session,
    )
    invocation_id = uuid4()
    observer.invocation_ids[1] = invocation_id
    pending = PendingProviderInvocation("supervisor", "fixture", "fixture", None, 1, 1.0)
    usage = TokenUsage(input_tokens=10, output_tokens=2, cache_read_tokens=3)
    record = ProviderUsageRecord(
        requested_provider="fixture", requested_model="fixture", actual_provider="fixture",
        actual_model="fixture", routing_attempt=0, latency_ms=1, input_tokens=10,
        output_tokens=2, total_tokens=12, billed_cost=BilledCost(Decimal("0.000123"), "credits", "fixture"),
        accounting_usage=usage, status="failed" if failed else "completed",
    )
    observer.completed(pending, record)
    kwargs = repository.finish_invocation.call_args.kwargs
    assert kwargs["usage"] is usage and kwargs["usage"].total_tokens is None
    assert kwargs["charge"] == RecordedCharge(Decimal("0.000123"), "credits", "fixture")
    assert "total_tokens" not in kwargs and "billed_amount" not in kwargs
    assert kwargs["invocation_id"] == invocation_id
    session.commit.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("async_mode", [False, True])
@pytest.mark.parametrize("failure_at", [None, "start", "finish", "commit"])
async def test_stage_observer_commits_boundaries_and_retains_swallowed_failure(monkeypatch, failure_at, async_mode):
    from src.lib.benchmarks import worker
    from src.lib.benchmarks.stage_measurements import StageIdentity, measure_stage, observe_stages

    session = MagicMock()
    session.__enter__.return_value = session
    repository = MagicMock()
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    error = BenchmarkLeaseLostError("lease lost")
    if failure_at == "start":
        repository.append_stage.side_effect = error
    elif failure_at == "finish":
        repository.finish_stage.side_effect = error
    elif failure_at == "commit":
        session.commit.side_effect = error
    observer = worker._DurableStageObserver(
        cell=MagicMock(id=uuid4(), attempt_count=2), lease_owner=uuid4(),
        session_factory=lambda: session,
    )
    executed = []
    with observe_stages(observer):
        try:
            if async_mode:
                async with measure_stage(StageIdentity("extractor", "extraction")):
                    executed.append(True)
            else:
                with measure_stage(StageIdentity("extractor", "extraction")):
                    executed.append(True)
        except BenchmarkLeaseLostError:
            pass  # Simulate a normal validator converting an error to output.
    if failure_at:
        with pytest.raises(BenchmarkLeaseLostError) as captured:
            observer.raise_if_failed()
        assert captured.value is error
        assert bool(executed) == (failure_at == "finish")
    else:
        observer.raise_if_failed()
        assert session.commit.call_count == 2
        start = repository.append_stage.call_args.kwargs
        finish = repository.finish_stage.call_args.kwargs
        assert start["cell_id"] == finish["cell_id"] == observer.cell_id
        assert start["attempt"] == finish["attempt"] == 2
        assert start["stage"].execution_id == finish["stage"].start.execution_id


@pytest.fixture
def startup_runtime(monkeypatch):
    """Replace only startup I/O; the process entrypoint remains real."""
    from src.lib.benchmarks import worker
    from src.lib.observability import sentry
    from src.lib.config import groups_loader
    from src.lib.openai_agents import langfuse_client
    from src.lib.prompts import cache

    calls = []
    sentry_init = MagicMock(side_effect=lambda: calls.append("sentry"))
    monkeypatch.setattr(sentry, "initialize_sentry_if_configured", sentry_init)
    session = MagicMock()
    factory = MagicMock(return_value=session)
    session.__enter__.side_effect = lambda: calls.append("open") or session
    session.__exit__.side_effect = lambda *args: calls.append("close")
    prompts = MagicMock(side_effect=lambda db: calls.append("prompts"))
    groups = MagicMock(side_effect=lambda: calls.append("groups"))
    real_initialize = langfuse_client.initialize_langfuse
    tracing = MagicMock(side_effect=lambda: calls.append("tracing") or object())
    flush = MagicMock(side_effect=lambda: calls.append("flush"))
    monkeypatch.setattr(worker, "SessionLocal", factory)
    monkeypatch.setattr(cache, "initialize", prompts)
    monkeypatch.setattr(groups_loader, "load_groups", groups)
    monkeypatch.setattr(langfuse_client, "is_langfuse_configured", lambda: True)
    monkeypatch.setattr(langfuse_client, "initialize_langfuse", tracing)
    monkeypatch.setattr(langfuse_client, "flush_langfuse", flush)
    monkeypatch.setattr(worker, "get_benchmark_worker_enabled", lambda: True)
    monkeypatch.setattr(worker, "get_benchmark_execution_enabled", lambda: True)
    monkeypatch.setattr(worker, "get_benchmark_worker_concurrency", lambda: 2)
    from src.lib.weaviate_client import connection as weaviate_connection

    monkeypatch.setenv("WEAVIATE_EXPECTED_VERSION", "1.31.18")
    monkeypatch.delenv("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", raising=False)
    monkeypatch.delenv("AGR_BOOTSTRAP_PACKAGE_ENVS_ON_START", raising=False)
    monkeypatch.delenv("AGR_PACKAGE_ENVS_PREPARED", raising=False)
    real_get_connection = weaviate_connection.get_connection
    search_index = MagicMock(side_effect=lambda: calls.append("search_index"))
    monkeypatch.setattr(weaviate_connection, "get_connection", search_index)
    return SimpleNamespace(
        worker=worker, calls=calls, factory=factory, session=session, sentry_init=sentry_init,
        prompts=prompts, groups=groups, tracing=tracing, flush=flush, real_initialize=real_initialize,
        search_index=search_index, real_get_connection=real_get_connection,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled,execution", [(False, False), (False, True), (True, False)])
async def test_main_disabled_gates_skip_all_startup_and_worker_construction(
    monkeypatch, startup_runtime, enabled, execution,
):
    state = startup_runtime
    monkeypatch.setattr(state.worker, "get_benchmark_worker_enabled", lambda: enabled)
    monkeypatch.setattr(state.worker, "get_benchmark_execution_enabled", lambda: execution)
    constructor = MagicMock(side_effect=AssertionError("must not construct worker"))
    monkeypatch.setattr(state.worker, "BenchmarkWorker", constructor)
    await state.worker._main()
    assert state.calls == []
    state.factory.assert_not_called()
    constructor.assert_not_called()


@pytest.mark.asyncio
async def test_worker_refuses_invalid_retry_backoff_before_claiming(monkeypatch, startup_runtime):
    monkeypatch.setenv("OPENAI_MODEL_RETRY_MAX_DELAY", "inf")
    with pytest.raises(RuntimeError, match="OPENAI_MODEL_RETRY_MAX_DELAY"):
        await startup_runtime.worker._main()
    startup_runtime.factory.assert_not_called()


@pytest.mark.asyncio
async def test_main_initializes_once_before_all_claim_loops(monkeypatch, startup_runtime):
    from src.lib.pipeline import text_cleanup

    cleanup_threads = []
    state = startup_runtime

    async def run(_self):
        assert state.calls[:7] == ["sentry", "open", "prompts", "close", "groups", "search_index", "tracing"]
        assert text_cleanup._pool is not None
        cleanup_threads.append(await text_cleanup.run_text_cleanup(threading.current_thread, log_id="test-worker"))
        state.calls.append("claim")

    monkeypatch.setattr(BenchmarkWorker, "run_forever", run)
    await state.worker._main()
    assert state.calls == ["sentry", "open", "prompts", "close", "groups", "search_index", "tracing", "claim", "claim", "flush"]
    assert cleanup_threads[0] is cleanup_threads[1]
    assert not cleanup_threads[0].is_alive()
    assert text_cleanup._pool is None
    state.prompts.assert_called_once_with(state.session)
    state.session.commit.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_stage", ["prompts", "groups"])
async def test_required_startup_failure_closes_session_and_claims_nothing(
    monkeypatch, startup_runtime, failure_stage,
):
    state = startup_runtime
    getattr(state, failure_stage).side_effect = ValueError("private SQL or credential")
    constructor = MagicMock()
    monkeypatch.setattr(state.worker, "BenchmarkWorker", constructor)
    with pytest.raises(RuntimeError, match="Benchmark worker startup failed") as caught:
        await state.worker._main()
    assert "private" not in str(caught.value)
    assert caught.value.__context__ is None
    assert caught.value.__cause__ is None
    state.session.__exit__.assert_called_once()
    state.tracing.assert_not_called()
    state.flush.assert_not_called()
    constructor.assert_not_called()


@pytest.mark.asyncio
async def test_worker_refuses_a_different_search_index_engine_at_start(monkeypatch, startup_runtime):
    from src.lib.weaviate_client import connection as weaviate_connection
    from src.lib.weaviate_client.engine_version import WeaviateEngineVersionMismatch

    state = startup_runtime
    client = MagicMock()
    client.get_meta.return_value = {"version": "1.40.7"}
    fake = MagicMock()
    fake.connect.return_value = client
    monkeypatch.setattr(weaviate_connection, "get_connection", state.real_get_connection)
    monkeypatch.setattr(weaviate_connection, "_connection", None)
    monkeypatch.setattr(weaviate_connection, "WeaviateConnection", lambda **_kwargs: fake)
    constructor = MagicMock()
    monkeypatch.setattr(state.worker, "BenchmarkWorker", constructor)

    with pytest.raises(WeaviateEngineVersionMismatch, match="the server reports 1.40.7"):
        await state.worker._main()
    constructor.assert_not_called()
    state.tracing.assert_not_called()


@pytest.mark.asyncio
async def test_worker_without_expected_version_stops_at_start(monkeypatch, startup_runtime):
    state = startup_runtime
    monkeypatch.delenv("WEAVIATE_EXPECTED_VERSION", raising=False)
    constructor = MagicMock()
    monkeypatch.setattr(state.worker, "BenchmarkWorker", constructor)

    with pytest.raises(RuntimeError, match="WEAVIATE_EXPECTED_VERSION is not set"):
        await state.worker._main()
    state.search_index.assert_not_called()
    constructor.assert_not_called()


@pytest.mark.asyncio
async def test_worker_fails_fast_at_start_when_prebuilt_package_env_missing(
    monkeypatch,
    startup_runtime,
    tmp_path: Path,
):
    from src.lib.packages.env_manager import PackageEnvironmentBootstrapError

    state = startup_runtime
    runtime_root = tmp_path / "runtime"
    pkg_dir = runtime_root / "packages" / "demo.tooling"
    (pkg_dir / "requirements").mkdir(parents=True)
    (pkg_dir / "tools").mkdir(parents=True)
    (pkg_dir / "config").mkdir(parents=True)
    (pkg_dir / "package.yaml").write_text(
        """package_id: demo.tooling
display_name: Demo Tooling
version: 1.0.0
package_api_version: 1.0.0
min_runtime_version: 1.0.0
max_runtime_version: 2.0.0
python_package_root: python/src
requirements_file: requirements/runtime.txt
exports:
  - kind: agent_studio_prompt
    name: system
    path: config/agent_studio_system_prompt.md
  - kind: tool_binding
    name: default
    path: tools/bindings.yaml
""",
        encoding="utf-8",
    )
    (pkg_dir / "config" / "agent_studio_system_prompt.md").write_text(
        "Demo prompt.\n",
        encoding="utf-8",
    )
    (pkg_dir / "requirements" / "runtime.txt").write_text("", encoding="utf-8")
    (pkg_dir / "python" / "src" / "demo_tooling").mkdir(parents=True)
    (pkg_dir / "python" / "src" / "demo_tooling" / "tools.py").write_text(
        "def ping() -> str:\n    return 'pong'\n",
        encoding="utf-8",
    )
    (pkg_dir / "tools" / "bindings.yaml").write_text(
        """package_id: demo.tooling
bindings_api_version: 1.0.0
tools:
  - tool_id: demo_ping
    binding_kind: static
    callable: demo_tooling.tools:ping
    required_context: []
    source_file: python/src/demo_tooling/tools.py
""",
        encoding="utf-8",
    )

    monkeypatch.setenv("AGR_RUNTIME_ROOT", str(runtime_root))
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(runtime_root / "packages"))
    monkeypatch.setenv("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "prebuilt")
    monkeypatch.setenv("AGR_PREBUILT_PACKAGE_ENVS_DIR", str(tmp_path / "empty-prebuilt"))

    constructor = MagicMock()
    monkeypatch.setattr(state.worker, "BenchmarkWorker", constructor)

    with pytest.raises(PackageEnvironmentBootstrapError, match="Prebuilt package environment"):
        await state.worker._main()
    constructor.assert_not_called()
    state.tracing.assert_not_called()

    # When runtime_entrypoint already prepared environments, worker skips duplicate verification.
    monkeypatch.setenv("AGR_PACKAGE_ENVS_PREPARED", "1")
    run = AsyncMock()
    monkeypatch.setattr(BenchmarkWorker, "run_forever", run)
    monkeypatch.setattr(state.worker, "BenchmarkWorker", BenchmarkWorker)
    await state.worker._main()
    assert run.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("tracing_outcome", ["unconfigured", "unavailable", "failed", "none"])
async def test_optional_tracing_never_blocks_claim_loops(
    monkeypatch, startup_runtime, tracing_outcome, caplog,
):
    from src.lib.openai_agents import langfuse_client

    state = startup_runtime
    report = MagicMock()
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    if tracing_outcome == "unconfigured":
        monkeypatch.setattr(langfuse_client, "is_langfuse_configured", lambda: False)
    elif tracing_outcome == "unavailable":
        state.tracing.side_effect = ImportError("private connection")
    elif tracing_outcome == "failed":
        state.tracing.side_effect = RuntimeError("private connection")
    else:
        # Exercise the real configured None path across both reporting boundaries.
        monkeypatch.setattr(langfuse_client, "initialize_langfuse", state.real_initialize)
        monkeypatch.setitem(sys.modules, "langfuse", SimpleNamespace(Langfuse=MagicMock(return_value=None)))
        monkeypatch.setattr(langfuse_client, "_langfuse_client", None)
    run = AsyncMock()
    monkeypatch.setattr(BenchmarkWorker, "run_forever", run)
    with patch.dict("os.environ"):
        await state.worker._main()
    assert run.await_count == 2
    assert "private connection" not in caplog.text
    state.flush.assert_called_once()
    if tracing_outcome == "unconfigured":
        state.tracing.assert_not_called()
        report.assert_not_called()
    else:
        report.assert_called_once()
        assert report.call_args.kwargs["operation"] == "initialization_failed"
        assert "private connection" not in repr(report.call_args)
        assert report.call_args.args[0].__context__ is None
        assert all(record.sentry_skip_event for record in caplog.records if record.levelno >= logging.WARNING)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["failure", "cancel", "sigterm"])
async def test_main_stops_siblings_before_best_effort_flush(
    monkeypatch, startup_runtime, stop, caplog,
):
    state = startup_runtime
    started = asyncio.Event()
    waiting = asyncio.Event()
    calls = 0

    async def run(_self):
        nonlocal calls
        calls += 1
        if calls == 1:
            await started.wait()
            if stop == "failure":
                raise ValueError("loop failure")
            await waiting.wait()
        else:
            started.set()
            try:
                await waiting.wait()
            finally:
                state.calls.append("stopped")

    def failing_flush():
        assert state.calls[-1] == "stopped"
        state.calls.append("flush")
        raise RuntimeError("private tracing connection")

    report = MagicMock(side_effect=RuntimeError("synthetic-private reporter error"))
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    state.flush.side_effect = failing_flush
    monkeypatch.setattr(BenchmarkWorker, "run_forever", run)
    loop = asyncio.get_running_loop()
    register = MagicMock()
    remove = MagicMock()
    if stop == "sigterm":
        monkeypatch.setattr(loop, "add_signal_handler", register)
        monkeypatch.setattr(loop, "remove_signal_handler", remove)
        task = asyncio.create_task(state.worker._run_until_terminated())
        await started.wait()
        assert register.call_args is not None
        sig, terminate = register.call_args.args
        assert sig == signal.SIGTERM
        terminate()
        terminate()
        await task
        remove.assert_called_once_with(signal.SIGTERM)
    else:
        task = asyncio.create_task(state.worker._main())
        if stop == "cancel":
            await started.wait()
            task.cancel()
        with pytest.raises(ValueError if stop == "failure" else asyncio.CancelledError):
            await task
    assert state.calls[-2:] == ["stopped", "flush"]
    assert "private tracing connection" not in caplog.text
    assert "synthetic-private" not in caplog.text
    report.assert_called_once()
    assert report.call_args.kwargs["operation"] == "flush_failed"
    assert report.call_args.args[0].__context__ is None
    assert "private tracing connection" not in repr(report.call_args)


@pytest.mark.asyncio
async def test_worker_uses_prepared_identity_and_explicit_query_then_rechecks_authorization(monkeypatch):
    context = BenchmarkCuratorContext(
        subject="verified-curator", auth_provider="oidc", db_user_id=42,
        active_groups=("group-alpha",),
    )
    check = AsyncMock(return_value=context)
    monkeypatch.setattr("src.lib.benchmarks.worker.authorize_benchmark_curator", check)
    prepared = SimpleNamespace(document_id=uuid4())
    prepare = AsyncMock(return_value=(prepared, context))
    monkeypatch.setattr("src.lib.benchmarks.worker.prepare_job_document", prepare)
    executor = AsyncMock(return_value="synthetic-result")
    repository = MagicMock()
    monkeypatch.setattr("src.lib.benchmarks.worker.BenchmarkRepository", lambda session: repository)
    ticks = iter((10.0, 12.0, 20.0, 23.0))
    monkeypatch.setattr("src.lib.benchmarks.worker.monotonic", lambda: next(ticks))
    worker = BenchmarkWorker(session_factory=MagicMock())
    resolved = MagicMock()
    resolved.user_query = "Extract the requested evidence."
    resolved.reading_scope = "all"
    cell = MagicMock()
    result = await worker._run_authorized_cell(executor, resolved, "run", cell)
    assert result == "synthetic-result"
    assert repository.start_pipeline.call_count == 1
    assert repository.finish_pipeline.call_args.kwargs["elapsed_ms"] == 2000
    check.assert_awaited_once_with(context, session_factory=worker.session_factory)
    assert executor.call_args.args[1] == {
        "user_id": "verified-curator", "db_user_id": 42, "active_groups": ["group-alpha"],
        "document_id": str(prepared.document_id), "document_name": f"benchmark-{prepared.document_id}",
        "user_query": resolved.user_query,
        "messages": [{"role": "user", "content": resolved.user_query}],
    }
    prepare.assert_awaited_once_with(
        job_id=cell.job_id, snapshot_id=cell.input_snapshot_id,
        lease_owner=worker.worker_id, session_factory=worker.session_factory,
    )

    check.side_effect = PermissionError("revoked")
    executor.reset_mock()
    with pytest.raises(PermissionError):
        await worker._run_authorized_cell(executor, resolved, "run", cell)
    executor.assert_not_called()
    assert repository.finish_pipeline.call_args.kwargs["elapsed_ms"] == 3000


@pytest.mark.parametrize(
    ("operation_override", "expected_operation"),
    [
        (None, "cell_execution_failed"),
        ("cell_terminalization_failed", "cell_terminalization_failed"),
    ],
)
def test_worker_failure_reporting_is_single_capture_with_non_promoted_log(
    monkeypatch, caplog, operation_override, expected_operation
):
    captured = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: captured.append((exc, kwargs)),
    )
    caplog.set_level(logging.ERROR, logger="src.lib.benchmarks.worker")

    kwargs = {"operation": operation_override} if operation_override else {}
    _report_failure(
        RuntimeError("token=distinctive-private-value"),
        job_id=uuid4(),
        cell_id=uuid4(),
        **kwargs,
    )

    assert len(captured) == 1
    captured_exception, captured_context = captured[0]
    assert "distinctive-private-value" not in str(captured_exception)
    assert captured_exception.__context__ is None
    assert captured_exception.__cause__ is None
    assert captured_context["component"] == "benchmark_worker"
    assert captured_context["operation"] == expected_operation
    assert "distinctive-private-value" not in caplog.text
    matching_records = [
        record
        for record in caplog.records
        if record.getMessage()
        == (
            "Benchmark worker operation failed: "
            f"operation={expected_operation} error_type=RuntimeError"
        )
    ]
    assert len(matching_records) == 1
    assert matching_records[0].sentry_skip_event is True


@pytest.mark.asyncio
async def test_worker_claims_nothing_unless_both_gates_are_enabled(monkeypatch):
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_worker_enabled", lambda: True
    )
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_execution_enabled", lambda: False
    )
    worker = BenchmarkWorker()
    monkeypatch.setattr(
        worker,
        "recover_expired",
        lambda: pytest.fail("disabled worker must not inspect or claim work"),
    )

    assert await worker.run_once() is False


@pytest.mark.asyncio
async def test_disabled_worker_entrypoint_exits_without_polling(monkeypatch):
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_worker_enabled", lambda: False
    )
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_execution_enabled", lambda: True
    )
    worker = BenchmarkWorker()
    monkeypatch.setattr(
        worker,
        "run_once",
        lambda: pytest.fail("disabled entrypoint must not enter its poll loop"),
    )

    await worker.run_forever()


@pytest.mark.asyncio
async def test_worker_continues_with_independent_sibling_cells(monkeypatch):
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_worker_enabled", lambda: True
    )
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_execution_enabled", lambda: True
    )
    worker = BenchmarkWorker()
    job_id = uuid4()
    cell_ids = [uuid4(), uuid4()]
    processed = []
    finish_checks = iter((False, False, True))

    monkeypatch.setattr(worker, "recover_expired", lambda: ())
    monkeypatch.setattr(worker, "_claim_job", lambda: job_id)
    monkeypatch.setattr(worker, "_finish_or_cancel_job", lambda _job: next(finish_checks))
    monkeypatch.setattr(worker, "_claim_cell", lambda _job: cell_ids.pop(0))

    async def _execute(cell_id):
        processed.append(cell_id)

    monkeypatch.setattr(worker, "_execute_cell", _execute)

    assert await worker.run_once() is True
    assert len(processed) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_loss_source", ["finish", "claim"])
async def test_worker_yields_job_when_lease_is_lost(monkeypatch, lease_loss_source):
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_worker_enabled", lambda: True
    )
    monkeypatch.setattr(
        "src.lib.benchmarks.worker.get_benchmark_execution_enabled", lambda: True
    )
    worker = BenchmarkWorker()
    job_id = uuid4()

    monkeypatch.setattr(worker, "recover_expired", lambda: ())
    monkeypatch.setattr(worker, "_claim_job", lambda: job_id)

    def _lease_lost(_job_id):
        raise BenchmarkLeaseLostError("stale worker")

    if lease_loss_source == "finish":
        monkeypatch.setattr(worker, "_finish_or_cancel_job", _lease_lost)
        monkeypatch.setattr(
            worker,
            "_claim_cell",
            lambda _job_id: pytest.fail("cell claim must not run after lease loss"),
        )
    else:
        monkeypatch.setattr(worker, "_finish_or_cancel_job", lambda _job_id: False)
        monkeypatch.setattr(worker, "_claim_cell", _lease_lost)

    assert await worker.run_once() is False


@pytest.mark.asyncio
async def test_worker_reports_terminalization_failure_without_raising(monkeypatch):
    cell = SimpleNamespace(id=uuid4(), job_id=uuid4())
    reported = []

    class _Session:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def get(self, _model, _identifier):
            return cell

        def expunge(self, _value):
            return None

        def rollback(self):
            return None

    class _Repository:
        def __init__(self, _session):
            pass

        def finish_cell(self, **_kwargs):
            raise ConnectionError("token=distinctive-terminalization-secret")

    def _invalid_cell(_cell_id):
        raise ValueError("invalid frozen input")

    worker = BenchmarkWorker(session_factory=_Session)
    monkeypatch.setattr(worker, "_load_cell", _invalid_cell)
    monkeypatch.setattr("src.lib.benchmarks.worker.BenchmarkRepository", _Repository)
    monkeypatch.setattr(
        "src.lib.benchmarks.worker._report_failure",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    await worker._execute_cell(cell.id)

    assert [item[1].get("operation") for item in reported] == [
        "cell_terminalization_failed",
        None,
    ]
    assert isinstance(reported[0][0], ConnectionError)
    assert isinstance(reported[1][0], ValueError)


@pytest.mark.asyncio
@pytest.mark.parametrize("startup_fails", [False, True])
async def test_sentry_initialization_failure_preserves_worker_outcome(
    monkeypatch, startup_runtime, caplog, startup_fails,
):
    state = startup_runtime
    state.sentry_init.side_effect = RuntimeError("private sentry connection")
    run = AsyncMock()
    monkeypatch.setattr(BenchmarkWorker, "run_forever", run)
    if startup_fails:
        state.prompts.side_effect = ValueError("private SQL")
        with pytest.raises(RuntimeError, match="Benchmark worker startup failed"):
            await state.worker._main()
        run.assert_not_awaited()
    else:
        await state.worker._main()
        assert run.await_count == 2
    state.sentry_init.assert_called_once()
    assert "private sentry connection" not in caplog.text


def test_sentry_capture_failure_does_not_escape_worker_reporter(monkeypatch):
    import sentry_sdk

    capture = MagicMock(side_effect=RuntimeError("synthetic transport failure"))
    monkeypatch.setattr(sentry_sdk, "capture_exception", capture)
    _report_failure(ValueError("original worker failure"), job_id=uuid4(), cell_id=uuid4())
    capture.assert_called_once()


@pytest.mark.parametrize("log_event_level", ["", "WARNING"])
def test_standalone_worker_emits_sanitized_sentry_event_and_flushes_at_exit(log_event_level):
    """Use real worker startup/facade/SDK with only I/O replaced in a fresh process."""
    import base64
    import json
    import os
    import subprocess
    import textwrap

    script = textwrap.dedent('''
        import base64
        import json
        import os
        from unittest.mock import AsyncMock, MagicMock, patch
        from uuid import UUID

        import sentry_sdk
        from requests import Response
        from sentry_sdk.transport import Transport
        from src.lib.benchmarks import worker
        from src.lib.observability import sentry
        from src.lib.openai_agents import langfuse_client

        class MemoryTransport(Transport):
            def __init__(self, options):
                super().__init__(options)
                self.events = []

            def capture_envelope(self, envelope):
                for item in envelope.items:
                    if item.headers.get("type") == "event":
                        self.events.append(item.payload.json)

            def flush(self, timeout, callback=None):
                print("SENTRY_EXIT_FLUSH=" + json.dumps(self.events))

        # Accept the first batch and reject the one flushed on worker shutdown.
        status_codes = iter([200, 400])
        def collector(session, request, **kwargs):
            assert request.url == "http://example.invalid/collector/traces"
            credentials = base64.b64decode(request.headers["Authorization"].split()[1]).decode()
            assert credentials == "synthetic-private-public-key:synthetic-private-secret-key"
            assert request.headers["x-langfuse-public-key"] == os.environ["LANGFUSE_PUBLIC_KEY"]
            assert kwargs["timeout"] == 9
            response = Response()
            response.status_code = next(status_codes)
            response.reason = "synthetic-private-response"
            return response

        sdk_init = sentry_sdk.init
        def initialize(**kwargs):
            return sdk_init(**kwargs, transport=MemoryTransport)

        async def run():
            assert sentry._INITIALIZED
            client = langfuse_client.get_langfuse()
            client.start_observation(as_type="span", name="first-batch").end()
            langfuse_client.flush_langfuse()
            worker._report_failure(
                ValueError("token=synthetic-private-value"),
                job_id=UUID("00000000-0000-0000-0000-000000000001"),
                cell_id=UUID("00000000-0000-0000-0000-000000000002"),
            )
            client.start_observation(as_type="span", name="synthetic-private-trace").end()

        with (
            patch.object(sentry_sdk, "init", side_effect=initialize) as init,
            patch.object(worker, "SessionLocal", MagicMock()),
            patch("src.lib.prompts.cache.initialize"),
            patch("src.lib.config.groups_loader.load_groups"),
            # Search index I/O: the engine-version check at start connects here.
            patch("src.lib.weaviate_client.connection.get_connection"),
            patch("langfuse.api.projects.client.ProjectsClient.get",
                  side_effect=AttributeError("synthetic-private-auth")),
            patch("opentelemetry.exporter.otlp.common.http.time.time", return_value=100),
            patch("requests.Session.send", autospec=True, side_effect=collector) as send,
            patch("src.lib.openai_agents.langfuse_client._instrument_openai_agents_tracing"),
            patch.object(worker.BenchmarkWorker, "run_forever", AsyncMock(side_effect=run)),
        ):
            worker.main()
            init.assert_called_once()
            assert send.call_count == 2
            assert list(status_codes) == []
        # No explicit flush: verify the same SDK atexit convention as the backend.
    ''')
    env = {key: value for key, value in os.environ.items() if not key.startswith("SENTRY_")}
    env.update(
        SENTRY_DSN="https://public@example.invalid/1",
        SENTRY_ENVIRONMENT="worker-test",
        SENTRY_RELEASE="synthetic-worker-release",
        SENTRY_LOG_EVENT_LEVEL=log_event_level,
        LANGFUSE_HOST="http://host-overridden-by-base-url.invalid",
        LANGFUSE_BASE_URL="http://example.invalid",
        LANGFUSE_OTEL_TRACES_EXPORT_PATH="collector/traces",
        LANGFUSE_TIMEOUT="9",
        LANGFUSE_PUBLIC_KEY="synthetic-private-public-key",
        LANGFUSE_SECRET_KEY="synthetic-private-secret-key",
        BENCHMARK_WORKER_ENABLED="true",
        BENCHMARK_EXECUTION_ENABLED="true",
        BENCHMARK_WORKER_CONCURRENCY="1",
        WEAVIATE_EXPECTED_VERSION="1.31.18",
    )
    completed = subprocess.run(
        [sys.executable, "-c", script], env=env, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
    flushes = [
        json.loads(line.removeprefix("SENTRY_EXIT_FLUSH="))
        for line in completed.stdout.splitlines() if line.startswith("SENTRY_EXIT_FLUSH=")
    ]
    assert len(flushes) == 1
    auth, event, export = flushes[0]
    for tracing_event, operation in ((auth, "authentication_failed"), (export, "export_failed")):
        assert tracing_event["tags"]["runtime_component"] == "langfuse"
        assert tracing_event["tags"]["operation"] == operation
        assert tracing_event["fingerprint"] == ["langfuse", operation]
        assert [value["type"] for value in tracing_event["exception"]["values"]] == ["RuntimeError"]
    assert event["event_id"]
    assert event["release"] == "synthetic-worker-release"
    assert event["environment"] == "worker-test"
    assert event["tags"]["runtime_component"] == "benchmark_worker"
    assert event["tags"]["operation"] == "cell_execution_failed"
    serialized = json.dumps(flushes[0])
    assert "synthetic-private" not in serialized
    encoded_credentials = base64.b64encode(b"synthetic-private-public-key:synthetic-private-secret-key")
    assert encoded_credentials.decode("ascii") not in serialized
    assert "00000000-0000-0000-0000-000000000001" not in serialized
    assert [value["type"] for value in event["exception"]["values"]] == ["_BenchmarkWorkerError"]


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["append_stage", "finish_stage"])
@pytest.mark.parametrize("cancel", [False, True])
async def test_async_stage_checkpoint_acknowledgement_and_cancellation(monkeypatch, checkpoint, cancel):
    import threading
    from contextlib import contextmanager
    from src.lib.benchmarks import worker
    from src.lib.benchmarks.stage_measurements import StageIdentity, current_stage, measure_stage, observe_stages

    entered, release, closed = threading.Event(), threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    operations = []

    @contextmanager
    def session_factory():
        owner = threading.get_ident()
        assert owner != loop_thread
        session = MagicMock()
        session.commit.side_effect = lambda: operations.append("commit")
        try:
            yield session
        finally:
            assert threading.get_ident() == owner
            if entered.is_set():
                closed.set()

    def blocked(**kwargs):
        entered.set()
        assert release.wait(5)

    repository = MagicMock()
    getattr(repository, checkpoint).side_effect = blocked
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    observer = worker._DurableStageObserver(
        cell=MagicMock(id=uuid4(), attempt_count=2), lease_owner=uuid4(),
        session_factory=session_factory,
    )

    async def run():
        with observe_stages(observer):
            async with measure_stage(StageIdentity("extractor", "extraction")) as stage:
                assert current_stage() is stage
                assert operations == ["commit"]
                operations.append("body")
            assert current_stage() is None
            operations.append("returned")

    watchdog = threading.Timer(2, release.set)
    watchdog.start()
    task = asyncio.create_task(run())
    try:
        assert await asyncio.to_thread(entered.wait, 1)
        assert not release.is_set() and not task.done()
        if checkpoint == "append_stage":
            assert operations == []
        else:
            assert operations == ["commit", "body"]
        if cancel:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 0.2)
            assert not release.is_set()
            assert "returned" not in operations
        release.set()
        assert await asyncio.to_thread(closed.wait, 1)
        if not cancel:
            await task
            assert operations == ["commit", "body", "commit", "returned"]
            start = repository.append_stage.call_args.kwargs
            finish = repository.finish_stage.call_args.kwargs
            assert start["attempt"] == finish["attempt"] == 2
            assert start["lease_owner"] == finish["lease_owner"] == observer.lease_owner
            assert finish["stage"].start is start["stage"]
    finally:
        release.set()
        watchdog.cancel()
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert await asyncio.to_thread(closed.wait, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["start_pipeline", "finish_pipeline"])
@pytest.mark.parametrize("error_type", [RuntimeError, BenchmarkLeaseLostError])
async def test_pipeline_checkpoint_failure_prevents_success(monkeypatch, checkpoint, error_type):
    from src.lib.benchmarks import worker

    repository = MagicMock()
    error = error_type("checkpoint failed")
    getattr(repository, checkpoint).side_effect = error
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    instance = BenchmarkWorker(session_factory=MagicMock())
    cell = SimpleNamespace(id=uuid4(), job_id=uuid4(), target_kind="agent", attempt_count=2)
    instance._load_cell = MagicMock(return_value=(cell, object()))
    instance._execute_authorized_target = AsyncMock(return_value=SimpleNamespace(invocations=(), output={}))
    instance._finish_successful_cell = MagicMock()
    instance._finish_failed_cell = MagicMock()
    if error_type is BenchmarkLeaseLostError:
        with pytest.raises(BenchmarkLeaseLostError):
            await instance._execute_cell(cell.id)
        instance._finish_failed_cell.assert_not_called()
    else:
        await instance._execute_cell(cell.id)
        assert instance._finish_failed_cell.call_args.args[-1] is error
    instance._finish_successful_cell.assert_not_called()
    if checkpoint == "start_pipeline":
        instance._execute_authorized_target.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("checkpoint", ["finish_pipeline", "finish_stage"])
@pytest.mark.parametrize("stop", ["timeout", "cancel"])
async def test_body_cancellation_does_not_wait_for_completion_sql(monkeypatch, checkpoint, stop):
    import threading
    from src.lib.benchmarks.stage_measurements import (
        StageIdentity, current_stage, measure_stage, observe_stages,
    )
    from src.lib.benchmarks.worker import _DurableStageObserver

    loop = asyncio.get_running_loop()
    checkpoint_entered = loop.create_future()
    release = threading.Event()
    body_started = asyncio.Event()
    lease_renewed = asyncio.Event()

    def block_completion(**kwargs):
        loop.call_soon_threadsafe(checkpoint_entered.set_result, None)
        release.wait()

    repository = MagicMock()
    getattr(repository, checkpoint).side_effect = block_completion
    monkeypatch.setattr("src.lib.benchmarks.worker.BenchmarkRepository", lambda session: repository)
    instance = BenchmarkWorker(session_factory=MagicMock())
    instance.cell_timeout_seconds = 60
    monkeypatch.setattr(instance, "heartbeat_seconds", 0.01)
    monkeypatch.setattr(instance, "_renew_leases", lambda *args: loop.call_soon_threadsafe(lease_renewed.set))
    cell = MagicMock(id=uuid4(), job_id=uuid4(), attempt_count=1)
    observer = _DurableStageObserver(
        cell=cell, lease_owner=instance.worker_id, session_factory=instance.session_factory,
    )
    contexts_after_cancel = []

    async def execute(*args):
        with observe_stages(observer):
            try:
                async with measure_stage(StageIdentity("extractor", "extraction")):
                    body_started.set()
                    await asyncio.Event().wait()
            finally:
                contexts_after_cancel.append(current_stage())

    monkeypatch.setattr(instance, "_execute_authorized_target", execute)
    task = asyncio.create_task(instance._run_with_heartbeat(AsyncMock(), MagicMock(), cell))
    try:
        await asyncio.wait_for(body_started.wait(), timeout=10)
        if stop == "cancel":
            task.cancel()
        else:
            await asyncio.wait_for(lease_renewed.wait(), timeout=10)
            # Expire the real cell deadline only after the body and heartbeat ran.
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + instance.cell_timeout_seconds)

        done, _ = await asyncio.wait_for(
            asyncio.wait({task, checkpoint_entered}, return_when=asyncio.FIRST_COMPLETED),
            timeout=10,
        )
        assert task in done, "cancellation unwind waited for a fresh completion checkpoint"
        with pytest.raises(TimeoutError if stop == "timeout" else asyncio.CancelledError):
            task.result()
        repository.finish_pipeline.assert_not_called()
        repository.finish_stage.assert_not_called()
        assert contexts_after_cancel == [None]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


def test_budget_failure_has_actionable_content_free_detail():
    from src.lib.benchmarks.worker import _bounded_failure
    from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded
    result = _bounded_failure('runtime_error', BenchmarkInvocationBudgetExceeded(4, 4))
    assert result['category'] == 'invocation_budget_exhausted'
    assert result['limit'] == result['admitted'] == 4
    assert result['retryable'] is False
    assert 'limit of 4 model calls' in result['detail']


@pytest.mark.asyncio
async def test_budget_exhaustion_terminalizes_cell_and_reports_once(monkeypatch):
    from src.lib.benchmarks import worker
    from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded
    repository = MagicMock()
    monkeypatch.setattr(worker, 'BenchmarkRepository', lambda db: repository)
    reports = []
    monkeypatch.setattr('src.lib.observability.runtime.report_runtime_exception', lambda exc, **kwargs: reports.append((exc, kwargs)))
    instance = BenchmarkWorker(session_factory=MagicMock())
    cell = SimpleNamespace(id=uuid4(), job_id=uuid4(), target_kind='agent', attempt_count=1)
    instance._load_cell = MagicMock(return_value=(cell, object()))
    instance._execute_authorized_target = AsyncMock(side_effect=BenchmarkInvocationBudgetExceeded(2, 2))
    instance._finish_successful_cell = MagicMock()
    await instance._execute_cell(cell.id)
    instance._finish_successful_cell.assert_not_called()
    repository.finish_cell.assert_called_once()
    assert repository.finish_cell.call_args.kwargs['status'].value == 'failed'
    assert repository.finish_cell.call_args.kwargs['failure']['category'] == 'invocation_budget_exhausted'
    assert len(reports) == 1
    assert reports[0][1]['component'] == 'benchmark_worker'


def test_stale_route_failure_has_actionable_content_free_detail():
    from src.lib.benchmarks.errors import StaleBenchmarkRouteError
    from src.lib.benchmarks.worker import _bounded_failure

    replaced = _bounded_failure(
        "configuration_error",
        StaleBenchmarkRouteError(
            "raw detail",
            slot="agent:extractor",
            provider="provider-a",
            model="model-a",
            replacement_model="model-a-v2",
        ),
    )
    assert replaced == {
        "category": "configuration_error",
        "retryable": False,
        "requires_fresh_plan": True,
        "detail": (
            "Frozen route slot 'agent:extractor' asks for model 'model-a', "
            "which the model catalog replaced with 'model-a-v2'; "
            "prepare a new benchmark plan."
        ),
        "slot": "agent:extractor",
        "provider": "provider-a",
        "model": "model-a",
        "replacement_model": "model-a-v2",
    }

    remapped = _bounded_failure(
        "configuration_error",
        StaleBenchmarkRouteError(
            "raw detail",
            slot="supervisor",
            provider="provider-a",
            model="model-a",
            reasoning_effort="low",
        ),
    )
    assert remapped["category"] == "configuration_error"
    assert remapped["reasoning_effort"] == "low"
    assert "reasoning effort 'low'" in remapped["detail"]
    assert "prepare a new benchmark plan." in remapped["detail"]

    removed = _bounded_failure(
        "configuration_error",
        StaleBenchmarkRouteError(
            "raw detail",
            slot="supervisor",
            provider="provider-a",
            model="model-gone",
        ),
    )
    assert removed["category"] == "configuration_error"
    assert "provider-a/model-gone" in removed["detail"]
    assert "prepare a new benchmark plan." in removed["detail"]


def test_stale_route_failure_bounds_long_slot_while_preserving_models_and_advice(monkeypatch):
    from src.lib.benchmarks.errors import StaleBenchmarkRouteError
    from src.lib.benchmarks.worker import _bounded_failure

    monkeypatch.setenv("BENCHMARK_MAX_FAILURE_DETAIL_CHARS", "240")
    long_slot = "validator:" + "b" * 10_000
    receipt = _bounded_failure(
        "configuration_error",
        StaleBenchmarkRouteError(
            "ignored",
            slot=long_slot,
            provider="provider-a",
            model="model-a",
            replacement_model="model-a-v2",
        ),
    )
    assert len(receipt["detail"]) <= 240
    assert len(receipt["slot"]) <= 240
    assert receipt["slot"].startswith("validator:bbb")
    assert receipt["slot"].endswith("...")
    assert "'model-a'" in receipt["detail"]
    assert "'model-a-v2'" in receipt["detail"]
    assert "prepare a new benchmark plan." in receipt["detail"]
    assert receipt["model"] == "model-a"
    assert receipt["replacement_model"] == "model-a-v2"
    assert receipt["requires_fresh_plan"] is True

    monkeypatch.setenv("BENCHMARK_MAX_FAILURE_DETAIL_CHARS", "64")
    small = _bounded_failure(
        "configuration_error",
        StaleBenchmarkRouteError(
            "ignored",
            slot=long_slot,
            provider="provider-a",
            model="model-a",
            replacement_model="model-a-v2",
        ),
    )
    assert len(small["detail"]) <= 64
    assert len(small["slot"]) == 64
    assert small["slot"].startswith("validator:bbb")
    assert small["slot"].endswith("...")
    assert small["model"] == "model-a"
    assert small["replacement_model"] == "model-a-v2"
    assert small["requires_fresh_plan"] is True


@pytest.mark.asyncio
async def test_stale_route_terminalizes_cell_with_replacement_detail_and_zero_dispatches(
    monkeypatch, tmp_path, request,
):
    from src.lib.benchmarks import runtime, worker
    from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
    from src.lib.benchmarks.models import BenchmarkSuiteRoute
    from src.lib.config import models_loader
    from tests.unit.lib.benchmarks.test_runtime import _resolved_cell

    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n"
        "  - model_id: model-a-v2\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "    replaces: [model-a]\n",
        encoding="utf-8",
    )
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(path, packages_dir=tmp_path / "no-packages", force_reload=True)

    curator = BenchmarkCuratorContext(
        subject="curator-1", auth_provider="oidc", db_user_id=7, active_groups=(),
    )
    monkeypatch.setattr(
        worker, "prepare_job_document",
        AsyncMock(return_value=(SimpleNamespace(document_id=uuid4()), curator)),
    )
    monkeypatch.setattr(worker, "authorize_benchmark_curator", AsyncMock(return_value=curator))
    dispatch_agent = MagicMock(side_effect=AssertionError("No agent construction for replaced model"))
    dispatch_stream = MagicMock(side_effect=AssertionError("No agent dispatch for replaced model"))
    monkeypatch.setattr(runtime, "get_agent_by_id", dispatch_agent)
    monkeypatch.setattr(runtime, "run_agent_streamed", dispatch_stream)

    repository = MagicMock()
    monkeypatch.setattr(worker, "BenchmarkRepository", lambda db: repository)
    reports = []
    monkeypatch.setattr(
        "src.lib.observability.runtime.report_runtime_exception",
        lambda exc, **kwargs: reports.append((exc, kwargs)),
    )

    resolved = _resolved_cell(
        "agent",
        "extractor",
        {"agent:extractor": BenchmarkSuiteRoute(provider="provider-a", model="model-a", reasoning_effort="high")},
    ).model_copy(update={"user_query": "Extract records."})
    cell = SimpleNamespace(
        id=uuid4(),
        job_id=uuid4(),
        target_kind="agent",
        attempt_count=1,
        input_snapshot_id=uuid4(),
        input_digest=resolved.input.digest,
    )
    instance = BenchmarkWorker(session_factory=MagicMock())
    instance._load_cell = MagicMock(return_value=(cell, resolved))
    instance._finish_successful_cell = MagicMock()

    await instance._execute_cell(cell.id)

    instance._finish_successful_cell.assert_not_called()
    dispatch_agent.assert_not_called()
    dispatch_stream.assert_not_called()
    repository.finish_cell.assert_called_once()
    kwargs = repository.finish_cell.call_args.kwargs
    assert kwargs["status"].value == "failed"
    assert kwargs["failure"]["category"] == "configuration_error"
    assert kwargs["failure"]["retryable"] is False
    assert kwargs["failure"]["slot"] == "agent:extractor"
    assert kwargs["failure"]["model"] == "model-a"
    assert kwargs["failure"]["replacement_model"] == "model-a-v2"
    assert "model-a-v2" in kwargs["failure"]["detail"]
    assert "prepare a new benchmark plan" in kwargs["failure"]["detail"]
    assert len(reports) == 1
    assert reports[0][1]["component"] == "benchmark_worker"
    assert "StaleBenchmarkRouteError" in str(reports[0][0])
    assert "model-a" not in str(reports[0][0])
