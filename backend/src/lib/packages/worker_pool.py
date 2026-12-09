"""Bounded process reuse for the isolated package-tool JSON protocol."""

from __future__ import annotations

import os
import selectors
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Callable

from .runner_protocol import (
    RunnerErrorResponse,
    RunnerProtocolError,
    RunnerSuccessResponse,
    decode_response,
)


@dataclass(frozen=True)
class WorkerReply:
    response: RunnerSuccessResponse | RunnerErrorResponse
    stdout: str
    stderr: str


class InvalidWorkerResponse(ValueError):
    """A complete reply that failed protocol decoding."""

    def __init__(self, error: RunnerProtocolError, stdout: str, stderr: str) -> None:
        super().__init__(str(error))
        self.stdout = stdout
        self.stderr = stderr


class WorkerExecutionAborted(Exception):
    """Caller aborted execution after slot acquisition and before worker exchange."""


@dataclass(eq=False)
class _Worker:
    key: tuple[str, ...]
    process: subprocess.Popen
    busy: bool = False

    def close(self) -> None:
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()
        for pipe in (self.process.stdin, self.process.stdout, self.process.stderr):
            if pipe is not None:
                pipe.close()


class PackageWorkerPool:
    """One request per worker; never replay a failed request automatically."""

    def __init__(self, *, capacity: int, response_max_bytes: int) -> None:
        self._capacity = capacity
        self._response_max_bytes = response_max_bytes
        self._condition = threading.Condition()
        self._workers: list[_Worker] = []
        self._normal_waiters = 0
        self._closed = False

    def close(self) -> None:
        with self._condition:
            self._closed = True
            # Active exchanges observe EOF and return a failure after termination.
            for worker in self._workers:
                if worker.process.poll() is None:
                    worker.process.kill()
                if not worker.busy:
                    worker.close()
            self._workers = [w for w in self._workers if w.busy]
            self._condition.notify_all()
            self._condition.wait_for(lambda: not self._workers)

    def execute(
        self, *, key: tuple[str, ...], command: list[str], payload: str, timeout: float,
        priority: str = "normal",
        before_exchange: Callable[[], bool] | None = None,
    ) -> WorkerReply:
        from opentelemetry import trace

        started = time.monotonic()
        deadline = started + timeout
        worker = None
        healthy = False
        try:
            try:
                if priority == "normal":
                    worker = self._acquire(key, command, deadline, timeout)
                else:
                    worker = self._acquire(key, command, deadline, timeout, priority=priority)
            finally:
                wait_ms = (time.monotonic() - started) * 1000
                # asyncio.to_thread carries the invoking tool span into this thread.
                trace.get_current_span().set_attribute(
                    "langfuse.observation.metadata.worker_pool_wait_ms", wait_ms,
                )
            if before_exchange is not None and not before_exchange():
                healthy = True
                raise WorkerExecutionAborted("Execution aborted before worker exchange")
            stdout, stderr = self._exchange(worker, payload, deadline, timeout)
            try:
                response = decode_response(stdout)
            except RunnerProtocolError as exc:
                raise InvalidWorkerResponse(exc, stdout, stderr) from exc
            healthy = True
            return WorkerReply(response, stdout, stderr)
        finally:
            if worker is not None:
                with self._condition:
                    worker.busy = False
                    if not healthy or self._closed or worker.process.poll() is not None:
                        worker.close()
                        self._workers.remove(worker)
                    self._condition.notify_all()

    def _acquire(self, key, command, deadline, timeout, *, priority: str = "normal") -> _Worker:
        with self._condition:
            is_normal = priority != "prefetch"
            if is_normal:
                self._normal_waiters += 1
            try:
                while True:
                    if self._closed:
                        raise RuntimeError("Package worker pool is closed")
                    for worker in list(self._workers):
                        if not worker.busy and worker.process.poll() is not None:
                            worker.close()
                            self._workers.remove(worker)
                    if is_normal or self._normal_waiters == 0:
                        for worker in self._workers:
                            if not worker.busy and worker.key == key:
                                worker.busy = True
                                return worker
                        if len(self._workers) >= self._capacity:
                            idle = next((w for w in self._workers if not w.busy), None)
                            if idle is not None:
                                idle.close()
                                self._workers.remove(idle)
                        if len(self._workers) < self._capacity:
                            process = subprocess.Popen(
                                command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, bufsize=0,
                            )
                            worker = _Worker(key, process, busy=True)
                            self._workers.append(worker)
                            return worker
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(command, timeout)
                    self._condition.wait(remaining)
            finally:
                if is_normal:
                    self._normal_waiters -= 1
                    if self._normal_waiters == 0:
                        self._condition.notify_all()

    def _exchange(self, worker, payload, deadline, timeout) -> tuple[str, str]:
        process = worker.process
        pending = memoryview((payload + "\n").encode("utf-8"))
        stdout = bytearray()
        stderr = bytearray()
        with selectors.DefaultSelector() as selector:
            for pipe, event, name in (
                (process.stdin, selectors.EVENT_WRITE, "stdin"),
                (process.stdout, selectors.EVENT_READ, "stdout"),
                (process.stderr, selectors.EVENT_READ, "stderr"),
            ):
                os.set_blocking(pipe.fileno(), False)
                selector.register(pipe, event, name)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(process.args, timeout)
                for selected, _ in selector.select(remaining):
                    fd = selected.fd
                    if selected.data == "stdin":
                        try:
                            written = os.write(fd, pending)
                        except BlockingIOError:
                            continue
                        pending = pending[written:]
                        if not pending:
                            selector.unregister(selected.fileobj)
                        continue
                    try:
                        chunk = os.read(fd, 65536)
                    except BlockingIOError:
                        continue
                    if not chunk:
                        if selected.data == "stdout":
                            raise RuntimeError("Package worker exited before returning a response")
                        selector.unregister(selected.fileobj)
                        continue
                    buffer = stdout if selected.data == "stdout" else stderr
                    buffer.extend(chunk)
                    if len(stdout) + len(stderr) > self._response_max_bytes:
                        raise ValueError("Package worker response exceeds the configured byte limit")
                    if selected.data == "stdout" and b"\n" in stdout:
                        line, extra = bytes(stdout).split(b"\n", 1)
                        if extra or pending:
                            raise ValueError("Unexpected data in package worker response")
                        # Drain diagnostics already written before the response,
                        # so they cannot be attributed to the next caller.
                        while True:
                            try:
                                diagnostic = os.read(process.stderr.fileno(), 65536)
                            except BlockingIOError:
                                break
                            if not diagnostic:
                                break
                            stderr.extend(diagnostic)
                            if len(stdout) + len(stderr) > self._response_max_bytes:
                                raise ValueError("Package worker response exceeds the configured byte limit")
                        return line.decode("utf-8"), stderr.decode("utf-8", errors="replace")
