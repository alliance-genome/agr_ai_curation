"""Unified per-paper wall-clock and estimated USD safety budget.

Enforced centrally at ``MeasuredModel`` admission across Chat turns,
single-paper Flows, and individual Batch papers. Benchmark cell execution
keeps its own separate provider invocation budget and is not gated here.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import threading
import time
from typing import Any, Literal, ParamSpec, TypeVar

from src.lib.cost_ledger.facts import TokenUsage
from src.lib.observability.runtime import report_runtime_exception, sanitized_runtime_error

logger = logging.getLogger(__name__)

PaperRunLimitType = Literal["wall_clock", "cost_usd"]
_UNSET = object()

_PRICING_SNAPSHOT_CACHE_LOCK = threading.Lock()
_PRICING_SNAPSHOT_CACHE: dict[str, dict[str, Any]] = {}
_SENTRY_FALLBACK_LOCK = threading.Lock()


def matching_definition(*args: Any, **kwargs: Any) -> Any:
    """Lazily import ``agr_cost_pricing.matching_definition`` on first pricing use."""
    from agr_cost_pricing import matching_definition as _matching_definition

    return _matching_definition(*args, **kwargs)


def load_snapshot(*args: Any, **kwargs: Any) -> Any:
    """Lazily import ``src.lib.cost_ledger.pricing.load_snapshot`` on first pricing use."""
    from src.lib.cost_ledger.pricing import load_snapshot as _load_snapshot

    return _load_snapshot(*args, **kwargs)


def value_usage(*args: Any, **kwargs: Any) -> Any:
    """Lazily import ``src.lib.cost_ledger.pricing.value_usage`` on first pricing use."""
    from src.lib.cost_ledger.pricing import value_usage as _value_usage

    return _value_usage(*args, **kwargs)


def clear_pricing_snapshot_cache() -> None:
    """Clear the in-process immutable pricing snapshot cache (for tests)."""
    with _PRICING_SNAPSHOT_CACHE_LOCK:
        _PRICING_SNAPSHOT_CACHE.clear()


def _format_duration_human(seconds: float) -> str:
    """Format a wall-clock duration in plain English without internals."""
    if seconds >= 60.0:
        minutes = seconds / 60.0
        if abs(minutes - round(minutes)) < 1e-6:
            whole = int(round(minutes))
            return "1 minute" if whole == 1 else f"{whole} minutes"
        return f"{minutes:.1f} minutes"
    if abs(seconds - round(seconds)) < 1e-6:
        whole = int(round(seconds))
        return "1 second" if whole == 1 else f"{whole} seconds"
    return f"{seconds:.1f} seconds"


def _format_curator_message(
    *,
    limit_type: PaperRunLimitType,
    limit: float,
    observed: float,
) -> str:
    """Build a deterministic, content-free plain-English curator notice."""
    if limit_type == "wall_clock":
        return (
            f"This paper run stopped because it reached the "
            f"{_format_duration_human(limit)} safety time limit "
            f"({_format_duration_human(observed)} elapsed). "
            "Any results already saved earlier in the run were preserved. "
            "Review the saved work before starting a new run."
        )
    return (
        f"This paper run stopped because it reached the ${limit:.2f} USD "
        f"safety cost limit (estimated ${observed:.2f} USD spent). "
        "Any results already saved earlier in the run were preserved. "
        "Review the saved work before starting a new run."
    )


class PaperRunBudgetPricingSnapshotError(RuntimeError):
    """Raised when a configured COST_PRICING_SNAPSHOT_ID cannot be loaded."""


class PaperRunBudgetExceededError(RuntimeError):
    """Terminal per-paper safety limit failure; contains no curator content."""

    _ai_curation_paper_run_budget_exceeded: bool = True

    def __init__(
        self,
        *,
        limit_type: PaperRunLimitType,
        limit: float,
        observed: float,
        run_kind: str | None = None,
        spent_usd: float | None = None,
        elapsed_seconds: float | None = None,
    ) -> None:
        self.limit_type: PaperRunLimitType = limit_type
        self.limit: float = float(limit)
        self.observed: float = float(observed)
        self.run_kind: str | None = run_kind
        self.spent_usd: float | None = (
            float(spent_usd) if spent_usd is not None else None
        )
        self.elapsed_seconds: float | None = (
            float(elapsed_seconds) if elapsed_seconds is not None else None
        )
        self.curator_message: str = _format_curator_message(
            limit_type=limit_type,
            limit=self.limit,
            observed=self.observed,
        )
        super().__init__(self.curator_message)


def _sanitized_budget_exception(
    exc: PaperRunBudgetExceededError,
) -> PaperRunBudgetExceededError:
    """Build a traceback-clean copy with no chained cause/context for Sentry."""
    try:
        raise PaperRunBudgetExceededError(
            limit_type=exc.limit_type,
            limit=exc.limit,
            observed=exc.observed,
            run_kind=exc.run_kind,
            spent_usd=exc.spent_usd,
            elapsed_seconds=exc.elapsed_seconds,
        ) from None
    except PaperRunBudgetExceededError as sanitized:
        sanitized.__cause__ = None
        sanitized.__context__ = None
        return sanitized


def _get_cached_pricing_snapshot(snapshot_id: str) -> dict[str, Any] | None:
    with _PRICING_SNAPSHOT_CACHE_LOCK:
        return _PRICING_SNAPSHOT_CACHE.get(snapshot_id)


def _load_configured_pricing_snapshot() -> tuple[dict[str, Any] | None, str | None]:
    """Load and cache the configured content-addressed pricing snapshot.

    Unconfigured ``COST_PRICING_SNAPSHOT_ID`` returns ``(None, reason)`` so the
    run logs one warning and continues with wall-clock enforcement. When an ID
    IS configured, load/DB/integrity failures raise a sanitized
    ``PaperRunBudgetPricingSnapshotError`` instead of silently disabling the
    USD safety limit.
    """
    from src.lib.openai_agents.config import get_cost_pricing_snapshot_id

    snapshot_id = get_cost_pricing_snapshot_id()
    if not snapshot_id:
        return None, "no_pricing_snapshot_configured"

    cached = _get_cached_pricing_snapshot(snapshot_id)
    if cached is not None:
        return cached, None

    try:
        from src.models.sql.database import SessionLocal

        with SessionLocal() as db:
            snapshot = load_snapshot(db, snapshot_id)
    except Exception as exc:
        raise PaperRunBudgetPricingSnapshotError(
            f"Configured pricing snapshot could not be loaded ({type(exc).__name__})."
        ) from None

    if snapshot is None:
        raise PaperRunBudgetPricingSnapshotError(
            "Configured pricing snapshot was not found."
        )

    with _PRICING_SNAPSHOT_CACHE_LOCK:
        _PRICING_SNAPSHOT_CACHE[snapshot_id] = snapshot
    return snapshot, None


def is_benchmark_provider_budget_active() -> bool:
    """Return True when the current context belongs to a benchmark cell run."""
    from src.lib.openai_agents.provider_usage import (
        has_provider_invocation_observer,
        is_provider_usage_capture_active,
    )

    return has_provider_invocation_observer() or is_provider_usage_capture_active()


def _emit_sanitized_sentry_event(
    exc: PaperRunBudgetExceededError,
    *,
    run_kind: str,
    metrics: Mapping[str, Any],
) -> bool:
    """Emit one sanitized, request-free Sentry event outside any budget lock."""
    sanitized_exc = _sanitized_budget_exception(exc)
    context: dict[str, Any] = {
        "limit_type": exc.limit_type,
        "limit": exc.limit,
        "observed": round(exc.observed, 6),
        "elapsed_seconds": (
            round(exc.elapsed_seconds, 3)
            if exc.elapsed_seconds is not None
            else None
        ),
        "spent_usd": (
            round(exc.spent_usd, 6) if exc.spent_usd is not None else None
        ),
        "run_kind": run_kind,
        **metrics,
    }
    captured = report_runtime_exception(
        sanitized_exc,
        component="paper_run_budget",
        operation="paper_run_budget_exceeded",
        tags={
            "failure_category": "paper_run_budget_exceeded",
            "budget_limit_type": exc.limit_type,
            "run_kind": run_kind,
        },
        context=context,
        fingerprint=["paper_run_budget_exceeded", exc.limit_type],
        include_request=False,
    )
    setattr(exc, "_ai_curation_sentry_captured", True)
    logger.warning(
        "Paper run safety limit exceeded limit_type=%s observed=%.4f limit=%.4f run_kind=%s",
        exc.limit_type,
        exc.observed,
        exc.limit,
        run_kind,
        extra={"sentry_skip_event": True},
    )
    return captured


def report_paper_run_budget_exceeded(
    exc: PaperRunBudgetExceededError,
    *,
    budget: "PaperRunBudget | None" = None,
    run_kind: str | None = None,
) -> bool:
    """Capture one sanitized, request-free Sentry event for a budget stop."""
    resolved_run_kind = run_kind or exc.run_kind
    metrics: dict[str, Any] = {}
    if budget is not None:
        with budget._lock:
            if budget._sentry_reported or getattr(exc, "_ai_curation_sentry_captured", False):
                setattr(exc, "_ai_curation_sentry_captured", True)
                return False
            budget._sentry_reported = True
            setattr(exc, "_ai_curation_sentry_captured", True)
            resolved_run_kind = resolved_run_kind or budget.run_kind
            metrics = budget._sentry_metrics_locked()
    else:
        with _SENTRY_FALLBACK_LOCK:
            if getattr(exc, "_ai_curation_sentry_captured", False):
                return False
            setattr(exc, "_ai_curation_sentry_captured", True)

    return _emit_sanitized_sentry_event(
        exc,
        run_kind=resolved_run_kind or "unknown",
        metrics=metrics,
    )


def _catalog_priced_bucket_keys(
    snapshot: Mapping[str, Any],
    *,
    provider: str | None,
    model: str | None,
    timestamp: datetime,
) -> set[str] | None:
    """Return all usage-type price keys defined across tiers for the matched model."""
    if not provider or not model:
        return None
    definitions = (snapshot.get("providers") or {}).get(provider, [])
    if not definitions:
        return None
    try:
        definition = matching_definition(definitions, model, timestamp.isoformat())
    except ValueError:
        return None
    if definition is None:
        return None
    priced_keys: set[str] = set()
    tiers = definition.get("pricingTiers") or definition.get("pricing_tiers") or []
    if tiers:
        for tier in tiers:
            prices = tier.get("prices") or {}
            for key, value in prices.items():
                if value is not None:
                    priced_keys.add(str(key))
    else:
        prices = definition.get("prices") or {}
        for key, value in prices.items():
            if value is not None:
                priced_keys.add(str(key))
        if definition.get("inputPrice") is not None:
            priced_keys.add("input")
        if definition.get("outputPrice") is not None:
            priced_keys.add("output")
    return priced_keys


class PaperRunBudget:
    """Thread-safe shared wall-clock and USD cost budget for one paper run."""

    def __init__(
        self,
        *,
        max_wall_seconds: float | None,
        max_cost_usd: Decimal | float | None,
        run_kind: str = "chat",
        pricing_snapshot: dict[str, Any] | None = None,
        pricing_load_reason: str | None = None,
        clock: Callable[[], float] = time.monotonic,
        arm_wall_timer: bool | None = None,
    ) -> None:
        self.max_wall_seconds: float | None = (
            float(max_wall_seconds) if max_wall_seconds is not None else None
        )
        self.max_cost_usd: Decimal | None = (
            Decimal(str(max_cost_usd)) if max_cost_usd is not None else None
        )
        self.run_kind: str = run_kind
        self._clock = clock
        self._arm_wall_timer: bool = (
            (clock is time.monotonic) if arm_wall_timer is None else bool(arm_wall_timer)
        )
        self.started_at: float = clock()
        self.pricing_snapshot: dict[str, Any] | None = pricing_snapshot
        self._lock = threading.Lock()
        self._spent_usd: Decimal = Decimal("0")
        self._model_calls_recorded: int = 0
        self._unpriced_calls: int = 0
        self._recorded_request_ids: set[str] = set()
        self._warned_missing_pricing: bool = False
        self._unpriced_usage_reported = False
        self._exceeded: PaperRunBudgetExceededError | None = None
        self._sentry_reported: bool = False
        self._task_refcounts: dict[asyncio.Task[Any], int] = {}
        self._sync_callbacks: set[Callable[[], None]] = set()
        self._wall_timer: threading.Timer | None = None
        self._closed: bool = False

        if self.max_cost_usd is not None and self.pricing_snapshot is None:
            self._warn_pricing_unavailable_locked(
                pricing_load_reason or "no_pricing_snapshot"
            )

    @classmethod
    def from_env(
        cls,
        *,
        run_kind: str = "chat",
        pricing_snapshot: Any = _UNSET,
        clock: Callable[[], float] = time.monotonic,
    ) -> "PaperRunBudget":
        from src.lib.openai_agents.config import (
            get_paper_run_max_cost_usd,
            get_paper_run_max_wall_seconds,
        )

        max_wall_seconds = get_paper_run_max_wall_seconds()
        max_cost_usd = get_paper_run_max_cost_usd()
        resolved_snapshot: dict[str, Any] | None = None
        load_reason: str | None = None
        if max_cost_usd is not None:
            if pricing_snapshot is _UNSET:
                resolved_snapshot, load_reason = _load_configured_pricing_snapshot()
            else:
                resolved_snapshot = pricing_snapshot
                if resolved_snapshot is None:
                    load_reason = "no_pricing_snapshot"
        return cls(
            max_wall_seconds=max_wall_seconds,
            max_cost_usd=max_cost_usd,
            run_kind=run_kind,
            pricing_snapshot=resolved_snapshot,
            pricing_load_reason=load_reason,
            clock=clock,
        )

    @classmethod
    async def from_env_async(
        cls,
        *,
        run_kind: str = "chat",
        pricing_snapshot: Any = _UNSET,
        clock: Callable[[], float] = time.monotonic,
    ) -> "PaperRunBudget":
        """Build a paper budget without blocking the event loop on cold snapshot DB reads."""
        from src.lib.openai_agents.config import (
            get_cost_pricing_snapshot_id,
            get_paper_run_max_cost_usd,
            get_paper_run_max_wall_seconds,
        )

        max_wall_seconds = get_paper_run_max_wall_seconds()
        max_cost_usd = get_paper_run_max_cost_usd()
        resolved_snapshot: dict[str, Any] | None = None
        load_reason: str | None = None
        if max_cost_usd is not None:
            if pricing_snapshot is _UNSET:
                snapshot_id = get_cost_pricing_snapshot_id()
                if not snapshot_id:
                    resolved_snapshot, load_reason = None, "no_pricing_snapshot_configured"
                else:
                    cached = _get_cached_pricing_snapshot(snapshot_id)
                    if cached is not None:
                        resolved_snapshot, load_reason = cached, None
                    else:
                        resolved_snapshot, load_reason = await asyncio.to_thread(
                            _load_configured_pricing_snapshot
                        )
            else:
                resolved_snapshot = pricing_snapshot
                if resolved_snapshot is None:
                    load_reason = "no_pricing_snapshot"
        return cls(
            max_wall_seconds=max_wall_seconds,
            max_cost_usd=max_cost_usd,
            run_kind=run_kind,
            pricing_snapshot=resolved_snapshot,
            pricing_load_reason=load_reason,
            clock=clock,
        )

    def _sentry_metrics_locked(self) -> dict[str, Any]:
        return {
            "model_calls_recorded": self._model_calls_recorded,
            "unpriced_calls": self._unpriced_calls,
            "max_wall_seconds": self.max_wall_seconds,
            "max_cost_usd": (
                float(self.max_cost_usd) if self.max_cost_usd is not None else None
            ),
        }

    def start_wall_timer(self) -> None:
        """Arm the active paper-wide wall-clock deadline timer if enabled."""
        if not self._arm_wall_timer or self.max_wall_seconds is None:
            return
        with self._lock:
            if self._closed or self._exceeded is not None or self._wall_timer is not None:
                return
            remaining = max(0.0, self.max_wall_seconds - self.elapsed_seconds)
            timer = threading.Timer(remaining, self._on_wall_timer_expired)
            timer.daemon = True
            self._wall_timer = timer
        timer.start()

    def _on_wall_timer_expired(self) -> None:
        with self._lock:
            if self._closed or self._exceeded is not None:
                return
        self.trip_wall_clock_if_expired()

    def close(self) -> None:
        """Stop the active wall-clock timer when the paper scope finishes."""
        with self._lock:
            self._closed = True
            timer = self._wall_timer
            self._wall_timer = None
        if timer is not None:
            timer.cancel()

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, self._clock() - self.started_at)

    @property
    def spent_usd(self) -> Decimal:
        with self._lock:
            return self._spent_usd

    @property
    def is_exceeded(self) -> bool:
        with self._lock:
            return self._exceeded is not None

    @property
    def exceeded_error(self) -> PaperRunBudgetExceededError | None:
        with self._lock:
            return self._exceeded

    def remaining_wall_seconds(self) -> float | None:
        if self.max_wall_seconds is None:
            return None
        return max(0.0, self.max_wall_seconds - self.elapsed_seconds)

    def _warn_pricing_unavailable_locked(
        self,
        reason: str,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        if self._warned_missing_pricing:
            return
        self._warned_missing_pricing = True
        logger.warning(
            "Paper run USD cost estimation unavailable (reason=%s provider=%s model=%s run_kind=%s); "
            "continuing with wall-clock safety limit active",
            reason,
            provider or "unknown",
            model or "unknown",
            self.run_kind,
            extra={"sentry_skip_event": True},
        )

    @contextmanager
    def track_current_task(self) -> Iterator[None]:
        """Track the active asyncio task with refcounting so nested scopes stay tracked."""
        task = asyncio.current_task()
        if task is None:
            yield
            return
        with self._lock:
            if self._exceeded is not None:
                raise self._exceeded
            self._task_refcounts[task] = self._task_refcounts.get(task, 0) + 1
        try:
            yield
        except asyncio.CancelledError:
            with self._lock:
                exceeded = self._exceeded
            if exceeded is not None:
                raise exceeded from None
            raise
        finally:
            with self._lock:
                remaining = self._task_refcounts.get(task, 0) - 1
                if remaining <= 0:
                    self._task_refcounts.pop(task, None)
                else:
                    self._task_refcounts[task] = remaining

    def register_sync_cancel_callback(self, callback: Callable[[], None]) -> bool:
        """Register a synchronous wakeup/cancel callback; returns False if already tripped."""
        with self._lock:
            if self._exceeded is not None:
                return False
            self._sync_callbacks.add(callback)
            return True

    def unregister_sync_cancel_callback(self, callback: Callable[[], None]) -> None:
        with self._lock:
            self._sync_callbacks.discard(callback)

    def _cancel_siblings_and_report(
        self,
        exc: PaperRunBudgetExceededError,
        tasks: list[asyncio.Task[Any]],
        callbacks: list[Callable[[], None]],
        *,
        exclude_task: asyncio.Task[Any] | None,
        should_report_sentry: bool,
        sentry_metrics: Mapping[str, Any],
    ) -> None:
        try:
            current_task = asyncio.current_task()
        except RuntimeError:
            current_task = None

        for task in tasks:
            if task is current_task or task is exclude_task or task.done():
                continue
            try:
                loop = task.get_loop()
                if not loop.is_closed():
                    loop.call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass

        for callback in callbacks:
            try:
                callback()
            except Exception:
                logger.warning(
                    "Paper run budget cancel callback failed",
                    extra={"sentry_skip_event": True},
                )

        if should_report_sentry:
            _emit_sanitized_sentry_event(
                exc,
                run_kind=self.run_kind,
                metrics=sentry_metrics,
            )

    def _trip(
        self,
        *,
        limit_type: PaperRunLimitType,
        limit: float,
        observed: float,
        elapsed: float,
        exclude_task: asyncio.Task[Any] | None = None,
    ) -> PaperRunBudgetExceededError | None:
        with self._lock:
            if self._exceeded is not None:
                return self._exceeded
            if self._closed:
                return None
            exc = PaperRunBudgetExceededError(
                limit_type=limit_type,
                limit=limit,
                observed=observed,
                run_kind=self.run_kind,
                spent_usd=float(self._spent_usd),
                elapsed_seconds=elapsed,
            )
            self._exceeded = exc
            should_report_sentry = not self._sentry_reported
            self._sentry_reported = True
            setattr(exc, "_ai_curation_sentry_captured", True)
            sentry_metrics = self._sentry_metrics_locked()
            tasks = list(self._task_refcounts)
            callbacks = list(self._sync_callbacks)
            timer = self._wall_timer
            self._wall_timer = None
        if timer is not None:
            timer.cancel()
        self._cancel_siblings_and_report(
            exc,
            tasks,
            callbacks,
            exclude_task=exclude_task,
            should_report_sentry=should_report_sentry,
            sentry_metrics=sentry_metrics,
        )
        return exc

    def check_before_admit(self) -> None:
        """Gate every outbound model call before it reaches the provider."""
        with self._lock:
            if self._exceeded is not None:
                raise self._exceeded
            if self._closed:
                return
            spent = self._spent_usd

        elapsed = self.elapsed_seconds
        if self.max_wall_seconds is not None and elapsed >= self.max_wall_seconds:
            exc = self._trip(
                limit_type="wall_clock",
                limit=self.max_wall_seconds,
                observed=elapsed,
                elapsed=elapsed,
            )
            if exc is not None:
                raise exc
        if self.max_cost_usd is not None and spent >= self.max_cost_usd:
            exc = self._trip(
                limit_type="cost_usd",
                limit=float(self.max_cost_usd),
                observed=float(spent),
                elapsed=elapsed,
            )
            if exc is not None:
                raise exc

    def check_wall_clock(self) -> None:
        """Raise immediately if exceeded or if live elapsed time crossed max_wall_seconds."""
        with self._lock:
            if self._exceeded is not None:
                raise self._exceeded
            if self._closed:
                return
        if self.max_wall_seconds is not None:
            elapsed = self.elapsed_seconds
            if elapsed >= self.max_wall_seconds:
                exc = self._trip(
                    limit_type="wall_clock",
                    limit=self.max_wall_seconds,
                    observed=elapsed,
                    elapsed=elapsed,
                )
                if exc is not None:
                    raise exc

    def trip_wall_clock_if_expired(self) -> PaperRunBudgetExceededError | None:
        """Trip the wall-clock limit when an in-flight call or timer deadline expires."""
        with self._lock:
            if self._exceeded is not None:
                return self._exceeded
        if self.max_wall_seconds is None:
            return None
        elapsed = max(self.elapsed_seconds, self.max_wall_seconds)
        return self._trip(
            limit_type="wall_clock",
            limit=self.max_wall_seconds,
            observed=elapsed,
            elapsed=elapsed,
        )

    def record_usage(
        self,
        *,
        request_id: str | None,
        provider: str | None,
        model: str | None,
        token_usage: TokenUsage,
        effective_service_tier: str | None = None,
        timestamp: datetime | None = None,
        exclude_task: asyncio.Task[Any] | None = None,
    ) -> None:
        """Accumulate live estimated USD spend from one completed model call."""
        if token_usage.status == "missing":
            return

        with self._lock:
            if request_id is not None and request_id in self._recorded_request_ids:
                return
            max_cost = self.max_cost_usd
            snapshot = self.pricing_snapshot

        if max_cost is None:
            with self._lock:
                if request_id is not None:
                    if request_id in self._recorded_request_ids:
                        return
                    self._recorded_request_ids.add(request_id)
                self._model_calls_recorded += 1
            return

        if snapshot is None:
            with self._lock:
                self._unpriced_calls += 1
                self._warn_pricing_unavailable_locked(
                    "no_pricing_snapshot",
                    provider=provider,
                    model=model,
                )
            return

        effective_timestamp = timestamp or datetime.now(timezone.utc)
        valuation = value_usage(
            token_usage,
            provider=provider,
            model=model,
            timestamp=effective_timestamp,
            snapshot=snapshot,
            effective_service_tier=effective_service_tier,
        )
        if (
            valuation.get("estimate_unavailable_reason")
            in {"missing_usage_type_price", "uncertain_bucket_price_condition"}
            and token_usage.input_tokens is not None
            and token_usage.output_tokens is not None
        ):
            priced_keys = _catalog_priced_bucket_keys(
                snapshot,
                provider=provider,
                model=model,
                timestamp=effective_timestamp,
            )
            if priced_keys is not None and "input" in priced_keys and "output" in priced_keys:
                # Only zero ABSENT (None) optional sub-buckets whose price key does
                # not exist in this model's catalog (e.g., OpenAI omitting cache writes
                # when no input_cache_creation price exists). Never zero a nonzero
                # reported count or a separately priced bucket.
                norm_cache_read = (
                    0
                    if token_usage.cache_read_tokens is None
                    and "input_cached_tokens" not in priced_keys
                    else token_usage.cache_read_tokens
                )
                norm_cache_write = (
                    0
                    if token_usage.cache_write_tokens is None
                    and "input_cache_creation" not in priced_keys
                    else token_usage.cache_write_tokens
                )
                norm_reasoning = (
                    0
                    if token_usage.reasoning_tokens is None
                    and "output_reasoning_tokens" not in priced_keys
                    else token_usage.reasoning_tokens
                )
                if (
                    norm_cache_read != token_usage.cache_read_tokens
                    or norm_cache_write != token_usage.cache_write_tokens
                    or norm_reasoning != token_usage.reasoning_tokens
                ):
                    normalized_usage = TokenUsage(
                        input_tokens=token_usage.input_tokens,
                        output_tokens=token_usage.output_tokens,
                        total_tokens=token_usage.total_tokens,
                        cache_read_tokens=norm_cache_read,
                        cache_write_tokens=norm_cache_write,
                        reasoning_tokens=norm_reasoning,
                    )
                    valuation = value_usage(
                        normalized_usage,
                        provider=provider,
                        model=model,
                        timestamp=effective_timestamp,
                        snapshot=snapshot,
                        effective_service_tier=effective_service_tier,
                    )

        raw_cost = valuation.get("cost")
        parsed_cost: Decimal | None = None
        if raw_cost is not None:
            try:
                candidate = Decimal(str(raw_cost))
                if candidate.is_finite() and candidate >= 0:
                    parsed_cost = candidate
            except (InvalidOperation, ValueError):
                parsed_cost = None

        trip_args: tuple[float, float, float] | None = None
        report_unpriced_usage = False
        with self._lock:
            if request_id is not None and request_id in self._recorded_request_ids:
                return
            if parsed_cost is not None:
                if request_id is not None:
                    self._recorded_request_ids.add(request_id)
                self._model_calls_recorded += 1
                self._spent_usd += parsed_cost
            else:
                self._unpriced_calls += 1
                self._warn_pricing_unavailable_locked(
                    str(valuation.get("estimate_unavailable_reason") or "pricing_unavailable"),
                    provider=provider,
                    model=model,
                )
                if not self._unpriced_usage_reported and any((
                    token_usage.input_tokens,
                    token_usage.output_tokens,
                    token_usage.total_tokens,
                    token_usage.cache_read_tokens,
                    token_usage.cache_write_tokens,
                    token_usage.reasoning_tokens,
                )):
                    self._unpriced_usage_reported = True
                    report_unpriced_usage = True
            if self._exceeded is None and self._spent_usd >= max_cost:
                elapsed = self.elapsed_seconds
                trip_args = (float(max_cost), float(self._spent_usd), elapsed)

        if report_unpriced_usage:
            try:
                report_runtime_exception(
                    sanitized_runtime_error("Configured paper budget could not price reported token usage."),
                    component="paper_run_budget",
                    operation="paper_run_budget_unpriced_usage",
                    tags={"failure_category": "paper_run_budget_unpriced_usage"},
                    fingerprint=["paper_run_budget_unpriced_usage"],
                    include_request=False,
                )
            except Exception:
                logger.warning("Failed to report unpriced paper budget usage", extra={"sentry_skip_event": True})

        if trip_args is not None:
            limit_val, observed_val, elapsed_val = trip_args
            self._trip(
                limit_type="cost_usd",
                limit=limit_val,
                observed=observed_val,
                elapsed=elapsed_val,
                exclude_task=exclude_task,
            )


_active_paper_run_budget: ContextVar[PaperRunBudget | None] = ContextVar(
    "active_paper_run_budget",
    default=None,
)


def current_paper_run_budget() -> PaperRunBudget | None:
    return _active_paper_run_budget.get()


@contextmanager
def paper_run_budget_scope(
    budget: PaperRunBudget | None = None,
    *,
    run_kind: str = "chat",
) -> Iterator[PaperRunBudget | None]:
    """Bind a per-paper safety budget unless a benchmark cell budget owns this run."""
    owns_budget = False
    if budget is None:
        if is_benchmark_provider_budget_active():
            yield None
            return
        existing = _active_paper_run_budget.get()
        if existing is not None:
            yield existing
            return
        budget = PaperRunBudget.from_env(run_kind=run_kind)
        owns_budget = True
        budget.start_wall_timer()
    token = _active_paper_run_budget.set(budget)
    try:
        yield budget
    finally:
        _active_paper_run_budget.reset(token)
        if owns_budget:
            budget.close()


def admit_paper_run_budget() -> None:
    """Enforce the active per-paper budget before sending a provider request."""
    if is_benchmark_provider_budget_active():
        return
    budget = _active_paper_run_budget.get()
    if budget is not None:
        budget.check_before_admit()


def raise_if_paper_run_budget_exceeded() -> None:
    """Re-raise the terminal budget failure if the active paper run tripped or expired."""
    if is_benchmark_provider_budget_active():
        return
    budget = _active_paper_run_budget.get()
    if budget is not None:
        budget.check_wall_clock()


def paper_run_budget_error(
    error: BaseException | None,
) -> PaperRunBudgetExceededError | None:
    """Extract a ``PaperRunBudgetExceededError`` from an explicit chain or budget cancellation.

    Never converts unrelated exceptions (such as persistence/DB errors) into
    a budget failure solely because an ambient budget tripped concurrently.
    """
    seen: set[int] = set()
    current = error
    saw_cancelled = error is None
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, PaperRunBudgetExceededError):
            return current
        if isinstance(current, asyncio.CancelledError):
            saw_cancelled = True
        current = current.__cause__ or current.__context__
    if saw_cancelled and not is_benchmark_provider_budget_active():
        budget = _active_paper_run_budget.get()
        if budget is not None:
            return budget.exceeded_error
    return None


def _token_usage_from_measurement_usage(usage: Mapping[str, Any] | None) -> TokenUsage:
    if not isinstance(usage, Mapping) or usage.get("status") != "reported":
        return TokenUsage()

    def _opt_int(key: str) -> int | None:
        value = usage.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        return value

    return TokenUsage(
        input_tokens=_opt_int("input_tokens"),
        output_tokens=_opt_int("output_tokens"),
        total_tokens=_opt_int("total_tokens"),
        cache_read_tokens=_opt_int("cached_input_tokens"),
        reasoning_tokens=_opt_int("reasoning_output_tokens"),
    )


def record_paper_run_measurement_usage(
    measurement: Mapping[str, Any],
    *,
    raw_usage: Any = None,
    sdk_normalized_usage: bool = False,
    usage: Mapping[str, Any] | None = None,
    exclude_task: asyncio.Task[Any] | None = None,
) -> None:
    """Feed usage from ``MeasuredModel.record_outcome`` into the active paper budget."""
    if is_benchmark_provider_budget_active():
        return
    budget = _active_paper_run_budget.get()
    if budget is None:
        return

    token_usage = TokenUsage()
    if raw_usage is not None:
        from src.lib.openai_agents.provider_usage import _accounting_usage

        try:
            token_usage = _accounting_usage(
                raw_usage,
                sdk_normalized=sdk_normalized_usage,
            )
        except (TypeError, ValueError):
            token_usage = TokenUsage()
    if token_usage.status == "missing" and usage is not None:
        token_usage = _token_usage_from_measurement_usage(usage)

    budget.record_usage(
        request_id=measurement.get("measurement_id"),
        provider=measurement.get("provider"),
        model=measurement.get("model"),
        token_usage=token_usage,
        effective_service_tier=measurement.get("effective_service_tier"),
        exclude_task=exclude_task,
    )


def record_paper_run_provider_usage(record: Any) -> None:
    """Feed usage from ``provider_usage.emit_provider_usage`` into the active paper budget."""
    if is_benchmark_provider_budget_active():
        return
    budget = _active_paper_run_budget.get()
    if budget is None:
        return

    token_usage = getattr(record, "accounting_usage", None)
    if not isinstance(token_usage, TokenUsage):
        token_usage = TokenUsage(
            input_tokens=getattr(record, "input_tokens", None),
            output_tokens=getattr(record, "output_tokens", None),
            total_tokens=getattr(record, "total_tokens", None),
        )
    request_id = getattr(record, "model_request_id", None)
    if not request_id:
        from src.lib.observability.cost_context import current_model_request

        request_id = current_model_request().get("model_request_id")
    if not request_id:
        from src.lib.openai_agents.model_request_measurement import (
            current_provider_measurement_id,
        )

        request_id = current_provider_measurement_id()

    budget.record_usage(
        request_id=request_id,
        provider=getattr(record, "actual_provider", None)
        or getattr(record, "requested_provider", None),
        model=getattr(record, "actual_model", None)
        or getattr(record, "requested_model", None),
        token_usage=token_usage,
    )


def record_paper_run_quick_check_usage(
    *,
    provider: str,
    model: str,
    usage_totals: Mapping[str, Any] | None,
    request_id: str | None = None,
) -> None:
    """Feed shadow quick-check usage into the active paper budget."""
    if is_benchmark_provider_budget_active() or not isinstance(usage_totals, Mapping):
        return
    budget = _active_paper_run_budget.get()
    if budget is None:
        return
    input_tokens = usage_totals.get("input")
    output_tokens = usage_totals.get("output")
    if not isinstance(input_tokens, int) or not isinstance(output_tokens, int):
        return
    token_usage = TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
        cache_read_tokens=(
            usage_totals.get("cached_input")
            if isinstance(usage_totals.get("cached_input"), int)
            else None
        ),
        cache_write_tokens=(
            usage_totals.get("cache_write_input")
            if isinstance(usage_totals.get("cache_write_input"), int)
            else None
        ),
    )
    budget.record_usage(
        request_id=request_id,
        provider=provider,
        model=model,
        token_usage=token_usage,
    )


async def guarded_paper_budget_await(factory: Callable[[], Awaitable[Any]]) -> Any:
    """Enforce the active paper wall-clock limit and track the awaiting task."""
    if is_benchmark_provider_budget_active():
        return await factory()
    budget = _active_paper_run_budget.get()
    if budget is None:
        return await factory()
    budget.check_before_admit()
    remaining = budget.remaining_wall_seconds()
    with budget.track_current_task():
        if remaining is None:
            return await factory()
        deadline = asyncio.timeout(remaining)
        try:
            async with deadline:
                return await factory()
        except TimeoutError:
            if deadline.expired():
                exc = budget.trip_wall_clock_if_expired()
                if exc is not None:
                    raise exc from None
            raise


P = ParamSpec("P")
T = TypeVar("T")


async def run_paper_budget_child(
    call: Callable[P, Awaitable[T]],
    *args: P.args,
    **kwargs: P.kwargs,
) -> T:
    """Register an independently scheduled child task on the active paper budget."""
    if is_benchmark_provider_budget_active():
        return await call(*args, **kwargs)
    budget = _active_paper_run_budget.get()
    if budget is None:
        return await call(*args, **kwargs)
    with budget.track_current_task():
        return await call(*args, **kwargs)
