"""Persistent-worker reuse, isolation and lifecycle contracts."""

import asyncio
import concurrent.futures
import json
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.trace import TracerProvider

from src.lib.packages import worker_pool
from src.lib.packages.worker_pool import PackageWorkerPool
from .test_package_runner import _build_runner


@pytest.fixture
def pool():
    value = PackageWorkerPool(capacity=2, response_max_bytes=100_000)
    yield value
    value.close()


@pytest.fixture
def command(tmp_path):
    script = tmp_path / "worker.py"
    script.write_text('''import sys,json,os,time
for line in sys.stdin:
    value=json.loads(line)
    if value.get("crash"): os._exit(2)
    if value.get("bad"): print("invalid",flush=True); continue
    time.sleep(value.get("sleep",0))
    print(json.dumps({"status":"ok","result":{"pid":os.getpid(),"value":value}}),flush=True)
''')
    return [sys.executable, str(script)]


def call(pool, command, payload=None, key=("package",), timeout=3):
    result = pool.execute(key=key, command=command, payload=json.dumps(payload or {}), timeout=timeout)
    return result.response.result


def test_reuses_matching_process_and_bounds_total_processes(pool, command):
    first = call(pool, command)
    assert call(pool, command)["pid"] == first["pid"]
    assert call(pool, command, key=("new-revision",))["pid"] != first["pid"]
    call(pool, command, key=("third-package",))
    assert len(pool._workers) == 2


@pytest.mark.parametrize("payload,error", [({"crash": True}, RuntimeError), ({"bad": True}, ValueError), ({"sleep": 2}, subprocess.TimeoutExpired)])
def test_failed_worker_is_discarded_without_replaying_request(pool, command, payload, error):
    pid = call(pool, command)["pid"]
    with pytest.raises(error):
        call(pool, command, payload, timeout=.1)
    assert not pool._workers
    assert call(pool, command)["pid"] != pid


def test_concurrent_requests_have_exclusive_workers_and_clean_shutdown(pool, command):
    barrier = threading.Barrier(3)
    def run(value):
        barrier.wait()
        return call(pool, command, {"value": value, "sleep": .1})
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as executor:
        one = executor.submit(run, 1)
        two = executor.submit(run, 2)
        barrier.wait()
        rows = [one.result(), two.result()]
    assert rows[0]["pid"] != rows[1]["pid"]
    assert [r["value"]["value"] for r in rows] == [1, 2]
    processes = [w.process for w in pool._workers]
    pool.close()
    assert all(p.poll() is not None for p in processes)
    with pytest.raises(RuntimeError, match="closed"):
        call(pool, command)


def test_close_reaps_worker_during_active_exchange(pool, command, monkeypatch):
    started = threading.Event()
    exchange = pool._exchange

    def mark_started(*args):
        started.set()
        return exchange(*args)

    monkeypatch.setattr(pool, "_exchange", mark_started)
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
        active = executor.submit(call, pool, command, {"sleep": 60})
        assert started.wait(timeout=3)
        process = pool._workers[0].process
        pool.close()
        assert process.returncode is not None
        assert process.stdin.closed and process.stdout.closed and process.stderr.closed
        assert not pool._workers
        with pytest.raises((BrokenPipeError, RuntimeError)):
            active.result()


