"""Direct builder runs use real package tools/state, without model or SQL calls."""

from agents import RunConfig as SDKRunConfig

import asyncio
from contextvars import Context
import json
from types import SimpleNamespace

from unittest.mock import AsyncMock
import pytest
from agents import Agent
from agents.tool_context import ToolContext

from src.lib.agent_studio import catalog_service
from src.lib.openai_agents import runner
from src.lib.openai_agents import extraction_builder_workspace as builder
from src.lib.openai_agents import streaming_tools


@pytest.fixture
def runtime(monkeypatch):
    monkeypatch.setattr(runner, "get_max_turns", lambda: 4)
    monkeypatch.setattr(runner, "get_collected_events", lambda: [])
    monkeypatch.setattr(runner, "set_live_event_list", lambda _events: None)
    monkeypatch.setattr(runner, "write_stream_event", lambda *a, **k: None)
    monkeypatch.setattr(runner, "write_extraction_trace_event", lambda **k: k)
    monkeypatch.setattr(builder, "write_extraction_trace_event", lambda **k: k)
    monkeypatch.setattr(runner, "_build_agents_run_config", lambda **kwargs: SDKRunConfig())
    return SimpleNamespace(client=None, provider=None)


async def run_direct(resources, agent, trace):
    return [event async for event in runner._run_agent_with_owned_resources(
        owned_openai_resources=resources, agent=agent,
        input_items=[{"role": "user", "content": "Extract the synthetic paper"}],
        user_id="synthetic-owner", document_id="synthetic-document",
        document_name="Synthetic paper", user_message="Extract", trace_id=trace,
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "specialist"])
@pytest.mark.parametrize(("group_count", "reason", "category"), [
    (0, "missing_mod_group", "missing_active_group"),
    (2, "ambiguous_mod_group", "ambiguous_active_group"),
])
async def test_topic_tag_membership_refusal_reaches_terminal_event(
    runtime, monkeypatch, caplog, nested, group_count, reason, category,
):
    from agr_ai_curation_alliance.domain_packs.topic_entity_tag import conversion
    from agr_ai_curation_alliance.tools import topic_entity_tag_builder_tools as tools
    from src.lib.config.groups_loader import get_valid_group_ids
    from src.lib.openai_agents.agents.supervisor_agent import _create_streaming_tool
    from src.lib.openai_agents.curator_errors import failure_for_event
    from tests.sdk_tool_context_support import tool_context

    captures = []

    def report(error, **kwargs):
        captures.append((error, kwargs))
        return True

    monkeypatch.setattr(conversion, "report_runtime_exception", report)
    tagger = Agent(name="Topic tagger", tools=[tools.finalize_topic_entity_tag_extraction], model="gpt-5.6-sol")
    tagger.authenticated_groups = (*get_valid_group_ids()[:group_count], "private-credential")
    if nested:
        delegate = _create_streaming_tool(
            agent=tagger, tool_name="ask_tagger", specialist_name=tagger.name,
            tool_description="Assess the paper.", propagate_errors=False, inline_chat_persistence=False,
        )
        agent = Agent(name="Supervisor", tools=[delegate], model=tagger.model)
    else:
        agent = tagger

    class Result:
        def __init__(self, active_agent):
            self.agent = active_agent

        async def stream_events(self):
            tool = self.agent.tools[0]
            args = '{"query":"private-paper"}' if tool.name == "ask_tagger" else '{"candidate_ids":[]}'
            await tool.on_invoke_tool(tool_context(tool.name, args), args)
            pytest.fail("An immutable membership refusal must stop the SDK tool call")
            yield  # This simulated SDK run streams no output before refusal.

    monkeypatch.setattr(runner.Runner, "run_streamed", lambda active, **_kwargs: Result(active))
    events = await run_direct(runtime, agent, "group-refusal")
    failure = events[-1]
    assert failure["type"] == "RUN_ERROR"
    assert failure_for_event(failure["data"]).category == category
    assert failure_for_event(failure["data"]).retryable is False
    assert not any(event["type"] in {"RUN_FINISHED", "STRUCTURED_RESULT"} for event in events)
    (error, fields), = captures
    assert fields["fingerprint"] == ("resolve_curator_mod", reason)
    assert "private-" not in str(error) + repr(fields) + repr(failure["data"])
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records
               if record.levelname == "ERROR")


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_bound", [False, True])
@pytest.mark.parametrize("reviewed_chat", [False, True])
@pytest.mark.parametrize("text_source", ["final_output", "message", "stream"])
@pytest.mark.parametrize("outcome", ["persisted", "persistence_failed", "missing_owner", "missing_session",
                                     "missing_finalization", "validator_failed"])
