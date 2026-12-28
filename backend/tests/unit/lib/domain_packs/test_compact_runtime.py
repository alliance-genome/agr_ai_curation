"""Raw lookup capture, explicit batch scope, and all-or-nothing assembly."""

from tests.sdk_tool_context_support import tool_context
import json
from types import SimpleNamespace

import pytest

from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord, DecisionContract
from src.lib.domain_packs.compact_runtime import CapturedValidatorLookup, CompactValidatorRuntime
from src.schemas.domain_validator import DomainValidationRequest, ValidatorCandidate, ValidatorLookupAttempt


def contract(identifier):
    return DecisionContract(DomainValidationRequest(
        request_id=identifier, validator_binding_id="identity",
        validator_agent={"package_id": "fixture", "agent_id": "identity"},
        target={"domain_pack_id": "fixture", "object_id": identifier},
        expected_result_fields={"identifier": "identity.id"},
    ), profile_mapped=True)


def adapter(contract, name, arguments, payload, *, request_scoped: bool = False):
    return CapturedValidatorLookup(
        attempt=ValidatorLookupAttempt(provider=name, method=arguments["method"], query=arguments,
                                       result_count=payload["returned_count"], outcome="success"),
        records=[CanonicalValidatorRecord(candidate=ValidatorCandidate(value=row["id"]),
                                          values={"identifier": row["id"]})
                 for row in payload["data"] if row["request"] == contract.request.request_id],
    )


def decision(identifier, reference):
    return {
        "request_id": identifier, "status": "resolved", "explanation": "Identity matches.",
        "candidates": [{"record_ref": reference, "disposition": "selected", "explanation": "Selected from lookup."}],
        "slots": {"identifier": {"kind": "record", "record_ref": reference, "field": "identifier"}},
    }


def test_core_compact_instruction_does_not_inject_package_semantics():
    from src.lib.domain_packs.compact_runtime import compact_finalization_instruction

    runtime = CompactValidatorRuntime([contract("a")], adapter)
    text = compact_finalization_instruction(runtime, tool_name="finalize_fixture")
    assert "GO not_found_inputs" not in text
    assert "gene_symbols" not in text
    assert "allele_symbols" not in text
    assert "optional list of useful follow-up questions, notes or qualifications" in text
    assert "Leave it empty unless" in text
    assert "Questions alone do not make output incomplete" in text
    assert "not a programmatic rule" in text


def test_batch_finalizer_retains_safe_peers_of_foreign_record_and_later_bad_retries():
    from src.lib.domain_packs.validator_dispatch import (
        _ValidatorFinalizationState, _build_finalize_validator_batch_results_tool,
    )

    runtime = CompactValidatorRuntime([contract("a"), contract("b")], adapter)
    jobs = [SimpleNamespace(request=item.request, match=SimpleNamespace(
        binding=SimpleNamespace(raw={"profile_validation": True})))
        for item in runtime.contracts.values()]
    state = _ValidatorFinalizationState()
    finalize = _build_finalize_validator_batch_results_tool(
        jobs, finalization_state=state, compact_runtime=runtime,
        function_tool_factory=lambda **_: lambda function: function,
    )
    safe = {"request_id": "a", "status": "unresolved",
            "explanation": "No candidate fits the evidence; preserve this judgment.",
            "candidates": [], "slots": {}}
    bad = decision("b", "fabricated-record-reference")
    response = finalize([safe, bad])
    assert response["status"] == "rejected"
    assert "foreign" in str(response)
    first, second = state.incomplete_results
    assert first.explanation == safe["explanation"]
    assert first.status == "unresolved"
    assert second.resolved_values == {}
    assert second.lookup_attempts[0].method == "invalid_schema"
    assert not state.accepted_results

    # Correcting B alone cannot erase A, and does not accept an incomplete batch.
    corrected = {**safe, "request_id": "b", "explanation": "B remains unresolved."}
    assert finalize([corrected])["status"] == "rejected"
    assert state.incomplete_results[0] == first
    assert state.incomplete_results[1].explanation == corrected["explanation"]
    assert not state.accepted_results
    assert finalize([safe, corrected])["status"] == "accepted"
    assert not state.incomplete_results


