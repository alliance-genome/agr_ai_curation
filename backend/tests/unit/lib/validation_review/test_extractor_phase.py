"""The follow-up uses the saved extractor's identity and a narrower tool surface."""
import json
from types import SimpleNamespace

import pytest
from agents import Agent, ModelSettings, function_tool

from src.lib.validation_history.store import HistoryScope
from src.lib.validation_review import extractor_phase
from src.lib.validation_review.protocol import TARGETED_EXTRACTION_PROTOCOL


@pytest.mark.asyncio
async def test_followup_actual_runner_input_and_tools(phase_trace, monkeypatch):
    @function_tool
    def read_section(section: str) -> str:
        return "Materials and Methods"

    @function_tool
    def finalize_extraction() -> str:
        return "not permitted"

    @function_tool
    def dispatch_other_agent() -> str:
        return "not permitted"

    from src.lib.openai_agents.config import build_default_model_retry
    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    agent = Agent(name="Saved extractor", model="gpt-test", instructions="Domain extraction policy",
                  model_settings=ModelSettings(retry=build_default_model_retry()),
                  tools=[read_section, finalize_extraction, dispatch_other_agent])
    monkeypatch.setattr("src.lib.packages.tool_roles.tool_metadata_by_name", lambda: {
        "read_section": {"paper_source": True},
        "finalize_extraction": {"builder_finalization": True, "builder_run_state": True},
    })
    packet = {"context": {"original_entries": [{"entry_id": "entry", "value": "Discussion mention"}],
        "previous_validation": [{"answer": "Organism unclear", "assessed_input": "exact initial input"}],
        "supervisor_request": {"instructions": "Read Methods for the organism"},
        "attempt": {"entry": {"ordinal": 2, "ceiling": 2, "remaining_after": 0}}},
        "history": {"records": [{"fact_id": "context", "sha256": "exact"}], "reader": "read_supplied_history"}}
    answer = {"entries": [{"entry_id": "entry", "outcome": "no_new_information",
        "assessment": "The paper does not clarify this mention.", "remaining_uncertainty": "Organism unknown",
        "proposed_values": [], "evidence_record_ids": []}]}
    answer["entries"][0].update(outcome="proposed_correction", proposed_values=[{
        "field_path": "organism", "value": {"name": "Drosophila melanogaster", "notes": [None, "Methods"]},
        "evidence_record_ids": [], "collection_mappings": []}])
    wire_answer = json.loads(json.dumps(answer))
    proposed = wire_answer["entries"][0]["proposed_values"][0]
    proposed["value_json"] = json.dumps(proposed.pop("value"))
    seen = []
    configs = phase_trace.configs

    async def run(phase, input_value, **kwargs):
        seen.append(phase)
        from src.lib.prompts.context import get_used_prompt_runs
        assert get_used_prompt_runs()[-1].agent_name == phase.name
        assert phase_trace.events[-1]['trace_context'] == {'trace_id': 'phase-trace', 'parent_span_id': 'phase-parent'}
        assert configs[-1]['instructions'] == phase.instructions
        assert configs[-1]['tools'] == [tool.name for tool in phase.tools]
        assert configs[-1]['model_settings']['retry']['policy']['id'] == 'agr.default_model_retry'
        assert configs[-1]['model_settings']['retry']['max_retries'] == 3
        assert json.loads(input_value) == packet
        assert kwargs["max_turns"] == 17
        assert phase.model == agent.model
        assert phase.handoffs == []
        assert phase.tool_surface.mode == "eager_policy"
        assert {tool.name for tool in phase.tools} == {"read_section", "read_supplied_history"}
        assert TARGETED_EXTRACTION_PROTOCOL in phase.instructions
        assert "Domain extraction policy" in phase.instructions
        return SimpleNamespace(final_output=wire_answer)

    monkeypatch.setattr("src.lib.openai_agents.runner.run_agent_with_owned_openai_resources", run)
    result = await extractor_phase.invoke(agent,
        scope=HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session"),
        artifact_id="artifact", packet=packet, packet_bytes=2048, max_turns=17, evidence_records=[])
    assert result.model_dump(mode="json") == answer
    assert len(seen) == 1
    assert configs[0]['agent_name'] == seen[0].name
    assert configs[0]['instructions'] == seen[0].instructions
    assert configs[0]['tools'] == [tool.name for tool in seen[0].tools]
    assert configs[0]['metadata']['review_phase'] == 'extractor_followup'
    assert configs[0]['metadata']['effective_prompt_hash']
    assert len(agent.tools) == 3
    assert agent.instructions == "Domain extraction policy"