async def test_direct_chat_builder_requires_owned_durable_result(runtime, monkeypatch, outcome, profile_bound, text_source, reviewed_chat):
    from uuid import UUID
    from agr_ai_curation_alliance.tools.gene_builder_tools import finalize_gene_extraction
    from src.api import chat_common
    from src.schemas.execution_provenance import SourceDocumentProvenance
    from src.lib.openai_agents import extraction_trace_events

    document_id = "2a66f37b-1536-4eab-894e-d421046c838e"
    agent = Agent(name="Direct synthetic gene", model="gpt-5.6-sol", tools=[finalize_gene_extraction])
    agent.agent_key = "gene_extractor"
    agent.curation_metadata = {"launchable": True, "adapter_key": "gene"}
    payload = {"extracted_objects": [], "domain_pack_id": "gene"}
    receipt = None
    if profile_bound:
        from uuid import uuid4
        from src.schemas.agent_execution_revision import AgentExecutionReceipt, AgentOutputContract, GenericProfilePin

        agent.agent_key = "ca_" + str(uuid4())
        pin = GenericProfilePin(profile_id=uuid4(), profile_revision_id=uuid4(), revision=1,
                                fingerprint="sha256:" + "a" * 64)
        receipt = AgentExecutionReceipt(
            agent_id=uuid4(), agent_key=agent.agent_key, agent_revision_id=uuid4(), revision=1,
            fingerprint="sha256:" + "b" * 64,
            output_contract=AgentOutputContract(output_state="structured_extraction",
                                               output_mode="profile_bound_generic", generic_profile_ref=pin),
        ).model_dump(mode="json")
        agent.execution_receipt = receipt

        def require_envelope(value, *, execution_receipt, agent_key):
            assert execution_receipt == receipt
            assert agent_key == agent.agent_key

        agent.generic_profile = SimpleNamespace(
            receipt=pin.model_dump(mode="json"), require_envelope=require_envelope,
            require_candidate=lambda *_args, **_kwargs: None,
        )
    validated = {**payload, "metadata": {"inline_validator_dispatch_complete": True}}
    calls = []
    trace_records = []
    monkeypatch.setattr(runner, "write_stream_event", extraction_trace_events.write_stream_event)
    monkeypatch.setattr(extraction_trace_events, "write_extraction_trace_event",
                        lambda **kwargs: trace_records.append(kwargs))

    def capture(doc, user):
        assert (doc, user) == (document_id, "synthetic-owner")
        return None if outcome == "missing_owner" else SourceDocumentProvenance(document_id=UUID(doc))

    def persist(**kwargs):
        calls.append(kwargs)
        assert kwargs["execution_receipt"] == receipt
        if outcome == "persistence_failed":
            raise RuntimeError("synthetic persistence failure")
        return SimpleNamespace(extraction_result_id="571bb209-fd16-4516-8142-68f19ec06739",
                               result_ref="extraction-result:571bb209-fd16-4516-8142-68f19ec06739",
                               created_new=True, idempotency_key="synthetic-key", payload_hash="synthetic-hash")

    async def dispatch(value, **kwargs):
        assert json.loads(value) == payload
        assert kwargs["source_agent"].agent_key == agent.agent_key
        assert kwargs["source_agent"].model == agent.model
        assert kwargs["source_max_turns"] == 4
        assert kwargs["source_metadata"]["specialist_explanation"] == explanation
        if outcome == "validator_failed":
            raise streaming_tools.SpecialistOutputError(agent.name, "builder_finalization")
        if reviewed_chat:
            validated["metadata"]["validation_review_runtime"] = "chat"
            validated["specialist_explanation"] = explanation
        return json.dumps(validated)

    explanation = "  Findings, exclusions and uncertainty.\nComplete authored explanation.  "
    from agents.items import ItemHelpers
    monkeypatch.setattr(ItemHelpers, "text_message_output", lambda item: explanation)

    class Result:
        final_output = explanation if text_source == "final_output" else None

        async def stream_events(self):
            workspace = builder.get_active_extraction_builder_workspace()
            workspace.upsert_candidate(candidate_id="materialized", staged_fields=payload)
            if outcome != "missing_finalization":
                workspace.finalize(candidate_ids=["materialized"])
            if text_source == "message":
                yield SimpleNamespace(type="run_item_stream_event", item=SimpleNamespace(type="message_output_item"))
            if text_source == "stream":
                from openai.types.responses import ResponseTextDeltaEvent
                yield SimpleNamespace(type="raw_response_event", data=ResponseTextDeltaEvent(
                    type="response.output_text.delta", delta=explanation, item_id="item-1",
                    output_index=0, content_index=0, sequence_number=0, logprobs=[],
                ))

    monkeypatch.setattr(runner, "capture_source_document", capture)
    monkeypatch.setattr(runner, "persist_inline_validated_extraction_result", persist)
    monkeypatch.setattr(runner, "_dispatch_domain_envelope_validators_for_chat", dispatch)
    monkeypatch.setattr(runner.Runner, "run_streamed", lambda *a, **k: Result())
    events = []

    async def consume():
        async for event in runner._run_agent_with_owned_resources(
            owned_openai_resources=runtime, agent=agent, input_items=[], user_id="synthetic-owner",
            document_id=document_id, document_name="Synthetic paper", user_message="Extract this paper",
            trace_id="synthetic-trace", direct_chat_context=runner._DirectBuilderChatContext(
                session_id=None if outcome == "missing_session" else "synthetic-session", turn_id="synthetic-turn"),
        ):
            if event["type"] in {"INTERNAL_EXTRACTION_RESULT", "STRUCTURED_RESULT", "RUN_FINISHED"}:
                assert len(calls) == 1, "Success must follow durable persistence"
            if event["type"] == "INTERNAL_EXTRACTION_RESULT":
                recorded = [record for record in trace_records
                            if record["event_type"] == "extraction_builder.internal_result"]
                assert len(recorded) == 1, "Internal ref must be trace-recorded before yield"
                assert recorded[0]["trace_id"] == "synthetic-trace"
                assert recorded[0]["input_summary"]["extraction_result_id"] == event["details"]["extraction_result_id"]
                assert recorded[0]["input_summary"]["persistence"] == event["details"]["persistence"]
            events.append(event)

    if outcome == "missing_finalization":
        await consume()
        assert any(event["type"] == "RUN_ERROR" for event in events)
        assert not calls
        assert not any(event["type"] in {"INTERNAL_EXTRACTION_RESULT", "STRUCTURED_RESULT", "RUN_FINISHED"}
                       for event in events)
        return
    if outcome != "persisted":
        with pytest.raises(streaming_tools.SpecialistOutputError):
            await consume()
        assert not any(event["type"] in {"INTERNAL_EXTRACTION_RESULT", "STRUCTURED_RESULT", "RUN_FINISHED"}
                       for event in events)
        assert len(calls) == (1 if outcome == "persistence_failed" else 0)
        return

    await consume()
    assert len(calls) == 1
    stored = calls[0]
    assert stored["payload_json"] == {**validated, "specialist_explanation": explanation}
    assert (stored["document_id"], stored["user_id"], stored["origin_session_id"], stored["trace_id"]) == (
        document_id, "synthetic-owner", "synthetic-session", "synthetic-trace")
    assert stored["agent_key"] == stored["tool_name"] == agent.agent_key
    assert stored["metadata"]["execution_context"]["executed_query"] == "Extract this paper"
    assert stored["metadata"]["chat_turn_id"] == "synthetic-turn"
    internal = [event for event in events if event["type"] == "INTERNAL_EXTRACTION_RESULT"]
    assert len(internal) == 1
    assert events.index(internal[0]) < next(i for i, event in enumerate(events) if event["type"] == "STRUCTURED_RESULT")
    ref = chat_common._build_persisted_extraction_result_ref_from_tool_event(internal[0], tool_agent_map={})
    assert str(ref.extraction_result_id) == internal[0]["details"]["extraction_result_id"]
    assert ref.agent_key == agent.agent_key
    assert internal[0]["internal"].get("execution_receipt") == receipt
    assert chat_common._build_extraction_candidate_from_tool_event(
        internal[0], tool_agent_map={}, conversation_summary=None) is None


