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
    active_prefetch_store,
    attach_prefetched_lookups,
    attach_validation_prefetch_coordinator,
    canonical_query_key,
    execute_prefetch_for_requests,
    get_active_prefetch_store,
)
from src.lib.openai_agents.config import (
    get_validation_prefetch_coalesce_ms,
    get_validation_prefetch_drain_wait_seconds,
    get_validation_prefetch_enabled,
    get_validation_prefetch_max_concurrency,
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
            if len(vals) >= 2:
                args: dict[str, Any] = {"method": "search_entity_bulk", "symbols": vals}
                if grp:
                    args["scope"] = grp
                calls.append(PrefetchCall("fixture_lookup_tool", args, FIXTURE_PACKAGE_ID, is_bulk=True))
            else:
                singles.extend(grp_items)
        seen: set[str] = set()
        for it in singles:
            key = canonical_query_key(it.tool_id, it.arguments)
            if key not in seen:
                seen.add(key)
                calls.append(PrefetchCall(it.tool_id, dict(it.arguments), FIXTURE_PACKAGE_ID, is_bulk=False))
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
    ):
        monkeypatch.delenv(var, raising=False)

    assert get_validation_prefetch_enabled() is True
    assert get_validation_prefetch_max_concurrency() == 2
    assert get_validation_prefetch_coalesce_ms() == 200
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0

    monkeypatch.setenv("VALIDATION_PREFETCH_ENABLED", "false")
    monkeypatch.setenv("VALIDATION_PREFETCH_MAX_CONCURRENCY", "4")
    monkeypatch.setenv("VALIDATION_PREFETCH_COALESCE_MS", "0")
    monkeypatch.setenv("VALIDATION_PREFETCH_TIMEOUT_SECONDS", "nan")
    monkeypatch.setenv("VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS", "-5")

    assert get_validation_prefetch_enabled() is False
    assert get_validation_prefetch_max_concurrency() == 4
    assert get_validation_prefetch_coalesce_ms() == 0
    assert get_validation_prefetch_timeout_seconds() == 15.0
    assert get_validation_prefetch_drain_wait_seconds() == 2.0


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


def test_transient_and_error_outcomes_are_skipped_and_cached_items_are_deduped():
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_entity": {"lookup_status": "transient", "error": "temporary outage"},
            "get_scope": {"status": "ok", "data": [{"scope": "ORG_A"}]},
        },
        calls,
    )
    store = PrefetchStore()
    registry = _registry_with_fixture_planner()

    reqs = [
        _req("r1", "entity_lookup", {"symbol": "Alpha", "scope": "ORG_A"}),
        _req("r2", "scope_lookup", {"scope": "ORG_A"}),
    ]
    summary = execute_prefetch_for_requests(reqs, store=store, runner=runner, registry=registry)
    assert summary["planned_items"] == 2
    assert all(c["priority"] == "prefetch" for c in calls)
    assert store.get("fixture_lookup_tool", {"method": "get_scope", "scope": "ORG_A"}) is not None
    assert (
        store.get("fixture_lookup_tool", {"method": "search_entity", "symbol": "Alpha", "scope": "ORG_A"})
        is None
    )
    assert store.snapshot_stats()["skipped_transient"] == 1

    # Second run skips cached scope_lookup and retries previously transient entity_lookup.
    calls.clear()
    execute_prefetch_for_requests(reqs, store=store, runner=runner, registry=registry)
    assert [c["kwargs"]["method"] for c in calls] == ["search_entity"]


def test_attach_prefetched_lookups_seeds_bulk_record_once_for_multiple_requests():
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
    execute_prefetch_for_requests([r1, r2], store=store, runner=runner, registry=registry)
    assert len(calls) == 1 and calls[0]["kwargs"]["method"] == "search_entity_bulk"

    def _adapter(contract, name, arguments, payload):
        wanted = contract.request.selected_inputs["symbol"]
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
                if row["symbol"] == wanted
            ],
        )

    compact_runtime = CompactValidatorRuntime(
        [DecisionContract(r1, profile_mapped=True), DecisionContract(r2, profile_mapped=True)],
        _adapter,
    )
    provider_payload: dict[str, Any] = {"instructions": "Base."}
    with active_prefetch_store(store):
        assert get_active_prefetch_store() is store
        seeded = attach_prefetched_lookups(compact_runtime, provider_payload, [r1, r2], registry=registry)
    assert get_active_prefetch_store() is None
    assert seeded == 1
    assert len(provider_payload["prefetched_lookups"]) == 1
    assert PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION in provider_payload["instructions"]
    assert store.snapshot_stats()["seeded_requests"] == 2


def test_workspace_observer_skips_finalize_envelopes_and_notifies_mutations():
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
        c1 = ws.stage_candidate(
            id_prefix="item",
            pending_ref_id="p1",
            staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Alpha"},
        )
        c2 = ws.stage_candidate(
            id_prefix="item",
            pending_ref_id="p2",
            staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Beta"},
        )
    finally:
        reset_staging_owner(owner_token)

    ws.discard_candidate(c1.candidate_id, reason="duplicate")
    ws.remove_candidates_staged_by("writer-1", reason="retry")

    # Finalize envelopes must NOT trigger prefetch.
    ws.upsert_candidate(
        candidate_id="finalize-1",
        staged_fields={"domain_pack_id": "fixture.pack", "extracted_objects": []},
        status=CANDIDATE_STATUS_VALID,
    )
    ws.upsert_candidate(
        candidate_id="finalize-2",
        staged_fields={"domain_pack_id": "fixture.pack", "curatable_objects": []},
        status=CANDIDATE_STATUS_DRAFT,
    )

    assert events == [
        ("mutated", c1.candidate_id, 1),
        ("mutated", c2.candidate_id, 1),
        ("discarded", c1.candidate_id),
        ("removed", (c1.candidate_id, c2.candidate_id)),
    ]


def test_drain_in_flight_drops_pending_and_bounds_wait():
    registry = _registry_with_fixture_planner()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory({"search_entity": {"status": "ok", "data": []}}, calls, delay=0.35)
    ws = ExtractionBuilderWorkspace(run_id="drain-run")
    coord = ValidationPrefetchCoordinator(
        workspace=ws,
        evidence_records_provider=lambda: [],
        runner_provider=lambda: runner,
        adapter_registry=registry,
        coalesce_ms=5000,
    )
    ws.set_mutation_observer(coord)
    try:
        ws.stage_candidate(
            id_prefix="item",
            pending_ref_id="p1",
            staged_fields={"domain_pack_id": "fixture.pack", "symbol": "Alpha"},
        )
        started = time.monotonic()
        store = coord.drain_in_flight(timeout_seconds=0.1)
        elapsed = time.monotonic() - started
        assert elapsed < 0.25
        assert calls == []
        assert store is coord.store
    finally:
        coord.close()
