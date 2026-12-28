"""Project-agnostic unit tests for core deterministic background validation prefetch."""

from __future__ import annotations

import json
import subprocess
import threading
import time
from types import SimpleNamespace
from typing import Any, Sequence
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from sqlalchemy.exc import OperationalError, TimeoutError as DatabaseTimeoutError

from src.lib.agent_studio.profile_conformance import ProfileIdentityError
from src.lib.curation_workspace.adapter_registry import CurationAdapterRegistry
from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord, DecisionContract
from src.lib.domain_packs.compact_runtime import CapturedValidatorLookup, CompactValidatorRuntime
from src.lib.domain_packs.validation_prefetch import (
    PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION,
    PrefetchCall,
    PrefetchPlanItem,
    PrefetchRecord,
    PrefetchStore,
    ValidationPrefetchCoordinator,
    _execute_single_prefetch_call,
    _plan_requests_for_staged_candidates,
    active_prefetch_store,
    attach_prefetched_lookups,
    attach_validation_prefetch_coordinator,
    build_prefetch_developer_grounding_instruction,
    canonical_query_key,
    execute_prefetch_for_requests,
    get_active_prefetch_store,
)
from src.lib.openai_agents.config import (
    get_validation_prefetch_coalesce_ms,
    get_validation_prefetch_drain_wait_seconds,
    get_validation_prefetch_enabled,
    get_validation_prefetch_max_concurrency,
    get_validation_prefetch_search_limit,
    get_validation_prefetch_timeout_seconds,
)
from src.lib.openai_agents.extraction_builder_workspace import (
    CANDIDATE_STATUS_DRAFT,
    CANDIDATE_STATUS_VALID,
    ExtractionBuilderWorkspace,
    reset_staging_owner,
    set_staging_owner,
)
from src.lib.packages.package_runner import PackageRunnerError, PackageToolExecutionResult
from src.lib.packages.worker_pool import WorkerExecutionAborted
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidatorCandidate,
    ValidatorLookupAttempt,
)
from tests.sdk_tool_context_support import tool_context

FIXTURE_PACKAGE_ID = "org.fixture"


def _allow_all_policies(_tool_ids) -> None:
    return None


class _FixturePrefetchPlanner:
    """Minimal project-agnostic planner used to test core prefetch mechanics."""

    def plan_request(self, request: DomainValidationRequest) -> list[PrefetchPlanItem]:
        inputs = {**(request.target.input_values or {}), **(request.selected_inputs or {})}
        if request.validator_agent.agent_id == "entity_lookup":
            symbol = str(inputs.get("symbol") or "").strip()
            group = str(inputs.get("scope") or "").strip()
            if symbol:
                args = {"method": "search_entity", "symbol": symbol}
                if group:
                    args["scope"] = group
                return [
                    PrefetchPlanItem(
                        tool_id="fixture_lookup_tool",
                        arguments=args,
                        request_id=request.request_id,
                        package_id=FIXTURE_PACKAGE_ID,
                        bulk_family="entity_search",
                        bulk_group=group,
                        bulk_value=symbol,
                    )
                ]
        elif request.validator_agent.agent_id == "scope_lookup":
            scope = str(inputs.get("scope") or "").strip()
            if scope:
                return [
                    PrefetchPlanItem(
                        tool_id="fixture_lookup_tool",
                        arguments={"method": "get_scope", "scope": scope},
                        request_id=request.request_id,
                        package_id=FIXTURE_PACKAGE_ID,
                    )
                ]
        return []

    def coalesce(self, items: Sequence[PrefetchPlanItem]) -> list[PrefetchCall]:
        grouped: dict[str, list[PrefetchPlanItem]] = {}
        singles: list[PrefetchPlanItem] = []
        for it in items:
            if it.bulk_family == "entity_search" and it.bulk_value:
                grouped.setdefault(it.bulk_group or "", []).append(it)
            else:
                singles.append(it)
        calls: list[PrefetchCall] = []
        for grp, grp_items in grouped.items():
            vals = list(dict.fromkeys(it.bulk_value for it in grp_items if it.bulk_value))
            owners = frozenset(it.owner_revision for it in grp_items if it.owner_revision is not None)
            if len(vals) >= 2:
                args: dict[str, Any] = {"method": "search_entity_bulk", "symbols": vals}
                if grp:
                    args["scope"] = grp
                calls.append(
                    PrefetchCall(
                        "fixture_lookup_tool",
                        args,
                        FIXTURE_PACKAGE_ID,
                        is_bulk=True,
                        owner_revisions=owners,
                    )
                )
            else:
                singles.extend(grp_items)
        by_key: dict[str, list[PrefetchPlanItem]] = {}
        for it in singles:
            by_key.setdefault(canonical_query_key(it.tool_id, it.arguments), []).append(it)
        for grouped_singles in by_key.values():
            rep = grouped_singles[0]
            owners = frozenset(it.owner_revision for it in grouped_singles if it.owner_revision is not None)
            calls.append(
                PrefetchCall(
                    rep.tool_id,
                    dict(rep.arguments),
                    FIXTURE_PACKAGE_ID,
                    is_bulk=False,
                    owner_revisions=owners,
                )
            )
        return calls

    def matches_bulk_record(self, item: PrefetchPlanItem, record: PrefetchRecord) -> bool:
        if item.bulk_family != "entity_search" or record.arguments.get("method") != "search_entity_bulk":
            return False
        return (record.arguments.get("scope") or "") == (item.bulk_group or "") and item.bulk_value in (
            record.arguments.get("symbols") or []
        )


def _req(request_id: str, agent_id: str, selected_inputs: dict[str, Any]) -> DomainValidationRequest:
    return DomainValidationRequest(
        request_id=request_id,
        validator_binding_id=f"binding_{agent_id}",
        validator_agent={"package_id": FIXTURE_PACKAGE_ID, "agent_id": agent_id},
        target={"domain_pack_id": "fixture.pack", "object_id": f"obj_{request_id}"},
        selected_inputs=selected_inputs,
        expected_result_fields={"identifier": "id"},
    )


def _registry_with_fixture_planner() -> CurationAdapterRegistry:
    registry = CurationAdapterRegistry()
    registry.register_validation_prefetch_planner(
        package_id=FIXTURE_PACKAGE_ID,
        planner=_FixturePrefetchPlanner(),
    )
    return registry


def _fake_runner_factory(responses: dict[str, Any], calls: list[dict[str, Any]], *, delay: float = 0.0):
    lock = threading.Lock()

    class _FakeRunner:
        def execute_tool(
            self,
            tool_id: str,
            *,
            kwargs: dict[str, Any] | None = None,
            priority: str = "normal",
            timeout_seconds: float | None = None,
        ):
            if delay:
                time.sleep(delay)
            args = dict(kwargs or {})
            with lock:
                calls.append(
                    {
                        "tool_id": tool_id,
                        "kwargs": args,
                        "priority": priority,
                        "timeout_seconds": timeout_seconds,
                    }
                )
            method = str(args.get("method") or "")
            payload = responses.get(method, {"status": "ok", "data": []})
            if isinstance(payload, Exception):
                raise payload
            if callable(payload):
                payload = payload(args)
            return SimpleNamespace(ok=True, result=payload)

    return _FakeRunner()