@pytest.mark.asyncio
async def test_direct_builder_binds_actual_package_stage_tool(runtime, monkeypatch):
    context = catalog_service.ToolExecutionContext(database_url="unused")
    stage = catalog_service._resolve_package_tool("stage_gene_mention_evidence", context)
    # The old direct path delegates this stateful tool to an isolated process.
    # Reject that boundary rather than launching any subprocess/provider/database.
    def no_subprocess():
        raise AssertionError("stateful builder tool escaped the active run")
    monkeypatch.setattr(catalog_service, "_get_package_tool_runner", no_subprocess)
    agent = Agent(name="Synthetic direct gene", model="gpt-5.6-sol", tools=[stage])
    observed = []

    class Result:
        final_output = "Finished"

        def __init__(self, active_agent):
            self.agent = active_agent

        async def stream_events(self):
            tool = self.agent.tools[0]
            value = await tool.on_invoke_tool(ToolContext(
                context=None, tool_name=tool.name, tool_call_id="synthetic-call", tool_arguments="{}",
            ), json.dumps({
                "pending_ref_id": "pending:gene:1", "mention": "synthetic gene",
                "evidence_record_ids": ["evidence-1"],
                "identity_resolution_notes": ["Synthetic unresolved identity"], "confidence": "high",
                "rationale": "The paper experimentally studies this gene.",
            }))
            assert "An error occurred" not in str(value)
            workspace = builder.get_active_extraction_builder_workspace()
            assert len(workspace.candidates) == 1
            observed.append(workspace)
            if False:
                yield None

    monkeypatch.setattr(runner.Runner, "run_streamed", lambda active, **k: Result(active))
    for trace in ("trace-first", "trace-second"):
        await run_direct(runtime, agent, trace)
    assert observed[0] is not observed[1]
    assert [item.run_id for item in observed] == ["trace-first", "trace-second"]
    assert agent.tools == [stage]


