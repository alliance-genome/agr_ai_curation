"""Unit tests for the shared process-wide bounded extraction validator pool."""

from __future__ import annotations

import concurrent.futures
import threading
import time
from types import SimpleNamespace

import pytest

from src.lib.domain_packs import validator_dispatch
from src.lib.domain_packs.validator_dispatch import (
    _ValidatorRunGroup,
    _ValidatorRunGroupResult,
    reset_extraction_validator_pool,
    run_package_scoped_validator_agent_in_worker_thread,
    shutdown_extraction_validator_pool,
)


@pytest.fixture(autouse=True)
def clean_validator_pool():
    reset_extraction_validator_pool()
    yield
    reset_extraction_validator_pool()


def _fake_job(request_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        match=SimpleNamespace(binding=SimpleNamespace(binding_id="b1")),
        request=SimpleNamespace(request_id=request_id),
        dispatch_context=None,
    )


def test_concurrent_dispatches_share_one_process_wide_bounded_pool(monkeypatch) -> None:
    """Three concurrent paper dispatches must never exceed MAX_PARALLEL_VALIDATORS."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "3")

    lock = threading.Lock()
    active = 0
    peak_active = 0
    worker_threads: set[str] = set()
    first_wave_ready = threading.Barrier(3)

    def fake_plan_groups(grouped_jobs):
        return [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ]

    def fake_execute_group(run_group, *, grouped_jobs, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            worker_threads.add(threading.current_thread().name)
            first_three = len(worker_threads) <= 3
        try:
            if first_three:
                try:
                    first_wave_ready.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
            time.sleep(0.02)
            idx = run_group.dedupe_group_indexes[0]
            job = grouped_jobs[idx][0]
            return _ValidatorRunGroupResult(
                dedupe_group_results={idx: [f"ok:{job.request.request_id}"]},
                validator_agent_run_count=1,
                batch_validator_run_count=0,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(validator_dispatch, "_plan_validator_run_groups", fake_plan_groups)
    monkeypatch.setattr(validator_dispatch, "_execute_validator_run_group", fake_execute_group)

    def run_dispatch(paper_idx: int):
        jobs = [_fake_job(f"p{paper_idx}-j{j}") for j in range(4)]
        results, _items, meta = validator_dispatch._run_validator_jobs(
            jobs,
            history_binding=None,
            agent_runner=lambda *_a, **_kw: None,
            batch_runner=lambda *_a, **_kw: None,
            event_emitter=None,
            max_parallel_validators=4,
        )
        return results, meta

    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as callers:
        futures = [callers.submit(run_dispatch, idx) for idx in range(3)]
        outputs = [future.result(timeout=10) for future in futures]

    assert peak_active == 3
    assert len(worker_threads) <= 3
    assert all(name.startswith("domain-validator-dispatch") for name in worker_threads)
    for paper_idx, (results, meta) in enumerate(outputs):
        assert results == [f"ok:p{paper_idx}-j{j}" for j in range(4)]
        assert meta["validator_agent_run_count"] == 4


def test_single_group_external_callers_still_share_process_wide_cap(monkeypatch) -> None:
    """Two concurrent external callers with 1 run group each must still obey MAX_PARALLEL_VALIDATORS=1."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "1")

    lock = threading.Lock()
    active = 0
    peak_active = 0
    worker_threads: set[str] = set()

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(
        validator_dispatch,
        "_plan_validator_run_groups",
        lambda grouped_jobs: [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ],
    )

    def fake_execute_group(run_group, *, grouped_jobs, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
            worker_threads.add(threading.current_thread().name)
        try:
            time.sleep(0.03)
            idx = run_group.dedupe_group_indexes[0]
            job = grouped_jobs[idx][0]
            return _ValidatorRunGroupResult(
                dedupe_group_results={idx: [f"ok:{job.request.request_id}"]},
                validator_agent_run_count=1,
                batch_validator_run_count=0,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(validator_dispatch, "_execute_validator_run_group", fake_execute_group)

    def run_single_group(paper_idx: int):
        results, _items, _meta = validator_dispatch._run_validator_jobs(
            [_fake_job(f"single-{paper_idx}")],
            history_binding=None,
            agent_runner=lambda *_a, **_kw: None,
            batch_runner=lambda *_a, **_kw: None,
            event_emitter=None,
            max_parallel_validators=1,
        )
        return results

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as callers:
        f1 = callers.submit(run_single_group, 1)
        f2 = callers.submit(run_single_group, 2)
        assert f1.result(timeout=5) == ["ok:single-1"]
        assert f2.result(timeout=5) == ["ok:single-2"]

    assert peak_active == 1
    assert len(worker_threads) == 1
    assert next(iter(worker_threads)).startswith("domain-validator-dispatch")


def test_nested_multi_group_reentry_inside_pool_worker_runs_inline_without_deadlock(
    monkeypatch,
) -> None:
    """Multi-group _run_validator_jobs called from inside a saturated pool worker must not deadlock."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "1")
    seen_threads: list[str] = []

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(
        validator_dispatch,
        "_plan_validator_run_groups",
        lambda grouped_jobs: [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ],
    )

    def fake_execute_group(run_group, *, grouped_jobs, **_kwargs):
        seen_threads.append(threading.current_thread().name)
        idx = run_group.dedupe_group_indexes[0]
        job = grouped_jobs[idx][0]
        return _ValidatorRunGroupResult(
            dedupe_group_results={idx: [f"nested:{job.request.request_id}"]},
            validator_agent_run_count=1,
            batch_validator_run_count=0,
        )

    monkeypatch.setattr(validator_dispatch, "_execute_validator_run_group", fake_execute_group)

    def outer():
        outer_thread = threading.current_thread().name
        results, _items, _meta = validator_dispatch._run_validator_jobs(
            [_fake_job("n1"), _fake_job("n2"), _fake_job("n3")],
            history_binding=None,
            agent_runner=lambda *_a, **_kw: None,
            batch_runner=lambda *_a, **_kw: None,
            event_emitter=None,
            max_parallel_validators=3,
        )
        return outer_thread, results

    outer_thread, results = validator_dispatch._submit_to_extraction_validator_pool(
        outer
    ).result(timeout=5)

    assert results == ["nested:n1", "nested:n2", "nested:n3"]
    assert outer_thread.startswith("domain-validator-dispatch")
    assert seen_threads == [outer_thread, outer_thread, outer_thread]


def test_done_batch_checks_all_completed_futures_before_refilling_and_cancels_queued(
    monkeypatch,
) -> None:
    """If one future in the same completed wakeup fails, no replacement group is submitted
    and queued futures are cancelled rather than waited on."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "2")
    submitted_ids: list[str] = []
    lock = threading.Lock()
    both_started = threading.Barrier(2)

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(
        validator_dispatch,
        "_plan_validator_run_groups",
        lambda grouped_jobs: [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ],
    )

    def fake_execute_group(run_group, *, grouped_jobs, **_kwargs):
        idx = run_group.dedupe_group_indexes[0]
        req_id = grouped_jobs[idx][0].request.request_id
        with lock:
            submitted_ids.append(req_id)
        if req_id in {"g0", "g1"}:
            both_started.wait(timeout=5.0)
        if req_id == "g1":
            raise RuntimeError("boom in g1")
        return _ValidatorRunGroupResult(
            dedupe_group_results={idx: [f"ok:{req_id}"]},
            validator_agent_run_count=1,
            batch_validator_run_count=0,
        )

    # Force concurrent.futures.wait to return both g0 (succeeded) and g1 (failed)
    # in the exact same done set so order in `done` cannot accidentally refill g2.
    real_wait = concurrent.futures.wait

    def wait_all(fs, **_kwargs):
        return real_wait(fs, return_when=concurrent.futures.ALL_COMPLETED)

    monkeypatch.setattr(validator_dispatch, "_execute_validator_run_group", fake_execute_group)
    monkeypatch.setattr(concurrent.futures, "wait", wait_all)

    with pytest.raises(RuntimeError, match="boom in g1"):
        validator_dispatch._run_validator_jobs(
            [_fake_job("g0"), _fake_job("g1"), _fake_job("g2")],
            history_binding=None,
            agent_runner=lambda *_a, **_kw: None,
            batch_runner=lambda *_a, **_kw: None,
            event_emitter=None,
            max_parallel_validators=2,
        )

    assert set(submitted_ids) == {"g0", "g1"}
    assert "g2" not in submitted_ids


def test_per_dispatch_cap_lower_than_pool_cap_is_respected(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "6")

    lock = threading.Lock()
    active = 0
    peak_active = 0

    def fake_plan_groups(grouped_jobs):
        return [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ]

    def fake_execute_group(run_group, *, grouped_jobs, **_kwargs):
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        try:
            time.sleep(0.02)
            idx = run_group.dedupe_group_indexes[0]
            job = grouped_jobs[idx][0]
            return _ValidatorRunGroupResult(
                dedupe_group_results={idx: [f"ok:{job.request.request_id}"]},
                validator_agent_run_count=1,
                batch_validator_run_count=0,
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(validator_dispatch, "_plan_validator_run_groups", fake_plan_groups)
    monkeypatch.setattr(validator_dispatch, "_execute_validator_run_group", fake_execute_group)

    jobs = [_fake_job(f"job-{idx}") for idx in range(6)]
    results, _items, _meta = validator_dispatch._run_validator_jobs(
        jobs,
        history_binding=None,
        agent_runner=lambda *_a, **_kw: None,
        batch_runner=lambda *_a, **_kw: None,
        event_emitter=None,
        max_parallel_validators=2,
    )

    assert peak_active == 2
    assert len(results) == 6


def test_worker_thread_helper_runs_inline_inside_pool_worker_without_deadlock(monkeypatch) -> None:
    """When pool size is 1, nested calls from inside a pool worker must not self-deadlock."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "1")
    seen_threads: list[str] = []

    def fake_agent(request, *, binding, runtime_context=None):
        seen_threads.append(threading.current_thread().name)
        return f"ran:{request}"

    monkeypatch.setattr(validator_dispatch, "run_package_scoped_validator_agent", fake_agent)

    def outer():
        outer_thread = threading.current_thread().name
        inner_result = run_package_scoped_validator_agent_in_worker_thread(
            "req-1",
            binding=SimpleNamespace(),
        )
        return outer_thread, inner_result

    future = validator_dispatch._submit_to_extraction_validator_pool(outer)
    outer_thread, result = future.result(timeout=5)

    assert result == "ran:req-1"
    assert outer_thread.startswith("domain-validator-dispatch")
    assert seen_threads == [outer_thread]


def test_shutdown_extraction_validator_pool_blocks_respawn_until_reset(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "2")
    first = validator_dispatch._submit_to_extraction_validator_pool(lambda: "one").result(timeout=5)
    assert first == "one"
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is not None

    shutdown_extraction_validator_pool(wait=True)
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is None

    with pytest.raises(RuntimeError, match="shutting down"):
        validator_dispatch._submit_to_extraction_validator_pool(lambda: "blocked")
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is None

    reset_extraction_validator_pool()
    second = validator_dispatch._submit_to_extraction_validator_pool(lambda: "two").result(timeout=5)
    assert second == "two"
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is not None


def test_shutdown_wakes_dispatcher_with_all_queued_futures_without_hanging(monkeypatch) -> None:
    """Shutting down a saturated pool with cancel_futures=True must immediately wake
    a dispatcher whose futures are all still queued rather than hanging."""
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "1")
    blocker_started = threading.Event()
    release_blocker = threading.Event()

    def occupy_only_worker():
        blocker_started.set()
        release_blocker.wait(timeout=5.0)
        return "done"

    blocker_future = validator_dispatch._submit_to_extraction_validator_pool(occupy_only_worker)
    assert blocker_started.wait(timeout=5.0)

    monkeypatch.setattr(
        validator_dispatch,
        "_dedupe_validator_jobs",
        lambda jobs: [[job] for job in jobs],
    )
    monkeypatch.setattr(
        validator_dispatch,
        "_plan_validator_run_groups",
        lambda grouped_jobs: [
            _ValidatorRunGroup(dedupe_group_indexes=(idx,))
            for idx in range(len(grouped_jobs))
        ],
    )
    monkeypatch.setattr(
        validator_dispatch,
        "_execute_validator_run_group",
        lambda *_a, **_kw: pytest.fail("Queued group should never execute after shutdown"),
    )

    queued_error: list[BaseException] = []
    dispatcher_finished = threading.Event()

    def run_queued_dispatch():
        try:
            validator_dispatch._run_validator_jobs(
                [_fake_job("q1"), _fake_job("q2")],
                history_binding=None,
                agent_runner=lambda *_a, **_kw: None,
                batch_runner=lambda *_a, **_kw: None,
                event_emitter=None,
                max_parallel_validators=2,
            )
        except BaseException as exc:
            queued_error.append(exc)
        finally:
            dispatcher_finished.set()

    dispatch_thread = threading.Thread(target=run_queued_dispatch, daemon=True)
    dispatch_thread.start()

    # Wait until the queued dispatcher has submitted into the saturated pool.
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        with validator_dispatch._EXTRACTION_VALIDATOR_POOL_LOCK:
            if validator_dispatch._ACTIVE_DISPATCH_WAKEUPS:
                break
        time.sleep(0.01)

    try:
        # Non-blocking shutdown cancels queued futures while blocker still occupies worker.
        shutdown_extraction_validator_pool(wait=False)
        assert dispatcher_finished.wait(timeout=2.0), "Dispatcher hung on cancelled queued futures"
        assert len(queued_error) == 1
        assert isinstance(queued_error[0], (concurrent.futures.CancelledError, RuntimeError))
    finally:
        release_blocker.set()
        blocker_future.result(timeout=5.0)
        dispatch_thread.join(timeout=5.0)