def test_validation_prefetch_config_defaults_and_env_overrides(monkeypatch):
    for var in (
        "VALIDATION_PREFETCH_ENABLED",
        "VALIDATION_PREFETCH_MAX_CONCURRENCY",
        "VALIDATION_PREFETCH_COALESCE_MS",
        "VALIDATION_PREFETCH_TIMEOUT_SECONDS",
        "VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS",
        "VALIDATION_PREFETCH_SEARCH_LIMIT",
    ):
        monkeypatch.delenv(var, raising=False)

    assert get_validation_prefetch_enabled() is True
    assert get_validation_prefetch_max_concurrency() == 2
    assert get_validation_prefetch_coalesce_ms() == 200
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0
    assert get_validation_prefetch_search_limit() == 20

    monkeypatch.setenv("VALIDATION_PREFETCH_ENABLED", "false")
    monkeypatch.setenv("VALIDATION_PREFETCH_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("VALIDATION_PREFETCH_COALESCE_MS", "0")
    monkeypatch.setenv("VALIDATION_PREFETCH_TIMEOUT_SECONDS", "nan")
    monkeypatch.setenv("VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS", "-5")
    monkeypatch.setenv("VALIDATION_PREFETCH_SEARCH_LIMIT", "12")

    assert get_validation_prefetch_enabled() is False
    assert get_validation_prefetch_max_concurrency() == 4
    assert get_validation_prefetch_coalesce_ms() == 0
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0
    assert get_validation_prefetch_search_limit() == 12


def test_attach_validation_prefetch_coordinator_respects_kill_switch(monkeypatch):
    monkeypatch.setenv("VALIDATION_PREFETCH_ENABLED", "false")
    ws = ExtractionBuilderWorkspace(run_id="run-disabled")
    assert attach_validation_prefetch_coordinator(ws, evidence_records_provider=lambda: []) is None


def test_compact_runtime_seed_prefetched_lookup_enables_single_turn_assembly():
    def _contract(rid: str) -> DecisionContract:
        return DecisionContract(
            DomainValidationRequest(
                request_id=rid,
                validator_binding_id="identity",
                validator_agent={"package_id": FIXTURE_PACKAGE_ID, "agent_id": "identity"},
                target={"domain_pack_id": "fixture.pack", "object_id": rid},
                expected_result_fields={"identifier": "identity.id"},
            ),
            profile_mapped=True,
        )

    def _adapter(contract, name, arguments, payload, *, request_scoped: bool = False):
        assert not request_scoped  # These seeds carry the full provider payload.
        return CapturedValidatorLookup(
            attempt=ValidatorLookupAttempt(
                provider=name,
                method=arguments["method"],
                query=arguments,
                result_count=len(payload["data"]),
                outcome="success",
            ),
            records=[
                CanonicalValidatorRecord(
                    candidate=ValidatorCandidate(value=row["id"], label=row["symbol"]),
                    values={"identifier": row["id"]},
                )
                for row in payload["data"]
                if row["request"] == contract.request.request_id
            ],
        )

    runtime = CompactValidatorRuntime([_contract("r1"), _contract("r2")], _adapter)
    view = runtime.seed_prefetched_lookup(
        ["r1", "r2"],
        tool_name="fixture_lookup_tool",
        arguments={"method": "search_entity_bulk", "symbols": ["Alpha", "Beta"]},
        payload={
            "data": [
                {"request": "r1", "id": "EX:101", "symbol": "Alpha"},
                {"request": "r2", "id": "EX:202", "symbol": "Beta"},
            ]
        },
        call_id="prefetch:fixed",
    )

    assert view["lookup_ref"] == "prefetch:fixed"
    assert view["tool_name"] == "fixture_lookup_tool"
    refs = {row["request_id"]: row["record_ref"] for row in view["result"]["validator_record_refs"]}
    assembled = runtime.assemble_batch(
        [
            {
                "request_id": "r1",
                "status": "resolved",
                "explanation": "Matched Alpha.",
                "candidates": [{"record_ref": refs["r1"], "disposition": "selected", "explanation": "Exact."}],
                "slots": {"identifier": {"kind": "record", "record_ref": refs["r1"], "field": "identifier"}},
            },
            {
                "request_id": "r2",
                "status": "resolved",
                "explanation": "Matched Beta.",
                "candidates": [{"record_ref": refs["r2"], "disposition": "selected", "explanation": "Exact."}],
                "slots": {"identifier": {"kind": "record", "record_ref": refs["r2"], "field": "identifier"}},
            },
        ]
    )
    assert [res.resolved_values["identifier"] for res in assembled] == ["EX:101", "EX:202"]
    assert all(res.lookup_attempts[0].method == "search_entity_bulk" for res in assembled)

    with pytest.raises(ValueError, match="reserved"):
        runtime.seed_prefetched_lookup(
            ["r1"],
            tool_name="fixture_lookup_tool",
            arguments={"method": "search_entity"},
            payload={"validator_record_refs": []},
        )

    # Atomicity: an invalid view_payload must fail BEFORE mutating the workspace ledger,
    # allowing a subsequent valid seed with the same call_id to succeed cleanly.
    atomic_runtime = CompactValidatorRuntime([_contract("r1")], _adapter)
    with pytest.raises(ValueError, match="reserved"):
        atomic_runtime.seed_prefetched_lookup(
            ["r1"],
            tool_name="fixture_lookup_tool",
            arguments={"method": "search_entity"},
            payload={"data": [{"request": "r1", "id": "EX:1", "symbol": "Alpha"}]},
            view_payload={"validator_record_refs": []},
            call_id="prefetch:atomic",
        )
    assert atomic_runtime.workspace._lookups["r1"] == []
    atomic_view = atomic_runtime.seed_prefetched_lookup(
        ["r1"],
        tool_name="fixture_lookup_tool",
        arguments={"method": "search_entity"},
        payload={"data": [{"request": "r1", "id": "EX:1", "symbol": "Alpha"}]},
        call_id="prefetch:atomic",
    )
    assert atomic_view["lookup_ref"] == "prefetch:atomic"

    # Overlapping batch seed: duplicate call_id on r2 must fail BEFORE mutating r1!
    overlap_rt = CompactValidatorRuntime([_contract("r1"), _contract("r2")], _adapter)
    overlap_rt.seed_prefetched_lookup(
        ["r2"],
        tool_name="fixture_lookup_tool",
        arguments={"method": "search_entity"},
        payload={"data": [{"request": "r2", "id": "EX:2", "symbol": "Beta"}]},
        call_id="prefetch:shared",
    )
    with pytest.raises(ValueError, match="already registered"):
        overlap_rt.seed_prefetched_lookup(
            ["r1", "r2"],
            tool_name="fixture_lookup_tool",
            arguments={"method": "search_entity"},
            payload={"data": [{"request": "r1", "id": "EX:1", "symbol": "Alpha"}]},
            call_id="prefetch:shared",
        )
    assert overlap_rt.workspace._lookups["r1"] == []


def test_non_cacheable_error_blocked_source_failed_partial_attempts_and_all_transient_bulk_outcomes_are_skipped():
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_entity": {"status": "error", "lookup_status": "blocked", "message": "db down"},
            "get_scope": {
                "status": "ok",
                "lookup_status": "ok",
                "data": [{"scope": "ORG_A"}],
                "lookup_attempts": [{"stage": "taxon_b", "lookup_status": "transient"}],
            },
            "search_entity_bulk": {
                "status": "ok",
                "data": {"items": [{"input": "A", "lookup_status": "transient"}, {"input": "B", "status": "detail_failure"}]},
            },
        },
        calls,
    )
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()

    reqs = [
        _req("r1", "entity_lookup", {"symbol": "Alpha", "scope": "ORG_A"}),
        _req("r2", "scope_lookup", {"scope": "ORG_A"}),
        _req("r3", "entity_lookup", {"symbol": "A", "scope": "ORG_B"}),
        _req("r4", "entity_lookup", {"symbol": "B", "scope": "ORG_B"}),
    ]
    execute_prefetch_for_requests(
        reqs,
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )
    assert store.snapshot_stats()["skipped_transient"] == 3
    assert store.snapshot_stats()["executed_calls"] == 0