@pytest.mark.asyncio
@pytest.mark.parametrize("finalized", [True, False])
async def test_direct_builder_requires_and_harvests_canonical_finalization(runtime, monkeypatch, finalized):
    # Recognition stays registry-derived: this is the actual declared finalize tool.
    from agr_ai_curation_alliance.tools.gene_builder_tools import finalize_gene_extraction
    agent = Agent(name="Synthetic builder", model="gpt-5.6-sol", tools=[finalize_gene_extraction])
    assert streaming_tools.is_builder_materializer_agent(agent)
    expected = {"records": [{"id": "synthetic", "value": -0.0}]}
    agent.agent_key = "gene_extractor"
    agent.authenticated_groups = ("synthetic-curator",)
    agent.curation_metadata = {"launchable": True, "adapter_key": "gene"}
    workspaces = []
    dispatches = []

    async def dispatch(payload, **kwargs):
        dispatches.append(kwargs)
        assert json.loads(payload) == expected
        return payload

    monkeypatch.setattr(runner, "_dispatch_domain_envelope_validators_for_chat", dispatch)

    class Result:
        final_output = "Ordinary completion text, never the extraction payload"

        async def stream_events(self):
            workspace = builder.get_active_extraction_builder_workspace()
            workspaces.append(workspace)
            if finalized:
                workspace.upsert_candidate(candidate_id="materialized", staged_fields=expected)
                workspace.finalize(candidate_ids=["materialized"])
            if False:
                yield None

    monkeypatch.setattr(runner.Runner, "run_streamed", lambda *a, **k: Result())
    events = await run_direct(runtime, agent, "trace-finalization")
    if finalized:
        structured = [event for event in events if event["type"] == "STRUCTURED_RESULT"]
        assert len(structured) == 1
        assert structured[0]["data"]["result"] == {**expected, "specialist_explanation": Result.final_output}
        assert workspaces[0].finalized_candidate_ids == ("materialized",)
        assert list(workspaces[0].candidates) == ["materialized"]
        assert events[-1]["type"] == "RUN_FINISHED"
        assert len(dispatches) == 1
        assert dispatches[0]["source_agent_key"] == "gene_extractor"
        assert dispatches[0]["adapter_key"] == "gene"
        assert dispatches[0]["tool_name"] == "gene_extractor"
        assert dispatches[0]["is_builder_envelope"] is True
        assert dispatches[0]["runtime_context"].authenticated_groups == ("synthetic-curator",)
    else:
        assert any(event["type"] == "RUN_ERROR" for event in events)
        assert not any(event["type"] in {"STRUCTURED_RESULT", "RUN_FINISHED"} for event in events)
        assert not dispatches


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["accepted", "missing", "validator_failed"])
@pytest.mark.parametrize("launchable", [True, False])
async def test_actual_builder_tools_reach_benchmark_adapter(runtime, monkeypatch, outcome, launchable):
    from src.lib.benchmarks import runtime as adapter
    from src.lib.benchmarks.models import ResolvedBenchmarkCell
    from src.lib.openai_agents.tools import evidence_workspace
    from src.lib.openai_agents.benchmark_routing import active_benchmark_route

    context = catalog_service.ToolExecutionContext(database_url="unused")
    names = ["stage_gene_mention_evidence", "finalize_gene_extraction"]
    agent = Agent(name="Synthetic gene extractor", model="gpt-5.6-sol", tools=[
        catalog_service._resolve_package_tool(name, context) for name in names
    ])
    agent.agent_key = "gene_extractor"
    agent.authenticated_groups = ("synthetic-curator",)
    agent.curation_metadata = {"launchable": launchable, "adapter_key": "gene"}
    captured = {}
    trace_events = []
    monkeypatch.setattr(runner, "write_extraction_trace_event", lambda **k: trace_events.append(k))

    class Result:
        final_output = "Extraction finished."

        def __init__(self, active):
            self.agent = active

        async def stream_events(self):
            evidence_workspace._workspace_records().append({
                "evidence_record_id": "evidence-1", "entity": "synthetic gene",
                "verified_quote": "The synthetic gene was measured.",
                "chunk_id": "synthetic-chunk", "page": 1, "section": "Results",
            })
            args = [
                {"pending_ref_id": "pending:gene:1", "mention": "synthetic gene",
                 "evidence_record_ids": ["evidence-1"], "confidence": "high",
                 "rationale": "The paper experimentally studies this gene.",
                 "identity_resolution_notes": ["Synthetic unresolved identity"]},
                {"candidate_ids": ["gene-candidate-1"]},
            ]
            for tool, arguments in zip(self.agent.tools, args):
                if outcome == "missing" and tool.name == "finalize_gene_extraction":
                    break
                result = await tool.on_invoke_tool(ToolContext(
                    context=None, tool_name=tool.name, tool_call_id="synthetic-call",
                    tool_arguments=json.dumps(arguments),
                ), json.dumps(arguments))
                assert "An error occurred" not in str(result)
            workspace = builder.get_active_extraction_builder_workspace()
            captured["workspace"] = workspace
            if outcome != "missing":
                assert workspace.finalization is not None
                captured["canonical"] = workspace.finalization.payload
            if False:
                yield None

    from src.lib.config.models_loader import get_default_model

    default_model = get_default_model()
    assert default_model is not None

    async def dispatch(payload, **kwargs):
        assert kwargs["source_agent_key"] == "gene_extractor"
        assert kwargs["tool_name"] == "gene_extractor"
        # The adapter's frozen plan survives into post-stream validation.
        route = active_benchmark_route("agent:gene_extractor")
        assert route is not None and route.model == default_model.model_id
        captured["dispatch"] = json.loads(payload)
        if outcome == "validator_failed":
            raise streaming_tools.SpecialistOutputError("Synthetic gene extractor", "builder_finalization")
        return payload

    async def with_resources(**kwargs):
        async for event in runner._run_agent_with_owned_resources(
            owned_openai_resources=runtime, **kwargs,
        ):
            assert event["type"] != "INTERNAL_EXTRACTION_RESULT"
            yield event

    def reject_chat_io(*args, **kwargs):
        raise AssertionError("Benchmark entered CHAT persistence/ownership capture")

    monkeypatch.setattr(runner, "capture_source_document", reject_chat_io)
    monkeypatch.setattr(runner, "persist_inline_validated_extraction_result", reject_chat_io)
    monkeypatch.setattr(runner, "get_langfuse", lambda: None)
    for name in ("commit_pending_prompts", "_log_used_prompts_to_db", "provider_context_preflight",
                 "start_extraction_trace_run", "clear_extraction_trace_run"):
        monkeypatch.setattr(runner, name, lambda *a, **k: None)
    doc_context = SimpleNamespace(hierarchy={}, section_count=lambda: 0, to_agent_kwargs=lambda: {})
    monkeypatch.setattr(adapter.DocumentContext, "fetch", AsyncMock(return_value=doc_context))

    monkeypatch.setattr(runner.Runner, "run_streamed", lambda active, **k: Result(active))
    monkeypatch.setattr(runner, "_dispatch_domain_envelope_validators_for_chat", dispatch)
    # Keep the real adapter -> run_agent_streamed call, including route=agent.
    monkeypatch.setattr(runner, "_run_agent_with_tracing", with_resources)
    monkeypatch.setattr(adapter, "get_agent_by_id", lambda *a, **k: agent)
    cell = ResolvedBenchmarkCell.model_validate({
        "cell_id": "cell", "case_id": "case", "configuration_id": "config", "repetition": 1,
        "target": {"kind": "agent", "id": "gene_extractor"},
        "input": {"resolver": "fixture", "reference": "paper", "version": "1", "digest": "sha256:" + "0" * 64},
        "routes": {"agent:gene_extractor": {"provider": default_model.provider, "model": default_model.model_id}},
    })
    call = adapter.execute_resolved_agent_cell(cell, {
        "messages": [{"role": "user", "content": "Extract"}], "user_id": "synthetic-owner",
        "document_id": "2a66f37b-1536-4eab-894e-d421046c838e", "document_name": "Synthetic paper",
    }, "synthetic-cell")
    if outcome == "accepted":
        result = await call
        assert result.output == {**captured["canonical"], "specialist_explanation": "Extraction finished."}
        assert captured["canonical"] == captured["dispatch"]
        assert captured["workspace"].finalization.source_candidate_ids == ("gene-candidate-1",)
        assert not any(event["event_type"] == "extraction_builder.top_level_curation_shaped_structured_output"
                       for event in trace_events)
    else:
        with pytest.raises((RuntimeError, streaming_tools.SpecialistOutputError)):
            await call


