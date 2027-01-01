"""Project-agnostic deterministic background validation prefetch.

While builder extractors stage candidates across LLM turns, this coordinator
runs deterministic, read-only first-pass lookups in the background (coalesced
into bulk calls where supported and yielding to live validator calls on
``PackageWorkerPool``). At validator dispatch time, completed lookup payloads
are seeded directly into ``CompactValidatorRuntime`` before Turn 1 so the
validator LLM keeps full semantic judgment while finalizing in a single turn
for clean matches.

Core stays completely project-agnostic: domain packages register their own
``ValidationPrefetchPlanner`` and pure single-candidate builder materializers
via ``CurationAdapterRegistry``.
"""

from __future__ import annotations

from collections import defaultdict
from concurrent.futures import Future, ThreadPoolExecutor, wait as wait_futures
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
import json
import logging
import subprocess
import threading
import time
from typing import Any, Callable, Collection, Iterator, Mapping, Protocol, Sequence
from uuid import uuid4

from pydantic import ValidationError

from src.lib.observability.tool_results import (
    LOOKUP_CONFIGURATION_FAILURES,
    LOOKUP_DEPENDENCY_FAILURE,
    PARTIAL_LOOKUP_FAILURE,
    classify_tool_result,
    has_partial_lookup_failure,
    lookup_configuration_failure,
)
from src.lib.openai_agents.config import (
    get_validation_prefetch_coalesce_ms,
    get_validation_prefetch_drain_wait_seconds,
    get_validation_prefetch_enabled,
    get_validation_prefetch_max_concurrency,
    get_validation_prefetch_timeout_seconds,
)
from src.lib.packages.worker_pool import WorkerExecutionAborted
from src.schemas.agent_execution_revision import AgentExecutionReceipt
from src.schemas.domain_envelope import DomainEnvelope, DomainEnvelopeStatus
from src.schemas.domain_validator import DomainValidationRequest
from src.schemas.models.domain_envelope_extraction import DomainEnvelopeExtractionResult

LOGGER = logging.getLogger(__name__)

_ACTIVE_PREFETCH_STORE: ContextVar["PrefetchStore | None"] = ContextVar(
    "active_validation_prefetch_store",
    default=None,
)

_PREFETCH_FAILURE_CODES = frozenset({
    *LOOKUP_CONFIGURATION_FAILURES,
    LOOKUP_DEPENDENCY_FAILURE,
    PARTIAL_LOOKUP_FAILURE,
    "bad_runner_response", "bootstrap_failure", "execution_failure",
    "import_failure", "invalid_request", "tool_not_found",
})
_PREFETCH_EXCEPTION_TYPES = frozenset({
    "ConnectionError", "DatabaseError", "DBAPIError", "OperationalError", "OSError",
    "RuntimeError", "SQLAlchemyError", "TimeoutError", "TypeError", "ValueError",
})

_NON_CACHEABLE_LOOKUP_STATUSES = frozenset(
    {
        "transient",
        "error",
        "upstream_error",
        "blocked",
        "under_development",
        "invalid_input",
        "unsupported_identifier",
        "detail_failure",
    }
)

PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION = (
    "Authoritative first-pass database lookup results have already been fetched for you in "
    "`prefetched_lookups`, complete with their `lookup_ref` and `validator_record_refs` (already "
    "recorded in this invocation's `lookup_attempts` history). This satisfies the requirement to "
    "ground facts from database lookup evidence for the seeded lookup(s). Judge these returned "
    "records directly against the supplied paper quotes and rules, select their "
    "`validator_record_refs` and `lookup_ref`s, and finalize immediately without repeating the "
    "same lookup. Only call the lookup tool for unseeded requests/components or when you need a "
    "genuinely different or refined follow-up search."
)


def build_prefetch_developer_grounding_instruction(
    seeded_request_ids: Sequence[str],
    *,
    all_request_ids: Sequence[str] | None = None,
) -> str:
    """Return developer grounding guidance, explicitly scoped when a batch is partially seeded."""
    if not all_request_ids:
        return PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION
    seeded_set = set(seeded_request_ids)
    unseeded = [rid for rid in all_request_ids if rid not in seeded_set]
    if not unseeded:
        return PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION
    seeded_list = ", ".join(dict.fromkeys(seeded_request_ids))
    unseeded_list = ", ".join(dict.fromkeys(unseeded))
    return (
        f"{PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION} "
        f"In this batch, `prefetched_lookups` covers request_id(s) [{seeded_list}]; "
        f"request_id(s) [{unseeded_list}] have no pre-seeded lookup results and should be "
        f"handled under the standard validation rules (calling lookup tools when needed)."
    )


def canonical_query_key(tool_id: str, arguments: Mapping[str, Any]) -> str:
    """Stable deduplication key for one read-only package tool invocation."""
    return f"{tool_id}:{json.dumps(dict(arguments), sort_keys=True, separators=(',', ':'))}"


@dataclass(frozen=True)
class PrefetchPlanItem:
    """One deterministic read-only lookup planned for a validator request."""

    tool_id: str
    arguments: dict[str, Any]
    request_id: str
    package_id: str = ""
    bulk_family: str | None = None
    bulk_group: str | None = None
    bulk_value: str | None = None
    owner_revision: tuple[str, int] | None = None


@dataclass(frozen=True)
class PrefetchCall:
    """One executable (possibly bulk-coalesced) read-only package tool call."""

    tool_id: str
    arguments: dict[str, Any]
    package_id: str = ""
    is_bulk: bool = False
    owner_revisions: frozenset[tuple[str, int]] = frozenset()
    source_items: tuple[PrefetchPlanItem, ...] = ()


@dataclass
class PrefetchRecord:
    """One completed read-only prefetch tool payload cached for the active run."""

    tool_id: str
    arguments: dict[str, Any]
    payload: dict[str, Any]
    duration_ms: float
    package_id: str = ""
    is_bulk: bool = False
    ok: bool = True
    prefetch_id: str = field(default_factory=lambda: f"prefetch:{uuid4().hex}")


class ValidationPrefetchPlanner(Protocol):
    """Package-owned contract mapping DomainValidationRequests to read-only lookups."""

    def plan_request(self, request: DomainValidationRequest) -> list[PrefetchPlanItem]:
        """Return deterministic first-pass lookup item(s) for one validator request."""

    def coalesce(self, items: Sequence[PrefetchPlanItem]) -> list[PrefetchCall]:
        """Collapse compatible lookup items into deduplicated single or bulk calls."""

    def matches_bulk_record(self, item: PrefetchPlanItem, record: PrefetchRecord) -> bool:
        """Return whether a cached bulk PrefetchRecord satisfies a planned item."""