@pytest.fixture
def prefetch_report(monkeypatch):
    report = Mock()
    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", report)
    return report


def _assert_prefetch_report(report, operation, failure_type):
    report.assert_called_once()
    (exc,) = report.call_args.args
    assert exc.__traceback__ is not None
    assert exc.__cause__ is exc.__context__ is None
    assert str(exc) == f"Background validation prefetch failed ({operation})"
    assert report.call_args.kwargs == {
        "component": "validation_prefetch",
        "operation": operation,
        "context": {"type": failure_type},
        "include_request": False,
    }


@pytest.mark.parametrize("code", [
    "lookup_provider_mapping_failed", "lookup_client_initialization_failed", None, "policy_denied",
])
@pytest.mark.parametrize("is_bulk", [False, True])
@pytest.mark.parametrize("reporter_raises", [True, False])
def test_blocked_prefetch_only_reports_configuration_failures(prefetch_report, code, is_bulk, reporter_raises):
    if reporter_raises:
        prefetch_report.side_effect = RuntimeError("private reporter error")
    payload = {
        "status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
        "message": "private provider error",
    }
    if code is not None:
        payload["lookup_failure_code"] = code
    result = PackageToolExecutionResult(ok=True, result=json.dumps(payload) if is_bulk else payload)
    store = PrefetchStore()
    call = PrefetchCall("fixture", {"query": "private query"}, FIXTURE_PACKAGE_ID, is_bulk=is_bulk)
    _execute_single_prefetch_call(
        call, store=store, runner=SimpleNamespace(execute_tool=Mock(return_value=result)),
        timeout_seconds=1, tool_policy_checker=_allow_all_policies,
    )
    if code in (None, "policy_denied"):
        prefetch_report.assert_not_called()
    else:
        _assert_prefetch_report(prefetch_report, f"prefetch_{code}", code)
    assert store.get(call.tool_id, call.arguments) is None
    assert store.snapshot_stats()["skipped_transient"] == 1


@pytest.mark.parametrize("transient_attempt", [True, False])
@pytest.mark.parametrize("reporter_raises", [True, False])
def test_partial_bulk_outage_reports_once_without_changing_cache_eligibility(
    prefetch_report, transient_attempt, reporter_raises,
):
    if reporter_raises:
        prefetch_report.side_effect = RuntimeError("private reporter error")
    payload = {
        "status": "ok", "lookup_status": "success", "failure_classification": None,
        "partial_source_failure": True, "count": 1,
        "data": {"items": [
            {"lookup_status": "success", "results": [{"id": "private record"}]},
            {"lookup_status": "transient", "error": "SELECT private_sql"},
            {"lookup_status": "transient", "error": "private provider response"},
        ]},
    }
    if transient_attempt:
        payload["lookup_attempts"] = [{"lookup_status": "transient"}]
    result = PackageToolExecutionResult(ok=True, result=json.dumps(payload) if transient_attempt else payload)
    store = PrefetchStore()
    call = PrefetchCall("fixture", {"symbols": ["private query"]}, FIXTURE_PACKAGE_ID, is_bulk=True)
    _execute_single_prefetch_call(
        call, store=store, runner=SimpleNamespace(execute_tool=Mock(return_value=result)),
        timeout_seconds=1, tool_policy_checker=_allow_all_policies,
    )
    _assert_prefetch_report(prefetch_report, "prefetch_lookup_partial_failure", "lookup_partial_source_failure")
    cached = store.get(call.tool_id, call.arguments)
    if transient_attempt:
        assert cached is None
        assert store.snapshot_stats()["skipped_transient"] == 1
    else:
        assert cached is not None and cached.payload == payload
        assert store.snapshot_stats()["skipped_transient"] == 0


def test_bulk_hit_with_ordinary_miss_stays_quiet(prefetch_report):
    payload = {
        "status": "ok", "lookup_status": "success", "failure_classification": None,
        "data": {"resolution_status": "partial", "items": [
            {"lookup_status": "success"}, {"lookup_status": "not_found"},
        ]},
    }
    result = PackageToolExecutionResult(ok=True, result=payload)
    store = PrefetchStore()
    call = PrefetchCall("fixture", {"symbols": ["a", "b"]}, FIXTURE_PACKAGE_ID, is_bulk=True)
    _execute_single_prefetch_call(
        call, store=store, runner=SimpleNamespace(execute_tool=Mock(return_value=result)),
        timeout_seconds=1, tool_policy_checker=_allow_all_policies,
    )
    prefetch_report.assert_not_called()
    cached = store.get(call.tool_id, call.arguments)
    assert cached is not None and cached.payload == payload


@pytest.mark.parametrize("code", [
    "bootstrap_failure", "bad_runner_response", "import_failure", "invalid_request",
    "tool_not_found", "execution_failure",
])
def test_prefetch_worker_failure_reports_only_runner_code(code, prefetch_report):
    result = PackageToolExecutionResult(
        ok=False, error=PackageRunnerError(code, "private message", {"traceback": "private trace"}),
        stdout="private stdout", stderr="private stderr",
    )
    store = PrefetchStore()
    _execute_single_prefetch_call(
        PrefetchCall("private_tool", {"method": "private_method"}, FIXTURE_PACKAGE_ID),
        store=store, runner=SimpleNamespace(execute_tool=Mock(return_value=result)),
        timeout_seconds=1, tool_policy_checker=_allow_all_policies,
    )
    _assert_prefetch_report(prefetch_report, "prefetch_worker_failed", code)
    assert store.snapshot_stats()["skipped_transient"] == 1
    assert store.snapshot_stats()["executed_calls"] == 0