@pytest.mark.asyncio
async def test_binding_failure_restores_parent_state(runtime, monkeypatch):
    from src.lib.openai_agents.tools import evidence_workspace
    parent = builder.ExtractionBuilderWorkspace(run_id="parent")
    parent_evidence = [{"evidence_record_id": "parent-evidence"}]
    builder_token = builder.set_active_extraction_builder_workspace(parent)
    evidence_token = evidence_workspace.set_active_evidence_records(parent_evidence)

    def reject(*args, **kwargs):
        raise ValueError("synthetic binding failure")

    monkeypatch.setattr(runner, "_bind_run_state_into_tools", reject)
    try:
        agent = SimpleNamespace(name="Synthetic", model="gpt-5.6-sol", tools=[SimpleNamespace(name="unknown")])
        with pytest.raises(ValueError, match="synthetic binding failure"):
            await run_direct(runtime, agent, "rejected")
        assert builder.get_active_extraction_builder_workspace() is parent
        assert evidence_workspace.get_active_evidence_records_snapshot() == parent_evidence
    finally:
        builder.reset_active_extraction_builder_workspace(builder_token)
        evidence_workspace.reset_active_evidence_records(evidence_token)


@pytest.mark.asyncio
async def test_direct_expression_stage_preserves_unresolved_mentions_without_resolver(runtime, monkeypatch):
    stage = catalog_service._resolve_package_tool(
        "stage_gene_expression_observation", catalog_service.ToolExecutionContext(database_url="unused"),
    )
    agent = Agent(name="Synthetic expression", model="gpt-6.1-sol", tools=[stage])
    observed = []

    class Result:
        final_output = "Expression staging complete"

        def __init__(self, active):
            self.agent = active

        async def stream_events(self):
            arguments = json.dumps({
                "pending_ref_id": "synthetic-expression",
                "evidence_record_ids": ["synthetic-evidence"],
                "where_expressed_statement": "Synthetic expression observation",
                "negated": False,
                "rationale": "The paper reports this expression observation.",
                "data_provider": "WB",
                "subject": {"mention": "synthetic", "proposed_primary_external_id": None},
                "reference": {"mention": "PMID:39550471"},
                "controlled_fields": [{
                    "field_path": "relation.name", "mention": "is_expressed_in", "proposed_curie": None,
                }],
                "condition_relations": None,
            })
            tool = self.agent.tools[0]
            # Real package tool in a fresh Context must still use this run's bound workspace.
            value = await asyncio.create_task(tool.on_invoke_tool(ToolContext(
                context=None, tool_name=tool.name, tool_call_id="stage", tool_arguments=arguments,
            ), arguments), context=Context())
            assert value.model_dump(mode="json")["status"] == "ok"
            workspace = builder.get_active_extraction_builder_workspace()
            observed.append(workspace)
            candidate = next(iter(workspace.candidates.values()))
            assert candidate.staged_fields["relation"]["mention"] == "is_expressed_in"
            assert candidate.staged_fields["relation"]["name"] is None
            assert candidate.staged_fields["relation"]["resolution_state"] == "unresolved"
            assert candidate.staged_fields["relation"]["lookup_outcome"] == "not_validated"
            if False:
                yield None

    monkeypatch.setattr(runner.Runner, "run_streamed", lambda active, **k: Result(active))
    parent = builder.ExtractionBuilderWorkspace(run_id="parent")
    token = builder.set_active_extraction_builder_workspace(parent)
    try:
        for trace in ("first", "second"):
            await run_direct(runtime, agent, trace)
            assert builder.get_active_extraction_builder_workspace() is parent
        assert observed[0] is not observed[1]
        assert [workspace.run_id for workspace in observed] == ["first", "second"]
        assert not parent.candidates
        assert agent.tools == [stage]
    finally:
        builder.reset_active_extraction_builder_workspace(token)


