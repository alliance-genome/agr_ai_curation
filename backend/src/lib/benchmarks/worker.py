"""Durable, lease-fenced execution of isolated benchmark cells."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import datetime, timedelta, timezone
import json
import logging
import signal
from time import monotonic
from typing import Any, Callable
from uuid import UUID, uuid4

from src.lib.document_files.readable import reading_scope
from src.lib.benchmarks.document_inputs import BenchmarkDocumentError
from src.lib.benchmarks.errors import StaleBenchmarkRouteError
from src.lib.benchmarks.models import ResolvedBenchmarkCell, ResolvedBenchmarkPlan
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.benchmarks.curator_authorization import authorize_benchmark_curator
from src.lib.benchmarks.persistence import (
    BenchmarkCancellationRequestedError,
    BenchmarkLeaseLostError,
    BenchmarkRepository,
    canonical_digest,
)
from src.lib.benchmarks.runtime import (
    execute_resolved_agent_cell,
    execute_resolved_flow_cell,
    resolve_benchmark_reading_scope,
)
from src.lib.benchmarks.preparation_service import prepare_job_document
from src.lib.benchmarks.stage_measurements import StageStart, StageFinish, observe_stages
from src.lib.observability.langfuse import report_langfuse_failure
from src.lib.openai_agents.config import (
    get_benchmark_cell_timeout_seconds,
    get_benchmark_execution_enabled,
    get_benchmark_max_failure_detail_chars,
    get_benchmark_worker_concurrency,
    get_benchmark_worker_enabled,
    get_benchmark_worker_heartbeat_seconds,
    get_benchmark_worker_lease_seconds,
)
from src.lib.openai_agents.provider_usage import (
    PendingProviderInvocation,
    ProviderUsageRecord,
    observe_provider_invocations,
    provider_usage_metadata,
)
from src.lib.cost_ledger.facts import RecordedCharge
from src.models.sql.benchmark import (
    BenchmarkCell,
    BenchmarkCellStatus,
    BenchmarkInvocationStatus,
    BenchmarkJob,
)
from src.lib.openai_agents.provider_usage import BenchmarkInvocationBudgetExceeded
from src.lib.pipeline.text_cleanup import shutdown_text_cleanup, start_text_cleanup
from src.models.sql.database import SessionLocal


logger = logging.getLogger(__name__)


class _BenchmarkWorkerError(RuntimeError):
    """Content-free caught worker failure safe for operational reporting."""


def _report_failure(
    exc: BaseException,
    *,
    job_id: UUID,
    cell_id: UUID,
    operation: str = "cell_execution_failed",
) -> None:
    try:
        raise _BenchmarkWorkerError(
            f"Benchmark worker operation failed ({operation}; {type(exc).__name__})"
        ) from None
    except _BenchmarkWorkerError as sanitized:
        sanitized.__context__ = None
        sanitized.__cause__ = None
        from src.lib.observability.runtime import report_runtime_exception

        report_runtime_exception(
            sanitized,
            component="benchmark_worker",
            operation=operation,
            context={"job_id": str(job_id), "cell_id": str(cell_id)},
        )
    logger.error(
        "Benchmark worker operation failed: operation=%s error_type=%s",
        operation,
        type(exc).__name__,
        exc_info=False,
        extra={"sentry_skip_event": True},
    )


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _bounded_failure(category: str, exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, BenchmarkDocumentError):
        return {"category": category, "retryable": False, "detail": str(exc),
                "reason": exc.code, "file_index": exc.file_index}
    if isinstance(exc, BenchmarkInvocationBudgetExceeded):
        return {"category": "invocation_budget_exhausted", "retryable": False,
                "detail": str(exc), "limit": exc.limit, "admitted": exc.admitted}
    if isinstance(exc, StaleBenchmarkRouteError):
        bounded_slot, detail = exc.bounded_slot_and_detail(
            get_benchmark_max_failure_detail_chars()
        )
        failure: dict[str, Any] = {
            "category": category,
            "retryable": False,
            "requires_fresh_plan": True,
            "detail": detail,
            "slot": bounded_slot,
            "provider": exc.provider,
            "model": exc.model,
        }
        if exc.replacement_model is not None:
            failure["replacement_model"] = exc.replacement_model
        if exc.reasoning_effort is not None:
            failure["reasoning_effort"] = exc.reasoning_effort
        return failure
    return {
        "category": category,
        "retryable": False,
        "detail": type(exc).__name__,
    }


class _DurableStageObserver:
    def __init__(self, *, cell: BenchmarkCell, lease_owner: UUID, session_factory: Callable[..., Any]) -> None:
        self.cell_id = cell.id
        self.attempt = cell.attempt_count
        self.lease_owner = lease_owner
        self.session_factory = session_factory
        self.failure: Exception | None = None

    def raise_if_failed(self) -> None:
        if self.failure is not None:
            raise self.failure

    def _write(self, stage: StageStart | StageFinish, *, starting: bool) -> None:
        self.raise_if_failed()
        try:
            with self.session_factory() as session:
                repository = BenchmarkRepository(session)
                if starting:
                    assert isinstance(stage, StageStart)
                    repository.append_stage(cell_id=self.cell_id, lease_owner=self.lease_owner,
                                            attempt=self.attempt, stage=stage)
                else:
                    assert isinstance(stage, StageFinish)
                    repository.finish_stage(cell_id=self.cell_id, lease_owner=self.lease_owner,
                                            attempt=self.attempt, stage=stage)
                session.commit()
        except Exception as exc:
            # Normal validators may convert runtime errors into unresolved output.
            # A failed durable checkpoint must still invalidate the whole trial.
            self.failure = exc
            raise

    def started(self, stage: StageStart) -> None:
        self._write(stage, starting=True)

    def completed(self, stage: StageFinish) -> None:
        self._write(stage, starting=False)


class _DurableInvocationObserver:
    def __init__(
        self,
        *,
        cell: BenchmarkCell,
        lease_owner: UUID,
        session_factory: Callable[..., Any] = SessionLocal,
    ) -> None:
        self.cell_id = cell.id
        self.job_id = cell.job_id
        self.attempt = cell.attempt_count
        self.input_digest = cell.input_digest
        self.lease_owner = lease_owner
        self.session_factory = session_factory
        self.invocation_ids: dict[int, UUID] = {}

    def started(self, pending: PendingProviderInvocation) -> None:
        # Provider instrumentation uses a monotonic clock for latency; the
        # durable checkpoint needs an independent wall-clock timestamp.
        started_at = _utcnow()
        request_digest = canonical_digest(
            {
                "cell_id": str(self.cell_id),
                "input_digest": self.input_digest,
                "route_slot": pending.route_slot,
                "requested_provider": pending.requested_provider,
                "requested_model": pending.requested_model,
                "reasoning_effort": pending.reasoning_effort,
                "sequence": pending.sequence,
            }
        )
        if pending.route_slot is None:
            raise ValueError("benchmark provider invocation has no frozen route slot")
        with self.session_factory() as session:
            repository = BenchmarkRepository(session)
            if repository.cancellation_requested(
                job_id=self.job_id,
                lease_owner=self.lease_owner,
                now=started_at,
            ):
                raise BenchmarkCancellationRequestedError(
                    "benchmark cancellation was requested before provider dispatch"
                )
            invocation = repository.append_invocation(
                cell_id=self.cell_id,
                lease_owner=self.lease_owner,
                ordinal=pending.sequence - 1,
                attempt=self.attempt,
                route_slot=pending.route_slot,
                request_digest=request_digest,
                requested_provider=pending.requested_provider,
                requested_model=pending.requested_model,
                reasoning_effort=pending.reasoning_effort,
                sequence=pending.sequence,
                started_at=started_at,
                stage_execution_id=UUID(pending.stage_execution_id) if pending.stage_execution_id is not None else None,
                parent_invocation_sequence=pending.parent_invocation_sequence,
                model_request_id=UUID(pending.model_request_id) if pending.model_request_id is not None else None,
            )
            session.commit()
            self.invocation_ids[pending.sequence] = invocation.id

    def completed(
        self, pending: PendingProviderInvocation, record: ProviderUsageRecord
    ) -> None:
        invocation_id = self.invocation_ids[pending.sequence]
        completed_at = _utcnow()
        billed = record.billed_cost
        succeeded = record.status == "completed"
        failure = (
            None
            if succeeded
            else {
                "category": "provider_error",
                "retryable": False,
                "detail": record.failure_detail,
            }
        )
        with self.session_factory() as session:
            BenchmarkRepository(session).finish_invocation(
                invocation_id=invocation_id,
                lease_owner=self.lease_owner,
                status=(
                    BenchmarkInvocationStatus.SUCCEEDED
                    if succeeded
                    else BenchmarkInvocationStatus.FAILED
                ),
                completed_at=completed_at,
                response_digest=(
                    canonical_digest(provider_usage_metadata(record))
                    if succeeded
                    else None
                ),
                actual_provider=record.actual_provider,
                actual_model=record.actual_model,
                routing_attempt=record.routing_attempt,
                latency_ms=record.latency_ms,
                usage=record.accounting_usage,
                charge=RecordedCharge(billed.amount, billed.unit, billed.source) if billed is not None else None,
                failure=failure,
            )
            session.commit()


class BenchmarkWorker:
    """Process one leased job at a time while isolating every cell outcome."""

    def __init__(
        self,
        *,
        worker_id: UUID | None = None,
        session_factory: Callable[..., Any] = SessionLocal,
        agent_executor: Callable[..., Any] = execute_resolved_agent_cell,
        flow_executor: Callable[..., Any] = execute_resolved_flow_cell,
    ) -> None:
        self.worker_id = worker_id or uuid4()
        self.session_factory = session_factory
        self.agent_executor = agent_executor
        self.flow_executor = flow_executor
        self.lease_seconds = get_benchmark_worker_lease_seconds()
        self.heartbeat_seconds = get_benchmark_worker_heartbeat_seconds()
        self.cell_timeout_seconds = get_benchmark_cell_timeout_seconds()

    def recover_expired(self) -> tuple[UUID, ...]:
        with self.session_factory() as session:
            recovered = BenchmarkRepository(session).recover_expired_cells()
            session.commit()
            return recovered

    def _claim_job(self) -> UUID | None:
        now = _utcnow()
        with self.session_factory() as session:
            job = BenchmarkRepository(session).claim_next_job(
                lease_owner=self.worker_id,
                lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                now=now,
            )
            session.commit()
            return job.id if job is not None else None

    def _claim_cell(self, job_id: UUID) -> UUID | None:
        now = _utcnow()
        with self.session_factory() as session:
            cell = BenchmarkRepository(session).claim_next_cell(
                job_id=job_id,
                lease_owner=self.worker_id,
                lease_expires_at=now + timedelta(seconds=self.lease_seconds),
                now=now,
            )
            session.commit()
            return cell.id if cell is not None else None

    def _load_cell(self, cell_id: UUID) -> tuple[BenchmarkCell, ResolvedBenchmarkCell]:
        with self.session_factory() as session:
            cell = session.get(BenchmarkCell, cell_id)
            if cell is None:
                raise LookupError("benchmark cell not found")
            job = session.get(BenchmarkJob, cell.job_id)
            if job is None:
                raise LookupError("benchmark job not found")
            # Historical jobs have no recoverable human execution identity.
            # Never substitute service ownership or document contents for it.
            BenchmarkCuratorContext.model_validate_json(json.dumps(job.curator_context))
            plan = ResolvedBenchmarkPlan.model_validate_json(json.dumps(job.resolved_plan))
            planned = next((item for item in plan.cells if item.cell_id == cell.cell_key), None)
            if planned is None:
                raise ValueError("benchmark cell is absent from its frozen plan")
            if cell.target_kind == "agent" and not (planned.user_query or "").strip():
                raise ValueError("agent benchmark execution requires an explicit curator query")
            if (planned.target.kind == "agent" and planned.target.id.startswith("ca_")
                    and f"agent:{planned.target.id}" not in planned.source_execution_receipts):
                raise ValueError("custom benchmark cell has no frozen source revision")
            if (planned.target.kind != cell.target_kind or planned.target.id != cell.target_id
                    or {slot: route.model_dump(mode="json") for slot, route in planned.routes.items()} != cell.routes
                    or (planned.case_id, planned.configuration_id, planned.repetition) != (
                        cell.case_id, cell.configuration_id, cell.repetition)
                    or planned.input.model_dump(mode="json") != {
                        "resolver": cell.input_resolver, "reference": cell.input_reference,
                        "version": cell.input_version, "digest": cell.input_digest,
                    }):
                raise ValueError("benchmark cell differs from its frozen plan")
            session.expunge(cell)
            return cell, planned

    async def _run_authorized_cell(
        self, executor: Callable[..., Any], resolved: ResolvedBenchmarkCell,
        run_id: str, cell: BenchmarkCell,
    ) -> Any:
        started_at = _utcnow()
        clock_start = monotonic()
        await asyncio.to_thread(self._start_pipeline, cell.id, cell.attempt_count, started_at)
        cancelled = False
        try:
            return await self._execute_authorized_target(executor, resolved, run_id, cell)
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            # wait_for waits for cancellation to unwind. Starting another SQL
            # wait here would prevent timeout terminalization indefinitely.
            # Leave incomplete timing unknown; terminalization owns interruption.
            if not cancelled:
                completed_at = _utcnow()
                elapsed_ms = max(0, round((monotonic() - clock_start) * 1000))
                await asyncio.to_thread(
                    self._finish_pipeline, cell.id, cell.attempt_count, completed_at, elapsed_ms,
                )

    def _start_pipeline(self, cell_id: UUID, attempt: int, started_at: datetime) -> None:
        with self.session_factory() as session:
            BenchmarkRepository(session).start_pipeline(
                cell_id=cell_id, lease_owner=self.worker_id, attempt=attempt,
                started_at=started_at,
            )
            session.commit()

    def _finish_pipeline(self, cell_id: UUID, attempt: int, completed_at: datetime,
                         elapsed_ms: int) -> None:
        with self.session_factory() as session:
            BenchmarkRepository(session).finish_pipeline(
                cell_id=cell_id, lease_owner=self.worker_id, attempt=attempt,
                completed_at=completed_at, elapsed_ms=elapsed_ms,
            )
            session.commit()

    async def _execute_authorized_target(
        self, executor: Callable[..., Any], resolved: ResolvedBenchmarkCell,
        run_id: str, cell: BenchmarkCell,
    ) -> Any:
        prepared, curator = await prepare_job_document(
            job_id=cell.job_id, snapshot_id=cell.input_snapshot_id,
            lease_owner=self.worker_id, session_factory=self.session_factory,
        )
        # Preparation may take time. Recheck current authorization immediately
        # before the target, including when a prepared copy was reused.
        await authorize_benchmark_curator(curator, session_factory=self.session_factory)
        # Only durable, server-captured context supplies execution authorization.
        # Frozen document bytes cannot select a user or grant groups.
        runtime_input = {
            "user_id": curator.subject,
            "db_user_id": curator.db_user_id,
            "active_groups": list(curator.active_groups),
            "document_id": str(prepared.document_id),
            "document_name": f"benchmark-{prepared.document_id}",
            "user_query": resolved.user_query or "",
            "messages": [{"role": "user", "content": resolved.user_query}] if resolved.user_query else [],
        }
        observer = _DurableInvocationObserver(
            cell=cell, lease_owner=self.worker_id, session_factory=self.session_factory,
        )
        stages = _DurableStageObserver(
            cell=cell, lease_owner=self.worker_id, session_factory=self.session_factory,
        )
        from src.lib.context import agent_request_scope

        scope = resolve_benchmark_reading_scope(resolved.reading_scope, prepared)
        with reading_scope(scope), agent_request_scope(
            user_id=curator.subject, session_id=run_id, trace_id=run_id,
        ), observe_provider_invocations(observer), observe_stages(stages):
            outcome = await executor(resolved, runtime_input, run_id)
            stages.raise_if_failed()
            return outcome

    async def _heartbeat(self, job_id: UUID, cell_id: UUID, stopped: asyncio.Event) -> None:
        while not stopped.is_set():
            try:
                await asyncio.wait_for(stopped.wait(), timeout=self.heartbeat_seconds)
                return
            except TimeoutError:
                pass
            await asyncio.to_thread(self._renew_leases, job_id, cell_id)

    def _renew_leases(self, job_id: UUID, cell_id: UUID) -> None:
        with self.session_factory() as session:
            owned = BenchmarkRepository(session).heartbeat_leases(
                job_id=job_id,
                cell_id=cell_id,
                lease_owner=self.worker_id,
                lease_seconds=self.lease_seconds,
            )
            if not owned:
                session.rollback()
                raise BenchmarkLeaseLostError("benchmark lease heartbeat was fenced")
            session.commit()

    async def _execute_cell(self, cell_id: UUID) -> None:
        cell: BenchmarkCell | None = None
        try:
            cell, resolved = await asyncio.to_thread(self._load_cell, cell_id)
            executor = self.agent_executor if cell.target_kind == "agent" else self.flow_executor
            outcome = await self._run_with_heartbeat(executor, resolved, cell)
            if any(invocation.status == "failed" for invocation in outcome.invocations):
                raise RuntimeError("benchmark cell has a failed provider invocation")
            if not isinstance(outcome.output, dict):
                raise ValueError("benchmark target result must be a JSON object envelope")
            await asyncio.to_thread(self._finish_successful_cell, cell, outcome)
        except BenchmarkLeaseLostError:
            raise
        except BenchmarkCancellationRequestedError:
            if cell is None:
                raise
            await asyncio.to_thread(self._finish_cancelled_cell, cell)
        except Exception as exc:
            await asyncio.to_thread(self._finish_failed_cell, cell_id, cell, exc)

    async def _run_with_heartbeat(
        self, executor: Callable[..., Any], resolved: ResolvedBenchmarkCell, cell: BenchmarkCell,
    ) -> Any:
        stopped = asyncio.Event()
        heartbeat = asyncio.create_task(self._heartbeat(cell.job_id, cell.id, stopped))
        try:
            outcome = await asyncio.wait_for(
                self._run_authorized_cell(executor, resolved, str(cell.id), cell),
                timeout=self.cell_timeout_seconds,
            )
            if heartbeat.done():
                heartbeat.result()
            return outcome
        finally:
            # Stop renewal before terminalization releases the cell lease. An
            # already-running SQL thread may finish, but its cancelled task must
            # not mistake our own terminal update for external lease loss.
            stopped.set()
            if not heartbeat.done():
                heartbeat.cancel()
            with suppress(asyncio.CancelledError):
                await heartbeat

    def _finish_successful_cell(self, cell: BenchmarkCell, outcome: Any) -> None:
        completed_at = _utcnow()
        with self.session_factory() as session:
            repository = BenchmarkRepository(session)
            if repository.cancellation_requested(
                job_id=cell.job_id,
                lease_owner=self.worker_id,
                now=completed_at,
            ):
                repository.finish_cell(
                    cell_id=cell.id,
                    lease_owner=self.worker_id,
                    status=BenchmarkCellStatus.CANCELLED,
                    completed_at=completed_at,
                )
            else:
                repository.finish_cell(
                    cell_id=cell.id,
                    lease_owner=self.worker_id,
                    status=BenchmarkCellStatus.SUCCEEDED,
                    completed_at=completed_at,
                    generated_envelope=outcome.output,
                    result=outcome.model_dump(mode="json"),
                )
            session.commit()

    def _finish_cancelled_cell(self, cell: BenchmarkCell) -> None:
        with self.session_factory() as session:
            BenchmarkRepository(session).finish_cell(
                cell_id=cell.id,
                lease_owner=self.worker_id,
                status=BenchmarkCellStatus.CANCELLED,
                completed_at=_utcnow(),
            )
            session.commit()

    def _finish_failed_cell(
        self, cell_id: UUID, cell: BenchmarkCell | None, exc: Exception,
    ) -> None:
        if cell is None:
            with self.session_factory() as lookup_session:
                cell = lookup_session.get(BenchmarkCell, cell_id)
                if cell is None:
                    raise exc
                lookup_session.expunge(cell)
        category = "timeout" if isinstance(exc, TimeoutError) else "runtime_error"
        if isinstance(exc, (ValueError, LookupError)):
            category = "configuration_error"
        with self.session_factory() as session:
            try:
                BenchmarkRepository(session).finish_cell(
                    cell_id=cell.id,
                    lease_owner=self.worker_id,
                    status=BenchmarkCellStatus.FAILED,
                    completed_at=_utcnow(),
                    failure=_bounded_failure(category, exc),
                )
                session.commit()
            except BenchmarkLeaseLostError:
                session.rollback()
                raise
            except Exception as terminalization_exc:
                session.rollback()
                _report_failure(
                    terminalization_exc,
                    job_id=cell.job_id,
                    cell_id=cell.id,
                    operation="cell_terminalization_failed",
                )
        _report_failure(exc, job_id=cell.job_id, cell_id=cell.id)

    def _finish_or_cancel_job(self, job_id: UUID) -> bool:
        now = _utcnow()
        with self.session_factory() as session:
            repository = BenchmarkRepository(session)
            if repository.cancellation_requested(
                job_id=job_id, lease_owner=self.worker_id, now=now
            ):
                repository.cancel_queued_cells(
                    job_id=job_id, lease_owner=self.worker_id, cancelled_at=now
                )
            job = session.get(BenchmarkJob, job_id)
            if job is None:
                raise LookupError("benchmark job not found")
            if job.queued_cells or job.running_cells:
                session.commit()
                return False
            repository.complete_job(
                job_id=job_id, lease_owner=self.worker_id, completed_at=now
            )
            session.commit()
            return True

    async def run_once(self) -> bool:
        if not (get_benchmark_worker_enabled() and get_benchmark_execution_enabled()):
            return False
        self.recover_expired()
        job_id = self._claim_job()
        if job_id is None:
            return False
        while True:
            try:
                if self._finish_or_cancel_job(job_id):
                    return True
                cell_id = self._claim_cell(job_id)
                if cell_id is None:
                    return False
                await self._execute_cell(cell_id)
            except BenchmarkLeaseLostError:
                return False

    async def run_forever(self) -> None:
        if not (get_benchmark_worker_enabled() and get_benchmark_execution_enabled()):
            logger.info("Benchmark worker is disabled by deployment gates")
            return
        while True:
            worked = await self.run_once()
            if not worked:
                await asyncio.sleep(1)


def initialize_worker_runtime() -> None:
    """Read deployment-local state before starting any worker claim loop.

    Prompt/agent synchronization belongs to deployment setup, not this process.
    The API's prompt cache cannot initialize the standalone worker's cache.
    """
    # The facade enables the SDK's default atexit integration, which flushes
    # events on process exit (including required startup failures).
    try:
        from src.lib.observability.sentry import initialize_sentry_if_configured

        initialize_sentry_if_configured()
    except Exception as exc:
        logger.warning(
            "Benchmark worker Sentry initialization failed (non-fatal): %s",
            type(exc).__name__,
            exc_info=False,
        )

    from src.lib.config.groups_loader import load_groups
    from src.lib.openai_agents.config import get_model_retry_backoff
    from src.lib.prompts.cache import initialize as initialize_prompt_cache

    get_model_retry_backoff()
    failure_type = None
    try:
        with SessionLocal() as session:
            initialize_prompt_cache(session)
        load_groups()
    except Exception as exc:
        failure_type = type(exc).__name__
    if failure_type is not None:
        # Database exceptions may contain SQL parameters or connection details.
        # Raise outside the handler so the raw exception is not retained.
        raise _BenchmarkWorkerError(
            f"Benchmark worker startup failed ({failure_type})"
        )

    # Refuse a search index engine other than the pinned one at start, not per
    # job: a missing WEAVIATE_EXPECTED_VERSION raises RuntimeError and a different
    # engine raises WeaviateEngineVersionMismatch, so the worker exits.
    from src.lib.openai_agents.config import get_weaviate_expected_version
    from src.lib.weaviate_client.connection import get_connection

    get_weaviate_expected_version()
    get_connection()

    from src.lib.runtime_entrypoint import (
        maybe_prepare_package_tool_environments_on_start,
    )

    maybe_prepare_package_tool_environments_on_start()

    try:
        from src.lib.openai_agents.langfuse_client import (
            initialize_langfuse,
            is_langfuse_configured,
        )

        if is_langfuse_configured():
            # The client reports configured failures before returning None.
            initialize_langfuse()
        else:
            logger.info("Langfuse not configured - benchmark worker tracing disabled")
    except Exception as exc:
        report_langfuse_failure("initialization_failed", exc)


def shutdown_worker_runtime() -> None:
    """Best-effort export of pending tracing after worker tasks have stopped."""
    try:
        from src.lib.openai_agents.langfuse_client import flush_langfuse

        flush_langfuse()
    except Exception as exc:
        report_langfuse_failure("flush_failed", exc)


async def _run_claim_loops() -> None:
    tasks: list[asyncio.Task[None]] = []
    try:
        workers = [BenchmarkWorker() for _ in range(get_benchmark_worker_concurrency())]
        tasks = [asyncio.create_task(worker.run_forever()) for worker in workers]
        await asyncio.gather(*tasks)
    finally:
        # Stop sibling loops before flushing, including on cancellation/failure.
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _main() -> None:
    if not (get_benchmark_worker_enabled() and get_benchmark_execution_enabled()):
        logger.info("Benchmark worker is disabled by deployment gates")
        return
    initialize_worker_runtime()
    try:
        start_text_cleanup()
        try:
            await _run_claim_loops()
        finally:
            await asyncio.to_thread(shutdown_text_cleanup)
    finally:
        shutdown_worker_runtime()


async def _run_until_terminated() -> None:
    """Let container shutdown cancel claim loops and drain the clean-up executor."""
    loop = asyncio.get_running_loop()
    worker = asyncio.create_task(_main())
    stopping = False

    def terminate() -> None:
        nonlocal stopping
        if not stopping:
            stopping = True
            worker.cancel()

    loop.add_signal_handler(signal.SIGTERM, terminate)
    try:
        await worker
    except asyncio.CancelledError:
        if not stopping:
            raise
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(_run_until_terminated())


if __name__ == "__main__":
    main()