class _PrivateWorkerName(Exception):
    pass


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_raises", [False, True])
@pytest.mark.parametrize("response, operation, failure_type", [
    (_PrivateWorkerName("private worker output"), "prefetch_worker_failed", "Exception"),
    ({
        "status": "error", "lookup_status": "transient", "failure_classification": "transient",
        "message": "SELECT private_sql FROM private_provider",
        "lookup_attempts": [{"attempted_query": {"scope": "private argument"}}],
    }, "prefetch_lookup_dependency_failure", "lookup_dependency_failure"),
])
async def test_prefetch_failure_allows_live_lookup(
    prefetch_report, caplog, response, operation, failure_type, reporter_raises,
):
    if reporter_raises:
        prefetch_report.side_effect = RuntimeError("private reporter failure")
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()
    request = _req("private_request", "scope_lookup", {"scope": "private argument"})
    arguments = {"method": "get_scope", "scope": "private argument"}

    runner = _fake_runner_factory({"get_scope": response}, [])
    with caplog.at_level("DEBUG", logger="src.lib.domain_packs.validation_prefetch"):
        _execute_single_prefetch_call(
            PrefetchCall("fixture_lookup_tool", arguments, FIXTURE_PACKAGE_ID),
            store=store, runner=runner, timeout_seconds=1, tool_policy_checker=_allow_all_policies,
        )
    _assert_prefetch_report(prefetch_report, operation, failure_type)
    assert "private" not in caplog.text.lower()
    assert store.snapshot_stats()["skipped_transient"] == 1
    assert store.snapshot_stats()["executed_calls"] == 0
    assert store.try_claim_in_flight("fixture_lookup_tool", arguments)
    store.release_in_flight("fixture_lookup_tool", arguments)

    attempt = ValidatorLookupAttempt(
        provider="fixture_lookup_tool", method="get_scope", query=arguments, result_count=0, outcome="success",
    )
    runtime = CompactValidatorRuntime(
        [DecisionContract(request, profile_mapped=True)],
        Mock(return_value=CapturedValidatorLookup(attempt=attempt, records=[])),
    )
    payload = {}
    assert attach_prefetched_lookups(
        runtime, payload, [request], store=store, registry=registry, tool_policy_checker=_allow_all_policies,
    ) == []
    assert "prefetched_lookups" not in payload
    tool = runtime.wrap_lookup_tool(SimpleNamespace(
        name="fixture_lookup_tool", params_json_schema={"type": "object"},
        on_invoke_tool=AsyncMock(return_value={"status": "ok", "data": []}),
    ))
    await tool.on_invoke_tool(tool_context(tool.name), json.dumps(arguments))
    assert runtime.workspace.lookup_attempts(request.request_id) == [attempt]


@pytest.mark.parametrize("outcome, skips", [
    (PackageToolExecutionResult(ok=False, error=PackageRunnerError(
        "execution_failure", "private", {"timeout_seconds": 1})), 1),
    (TimeoutError("private"), 1),
    (subprocess.TimeoutExpired("private", 1), 1),
    (WorkerExecutionAborted("private"), 0),
    (PackageToolExecutionResult(ok=False, error=PackageRunnerError("execution_aborted", "private")), 0),
    (PackageToolExecutionResult(ok=False, error=PackageRunnerError("private_unknown_code", "private")), 1),
    (PackageToolExecutionResult(ok=True, result={"status": "ok", "data": []}), 0),
    (PackageToolExecutionResult(ok=True, result={
        "status": "success", "lookup_status": "not_found", "failure_classification": "not_found", "data": [],
    }), 0),
])
def test_prefetch_worker_expected_outcomes_stay_quiet(outcome, skips, prefetch_report):
    store = PrefetchStore()
    _execute_single_prefetch_call(
        PrefetchCall("tool", {}, FIXTURE_PACKAGE_ID),
        store=store, runner=SimpleNamespace(execute_tool=Mock(side_effect=[outcome])),
        timeout_seconds=1, tool_policy_checker=_allow_all_policies,
    )
    prefetch_report.assert_not_called()
    assert store.snapshot_stats()["skipped_transient"] == skips
    assert store.snapshot_stats()["executed_calls"] == int(getattr(outcome, "ok", False))


def test_tool_policy_and_allowed_tool_names_enforce_execution_and_seeding_boundaries(prefetch_report):
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory({"get_scope": {"status": "ok", "data": [{"scope": "ORG_A"}]}}, calls)
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()
    r_scope = _req("r1", "scope_lookup", {"scope": "ORG_A"})

    def _deny_policy(_tool_ids):
        raise ValueError("Missing ToolPolicy for registered tool(s): fixture_lookup_tool")

    execute_prefetch_for_requests(
        [r_scope],
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_deny_policy,
    )
    assert calls == []
    assert store.snapshot_stats()["skipped_policy"] == 1

    # Now allow execution, then verify attach_prefetched_lookups rejects tools not bound to the validator.
    execute_prefetch_for_requests(
        [r_scope],
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )
    assert len(calls) == 1

    def _adapter(contract, name, arguments, payload, *, request_scoped: bool = False):
        return CapturedValidatorLookup(
            attempt=ValidatorLookupAttempt(
                provider=name, method=arguments["method"], query=arguments, result_count=1, outcome="success",
            ),
            records=[],
        )

    compact_runtime = CompactValidatorRuntime([DecisionContract(r_scope, profile_mapped=True)], _adapter)
    payload: dict[str, Any] = {}
    assert (
        attach_prefetched_lookups(
            compact_runtime,
            payload,
            [r_scope],
            store=store,
            registry=registry,
            allowed_tool_names={"different_tool"},
            tool_policy_checker=_allow_all_policies,
        )
        == []
    )
    assert "prefetched_lookups" not in payload
    assert (
        attach_prefetched_lookups(
            compact_runtime,
            payload,
            [r_scope],
            store=store,
            registry=registry,
            allowed_tool_names={"fixture_lookup_tool"},
            tool_policy_checker=_deny_policy,
        )
        == []
    )
    assert "prefetched_lookups" not in payload
    prefetch_report.assert_not_called()


def test_attach_prefetched_lookups_does_not_duplicate_instructions_and_scopes_partial_batches():
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_entity_bulk": {
                "status": "ok",
                "data": [
                    {"id": "EX:101", "symbol": "Alpha"},
                    {"id": "EX:202", "symbol": "Beta"},
                ],
            }
        },
        calls,
    )
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()
    r1 = _req("r1", "entity_lookup", {"symbol": "Alpha", "scope": "ORG_A"})
    r2 = _req("r2", "entity_lookup", {"symbol": "Beta", "scope": "ORG_A"})
    r3 = _req("r3", "entity_lookup", {"symbol": "Gamma", "scope": "ORG_A"})
    execute_prefetch_for_requests(
        [r1, r2],
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )

    def _adapter(contract, name, arguments, payload, *, request_scoped: bool = False):
        wanted = contract.request.selected_inputs["symbol"]
        return CapturedValidatorLookup(
            attempt=ValidatorLookupAttempt(
                provider=name, method=arguments["method"], query=arguments,
                result_count=len(payload["data"]), outcome="success",
            ),
            records=[
                CanonicalValidatorRecord(
                    candidate=ValidatorCandidate(value=row["id"], label=row["symbol"]),
                    values={"identifier": row["id"]},
                )
                for row in payload["data"]
                if row["symbol"] == wanted
            ],
        )

    compact_runtime = CompactValidatorRuntime(
        [
            DecisionContract(r1, profile_mapped=True),
            DecisionContract(r2, profile_mapped=True),
            DecisionContract(r3, profile_mapped=True),
        ],
        _adapter,
    )
    provider_payload: dict[str, Any] = {"instructions": "Base."}
    with active_prefetch_store(store):
        assert get_active_prefetch_store() is store
        seeded = attach_prefetched_lookups(
            compact_runtime,
            provider_payload,
            [r1, r2, r3],
            registry=registry,
            allowed_tool_names={"fixture_lookup_tool"},
            tool_policy_checker=_allow_all_policies,
        )
    assert get_active_prefetch_store() is None
    assert seeded == ["r1", "r2"]
    assert provider_payload["instructions"] == "Base."
    assert len(provider_payload["prefetched_lookups"]) == 1
    scoped_instruction = build_prefetch_developer_grounding_instruction(
        seeded,
        all_request_ids=["r1", "r2", "r3"],
    )
    assert PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION in scoped_instruction
    assert "r1, r2" in scoped_instruction
    assert "r3" in scoped_instruction
    assert "standard validation rules" in scoped_instruction
    assert "still need to run" not in scoped_instruction


