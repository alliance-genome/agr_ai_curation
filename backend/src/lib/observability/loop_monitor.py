"""Main asyncio event-loop lag monitor and OS thread-count observability helpers."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import threading
from typing import Any, Optional

from src.lib.openai_agents.config import (
    get_main_loop_lag_check_interval_seconds,
    get_main_loop_lag_warn_ms,
)

logger = logging.getLogger(__name__)

_PROC_SELF_STATUS = Path("/proc/self/status")

THREAD_COUNT_SOURCE_PROC = "proc_self_status"
THREAD_COUNT_SOURCE_PYTHON_FALLBACK = "python_threading_fallback"


def get_thread_count_with_source(
    status_path: Path = _PROC_SELF_STATUS,
) -> tuple[int, str]:
    """Return ``(thread_count, source)`` distinguishing OS procfs from Python fallback.

    Reads ``Threads:`` from ``/proc/self/status`` so native threads (gRPC,
    OpenSSL, etc.) counted against container ``pids_limit`` are included,
    falling back cleanly to ``threading.active_count()`` (Python threads only)
    when procfs is unavailable or unparseable.
    """
    try:
        text = status_path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if line.startswith("Threads:"):
                raw = line.split(":", 1)[1].strip()
                count = int(raw)
                if count > 0:
                    return count, THREAD_COUNT_SOURCE_PROC
                break
    except (OSError, ValueError):
        pass
    return threading.active_count(), THREAD_COUNT_SOURCE_PYTHON_FALLBACK


def get_os_thread_count(status_path: Path = _PROC_SELF_STATUS) -> int:
    """Return total OS thread count for this process (with Python fallback)."""
    count, _source = get_thread_count_with_source(status_path=status_path)
    return count


class PeakThreadTracker:
    """Thread-safe high-water mark tracker for OS thread counts."""

    def __init__(
        self,
        *,
        initial: Optional[int] = None,
        source: Optional[str] = None,
    ) -> None:
        self._lock = threading.Lock()
        if initial is not None:
            start = initial
            resolved_source = source or THREAD_COUNT_SOURCE_PROC
        else:
            start, resolved_source = get_thread_count_with_source()
        self._current = start
        self._peak = start
        self._source = resolved_source

    def sample(self) -> int:
        """Read current thread count (and source) and update peak."""
        count, source = get_thread_count_with_source()
        return self.record(count, source=source)

    def record(self, count: int, *, source: Optional[str] = None) -> int:
        """Record an externally sampled thread count and update peak.

        Keeps ``source`` aligned with the sample that established ``peak``.
        """
        with self._lock:
            self._current = count
            if count > self._peak:
                self._peak = count
                if source is not None:
                    self._source = source
            return self._peak

    @property
    def peak(self) -> int:
        with self._lock:
            return self._peak

    @property
    def current(self) -> int:
        with self._lock:
            return self._current

    @property
    def source(self) -> str:
        with self._lock:
            return self._source


class MainLoopLagMonitor:
    """Lightweight asyncio task that measures main event-loop scheduling lag."""

    def __init__(
        self,
        *,
        interval_seconds: Optional[float] = None,
        warn_threshold_ms: Optional[float] = None,
    ) -> None:
        self._interval_seconds = (
            interval_seconds
            if interval_seconds is not None
            else get_main_loop_lag_check_interval_seconds()
        )
        self._warn_threshold_ms = (
            warn_threshold_ms
            if warn_threshold_ms is not None
            else get_main_loop_lag_warn_ms()
        )
        self._task: Optional[asyncio.Task[None]] = None
        self._last_lag_ms: float = 0.0
        self._peak_lag_ms: float = 0.0
        self._warn_count: int = 0
        self._sample_count: int = 0

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    @property
    def warn_threshold_ms(self) -> float:
        return self._warn_threshold_ms

    @property
    def last_lag_ms(self) -> float:
        return self._last_lag_ms

    @property
    def peak_lag_ms(self) -> float:
        return self._peak_lag_ms

    @property
    def warn_count(self) -> int:
        return self._warn_count

    @property
    def sample_count(self) -> int:
        return self._sample_count

    def snapshot(self) -> dict[str, Any]:
        """Return current lag metrics alongside current thread count and source."""
        thread_count, thread_source = get_thread_count_with_source()
        return {
            "check_interval_seconds": self._interval_seconds,
            "warn_threshold_ms": self._warn_threshold_ms,
            "last_lag_ms": round(self._last_lag_ms, 2),
            "peak_lag_ms": round(self._peak_lag_ms, 2),
            "warn_count": self._warn_count,
            "sample_count": self._sample_count,
            "os_threads": thread_count,
            "thread_count_source": thread_source,
        }

    def start(self) -> None:
        """Start monitoring on the currently running asyncio event loop."""
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(
            self._run(),
            name="main-loop-lag-monitor",
        )

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        interval = self._interval_seconds
        warn_ms = self._warn_threshold_ms
        try:
            while True:
                expected = loop.time() + interval
                await asyncio.sleep(interval)
                actual = loop.time()
                lag_ms = max(0.0, (actual - expected) * 1000.0)
                self._last_lag_ms = lag_ms
                self._sample_count += 1
                if lag_ms > self._peak_lag_ms:
                    self._peak_lag_ms = lag_ms
                if lag_ms > warn_ms:
                    self._warn_count += 1
                    thread_count, thread_source = get_thread_count_with_source()
                    logger.warning(
                        "Main event loop lag %.1fms exceeded threshold %.1fms "
                        "(peak_lag_ms=%.1f, os_threads=%d, thread_count_source=%s)",
                        lag_ms,
                        warn_ms,
                        self._peak_lag_ms,
                        thread_count,
                        thread_source,
                        extra={
                            "operation": "main_loop_lag_warning",
                            "lag_ms": round(lag_ms, 2),
                            "peak_lag_ms": round(self._peak_lag_ms, 2),
                            "warn_threshold_ms": warn_ms,
                            "check_interval_seconds": interval,
                            "os_threads": thread_count,
                            "thread_count_source": thread_source,
                            "sentry_skip_event": True,
                        },
                    )
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        """Cancel the monitor task and wait cleanly for it to exit."""
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        if self._sample_count > 0:
            logger.info(
                "Main event loop lag monitor stopped (samples=%d, peak_lag_ms=%.1f, warnings=%d)",
                self._sample_count,
                self._peak_lag_ms,
                self._warn_count,
                extra={
                    "operation": "main_loop_lag_summary",
                    "sample_count": self._sample_count,
                    "peak_lag_ms": round(self._peak_lag_ms, 2),
                    "warn_count": self._warn_count,
                },
            )