def _recheck_phase(monkeypatch, evidence_records):
    """A follow-up phase whose paper tools pause together, like one model turn."""
    import asyncio

    hold = SimpleNamespace(barrier=None)

    async def turn():
        await hold.barrier.wait()

    @function_tool
    async def read_section(section_name: str) -> str:
        await turn()
        return "section text"

    @function_tool
    async def read_subsection(parent_section: str, subsection: str) -> str:
        await turn()
        return "subsection text"

    @function_tool
    async def read_chunk(chunk_index: int) -> str:
        await turn()
        return "passage text"

    @function_tool
    async def search_document(query: str) -> str:
        await turn()
        return "matches"

    @function_tool
    async def record_evidence(entity: str) -> str:
        await turn()
        return "recorded"

    @function_tool
    async def list_recorded_evidence(limit: int = 100) -> str:
        await turn()
        return "listed"

    @function_tool
    async def get_recorded_evidence(evidence_record_id: str) -> str:
        await turn()
        return "detail"

    @function_tool
    async def read_supplied_history(fact_id: str, sha256: str, offset: int = 0) -> str:
        await turn()
        return "supplied context"

    paper = [read_section, read_subsection, read_chunk, search_document, record_evidence,
             list_recorded_evidence, get_recorded_evidence]
    agent = Agent(name="Saved extractor", model="gpt-test", instructions="Domain extraction policy",
                  model_settings=ModelSettings(), tools=paper)
    monkeypatch.setattr("src.lib.packages.tool_roles.tool_metadata_by_name",
                        lambda: {tool.name: {"paper_source": True} for tool in paper})
    monkeypatch.setattr(extractor_phase, "create_history_reader", lambda *a, **kw: read_supplied_history)
    monkeypatch.setattr("src.lib.openai_agents.evidence_summary.build_record_evidence_summary_record",
                        lambda *, tool_name, tool_input, tool_output: (
                            {"evidence_record_id": "evidence-1", "entity": json.loads(tool_input)["entity"]}
                            if tool_name == "record_evidence" else None))
    packet = {"history": {"records": [{"fact_id": "context", "sha256": "exact"}]}}
    phase = extractor_phase.create_phase(agent, scope=HistoryScope("owner", "00000000-0000-0000-0000-000000000001",
        "session"), artifact_id="artifact", packet=packet, packet_bytes=2048, evidence_records=evidence_records)
    tools = {tool.name: tool for tool in phase.tools}

    async def burst(*calls):
        from agents.tool_context import ToolContext
        hold.barrier = asyncio.Barrier(len(calls))
        await asyncio.gather(*(
            tools[name].on_invoke_tool(ToolContext(context=None, tool_name=name, tool_call_id=f"call-{index}",
                                                   tool_arguments=json.dumps(arguments)), json.dumps(arguments))
            for index, (name, arguments) in enumerate(calls)))
    return burst