@pytest.mark.asyncio
async def test_replaying_blocked_lookup_does_not_repeat_configuration_failure():
    from src.lib.observability.tool_results import classify_tool_result

    async def invoke(context, arguments):
        return {"returned_count": 0, "data": [], "status": "error", "lookup_status": "blocked",
                "failure_classification": "blocked", "lookup_failure_code": "lookup_provider_mapping_failed"}

    tool = SimpleNamespace(name="lookup", params_json_schema={"type": "object"}, on_invoke_tool=invoke)
    wrapped = CompactValidatorRuntime([contract("a")], adapter).wrap_lookup_tool(tool)
    first = await wrapped.on_invoke_tool(tool_context("lookup", tool_call_id="original"), '{"method":"search"}')
    replay = await wrapped.on_invoke_tool(tool_context("lookup", tool_call_id="replay"), '{"lookup_ref":"original"}')
    assert classify_tool_result(first).operational_code == "lookup_provider_mapping_failed"
    assert classify_tool_result(replay).operational_code is None
    assert json.loads(replay)["lookup_status"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("handled", [False, True])
async def test_partial_failure_signal_only_accompanies_the_original_lookup(handled):
    from src.lib.observability.tool_results import classify_tool_result

    async def invoke(context, arguments):
        return {"returned_count": 1, "data": [{"request": "a", "id": "EX:1"}],
                "lookup_status": "success", "partial_source_failure": True,
                **({"partial_source_failure_handled": True} if handled else {})}

    tool = SimpleNamespace(name="lookup", params_json_schema={"type": "object"}, on_invoke_tool=invoke)
    runtime = CompactValidatorRuntime([contract("a")], adapter)
    wrapped = runtime.wrap_lookup_tool(tool)
    first = await wrapped.on_invoke_tool(tool_context("lookup", tool_call_id="original"), '{"method":"search"}')
    replay = await wrapped.on_invoke_tool(tool_context("lookup", tool_call_id="replay"), '{"lookup_ref":"original"}')
    assert json.loads(first)["partial_source_failure"] is True
    assert classify_tool_result(first).operational_code == (None if handled else "lookup_partial_source_failure")
    assert classify_tool_result(replay).operational_code is None
    assert "partial_source_failure" not in json.loads(replay)
    assert "partial_source_failure_handled" not in json.loads(replay)
    assert json.loads(replay)["data"] == json.loads(first)["data"]


@pytest.mark.asyncio
async def test_batch_lookup_preserves_raw_count_and_projects_records_by_request():
    calls = []

    async def invoke(context, arguments):
        calls.append(json.loads(arguments))
        return json.dumps({"returned_count": 26, "data": [
            {"request": "a", "id": "EX:1"}, {"request": "b", "id": "EX:2"},
        ]})

    tool = SimpleNamespace(name="lookup", params_json_schema={"type": "object", "properties": {
        "method": {"type": "string"}}, "required": ["method"]}, on_invoke_tool=invoke)
    runtime = CompactValidatorRuntime([contract("a"), contract("b")], adapter)
    wrapped = runtime.wrap_lookup_tool(tool)
    assert "validator_request_ids" not in tool.params_json_schema["properties"]
    response = json.loads(await wrapped.on_invoke_tool(tool_context(wrapped.name, tool_call_id="call-1"), json.dumps({
        "method": "search", "validator_request_ids": ["a", "b"],
    })))
    assert calls == [{"method": "search"}]
    assert response["returned_count"] == 26
    refs = {row["request_id"]: row["record_ref"] for row in response["validator_record_refs"]}
    results = runtime.assemble_batch([decision("b", refs["b"]), decision("a", refs["a"])])
    assert [result.request_id for result in results] == ["a", "b"]
    assert [result.resolved_values["identifier"] for result in results] == ["EX:1", "EX:2"]
    assert all(result.lookup_attempts[0].result_count == 26 for result in results)
    assert all(result.lookup_attempts[0].query == {"method": "search"} for result in results)
    with pytest.raises(ValueError, match="foreign"):
        runtime.assemble(decision("b", refs["a"]))
    with pytest.raises(ValueError, match="exactly one"):
        runtime.assemble_batch([decision("a", refs["a"]), decision("a", refs["a"])])


@pytest.mark.asyncio
@pytest.mark.parametrize("ids", [None, [], ["a", "a"], ["unknown"], [{"id": "a"}]])
async def test_invalid_batch_scope_rejected_before_provider_call(ids):
    async def forbidden(context, arguments):
        pytest.fail("Provider must not run for an invalid request scope")

    runtime = CompactValidatorRuntime([contract("a"), contract("b")], adapter)
    tool = SimpleNamespace(name="lookup", params_json_schema={"type": "object"}, on_invoke_tool=forbidden)
    with pytest.raises(ValueError, match="unique known"):
        await runtime.wrap_lookup_tool(tool).on_invoke_tool(tool_context("lookup"), json.dumps({"validator_request_ids": ids}))


@pytest.mark.asyncio
async def test_single_request_scope_owned_by_runtime_and_capture_is_immutable(registered_policy_db):
    from sqlalchemy import text
    from src.lib.agent_studio.tool_policy_service import guard_registered_tool

    source = {"returned_count": 1, "data": [{"request": "a", "id": "EX:1"}]}

    async def invoke(context, arguments):
        return source

    runtime = CompactValidatorRuntime([contract("a")], adapter)
    tool = SimpleNamespace(name="lookup", params_json_schema={"type": "object"}, on_invoke_tool=invoke)
    with registered_policy_db.begin() as db:
        db.execute(text("INSERT INTO tool_policies VALUES ('lookup')"))
    wrapped = runtime.wrap_lookup_tool(guard_registered_tool(tool, "lookup"))
    assert "validator_request_ids" not in wrapped.params_json_schema.get("properties", {})
    response = json.loads(await wrapped.on_invoke_tool(tool_context("lookup"), '{"method":"search"}'))
    with registered_policy_db.begin() as db:
        db.execute(text("DELETE FROM tool_policies WHERE tool_key = 'lookup'"))
    continuation = {"lookup_ref": response["validator_lookup_refs"][0]["lookup_ref"]}
    with pytest.raises(ValueError, match="Missing ToolPolicy.*lookup"):
        await wrapped.on_invoke_tool(tool_context("lookup"), json.dumps(continuation))
    source["data"][0]["id"] = "EX:forged"
    result = runtime.assemble(decision("a", response["validator_record_refs"][0]["record_ref"]))
    assert result.resolved_values == {"identifier": "EX:1"}
    with pytest.raises(ValueError, match="runtime"):
        await wrapped.on_invoke_tool(tool_context("lookup"), '{"method":"search","validator_request_ids":["a"]}')


def _decision_schema_def(params_schema: dict, *, batch: bool) -> dict:
    target = params_schema["properties"]["results"]["items"] if batch else params_schema["properties"]["result"]
    if "$ref" in target and target["$ref"].startswith("#/$defs/"):
        return params_schema["$defs"][target["$ref"][len("#/$defs/"):]]
    return target


@pytest.mark.parametrize("request_id_mode", ["omitted", "exact", "mismatched"])
def test_single_request_assemble_auto_injects_canonical_request_id(request_id_mode):
    canonical_id = "a" * 64
    typo_id = "a" * 63 + "b"
    runtime = CompactValidatorRuntime([contract(canonical_id)], adapter)
    ref = runtime.workspace.record_lookup(
        canonical_id, call_id="call-1",
        attempt=ValidatorLookupAttempt(provider="lookup", method="search", query={"q": "x"}, result_count=1, outcome="success"),
        records=[CanonicalValidatorRecord(candidate=ValidatorCandidate(value="EX:1"), values={"identifier": "EX:1"})],
    )[0]

    payload = decision(canonical_id, ref)
    if request_id_mode == "omitted":
        payload.pop("request_id")
    elif request_id_mode == "mismatched":
        payload["request_id"] = typo_id
    original_snapshot = dict(payload)

    result = runtime.assemble(payload)
    assert result.request_id == canonical_id
    assert result.status == "resolved"
    assert result.resolved_values == {"identifier": "EX:1"}
    assert payload == original_snapshot

    bad_ref = {**payload, "candidates": [{"record_ref": "vr:other:0", "disposition": "selected", "explanation": "Wrong."}]}
    with pytest.raises(ValueError, match="foreign"):
        runtime.assemble(bad_ref)


@pytest.mark.asyncio
@pytest.mark.parametrize("request_id_mode", ["omitted", "exact", "mismatched"])
async def test_single_request_finalizers_omit_schema_request_id_and_accept_without_retry(request_id_mode):
    from agents import function_tool
    from src.lib.domain_packs.compact_runtime import compact_repair_instructions
    from src.lib.domain_packs.validator_dispatch import (
        _ValidatorFinalizationState, _build_finalize_validator_result_tool,
    )
    from src.lib.openai_agents import streaming_tools
    from src.schemas.domain_validator import DomainValidatorResultBase

    canonical_id = "f" * 64
    typo_id = "f" * 63 + "e"
    item_contract = contract(canonical_id)
    runtime = CompactValidatorRuntime([item_contract], adapter)
    ref = runtime.workspace.record_lookup(
        canonical_id, call_id="call-1",
        attempt=ValidatorLookupAttempt(provider="lookup", method="search", query={"q": "x"}, result_count=1, outcome="success"),
        records=[CanonicalValidatorRecord(candidate=ValidatorCandidate(value="EX:1"), values={"identifier": "EX:1"})],
    )[0]

    payload = decision(canonical_id, ref)
    if request_id_mode == "omitted":
        payload.pop("request_id")
    elif request_id_mode == "mismatched":
        payload["request_id"] = typo_id

    # Single-request validator dispatch finalizer
    dispatch_state = _ValidatorFinalizationState()
    dispatch_tool = _build_finalize_validator_result_tool(
        item_contract.request, finalization_state=dispatch_state,
        function_tool_factory=function_tool, profile_mapped=True, compact_runtime=runtime,
    )
    single_def = _decision_schema_def(dispatch_tool.params_json_schema, batch=False)
    assert "request_id" not in single_def.get("properties", {})
    assert "request_id" not in single_def.get("required", [])
    assert '"request_id"' not in compact_repair_instructions(runtime, batch=False)[0]

    arguments = json.dumps({"result": payload})
    response = await dispatch_tool.on_invoke_tool(tool_context(dispatch_tool.name, tool_call_id="fin-1"), arguments)
    assert response["status"] == "accepted"
    assert response["request_id"] == canonical_id
    assert dispatch_state.accepted_result is not None
    assert dispatch_state.accepted_result.request_id == canonical_id
    assert dispatch_state.accepted_result.resolved_values == {"identifier": "EX:1"}

    # Single-request streaming specialist finalizer
    stream_state = streaming_tools._StructuredSpecialistFinalizationState(
        required=True, tool_name="finalize_fixture", agent_name="Fixture", output_type_name="Fixture",
    )
    stream_tool = streaming_tools._build_structured_specialist_finalization_tool(
        expected_output_type=DomainValidatorResultBase, finalization_state=stream_state,
        tool_calls=[], live_evidence_records=[], function_tool_factory=function_tool,
        compact_runtime=runtime,
    )
    stream_def = _decision_schema_def(stream_tool.params_json_schema, batch=False)
    assert "request_id" not in stream_def.get("properties", {})
    assert "request_id" not in stream_def.get("required", [])
    stream_response = await stream_tool.on_invoke_tool(tool_context(stream_tool.name, tool_call_id="fin-2"), arguments)
    assert stream_response["status"] == "accepted"
    assert stream_response["request_id"] == canonical_id
    assert stream_state.accepted_payload is not None
    assert stream_state.accepted_payload["request_id"] == canonical_id


@pytest.mark.asyncio
async def test_batch_finalizer_keeps_request_id_required_and_rejects_omitted_or_mismatched():
    from agents import function_tool
    from src.lib.domain_packs.compact_runtime import compact_repair_instructions
    from src.lib.domain_packs.validator_dispatch import (
        _ValidatorFinalizationState, _build_finalize_validator_batch_results_tool,
    )

    first_id = "1" * 64
    second_id = "2" * 64
    typo_second_id = "2" * 63 + "3"
    runtime = CompactValidatorRuntime([contract(first_id), contract(second_id)], adapter)
    jobs = [
        SimpleNamespace(request=item.request, match=SimpleNamespace(binding=SimpleNamespace(raw={"profile_validation": True})))
        for item in runtime.contracts.values()
    ]
    state = _ValidatorFinalizationState()
    batch_tool = _build_finalize_validator_batch_results_tool(
        jobs, finalization_state=state, function_tool_factory=function_tool, compact_runtime=runtime,
    )

    batch_def = _decision_schema_def(batch_tool.params_json_schema, batch=True)
    assert "request_id" in batch_def.get("properties", {})
    assert "request_id" in batch_def.get("required", [])
    assert '"request_id"' in compact_repair_instructions(runtime, batch=True)[0]

    first_decision = {"request_id": first_id, "status": "unresolved", "explanation": "First unresolved.", "candidates": [], "slots": {}}
    second_decision = {"request_id": second_id, "status": "unresolved", "explanation": "Second unresolved.", "candidates": [], "slots": {}}

    # Direct runtime assembly still rejects omitted or mistyped request_id on multi-request runtimes.
    omitted_second = {k: v for k, v in second_decision.items() if k != "request_id"}
    typo_second = {**second_decision, "request_id": typo_second_id}
    for bad in (omitted_second, typo_second):
        with pytest.raises(ValueError, match="Unknown validator decision request"):
            runtime.assemble(bad)
        with pytest.raises(ValueError, match="exactly one"):
            runtime.assemble_batch([first_decision, bad])

    # Batch finalization tool rejects omitted and mistyped request_ids.
    for bad in (omitted_second, typo_second):
        arguments = json.dumps({"results": [first_decision, bad]})
        rejected = await batch_tool.on_invoke_tool(tool_context(batch_tool.name, tool_call_id="fin-bad"), arguments)
        assert rejected["status"] == "rejected"
        assert state.accepted_results == ()

    # Exact per-item request_ids succeed.
    ok_args = json.dumps({"results": [second_decision, first_decision]})
    accepted = await batch_tool.on_invoke_tool(tool_context(batch_tool.name, tool_call_id="fin-ok"), ok_args)
    assert accepted["status"] == "accepted"
    assert [item.request_id for item in state.accepted_results] == [first_id, second_id]

    # Even a single-item batch tool keeps explicit request_id value and type validation.
    one_runtime = CompactValidatorRuntime([contract(first_id)], adapter)
    one_state = _ValidatorFinalizationState()
    one_batch_tool = _build_finalize_validator_batch_results_tool(
        jobs[:1], finalization_state=one_state, function_tool_factory=function_tool, compact_runtime=one_runtime,
    )
    one_batch_def = _decision_schema_def(one_batch_tool.params_json_schema, batch=True)
    assert "request_id" in one_batch_def.get("required", [])
    for bad_id in ("1" * 63 + "0", int(first_id)):
        bad_single_batch = await one_batch_tool.on_invoke_tool(
            tool_context(one_batch_tool.name, tool_call_id="fin-one-bad"),
            json.dumps({"results": [{**first_decision, "request_id": bad_id}]}),
        )
        assert bad_single_batch["status"] == "rejected"
        assert one_state.accepted_results == ()