@pytest.mark.asyncio
@pytest.mark.parametrize("save_fails", [False, True])
async def test_direct_validator_original_precedes_success_and_is_not_an_extraction(runtime, monkeypatch, save_fails):
    from tests.unit.lib.openai_agents.test_streaming_tools_helpers import _package_schema, _validator_result_payload

    schema = _package_schema("GeneResultEnvelope")
    payload = _validator_result_payload(agent_id="gene_validation", gene_candidates=[])
    payload["explanation"] = "Exact β original " * 1000
    typed = schema.model_validate(payload)
    agent = Agent(name="Direct gene validator", model="gpt-5.6-sol", output_type=schema)
    agent.agent_key = "gene_validation"
    # The fixture delivers an already typed final output, bypassing only the model.
    monkeypatch.setattr(runner, "_structured_specialist_finalization_required", lambda *a, **k: False)
    calls = []
    def persist(original, **scope):
        calls.append((original, scope))
        assert original == typed.model_dump(mode="json")
        assert scope["user_id"] == "synthetic-owner"
        assert scope["session_id"] == "synthetic-session"
        if save_fails:
            raise RuntimeError("synthetic SQL failure")
        return "validator-result:5d7728da-cd28-4aeb-865d-6be07c2b16cd"
    class Result:
        final_output = typed
        async def stream_events(self):
            if False:
                yield None
    monkeypatch.setattr(runner, "persist_validator_result", persist)
    monkeypatch.setattr(runner.Runner, "run_streamed", lambda *a, **k: Result())
    events = []
    async def consume():
        async for event in runner._run_agent_with_owned_resources(
            owned_openai_resources=runtime, agent=agent, input_items=[], user_id="synthetic-owner",
            document_id=None, document_name=None, user_message="Validate", trace_id="validator-trace",
            direct_chat_context=runner._DirectBuilderChatContext("synthetic-session", "turn-1"),
        ):
            if event["type"] in {"STRUCTURED_RESULT", "RUN_FINISHED"}:
                assert len(calls) == 1
            events.append(event)
    if save_fails:
        from src.lib.openai_agents.curator_errors import classify_failure
        with pytest.raises(runner.SpecialistOutputError, match="could not be saved") as failure:
            await consume()
        classified = classify_failure(failure.value)
        assert classified.category == "persistence_failed"
        assert classified.retryable is False
        assert not any(event["type"] in {"RUN_FINISHED", "STRUCTURED_RESULT"} for event in events)
    else:
        await consume()
        assert next(event for event in events if event["type"] == "STRUCTURED_RESULT")["data"]["validator_result_ref"].startswith("validator-result:")
        assert not any(event["type"] == "INTERNAL_EXTRACTION_RESULT" for event in events)