def test_workspace_observer_fires_for_valid_candidates_and_skips_finalize_envelopes():
    events: list[tuple[str, Any]] = []

    class _Observer:
        def on_candidate_mutated(self, candidate_id: str, revision: int) -> None:
            events.append(("mutated", candidate_id, revision))

        def on_candidate_discarded(self, candidate_id: str) -> None:
            events.append(("discarded", candidate_id))

        def on_candidates_removed(self, candidate_ids: tuple[str, ...]) -> None:
            events.append(("removed", candidate_ids))

    ws = ExtractionBuilderWorkspace(run_id="obs-run")
    ws.set_mutation_observer(_Observer())

    owner_token = set_staging_owner("writer-1")
    try:
        # Real builders stage accepted candidates with CANDIDATE_STATUS_VALID.
        c1 = ws.stage_candidate(
            id_prefix="item",
            pending_ref_id="p1",
            staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Alpha"},
            status=CANDIDATE_STATUS_VALID,
        )
        c2 = ws.stage_candidate(
            id_prefix="item",
            pending_ref_id="p2",
            staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Beta"},
            status=CANDIDATE_STATUS_DRAFT,
        )
    finally:
        reset_staging_owner(owner_token)

    ws.discard_candidate(c1.candidate_id, reason="duplicate")
    ws.remove_candidates_staged_by("writer-1", reason="retry")

    # Finalize envelopes carrying extracted_objects / curatable_objects must NOT trigger prefetch.
    ws.upsert_candidate(
        candidate_id="finalize-1",
        staged_fields={"domain_pack_id": "fixture.pack", "extracted_objects": []},
        status=CANDIDATE_STATUS_VALID,
    )
    ws.upsert_candidate(
        candidate_id="finalize-2",
        staged_fields={"domain_pack_id": "fixture.pack", "curatable_objects": []},
        status=CANDIDATE_STATUS_VALID,
    )

    assert events == [
        ("mutated", c1.candidate_id, 1),
        ("mutated", c2.candidate_id, 1),
        ("discarded", c1.candidate_id),
        ("removed", (c1.candidate_id, c2.candidate_id)),
    ]


def test_drain_in_flight_cancels_queued_unstarted_futures_and_bounds_wait():
    started_first = threading.Event()
    release_first = threading.Event()
    executed_symbols: list[str] = []

    class _BlockingRunner:
        def execute_tool(self, tool_id, *, kwargs=None, priority="normal", timeout_seconds=None):
            sym = (kwargs or {}).get("symbol")
            executed_symbols.append(str(sym))
            if sym == "First":
                started_first.set()
                release_first.wait(timeout=3.0)
            return SimpleNamespace(ok=True, result={"status": "ok", "data": []})

    ws = ExtractionBuilderWorkspace(run_id="drain-queue-run")
    coord = ValidationPrefetchCoordinator(
        workspace=ws,
        evidence_records_provider=lambda: [],
        runner_provider=lambda: _BlockingRunner(),
        adapter_registry=_registry_with_fixture_planner(),
        tool_policy_checker=_allow_all_policies,
        coalesce_ms=0,
        max_concurrency=1,
    )
    try:
        # Submit 2 calls to a 1-worker executor: First starts running, Second stays queued.
        with coord._lock:
            ex = coord._get_executor_locked()
            f1 = ex.submit(
                _execute_single_prefetch_call,
                PrefetchCall("fixture_lookup_tool", {"method": "search_entity", "symbol": "First"}),
                store=coord.store,
                runner=_BlockingRunner(),
                timeout_seconds=5.0,
                tool_policy_checker=_allow_all_policies,
            )
            f2 = ex.submit(
                _execute_single_prefetch_call,
                PrefetchCall("fixture_lookup_tool", {"method": "search_entity", "symbol": "Second"}),
                store=coord.store,
                runner=_BlockingRunner(),
                timeout_seconds=5.0,
                tool_policy_checker=_allow_all_policies,
            )
            coord._futures.update({f1, f2})

        assert started_first.wait(timeout=2.0)
        t0 = time.monotonic()
        coord.drain_in_flight(timeout_seconds=0.05)
        assert time.monotonic() - t0 < 0.5
        assert f2.cancelled()
        release_first.set()
        f1.result(timeout=2.0)
        assert executed_symbols == ["First"]
    finally:
        release_first.set()
        coord.close()


@pytest.mark.parametrize("failure, expected_type", [
    (None, None),
    (ProfileIdentityError("private profile mismatch"), None),
    (OperationalError("SELECT private_sql", {"id": "private param"}, RuntimeError("private")), "OperationalError"),
    (DatabaseTimeoutError("private pool timeout"), "TimeoutError"),
    (TimeoutError("private connection timeout"), "TimeoutError"),
    (RuntimeError("private resolution failure"), "RuntimeError"),
])
def test_closed_profile_resolution_skips_without_open_registry(
    monkeypatch, prefetch_report, caplog, failure, expected_type,
):
    from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry

    open_fallback_called = False

    def _forbid_open_registry(*args, **kwargs):
        nonlocal open_fallback_called
        open_fallback_called = True
        raise AssertionError("Closed profile must never fall back to open generic registry")

    monkeypatch.setattr(DomainPackValidationRegistry, "from_domain_pack", classmethod(_forbid_open_registry))

    load_profile = Mock(side_effect=failure)
    monkeypatch.setattr("src.lib.curation_workspace.execution_contracts.load_receipt_profile", load_profile)
    prefetch_report.side_effect = RuntimeError("private reporter failure")
    caplog.set_level("DEBUG", logger="src.lib.domain_packs.validation_prefetch")
    receipt = {
        "agent_id": uuid4(), "agent_key": "ca_private", "agent_revision_id": uuid4(),
        "revision": 1, "fingerprint": "sha256:" + "a" * 64,
        "output_contract": {
            "output_state": "structured_extraction", "output_mode": "profile_bound_generic",
            "generic_profile_ref": {
                "profile_id": uuid4(), "profile_revision_id": uuid4(),
                "revision": 1, "fingerprint": "sha256:" + "b" * 64,
            },
        },
    }
    ws = ExtractionBuilderWorkspace(
        run_id="closed-profile-run",
        generic_profile=SimpleNamespace(profile_id="prof-1", require_candidate=lambda *a, **kw: None),
        execution_receipt=receipt if failure is not None else {"invalid": "receipt"},
    )
    c = ws.stage_candidate(
        id_prefix="rec",
        pending_ref_id="p1",
        staged_fields={"domain_pack_id": "generic", "value": "Alpha"},
        status=CANDIDATE_STATUS_VALID,
    )

    registry = Mock()
    registry.get_domain_pack_by_id.return_value = SimpleNamespace(pack_id="generic")
    registry.get_builder_candidate_materializer_by_id.return_value.return_value = SimpleNamespace(
        ok=True, payload={"domain_envelope": {"envelope_id": "env-1", "domain_pack_id": "generic"}},
    )

    planned = _plan_requests_for_staged_candidates(
        workspace=ws,
        candidate_revisions=[(c.candidate_id, c.revision)],
        evidence_records_provider=lambda: [],
        authenticated_groups=None,
        user_id=None,
        adapter_registry=registry,
    )
    assert planned == []
    assert open_fallback_called is False
    assert load_profile.call_count == int(failure is not None)
    if expected_type is None:
        prefetch_report.assert_not_called()
    else:
        _assert_prefetch_report(prefetch_report, "prefetch_profile_resolution_failed", expected_type)
    assert "private" not in caplog.text.lower()


