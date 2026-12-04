"""Tests for environment-configurable batch recovery and parallel execution limits."""

from src.lib.openai_agents.config import (
    get_batch_max_parallel_papers,
    get_batch_recovery_max_concurrency,
    get_batch_worker_heartbeat_seconds,
    get_batch_worker_lease_seconds,
    get_main_loop_lag_check_interval_seconds,
    get_main_loop_lag_warn_ms,
)


def test_batch_recovery_lease_defaults(monkeypatch):
    monkeypatch.delenv("BATCH_WORKER_LEASE_SECONDS", raising=False)
    monkeypatch.delenv("BATCH_WORKER_HEARTBEAT_SECONDS", raising=False)
    monkeypatch.delenv("BATCH_RECOVERY_MAX_CONCURRENCY", raising=False)
    monkeypatch.delenv("BATCH_MAX_PARALLEL_PAPERS", raising=False)
    monkeypatch.delenv("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", raising=False)
    monkeypatch.delenv("MAIN_LOOP_LAG_WARN_MS", raising=False)

    assert get_batch_worker_lease_seconds() == 120
    assert get_batch_worker_heartbeat_seconds() == 30
    assert get_batch_recovery_max_concurrency() == 4
    assert get_batch_max_parallel_papers() == 1
    assert get_main_loop_lag_check_interval_seconds() == 1.0
    assert get_main_loop_lag_warn_ms() == 100.0


def test_batch_recovery_lease_limits_are_env_configurable(monkeypatch):
    monkeypatch.setenv("BATCH_WORKER_LEASE_SECONDS", "240")
    monkeypatch.setenv("BATCH_WORKER_HEARTBEAT_SECONDS", "45")
    monkeypatch.setenv("BATCH_RECOVERY_MAX_CONCURRENCY", "6")
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "3")
    monkeypatch.setenv("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", "0.5")
    monkeypatch.setenv("MAIN_LOOP_LAG_WARN_MS", "250.5")

    assert get_batch_worker_lease_seconds() == 240
    assert get_batch_worker_heartbeat_seconds() == 45
    assert get_batch_recovery_max_concurrency() == 6
    assert get_batch_max_parallel_papers() == 3
    assert get_main_loop_lag_check_interval_seconds() == 0.5
    assert get_main_loop_lag_warn_ms() == 250.5


def test_parallel_and_lag_monitor_limits_reject_non_positive_values(monkeypatch):
    monkeypatch.setenv("BATCH_MAX_PARALLEL_PAPERS", "0")
    monkeypatch.setenv("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", "-2")
    monkeypatch.setenv("MAIN_LOOP_LAG_WARN_MS", "nan")

    assert get_batch_max_parallel_papers() == 1
    assert get_main_loop_lag_check_interval_seconds() == 1.0
    assert get_main_loop_lag_warn_ms() == 100.0
