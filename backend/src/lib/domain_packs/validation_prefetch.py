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
from copy import deepcopy
from dataclasses import dataclass
import json
import logging
import threading
import time
from typing import Any, Callable, Iterator, Mapping, Protocol, Sequence

from src.lib.openai_agents.config import (
    get_validation_prefetch_coalesce_ms,
    get_validation_prefetch_drain_wait_seconds,
    get_validation_prefetch_enabled,
    get_validation_prefetch_max_concurrency,
    get_validation_prefetch_timeout_seconds,
)
from src.schemas.domain_envelope import DomainEnvelope, DomainEnvelopeStatus
from src.schemas.domain_validator import DomainValidationRequest
from src.schemas.models.domain_envelope_extraction import DomainEnvelopeExtractionResult

LOGGER = logging.getLogger(__name__)

_ACTIVE_PREFETCH_STORE: ContextVar["PrefetchStore | None"] = ContextVar(
    "active_validation_prefetch_store",
    default=None,
)

_NON_CACHEABLE_LOOKUP_STATUSES = frozenset({"transient", "error", "upstream_error"})

PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION = (
    "Authoritative first-pass database lookup results have already been fetched for you in "
    "`prefetched_lookups`, complete with their `lookup_ref` and `validator_record_refs` (already "
    "recorded in this invocation's `lookup_attempts` history). This satisfies the requirement to "
    "ground facts from database lookup evidence. Judge these returned records directly against "
    "the supplied paper quotes and rules, select their `validator_record_refs` and `lookup_ref`s, "
    "and finalize immediately without repeating the same lookup. Only call the lookup tool when "
    "you need a genuinely different or refined follow-up search."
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


@dataclass(frozen=True)
class PrefetchCall:
    """One executable (possibly bulk-coalesced) read-only package tool call."""

    tool_id: str
    arguments: dict[str, Any]
    package_id: str = ""
    is_bulk: bool = False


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

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_key: dict[str, PrefetchRecord] = {}
        self._bulk_results: list[PrefetchRecord] = []
        self._in_flight_keys: set[str] = set()
        self.stats: dict[str, Any] = {
            "executed_calls": 0,
            "cache_hits": 0,
            "bulk_coalesced_items": 0,
            "skipped_transient": 0,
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


def _is_cacheable_lookup_payload(payload: Mapping[str, Any]) -> bool:
    status = str(payload.get("lookup_status") or payload.get("status") or "").strip().lower()
    return status not in _NON_CACHEABLE_LOOKUP_STATUSES


def _execute_single_prefetch_call(
    call: PrefetchCall,
    *,
    store: PrefetchStore,
    runner: Any,
    timeout_seconds: float,
) -> None:
    if not store.try_claim_in_flight(call.tool_id, call.arguments):
        return
    try:
        started = time.monotonic()
        res = runner.execute_tool(
            call.tool_id,
            kwargs=call.arguments,
            priority="prefetch",
            timeout_seconds=timeout_seconds,
        )
        elapsed_ms = (time.monotonic() - started) * 1000.0
        payload = res.result
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except ValueError:
                payload = None
        if res.ok and isinstance(payload, dict):
            if _is_cacheable_lookup_payload(payload):
                store.put(
                    PrefetchRecord(
                        tool_id=call.tool_id,
                        arguments=dict(call.arguments),
                        payload=payload,
                        duration_ms=elapsed_ms,
                        package_id=call.package_id,
                        is_bulk=call.is_bulk,
                        ok=True,
                    )
                )
            else:
                store.record_transient_skip()
                LOGGER.debug(
                    "Prefetch %s(%s) returned transient/error status; skipped cache",
                    call.tool_id,
                    call.arguments.get("method"),
                )
        else:
            store.record_transient_skip()
            LOGGER.debug(
                "Prefetch %s(%s) did not succeed (ok=%s); skipped cache",
                call.tool_id,
                call.arguments.get("method"),
                getattr(res, "ok", False),
            )
    except Exception:
        store.record_transient_skip()
        LOGGER.debug(
            "Prefetch %s(%s) raised unexpectedly; skipped cache",
            call.tool_id,
            call.arguments.get("method"),
            exc_info=True,
        )
    finally:
        store.release_in_flight(call.tool_id, call.arguments)


def execute_prefetch_for_requests(
    requests: Sequence[DomainValidationRequest],
    *,
    store: PrefetchStore,
    runner: Any,
    registry: Any | None = None,
    max_workers: int | None = None,
    timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Synchronously plan, coalesce, and execute prefetch calls for a set of requests."""
    by_package: dict[str, list[PrefetchPlanItem]] = defaultdict(list)
    for req in requests:
        pkg_id = req.validator_agent.package_id
        planner = _resolve_planner(pkg_id, registry=registry)
        if planner is None:
            continue
        for item in planner.plan_request(req):
            by_package[pkg_id].append(item)

    calls: list[PrefetchCall] = []
    planned_count = 0
    for pkg_id, items in by_package.items():
        planner = _resolve_planner(pkg_id, registry=registry)
        if planner is None:
            continue
        uncached = [item for item in items if not store.has_cached_match(item, planner)]
        planned_count += len(uncached)
        if uncached:
            calls.extend(planner.coalesce(uncached))

    store.record_bulk_coalesced(max(0, planned_count - len(calls)))
    effective_workers = max(1, max_workers or get_validation_prefetch_max_concurrency())
    effective_timeout = (
        get_validation_prefetch_timeout_seconds()
        if timeout_seconds is None
        else timeout_seconds
    )

    wall_start = time.monotonic()
    if calls:
        with ThreadPoolExecutor(
            max_workers=min(effective_workers, len(calls)),
            thread_name_prefix="val-prefetch",
        ) as pool:
            futs = [
                pool.submit(
                    _execute_single_prefetch_call,
                    call,
                    store=store,
                    runner=runner,
                    timeout_seconds=effective_timeout,
                )
                for call in calls
            ]
            wait_futures(futs)

    return {
        "planned_items": planned_count,
        "coalesced_calls": len(calls),
        "prefetch_wall_ms": round((time.monotonic() - wall_start) * 1000.0, 1),
        "store_stats": store.snapshot_stats(),
    }


def _extract_domain_envelope_from_materialized_payload(
    payload: Mapping[str, Any] | None,
    *,
    domain_pack: Any | None = None,
    envelope_id: str = "prefetch-preview",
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
            return DomainEnvelope(
                envelope_id=envelope_id,
                domain_pack_id=domain_pack.pack_id,
                domain_pack_version=domain_pack.version,
                status=DomainEnvelopeStatus.EXTRACTED,
                schema_ref=source.schema_ref,
                extracted_objects=list(source.curatable_objects),
                history=[],
                metadata={
                    "semantic_source": "domain_envelope.extracted_objects",
                    "extraction_summary": source.summary,
                    "extraction_metadata": source.metadata.model_dump(mode="json"),
                    "run_summary": source.run_summary.model_dump(mode="json"),
                },
            )
        except Exception:
            LOGGER.debug(
                "Prefetch failed to coerce DomainEnvelopeExtractionResult for %s",
                getattr(domain_pack, "pack_id", None),
                exc_info=True,
            )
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
) -> list[DomainValidationRequest]:
    """Materialize staged candidates purely in memory and derive their validator requests."""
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
    requests: list[DomainValidationRequest] = []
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
        except Exception:
            LOGGER.debug(
                "Prefetch candidate materialization skipped for %s (%s)",
                candidate_id,
                domain_pack_id,
                exc_info=True,
            )
            continue

        if not getattr(mat_result, "ok", False):
            continue
        domain_pack = adapter_registry.get_domain_pack_by_id(domain_pack_id)
        envelope = _extract_domain_envelope_from_materialized_payload(
            getattr(mat_result, "payload", None),
            domain_pack=domain_pack,
            envelope_id=f"prefetch:{workspace.run_id}:{candidate_id}",
        )
        if envelope is None:
            continue

        # Handle generic/custom profile validation or standard domain-pack bindings.
        profile_context = None
        if workspace.generic_profile is not None:
            try:
                from src.lib.domain_packs.profile_validation import (
                    resolve_envelope_profile_validation,
                    resolve_profile_validation,
                )
                target_pack = domain_pack or adapter_registry.get_domain_pack_by_id(
                    envelope.domain_pack_id
                )
                if target_pack is not None:
                    if workspace.execution_receipt is not None:
                        profile_context = resolve_profile_validation(
                            workspace.execution_receipt,
                            target_pack,
                            active_group_ids=authenticated_groups or (),
                            user_id=user_id,
                        )
                    else:
                        profile_context = resolve_envelope_profile_validation(
                            envelope,
                            target_pack,
                            active_group_ids=authenticated_groups or (),
                            user_id=user_id,
                        )
            except Exception:
                profile_context = None

        if profile_context is not None:
            validation_registry = profile_context.registry
            from src.lib.domain_packs.profile_validation import profile_dispatch_matches
            eligible_matches, _, _ = profile_dispatch_matches(
                envelope,
                profile_context,
                authenticated_groups=authenticated_groups,
            )
        else:
            validation_registry = pack_registries.get(envelope.domain_pack_id)
            if validation_registry is None:
                domain_pack = adapter_registry.get_domain_pack_by_id(envelope.domain_pack_id)
                if domain_pack is None:
                    continue
                validation_registry = DomainPackValidationRegistry.from_domain_pack(domain_pack)
                pack_registries[envelope.domain_pack_id] = validation_registry
            matches = validation_registry.match_bindings(
                envelope,
                states=[ValidationBindingState.ACTIVE],
            )
            eligible_matches, _, _ = resolve_group_scoped_validator_matches(
                list(_ordered_matches(matches)),
                authenticated_groups=authenticated_groups,
            )

        for match in eligible_matches:
            if not _binding_has_dispatch_contract(match.binding):
                continue
            selector_result = build_domain_validation_request(match)
            if selector_result.request is not None and not selector_result.findings:
                requests.append(selector_result.request)

    return requests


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
        self._timer: threading.Timer | None = None
        self._executor: ThreadPoolExecutor | None = None
        self._futures: set[Future[Any]] = set()
        self._closed = False
        self._draining = False

    def on_candidate_mutated(self, candidate_id: str, revision: int) -> None:
        with self._lock:
            if self._closed or self._draining:
                return
            self._pending[candidate_id] = revision
            self._schedule_flush_locked()

    def on_candidate_discarded(self, candidate_id: str) -> None:
        with self._lock:
            self._pending.pop(candidate_id, None)

    def on_candidates_removed(self, candidate_ids: Sequence[str]) -> None:
        with self._lock:
            for cid in candidate_ids:
                self._pending.pop(cid, None)

    def _schedule_flush_locked(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._coalesce_ms <= 0:
            timer = threading.Timer(0.0, self._flush)
        else:
            timer = threading.Timer(self._coalesce_ms / 1000.0, self._flush)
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
        with self._lock:
            self._timer = None
            if self._closed or self._draining or not self._pending:
                return
            batch = list(self._pending.items())
            self._pending.clear()

        try:
            registry = self._adapter_registry
            if registry is None:
                from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
                registry = load_curation_adapter_registry()
            requests = _plan_requests_for_staged_candidates(
                workspace=self._workspace,
                candidate_revisions=batch,
                evidence_records_provider=self._evidence_records_provider,
                authenticated_groups=self._authenticated_groups,
                user_id=self._user_id,
                adapter_registry=registry,
            )
            if not requests:
                return

            by_package: dict[str, list[PrefetchPlanItem]] = defaultdict(list)
            for req in requests:
                pkg_id = req.validator_agent.package_id
                planner = _resolve_planner(pkg_id, registry=registry)
                if planner is None:
                    continue
                for item in planner.plan_request(req):
                    by_package[pkg_id].append(item)

            calls: list[PrefetchCall] = []
            planned = 0
            for pkg_id, items in by_package.items():
                planner = _resolve_planner(pkg_id, registry=registry)
                if planner is None:
                    continue
                uncached = [item for item in items if not self.store.has_cached_match(item, planner)]
                planned += len(uncached)
                if uncached:
                    calls.extend(planner.coalesce(uncached))

            if not calls:
                return
            self.store.record_bulk_coalesced(max(0, planned - len(calls)))

            runner = self._runner_provider() if self._runner_provider is not None else None
            if runner is None:
                from src.lib.agent_studio.catalog_service import _get_package_tool_runner
                runner = _get_package_tool_runner()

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
                    )
                    self._futures.add(fut)
                    submitted.append(fut)
            for fut in submitted:
                fut.add_done_callback(self._discard_future)
        except Exception:
            LOGGER.debug("Background validation prefetch flush failed", exc_info=True)

    def _discard_future(self, fut: Future[Any]) -> None:
        with self._lock:
            self._futures.discard(fut)

    def drain_in_flight(self, *, timeout_seconds: float | None = None) -> PrefetchStore:
        """Stop queuing new prefetch work and briefly wait for already-running calls."""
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

        if active and wait_cap > 0.0:
            wait_futures(active, timeout=wait_cap)
        return self.store

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._draining = True
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending.clear()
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
    coordinator = ValidationPrefetchCoordinator(
        workspace=workspace,
        evidence_records_provider=evidence_records_provider,
        authenticated_groups=normalized_groups,
        user_id=user_id,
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
) -> int:
    """Seed matching cached prefetch payloads into CompactValidatorRuntime and provider_payload."""
    active_store = store or get_active_prefetch_store()
    if active_store is None or compact_runtime is None:
        return 0

    record_to_requests: dict[int, tuple[PrefetchRecord, list[str]]] = {}
    for req in requests:
        planner = _resolve_planner(req.validator_agent.package_id, registry=registry)
        if planner is None:
            continue
        for item in planner.plan_request(req):
            rec = active_store.get(item.tool_id, item.arguments) or active_store.find_bulk_match(item, planner)
            if rec is None or not rec.ok:
                continue
            bucket = record_to_requests.get(id(rec))
            if bucket is None:
                record_to_requests[id(rec)] = (rec, [req.request_id])
            elif req.request_id not in bucket[1]:
                bucket[1].append(req.request_id)

    if not record_to_requests:
        return 0

    seeded_views: list[dict[str, Any]] = []
    seeded_req_ids: set[str] = set()
    for rec, req_ids in record_to_requests.values():
        try:
            view = compact_runtime.seed_prefetched_lookup(
                req_ids,
                tool_name=rec.tool_id,
                arguments=rec.arguments,
                payload=rec.payload,
            )
            seeded_views.append(view)
            seeded_req_ids.update(req_ids)
        except Exception as exc:
            LOGGER.warning(
                "Skipping incompatible prefetched lookup %s(%s): %s",
                rec.tool_id,
                rec.arguments.get("method"),
                exc,
            )

    if not seeded_views:
        return 0

    active_store.record_seeded_requests(len(seeded_req_ids))
    provider_payload["prefetched_lookups"] = seeded_views
    existing = provider_payload.get("instructions")
    if isinstance(existing, str):
        provider_payload["instructions"] = existing + " " + PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION
    return len(seeded_views)