def test_discarding_one_owner_narrows_queued_bulk_call_to_surviving_live_input():
    registry = _registry_with_fixture_planner()
    ws = ExtractionBuilderWorkspace(run_id="narrow-bulk-run")
    coord = ValidationPrefetchCoordinator(
        workspace=ws,
        evidence_records_provider=lambda: [],
        adapter_registry=registry,
        tool_policy_checker=_allow_all_policies,
        coalesce_ms=5000,
    )
    try:
        coord.on_candidate_mutated("cand-a", 1)
        coord.on_candidate_mutated("cand-b", 1)
        items = [
            PrefetchPlanItem(
                "fixture_lookup_tool",
                {"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"},
                "req-a",
                FIXTURE_PACKAGE_ID,
                bulk_family="entity_search",
                bulk_group="ORG_A",
                bulk_value="Alpha",
                owner_revision=("cand-a", 1),
            ),
            PrefetchPlanItem(
                "fixture_lookup_tool",
                {"method": "search_entity", "symbol": "Beta", "scope": "ORG_A"},
                "req-b",
                FIXTURE_PACKAGE_ID,
                bulk_family="entity_search",
                bulk_group="ORG_A",
                bulk_value="Beta",
                owner_revision=("cand-b", 1),
            ),
        ]
        # Attach source_items as planners do for bulk calls.
        bulk_call = PrefetchCall(
            "fixture_lookup_tool",
            {"method": "search_entity_bulk", "symbols": ["Alpha", "Beta"], "scope": "ORG_A"},
            FIXTURE_PACKAGE_ID,
            is_bulk=True,
            owner_revisions=frozenset({("cand-a", 1), ("cand-b", 1)}),
            source_items=tuple(items),
        )
        # Discard cand-b before the queued bulk call runs.
        coord.on_candidate_discarded("cand-b")
        live_calls = coord._prepare_live_calls(bulk_call, registry=registry)
        assert len(live_calls) == 1
        assert live_calls[0].is_bulk is False
        assert live_calls[0].arguments == {"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"}
    finally:
        coord.close()


def test_discard_during_policy_check_narrows_call_before_runner_executes():
    registry = _registry_with_fixture_planner()
    ws = ExtractionBuilderWorkspace(run_id="policy-race-run")
    coord = ValidationPrefetchCoordinator(
        workspace=ws,
        evidence_records_provider=lambda: [],
        adapter_registry=registry,
        coalesce_ms=5000,
    )
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory({"search_entity": {"status": "ok", "data": []}}, calls)
    try:
        coord.on_candidate_mutated("cand-a", 1)
        coord.on_candidate_mutated("cand-b", 1)
        items = (
            PrefetchPlanItem(
                "fixture_lookup_tool",
                {"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"},
                "req-a",
                FIXTURE_PACKAGE_ID,
                bulk_family="entity_search",
                bulk_group="ORG_A",
                bulk_value="Alpha",
                owner_revision=("cand-a", 1),
            ),
            PrefetchPlanItem(
                "fixture_lookup_tool",
                {"method": "search_entity", "symbol": "Beta", "scope": "ORG_A"},
                "req-b",
                FIXTURE_PACKAGE_ID,
                bulk_family="entity_search",
                bulk_group="ORG_A",
                bulk_value="Beta",
                owner_revision=("cand-b", 1),
            ),
        )
        bulk_call = PrefetchCall(
            "fixture_lookup_tool",
            {"method": "search_entity_bulk", "symbols": ["Alpha", "Beta"], "scope": "ORG_A"},
            FIXTURE_PACKAGE_ID,
            is_bulk=True,
            owner_revisions=frozenset({("cand-a", 1), ("cand-b", 1)}),
            source_items=items,
        )

        # Simulate cand-b getting discarded while the policy check is executing.
        def _policy_discarding_b(_tool_ids):
            coord.on_candidate_discarded("cand-b")

        _execute_single_prefetch_call(
            bulk_call,
            store=coord.store,
            runner=runner,
            timeout_seconds=5.0,
            tool_policy_checker=_policy_discarding_b,
            prepare_live_calls=lambda c: coord._prepare_live_calls(c, registry=registry),
            is_call_unchanged_and_live=coord._is_call_unchanged_and_live,
        )
        assert len(calls) == 1
        assert calls[0]["kwargs"] == {"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"}

        # Draining >4 valid replanned calls must execute all of them (no hardcoded 4-iteration cap).
        calls.clear()
        six_calls = [
            PrefetchCall("fixture_lookup_tool", {"method": "search_entity", "symbol": f"G{i}", "scope": "ORG_A"})
            for i in range(6)
        ]
        _execute_single_prefetch_call(
            six_calls[0],
            store=PrefetchStore(),
            runner=runner,
            timeout_seconds=5.0,
            tool_policy_checker=_allow_all_policies,
            prepare_live_calls=lambda _c: list(six_calls),
        )
        assert len(calls) == 6
    finally:
        coord.close()