@pytest.mark.asyncio
@pytest.mark.parametrize("acquisition_times_out", [False, True])
async def test_tool_span_records_only_worker_acquisition_time(
    pool, command, monkeypatch, acquisition_times_out,
):
    # The call starts at 10, obtains a worker (or times out) at 10.25,
    # and reads its reply later. Use a local clock to avoid timing assertions.
    now = 10.0
    acquire = pool._acquire
    exchange = pool._exchange

    def timed_acquire(key, command, deadline, timeout):
        nonlocal now
        now += 0.25
        if acquisition_times_out:
            raise subprocess.TimeoutExpired(command, timeout)
        return acquire(key, command, deadline, timeout)

    def timed_exchange(*args):
        nonlocal now
        now += 1.0
        return exchange(*args)

    monkeypatch.setattr(worker_pool, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(pool, "_acquire", timed_acquire)
    monkeypatch.setattr(pool, "_exchange", timed_exchange)
    tracer = TracerProvider().get_tracer(__name__)
    with tracer.start_as_current_span("package-tool") as span:
        if acquisition_times_out:
            with pytest.raises(subprocess.TimeoutExpired):
                await asyncio.to_thread(call, pool, command)
        else:
            await asyncio.to_thread(call, pool, command)
        assert span.attributes["langfuse.observation.metadata.worker_pool_wait_ms"] == 250.0


def test_oversized_response_discards_worker(command):
    pool = PackageWorkerPool(capacity=1, response_max_bytes=10)
    try:
        with pytest.raises(ValueError, match="byte limit"):
            call(pool, command)
        assert not pool._workers
    finally:
        pool.close()


def test_real_entrypoint_does_not_retain_request_context(monkeypatch, tmp_path):
    monkeypatch.setenv("PACKAGE_RUNNER_WORKER_COUNT", "1")
    runner = _build_runner(monkeypatch, tmp_path)
    try:
        first = runner.execute_tool("sdk_static_context_probe", context={"user_id": "alice", "session_id": "session-a", "trace_id": "trace-a"})
        assert first.ok
        assert first.result["user_id"] == "alice"
        pid = runner._worker_pool._workers[0].process.pid
        second = runner.execute_tool("sdk_static_context_probe", context={"user_id": "bob"})
        assert second.ok
        assert second.result["user_id"] == "bob"
        assert second.result["session_id"] is None
        assert second.result["trace_id"] is None
        empty = runner.execute_tool("sdk_static_context_probe")
        assert empty.ok
        assert empty.result["user_id"] is None
        assert runner._worker_pool._workers[0].process.pid == pid
        missing = runner.execute_tool("build_message", kwargs={"subject": "test"})
        assert not missing.ok
        assert "requires execution context" in missing.error.message
    finally:
        runner.close()


def test_normal_priority_preempts_queued_prefetch_requests(command):
    pool = PackageWorkerPool(capacity=1, response_max_bytes=100_000)
    acquire_order: list[str] = []
    blocker_started = threading.Event()
    release_blocker = threading.Event()
    prefetch_waiting = threading.Event()
    normal_waiting = threading.Event()
    real_exchange = pool._exchange

    def tracked_exchange(worker, payload, deadline, timeout):
        label = json.loads(payload).get("label")
        acquire_order.append(label)
        if label == "blocker":
            blocker_started.set()
            assert release_blocker.wait(timeout=5)
        return real_exchange(worker, payload, deadline, timeout)

    pool._exchange = tracked_exchange  # type: ignore[method-assign]
    real_wait = pool._condition.wait

    def tracked_wait(timeout=None):
        name = threading.current_thread().name
        if "prefetch" in name:
            prefetch_waiting.set()
        elif "normal" in name:
            normal_waiting.set()
        return real_wait(timeout)

    pool._condition.wait = tracked_wait  # type: ignore[method-assign]

    def run_call(label: str, priority: str):
        return pool.execute(
            key=("package",),
            command=command,
            payload=json.dumps({"label": label}),
            timeout=5,
            priority=priority,
        )

    try:
        t_blocker = threading.Thread(target=run_call, args=("blocker", "prefetch"), name="blocker")
        t_prefetch = threading.Thread(target=run_call, args=("queued-prefetch", "prefetch"), name="prefetch-waiter")
        t_normal = threading.Thread(target=run_call, args=("live-normal", "normal"), name="normal-waiter")

        t_blocker.start()
        assert blocker_started.wait(timeout=5)

        t_prefetch.start()
        assert prefetch_waiting.wait(timeout=5)

        t_normal.start()
        assert normal_waiting.wait(timeout=5)

        release_blocker.set()
        for t in (t_blocker, t_normal, t_prefetch):
            t.join(timeout=5)
            assert not t.is_alive()

        assert acquire_order == ["blocker", "live-normal", "queued-prefetch"]
    finally:
        release_blocker.set()
        pool.close()