@pytest.mark.asyncio
async def test_recheck_paper_work_shows_progress_lines_in_the_live_review(phase_trace, monkeypatch):
    """Tonight's first re-check (trace 58b3683e), one burst per model turn."""
    from src.lib.openai_agents import streaming_tools
    from src.lib.validation_review.progress import review_progress

    events, evidence = [], []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", events.append)
    streaming_tools.set_live_event_list([])
    try:
        with review_progress("episode"):
            burst = _recheck_phase(monkeypatch, evidence)
            await burst(("read_supplied_history", {"fact_id": "context", "sha256": "exact"}))
            await burst(("read_section", {"section_name": "Supporting Information"}),
                        ("read_section", {"section_name": "Methods"}),
                        ("search_document", {"query": "p13A p13A9 FRT82B transgenic mutation"}))
            await burst(("read_subsection", {"parent_section": "Results and Discussion",
                                             "subsection": "2.5. Linking Phenotype to Genotype"}),
                        ("read_chunk", {"chunk_index": 23}), ("read_chunk", {"chunk_index": 33}),
                        ("search_document", {"query": "transgenic transgene FRT FLP"}))
            await burst(("search_document", {"query": "FRT"}), ("search_document", {"query": "transgenic"}),
                        ("search_document", {"query": "p13A"}))
            await burst(("record_evidence", {"entity": "crb p13A9 isoform-mutant characterization"}))
            await burst(("list_recorded_evidence", {}))
            await burst(("get_recorded_evidence", {"evidence_record_id": "evidence-749adde5a3969f5a"}))
    finally:
        streaming_tools.set_live_event_list(None)
    lines = [event["details"] for event in events if event["type"] == "TOOL_START"]
    assert [line["friendlyName"] for line in lines] == [
        "Supervisor review: extraction agent reading the re-check request",
        "Supervisor review: extraction agent reading Supporting Information",
        "Supervisor review: extraction agent reading Methods",
        "Supervisor review: extraction agent searching the paper",
        "Supervisor review: extraction agent reading Results and Discussion: 2.5. Linking Phenotype to Genotype",
        "Supervisor review: extraction agent reading a passage",
        "Supervisor review: extraction agent searching the paper",
        "Supervisor review: extraction agent searching the paper",
        "Supervisor review: extraction agent saving evidence",
        "Supervisor review: extraction agent checking saved evidence",
        "Supervisor review: extraction agent checking saved evidence",
    ]
    assert {(line["reviewPhase"], line["episodeId"], line["agentDisplayName"]) for line in lines} == {
        ("supervisor_review", "episode", "Supervisor review")}
    assert all(line["isSpecialistInternal"] is True for line in lines)
    assert not any("evidence-749adde5a3969f5a" in line["friendlyName"] or "toolArgs" in line for line in lines)
    assert evidence == [{"evidence_record_id": "evidence-1", "entity": "crb p13A9 isoform-mutant characterization"}]


@pytest.mark.asyncio
async def test_recheck_lines_need_a_live_review(phase_trace, monkeypatch):
    from src.lib.openai_agents import streaming_tools

    events, evidence = [], []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", events.append)
    streaming_tools.set_live_event_list([])
    try:
        burst = _recheck_phase(monkeypatch, evidence)
        await burst(("read_section", {"section_name": "Methods"}))
        await burst(("record_evidence", {"entity": "crb p13A9"}))
    finally:
        streaming_tools.set_live_event_list(None)
    assert events == []
    assert evidence == [{"evidence_record_id": "evidence-1", "entity": "crb p13A9"}]


@pytest.mark.asyncio
async def test_a_failed_paper_read_still_lets_the_next_read_show_its_line(phase_trace, monkeypatch):
    from agents.tool_context import ToolContext
    from src.lib.openai_agents import streaming_tools
    from src.lib.validation_review.progress import review_progress

    calls = []

    @function_tool(failure_error_function=None)
    async def read_section(section_name: str) -> str:
        calls.append(section_name)
        if len(calls) == 1:
            raise RuntimeError("document store unavailable")
        return "section text"

    agent = Agent(name="Saved extractor", model="gpt-test", instructions="Domain extraction policy",
                  model_settings=ModelSettings(), tools=[read_section])
    monkeypatch.setattr("src.lib.packages.tool_roles.tool_metadata_by_name",
                        lambda: {"read_section": {"paper_source": True}})
    captured = []
    monkeypatch.setattr("src.lib.openai_agents.evidence_summary.build_record_evidence_summary_record",
                        lambda **kwargs: captured.append(kwargs) or None)
    events, evidence = [], []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", events.append)
    arguments = json.dumps({"section_name": "Methods"})
    streaming_tools.set_live_event_list([])
    try:
        with review_progress("episode"):
            phase = extractor_phase.create_phase(agent, scope=HistoryScope(
                "owner", "00000000-0000-0000-0000-000000000001", "session"), artifact_id="artifact",
                packet={"history": {"records": [{"fact_id": "context", "sha256": "exact"}]}},
                packet_bytes=2048, evidence_records=evidence)
            tool = next(tool for tool in phase.tools if tool.name == "read_section")
            context = ToolContext(context=None, tool_name=tool.name, tool_call_id="call", tool_arguments=arguments)
            with pytest.raises(RuntimeError, match="document store unavailable"):
                await tool.on_invoke_tool(context, arguments)
            assert await tool.on_invoke_tool(context, arguments) == "section text"
    finally:
        streaming_tools.set_live_event_list(None)
    assert [event["details"]["friendlyName"] for event in events if event["type"] == "TOOL_START"] == [
        "Supervisor review: extraction agent reading Methods",
        "Supervisor review: extraction agent reading Methods",
    ]
    assert len(captured) == 1 and evidence == []


