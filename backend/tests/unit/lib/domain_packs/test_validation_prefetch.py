"""Project-agnostic unit tests for core deterministic background validation prefetch."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any, Sequence

import pytest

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
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidatorCandidate,
    ValidatorLookupAttempt,
)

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

    assert get_validation_prefetch_enabled() is False
    assert get_validation_prefetch_max_concurrency() == 2
    assert get_validation_prefetch_coalesce_ms() == 200
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0
    assert get_validation_prefetch_search_limit() == 20

    monkeypatch.setenv("VALIDATION_PREFETCH_ENABLED", "true")
    monkeypatch.setenv("VALIDATION_PREFETCH_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("VALIDATION_PREFETCH_COALESCE_MS", "0")
    monkeypatch.setenv("VALIDATION_PREFETCH_TIMEOUT_SECONDS", "nan")
    monkeypatch.setenv("VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS", "-5")
    monkeypatch.setenv("VALIDATION_PREFETCH_SEARCH_LIMIT", "12")

    assert get_validation_prefetch_enabled() is True
    assert get_validation_prefetch_max_concurrency() == 4
    assert get_validation_prefetch_coalesce_ms() == 0
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0
    assert get_validation_prefetch_search_limit() == 12


def test_attach_validation_prefetch_coordinator_respects_kill_switch(monkeypatch):
    monkeypatch.delenv("VALIDATION_PREFETCH_ENABLED", raising=False)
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

    def _adapter(contract, name, arguments, payload):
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


def test_non_cacheable_error_blocked_source_failed_and_all_transient_bulk_outcomes_are_skipped():
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_entity": {"status": "error", "lookup_status": "blocked", "message": "db down"},
            "get_scope": {"status": "ok", "coverage": {"source_failed": True}, "data": []},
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


def test_tool_policy_and_allowed_tool_names_enforce_execution_and_seeding_boundaries():
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory({"get_scope": {"status": "ok", "data": [{"scope": "ORG_A"}]}}, calls)
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()
    r_scope = _req("r1", "scope_lookup", {"scope": "ORG_A"})

    def _deny_policy(_tool_ids):
        raise RuntimeError("tool policy missing")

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

    def _adapter(contract, name, arguments, payload):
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

    def _adapter(contract, name, arguments, payload):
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
            from src.lib.domain_packs.validation_prefetch import _execute_single_prefetch_call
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


def test_closed_generic_profile_without_resolvable_receipt_never_falls_back_to_open_registry():
    # Build a workspace with generic_profile set and an unresolvable dict receipt.
    ws = ExtractionBuilderWorkspace(
        run_id="closed-profile-run",
        generic_profile=SimpleNamespace(profile_id="prof-1", require_candidate=lambda *a, **kw: None),
        execution_receipt={"invalid": "receipt"},
    )
    c = ws.stage_candidate(
        id_prefix="rec",
        pending_ref_id="p1",
        staged_fields={"domain_pack_id": "generic", "value": "Alpha"},
        status=CANDIDATE_STATUS_VALID,
    )

    open_fallback_called = False

    class _FakePack:
        pack_id = "generic"
        version = "1.0.0"

    class _FakeRegistry:
        def get_builder_candidate_materializer_by_id(self, pack_id):
            def _mat(**kwargs):
                return SimpleNamespace(
                    ok=True,
                    payload={
                        "domain_envelope": {
                            "envelope_id": "env-1",
                            "domain_pack_id": "generic",
                            "domain_pack_version": "1.0.0",
                            "status": "extracted",
                            "schema_ref": {"schema_id": "s", "schema_version": "1.0.0"},
                            "extracted_objects": [],
                            "history": [],
                            "metadata": {},
                        }
                    },
                )
            return _mat

        def get_domain_pack_by_id(self, pack_id):
            nonlocal open_fallback_called
            return _FakePack()

    planned = _plan_requests_for_staged_candidates(
        workspace=ws,
        candidate_revisions=[(c.candidate_id, c.revision)],
        evidence_records_provider=lambda: [],
        authenticated_groups=None,
        user_id=None,
        adapter_registry=_FakeRegistry(),
    )
    assert planned == []
    assert open_fallback_called is False
