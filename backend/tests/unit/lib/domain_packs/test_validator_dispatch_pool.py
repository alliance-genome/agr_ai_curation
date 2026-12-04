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
    run_package_scoped_validator_agent_in_worker_thread,
    shutdown_extraction_validator_pool,
)


@pytest.fixture(autouse=True)
def clean_validator_pool():
    shutdown_extraction_validator_pool(wait=True)
    yield
    shutdown_extraction_validator_pool(wait=True)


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


def test_shutdown_extraction_validator_pool_allows_clean_reinitialization(monkeypatch) -> None:
    monkeypatch.setenv("MAX_PARALLEL_VALIDATORS", "2")
    first = validator_dispatch._submit_to_extraction_validator_pool(lambda: "one").result(timeout=5)
    assert first == "one"
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is not None

    shutdown_extraction_validator_pool(wait=True)
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is None

    second = validator_dispatch._submit_to_extraction_validator_pool(lambda: "two").result(timeout=5)
    assert second == "two"
    assert validator_dispatch._EXTRACTION_VALIDATOR_POOL is not None