def test_every_paper_tool_line_is_plain_language():
    from src.lib.validation_review.progress import recheck_line

    for tool, arguments in [("read_section", {}), ("read_section", {"section_name": " "}),
                            ("read_subsection", {"parent_section": "Results"}), ("read_chunk", {"chunk_index": 4}),
                            ("search_document", {"query": "crb"}), ("record_evidence", {}),
                            ("attach_evidence_to_object", {}), ("detach_evidence_from_object", {}),
                            ("discard_recorded_evidence", {}), ("update_recorded_evidence_metadata", {}),
                            ("list_recorded_evidence", {}), ("get_recorded_evidence", {}),
                            ("read_supplied_history", {}), ("read_figure_panel", {"panel": "2B"})]:
        line = recheck_line(tool, json.dumps(arguments))
        assert line.startswith("extraction agent "), tool
        assert "_" not in line and tool not in line
    assert recheck_line("read_section", "{not json") == "extraction agent reading a section"
    assert recheck_line("read_subsection", json.dumps({"parent_section": "Results", "subsection": ""})) == (
        "extraction agent reading Results")
    assert recheck_line("read_subsection", json.dumps({"subsection": "Fly stocks"})) == (
        "extraction agent reading Fly stocks")
    assert recheck_line("read_section", json.dumps({"section_name": 4})) == "extraction agent reading a section"
    assert recheck_line("read_figure_panel", "{}") == "extraction agent working with the paper"


def test_resumed_extractor_reconstructs_original_context_and_reauthorizes(monkeypatch):
    from src.lib.validation_review.extractor_adapter import ExtractorAdapter
    from src.lib.validation_review.decisions import ReviewContext
    context = ReviewContext(HistoryScope('owner', '00000000-0000-0000-0000-000000000001', 'session'), 'episode', 'supervisor')
    original = Agent(name='Saved extractor', model='gpt-test', instructions='Domain policy plus original paper context')
    original.review_reconstruction_context = extractor_phase.reconstruction_context({
        'document_name': 'paper.pdf', 'sections': [{'title': 'Methods'}],
        'additional_runtime_context': ['Configured extraction instructions'],
        'model_reasoning_override': 'high', 'user_id': 'must-not-restore', 'api_key': 'must-not-save',
        'active_groups': ['OLD_GROUP'], 'authenticated_groups': ['OLD_GROUP'],
    })
    pinned = extractor_phase.contract(original, max_turns=17)
    receipt = {'agent_key': 'saved', 'execution_receipt': None, 'contract': pinned}
    monkeypatch.setattr('src.lib.validation_history.store.read_baseline', lambda *a: {'provenance': {
        'agent_key': 'saved', 'execution_receipt': None, 'extractor_contract': pinned}})
    monkeypatch.setattr('src.lib.agent_studio.custom_profile_validators.runtime_validator_user_id', lambda _: 7)
    calls = []
    def build(key, **kwargs):
        calls.append((key, kwargs))
        assert kwargs['user_id'] == 'owner' and kwargs['db_user_id'] == 7
        assert kwargs['active_groups'] == ['TEAM_A']
        assert kwargs['authenticated_groups'] == ['TEAM_A']
        assert kwargs['document_name'] == 'paper.pdf'
        assert kwargs['sections'] == [{'title': 'Methods'}]
        assert kwargs['additional_runtime_context'] == ['Configured extraction instructions']
        assert 'api_key' not in kwargs
        rebuilt = original.clone()
        rebuilt.review_reconstruction_context = extractor_phase.reconstruction_context(kwargs)
        return rebuilt
    monkeypatch.setattr('src.lib.agent_studio.catalog_service.get_agent_by_id', build)
    adapter = ExtractorAdapter(context, 'artifact', authenticated_groups=['TEAM_A'], checkpoint_provider=lambda: None)
    rebuilt = adapter.resolve_agent(receipt)
    assert extractor_phase.contract(rebuilt, max_turns=17) == pinned
    assert len(calls) == 1