def test_unexpected_materializer_and_policy_db_exceptions_report_sanitized_to_sentry(monkeypatch):
    reported: list[dict[str, Any]] = []

    def _fake_report(exc, *, component, operation, context=None, **kwargs):
        reported.append(
            {
                "exc_message": str(exc),
                "cause": exc.__cause__,
                "component": component,
                "operation": operation,
                "context": context or {},
            }
        )

    monkeypatch.setattr("src.lib.observability.runtime.report_runtime_exception", _fake_report)

    # 1. Unexpected policy DB failure containing fake sensitive curator text must report sanitized.
    secret_text = "CONFIDENTIAL_CURATOR_QUOTE_XYZ_999"

    def _db_down(_tool_ids):
        raise RuntimeError(f"OperationalError: connection refused while reading {secret_text}")

    store = PrefetchStore()
    registry = _registry_with_fixture_planner()
    execute_prefetch_for_requests(
        [_req("r1", "scope_lookup", {"scope": "ORG_A"})],
        store=store,
        runner=_fake_runner_factory({}, []),
        registry=registry,
        tool_policy_checker=_db_down,
    )

    # 2. Unexpected materializer crash containing fake sensitive text must report sanitized.
    ws = ExtractionBuilderWorkspace(run_id="mat-crash-run")
    c = ws.stage_candidate(
        id_prefix="item",
        pending_ref_id="p1",
        staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Alpha"},
        status=CANDIDATE_STATUS_VALID,
    )

    class _CrashingRegistry:
        def get_builder_candidate_materializer_by_id(self, pack_id):
            def _boom(**kwargs):
                raise RuntimeError(f"broken materializer on {secret_text}")
            return _boom

    _plan_requests_for_staged_candidates(
        workspace=ws,
        candidate_revisions=[(c.candidate_id, c.revision)],
        evidence_records_provider=lambda: [],
        authenticated_groups=None,
        user_id=None,
        adapter_registry=_CrashingRegistry(),
    )

    assert [r["operation"] for r in reported] == [
        "prefetch_policy_check_failed",
        "prefetch_materialization_failed",
    ]
    for entry in reported:
        assert entry["component"] == "validation_prefetch"
        assert entry["cause"] is None
        assert secret_text not in entry["exc_message"]
        assert secret_text not in str(entry["context"])


def test_execute_prefetch_for_requests_filters_by_allowed_tool_names():
    registry = _registry_with_fixture_planner()
    reqs = [
        _req("r1", "entity_lookup", {"symbol": "Alpha", "scope": "ORG_A"}),
        _req("r2", "entity_lookup", {"symbol": "Beta", "scope": "ORG_A"}),
    ]

    # 1. Allowed tool set executes cleanly (including bulk coalescing, no AttributeError!).
    store_ok = PrefetchStore()
    calls_ok: list[dict[str, Any]] = []
    runner_ok = _fake_runner_factory(
        {"search_entity_bulk": {"status": "ok", "data": []}},
        calls_ok,
    )
    summary_ok = execute_prefetch_for_requests(
        reqs,
        store=store_ok,
        runner=runner_ok,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
        allowed_tool_names=frozenset({"fixture_lookup_tool"}),
    )
    assert summary_ok["coalesced_calls"] == 1
    assert len(calls_ok) == 1
    assert calls_ok[0]["tool_id"] == "fixture_lookup_tool"

    # 2. Denied tool set skips execution completely (0 calls).
    store_denied = PrefetchStore()
    calls_denied: list[dict[str, Any]] = []
    summary_denied = execute_prefetch_for_requests(
        reqs,
        store=store_denied,
        runner=_fake_runner_factory({}, calls_denied),
        registry=registry,
        tool_policy_checker=_allow_all_policies,
        allowed_tool_names=frozenset({"some_other_tool"}),
    )
    assert summary_denied["coalesced_calls"] == 0
    assert calls_denied == []

    # 3. Empty allowed tool set short-circuits cleanly (0 calls).
    store_empty = PrefetchStore()
    calls_empty: list[dict[str, Any]] = []
    summary_empty = execute_prefetch_for_requests(
        reqs,
        store=store_empty,
        runner=_fake_runner_factory({}, calls_empty),
        registry=registry,
        tool_policy_checker=_allow_all_policies,
        allowed_tool_names=frozenset(),
    )
    assert summary_empty["coalesced_calls"] == 0
    assert calls_empty == []


def test_execute_prefetch_runs_optional_zero_hit_fallback_only_when_primary_empty():
    class _FallbackFixturePlanner(_FixturePrefetchPlanner):
        def plan_zero_hit_fallback(self, request, attempt_results):
            if not attempt_results:
                return []
            if any(len(res.get("data") or []) > 0 for res in attempt_results):
                return []
            alt = request.selected_inputs.get("fallback_symbol")
            if not alt:
                return []
            return [
                PrefetchPlanItem(
                    tool_id="fixture_lookup_tool",
                    arguments={"method": "search_entity", "symbol": alt},
                    request_id=request.request_id,
                    package_id=request.validator_agent.package_id,
                )
            ]

    reg = SimpleNamespace(
        get_validation_prefetch_planner=lambda pkg_id: (
            _FallbackFixturePlanner() if pkg_id == FIXTURE_PACKAGE_ID else None
        )
    )
    req_zero = _req("r_zero", "entity_lookup", {"symbol": "full name (ALT)", "scope": "ORG_A", "fallback_symbol": "ALT"})
    req_hit = _req("r_hit", "entity_lookup", {"symbol": "Found", "scope": "ORG_B", "fallback_symbol": "SHOULD_NOT_RUN"})

    calls: list[dict[str, Any]] = []

    def _search_resp(args):
        sym = args.get("symbol")
        if sym == "full name (ALT)":
            return {"status": "ok", "lookup_status": "not_found", "data": []}
        if sym == "ALT":
            return {"status": "ok", "lookup_status": "ok", "data": [{"id": "ENT:ALT"}]}
        if sym == "Found":
            return {"status": "ok", "lookup_status": "ok", "data": [{"id": "ENT:FOUND"}]}
        raise AssertionError(f"Unexpected fallback call for {sym}")

    store = PrefetchStore()
    summary = execute_prefetch_for_requests(
        [req_zero, req_hit],
        store=store,
        runner=_fake_runner_factory({"search_entity": _search_resp}, calls),
        registry=reg,
        tool_policy_checker=_allow_all_policies,
    )
    queried_symbols = [c["kwargs"]["symbol"] for c in calls]
    assert "full name (ALT)" in queried_symbols
    assert "ALT" in queried_symbols
    assert "Found" in queried_symbols
    assert "SHOULD_NOT_RUN" not in queried_symbols
    assert summary["coalesced_calls"] == 3
    assert store.get("fixture_lookup_tool", {"method": "search_entity", "symbol": "ALT"}) is not None