class PrefetchStore:
    """Thread-safe run-scoped cache of completed deterministic lookup payloads."""

    def __init__(
        self,
        *,
        trace_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        from src.lib.context import get_current_session_id, get_current_trace_id
        from src.lib.observability.tool_results import ToolFailureState

        self._lock = threading.Lock()
        self._by_key: dict[str, PrefetchRecord] = {}
        self._bulk_results: list[PrefetchRecord] = []
        self._in_flight_keys: set[str] = set()
        self._tool_failures = ToolFailureState()
        self._trace_id = trace_id if trace_id is not None else get_current_trace_id()
        self._session_id = session_id if session_id is not None else get_current_session_id()
        self.stats: dict[str, Any] = {
            "executed_calls": 0,
            "cache_hits": 0,
            "bulk_coalesced_items": 0,
            "skipped_transient": 0,
            "skipped_policy": 0,
            "skipped_stale_owner": 0,
            "total_prefetch_db_ms": 0.0,
            "seeded_requests": 0,
        }

    def try_claim_in_flight(self, tool_id: str, arguments: Mapping[str, Any]) -> bool:
        """Claim a query key if not already cached or currently executing."""
        key = canonical_query_key(tool_id, arguments)
        with self._lock:
            if key in self._by_key or key in self._in_flight_keys:
                return False
            self._in_flight_keys.add(key)
            return True

    def release_in_flight(self, tool_id: str, arguments: Mapping[str, Any]) -> None:
        key = canonical_query_key(tool_id, arguments)
        with self._lock:
            self._in_flight_keys.discard(key)

    def put(self, record: PrefetchRecord) -> None:
        key = canonical_query_key(record.tool_id, record.arguments)
        with self._lock:
            self._in_flight_keys.discard(key)
            self._by_key[key] = record
            if record.is_bulk:
                self._bulk_results.append(record)
            self.stats["executed_calls"] += 1
            self.stats["total_prefetch_db_ms"] += record.duration_ms

    def record_transient_skip(self) -> None:
        with self._lock:
            self.stats["skipped_transient"] += 1

    def record_operational_failure(
        self,
        *,
        code: str,
        tool_name: str,
        invocation_id: str,
        trace_id: str | None = None,
        session_id: str | None = None,
    ) -> None:
        with self._lock:
            self._tool_failures.capture(
                code=code,
                tool_name=tool_name,
                invocation_id=invocation_id,
                trace_id=trace_id or self._trace_id,
                session_id=session_id or self._session_id,
            )

    def record_policy_skip(self) -> None:
        with self._lock:
            self.stats["skipped_policy"] += 1

    def record_stale_owner_skip(self) -> None:
        with self._lock:
            self.stats["skipped_stale_owner"] += 1

    def record_bulk_coalesced(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self.stats["bulk_coalesced_items"] += count

    def record_seeded_requests(self, count: int) -> None:
        if count <= 0:
            return
        with self._lock:
            self.stats["seeded_requests"] += count

    def snapshot_stats(self) -> dict[str, Any]:
        with self._lock:
            return dict(self.stats)

    def get(self, tool_id: str, arguments: Mapping[str, Any]) -> PrefetchRecord | None:
        key = canonical_query_key(tool_id, arguments)
        with self._lock:
            rec = self._by_key.get(key)
            if rec is not None:
                self.stats["cache_hits"] += 1
            return rec

    def has_cached_match(
        self,
        item: PrefetchPlanItem,
        planner: ValidationPrefetchPlanner,
    ) -> bool:
        """Return True if an exact or bulk cached record already satisfies this item."""
        key = canonical_query_key(item.tool_id, item.arguments)
        with self._lock:
            if key in self._by_key or key in self._in_flight_keys:
                return True
            candidates = list(self._bulk_results)
        for rec in candidates:
            if rec.ok and rec.tool_id == item.tool_id and planner.matches_bulk_record(item, rec):
                return True
        return False

    def find_bulk_match(
        self,
        item: PrefetchPlanItem,
        planner: ValidationPrefetchPlanner,
    ) -> PrefetchRecord | None:
        with self._lock:
            candidates = list(self._bulk_results)
        for rec in candidates:
            if not rec.ok or rec.tool_id != item.tool_id:
                continue
            if planner.matches_bulk_record(item, rec):
                with self._lock:
                    self.stats["cache_hits"] += 1
                return rec
        return None

    def _peek_exact(self, tool_id: str, arguments: Mapping[str, Any]) -> PrefetchRecord | None:
        key = canonical_query_key(tool_id, arguments)
        with self._lock:
            return self._by_key.get(key)

    def _peek_bulk_match(
        self,
        item: PrefetchPlanItem,
        planner: ValidationPrefetchPlanner,
    ) -> PrefetchRecord | None:
        with self._lock:
            candidates = list(self._bulk_results)
        for candidate in candidates:
            if not candidate.ok or candidate.tool_id != item.tool_id:
                continue
            if planner.matches_bulk_record(item, candidate):
                return candidate
        return None

    def resolve_item_match(
        self,
        item: PrefetchPlanItem,
        planner: ValidationPrefetchPlanner,
        *,
        record_hit: bool = True,
    ) -> tuple[PrefetchRecord | None, bool]:
        """Resolve cached ``(record, used_bulk)`` consistently across Pass 2 and attachment.

        Prefers a cached bulk match first whenever ``item.bulk_family`` is set,
        then falls back to an exact single-call match.
        """
        if item.bulk_family:
            rec = (
                self.find_bulk_match(item, planner)
                if record_hit
                else self._peek_bulk_match(item, planner)
            )
            if rec is not None:
                return rec, True
            rec = (
                self.get(item.tool_id, item.arguments)
                if record_hit
                else self._peek_exact(item.tool_id, item.arguments)
            )
            return rec, False
        rec = (
            self.get(item.tool_id, item.arguments)
            if record_hit
            else self._peek_exact(item.tool_id, item.arguments)
        )
        if rec is not None:
            return rec, False
        rec = (
            self.find_bulk_match(item, planner)
            if record_hit
            else self._peek_bulk_match(item, planner)
        )
        return rec, rec is not None


@contextmanager
def active_prefetch_store(store: PrefetchStore | None) -> Iterator[PrefetchStore | None]:
    token = _ACTIVE_PREFETCH_STORE.set(store)
    try:
        yield store
    finally:
        _ACTIVE_PREFETCH_STORE.reset(token)


def get_active_prefetch_store() -> PrefetchStore | None:
    return _ACTIVE_PREFETCH_STORE.get()


def _resolve_planner(
    package_id: str,
    *,
    registry: Any | None = None,
) -> ValidationPrefetchPlanner | None:
    if not package_id:
        return None
    if registry is None:
        from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
        registry = load_curation_adapter_registry()
    return registry.get_validation_prefetch_planner(package_id)


def _report_unexpected_prefetch_error(
    failure: Exception | str,
    *,
    operation: str,
    trace_id: str | None = None,
    session_id: str | None = None,
) -> None:
    try:
        if isinstance(failure, str):
            if failure not in _PREFETCH_FAILURE_CODES:
                return
            failure_type = failure
        else:
            name = type(failure).__name__
            failure_type = name if name in _PREFETCH_EXCEPTION_TYPES else "Exception"

        from src.lib.observability.runtime import (
            report_runtime_exception,
            sanitized_runtime_error,
        )
        from src.lib.observability.sentry import hash_sentry_identifier

        tags: dict[str, str] = {}
        trace_hash = hash_sentry_identifier(trace_id)
        if trace_hash:
            tags["ai_curation.trace.id_hash"] = trace_hash
        session_hash = hash_sentry_identifier(session_id)
        if session_hash:
            tags["ai_curation.chat.session_id_hash"] = session_hash

        kwargs: dict[str, Any] = {
            "component": "validation_prefetch",
            "operation": operation,
            "context": {"type": failure_type},
            "include_request": False,
        }
        if tags:
            kwargs["tags"] = tags

        report_runtime_exception(
            sanitized_runtime_error(f"Background validation prefetch failed ({operation})"),
            **kwargs,
        )
    except Exception:
        LOGGER.debug("Failed to report background validation prefetch error (%s)", operation)


def _default_tool_policy_checker(tool_ids: Collection[str]) -> None:
    from src.lib.agent_studio.tool_policy_service import require_registered_tool_policies
    require_registered_tool_policies(tool_ids)


def _is_tool_policy_allowed(
    tool_id: str,
    policy_checker: Callable[[Collection[str]], None] | None,
) -> bool:
    checker = policy_checker or _default_tool_policy_checker
    try:
        checker((tool_id,))
        return True
    except ValueError:
        # Expected denial when a tool has no registered ToolPolicy row.
        LOGGER.debug("Prefetch tool %s denied by registered tool policy check", tool_id)
        return False
    except Exception as exc:
        # Unexpected DB/runtime failure checking tool policy must surface operationally.
        _report_unexpected_prefetch_error(exc, operation="prefetch_policy_check_failed")
        return False


def _attempts_have_failure(attempts: Any) -> bool:
    if not isinstance(attempts, list):
        return False
    for attempt in attempts:
        if not isinstance(attempt, Mapping):
            continue
        for key in ("lookup_status", "status", "outcome"):
            val = str(attempt.get(key) or "").strip().lower()
            if val in _NON_CACHEABLE_LOOKUP_STATUSES:
                return True
    return False


def _is_cacheable_lookup_payload(payload: Mapping[str, Any]) -> bool:
    top_status = str(payload.get("status") or "").strip().lower()
    if top_status in _NON_CACHEABLE_LOOKUP_STATUSES:
        return False
    lookup_status = str(payload.get("lookup_status") or "").strip().lower()
    if lookup_status in _NON_CACHEABLE_LOOKUP_STATUSES:
        return False
    coverage = payload.get("coverage")
    if isinstance(coverage, Mapping) and bool(coverage.get("source_failed")):
        return False
    if _attempts_have_failure(payload.get("lookup_attempts")) or _attempts_have_failure(payload.get("attempts")):
        return False
    data = payload.get("data")
    if isinstance(data, Mapping) and isinstance(data.get("items"), list) and data["items"]:
        # Drop bulk responses where every item failed transiently or with an error.
        any_cacheable_item = False
        for entry in data["items"]:
            if not isinstance(entry, Mapping):
                continue
            item_lookup = str(entry.get("lookup_status") or "").strip().lower()
            item_status = str(entry.get("status") or "").strip().lower()
            if (
                item_lookup not in _NON_CACHEABLE_LOOKUP_STATUSES
                and item_status not in _NON_CACHEABLE_LOOKUP_STATUSES
                and not _attempts_have_failure(entry.get("lookup_attempts"))
                and not _attempts_have_failure(entry.get("attempts"))
            ):
                any_cacheable_item = True
                break
        if not any_cacheable_item:
            return False
    return True


def _execute_single_prefetch_call(
    call: PrefetchCall,
    *,
    store: PrefetchStore,
    runner: Any,
    timeout_seconds: float,
    tool_policy_checker: Callable[[Collection[str]], None] | None = None,
    prepare_live_calls: Callable[[PrefetchCall], list[PrefetchCall]] | None = None,
    is_call_unchanged_and_live: Callable[[PrefetchCall], bool] | None = None,
    trace_id: str | None = None,
    session_id: str | None = None,
) -> None:
    queue: list[PrefetchCall] = (
        prepare_live_calls(call) if prepare_live_calls is not None else [call]
    )
    if not queue:
        store.record_stale_owner_skip()
        return

    seen_replan_states: set[tuple[str, frozenset[tuple[str, int]]]] = set()
    while queue:
        active_call = queue.pop(0)
        if not _is_tool_policy_allowed(active_call.tool_id, tool_policy_checker):
            store.record_policy_skip()
            continue
        # Recheck ownership after the policy check so candidates discarded during
        # policy resolution never reach the database.
        if prepare_live_calls is not None and is_call_unchanged_and_live is not None:
            if not is_call_unchanged_and_live(active_call):
                state_key = (
                    canonical_query_key(active_call.tool_id, active_call.arguments),
                    active_call.owner_revisions,
                )
                if state_key in seen_replan_states:
                    store.record_stale_owner_skip()
                    continue
                seen_replan_states.add(state_key)
                replanned = prepare_live_calls(active_call)
                if not replanned:
                    store.record_stale_owner_skip()
                else:
                    queue[:0] = replanned
                continue
        if not store.try_claim_in_flight(active_call.tool_id, active_call.arguments):
            continue
        aborted_for_owner_change = False
        try:
            started = time.monotonic()
            exec_kwargs: dict[str, Any] = {
                "kwargs": active_call.arguments,
                "priority": "prefetch",
                "timeout_seconds": timeout_seconds,
            }
            if is_call_unchanged_and_live is not None:
                import inspect
                if "before_exchange" in inspect.signature(runner.execute_tool).parameters:
                    exec_kwargs["before_exchange"] = (
                        lambda c=active_call: is_call_unchanged_and_live(c)
                    )
            res = runner.execute_tool(active_call.tool_id, **exec_kwargs)
            if not res.ok and res.error is not None and res.error.code == "execution_aborted":
                aborted_for_owner_change = True
            elif not res.ok:
                store.record_transient_skip()
                error = res.error
                # PackageToolRunner marks an expired lookup budget in the error details.
                if error is not None and not (
                    error.code == "execution_failure" and "timeout_seconds" in error.details
                ):
                    _report_unexpected_prefetch_error(error.code, operation="prefetch_worker_failed")
            else:
                elapsed_ms = (time.monotonic() - started) * 1000.0
                payload = res.result
                if isinstance(payload, str):
                    try:
                        payload = json.loads(payload)
                    except ValueError:
                        payload = None
                if isinstance(payload, dict):
                    from src.lib.context import get_current_session_id, get_current_trace_id

                    effective_trace_id = trace_id or store._trace_id or get_current_trace_id()
                    effective_session_id = session_id or store._session_id or get_current_session_id()
                    if code := lookup_configuration_failure(payload):
                        _report_unexpected_prefetch_error(
                            code,
                            operation=f"prefetch_{code}",
                            trace_id=effective_trace_id,
                            session_id=effective_session_id,
                        )
                    elif active_call.is_bulk and has_partial_lookup_failure(payload):
                        _report_unexpected_prefetch_error(
                            PARTIAL_LOOKUP_FAILURE,
                            operation="prefetch_lookup_partial_failure",
                            trace_id=effective_trace_id,
                            session_id=effective_session_id,
                        )
                    elif classify_tool_result(payload).operational_code == LOOKUP_DEPENDENCY_FAILURE:
                        _report_unexpected_prefetch_error(
                            LOOKUP_DEPENDENCY_FAILURE,
                            operation="prefetch_lookup_dependency_failure",
                            trace_id=effective_trace_id,
                            session_id=effective_session_id,
                        )
                    if _is_cacheable_lookup_payload(payload):
                        store.put(
                            PrefetchRecord(
                                tool_id=active_call.tool_id,
                                arguments=dict(active_call.arguments),
                                payload=payload,
                                duration_ms=elapsed_ms,
                                package_id=active_call.package_id,
                                is_bulk=active_call.is_bulk,
                                ok=True,
                            )
                        )
                    else:
                        store.record_transient_skip()
                        LOGGER.debug(
                            "Prefetch %s(%s) returned non-cacheable status; skipped cache",
                            active_call.tool_id,
                            active_call.arguments.get("method"),
                        )
                else:
                    store.record_transient_skip()
        except WorkerExecutionAborted:
            aborted_for_owner_change = True
        except (TimeoutError, subprocess.TimeoutExpired):
            store.record_transient_skip()
        except Exception as exc:
            store.record_transient_skip()
            _report_unexpected_prefetch_error(exc, operation="prefetch_worker_failed")
        finally:
            store.release_in_flight(active_call.tool_id, active_call.arguments)

        if aborted_for_owner_change and prepare_live_calls is not None:
            state_key = (
                canonical_query_key(active_call.tool_id, active_call.arguments),
                active_call.owner_revisions,
            )
            if state_key in seen_replan_states:
                store.record_stale_owner_skip()
            else:
                seen_replan_states.add(state_key)
                replanned = prepare_live_calls(active_call)
                if not replanned:
                    store.record_stale_owner_skip()
                else:
                    queue[:0] = replanned


def _scoped_payload_for_attempt(
    item: PrefetchPlanItem,
    record: PrefetchRecord,
    planner: ValidationPrefetchPlanner,
    *,
    used_bulk: bool,
) -> Mapping[str, Any] | None:
    """Return the per-item payload view used to evaluate zero-hit fallback eligibility."""
    if used_bulk or record.is_bulk:
        scope_view_fn = getattr(planner, "scope_bulk_view", None)
        if callable(scope_view_fn):
            try:
                scoped = scope_view_fn([item], record)
            except Exception as exc:
                _report_unexpected_prefetch_error(
                    exc,
                    operation="prefetch_fallback_scope_failed",
                )
                return None
            if isinstance(scoped, Mapping):
                return scoped
            return None
    return record.payload if isinstance(record.payload, Mapping) else None


def _execute_prefetch_call_batch(
    calls: Sequence[PrefetchCall],
    *,
    store: PrefetchStore,
    runner: Any,
    max_workers: int,
    timeout_seconds: float,
    tool_policy_checker: Callable[[Collection[str]], None] | None,
) -> None:
    if not calls:
        return
    from src.lib.context import get_current_session_id, get_current_trace_id

    caller_trace_id = get_current_trace_id()
    caller_session_id = get_current_session_id()
    with ThreadPoolExecutor(
        max_workers=min(max_workers, len(calls)),
        thread_name_prefix="val-prefetch",
    ) as pool:
        futs = [
            pool.submit(
                _execute_single_prefetch_call,
                call,
                store=store,
                runner=runner,
                timeout_seconds=timeout_seconds,
                tool_policy_checker=tool_policy_checker,
                trace_id=caller_trace_id,
                session_id=caller_session_id,
            )
            for call in calls
        ]
        wait_futures(futs)


def execute_prefetch_for_requests(
    requests: Sequence[DomainValidationRequest],
    *,
    store: PrefetchStore,
    runner: Any,
    registry: Any | None = None,
    max_workers: int | None = None,
    timeout_seconds: float | None = None,
    tool_policy_checker: Callable[[Collection[str]], None] | None = None,
    allowed_tool_names: Collection[str] | None = None,
) -> dict[str, Any]:
    """Synchronously plan, coalesce, and execute prefetch calls for a set of requests."""
    allowed_set = set(allowed_tool_names) if allowed_tool_names is not None else None
    if allowed_set is not None and not allowed_set:
        return {
            "planned_items": 0,
            "coalesced_calls": 0,
            "prefetch_wall_ms": 0.0,
            "store_stats": store.snapshot_stats(),
        }

    by_package: dict[str, list[PrefetchPlanItem]] = defaultdict(list)
    planned_primary_by_req: dict[str, tuple[ValidationPrefetchPlanner, list[PrefetchPlanItem]]] = {}
    for req in requests:
        pkg_id = req.validator_agent.package_id
        planner = _resolve_planner(pkg_id, registry=registry)
        if planner is None:
            continue
        req_items: list[PrefetchPlanItem] = []
        for item in planner.plan_request(req):
            if allowed_set is not None and item.tool_id not in allowed_set:
                continue
            by_package[pkg_id].append(item)
            req_items.append(item)
        if req_items:
            planned_primary_by_req[req.request_id] = (planner, req_items)

    calls: list[PrefetchCall] = []
    planned_count = 0
    for pkg_id, items in by_package.items():
        planner = _resolve_planner(pkg_id, registry=registry)
        if planner is None:
            continue
        uncached = [item for item in items if not store.has_cached_match(item, planner)]
        planned_count += len(uncached)
        if uncached:
            coalesced = planner.coalesce(uncached)
            if allowed_set is not None:
                coalesced = [call for call in coalesced if call.tool_id in allowed_set]
            calls.extend(coalesced)

    store.record_bulk_coalesced(max(0, planned_count - len(calls)))
    effective_workers = max(1, max_workers or get_validation_prefetch_max_concurrency())
    effective_timeout = (
        get_validation_prefetch_timeout_seconds()
        if timeout_seconds is None
        else timeout_seconds
    )

    wall_start = time.monotonic()
    _execute_prefetch_call_batch(
        calls,
        store=store,
        runner=runner,
        max_workers=effective_workers,
        timeout_seconds=effective_timeout,
        tool_policy_checker=tool_policy_checker,
    )

    # Pass 2: optional package-owned deterministic zero-hit fallback when a request's
    # primary lookup(s) completed cleanly with zero candidates.
    fallback_by_package: dict[str, list[PrefetchPlanItem]] = defaultdict(list)
    for req in requests:
        entry = planned_primary_by_req.get(req.request_id)
        if entry is None:
            continue
        planner, primary_items = entry
        fallback_fn = getattr(planner, "plan_zero_hit_fallback", None)
        if not callable(fallback_fn):
            continue
        attempt_payloads: list[Mapping[str, Any]] = []
        all_primary_clean = True
        for item in primary_items:
            rec, used_bulk = store.resolve_item_match(item, planner, record_hit=False)
            if rec is None or not rec.ok:
                all_primary_clean = False
                break
            scoped = _scoped_payload_for_attempt(item, rec, planner, used_bulk=used_bulk)
            if scoped is None:
                all_primary_clean = False
                break
            attempt_payloads.append(scoped)
        if not all_primary_clean or not attempt_payloads:
            continue
        pkg_id = req.validator_agent.package_id
        for fb_item in fallback_fn(req, attempt_payloads):
            if allowed_set is not None and fb_item.tool_id not in allowed_set:
                continue
            fallback_by_package[pkg_id].append(fb_item)

    fallback_calls: list[PrefetchCall] = []
    fallback_planned_count = 0
    for pkg_id, fb_items in fallback_by_package.items():
        planner = _resolve_planner(pkg_id, registry=registry)
        if planner is None:
            continue
        uncached_fb = [item for item in fb_items if not store.has_cached_match(item, planner)]
        fallback_planned_count += len(uncached_fb)
        if uncached_fb:
            coalesced_fb = planner.coalesce(uncached_fb)
            if allowed_set is not None:
                coalesced_fb = [call for call in coalesced_fb if call.tool_id in allowed_set]
            fallback_calls.extend(coalesced_fb)

    if fallback_calls:
        store.record_bulk_coalesced(max(0, fallback_planned_count - len(fallback_calls)))
        _execute_prefetch_call_batch(
            fallback_calls,
            store=store,
            runner=runner,
            max_workers=effective_workers,
            timeout_seconds=effective_timeout,
            tool_policy_checker=tool_policy_checker,
        )

    return {
        "planned_items": planned_count + fallback_planned_count,
        "coalesced_calls": len(calls) + len(fallback_calls),
        "prefetch_wall_ms": round((time.monotonic() - wall_start) * 1000.0, 1),
        "store_stats": store.snapshot_stats(),
    }


def _allowed_tools_for_prefetch_request(
    req: DomainValidationRequest,
    *,
    authenticated_groups: Sequence[str] | None,
) -> frozenset[str] | None:
    """Resolve package-defined group tool policy for a planned prefetch request.

    Returns ``None`` only when no package agent definition exists (synthetic test
    fixtures); otherwise returns the exact resolved tool set for ``authenticated_groups``.
    """
    from src.lib.config.agent_loader import get_agent_definition_for_package
    from src.lib.group_tool_policy import resolve_group_tool_policy

    agent_def = get_agent_definition_for_package(
        req.validator_agent.package_id,
        req.validator_agent.agent_id,
    )
    if agent_def is None:
        return None
    resolution = resolve_group_tool_policy(
        list(getattr(agent_def, "tools", ()) or ()),
        getattr(agent_def, "group_tool_policy", None),
        list(authenticated_groups or ()),
    )
    return frozenset(
        str(tool_id).strip()
        for tool_id in resolution.tool_ids
        if isinstance(tool_id, str) and tool_id.strip()
    )


def _extract_domain_envelope_from_materialized_payload(
    payload: Mapping[str, Any] | None,
    *,
    domain_pack: Any | None = None,
    envelope_id: str = "prefetch-preview",
    document_id: str | None = None,
) -> DomainEnvelope | None:
    if not isinstance(payload, Mapping):
        return None
    candidate = payload.get("domain_envelope")
    if isinstance(candidate, DomainEnvelope):
        return candidate
    if isinstance(candidate, Mapping):
        try:
            return DomainEnvelope.model_validate(candidate)
        except Exception:
            return None
    if "extracted_objects" in payload and "domain_pack_id" in payload:
        try:
            return DomainEnvelope.model_validate(payload)
        except Exception:
            return None
    if "curatable_objects" in payload and domain_pack is not None:
        try:
            source = DomainEnvelopeExtractionResult.model_validate(payload)
            metadata: dict[str, Any] = {
                "semantic_source": "domain_envelope.extracted_objects",
                "extraction_summary": source.summary,
                "extraction_metadata": source.metadata.model_dump(mode="json"),
                "run_summary": source.run_summary.model_dump(mode="json"),
            }
            if document_id:
                metadata["document_id"] = document_id
            return DomainEnvelope(
                envelope_id=envelope_id,
                domain_pack_id=domain_pack.pack_id,
                domain_pack_version=domain_pack.version,
                status=DomainEnvelopeStatus.EXTRACTED,
                schema_ref=source.schema_ref,
                extracted_objects=list(source.curatable_objects),
                history=[],
                metadata=metadata,
            )
        except Exception:
            LOGGER.debug(
                "Prefetch failed to coerce DomainEnvelopeExtractionResult for %s",
                getattr(domain_pack, "pack_id", None),
                exc_info=True,
            )
            return None
    return None


def _coerce_execution_receipt(raw_receipt: Any) -> AgentExecutionReceipt | None:
    if raw_receipt is None:
        return None
    if isinstance(raw_receipt, AgentExecutionReceipt):
        return raw_receipt
    if isinstance(raw_receipt, Mapping):
        try:
            return AgentExecutionReceipt.model_validate(raw_receipt)
        except ValidationError:
            return None
    return None


def _plan_requests_for_staged_candidates(
    *,
    workspace: Any,
    candidate_revisions: Sequence[tuple[str, int]],
    evidence_records_provider: Callable[[], Sequence[Mapping[str, Any]]],
    authenticated_groups: tuple[str, ...] | None,
    user_id: str | None,
    adapter_registry: Any,
    flow_selections: Mapping[str, Any] | None = None,
) -> list[tuple[DomainValidationRequest, tuple[str, int]]]:
    """Materialize staged candidates purely in memory and derive their validator requests."""
    from src.lib.agent_studio.profile_conformance import ProfileIdentityError
    from src.lib.domain_packs.input_selectors import build_domain_validation_request
    from src.lib.domain_packs.validation_registry import (
        DomainPackValidationRegistry,
        ValidationBindingState,
    )
    from src.lib.domain_packs.validator_dispatch import (
        _binding_has_dispatch_contract,
        _ordered_matches,
        resolve_group_scoped_validator_matches,
    )
    from src.lib.openai_agents.extraction_builder_workspace import CANDIDATE_STATUS_DISCARDED

    evidence_snapshot = list(evidence_records_provider() or ())
    skipped_bindings = flow_selections or {}
    planned_requests: list[tuple[DomainValidationRequest, tuple[str, int]]] = []
    # Cache registries per domain_pack_id within one flush.
    pack_registries: dict[str, DomainPackValidationRegistry] = {}

    for candidate_id, expected_revision in candidate_revisions:
        try:
            candidate = workspace.get_candidate(candidate_id)
        except KeyError:
            continue
        if candidate.status == CANDIDATE_STATUS_DISCARDED or candidate.revision != expected_revision:
            continue

        staged_fields = candidate.staged_fields
        domain_pack_id = (
            str(staged_fields.get("domain_pack_id") or workspace.domain_pack_id or "").strip()
        )
        if not domain_pack_id:
            continue

        materializer = adapter_registry.get_builder_candidate_materializer_by_id(domain_pack_id)
        if materializer is None:
            continue

        try:
            mat_result = materializer(
                workspace=workspace,
                candidate_ids=[candidate_id],
                evidence_records=evidence_snapshot,
            )
        except Exception as exc:
            # Expected validation/incomplete candidate issues return ok=False;
            # an unhandled exception from a registered materializer is an operational defect.
            _report_unexpected_prefetch_error(exc, operation="prefetch_materialization_failed")
            continue

        if not getattr(mat_result, "ok", False):
            continue
        domain_pack = adapter_registry.get_domain_pack_by_id(domain_pack_id)
        envelope = _extract_domain_envelope_from_materialized_payload(
            getattr(mat_result, "payload", None),
            domain_pack=domain_pack,
            envelope_id=f"prefetch:{workspace.run_id}:{candidate_id}",
            document_id=getattr(workspace, "document_id", None),
        )
        if envelope is None:
            continue

        # Closed generic profiles MUST validate through their pinned execution receipt
        # and must NEVER fall back to the open generic registry.
        profile_context = None
        if workspace.generic_profile is not None:
            try:
                from src.lib.domain_packs.profile_validation import (
                    profile_dispatch_matches,
                    resolve_profile_validation,
                )
                target_pack = domain_pack or adapter_registry.get_domain_pack_by_id(
                    envelope.domain_pack_id
                )
                receipt = _coerce_execution_receipt(workspace.execution_receipt)
                if target_pack is not None and receipt is not None:
                    profile_context = resolve_profile_validation(
                        receipt,
                        target_pack,
                        active_group_ids=authenticated_groups or (),
                        user_id=user_id,
                    )
            except ProfileIdentityError:
                continue
            except Exception as exc:
                _report_unexpected_prefetch_error(exc, operation="prefetch_profile_resolution_failed")
                continue

            if profile_context is None:
                continue

            eligible_matches, _, _ = profile_dispatch_matches(
                envelope,
                profile_context,
                authenticated_groups=authenticated_groups,
            )
        else:
            validation_registry = pack_registries.get(envelope.domain_pack_id)
            if validation_registry is None:
                target_pack = domain_pack or adapter_registry.get_domain_pack_by_id(
                    envelope.domain_pack_id
                )
                if target_pack is None:
                    continue
                validation_registry = DomainPackValidationRegistry.from_domain_pack(target_pack)
                pack_registries[envelope.domain_pack_id] = validation_registry
            matches = validation_registry.match_bindings(
                envelope,
                states=[ValidationBindingState.ACTIVE],
            )
            eligible_matches, _, _ = resolve_group_scoped_validator_matches(
                list(_ordered_matches(matches)),
                authenticated_groups=authenticated_groups,
            )

        owner_rev = (candidate_id, expected_revision)
        for match in eligible_matches:
            if match.binding.binding_id in skipped_bindings:
                continue
            if not _binding_has_dispatch_contract(match.binding):
                continue
            selector_result = build_domain_validation_request(match)
            if selector_result.request is not None and not selector_result.findings:
                planned_requests.append((selector_result.request, owner_rev))

    return planned_requests


class ValidationPrefetchCoordinator:
    """Run-scoped background coordinator attached to one ExtractionBuilderWorkspace."""

    def __init__(
        self,
        *,
        workspace: Any,
        evidence_records_provider: Callable[[], Sequence[Mapping[str, Any]]],
        authenticated_groups: tuple[str, ...] | None = None,
        user_id: str | None = None,
        runner_provider: Callable[[], Any] | None = None,
        adapter_registry: Any | None = None,
        flow_selections: Mapping[str, Any] | None = None,
        tool_policy_checker: Callable[[Collection[str]], None] | None = None,
        coalesce_ms: int | None = None,
        max_concurrency: int | None = None,
        timeout_seconds: float | None = None,
    ) -> None:
        self._workspace = workspace
        self._evidence_records_provider = evidence_records_provider
        self._authenticated_groups = authenticated_groups
        self._user_id = user_id
        self._runner_provider = runner_provider
        self._adapter_registry = adapter_registry
        self._flow_selections = dict(flow_selections or {})
        self._tool_policy_checker = tool_policy_checker
        self._coalesce_ms = (
            get_validation_prefetch_coalesce_ms() if coalesce_ms is None else max(0, coalesce_ms)
        )
        self._max_concurrency = (
            get_validation_prefetch_max_concurrency()
            if max_concurrency is None
            else max(1, max_concurrency)
        )
        self._timeout_seconds = (
            get_validation_prefetch_timeout_seconds()
            if timeout_seconds is None
            else timeout_seconds
        )
        self.store = PrefetchStore()

        # Leaf lock: never acquire workspace._mutation_lock while holding self._lock.
        self._lock = threading.Lock()
        self._pending: dict[str, int] = {}
        self._live_revisions: dict[str, int] = {}
        self._timer: threading.Timer | None = None
        self._flushing = False
        self._executor: ThreadPoolExecutor | None = None
        self._futures: set[Future[Any]] = set()
        self._closed = False
        self._draining = False

    def on_candidate_mutated(self, candidate_id: str, revision: int) -> None:
        with self._lock:
            if self._closed or self._draining:
                return
            self._live_revisions[candidate_id] = revision
            self._pending[candidate_id] = revision
            if not self._flushing:
                self._schedule_flush_locked()

    def on_candidate_discarded(self, candidate_id: str) -> None:
        with self._lock:
            self._pending.pop(candidate_id, None)
            self._live_revisions.pop(candidate_id, None)

    def on_candidates_removed(self, candidate_ids: Sequence[str]) -> None:
        with self._lock:
            for cid in candidate_ids:
                self._pending.pop(cid, None)
                self._live_revisions.pop(cid, None)

    def _is_call_unchanged_and_live(self, call: PrefetchCall) -> bool:
        """Return True only when every owner revision in this call is still live."""
        with self._lock:
            if self._closed or self._draining:
                return False
            live_revisions = dict(self._live_revisions)
        if call.source_items:
            return all(
                it.owner_revision is None
                or live_revisions.get(it.owner_revision[0]) == it.owner_revision[1]
                for it in call.source_items
            )
        if not call.owner_revisions:
            return True
        return all(live_revisions.get(cid) == rev for cid, rev in call.owner_revisions)

    def _prepare_live_calls(
        self,
        call: PrefetchCall,
        *,
        registry: Any,
    ) -> list[PrefetchCall]:
        """Drop stale/discarded inputs from queued calls before executing against tools."""
        with self._lock:
            if self._closed or self._draining:
                return []
            live_revisions = dict(self._live_revisions)

        if call.source_items:
            live_items = [
                it
                for it in call.source_items
                if it.owner_revision is None
                or live_revisions.get(it.owner_revision[0]) == it.owner_revision[1]
            ]
            if not live_items:
                return []
            if len(live_items) == len(call.source_items):
                return [call]
            # One or more candidates in a queued bulk call were discarded or patched;
            # re-coalesce only the surviving live inputs so stale inputs are never queried.
            planner = _resolve_planner(call.package_id, registry=registry)
            if planner is None:
                return []
            uncached = [it for it in live_items if not self.store.has_cached_match(it, planner)]
            return planner.coalesce(uncached) if uncached else []

        if not call.owner_revisions:
            return [call]
        if any(live_revisions.get(cid) == rev for cid, rev in call.owner_revisions):
            return [call]
        return []

    def _schedule_flush_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        delay = 0.0 if self._coalesce_ms <= 0 else self._coalesce_ms / 1000.0
        timer = threading.Timer(delay, self._flush)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _get_executor_locked(self) -> ThreadPoolExecutor:
        if self._executor is None:
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_concurrency,
                thread_name_prefix="val-prefetch",
            )
        return self._executor

    def _flush(self) -> None:
        current = threading.current_thread()
        with self._lock:
            if self._timer is current:
                self._timer = None
            if self._closed or self._draining or self._flushing or not self._pending:
                return
            self._flushing = True
            batch = list(self._pending.items())
            self._pending.clear()

        try:
            registry = self._adapter_registry
            if registry is None:
                from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
                registry = load_curation_adapter_registry()
            planned_requests = _plan_requests_for_staged_candidates(
                workspace=self._workspace,
                candidate_revisions=batch,
                evidence_records_provider=self._evidence_records_provider,
                authenticated_groups=self._authenticated_groups,
                user_id=self._user_id,
                adapter_registry=registry,
                flow_selections=self._flow_selections,
            )
            if not planned_requests:
                return

            by_package: dict[str, list[PrefetchPlanItem]] = defaultdict(list)
            allowed_by_agent: dict[tuple[str, str], frozenset[str] | None] = {}
            allowed_by_request: dict[str, frozenset[str] | None] = {}
            for req, owner_rev in planned_requests:
                pkg_id = req.validator_agent.package_id
                planner = _resolve_planner(pkg_id, registry=registry)
                if planner is None:
                    continue
                agent_pair = (pkg_id, req.validator_agent.agent_id)
                if agent_pair not in allowed_by_agent:
                    allowed_by_agent[agent_pair] = _allowed_tools_for_prefetch_request(
                        req,
                        authenticated_groups=self._authenticated_groups,
                    )
                allowed_tools = allowed_by_agent[agent_pair]
                allowed_by_request[req.request_id] = allowed_tools
                for item in planner.plan_request(req):
                    if allowed_tools is not None and item.tool_id not in allowed_tools:
                        continue
                    by_package[pkg_id].append(replace(item, owner_revision=owner_rev))

            calls: list[PrefetchCall] = []
            planned = 0
            for pkg_id, items in by_package.items():
                planner = _resolve_planner(pkg_id, registry=registry)
                if planner is None:
                    continue
                uncached = [item for item in items if not self.store.has_cached_match(item, planner)]
                planned += len(uncached)
                if uncached:
                    coalesced = planner.coalesce(uncached)
                    for call in coalesced:
                        if all(
                            allowed_by_request.get(si.request_id) is None
                            or call.tool_id in (allowed_by_request.get(si.request_id) or ())
                            for si in call.source_items
                        ):
                            calls.append(call)

            if not calls:
                return
            self.store.record_bulk_coalesced(max(0, planned - len(calls)))

            runner = self._runner_provider() if self._runner_provider is not None else None
            if runner is None:
                from src.lib.agent_studio.catalog_service import get_package_tool_runner
                runner = get_package_tool_runner()

            submitted: list[Future[Any]] = []
            with self._lock:
                if self._closed or self._draining:
                    return
                executor = self._get_executor_locked()
                for call in calls:
                    fut = executor.submit(
                        _execute_single_prefetch_call,
                        call,
                        store=self.store,
                        runner=runner,
                        timeout_seconds=self._timeout_seconds,
                        tool_policy_checker=self._tool_policy_checker,
                        prepare_live_calls=lambda c, reg=registry: self._prepare_live_calls(c, registry=reg),
                        is_call_unchanged_and_live=self._is_call_unchanged_and_live,
                    )
                    self._futures.add(fut)
                    submitted.append(fut)
            for fut in submitted:
                fut.add_done_callback(self._discard_future)
        except Exception as exc:
            _report_unexpected_prefetch_error(exc, operation="prefetch_flush_failed")
        finally:
            with self._lock:
                self._flushing = False
                if self._pending and not self._closed and not self._draining and self._timer is None:
                    self._schedule_flush_locked()

    def _discard_future(self, fut: Future[Any]) -> None:
        with self._lock:
            self._futures.discard(fut)
        if not fut.cancelled():
            exc = fut.exception()
            if isinstance(exc, Exception):
                _report_unexpected_prefetch_error(exc, operation="prefetch_worker_failed")

    def drain_in_flight(self, *, timeout_seconds: float | None = None) -> PrefetchStore:
        """Cancel queued unstarted work and briefly wait for already-running calls."""
        wait_cap = (
            get_validation_prefetch_drain_wait_seconds()
            if timeout_seconds is None
            else max(0.0, timeout_seconds)
        )
        with self._lock:
            self._draining = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            # Drop unstarted queued candidates so finalize never adds new wait.
            self._pending.clear()
            active = list(self._futures)

        # Cancel any futures still sitting unstarted in the executor queue.
        for fut in active:
            fut.cancel()
        running = [fut for fut in active if not fut.cancelled() and not fut.done()]
        if running and wait_cap > 0.0:
            wait_futures(running, timeout=wait_cap)
        return self.store

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._draining = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending.clear()
            self._live_revisions.clear()
            executor = self._executor
            self._executor = None
            self._futures.clear()

        if executor is not None:
            executor.shutdown(wait=False, cancel_futures=True)


def attach_validation_prefetch_coordinator(
    workspace: Any,
    *,
    evidence_records_provider: Callable[[], Sequence[Mapping[str, Any]]],
    authenticated_groups: Sequence[str] | None = None,
    user_id: str | None = None,
) -> ValidationPrefetchCoordinator | None:
    """Attach a background prefetch coordinator to an ExtractionBuilderWorkspace if enabled."""
    if not get_validation_prefetch_enabled():
        return None
    normalized_groups = (
        tuple(str(g).strip() for g in authenticated_groups if str(g).strip())
        if authenticated_groups
        else None
    )
    from src.lib.domain_packs.validator_dispatch import current_flow_validator_selections
    flow_selections = dict(current_flow_validator_selections() or {})
    coordinator = ValidationPrefetchCoordinator(
        workspace=workspace,
        evidence_records_provider=evidence_records_provider,
        authenticated_groups=normalized_groups,
        user_id=user_id,
        flow_selections=flow_selections,
    )
    workspace.set_mutation_observer(coordinator)
    return coordinator


def attach_prefetched_lookups(
    compact_runtime: Any,
    provider_payload: dict[str, Any],
    requests: Sequence[DomainValidationRequest],
    *,
    store: PrefetchStore | None = None,
    registry: Any | None = None,
    allowed_tool_names: Collection[str] | None = None,
    tool_policy_checker: Callable[[Collection[str]], None] | None = None,
) -> list[str]:
    """Seed matching cached prefetch payloads into CompactValidatorRuntime and provider_payload.

    Preserves the actual executed call identity (``record.prefetch_id``), arguments,
    and raw response in the lookup ledger while scoping each request's captured
    records/outcome/view to only the planned inputs belonging to that request.

    Returns the ordered list of ``request_id`` values that received at least one
    seeded prefetched lookup.
    """
    active_store = store or get_active_prefetch_store()
    if active_store is None or compact_runtime is None:
        return []

    allowed_set = set(allowed_tool_names) if allowed_tool_names is not None else None
    policy_cache: dict[str, bool] = {}

    def _tool_allowed(tool_id: str) -> bool:
        if allowed_set is not None and tool_id not in allowed_set:
            return False
        cached = policy_cache.get(tool_id)
        if cached is None:
            cached = _is_tool_policy_allowed(tool_id, tool_policy_checker)
            policy_cache[tool_id] = cached
        return cached

    BucketMap = dict[
        int,
        tuple[PrefetchRecord, ValidationPrefetchPlanner, dict[str, list[PrefetchPlanItem]], bool],
    ]

    def _add_to_bucket(
        buckets: BucketMap,
        rec: PrefetchRecord,
        planner: ValidationPrefetchPlanner,
        req_id: str,
        item: PrefetchPlanItem,
        used_bulk: bool,
    ) -> None:
        rec_key = id(rec)
        bucket = buckets.get(rec_key)
        if bucket is None:
            buckets[rec_key] = (rec, planner, {req_id: [item]}, used_bulk)
        else:
            req_map = bucket[2]
            req_map.setdefault(req_id, []).append(item)
            if used_bulk and not bucket[3]:
                buckets[rec_key] = (bucket[0], bucket[1], req_map, True)

    primary_buckets: BucketMap = {}
    expected_primary_call_ids: dict[str, set[str]] = defaultdict(set)
    fallback_candidates: list[
        tuple[DomainValidationRequest, ValidationPrefetchPlanner, list[Mapping[str, Any]]]
    ] = []

    for req in requests:
        planner = _resolve_planner(req.validator_agent.package_id, registry=registry)
        if planner is None:
            continue
        allowed_primary_items = [
            item for item in planner.plan_request(req) if _tool_allowed(item.tool_id)
        ]
        if not allowed_primary_items:
            continue
        primary_attempt_payloads: list[Mapping[str, Any]] = []
        all_primary_clean = True
        for item in allowed_primary_items:
            rec, used_bulk = active_store.resolve_item_match(item, planner, record_hit=True)
            if rec is None or not rec.ok:
                all_primary_clean = False
                continue

            _add_to_bucket(primary_buckets, rec, planner, req.request_id, item, used_bulk)
            expected_primary_call_ids[req.request_id].add(rec.prefetch_id)
            scoped = _scoped_payload_for_attempt(item, rec, planner, used_bulk=used_bulk)
            if scoped is None:
                all_primary_clean = False
            else:
                primary_attempt_payloads.append(scoped)

        fallback_fn = getattr(planner, "plan_zero_hit_fallback", None)
        if all_primary_clean and primary_attempt_payloads and callable(fallback_fn):
            fallback_candidates.append((req, planner, primary_attempt_payloads))

    if not primary_buckets:
        return []

    workspace = getattr(compact_runtime, "workspace", None)
    has_lookup_fn = getattr(workspace, "has_lookup_call", None)

    seeded_views: list[dict[str, Any]] = []
    view_index_by_ref: dict[str, int] = {}
    seeded_req_ids: set[str] = set()
    registered_call_ids_by_req: dict[str, set[str]] = defaultdict(set)

    def _seed_buckets(buckets: BucketMap, *, call_id_suffix: str = "") -> None:
        for rec, planner, req_items_map, used_bulk in buckets.values():
            effective_call_id = f"{rec.prefetch_id}{call_id_suffix}"
            if callable(has_lookup_fn):
                filtered_map: dict[str, list[PrefetchPlanItem]] = {}
                for rid, r_items in req_items_map.items():
                    if has_lookup_fn(rid, effective_call_id):
                        registered_call_ids_by_req[rid].add(effective_call_id)
                    else:
                        filtered_map[rid] = r_items
                req_items_map = filtered_map
                if not req_items_map:
                    continue
            req_ids = list(req_items_map.keys())
            try:
                per_request_payloads: dict[str, Mapping[str, Any]] | None = None
                per_request_ledger_remaps: dict[str, Mapping[str, str]] | None = None
                per_request_view_remaps: dict[str, Mapping[str, str]] | None = None
                view_payload: Mapping[str, Any] | None = None

                if used_bulk or rec.is_bulk:
                    all_items = [it for r_items in req_items_map.values() for it in r_items]
                    scope_view_fn = getattr(planner, "scope_bulk_view", None)
                    if callable(scope_view_fn):
                        view_payload = scope_view_fn(all_items, rec)

                    scope_req_fn = getattr(planner, "scope_bulk_record_for_request", None)
                    if callable(scope_req_fn):
                        scoped_map: dict[str, Mapping[str, Any]] = {}
                        ledger_map: dict[str, Mapping[str, str]] = {}
                        view_map: dict[str, Mapping[str, str]] = {}
                        for rid, r_items in req_items_map.items():
                            result = scope_req_fn(r_items, rec, view_payload=view_payload)
                            if result is None:
                                continue
                            if isinstance(result, tuple):
                                scoped_payload, l_remap, v_remap = result
                                scoped_map[rid] = scoped_payload
                                if l_remap:
                                    ledger_map[rid] = l_remap
                                if v_remap:
                                    view_map[rid] = v_remap
                            else:
                                scoped_map[rid] = result
                        if scoped_map:
                            per_request_payloads = scoped_map
                        if ledger_map:
                            per_request_ledger_remaps = ledger_map
                        if view_map:
                            per_request_view_remaps = view_map

                view = compact_runtime.seed_prefetched_lookup(
                    req_ids,
                    tool_name=rec.tool_id,
                    arguments=rec.arguments,
                    payload=rec.payload,
                    call_id=effective_call_id,
                    per_request_payloads=per_request_payloads,
                    view_payload=view_payload,
                    per_request_ledger_path_remaps=per_request_ledger_remaps,
                    per_request_view_path_remaps=per_request_view_remaps,
                )
                lookup_ref = view.get("lookup_ref") if isinstance(view, Mapping) else None
                if isinstance(lookup_ref, str) and lookup_ref in view_index_by_ref:
                    seeded_views[view_index_by_ref[lookup_ref]] = view
                else:
                    if isinstance(lookup_ref, str):
                        view_index_by_ref[lookup_ref] = len(seeded_views)
                    seeded_views.append(view)
                seeded_req_ids.update(req_ids)
                for rid in req_ids:
                    registered_call_ids_by_req[rid].add(effective_call_id)
            except Exception as exc:
                _report_unexpected_prefetch_error(exc, operation="prefetch_seed_failed")
                LOGGER.warning(
                    "Skipping incompatible prefetched lookup %s(%s) (%s)",
                    rec.tool_id,
                    rec.arguments.get("method"),
                    type(exc).__name__,
                    extra={"sentry_skip_event": True},
                )

    _seed_buckets(primary_buckets)

    # Phase 2: attach zero-hit fallback lookups only for requests whose allowed
    # primary lookups ALL registered cleanly in compact_runtime.
    fallback_buckets: BucketMap = {}
    for req, planner, primary_attempt_payloads in fallback_candidates:
        expected_ids = expected_primary_call_ids.get(req.request_id)
        if not expected_ids or not expected_ids.issubset(
            registered_call_ids_by_req.get(req.request_id, set())
        ):
            continue
        fallback_fn = getattr(planner, "plan_zero_hit_fallback", None)
        if not callable(fallback_fn):
            continue
        for fb_item in fallback_fn(req, primary_attempt_payloads):
            if not _tool_allowed(fb_item.tool_id):
                continue
            fb_rec, fb_used_bulk = active_store.resolve_item_match(
                fb_item,
                planner,
                record_hit=True,
            )
            if fb_rec is None or not fb_rec.ok:
                continue
            _add_to_bucket(fallback_buckets, fb_rec, planner, req.request_id, fb_item, fb_used_bulk)

    if fallback_buckets:
        _seed_buckets(fallback_buckets, call_id_suffix=":fallback")

    if not seeded_views:
        return []

    ordered_seeded = [req.request_id for req in requests if req.request_id in seeded_req_ids]
    active_store.record_seeded_requests(len(ordered_seeded))
    existing_views = provider_payload.get("prefetched_lookups")
    merged_views = list(existing_views) if isinstance(existing_views, list) else []
    existing_idx = {
        v.get("lookup_ref"): idx
        for idx, v in enumerate(merged_views)
        if isinstance(v, Mapping) and isinstance(v.get("lookup_ref"), str)
    }
    for view in seeded_views:
        ref = view.get("lookup_ref") if isinstance(view, Mapping) else None
        if isinstance(ref, str) and ref in existing_idx:
            merged_views[existing_idx[ref]] = view
        else:
            if isinstance(ref, str):
                existing_idx[ref] = len(merged_views)
            merged_views.append(view)
    provider_payload["prefetched_lookups"] = merged_views
    return ordered_seeded
