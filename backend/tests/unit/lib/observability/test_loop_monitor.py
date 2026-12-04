"""Unit tests for main asyncio event-loop lag monitor and OS thread-count helpers."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path

import pytest

from src.lib.observability.loop_monitor import (
    MainLoopLagMonitor,
    PeakThreadTracker,
    THREAD_COUNT_SOURCE_PROC,
    THREAD_COUNT_SOURCE_PYTHON_FALLBACK,
    get_os_thread_count,
    get_thread_count_with_source,
)


def test_get_os_thread_count_reads_proc_status_and_reports_source(tmp_path: Path) -> None:
    status_file = tmp_path / "status"
    status_file.write_text(
        "Name:\tpython3\nState:\tR (running)\nThreads:\t37\nPid:\t1234\n",
        encoding="utf-8",
    )

    assert get_thread_count_with_source(status_path=status_file) == (
        37,
        THREAD_COUNT_SOURCE_PROC,
    )
    assert get_os_thread_count(status_path=status_file) == 37


def test_get_os_thread_count_falls_back_with_explicit_python_source(tmp_path: Path) -> None:
    missing = tmp_path / "missing_status"
    count, source = get_thread_count_with_source(status_path=missing)
    assert count == threading.active_count()
    assert source == THREAD_COUNT_SOURCE_PYTHON_FALLBACK

    malformed = tmp_path / "malformed_status"
    malformed.write_text("Name:\tpython3\nThreads:\tnot-a-number\n", encoding="utf-8")
    count, source = get_thread_count_with_source(status_path=malformed)
    assert count == threading.active_count()
    assert source == THREAD_COUNT_SOURCE_PYTHON_FALLBACK


def test_peak_thread_tracker_tracks_high_water_mark_and_source() -> None:
    tracker = PeakThreadTracker(initial=5, source=THREAD_COUNT_SOURCE_PROC)
    assert tracker.peak == 5
    assert tracker.current == 5
    assert tracker.source == THREAD_COUNT_SOURCE_PROC

    assert tracker.record(12, source=THREAD_COUNT_SOURCE_PROC) == 12
    assert tracker.peak == 12
    assert tracker.current == 12
    assert tracker.source == THREAD_COUNT_SOURCE_PROC

    # A lower subsequent sample must NOT overwrite the source that established the peak.
    assert tracker.record(7, source=THREAD_COUNT_SOURCE_PYTHON_FALLBACK) == 12
    assert tracker.peak == 12
    assert tracker.current == 7
    assert tracker.source == THREAD_COUNT_SOURCE_PROC

    # A higher subsequent sample establishes a new peak and updates source.
    assert tracker.record(15, source=THREAD_COUNT_SOURCE_PYTHON_FALLBACK) == 15
    assert tracker.peak == 15
    assert tracker.current == 15
    assert tracker.source == THREAD_COUNT_SOURCE_PYTHON_FALLBACK


@pytest.mark.asyncio
async def test_main_loop_lag_monitor_warns_above_threshold_and_closes_cleanly(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="src.lib.observability.loop_monitor")
    monitor = MainLoopLagMonitor(interval_seconds=0.01, warn_threshold_ms=15.0)
    monitor.start()
    try:
        # Let the monitor schedule its first sleep, then intentionally block the
        # event loop longer than the warning threshold so lag is reliably > 15ms.
        await asyncio.sleep(0.005)
        time.sleep(0.05)
        await asyncio.sleep(0.03)

        snapshot = monitor.snapshot()
        assert snapshot["sample_count"] >= 1
        assert snapshot["peak_lag_ms"] >= 15.0
        assert snapshot["warn_count"] >= 1
        assert snapshot["os_threads"] >= 1
        assert snapshot["thread_count_source"] in {
            THREAD_COUNT_SOURCE_PROC,
            THREAD_COUNT_SOURCE_PYTHON_FALLBACK,
        }

        warnings = [
            record
            for record in caplog.records
            if getattr(record, "operation", None) == "main_loop_lag_warning"
        ]
        assert warnings
        assert warnings[0].sentry_skip_event is True
        assert warnings[0].lag_ms >= 15.0
        assert warnings[0].os_threads >= 1
        assert warnings[0].thread_count_source in {
            THREAD_COUNT_SOURCE_PROC,
            THREAD_COUNT_SOURCE_PYTHON_FALLBACK,
        }
    finally:
        await monitor.close()

    # Closing twice is safe and leaves no running background task.
    await monitor.close()
    assert monitor._task is None


@pytest.mark.asyncio
async def test_main_loop_lag_monitor_does_not_warn_when_lag_below_threshold(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger="src.lib.observability.loop_monitor")
    monitor = MainLoopLagMonitor(interval_seconds=0.01, warn_threshold_ms=5000.0)
    monitor.start()
    try:
        await asyncio.sleep(0.04)
        assert monitor.sample_count >= 1
        assert monitor.warn_count == 0
    finally:
        await monitor.close()

    warnings = [
        record
        for record in caplog.records
        if getattr(record, "operation", None) == "main_loop_lag_warning"
    ]
    assert warnings == []