def test_resolve_item_match_cache_collision_directions_and_sanitized_scope_failure(monkeypatch):
    planner = _FixturePrefetchPlanner()
    store = PrefetchStore()

    single_rec = PrefetchRecord(
        tool_id="fixture_lookup_tool",
        arguments={"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"},
        payload={"status": "ok", "data": [{"id": "SINGLE"}]},
        duration_ms=1.0,
        is_bulk=False,
        ok=True,
    )
    bulk_rec = PrefetchRecord(
        tool_id="fixture_lookup_tool",
        arguments={"method": "search_entity_bulk", "symbols": ["Alpha", "Beta"], "scope": "ORG_A"},
        payload={"status": "ok", "data": [{"symbol": "Alpha"}, {"symbol": "Beta"}]},
        duration_ms=1.0,
        is_bulk=True,
        ok=True,
    )
    store.put(single_rec)
    store.put(bulk_rec)

    # Direction 1: item WITH bulk_family prefers bulk record over colliding single record.
    bulk_item = PrefetchPlanItem(
        tool_id="fixture_lookup_tool",
        arguments={"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"},
        request_id="r1",
        package_id=FIXTURE_PACKAGE_ID,
        bulk_family="entity_search",
        bulk_group="ORG_A",
        bulk_value="Alpha",
    )
    rec1, used_bulk1 = store.resolve_item_match(bulk_item, planner, record_hit=False)
    assert rec1 is bulk_rec and used_bulk1 is True

    # Direction 2: item WITHOUT bulk_family prefers exact single record over colliding bulk record.
    single_item = PrefetchPlanItem(
        tool_id="fixture_lookup_tool",
        arguments={"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"},
        request_id="r1",
        package_id=FIXTURE_PACKAGE_ID,
    )
    rec2, used_bulk2 = store.resolve_item_match(single_item, planner, record_hit=False)
    assert rec2 is single_rec and used_bulk2 is False

    # Sanitized reporting when scope_bulk_view raises inside _scoped_payload_for_attempt.
    secret_token = "SECRET_SCOPE_CRASH_9911"
    reported: list[dict[str, Any]] = []
    import src.lib.observability.runtime as obs_runtime

    monkeypatch.setattr(
        obs_runtime,
        "report_runtime_exception",
        lambda exc, **kw: reported.append({"exc": str(exc), **kw}),
    )

    class _ExplodingScopePlanner(_FixturePrefetchPlanner):
        def scope_bulk_view(self, _items, _record):
            raise RuntimeError(f"scope boom for {secret_token}")

        def plan_zero_hit_fallback(self, _request, _attempt_results):
            raise AssertionError("Fallback must not be called when scoping failed")

    reg = SimpleNamespace(
        get_validation_prefetch_planner=lambda pkg_id: (
            _ExplodingScopePlanner() if pkg_id == FIXTURE_PACKAGE_ID else None
        )
    )
    req = _req("r_boom", "entity_lookup", {"symbol": "Alpha", "scope": "ORG_A"})
    execute_prefetch_for_requests(
        [req],
        store=store,
        runner=_fake_runner_factory({}, []),
        registry=reg,
        tool_policy_checker=_allow_all_policies,
    )
    assert len(reported) == 1
    assert reported[0]["operation"] == "prefetch_fallback_scope_failed"
    assert secret_token not in str(reported[0])


def test_zero_hit_fallback_aborts_on_partial_primary_or_failed_primary_attachment():
    # 1. Partial primary (2 planned primary items, only 1 cached) -> Pass 2 & attach skip fallback!
    class _TwoPrimaryPlanner(_FixturePrefetchPlanner):
        def plan_request(self, request):
            return [
                PrefetchPlanItem(
                    tool_id="fixture_lookup_tool",
                    arguments={"method": "search_entity", "symbol": "P1"},
                    request_id=request.request_id,
                    package_id=FIXTURE_PACKAGE_ID,
                ),
                PrefetchPlanItem(
                    tool_id="fixture_lookup_tool",
                    arguments={"method": "search_entity", "symbol": "P2"},
                    request_id=request.request_id,
                    package_id=FIXTURE_PACKAGE_ID,
                ),
            ]

        def plan_zero_hit_fallback(self, request, attempt_results):
            return [
                PrefetchPlanItem(
                    tool_id="fixture_lookup_tool",
                    arguments={"method": "search_entity", "symbol": "ALT_SYM"},
                    request_id=request.request_id,
                    package_id=FIXTURE_PACKAGE_ID,
                )
            ]

    reg_two = SimpleNamespace(
        get_validation_prefetch_planner=lambda pkg_id: (
            _TwoPrimaryPlanner() if pkg_id == FIXTURE_PACKAGE_ID else None
        )
    )
    store_partial = PrefetchStore()
    calls_partial: list[dict[str, Any]] = []

    def _partial_resp(args):
        if args["symbol"] == "P1":
            return {"status": "ok", "lookup_status": "not_found", "data": []}
        if args["symbol"] == "P2":
            # Non-cacheable transient failure -> P2 never cached in store!
            return {"status": "error", "lookup_status": "transient", "data": []}
        raise AssertionError(f"Fallback must not run on partial primary: {args}")

    req_two = _req("r_two", "entity_lookup", {"symbol": "P1"})
    execute_prefetch_for_requests(
        [req_two],
        store=store_partial,
        runner=_fake_runner_factory({"search_entity": _partial_resp}, calls_partial),
        registry=reg_two,
        tool_policy_checker=_allow_all_policies,
    )
    assert sorted(c["kwargs"]["symbol"] for c in calls_partial) == ["P1", "P2"]

    # 2. Primary bulk lookup fails adapter ownership validation alongside a cached fallback ->
    #    fallback MUST NOT be attached!
    class _SinglePrimaryWithFallbackPlanner(_FixturePrefetchPlanner):
        def plan_zero_hit_fallback(self, request, attempt_results):
            return [
                PrefetchPlanItem(
                    tool_id="fixture_lookup_tool",
                    arguments={"method": "search_entity", "symbol": "FALLBACK_ONLY"},
                    request_id=request.request_id,
                    package_id=FIXTURE_PACKAGE_ID,
                )
            ]

    reg_one = SimpleNamespace(
        get_validation_prefetch_planner=lambda pkg_id: (
            _SinglePrimaryWithFallbackPlanner() if pkg_id == FIXTURE_PACKAGE_ID else None
        )
    )
    store_fail_seed = PrefetchStore()
    store_fail_seed.put(
        PrefetchRecord(
            tool_id="fixture_lookup_tool",
            arguments={"method": "search_entity_bulk", "symbols": ["PrimarySym", "OtherSym"], "scope": "ORG_A"},
            payload={"status": "ok", "lookup_status": "not_found", "data": []},
            duration_ms=1.0,
            is_bulk=True,
            ok=True,
        )
    )
    store_fail_seed.put(
        PrefetchRecord(
            tool_id="fixture_lookup_tool",
            arguments={"method": "search_entity", "symbol": "FALLBACK_ONLY"},
            payload={"status": "ok", "lookup_status": "ok", "data": [{"id": "ENT:FALLBACK"}]},
            duration_ms=1.0,
            is_bulk=False,
            ok=True,
        )
    )

    seeded_methods: list[str] = []

    class _RejectBulkCompactRuntime:
        def seed_prefetched_lookup(self, request_ids, *, tool_name, arguments, **_kw):
            del request_ids, tool_name
            method = arguments["method"]
            if method == "search_entity_bulk":
                raise ValueError("Bulk response has no input group belonging to this validator request")
            seeded_methods.append(method)
            return {"method": method}

    req_fail = _req("r_fail_seed", "entity_lookup", {"symbol": "PrimarySym", "scope": "ORG_A"})
    provider_payload: dict[str, Any] = {}
    seeded_ids = attach_prefetched_lookups(
        _RejectBulkCompactRuntime(),
        provider_payload,
        [req_fail],
        store=store_fail_seed,
        registry=reg_one,
        tool_policy_checker=_allow_all_policies,
    )
    assert seeded_ids == []
    assert seeded_methods == []
    assert "prefetched_lookups" not in provider_payload