def test_followup_offer_propagates_unexpected_catalog_failure(monkeypatch):
    from unittest.mock import Mock
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.validation_review.extractor_adapter import ExtractorAdapter

    context = ReviewContext(HistoryScope("7", "00000000-0000-0000-0000-000000000001", "session"),
                            "episode", "supervisor")
    agent = Agent(name="Extractor", model="test", instructions="Extract.")
    monkeypatch.setattr("src.lib.validation_history.store.read_baseline", lambda *args: {"provenance": {
        "agent_key": "saved", "extractor_contract": extractor_phase.contract(agent, max_turns=2)}})
    failure = ValueError("Unexpected catalog failure")
    monkeypatch.setattr("src.lib.agent_studio.catalog_service.get_agent_by_id", Mock(side_effect=failure))
    adapter = ExtractorAdapter(context, "artifact", authenticated_groups=(), checkpoint_provider=lambda: None)
    with pytest.raises(ValueError) as raised:
        adapter.check_followup()
    assert raised.value is failure


@pytest.mark.asyncio
async def test_old_contract_stops_before_admission_and_provider(monkeypatch):
    from unittest.mock import Mock, AsyncMock
    from src.lib.validation_review.extractor_adapter import ExtractorAdapter
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.validation_review.admission import ReviewStopped
    from src.lib.validation_review import extraction_scheduling, extraction_execution

    context = ReviewContext(HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session"), "episode", "supervisor")
    monkeypatch.setattr("src.lib.validation_history.store.read_baseline", lambda *a: {"provenance": {
        "agent_key": "saved", "extractor_contract": {"followup_protocol": "previous protocol"}}})
    checkpoint, schedule, execute = Mock(), Mock(), AsyncMock()
    monkeypatch.setattr(extraction_scheduling, "request", schedule)
    monkeypatch.setattr(extraction_execution, "execute", execute)
    adapter = ExtractorAdapter(context, "artifact", authenticated_groups=(), checkpoint_provider=checkpoint)
    with pytest.raises(ReviewStopped, match="fresh_extraction_required"):
        await adapter.request(operation_id="followup", parent_decision_id="decision",
                              entry_ids=["record"], instructions="Look again")
    checkpoint.assert_not_called()
    schedule.assert_not_called()
    execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_changed_source_agent_cannot_request_without_reading_a_packet(monkeypatch):
    from unittest.mock import Mock
    from src.lib.validation_review.admission import ReviewStopped
    from src.lib.validation_review.decisions import ReviewContext
    from src.lib.validation_review.extractor_adapter import ExtractorAdapter

    context = ReviewContext(HistoryScope("owner", "00000000-0000-0000-0000-000000000001", "session"), "episode", "supervisor")
    agent = Agent(name="Extractor", model="test", instructions="Original instructions.")
    pinned = extractor_phase.contract(agent, max_turns=2)
    monkeypatch.setattr("src.lib.validation_history.store.read_baseline", lambda *args: {"provenance": {
        "agent_key": "extractor", "extractor_contract": pinned}})
    checkpoint = Mock()
    adapter = ExtractorAdapter(context, "artifact", authenticated_groups=(),
                               checkpoint_provider=checkpoint, source_agent=agent)
    agent.instructions = "Changed instructions."
    with pytest.raises(ReviewStopped, match="configured_extractor_changed"):
        await adapter.request(operation_id="recheck", parent_decision_id="decision",
                              entry_ids=["record"], instructions="Check again")
    checkpoint.assert_not_called()