@pytest.mark.asyncio
async def test_direct_builder_capture_keeps_executable_followup_contract(runtime, monkeypatch):
    """Exercise the real direct runner -> inline capture -> follow-up adapter seam."""
    from uuid import UUID, uuid4
    from agr_ai_curation_alliance.tools.gene_builder_tools import finalize_gene_extraction
    from src.lib.validation_review.chat import ACTIVE_CHAT_REVIEW
    from src.lib.validation_review.extractor_adapter import ExtractorAdapter
    from src.lib.validation_review import extractor_phase
    from src.lib.validation_history import runtime as history_runtime, store
    from src.schemas.domain_envelope import DomainEnvelope
    from src.schemas.execution_provenance import SourceDocumentProvenance

    document_id = str(uuid4())
    envelope = DomainEnvelope(envelope_id=uuid4().hex, domain_pack_id='fixture', extracted_objects=[])
    payload = envelope.model_dump(mode='json')
    agent = Agent(name='Direct builder', model='test', instructions='Extract the supplied paper', tools=[finalize_gene_extraction])
    agent.agent_key = 'gene_extractor'
    agent.curation_metadata = {'launchable': True, 'adapter_key': 'gene'}
    baseline = {}
    received = []
    def capture(**kwargs):
        baseline.update(kwargs)
        return kwargs['envelope']
    class Review:
        async def receive(self, env, pack, **kwargs):
            received.append(kwargs['source_agent'])
            env.metadata['validation_review_runtime'] = 'chat'
            return env.model_dump_json()
    class Result:
        final_output = 'Extraction retained'
        async def stream_events(self):
            workspace = builder.get_active_extraction_builder_workspace()
            workspace.upsert_candidate(candidate_id='record', staged_fields=payload)
            workspace.finalize(candidate_ids=['record'])
            if False:
                yield
    monkeypatch.setattr(runner.Runner, 'run_streamed', lambda *a, **kw: Result())
    monkeypatch.setattr(history_runtime, 'capture_extraction', capture)
    monkeypatch.setattr('src.lib.curation_workspace.domain_envelope_normalization.domain_envelope_from_extraction_result',
                        lambda *a, **kw: envelope)
    monkeypatch.setattr('src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id', lambda _: object())
    monkeypatch.setattr(runner, 'capture_source_document', lambda *a: SourceDocumentProvenance(document_id=UUID(document_id)))
    monkeypatch.setattr(runner, 'persist_inline_validated_extraction_result', lambda **kw: SimpleNamespace(
        extraction_result_id=str(uuid4()), result_ref='saved', created_new=True, idempotency_key='key', payload_hash='hash'))
    token = ACTIVE_CHAT_REVIEW.set(Review())
    try:
        events = [event async for event in runner._run_agent_with_owned_resources(
            owned_openai_resources=runtime, agent=agent, input_items=[], user_id='owner', document_id=document_id,
            document_name='Paper', user_message='Extract', trace_id='direct-contract',
            direct_chat_context=runner._DirectBuilderChatContext(session_id='session', turn_id='turn'))]
    finally:
        ACTIVE_CHAT_REVIEW.reset(token)
    assert not any(event['type'] == 'RUN_ERROR' for event in events)
    assert len(received) == 1
    contract = baseline['provenance']['extractor_contract']
    assert contract == extractor_phase.contract(received[0], max_turns=4)
    monkeypatch.setattr(store, 'read_baseline', lambda *a: baseline)
    context = SimpleNamespace(history_scope=store.HistoryScope('owner', document_id, 'session'))
    adapter = ExtractorAdapter(context, 'artifact', authenticated_groups=(), checkpoint_provider=lambda: None,
                               source_agent=received[0])
    assert adapter.resolve_agent(adapter.receipt) is received[0]
