"""Focused helper tests for streaming_tools core runtime behavior."""

from tests.sdk_tool_context_support import tool_context
import asyncio
import json
import copy
import os
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
from src.lib.domain_packs.validator_dispatch import ValidatorRuntimeContext
from agents import AgentOutputSchema
from pydantic import BaseModel
from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history





from src.lib.curation_workspace import adapter_registry
import src.lib.curation_workspace.domain_envelope_normalization as domain_envelope_normalization
from src.lib.config import schema_discovery
from src.lib.domain_packs.resolvable_values import unresolved_value
from src.lib.openai_agents import streaming_tools
from src.lib.openai_agents.models import (
    GeneExtractionResultEnvelope,
)
from src.lib.prompts.context import (
    bind_prompt_run,
    clear_prompt_context,
    commit_pending_prompts,
    get_used_prompt_runs,
    set_pending_prompts,
)
from src.models.sql.prompts import PromptTemplate
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
from src.schemas.models.domain_envelope_extraction import DomainEnvelopeExtractionResult


pytestmark = pytest.mark.usefixtures("isolated_validation_history", "isolated_baseline_capture")


@pytest.fixture
def isolated_baseline_capture(monkeypatch):
    from src.lib.validation_history import runtime
    captured = []
    def capture(**kwargs):
        captured.append(copy.deepcopy(kwargs["typed"]))
        return kwargs["envelope"]
    monkeypatch.setattr(runtime, "capture_extraction", capture)
    return captured



REPO_ROOT = Path(__file__).resolve().parents[5]
REPO_PACKAGES_DIR = REPO_ROOT / "packages"


class _Envelope(BaseModel):
    value: str


class _StructuredToolResult(BaseModel):
    status: str | None = None
    status_code: int | None = None
    message: str


class _FakeRunResult:
    def __init__(self, events=None, final_output=None, new_items=None):
        self._events = events or []
        self.final_output = final_output
        self.new_items = new_items or []

    async def stream_events(self):
        for event in self._events:
            yield event

    def to_input_list(self):
        return [{"role": "user", "content": "prior query"}]


class _FakeFailingRunResult:
    final_output = None
    new_items = []

    def __init__(self, error):
        self.error = error

    async def stream_events(self):
        if False:
            yield None
        raise self.error

    def to_input_list(self):
        return [{"role": "user", "content": "prior query"}]


def _saved_file_events(payload, tool_name="finalize_and_save"):
    return [SimpleNamespace(type="run_item_stream_event", item=item) for item in (
        SimpleNamespace(type="tool_call_item", name=tool_name,
                        raw_item=SimpleNamespace(arguments="{}")),
        SimpleNamespace(type="tool_call_output_item", output=json.dumps(payload),
                        raw_item=SimpleNamespace()),
    )]


@pytest.mark.asyncio
@pytest.mark.parametrize("file_format", ["csv", "tsv", "json"])
@pytest.mark.parametrize("final_text", ["Your file is ready.", None])
async def test_saved_file_metadata_reaches_supervisor_and_card(monkeypatch, file_format, final_text):
    emitted = []
    payload = {"status": "ok", "file_id": "5e8b8b20-8fc5-4caa-9973-a3081d28eeeb",
               "filename": f"occurrences.{file_format}", "format": file_format,
               "download_url": "/api/files/5e8b8b20-8fc5-4caa-9973-a3081d28eeeb/download",
               "size_bytes": 15035, "secret": "must-not-leak"}
    duplicate = {"status": "invalid", "code": "already_finalized", "saved_file": True,
                 "finalized_file": payload}
    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _: None)
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)
    calls = []
    def run(*args, **kwargs):
        calls.append(True)
        return _FakeRunResult(events=_saved_file_events(payload) + _saved_file_events(duplicate),
                              final_output=final_text)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", run)
    agent = SimpleNamespace(name="Formatter", tools=[], output_type=None, instructions="", model="gpt-4o")
    output = await streaming_tools.run_specialist_with_events(agent, "export", "Formatter", max_turns=3)
    handoff = json.loads(output)
    assert handoff["status"] == "ok" and handoff["saved_file"] is True
    cards = [event for event in emitted if event["type"] == "FILE_READY"]
    assert len(cards) == 1
    assert handoff["file"] == cards[0]["details"]
    assert handoff["file"]["download_url"] == payload["download_url"]
    assert "must-not-leak" not in output
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_file_handoff_isolation_and_failed_save(monkeypatch):
    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _: None)
    monkeypatch.setattr(streaming_tools, "add_specialist_event", lambda _: None)
    class InterleavedResult(_FakeRunResult):
        async def stream_events(self):
            for event in self._events:
                await asyncio.sleep(0)
                yield event
    def run(agent, *args, **kwargs):
        payload = ({"status": "ok", "file_id": agent.name, "filename": agent.name + ".csv",
                    "download_url": "/api/files/" + agent.name + "/download"}
                   if agent.name != "failed" else {"status": "invalid", "errors": ["save failed"]})
        return InterleavedResult(events=_saved_file_events(payload), final_output="Your CSV is ready.")
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", run)
    async def invoke(name):
        agent = SimpleNamespace(name=name, tools=[], output_type=None, instructions="", model="gpt-4o")
        return await streaming_tools.run_specialist_with_events(agent, "export", name, max_turns=3)
    first, second, failed = await asyncio.gather(invoke("first"), invoke("second"), invoke("failed"))
    assert json.loads(first)["file"]["file_id"] == "first"
    assert json.loads(second)["file"]["file_id"] == "second"
    assert failed == "Your CSV is ready."  # Prose is not promoted to a saved-file contract.


@pytest.mark.parametrize("payload", [{"status": "invalid"}, {"status": "cannot_complete", "saved_file": False}, "ready", {}])
def test_unsuccessful_formatter_output_has_no_saved_handoff(payload):
    assert streaming_tools._formatter_saved_file_handoff(payload) is None


def test_saved_file_missing_metadata_reports_handoff_problem_not_failed_save():
    result = streaming_tools._formatter_saved_file_handoff({"status": "ok", "file_id": "saved"})
    assert result["saved_file"] is True
    assert result["status"] == "handoff_error"
    assert result["missing_fields"] == ["filename", "download_url"]
    assert "file" not in result


class _FakeContextManager:
    def __init__(self, value=None):
        self.value = value

    def __enter__(self):
        return self.value

    def __exit__(self, exc_type, exc, tb):
        return None


def test_agent_runtime_curation_adapter_key_reads_attached_metadata():
    agent = SimpleNamespace(curation_metadata={"adapter_key": "gene", "launchable": True})

    assert streaming_tools._agent_runtime_curation_adapter_key(agent) == "gene"


def test_agent_runtime_curation_adapter_key_requires_launchable_metadata():
    agent = SimpleNamespace(curation_metadata={"adapter_key": "gene"})

    assert streaming_tools._agent_runtime_curation_adapter_key(agent) is None


def test_agent_runtime_canonical_agent_key_reads_attached_key():
    agent = SimpleNamespace(agent_key="ca_11111111-2222-3333-4444-555555555555")

    assert (
        streaming_tools._agent_runtime_canonical_agent_key(agent)
        == "ca_11111111-2222-3333-4444-555555555555"
    )


@pytest.fixture(autouse=True)
def _reset_streaming_state():
    clear_prompt_context()
    streaming_tools.reset_consecutive_call_tracker()
    streaming_tools.clear_collected_events()
    streaming_tools.set_live_event_list(None)
    yield
    clear_prompt_context()
    streaming_tools.reset_consecutive_call_tracker()
    streaming_tools.clear_collected_events()
    streaming_tools.set_live_event_list(None)


@pytest.fixture(scope="module")
def _repo_package_curation_registry():
    # The repo package registry is intentionally shared: rebuilding it costs
    # about 1.5s, while these dispatch tests vary metadata/env around a stable
    # package set rather than mutating the package registry itself.
    original_packages_dir = os.environ.get("AGR_RUNTIME_PACKAGES_DIR")
    os.environ["AGR_RUNTIME_PACKAGES_DIR"] = str(REPO_PACKAGES_DIR)
    adapter_registry.load_curation_adapter_registry.cache_clear()
    try:
        yield
    finally:
        adapter_registry.load_curation_adapter_registry.cache_clear()
        if original_packages_dir is None:
            os.environ.pop("AGR_RUNTIME_PACKAGES_DIR", None)
        else:
            os.environ["AGR_RUNTIME_PACKAGES_DIR"] = original_packages_dir


def test_extract_model_identifier_handles_string_and_object():
    assert streaming_tools._extract_model_identifier("gpt-4o") == "gpt-4o"
    assert streaming_tools._extract_model_identifier(SimpleNamespace(model=" groq/llama ")) == "groq/llama"
    assert streaming_tools._extract_model_identifier(SimpleNamespace()) == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("accept", [True, False])
async def test_structured_result_callback_only_receives_accepted_copy(monkeypatch, accept):
    captured = []
    states = []
    accepted = {"status": "unresolved", "resolved_values": {}, "evidence": [{"evidence_record_id": "ev-1"}]}
    original_state = streaming_tools._StructuredSpecialistFinalizationState

    def state_factory(**kwargs):
        state = original_state(**{**kwargs, "required": True})
        states.append(state)
        return state

    class RepairResult(_FakeRunResult):
        async def stream_events(self):
            states[0].last_rejection = {"message": "Repair the rejected decision"}
            assert captured == []
            if accept:
                states[0].accepted_payload = json.loads(json.dumps(accepted))
            if False:
                yield None

    monkeypatch.setattr(streaming_tools, "_StructuredSpecialistFinalizationState", state_factory)
    monkeypatch.setattr(streaming_tools, "_configure_structured_specialist_finalization", lambda runtime, *args, **kwargs: runtime)
    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda agent: None)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", lambda *args, **kwargs: RepairResult(final_output="untrusted prose"))

    def display_only(*args, **kwargs):
        assert len(captured) == 1
        return "supervisor display summary"

    monkeypatch.setattr(streaming_tools, "_reduce_specialist_output_for_supervisor", display_only)

    def receive(payload):
        captured.append(payload)
        payload["evidence"][0]["evidence_record_id"] = "consumer-local-change"

    agent = SimpleNamespace(name="Fixture validator", tools=[], output_type=None,
                            instructions="", model="gpt-4o")
    run = streaming_tools.run_specialist_with_events(agent, "validate", "Fixture validator",
        max_turns=3, tool_name="validate_fixture", inline_chat_persistence=False,
        validated_result_callback=receive)
    if not accept:
        with pytest.raises(streaming_tools.SpecialistOutputError):
            await run
        assert captured == []
        return
    assert await run == "supervisor display summary"
    assert len(captured) == 1
    assert states[0].accepted_payload == accepted
    assert captured[0] is not states[0].accepted_payload


@pytest.mark.asyncio
async def test_run_specialist_preserves_parent_tracing_and_enables_sensitive_data(monkeypatch):
    captured = {}
    sentry_calls = []

    class FakeSentrySpan:
        def set_data(self, key, value):
            sentry_calls.append(("data", key, value))

    def _run_streamed(_agent, *args, **kwargs):
        captured["run_config"] = kwargs["run_config"]
        captured["builder_workspace"] = streaming_tools._active_builder_workspace_or_none()
        return _FakeRunResult(events=[], final_output="specialist output", new_items=[])

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", _run_streamed)
    monkeypatch.setattr(
        streaming_tools,
        "gen_ai_conversation_scope",
        lambda _conversation_id: _FakeContextManager(),
    )

    def _fake_sentry_span(**kwargs):
        sentry_calls.append(("span", kwargs))
        return _FakeContextManager(FakeSentrySpan())

    monkeypatch.setattr(streaming_tools, "gen_ai_invoke_agent_span", _fake_sentry_span)

    parent_config = streaming_tools.RunConfig(
        tracing_disabled=False,
        trace_include_sensitive_data=False,
        workflow_name="parent workflow",
        group_id="session-1",
    )
    agent = SimpleNamespace(
        name="Plain Text Specialist",
        agent_key="ca_pinned_specialist",
        generic_profile=SimpleNamespace(receipt={"revision": 7}),
        execution_receipt={"agent_key": "ca_pinned_specialist", "revision": 3},
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
        group_tool_exposure={
            "active_group_ids": [],
            "base_tool_ids": ["base_helper"],
            "added_tool_ids": [],
            "denied_tool_ids": ["zfin_helper"],
        },
    )

    result = await streaming_tools.run_specialist_with_events(
        agent=agent,
        input_text="summarize findings",
        specialist_name="Plain Text Specialist",
        run_config=parent_config,
        max_turns=3,
        tool_name=None,
    )

    assert result == "specialist output"
    workspace = captured["builder_workspace"]
    assert workspace.agent_id == "ca_pinned_specialist"
    assert workspace.generic_profile is agent.generic_profile
    assert workspace.execution_receipt == agent.execution_receipt
    assert workspace.execution_receipt is not agent.execution_receipt
    assert captured["run_config"].tracing_disabled is False
    assert captured["run_config"].trace_include_sensitive_data is True
    assert captured["run_config"].workflow_name == "parent workflow"
    assert captured["run_config"].group_id == "session-1"
    initial_span = next(
        call
        for call in sentry_calls
        if call[0] == "span" and call[1]["workflow"] == "specialist_tool"
    )
    assert initial_span[1]["span_data"]["ai_curation.agent.group_tool_exposure"] == {
        "active_group_ids": [],
        "base_tool_ids": ["base_helper"],
        "added_tool_ids": [],
        "denied_tool_ids": ["zfin_helper"],
    }
    post_stream_span = next(
        call
        for call in sentry_calls
        if call[0] == "span" and call[1]["workflow"] == "specialist_tool_post_stream"
    )
    assert post_stream_span[1]["output_preview"] == "specialist output"
    assert post_stream_span[1]["finalization_status"] == "accepted"


@pytest.mark.asyncio
async def test_run_specialist_records_sentry_error_for_stream_creation_failure(monkeypatch):
    sentry_calls = []
    context_exits = {"conversation": 0, "span": 0}

    class FakeSentrySpan:
        def set_data(self, key, value):
            sentry_calls.append(("data", key, value))

    class RecordingContextManager(_FakeContextManager):
        def __init__(self, kind, value=None):
            super().__init__(value)
            self.kind = kind

        def __exit__(self, exc_type, exc, tb):
            context_exits[self.kind] += 1
            return None

    def _raise_stream_creation_error(*args, **kwargs):
        raise ConnectionError("Responses stream could not be created.")

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(
        streaming_tools.Runner,
        "run_streamed",
        _raise_stream_creation_error,
    )
    monkeypatch.setattr(
        streaming_tools,
        "gen_ai_conversation_scope",
        lambda _conversation_id: RecordingContextManager("conversation"),
    )

    def _fake_sentry_span(**kwargs):
        sentry_calls.append(("span", kwargs))
        return RecordingContextManager("span", FakeSentrySpan())

    monkeypatch.setattr(streaming_tools, "gen_ai_invoke_agent_span", _fake_sentry_span)

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    with pytest.raises(ConnectionError, match="Responses stream could not be created"):
        await streaming_tools.run_specialist_with_events(
            agent=agent,
            input_text="summarize findings",
            specialist_name="Plain Text Specialist",
            max_turns=3,
            tool_name=None,
        )

    error_span = next(
        call
        for call in sentry_calls
        if call[0] == "span" and call[1]["workflow"] == "specialist_tool_post_stream"
    )
    assert error_span[1]["finalization_status"] == "error"
    assert (
        error_span[1]["span_data"]["ai_curation.error.detail"]["error_type"]
        == "ConnectionError"
    )
    assert (
        error_span[1]["span_data"]["ai_curation.error.detail"]["phase"]
        == "specialist_start_streamed"
    )
    assert context_exits == {"conversation": 2, "span": 2}


@pytest.mark.asyncio
async def test_run_specialist_preserves_stream_creation_error_when_sentry_recording_fails(
    monkeypatch,
):
    context_managers = []
    sentry_span_calls = 0

    class RecordingContextManager(_FakeContextManager):
        def __init__(self, kind, value=None, *, enter_error=None):
            super().__init__(value)
            self.kind = kind
            self.enter_error = enter_error
            self.exit_count = 0
            context_managers.append(self)

        def __enter__(self):
            if self.enter_error is not None:
                raise self.enter_error
            return super().__enter__()

        def __exit__(self, exc_type, exc, tb):
            self.exit_count += 1
            return None

    def _raise_stream_creation_error(*args, **kwargs):
        raise ConnectionError("Responses stream could not be created.")

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(
        streaming_tools.Runner,
        "run_streamed",
        _raise_stream_creation_error,
    )
    monkeypatch.setattr(
        streaming_tools,
        "gen_ai_conversation_scope",
        lambda _conversation_id: RecordingContextManager("conversation"),
    )

    def _fake_sentry_span(**kwargs):
        nonlocal sentry_span_calls
        sentry_span_calls += 1
        return RecordingContextManager(
            "span",
            enter_error=(
                RuntimeError("Sentry outcome span failed")
                if sentry_span_calls == 2
                else None
            ),
        )

    monkeypatch.setattr(streaming_tools, "gen_ai_invoke_agent_span", _fake_sentry_span)

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    with pytest.raises(ConnectionError, match="Responses stream could not be created"):
        await streaming_tools.run_specialist_with_events(
            agent=agent,
            input_text="summarize findings",
            specialist_name="Plain Text Specialist",
            max_turns=3,
            tool_name=None,
        )

    outer_contexts = [context_managers[0], context_managers[1]]
    assert [context.kind for context in outer_contexts] == ["conversation", "span"]
    assert [context.exit_count for context in outer_contexts] == [1, 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("already_captured", [False, True])
async def test_run_specialist_records_sentry_error_for_stream_failure(monkeypatch, caplog, already_captured):
    from src.lib.observability.sentry import before_send

    error = TimeoutError("Responses websocket connect timed out")
    if already_captured:
        cause = RuntimeError("PRIVATE PROVIDER ERROR")
        cause._ai_curation_sentry_captured = True
        error.__cause__ = cause
    sentry_calls = []
    context_exits = {"conversation": 0, "span": 0}

    class FakeSentrySpan:
        def set_data(self, key, value):
            sentry_calls.append(("data", key, value))

    class RecordingContextManager(_FakeContextManager):
        def __init__(self, kind, value=None):
            super().__init__(value)
            self.kind = kind

        def __exit__(self, exc_type, exc, tb):
            context_exits[self.kind] += 1
            return None

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(
        streaming_tools.Runner,
        "run_streamed",
        lambda *args, **kwargs: _FakeFailingRunResult(error),
    )
    monkeypatch.setattr(
        streaming_tools,
        "gen_ai_conversation_scope",
        lambda _conversation_id: RecordingContextManager("conversation"),
    )

    def _fake_sentry_span(**kwargs):
        sentry_calls.append(("span", kwargs))
        return RecordingContextManager("span", FakeSentrySpan())

    monkeypatch.setattr(streaming_tools, "gen_ai_invoke_agent_span", _fake_sentry_span)

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    with pytest.raises(TimeoutError, match="Responses websocket connect timed out"):
        await streaming_tools.run_specialist_with_events(
            agent=agent,
            input_text="summarize findings",
            specialist_name="Plain Text Specialist",
            max_turns=3,
            tool_name=None,
        )

    error_span = next(
        call
        for call in sentry_calls
        if call[0] == "span" and call[1]["workflow"] == "specialist_tool_post_stream"
    )
    assert error_span[1]["finalization_status"] == "error"
    assert error_span[1]["span_data"]["ai_curation.error.detail"]["error_type"] == "TimeoutError"
    assert error_span[1]["span_data"]["ai_curation.error.detail"]["phase"] == "specialist_stream"
    assert ("data", "ai_curation.finalization.status", "error") in sentry_calls
    assert context_exits == {"conversation": 2, "span": 2}
    record, = [record for record in caplog.records if "stream error:" in record.message]
    assert "PRIVATE PROVIDER ERROR" not in record.message
    assert (before_send({"level": "error"}, {"log_record": record}) is None) == already_captured


@pytest.mark.asyncio
async def test_run_specialist_without_parent_config_keeps_sdk_tracing_disabled(monkeypatch):
    captured = {}

    def _run_streamed(_agent, *args, **kwargs):
        captured["run_config"] = kwargs["run_config"]
        return _FakeRunResult(events=[], final_output="specialist output", new_items=[])

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", _run_streamed)

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    result = await streaming_tools.run_specialist_with_events(
        agent=agent,
        input_text="summarize findings",
        specialist_name="Plain Text Specialist",
        max_turns=3,
        tool_name=None,
    )

    assert result == "specialist output"
    assert captured["run_config"].tracing_disabled is True
    assert captured["run_config"].trace_include_sensitive_data is True


def test_build_json_only_instruction_includes_schema_when_available():
    text = streaming_tools._build_json_only_instruction(_Envelope)
    assert "IMPORTANT OUTPUT FORMAT REQUIREMENT" in text
    assert "model_json_schema" not in text
    assert "value" in text


def test_build_json_only_instruction_without_schema():
    text = streaming_tools._build_json_only_instruction(None)
    assert "IMPORTANT OUTPUT FORMAT REQUIREMENT" in text
    assert "schema exactly" not in text.lower()


def test_domain_envelope_output_schema_uses_relaxed_sdk_strictness():
    source_agent = SimpleNamespace(
        name="Gene Extraction",
        output_type=GeneExtractionResultEnvelope,
    )

    runtime_agent = streaming_tools._apply_relaxed_output_schema_if_needed(
        source_agent,
        GeneExtractionResultEnvelope,
    )

    assert runtime_agent is not source_agent
    assert isinstance(runtime_agent.output_type, AgentOutputSchema)
    assert runtime_agent.output_type.output_type is GeneExtractionResultEnvelope
    assert runtime_agent.output_type.is_strict_json_schema() is False


def test_non_domain_envelope_output_schema_keeps_default_sdk_strictness():
    source_agent = SimpleNamespace(name="Simple Agent", output_type=_Envelope)

    runtime_agent = streaming_tools._apply_relaxed_output_schema_if_needed(
        source_agent,
        _Envelope,
    )

    assert runtime_agent is source_agent


def test_builder_materializer_agent_detection_uses_finalization_tool_name():
    assert streaming_tools.is_builder_materializer_agent(
        SimpleNamespace(
            tools=[
                SimpleNamespace(name="search_document"),
                SimpleNamespace(name="finalize_gene_expression_extraction"),
            ]
        )
    )
    assert not streaming_tools.is_builder_materializer_agent(
        SimpleNamespace(tools=[SimpleNamespace(name="search_document")])
    )


def _package_schema(schema_name: str):
    schemas = schema_discovery.discover_agent_schemas(force_reload=True)
    return schemas[schema_name]


def _finalization_config(tool_name: str) -> dict:
    return streaming_tools._agent_structured_finalization_config(
        SimpleNamespace(),
        tool_name=tool_name,
    )


def _validator_result_payload(
    *,
    status: str = "resolved",
    agent_id: str = "gene_ontology_lookup",
    target_inputs: dict | None = None,
    expected_fields: list[str] | None = None,
    lookup_attempts: list[dict] | None = None,
    missing_expected_fields: list[str] | None = None,
    resolved_values: dict | None = None,
    resolved_objects: list[dict] | None = None,
    **schema_fields,
) -> dict:
    return {
        "status": status,
        "request_id": "request-lookup-1",
        "validator_binding_id": "binding-lookup-1",
        "validator_agent": {
            "package_id": "agr.alliance",
            "agent_id": agent_id,
        },
        "target": {
            "domain_pack_id": "lookup",
            "object_type": "lookup_target",
            "object_id": "lookup-target-1",
            "object_role": "validated_reference",
            "field_path": "payload.term",
            "expected_fields": expected_fields or ["results"],
            "input_values": target_inputs or {"go_id": "GO:0003677"},
        },
        "resolved_values": resolved_values or {},
        "resolved_objects": resolved_objects or [],
        "missing_expected_fields": missing_expected_fields or [],
        "candidates": [],
        "lookup_attempts": lookup_attempts or [],
        "curator_message": "Lookup checked.",
        "explanation": "Lookup result is tied to API evidence.",
        **schema_fields,
    }


def _lookup_attempt(
    *,
    provider: str = "quickgo_api_call",
    url: str = "https://www.ebi.ac.uk/QuickGO/services/ontology/go/terms/GO:0003677",
    outcome: str = "success",
    result_count: int = 1,
) -> dict:
    return {
        "provider": provider,
        "method": "GET",
        "query": {"url": url},
        "result_count": result_count,
        "outcome": outcome,
    }


def _lookup_tool_call(
    *,
    tool_name: str = "quickgo_api_call",
    url: str = "https://www.ebi.ac.uk/QuickGO/services/ontology/go/terms/GO:0003677",
    status: str = "ok",
    status_code: int = 200,
    data: dict | None = None,
) -> streaming_tools.SpecialistToolCall:
    return streaming_tools.SpecialistToolCall(
        tool_name=tool_name,
        tool_args={"url": url, "method": "GET"},
        output_payload={
            "status": status,
            "status_code": status_code,
            "data": data if data is not None else {"results": [{"id": "GO:0003677"}]},
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_mapped", [False, True])
@pytest.mark.parametrize("lookup_outcome", ["success", "ambiguous"])
async def test_compact_streaming_finalization_copies_provider_facts_and_counts(
    monkeypatch, _repo_package_curation_registry, profile_mapped, lookup_outcome,
):
    from agents import function_tool
    from agents.tool_context import ToolContext
    from src.lib.domain_packs.compact_runtime import runtime_for_schema
    from src.schemas.domain_validator import DomainValidationRequest

    schema = _package_schema("AlleleResultEnvelope")
    request = DomainValidationRequest(request_id="compact", validator_binding_id="allele",
        validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
        target={"domain_pack_id": "test"}, selected_inputs={"symbol": "Example"},
        expected_result_fields={"curie": "allele.curie"})
    source = {"status": "ok", "lookup_status": lookup_outcome, "data": {"items": [{"input": "Example", "results": [
        {"curie": f"MGI:{i}", "symbol": "Example", "data_provider": None} for i in range(26)
    ]}]}}

    @function_tool
    def agr_curation_query(method: str, symbol: str) -> dict:
        return source

    runtime = runtime_for_schema([request], result_schema=schema,
        profile_request_ids=("compact",) if profile_mapped else ())
    config = _finalization_config("ask_allele_validation_specialist")
    state = streaming_tools._StructuredSpecialistFinalizationState(
        required=True, tool_name="finalize_allele_validation_result", config=config,
        output_type_name="AlleleResultEnvelope", agent_name="Allele")
    calls = []
    source_agent = SimpleNamespace(tools=[agr_curation_query], output_type=schema, instructions="")
    agent = streaming_tools._configure_structured_specialist_finalization(source_agent, source_agent,
        expected_output_type=schema, finalization_state=state, tool_calls=calls,
        live_evidence_records=[], compact_runtime=runtime)
    assert agent.output_type is None
    assert source_agent.output_type is schema
    args = {"method": "search_alleles", "symbol": "Example"}
    context = ToolContext(context=None, tool_name="agr_curation_query", tool_call_id="raw-lookup",
                          tool_arguments=json.dumps(args))
    response = json.loads(await agent.tools[0].on_invoke_tool(context, json.dumps(args)))
    calls.append(streaming_tools.SpecialistToolCall(tool_name="agr_curation_query", tool_args=args,
        output_payload=streaming_tools._tool_output_payload_for_finalization("agr_curation_query", response,
            finalization_config=config)))
    ref = response["validator_record_refs"][0]["record_ref"]
    decision = {"request_id": "compact", "status": "resolved", "explanation": "Evidence supports this allele.",
        "candidates": [{"record_ref": ref, "disposition": "selected", "explanation": "Scientific match."}],
        "slots": {"curie": {"kind": "record", "record_ref": ref, "field": "curie"}}}
    finalizer = agent.tools[-1]
    incomplete = {**decision, "slots": {}}
    rejected = await finalizer.on_invoke_tool(ToolContext(context=None, tool_name=finalizer.name,
        tool_call_id="incomplete", tool_arguments=json.dumps({"result": incomplete})),
        json.dumps({"result": incomplete}))
    assert rejected["status"] == "rejected"
    assert state.accepted_payload is None
    assert state.incomplete_payload["status"] == "resolved"
    assert state.incomplete_payload["explanation"] == decision["explanation"]
    assert state.incomplete_payload["candidates"][0]["value"] == "MGI:0"
    assert state.incomplete_payload["output_issues"]
    recorded = []
    workspace = SimpleNamespace(finalization=None, record_validation_failure=lambda **kwargs: recorded.append(kwargs))
    with pytest.raises(streaming_tools.SpecialistOutputError) as terminal:
        streaming_tools._raise_missing_structured_specialist_finalization(
            state=state, specialist_name="Allele validator", builder_workspace=workspace,
            tool_name=finalizer.name, candidate_id="candidate-1",
        )
    assert terminal.value.details[0]["incomplete_validator_result"] == state.incomplete_payload
    assert recorded[0]["errors"][0]["incomplete_validator_result"] == state.incomplete_payload
    finalized = await finalizer.on_invoke_tool(ToolContext(context=None, tool_name=finalizer.name,
        tool_call_id="finalize", tool_arguments=json.dumps({"result": decision})), json.dumps({"result": decision}))
    assert finalized["status"] == "accepted", finalized
    assert state.accepted_payload["resolved_values"] == {"curie": "MGI:0"}
    assert state.accepted_payload["lookup_attempts"][0]["result_count"] == 26
    assert state.accepted_payload["lookup_attempts"][0]["outcome"] == lookup_outcome
    assert state.accepted_payload["allele_candidates"][0]["data_provider"] is None
    assert state.accepted_payload["candidates"][0]["details"]["scientific_assessment"]["explanation"] == "Scientific match."
    if profile_mapped:
        assert state.accepted_payload["resolved_objects"] == []
    assert "validator_result" not in finalized


@pytest.mark.asyncio
async def test_compact_streaming_accepts_unresolved_judgment_without_lookup(_repo_package_curation_registry):
    from agents.tool_context import ToolContext
    from src.lib.domain_packs.compact_runtime import runtime_for_schema
    from src.schemas.domain_validator import DomainValidationRequest

    schema = _package_schema("GeneResultEnvelope")
    request = DomainValidationRequest(request_id="no-lookup", validator_binding_id="gene",
        validator_agent={"package_id": "agr.alliance", "agent_id": "gene_validation"},
        target={"domain_pack_id": "test"}, expected_result_fields={"identifier": "gene.id"})
    runtime = runtime_for_schema([request], result_schema=schema)
    state = streaming_tools._StructuredSpecialistFinalizationState(required=True,
        tool_name="finalize_gene_validation_result", output_type_name="GeneResultEnvelope",
        agent_name="Gene", config=_finalization_config("ask_gene_validation_specialist"))
    frozen_instructions = (
        "Keep the curator's matching criteria.\n"
        "You must call at least one of agr_curation_query before final output."
    )
    source_agent = SimpleNamespace(name="Saved gene", instructions=frozen_instructions,
        tools=[], output_type=schema)
    configured = streaming_tools._configure_structured_specialist_finalization(
        copy.copy(source_agent), source_agent, expected_output_type=schema,
        finalization_state=state, tool_calls=[], live_evidence_records=[], compact_runtime=runtime)
    assert source_agent.instructions == frozen_instructions
    assert configured.instructions.startswith(frozen_instructions)
    assert "supersedes earlier blanket requirements" in configured.instructions[len(frozen_instructions):]
    assert "Preserve the curator's scientific criteria" in configured.instructions
    finalizer = next(tool for tool in configured.tools if tool.name == state.tool_name)
    decision = {"request_id": request.request_id, "status": "unresolved",
                "explanation": "The supplied evidence does not identify a gene.", "slots": {}, "candidates": []}
    args = json.dumps({"result": decision})
    response = await finalizer.on_invoke_tool(ToolContext(context=None, tool_name=finalizer.name,
        tool_call_id="no-lookup-finalize", tool_arguments=args), args)
    assert response["status"] == "accepted", response
    assert state.accepted_payload["status"] == "unresolved"
    assert state.accepted_payload["explanation"] == decision["explanation"]
    assert state.accepted_payload["lookup_attempts"] == []
    agent = SimpleNamespace(tools=[SimpleNamespace(name="agr_curation_query")])
    assert streaming_tools._required_tool_failure_message(agent=agent, specialist_name="Gene", tool_calls=[]) is None


@pytest.mark.parametrize("change", [
    {"method": "get_allele"},
    {"query": {"symbol": "other", "data_provider": "MGI"}},
    {"query": {"data_provider": "MGI"}},
])
def test_lookup_attempt_requires_exact_method_and_query(change):
    call = streaming_tools.SpecialistToolCall(
        tool_name="agr_curation_query",
        tool_args={"method": "search_alleles", "symbol": "Example", "data_provider": "MGI"},
    )
    attempt = {"method": "search_alleles", "query": {"symbol": "Example", "data_provider": "MGI"}}
    assert streaming_tools._lookup_attempt_matches_tool_call(attempt, call)
    attempt.update(change)
    assert not streaming_tools._lookup_attempt_matches_tool_call(attempt, call)


@pytest.mark.parametrize("reported", [0, 1, 27])
def test_lookup_count_must_equal_returned_bulk_records(reported, _repo_package_curation_registry):
    config = _finalization_config("ask_allele_validation_specialist")
    args = {"method": "search_alleles", "symbol": "Example"}
    call = streaming_tools.SpecialistToolCall(
        tool_name="agr_curation_query", tool_args=args,
        output_payload={"status": "ok", "data": {"items": [
            {"results": [{"curie": f"MGI:{group}-{i}"} for i in range(count)]}
            for group, count in enumerate((1, 20, 5))
        ]}},
    )
    payload = _validator_result_payload(status="unresolved", missing_expected_fields=["results"],
        lookup_attempts=[{"provider": "agr_curation_query", "method": args["method"],
                          "query": {"symbol": "Example"}, "outcome": "success", "result_count": reported}])
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(
        payload, output_type_name="AlleleResultEnvelope", finalization_config=config, tool_calls=[call])
    assert any(error["field"].endswith(".result_count") for error in errors)
    payload["lookup_attempts"][0]["result_count"] = 26
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(
        payload, output_type_name="AlleleResultEnvelope", finalization_config=config, tool_calls=[call])
    assert not errors


@pytest.mark.parametrize("path", ["allele_candidates", "resolved_objects", "resolved_values"])
@pytest.mark.parametrize("source_provider,claimed,accepted", [(None, "MGI", False), ("WB", "MGI", False), ("MGI", "MGI", True), (None, None, True)])
def test_allele_provider_requires_same_record(path, source_provider, claimed, accepted,
                                             _repo_package_curation_registry):
    config = _finalization_config("ask_allele_validation_specialist")
    raw = {"status": "ok", "data": {"items": [{"results": [
        {"curie": "MGI:1", "symbol": "Example", "data_provider": source_provider},
        {"curie": "MGI:2", "symbol": "Other", "data_provider": "MGI"},
    ]}]}}
    call = streaming_tools.SpecialistToolCall(
        tool_name="agr_curation_query", tool_args={"method": "search_alleles", "symbol": "Example"},
        output_payload=streaming_tools._tool_output_payload_for_finalization(
            "agr_curation_query", raw, finalization_config=config),
    )
    record = {"allele_id": "MGI:1", "symbol": "Example", "data_provider": claimed}
    payload = _validator_result_payload(status="unresolved", missing_expected_fields=["results"],
        lookup_attempts=[{"provider": "agr_curation_query", "method": "search_alleles",
                          "query": {"symbol": "Example"}, "outcome": "success", "result_count": 2}])
    payload[path] = record if path == "resolved_values" else [record]
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(
        payload, output_type_name="AlleleResultEnvelope", finalization_config=config, tool_calls=[call])
    assert (not errors) == accepted, errors


def test_lookup_attempts_cannot_reuse_a_call(_repo_package_curation_registry):
    config = _finalization_config("ask_gene_ontology_specialist")
    first = _lookup_tool_call()
    second = _lookup_tool_call(url="https://example.org/different")
    payload = _validator_result_payload(status="unresolved", missing_expected_fields=["results"],
        lookup_attempts=[_lookup_attempt(), _lookup_attempt()])
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(
        payload, output_type_name="GOTermResultEnvelope", finalization_config=config, tool_calls=[first, second])
    assert any(error["field"] == "lookup_attempts[1].query" for error in errors)


def test_identical_query_retries_retain_individual_counts(_repo_package_curation_registry):
    config = _finalization_config("ask_gene_ontology_specialist")
    payload = _validator_result_payload(status="unresolved", missing_expected_fields=["results"],
        lookup_attempts=[_lookup_attempt(result_count=1), _lookup_attempt(result_count=0, outcome="not_found")])
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(
        payload, output_type_name="GOTermResultEnvelope", finalization_config=config,
        tool_calls=[_lookup_tool_call(data={"results": []}), _lookup_tool_call()])
    assert not errors


@pytest.mark.parametrize("shape", ["direct", "list", "results", "bulk"])
def test_allele_grounding_preserves_record_beyond_preview(shape, _repo_package_curation_registry):
    config = _finalization_config("ask_allele_validation_specialist")
    record = {"curie": "MGI:51", "symbol": "Example", "data_provider": "MGI"}
    records = [{"curie": f"MGI:{i}", "symbol": "Other"} for i in range(51)] + [record]
    data = {"direct": record, "list": records, "results": {"results": records},
            "bulk": {"items": [{"results": records}]}}[shape]
    captured = streaming_tools._tool_output_payload_for_finalization(
        "agr_curation_query", {"status": "ok", "data": data}, finalization_config=config)
    assert captured is not None
    assert {"curie": "MGI:51", "data_provider": "MGI"} in captured["grounding_records"]
    call = streaming_tools.SpecialistToolCall(tool_name="agr_curation_query", output_payload=captured)
    assert not streaming_tools._lookup_record_grounding_errors(
        {"resolved_values": {"primary_external_id": "MGI:51", "data_provider": "MGI"}},
        config=config["lookup"], successful_calls=[call])


def test_discovery_total_without_rows_has_unknown_count():
    assert streaming_tools._lookup_tool_data_result_count({"status": "ok", "data": {"total_count": 500}}) is None


@pytest.mark.parametrize("count", [0, 2])
def test_function_tool_configured_returned_count_is_preserved(count, monkeypatch):
    monkeypatch.setattr(streaming_tools, "_lookup_finalization_config_for_tool", lambda _: {
        "tool_output_paths": ["count", "candidate_references"]})
    captured = streaming_tools._tool_output_payload_for_finalization("reference_lookup", {
        "status": "ok", "count": count, "candidate_references": [{"curie": f"REF:{i}"} for i in range(count)]})
    assert streaming_tools._lookup_tool_data_result_count(captured) == count


def test_active_lookup_config_wins_over_shared_tool_default(monkeypatch, _repo_package_curation_registry):
    monkeypatch.setattr(streaming_tools, "_lookup_finalization_config_for_tool", lambda _: pytest.fail("must use active config"))
    captured = streaming_tools._tool_output_payload_for_finalization(
        "agr_curation_query", {"status": "ok", "data": {"curie": "MGI:1", "data_provider": "MGI"}},
        finalization_config=_finalization_config("ask_allele_validation_specialist"))
    assert captured is not None
    assert captured["grounding_records"] == [{"curie": "MGI:1", "data_provider": "MGI"}]
    assert streaming_tools._tool_output_payload_for_finalization("other_tool", {},
        finalization_config=_finalization_config("ask_allele_validation_specialist")) is None


def test_saved_custom_prompt_receives_lookup_provenance_instruction(_repo_package_curation_registry):
    config = _finalization_config("ask_allele_validation_specialist")
    source = SimpleNamespace(instructions="Curator's custom instructions.", name="Custom allele", tools=[])
    runtime = copy.copy(source)
    state = streaming_tools._StructuredSpecialistFinalizationState(
        required=True, tool_name="finalize_allele_lookup", agent_name="Custom allele",
        output_type_name="AlleleResultEnvelope", config=config, max_attempts=3)
    updated = streaming_tools._append_structured_specialist_finalization_instruction(runtime, source, finalization_state=state)
    assert "Curator's custom instructions." in updated.instructions
    assert "including all bulk groups" in updated.instructions
    assert "data_provider must be null when absent" in updated.instructions
    assert source.instructions == "Curator's custom instructions."


@pytest.mark.parametrize("status", ["resolved", "unresolved"])
@pytest.mark.parametrize("outcome", ["success", "ambiguous", "conflict"])
def test_allele_finalization_accepts_truthful_metadata_without_changing_decision(status, outcome, _repo_package_curation_registry):
    config = _finalization_config("ask_allele_validation_specialist")
    record = {"allele_id": "MGI:1", "symbol": "Example", "data_provider": None}
    payload = _validator_result_payload(
        status=status, agent_id="allele_validation", target_inputs={"allele_symbol": "Example"},
        expected_fields=["allele_id"], missing_expected_fields=["allele_id"] if status == "unresolved" else [],
        resolved_values={"allele_id": "MGI:1", "data_provider": None} if status == "resolved" else {},
        allele_candidates=[record],
        lookup_attempts=[{"provider": "agr_curation_query", "method": "search_alleles",
                          "query": {"allele_symbol": "Example"}, "result_count": 1, "outcome": outcome}])
    captured = streaming_tools._tool_output_payload_for_finalization("agr_curation_query",
        {"status": "ok", "data": [{"curie": "MGI:1", "symbol": "Example"}]}, finalization_config=config)
    feedback = streaming_tools._structured_specialist_finalization_feedback(payload,
        expected_output_type=_package_schema("AlleleResultEnvelope"), finalization_config=config,
        tool_calls=[streaming_tools.SpecialistToolCall(tool_name="agr_curation_query",
            tool_args={"method": "search_alleles", "allele_symbol": "Example"}, output_payload=captured)],
        live_evidence_records=[])
    assert feedback.accepted_payload is not None, feedback.field_errors
    assert feedback.accepted_payload["status"] == status
    assert feedback.accepted_payload["allele_candidates"][0]["allele_id"] == "MGI:1"
    assert feedback.accepted_payload["allele_candidates"][0]["data_provider"] is None
    assert feedback.accepted_payload["lookup_attempts"][0]["result_count"] == 1

    assert feedback.accepted_payload["lookup_attempts"][0]["outcome"] == outcome


def _search_document_stream_events() -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            type="run_item_stream_event",
            item=SimpleNamespace(
                type="tool_call_item",
                name="search_document",
                raw_item=SimpleNamespace(arguments='{"query":"principal finding"}'),
            ),
        ),
        SimpleNamespace(
            type="run_item_stream_event",
            item=SimpleNamespace(
                type="tool_call_output_item",
                output='{"summary":"found relevant Results passage"}',
                raw_item=SimpleNamespace(),
            ),
        ),
    ]


def _structured_tool_stream_events(
    payload: object,
    *,
    serialize: bool = True,
) -> list[SimpleNamespace]:
    return [
        SimpleNamespace(
            type="run_item_stream_event",
            item=SimpleNamespace(
                type="tool_call_item",
                name="go_api_call",
                raw_item=SimpleNamespace(arguments='{"gene_id":"WB:WBGene00000898"}'),
            ),
        ),
        SimpleNamespace(
            type="run_item_stream_event",
            item=SimpleNamespace(
                type="tool_call_output_item",
                output=json.dumps(payload) if serialize else payload,
                raw_item=SimpleNamespace(),
            ),
        ),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_error_type", "notifier_result", "as_model"),
    [
        ({"status": "upstream_error"}, "StructuredToolUpstreamError", True, False),
        ({"status": "upstream_error"}, "StructuredToolUpstreamError", False, False),
        ({"status_code": 503}, "StructuredToolHTTPError", True, False),
        ({"status": "upstream_error"}, "StructuredToolUpstreamError", True, True),
    ],
)
async def test_structured_failure_stream_event_is_failed_and_reported_once(
    monkeypatch,
    payload,
    expected_error_type,
    notifier_result,
    as_model,
):
    notifier_calls = []
    output_payload = {
        **payload,
        "message": "raw provider response must not be reported",
    }
    output = _StructuredToolResult(**output_payload) if as_model else output_payload

    async def _notify_tool_failure(**kwargs):
        notifier_calls.append(kwargs)
        return notifier_result

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(
        streaming_tools.Runner,
        "run_streamed",
        lambda *_args, **_kwargs: _FakeRunResult(
            events=_structured_tool_stream_events(
                output,
                serialize=not as_model,
            ),
            final_output="specialist output",
        ),
    )
    monkeypatch.setattr(streaming_tools, "notify_tool_failure", _notify_tool_failure)
    monkeypatch.setattr(streaming_tools, "get_current_trace_id", lambda: "trace-1")
    monkeypatch.setattr(streaming_tools, "get_current_session_id", lambda: "session-1")

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    result = await streaming_tools.run_specialist_with_events(
        agent=agent,
        input_text="look up annotations",
        specialist_name="Plain Text Specialist",
        max_turns=3,
        tool_name=None,
    )
    await asyncio.sleep(0)

    complete_event = next(
        event
        for event in streaming_tools.get_collected_events()
        if event["type"] == "TOOL_COMPLETE"
    )
    assert result == "specialist output"
    assert complete_event["details"]["success"] is False
    if as_model:
        assert complete_event["internal"]["tool_output"] is output
    else:
        assert json.loads(complete_event["internal"]["tool_output"]) == output_payload
    assert notifier_calls == [
        {
            "error_type": expected_error_type,
            "error_message": "Structured tool returned an unexpected failure result",
            "source": "infrastructure",
            "specialist_name": "go_api_call",
            "trace_id": "trace-1",
            "session_id": "session-1",
            "curator_id": None,
        }
    ]
    assert "raw provider response" not in repr(notifier_calls)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("payload", "expected_success"),
    [
        ({"status": "invalid_input"}, True),
        ({"status": "not_found"}, True),
        ({"status": "ambiguous"}, True),
        ({"status": "error", "message": "get_allele_by_id requires allele_id"}, False),
        ({"status": "error", "status_code": 404}, False),
    ],
)
async def test_routine_structured_tool_outcomes_stream_without_reporting(
    monkeypatch,
    payload,
    expected_success,
):
    notifier_calls = []

    async def _notify_tool_failure(**kwargs):
        notifier_calls.append(kwargs)
        return True

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(
        streaming_tools.Runner,
        "run_streamed",
        lambda *_args, **_kwargs: _FakeRunResult(
            events=_structured_tool_stream_events(payload),
            final_output="specialist output",
        ),
    )
    monkeypatch.setattr(streaming_tools, "notify_tool_failure", _notify_tool_failure)

    agent = SimpleNamespace(
        name="Plain Text Specialist",
        tools=[],
        output_type=None,
        instructions="",
        model="gpt-4o",
    )

    await streaming_tools.run_specialist_with_events(
        agent=agent,
        input_text="look up annotations",
        specialist_name="Plain Text Specialist",
        max_turns=3,
        tool_name=None,
    )

    complete_event = next(
        event
        for event in streaming_tools.get_collected_events()
        if event["type"] == "TOOL_COMPLETE"
    )
    assert complete_event["details"]["success"] is expected_success
    assert notifier_calls == []


def test_pdf_extraction_no_longer_uses_structured_finalization_config():
    assert _finalization_config("ask_pdf_extraction_specialist") == {}


def test_pdf_prompt_uses_generic_builder_contract():
    prompt_text = (
        REPO_PACKAGES_DIR / "alliance" / "agents" / "pdf" / "prompt.yaml"
    ).read_text(encoding="utf-8")

    assert "list_generic_object_classes" in prompt_text
    assert "stage_generic_object" in prompt_text
    assert "finalize_generic_extraction" in prompt_text
    assert "generic:generic_object" in prompt_text
    assert "PdfExtractionFinalizationEnvelope" not in prompt_text
    assert "all verified quotes in `evidence_records[]`" not in prompt_text
    assert "evidence_records[]` must not be empty" not in prompt_text
    assert "legacy PDF extraction fields" in prompt_text


def test_builder_extractor_prompts_do_not_expose_quote_fields_in_examples():
    prompt_paths = [
        REPO_PACKAGES_DIR / "alliance" / "agents" / agent / "prompt.yaml"
        for agent in (
            "allele_extractor",
            "disease_extractor",
            "gene_expression",
            "gene_extractor",
            "phenotype_extractor",
        )
    ]

    for prompt_path in prompt_paths:
        prompt_text = prompt_path.read_text(encoding="utf-8")
        assert "verified_quote" not in prompt_text, prompt_path
        assert "source_fragments" not in prompt_text, prompt_path
        assert "source_span_ids" not in prompt_text, prompt_path


def test_structured_finalization_caps_rejected_attempts():
    def passthrough_tool_factory(**_kwargs):
        def decorate(func):
            return func

        return decorate

    state = streaming_tools._StructuredSpecialistFinalizationState(
        required=True,
        tool_name="finalize_test_output",
        agent_name="Structured Output Agent",
        output_type_name="_Envelope",
        config={},
        max_attempts=2,
    )
    finalizer = streaming_tools._build_structured_specialist_finalization_tool(
        expected_output_type=_Envelope,
        finalization_state=state,
        tool_calls=[],
        live_evidence_records=[],
        function_tool_factory=passthrough_tool_factory,
    )

    first = finalizer({})
    assert first["status"] == "rejected"
    assert state.attempt_limit_exceeded is False

    second = finalizer({})
    assert second["status"] == "rejected"
    assert state.attempt_limit_exceeded is True
    assert "structured_finalization_attempt_limit_exceeded" in second["warnings"]

    third = finalizer({})
    assert third["status"] == "rejected"
    assert "structured_finalization_attempt_limit_exceeded" in third["warnings"]
    assert third["field_errors"][0]["field"] == "finalization_attempts"


def test_structured_finalization_attempt_config_defaults_to_six_and_hard_caps():
    assert streaming_tools._structured_specialist_finalization_max_attempts({}) == 6
    assert (
        streaming_tools._structured_specialist_finalization_max_attempts(
            {"max_attempts": "bad"}
        )
        == 6
    )
    assert (
        streaming_tools._structured_specialist_finalization_max_attempts(
            {"max_attempts": 0}
        )
        == 6
    )
    assert (
        streaming_tools._structured_specialist_finalization_max_attempts(
            {"max_attempts": 999}
        )
        == 20
    )


def test_lookup_structured_finalization_tool_names_are_enabled():
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_gene_validation_specialist")
        )
        == "finalize_gene_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_allele_validation_specialist")
        )
        == "finalize_allele_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_gene_ontology_specialist")
        )
        == "finalize_go_term_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_go_annotations_specialist")
        )
        == "finalize_go_annotations_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_orthologs_specialist")
        )
        == "finalize_orthologs_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_chemical_validation_specialist")
        )
        == "finalize_chemical_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_reference_specialist")
        )
        == "finalize_reference_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_ontology_term_validation_specialist")
        )
        == "finalize_ontology_term_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_controlled_vocabulary_specialist")
        )
        == "finalize_controlled_vocabulary_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_data_provider_specialist")
        )
        == "finalize_data_provider_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_agm_specialist")
        )
        == "finalize_agm_lookup"
    )
    assert (
        streaming_tools._structured_specialist_finalization_tool_name(
            _finalization_config("ask_experimental_condition_specialist")
        )
        == "finalize_experimental_condition_lookup"
    )


def test_go_term_finalization_rejects_resolved_result_without_lookup_call(
    _repo_package_curation_registry,
):
    payload = _validator_result_payload(
        lookup_attempts=[_lookup_attempt()],
        resolved_values={"go_id": "GO:0003677"},
        results=[
            {
                "go_id": "GO:0003677",
                "name": "DNA binding",
                "aspect": "molecular_function",
            }
        ],
        query_summary="Resolved one GO term.",
        not_found=[],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOTermResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_ontology_specialist"),
        tool_calls=[],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(error.get("field") == "tool_calls" for error in feedback.field_errors)


def test_gene_finalization_rejects_invented_resolved_gene(
    _repo_package_curation_registry,
):
    payload = _validator_result_payload(
        agent_id="gene_validation",
        target_inputs={"gene_symbol": "daf-16"},
        expected_fields=["primary_external_id", "gene_symbol"],
        lookup_attempts=[
            {
                "provider": "agr_curation_query",
                "method": "search_genes",
                "query": {"gene_symbol": "daf-16", "data_provider": "WB"},
                "outcome": "success",
                "result_count": 1,
            }
        ],
        resolved_values={
            "primary_external_id": "WB:FAKE00000001",
            "gene_symbol": "daf-16",
        },
        gene_candidates=[
            {
                "gene_id": "WB:FAKE00000001",
                "symbol": "daf-16",
                "species": "Caenorhabditis elegans",
                "taxon": "NCBITaxon:6239",
                "data_provider": "WB",
            }
        ],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GeneResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_validation_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="agr_curation_query",
                tool_args={
                    "method": "search_genes",
                    "gene_symbol": "daf-16",
                    "data_provider": "WB",
                },
                output_payload={
                    "status": "ok",
                    "status_code": 200,
                    "data": {
                        "results": [
                            {
                                "primary_external_id": "WB:WBGene00000912",
                                "gene_id": "WB:WBGene00000912",
                                "symbol": "daf-16",
                                "taxon": "NCBITaxon:6239",
                                "data_provider": "WB",
                            }
                        ]
                    },
                },
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") in {"resolved_values.primary_external_id", "gene_candidates[].gene_id"}
        for error in feedback.field_errors
    )


def test_gene_finalization_accepts_api_grounded_gene(
    _repo_package_curation_registry,
):
    tool_gene_record = {
        "primary_external_id": "WB:WBGene00000912",
        "gene_id": "WB:WBGene00000912",
        "symbol": "daf-16",
        "species": "Caenorhabditis elegans",
        "taxon": "NCBITaxon:6239",
        "data_provider": "WB",
    }
    gene_candidate = {
        key: value
        for key, value in tool_gene_record.items()
        if key != "primary_external_id"
    }
    payload = _validator_result_payload(
        agent_id="gene_validation",
        target_inputs={"gene_symbol": "daf-16"},
        expected_fields=["primary_external_id", "gene_symbol"],
        lookup_attempts=[
            {
                "provider": "agr_curation_query",
                "method": "search_genes",
                "query": {"gene_symbol": "daf-16", "data_provider": "WB"},
                "outcome": "success",
                "result_count": 1,
            }
        ],
        resolved_values={
            "primary_external_id": "WB:WBGene00000912",
            "gene_symbol": "daf-16",
        },
        gene_candidates=[gene_candidate],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GeneResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_validation_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="agr_curation_query",
                tool_args={
                    "method": "search_genes",
                    "gene_symbol": "daf-16",
                    "data_provider": "WB",
                },
                output_payload={
                    "status": "ok",
                    "status_code": 200,
                    "data": {
                        "results": [tool_gene_record]
                    },
                },
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None


def test_go_annotations_finalization_accepts_unresolved_tool_error(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/WB:WBGene00000898/function"
    payload = _validator_result_payload(
        status="unresolved",
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": "WB:WBGene00000898"},
        expected_fields=["annotations"],
        missing_expected_fields=["annotations"],
        lookup_attempts=[
            {
                "provider": "go_api_call",
                "method": "typed_gene_lookup",
                "query": {"gene_id": "WB:WBGene00000898"},
                "result_count": 0,
                "outcome": "error",
            }
        ],
        gene_id="WB:WBGene00000898",
        gene_symbol=None,
        annotations=[],
        source="Gene Ontology Consortium API",
        source_url=url,
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="go_api_call",
                tool_args={"gene_id": "WB:WBGene00000898"},
                output_payload={
                    "status": "upstream_error",
                    "gene_id": "WB:WBGene00000898",
                    "source_url": url,
                    "message": "GO Consortium API returned HTTP 503",
                },
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None
    assert feedback.summary["failed_lookup_tool_call_count"] == 1


@pytest.mark.parametrize(
    ("tool_status", "succeeded", "failed"),
    [
        ("ok", True, False),
        ("not_found", True, False),
        ("invalid_input", False, False),
        ("unsupported_identifier", False, False),
        ("upstream_error", False, True),
    ],
)
def test_typed_go_annotation_tool_status_classification(
    tool_status: str,
    succeeded: bool,
    failed: bool,
):
    call = streaming_tools.SpecialistToolCall(
        tool_name="go_api_call",
        output_payload={"status": tool_status},
    )

    assert streaming_tools._lookup_tool_call_succeeded(call) is succeeded
    assert streaming_tools._lookup_tool_call_failed(call) is failed


def test_go_annotations_finalization_accepts_blocked_invalid_input(
    _repo_package_curation_registry,
):
    gene_id = "RGD:not-a-number"
    payload = _validator_result_payload(
        status="unresolved",
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": gene_id},
        expected_fields=["annotations"],
        missing_expected_fields=["annotations"],
        lookup_attempts=[
            {
                "provider": "go_api_call",
                "method": "typed_gene_lookup",
                "query": {"gene_id": gene_id},
                "result_count": 0,
                "outcome": "blocked",
            }
        ],
        gene_id=gene_id,
        gene_symbol=None,
        annotations=[],
        source="Gene Ontology Consortium API",
        source_url=None,
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="go_api_call",
                tool_args={"gene_id": gene_id},
                output_payload={
                    "status": "invalid_input",
                    "gene_id": gene_id,
                    "annotations": [],
                    "message": "gene_id is not a valid RGD gene CURIE",
                },
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None, feedback.field_errors


def test_go_term_finalization_does_not_count_finalizer_as_lookup_provenance(
    _repo_package_curation_registry,
):
    payload = _validator_result_payload(
        lookup_attempts=[_lookup_attempt()],
        resolved_values={"go_id": "GO:0003677"},
        results=[
            {
                "go_id": "GO:0003677",
                "name": "DNA binding",
                "aspect": "molecular_function",
            }
        ],
        query_summary="Resolved one GO term.",
        not_found=[],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOTermResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_ontology_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(tool_name="finalize_go_term_lookup")
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(error.get("field") == "tool_calls" for error in feedback.field_errors)


def test_go_term_finalization_rejects_invented_resolved_fact(
    _repo_package_curation_registry,
):
    url = "https://www.ebi.ac.uk/QuickGO/services/ontology/go/terms/GO:FAKE0000"
    payload = _validator_result_payload(
        lookup_attempts=[_lookup_attempt(url=url)],
        resolved_values={"go_id": "GO:FAKE0000"},
        results=[
            {
                "go_id": "GO:FAKE0000",
                "name": "Invented term",
                "aspect": "molecular_function",
            }
        ],
        query_summary="Resolved an invented GO term.",
        not_found=[],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOTermResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_ontology_specialist"),
        tool_calls=[
            _lookup_tool_call(
                url=url,
                data={"results": [{"id": "GO:0003677", "name": "DNA binding"}]},
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "results[].go_id"
        for error in feedback.field_errors
    )


def test_go_annotations_finalization_rejects_invented_annotation(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/WB:WBGene00000898/function"
    payload = _validator_result_payload(
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": "WB:WBGene00000898"},
        expected_fields=["annotations"],
        lookup_attempts=[
            {
                "provider": "go_api_call",
                "method": "typed_gene_lookup",
                "query": {"gene_id": "WB:WBGene00000898"},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        gene_id="WB:WBGene00000898",
        source="Gene Ontology Consortium API",
        source_url=url,
        annotations=[
            {
                "gene_product_id": "WB:WBGene00000898",
                "go_id": "GO:FAKE0000",
                "go_name": "Invented annotation",
                "aspect": "MF",
                "evidence_code": "IDA",
                "eco_id": None,
                "evidence_label": None,
                "references": [],
                "relation": None,
                "with_from": [],
                "qualifiers": [],
                "negated": False,
                "providers": [],
                "product_type": None,
                "provenance": {
                    "source": "Gene Ontology Consortium API",
                    "source_url": url,
                    "source_record_id": "invented-record",
                },
            }
        ],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="go_api_call",
                tool_args={"gene_id": "WB:WBGene00000898"},
                output_payload=streaming_tools._tool_output_payload_for_finalization(
                    "go_api_call",
                    {
                        "status": "ok",
                        "gene_id": "WB:WBGene00000898",
                        "annotations": [
                            {
                                "gene_product_id": "WB:WBGene00000898",
                                "go_id": "GO:0003677",
                            }
                        ],
                    },
                ),
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "annotations[].go_id"
        for error in feedback.field_errors
    ), (feedback.field_errors, feedback.message, feedback.warnings)


def _complete_go_annotation(url: str) -> dict:
    return {
        "gene_product_id": "RGD:620474",
        "go_id": "GO:0000122",
        "go_name": "negative regulation of transcription by RNA polymerase II",
        "aspect": "BP",
        "evidence_code": "ISO",
        "eco_id": "ECO:0000266",
        "evidence_label": "sequence orthology evidence",
        "references": ["GO_REF:0000121"],
        "relation": {"id": "RO:0002331", "label": "involved_in"},
        "with_from": ["UniProtKB:P48436"],
        "qualifiers": ["contributes_to"],
        "negated": False,
        "providers": ["RGD"],
        "product_type": "protein",
        "provenance": {
            "source": "Gene Ontology Consortium API",
            "source_url": url,
            "source_record_id": "RGD:620474|GO:0000122|ISO",
        },
    }


@pytest.mark.parametrize("status", ["resolved", "unresolved"])
def test_go_annotations_finalization_rejects_facts_without_source_data(
    status, _repo_package_curation_registry,
):
    gene_id = "RGD:620474"
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    payload = _validator_result_payload(
        status=status,
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": gene_id},
        expected_fields=["annotations"],
        lookup_attempts=[{
            "provider": "go_api_call", "method": "typed_gene_lookup",
            "query": {"gene_id": gene_id}, "result_count": 0, "outcome": "error",
        }],
        gene_id=gene_id,
        source="Gene Ontology Consortium API",
        source_url=url,
        annotations=[_complete_go_annotation(url)],
    )
    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[streaming_tools.SpecialistToolCall(
            tool_name="go_api_call",
            tool_args={"gene_id": gene_id},
            output_payload={"status": "error", "data": None},
        )],
        live_evidence_records=[],
    )
    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "tool_calls" and "lookup facts require" in error["message"]
        for error in feedback.field_errors
    ), feedback.field_errors


def _go_annotations_fidelity_feedback(
    *,
    final_annotation: dict,
    tool_annotation: dict,
    tool_call_count: int = 1,
):
    gene_id = "RGD:620474"
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    payload = _validator_result_payload(
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": gene_id},
        expected_fields=["annotations"],
        lookup_attempts=[
            {
                "provider": "go_api_call",
                "method": "typed_gene_lookup",
                "query": {"gene_id": gene_id},
                "result_count": 1,
                "outcome": "success",
            }
            for _ in range(tool_call_count)
        ],
        gene_id=gene_id,
        source="Gene Ontology Consortium API",
        source_url=url,
        annotations=[final_annotation],
    )
    tool_output_payload = streaming_tools._tool_output_payload_for_finalization(
        "go_api_call",
        {
            "status": "ok",
            "gene_id": gene_id,
            "annotations": [tool_annotation],
            "source": "Gene Ontology Consortium API",
            "source_url": url,
        },
    )
    assert tool_output_payload is not None
    assert tool_output_payload.get("fact_fidelity", {}).get("annotations[]")
    return streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="go_api_call",
                tool_args={"gene_id": gene_id},
                output_payload=tool_output_payload,
            )
            for _ in range(tool_call_count)
        ],
        live_evidence_records=[],
    )


def test_go_annotations_finalization_accepts_complete_exact_annotation(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    annotation = _complete_go_annotation(url)

    feedback = _go_annotations_fidelity_feedback(
        final_annotation=annotation,
        tool_annotation=annotation,
    )

    assert feedback.accepted_payload is not None, feedback.field_errors


def test_go_annotations_finalization_accepts_repeated_identical_lookup(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    annotation = _complete_go_annotation(url)

    feedback = _go_annotations_fidelity_feedback(
        final_annotation=annotation,
        tool_annotation=annotation,
        tool_call_count=2,
    )

    assert feedback.accepted_payload is not None, feedback.field_errors


def test_go_annotations_finalization_rejects_substituted_provenance(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    tool_annotation = _complete_go_annotation(url)
    final_annotation = json.loads(json.dumps(tool_annotation))
    final_annotation["references"] = ["PMID:INVENTED"]
    final_annotation["with_from"] = ["RGD:INVENTED"]
    final_annotation["providers"] = ["INVENTED"]
    final_annotation["product_type"] = "invented type"
    final_annotation["provenance"]["source_record_id"] = "invented-record"

    feedback = _go_annotations_fidelity_feedback(
        final_annotation=final_annotation,
        tool_annotation=tool_annotation,
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "annotations[]"
        for error in feedback.field_errors
    ), feedback.field_errors


def test_go_annotations_finalization_rejects_omitted_comparison_fields(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/RGD:620474/function"
    tool_annotation = _complete_go_annotation(url)
    final_annotation = json.loads(json.dumps(tool_annotation))
    for field in (
        "references",
        "relation",
        "with_from",
        "qualifiers",
        "providers",
        "product_type",
    ):
        final_annotation.pop(field)

    feedback = _go_annotations_fidelity_feedback(
        final_annotation=final_annotation,
        tool_annotation=tool_annotation,
    )

    assert feedback.accepted_payload is None
    assert "incompatible schema" in feedback.message


def test_ortholog_finalization_rejects_invented_ortholog(
    _repo_package_curation_registry,
):
    url = "https://www.alliancegenome.org/api/gene/WB:WBGene00000898/orthologs"
    payload = _validator_result_payload(
        agent_id="orthologs_lookup",
        target_inputs={"gene_id": "WB:WBGene00000898"},
        expected_fields=["orthologs"],
        lookup_attempts=[
            _lookup_attempt(
                provider="alliance_api_call",
                url=url,
                outcome="success",
                result_count=1,
            )
        ],
        query_gene={"gene_id": "WB:WBGene00000898", "symbol": "lin-12"},
        orthologs=[
            {
                "ortholog": {
                    "gene_id": "HGNC:FAKE",
                    "symbol": "FAKE1",
                    "species": "Homo sapiens",
                },
                "confidence": "high",
            }
        ],
        high_confidence_count=1,
        species_represented=["Homo sapiens"],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("OrthologsResult"),
        finalization_config=_finalization_config("ask_orthologs_specialist"),
        tool_calls=[
            _lookup_tool_call(
                tool_name="alliance_api_call",
                url=url,
                data={
                    "results": [
                        {
                            "geneToGeneOrthologyGenerated": {
                                "objectGene": {"primaryExternalId": "HGNC:11998"}
                            }
                        }
                    ]
                },
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "orthologs[].ortholog.gene_id"
        for error in feedback.field_errors
    )


def test_go_term_finalization_rejects_missing_multi_query_coverage(
    _repo_package_curation_registry,
):
    url = (
        "https://www.ebi.ac.uk/QuickGO/services/ontology/go/terms/"
        "GO:0003677,GO:9999999"
    )
    payload = _validator_result_payload(
        target_inputs={"go_ids": ["GO:0003677", "GO:9999999"]},
        lookup_attempts=[_lookup_attempt(url=url)],
        resolved_values={"go_id": "GO:0003677"},
        results=[
            {
                "go_id": "GO:0003677",
                "name": "DNA binding",
                "aspect": "molecular_function",
            }
        ],
        query_summary="Resolved one GO term.",
        not_found=[],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOTermResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_ontology_specialist"),
        tool_calls=[
            _lookup_tool_call(
                url=url,
                data={"results": [{"id": "GO:0003677"}]},
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "result_coverage"
        and error.get("missing_inputs") == ["GO:9999999"]
        for error in feedback.field_errors
    )


def test_go_term_finalization_accepts_repaired_multi_query_coverage(
    _repo_package_curation_registry,
):
    url = (
        "https://www.ebi.ac.uk/QuickGO/services/ontology/go/terms/"
        "GO:0003677,GO:9999999"
    )
    payload = _validator_result_payload(
        status="unresolved",
        target_inputs={"go_ids": ["GO:0003677", "GO:9999999"]},
        expected_fields=["results"],
        missing_expected_fields=["results"],
        lookup_attempts=[_lookup_attempt(url=url)],
        resolved_values={"go_id": "GO:0003677"},
        results=[
            {
                "go_id": "GO:0003677",
                "name": "DNA binding",
                "aspect": "molecular_function",
            }
        ],
        query_summary="Resolved GO:0003677; GO:9999999 was not found.",
        not_found=["GO:9999999"],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOTermResultEnvelope"),
        finalization_config=_finalization_config("ask_gene_ontology_specialist"),
        tool_calls=[
            _lookup_tool_call(
                url=url,
                data={"results": [{"id": "GO:0003677"}]},
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None
    assert feedback.summary["requested_input_count"] == 2


def test_lookup_finalization_preserves_true_result_count_above_compact_limit(
    _repo_package_curation_registry,
):
    url = "https://api.geneontology.org/api/bioentity/gene/WB:WBGene00000898/function"
    annotations = []
    for index in range(60):
        annotation = _complete_go_annotation(url)
        annotation["gene_product_id"] = "WB:WBGene00000898"
        annotation["go_id"] = f"GO:{index:07d}"
        annotation["providers"] = ["WB"]
        annotation["provenance"]["source_record_id"] = f"record-{index}"
        annotations.append(annotation)
    output_payload = streaming_tools._tool_output_payload_for_finalization(
        "go_api_call",
        {
            "status": "ok",
            "gene_id": "WB:WBGene00000898",
            "annotations": annotations,
        },
    )
    assert output_payload is not None
    payload = _validator_result_payload(
        agent_id="go_annotations_lookup",
        target_inputs={"gene_id": "WB:WBGene00000898"},
        expected_fields=["annotations"],
        lookup_attempts=[
            {
                "provider": "go_api_call",
                "method": "typed_gene_lookup",
                "query": {"gene_id": "WB:WBGene00000898"},
                "result_count": 60,
                "outcome": "success",
            }
        ],
        gene_id="WB:WBGene00000898",
        source="Gene Ontology Consortium API",
        source_url=url,
        annotations=annotations,
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("GOAnnotationsResult"),
        finalization_config=_finalization_config("ask_go_annotations_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="go_api_call",
                tool_args={"gene_id": "WB:WBGene00000898"},
                output_payload=output_payload,
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None
    assert output_payload["data"]["annotations"]["__full_count"] == 60


@pytest.mark.parametrize("group_sizes", [(1, 2), (1, 20, 5), (0, 0), (51, 2), (1,) * 51])
def test_lookup_finalization_preserves_returned_bulk_count_after_compaction(
    monkeypatch, group_sizes,
):
    monkeypatch.setattr(
        streaming_tools, "_lookup_finalization_config_for_tool", lambda _: {},
    )
    groups = [
        {
            "results": [{"curie": f"TEST:{group}-{index}"} for index in range(size)],
            "count": size,
            "coverage": {"discovered_count": size + 10, "display_capped": True},
        }
        for group, size in enumerate(group_sizes)
    ]
    output = {
        "status": "ok",
        "count": sum(group_sizes),
        "data": {
            "items": groups,
            "total_matches": sum(group_sizes),
            "bulk_match_totals": {
                "returned_count": sum(group_sizes),
                "total_count": sum(group_sizes),
                "truncated": False,
            },
        },
    }
    captured = streaming_tools._tool_output_payload_for_finalization("lookup", output)

    assert streaming_tools._lookup_tool_data_result_count(captured) == sum(group_sizes)


def test_lookup_count_uses_returned_records_not_discovered_total():
    output = {
        "status": "ok",
        "data": {"results": [{"curie": "TEST:1"}], "total_count": 50},
    }
    assert streaming_tools._lookup_tool_data_result_count(output) == 1


def test_unknown_bulk_returned_count_remains_unknown_after_compaction(monkeypatch):
    monkeypatch.setattr(
        streaming_tools, "_lookup_finalization_config_for_tool", lambda _: {},
    )
    captured = streaming_tools._tool_output_payload_for_finalization(
        "lookup", {"status": "ok", "data": {"items": [{"total_count": 50}]}},
    )
    assert streaming_tools._lookup_tool_data_result_count(captured) is None


def test_chemical_finalization_rejects_invented_resolved_identity(
    _repo_package_curation_registry,
):
    url = "https://www.ebi.ac.uk/chebi/backend/api/public/compound/CHEBI:FAKE/"
    payload = _validator_result_payload(
        agent_id="chemical_validation",
        target_inputs={"chemical_name": "glucose"},
        expected_fields=["chebi_id"],
        lookup_attempts=[
            _lookup_attempt(
                provider="chebi_api_call",
                url=url,
                outcome="success",
                result_count=1,
            )
        ],
        resolved_values={"chebi_id": "CHEBI:FAKE", "name": "Invented chemical"},
        resolved_objects=[{"chebi_id": "CHEBI:FAKE", "name": "Invented chemical"}],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("ChemicalValidationResult"),
        finalization_config=_finalization_config("ask_chemical_validation_specialist"),
        tool_calls=[
            _lookup_tool_call(
                tool_name="chebi_api_call",
                url=url,
                data={"id": "CHEBI:17234", "name": "D-glucose"},
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "resolved_values.chebi_id"
        for error in feedback.field_errors
    )


def test_lookup_finalization_rejects_partial_scalar_identity_match(
    _repo_package_curation_registry,
):
    url = "https://www.ebi.ac.uk/chebi/backend/api/public/compound/CHEBI:17/"
    payload = _validator_result_payload(
        agent_id="chemical_validation",
        target_inputs={"chemical_name": "glucose"},
        expected_fields=["chebi_id"],
        lookup_attempts=[
            _lookup_attempt(
                provider="chebi_api_call",
                url=url,
                outcome="success",
                result_count=1,
            )
        ],
        resolved_values={"chebi_id": "CHEBI:17", "name": "Partial chemical"},
        resolved_objects=[{"chebi_id": "CHEBI:17", "name": "Partial chemical"}],
    )

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("ChemicalValidationResult"),
        finalization_config=_finalization_config("ask_chemical_validation_specialist"),
        tool_calls=[
            _lookup_tool_call(
                tool_name="chebi_api_call",
                url=url,
                data={"id": "CHEBI:17234", "name": "D-glucose"},
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(
        error.get("field") == "resolved_values.chebi_id"
        for error in feedback.field_errors
    )


def test_lookup_tool_output_capture_uses_package_declared_paths(monkeypatch):
    monkeypatch.setattr(
        streaming_tools,
        "_lookup_finalization_config_for_tool",
        lambda tool_name: {
            "tool_name": tool_name,
            "tool_output_paths": ["resolved_widget", "result.items[]"],
        },
    )

    output_payload = streaming_tools._tool_output_payload_for_finalization(
        "org_widget_lookup",
        {
            "status": "ok",
            "resolved_widget": {"widget_id": "WIDGET:1"},
            "result": {"items": [{"widget_id": "WIDGET:2"}]},
            "ignored": {"widget_id": "WIDGET:IGNORED"},
        },
    )

    assert output_payload is not None
    assert "WIDGET:1".lower() in output_payload["scalar_tokens"]
    assert "WIDGET:2".lower() in output_payload["scalar_tokens"]
    assert "WIDGET:IGNORED".lower() not in output_payload["scalar_tokens"]


def test_reference_finalization_accepts_api_grounded_reference(
    _repo_package_curation_registry,
):
    reference = {
        "reference_id": 101000000924191,
        "curie": "AGRKB:101000000924191",
        "title": "A curated source paper",
        "short_citation": "Curator et al., 2026",
        "cross_references": ["PMID:123456"],
        "source": "literature_es",
    }
    payload = _validator_result_payload(
        agent_id="reference_validation",
        target_inputs={"pmid": "PMID:123456"},
        expected_fields=["curie"],
        lookup_attempts=[
            {
                "provider": "agr_literature_reference_lookup",
                "method": "get_literature_reference",
                "query": {"identifier": "PMID:123456"},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        resolved_values={"curie": "AGRKB:101000000924191"},
        resolved_objects=[reference],
        reference_id=101000000924191,
        curie="AGRKB:101000000924191",
        title="A curated source paper",
        short_citation="Curator et al., 2026",
        cross_references=["PMID:123456"],
        source="literature_es",
        match_type="exact_identifier",
        confidence=1.0,
        candidate_references=[reference],
    )
    output_payload = streaming_tools._tool_output_payload_for_finalization(
        "agr_literature_reference_lookup",
        {
            "status": "ok",
            "source": "literature_es",
            "method": "get_literature_reference",
            "query": "PMID:123456",
            "count": 1,
            "lookup_status": "success",
            "resolved_reference": reference,
            "candidate_references": [reference],
        },
    )
    assert output_payload is not None

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("ReferenceValidationResult"),
        finalization_config=_finalization_config("ask_reference_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="agr_literature_reference_lookup",
                tool_args={
                    "method": "get_literature_reference",
                    "identifier": "PMID:123456",
                },
                output_payload=output_payload,
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is not None


def test_reference_finalization_rejects_invented_curie(
    _repo_package_curation_registry,
):
    reference = {
        "reference_id": 101000000924191,
        "curie": "AGRKB:101000000924191",
        "title": "A curated source paper",
        "cross_references": ["PMID:123456"],
        "source": "literature_es",
    }
    payload = _validator_result_payload(
        agent_id="reference_validation",
        target_inputs={"pmid": "PMID:123456"},
        expected_fields=["curie"],
        lookup_attempts=[
            {
                "provider": "agr_literature_reference_lookup",
                "method": "get_literature_reference",
                "query": {"value": "PMID:123456"},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        resolved_values={"curie": "AGRKB:INVENTED"},
        resolved_objects=[{**reference, "curie": "AGRKB:INVENTED"}],
        reference_id=101000000924191,
        curie="AGRKB:INVENTED",
        title="A curated source paper",
        cross_references=["PMID:123456"],
        source="literature_es",
        match_type="exact_identifier",
        confidence=1.0,
        candidate_references=[reference],
    )
    output_payload = streaming_tools._tool_output_payload_for_finalization(
        "agr_literature_reference_lookup",
        {
            "status": "ok",
            "source": "literature_es",
            "method": "get_literature_reference",
            "query": "PMID:123456",
            "count": 1,
            "lookup_status": "success",
            "resolved_reference": reference,
            "candidate_references": [reference],
        },
    )
    assert output_payload is not None

    feedback = streaming_tools._structured_specialist_finalization_feedback(
        payload,
        expected_output_type=_package_schema("ReferenceValidationResult"),
        finalization_config=_finalization_config("ask_reference_specialist"),
        tool_calls=[
            streaming_tools.SpecialistToolCall(
                tool_name="agr_literature_reference_lookup",
                tool_args={
                    "method": "get_literature_reference",
                    "identifier": "PMID:123456",
                },
                output_payload=output_payload,
            )
        ],
        live_evidence_records=[],
    )

    assert feedback.accepted_payload is None
    assert any(error.get("field") == "curie" for error in feedback.field_errors)


@pytest.mark.asyncio
async def test_builder_materializer_agent_rejects_structured_output_schema():
    agent = SimpleNamespace(
        name="Gene Expression",
        output_type=_Envelope,
        tools=[SimpleNamespace(name="finalize_gene_expression_extraction")],
    )

    with pytest.raises(
        streaming_tools.SpecialistOutputError,
        match="builder/materializer specialist",
    ) as exc_info:
        await streaming_tools.run_specialist_with_events(
            agent,
            "extract gene expression",
            "Gene Expression",
            tool_name="ask_gene_expression_specialist",
        )

    assert exc_info.value.details == [
        {
            "reason": "builder_materializer_output_schema_forbidden",
            "output_type": "_Envelope",
        }
    ]


def test_domain_envelope_reduction_prioritizes_materialized_fields_for_supervisor():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-gene",
            "domain_pack_id": "gene",
            "domain_pack_version": "0.1.0",
            "extracted_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "pending_ref_id": "gene-mention-evidence-1",
                    "status": "validated",
                    "payload": {
                        "mention": "Crumbs",
                        "proposed_primary_external_id": "FB:stale",
                        "primary_external_id": "FB:FBgn0259685",
                        "gene_symbol": "crb",
                        "taxon": "NCBITaxon:7227",
                        "verified_quote": "Crumbs regulates R8 cell fate.",
                        "resolution_state": "resolved",
                        "lookup_outcome": "matched",
                    },
                }
            ],
            "validation_findings": [
                {
                    "code": "domain_pack.validator_resolved",
                    "severity": "info",
                    "status": "resolved",
                    "message": "Resolved Crumbs to crb.",
                }
            ],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=GeneExtractionResultEnvelope,
    )

    assert "Extraction result ready: gene" in result
    assert "Objects found: 1" in result
    assert "Recommended supervisor action: answer_from_manifest" in result
    # The manifest labels a resolved gene by its validated symbol, not the paper wording.
    assert "gene_mention_evidence gene-mention-evidence-1: crb" in result
    assert "FB:FBgn0259685" in result
    assert "NCBITaxon:7227" in result
    assert "proposed_primary_external_id" not in result
    assert "verified_quote" not in result
    assert "Validation findings: total=1" in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_domain_envelope_reduction_includes_materialized_validator_values_from_yaml_fields():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-allele",
            "domain_pack_id": "agr.alliance.allele",
            "domain_pack_version": "0.1.0",
            "extracted_objects": [
                {
                    "object_type": "AllelePaperEvidenceAssociation",
                    "object_role": "curatable_unit",
                    "pending_ref_id": "allele-assoc-crb-11A22",
                    "status": "pending",
                    "payload": {
                        "allele_label": "crb 11A22",
                        "allele_identifier": "FB:FBal0001817",
                        "verified_quote": "crb 11A22 was recovered.",
                    },
                }
            ],
            "validation_findings": [
                {
                    "code": "domain_pack.validator_resolved",
                    "severity": "info",
                    "status": "resolved",
                    "message": "Resolved crb 11A22.",
                    "details": {
                        "validation_request": {
                            "selected_inputs": {"mention": "crb 11A22"}
                        },
                        "validation_result": {
                            "resolved_values": {
                                "curie": "FB:FBal0001817",
                                "symbol": "crb<sup>11A22</sup>",
                                "taxon": "NCBITaxon:7227",
                            }
                        },
                    },
                }
            ],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=GeneExtractionResultEnvelope,
    )

    assert "Extraction result ready: agr.alliance.allele" in result
    assert "AllelePaperEvidenceAssociation allele-assoc-crb-11A22: crb 11A22" in result
    assert "FB:FBal0001817" in result
    assert "crb<sup>11A22</sup>" not in result
    assert "verified_quote" not in result
    assert "Validation findings: total=1" in result


def test_builder_domain_envelope_reduction_without_output_type_stays_compact():
    huge_note = "x" * 200_000
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-builder",
            "domain_pack_id": "agr.alliance.gene_expression",
            "domain_pack_version": "0.1.0",
            "extracted_objects": [
                {
                    "object_type": "GeneExpressionAnnotation",
                    "object_role": "curatable_unit",
                    "pending_ref_id": "gene-expression-1",
                    "status": "validated",
                    "payload": {
                        "expression_annotation_subject": {"gene_symbol": "rpm-1"},
                        # Filled from the validated stage term's name (ALL-1283).
                        "when_expressed_stage_name": "L4",
                        "expression_pattern": {
                            "when_expressed": {
                                "developmental_stage_start": {
                                    "curie": "WBls:0000038", "name": "L4",
                                    "mention": "L4 larvae",
                                    "resolution_state": "resolved",
                                    "lookup_outcome": "matched",
                                    "validator_explanation": None,
                                },
                            },
                        },
                        "where_expressed_statement": huge_note,
                    },
                }
            ],
            "validation_findings": [],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
        finalized_domain_envelope=True,
    )

    assert len(result) < 2000
    assert "Extraction result ready: agr.alliance.gene_expression" in result
    assert "GeneExpressionAnnotation gene-expression-1: rpm-1" in result
    assert "L4" in result
    assert huge_note not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_builder_domain_envelope_reduction_counts_curatable_objects():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-builder-curatable",
            "domain_pack_id": "agr.alliance.gene_expression",
            "domain_pack_version": "0.1.0",
            "extracted_objects": [
                {
                    "object_type": "GeneExpressionAnnotation",
                    "object_role": "curatable_unit",
                    "pending_ref_id": "gene-expression-1",
                    "status": "validated",
                    "payload": {
                        "expression_annotation_subject": {"gene_symbol": "rpm-1"},
                        "where_expressed_statement": "body wall muscle",
                    },
                }
            ],
            "validation_findings": [],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
        finalized_domain_envelope=True,
    )

    assert "Extraction result ready: agr.alliance.gene_expression" in result
    assert "Objects found: 1" in result
    assert "GeneExpressionAnnotation gene-expression-1: rpm-1" in result
    assert "Object count: 0." not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_domain_envelope_reduction_missing_policy_does_not_guess_payload_scalars():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-unusual",
            "domain_pack_id": "agr.alliance.unusual",
            "extracted_objects": [
                {
                    "object_type": "UnusualObject",
                    "pending_ref_id": "unusual-1",
                    "status": "validated",
                    "payload": {
                        "nonstandard_curator_value": "kept compactly",
                        "numeric_observation": 7,
                    },
                }
            ],
            "validation_findings": [],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
        finalized_domain_envelope=True,
    )

    assert "Validated domain envelope result for agr.alliance.unusual" in result
    assert "no safe supervisor manifest could be rendered" in result
    assert "nonstandard_curator_value" not in result
    assert "numeric_observation" not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_domain_envelope_reduction_empty_objects_never_returns_raw_json():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-empty",
            "domain_pack_id": "gene",
            "extracted_objects": [],
            "validation_findings": [],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
        finalized_domain_envelope=True,
    )

    assert "Extraction result ready: gene" in result
    assert "Objects found: 0" in result
    assert "Recommended supervisor action: report_empty_result" in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_curatable_objects_shape_without_contract_does_not_return_raw_json():
    envelope_output = json.dumps(
        {
            "summary": "Model-authored extraction that should not be replayed.",
            "curatable_objects": [
                {
                    "object_type": "GeneExpressionAnnotation",
                    "pending_ref_id": "gene-expression-1",
                    "payload": {"symbol": "rpm-1"},
                }
            ],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
        finalized_domain_envelope=False,
    )

    assert "not passed to the supervisor" in result
    assert "curatable_objects" not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_domain_envelope_shape_without_contract_does_not_fallback_to_validated_summary():
    envelope_output = json.dumps(
        {
            "envelope_id": "env-test-unaccepted",
            "domain_pack_id": "agr.alliance.gene_expression",
            "extracted_objects": [
                {
                    "object_type": "GeneExpressionAnnotation",
                    "pending_ref_id": "gene-expression-1",
                    "status": "validated",
                    "payload": {"symbol": "rpm-1"},
                }
            ],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        envelope_output,
        expected_output_type=None,
    )

    assert "not accepted through a declared or finalized curation contract" in result
    assert "Validated domain envelope result" not in result
    assert "rpm-1" not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_domain_validator_reduction_never_returns_raw_json():
    from packages.alliance.agents.gene.schema import GeneResultEnvelope

    validator_output = json.dumps(
        {
            "status": "resolved",
            "request_id": "domain-validation:test",
            "validator_binding_id": "alliance_gene_reference_lookup",
            "validator_agent": {
                "package_id": "alliance",
                "agent_id": "gene_validation",
            },
            "target": {
                "domain_pack_id": "gene",
                "object_type": "gene_mention_evidence",
                "object_id": "gene-mention-1",
                "field_path": "primary_external_id",
                "expected_fields": ["primary_external_id", "gene_symbol"],
            },
            "resolved_values": {
                "primary_external_id": "FB:FBgn0259685",
                "gene_symbol": "crb",
                "taxon": "NCBITaxon:7227",
            },
            "resolved_objects": [],
            "missing_expected_fields": [],
            "candidates": [],
            "lookup_attempts": [
                {
                    "provider": "agr_curation_query",
                    "method": "gene_lookup",
                    "query": {"symbol": "crb"},
                    "result_count": 1,
                    "outcome": "success",
                }
            ],
            "curator_message": "Resolved crumbs to crb.",
            "explanation": "API lookup resolved the requested gene.",
            "gene_candidates": [],
        }
    )

    result = streaming_tools._reduce_specialist_output_for_supervisor(
        validator_output,
        expected_output_type=GeneResultEnvelope,
    )

    assert "GeneResultEnvelope validator result: status=resolved" in result
    preview = json.loads(result.split("\n", 1)[1])
    assert preview["unit"] == "validator_decision"
    assert preview["lookup_attempt_count"] == 1
    assert preview["original_available"] is False
    assert preview["output_complete"] is True
    assert '"resolved_values"' not in result
    with pytest.raises(json.JSONDecodeError):
        json.loads(result)


def test_runtime_instruction_append_updates_pending_prompt_assembly():
    clear_prompt_context()
    prompt = PromptTemplate(
        id=uuid.uuid4(),
        agent_name="gene",
        prompt_type="system",
        content="base",
        version=1,
        is_active=True,
    )
    source_agent = SimpleNamespace(name="Gene Specialist", instructions="base")
    prompt_run_id = set_pending_prompts(
        "Gene Specialist",
        [prompt],
        effective_prompt_hash="hash-1",
        layer_manifest={
            "agent_id": "gene",
            "layers": [
                {
                    "id": "gene:base_prompt",
                    "kind": "base_prompt",
                    "title": "Editable base prompt",
                    "content": "base",
                    "provenance": "prompt_template:system",
                    "editable": True,
                    "locked": False,
                    "source_ref": "prompt_templates:active:gene:system:base:v1",
                    "hash": "base-layer-hash",
                }
            ],
            "hash": "hash-1",
        },
    )
    bind_prompt_run(source_agent, prompt_run_id)

    runtime_agent = streaming_tools._append_agent_runtime_instruction(
        source_agent,
        source_agent,
        instruction="Runtime-only instruction.",
        layer_id_suffix="runtime_test",
        title="Runtime test instruction",
        source_ref="test:runtime_instruction",
    )
    commit_pending_prompts(runtime_agent)

    assert runtime_agent is not source_agent
    assert runtime_agent.instructions == "base\n\nRuntime-only instruction."
    used_run = get_used_prompt_runs()[0]
    assert used_run.assembly is not None
    assert used_run.assembly.effective_prompt_hash != "hash-1"
    assert used_run.assembly.layer_manifest["layers"][-1]["id"] == (
        "gene:runtime_context:runtime_test"
    )
    assert used_run.assembly.layer_manifest["layers"][-1]["content"] == (
        "Runtime-only instruction."
    )
    assert used_run.assembly.layer_manifest["layers"][-1]["editable"] is False
    assert used_run.assembly.layer_manifest["layers"][-1]["locked"] is True


def test_runtime_instruction_append_does_not_accumulate_on_reused_source_agent():
    clear_prompt_context()
    prompt = PromptTemplate(
        id=uuid.uuid4(),
        agent_name="gene",
        prompt_type="system",
        content="base",
        version=1,
        is_active=True,
    )
    source_agent = SimpleNamespace(name="Gene Specialist", instructions="base")
    prompt_run_id = set_pending_prompts(
        "Gene Specialist",
        [prompt],
        effective_prompt_hash="hash-1",
        layer_manifest={
            "agent_id": "gene",
            "layers": [
                {
                    "id": "gene:base_prompt",
                    "kind": "base_prompt",
                    "title": "Editable base prompt",
                    "content": "base",
                    "provenance": "prompt_template:system",
                    "editable": True,
                    "locked": False,
                    "source_ref": "prompt_templates:active:gene:system:base:v1",
                    "hash": "base-layer-hash",
                }
            ],
            "hash": "hash-1",
        },
    )
    bind_prompt_run(source_agent, prompt_run_id)

    first_runtime_agent = streaming_tools._append_agent_runtime_instruction(
        source_agent,
        source_agent,
        instruction="first runtime",
        layer_id_suffix="first",
        title="First runtime",
        source_ref="test:first_runtime",
    )
    commit_pending_prompts(first_runtime_agent)

    second_runtime_agent = streaming_tools._append_agent_runtime_instruction(
        source_agent,
        source_agent,
        instruction="second runtime",
        layer_id_suffix="second",
        title="Second runtime",
        source_ref="test:second_runtime",
    )
    commit_pending_prompts(second_runtime_agent)

    used_runs = get_used_prompt_runs()
    first_layers = used_runs[0].assembly.layer_manifest["layers"]
    second_layers = used_runs[1].assembly.layer_manifest["layers"]

    assert [layer["id"] for layer in first_layers] == [
        "gene:base_prompt",
        "gene:runtime_context:first",
    ]
    assert [layer["id"] for layer in second_layers] == [
        "gene:base_prompt",
        "gene:runtime_context:second",
    ]
    assert first_layers[-1]["content"] == "first runtime"
    assert second_layers[-1]["content"] == "second runtime"


def test_extract_tool_name_prefers_name_then_tool_name():
    assert streaming_tools._extract_tool_name(SimpleNamespace(name="search_document")) == "search_document"
    assert streaming_tools._extract_tool_name(SimpleNamespace(tool_name="agr_curation_query")) == "agr_curation_query"
    assert streaming_tools._extract_tool_name(SimpleNamespace()) == ""


def test_curation_tool_availability_does_not_require_calling_it(_repo_package_curation_registry):
    from src.lib.agent_studio.catalog_service import _required_package_tool_call_specs

    agent = SimpleNamespace(tools=[SimpleNamespace(name="agr_curation_query")])
    assert streaming_tools._required_tool_names_for_agent(agent) is None
    assert _required_package_tool_call_specs(["agr_curation_query"]) == []
    assert streaming_tools._required_tool_failure_message(
        agent=agent, specialist_name="Gene validator", tool_calls=[],
    ) is None


def test_agent_tool_names_normalizes_known_tools():
    agent = SimpleNamespace(
        tools=[
            SimpleNamespace(name="search_document"),
            SimpleNamespace(tool_name="read_section"),
            SimpleNamespace(name="  "),
        ]
    )
    assert streaming_tools._agent_tool_names(agent) == {"search_document", "read_section"}


def test_estimate_bulk_entity_count_filters_noise_and_deduplicates():
    query = """
    Query: validate genes
    List:
    daf-16, lin-3, daf-16, , notes: ignore this, unc-54
    """
    assert streaming_tools._estimate_bulk_entity_count(query) == 3


def test_build_tool_efficiency_instruction_only_for_large_agr_lists():
    agr_agent = SimpleNamespace(tools=[SimpleNamespace(name="agr_curation_query")])
    non_agr_agent = SimpleNamespace(tools=[SimpleNamespace(name="search_document")])
    small_query = "List: a, b, c"
    large_query = "List: " + ", ".join(f"gene_{idx}" for idx in range(10))

    assert streaming_tools._build_tool_efficiency_instruction(non_agr_agent, large_query) == ""
    assert streaming_tools._build_tool_efficiency_instruction(agr_agent, small_query) == ""
    assert "TOOL EFFICIENCY REQUIREMENT" in streaming_tools._build_tool_efficiency_instruction(agr_agent, large_query)


def test_consecutive_tracker_and_batching_nudge_generation(monkeypatch):
    streaming_tools.reset_consecutive_call_tracker()
    monkeypatch.setattr(
        streaming_tools,
        "get_batching_config",
        lambda: {
            "ask_gene_validation_specialist": {
                "entity": "genes",
                "example": 'ask_gene_validation_specialist("Look up these genes: daf-16, lin-3")',
            }
        },
    )

    assert streaming_tools._track_specialist_call("ask_gene_validation_specialist") == 1
    assert streaming_tools._generate_batching_nudge("ask_gene_validation_specialist", 1) is None
    assert streaming_tools._track_specialist_call("ask_gene_validation_specialist") == 2
    nudge = streaming_tools._generate_batching_nudge("ask_gene_validation_specialist", 3)
    assert nudge is not None
    assert "individual genes" in nudge


def test_collected_events_and_live_list_modes():
    streaming_tools.clear_collected_events()
    streaming_tools.set_live_event_list(None)

    event_a = {"type": "TOOL_START"}
    streaming_tools.add_specialist_event(event_a)
    assert streaming_tools.get_collected_events() == [event_a]

    live = []
    streaming_tools.set_live_event_list(live)
    event_b = {"type": "TOOL_COMPLETE"}
    streaming_tools.add_specialist_event(event_b)
    assert live == [event_b]
    assert streaming_tools.get_collected_events() == [event_a]

    streaming_tools.set_live_event_list(None)


def test_required_tool_failure_message_for_document_tools():
    agent = SimpleNamespace(tools=[SimpleNamespace(name="search_document")])
    msg = streaming_tools._required_tool_failure_message(
        agent=agent,
        specialist_name="PDF Specialist",
        tool_calls=[SimpleNamespace(tool_name="read_metadata")],
    )
    assert msg is not None
    assert "required document tools" in msg


def _gene_extractor_domain_output() -> str:
    return json.dumps(
        {
            "summary": "Retained one crumbs gene mention.",
            "curatable_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "object_role": "validated_reference",
                    "pending_ref_id": "gene-mention-evidence-crumbs-1",
                    "model_ref": "GeneMentionEvidencePayload",
                    "schema_ref": {
                        "schema_id": "alliance.linkml.Gene",
                        "provider": "alliance_linkml",
                        "name": "Gene",
                        "version": "1b11d0888f19eba4ca72022200bb7d96b30d4a52",
                    },
                    "definition_state": "in_development",
                    "definition_notes": [
                        "Envelope-only validated reference evidence; this object does not create or mutate Alliance Gene rows."
                    ],
                    "payload": {
                        "mention": "crumbs",
                        "gene_symbol": None,
                        "primary_external_id": None,
                        "taxon": None,
                        "resolution_state": "unresolved",
                        "lookup_outcome": "not_validated",
                        "validator_explanation": "Not validated yet.",
                        "species": "Drosophila melanogaster",
                        "taxon_hint": "NCBITaxon:7227",
                        "data_provider_hint": "FB",
                        "proposed_primary_external_id": None,
                        "proposed_gene_symbol": "crb",
                        "proposed_taxon": None,
                        "identity_resolution_notes": [
                            "The paper identifies crumbs as a Drosophila gene and the quote provides focal identity context."
                        ],
                        "confidence": "high",
                        "evidence_record_id": "evidence-crumbs-1",
                        "verified_quote": "Crumbs protein acts as a positional cue for rhabdomere morphogenesis.",
                        "page": 1,
                        "section": "Results",
                        "chunk_id": "chunk-crumbs-1",
                    },
                    "evidence_record_ids": ["evidence-crumbs-1"],
                    "metadata_refs": [
                        {"metadata_path": "raw_mentions[0]", "role": "source_mention"},
                        {"metadata_path": "evidence_records[0]", "role": "supporting_evidence"},
                    ],
                }
            ],
            "metadata": {
                "raw_mentions": [
                    {
                        "mention": "crumbs",
                        "entity_type": "gene",
                        "evidence_record_ids": ["evidence-crumbs-1"],
                    }
                ],
                "evidence_records": [
                    {
                        "evidence_record_id": "evidence-crumbs-1",
                        "entity": "crumbs",
                        "verified_quote": "Crumbs protein acts as a positional cue for rhabdomere morphogenesis.",
                        "page": 1,
                        "section": "Results",
                        "chunk_id": "chunk-crumbs-1",
                    }
                ],
                "normalization_notes": [],
                "exclusions": [],
                "ambiguities": [],
                "notes": [],
                "provenance": {},
            },
            "run_summary": {
                "candidate_count": 1,
                "kept_count": 1,
                "excluded_count": 0,
                "ambiguous_count": 0,
                "warnings": [],
            },
        }
    )


def _resolved_gene_validator_payload(request):
    return {
        "status": "resolved",
        "request_id": request.request_id,
        "validator_binding_id": request.validator_binding_id,
        "validator_agent": request.validator_agent.model_dump(mode="json"),
        "target": request.target.model_dump(mode="json"),
        "resolved_values": {
            "curie": "FB:FBgn0259685",
            "symbol": "crb",
            "taxon": "NCBITaxon:7227",
        },
        "resolved_objects": [],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "agr_curation_query",
                "method": "search_genes",
                "query": {"gene_symbol": request.selected_inputs["mention"]},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        "curator_message": None,
        "explanation": "Resolved crumbs against FlyBase.",
    }


def _errored_gene_validator_payload(request):
    return {
        "status": "unresolved",
        "request_id": request.request_id,
        "validator_binding_id": request.validator_binding_id,
        "validator_agent": request.validator_agent.model_dump(mode="json"),
        "target": request.target.model_dump(mode="json"),
        "resolved_values": {},
        "resolved_objects": [],
        "missing_expected_fields": ["curie", "symbol", "taxon"],
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "domain_validator_dispatch",
                "method": "validator_agent_error",
                "query": {
                    "request_id": request.request_id,
                    "selected_inputs": dict(request.selected_inputs),
                },
                "result_count": 0,
                "outcome": "error",
                "message": "Validator agent execution failed: schema compile error",
            }
        ],
        "curator_message": "Validator agent execution failed: schema compile error",
        "explanation": "Validator agent execution failed: schema compile error",
    }


def _generic_unresolved_validator_payload(request):
    return {
        "status": "unresolved",
        "request_id": request.request_id,
        "validator_binding_id": request.validator_binding_id,
        "validator_agent": request.validator_agent.model_dump(mode="json"),
        "target": request.target.model_dump(mode="json"),
        "resolved_values": {},
        "resolved_objects": [],
        "missing_expected_fields": list(request.target.expected_fields),
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "contract_fixture",
                "method": "package_scoped_validator",
                "query": dict(request.selected_inputs),
                "result_count": 0,
                "outcome": "not_found",
            }
        ],
        "curator_message": None,
        "explanation": "Contract fixture unresolved validator result.",
    }


def _chat_dispatch_probe_output() -> str:
    return json.dumps(
        {
            "summary": "Retained one candidate.",
            "curatable_objects": [{"object_type": "dispatch_probe"}],
            "metadata": {},
            "run_summary": {"candidate_count": 1},
        }
    )


def _chat_dispatch_domain_cases():
    return [
        pytest.param(
            "ask_allele_extractor_specialist",
            "allele_extractor",
            "allele",
            DomainEnvelope(
                envelope_id="chat-allele-env",
                domain_pack_id="agr.alliance.allele",
                extracted_objects=[
                    CuratableObjectEnvelope(
                        object_type="AlleleMention",
                        pending_ref_id="allele-mention-1",
                        payload={
                            "mention": {"text": "crb 11A22"},
                            "associated_gene": {"symbol": "crb"},
                            "taxon": {"curie": "NCBITaxon:7227"},
                            "source_mentions": ["crb 11A22"],
                        },
                        evidence_record_ids=["evidence-crb-allele-1"],
                    )
                ],
                metadata={
                    "evidence_records": [
                        {
                            "evidence_record_id": "evidence-crb-allele-1",
                            "verified_quote": (
                                "crb 11A22 embryos showed altered epithelial polarity."
                            ),
                            "field_path": "mention",
                        }
                    ]
                },
            ),
            {"allele_mention_reference_validation"},
            0,
            id="allele",
        ),
        pytest.param(
            "ask_disease_extractor_specialist",
            "disease_extractor",
            "disease",
            DomainEnvelope(
                envelope_id="chat-disease-env",
                domain_pack_id="agr.alliance.disease",
                extracted_objects=[
                    CuratableObjectEnvelope(
                        object_type="DiseaseAnnotation",
                        pending_ref_id="disease-annotation-1",
                        # ALL-1283: every value is staged with its paper wording and the
                        # extractor's proposals; validators read those.
                        payload={
                            "disease_annotation_object": unresolved_value(
                                "Andersen-Tawil syndrome",
                                identity_keys=("curie", "name"),
                                proposed_curie="DOID:0050434",
                            ),
                            "disease_relation": unresolved_value(
                                "is_model_of", identity_keys=("name",)
                            ),
                            "condition_relations": [
                                {
                                    "condition_relation_type": unresolved_value(
                                        "has_condition", identity_keys=("name",)
                                    ),
                                }
                            ],
                            "data_provider": unresolved_value(
                                "MGI", identity_keys=("abbreviation",)
                            ),
                        },
                    )
                ],
            ),
            {
                "disease_ontology_term_lookup",
                "disease_relation_cv_lookup",
                # R4 added annotation_type (manually_curated CV lookup) to the disease pack.
                "disease_annotation_type_cv_lookup",
                "disease_condition_relation_lookup",
                "disease_data_provider_lookup",
            },
            # Conditions work adds context-only / selector-suppressed condition matches:
            # matchedBindingCount (9) == validatorResultCount (6) + 3 suppressed.
            3,
            id="disease",
        ),
        pytest.param(
            "ask_phenotype_extractor_specialist",
            "phenotype_extractor",
            "phenotype",
            DomainEnvelope(
                envelope_id="chat-phenotype-env",
                domain_pack_id="agr.alliance.phenotype",
                extracted_objects=[
                    # ALL-1283: the term validator resolves the annotation's own terms.
                    CuratableObjectEnvelope(
                        object_type="PhenotypeAnnotation",
                        pending_ref_id="phenotype-annotation-1",
                        payload={
                            "phenotype_annotation_object": "reduced brood size",
                            "phenotype_terms": [
                                {
                                    "proposed_curie": "WBPhenotype:0000886",
                                    "curie": None,
                                    "label": None,
                                    "mention": "fewer progeny",
                                    "resolution_state": "unresolved",
                                    "lookup_outcome": "not_validated",
                                    "validator_explanation": "Not validated yet.",
                                    "ontology_lookup_hint": {
                                        "data_provider": "WB",
                                        "taxon_id": "NCBITaxon:6239",
                                    },
                                }
                            ],
                        },
                    )
                ],
            ),
            {"phenotype_term_ontology_validator"},
            0,
            id="phenotype",
        ),
        pytest.param(
            "ask_gene_expression_specialist",
            "gene_expression",
            "gene_expression",
            DomainEnvelope(
                envelope_id="chat-gene-expression-env",
                domain_pack_id="agr.alliance.gene_expression",
                extracted_objects=[
                    CuratableObjectEnvelope(
                        object_type="GeneExpressionAnnotation",
                        pending_ref_id="gene-expression-annotation-1",
                        payload={
                            # Staged for validation (ALL-1283): the validators read
                            # the extractor's wording from each value's mention.
                            "relation": {
                                "name": None, "vocabulary": None, "id": None,
                                "mention": "is_expressed_in",
                                "resolution_state": "unresolved",
                                "lookup_outcome": "not_validated",
                                "validator_explanation": "Not validated yet.",
                            },
                            "data_provider": {
                                "abbreviation": None, "mention": "ZFIN",
                                "resolution_state": "unresolved",
                                "lookup_outcome": "not_validated",
                                "validator_explanation": "Not validated yet.",
                            },
                            "expression_annotation_subject": {
                                "primary_external_id": None, "gene_symbol": None,
                                "mention": "flcn",
                                "resolution_state": "unresolved",
                                "lookup_outcome": "not_validated",
                                "validator_explanation": "Not validated yet.",
                            },
                            "single_reference": {
                                "pmid": "PMID:27528223",
                            },
                        },
                    )
                ],
            ),
            {
                "relation_vocabulary_validation",
                "data_provider_validation",
                "subject_gene_validation",
                "source_reference_validation",
            },
            # The slim and qualifier lists fan out per element, so empty lists match nothing.
            4,
            id="gene-expression",
        ),
    ]


@pytest.mark.asyncio
async def test_chat_domain_envelope_dispatch_runs_before_supervisor_reduction(monkeypatch):
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)

    from src.lib.curation_workspace import adapter_registry
    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True},
    )

    source_envelope = SimpleNamespace(
        metadata={},
        domain_pack_id="gene",
        extracted_objects=[SimpleNamespace()],
    )
    observed_record = {}

    def fake_envelope_normalizer(record, *, stored, include_persistence_history=True):
        assert stored is False  # the chat runtime normalizes fresh output
        observed_record["agent_key"] = record.agent_key
        observed_record["adapter_key"] = record.adapter_key
        return source_envelope

    monkeypatch.setattr(
        domain_envelope_normalization,
        "domain_envelope_from_extraction_result",
        fake_envelope_normalizer,
    )
    monkeypatch.setattr(
        adapter_registry,
        "resolve_curation_domain_pack_by_id",
        lambda domain_pack_id: SimpleNamespace(pack_id=domain_pack_id),
    )

    dispatched = {}

    validated_envelope = SimpleNamespace(
        metadata={"validated": True},
        model_dump=lambda mode="json": {
            "envelope_id": "chat-runtime",
            "domain_pack_id": "gene",
            "extracted_objects": [
                {
                    "object_type": "gene_mention_evidence",
                    "payload": {
                        "mention": "crumbs",
                        "primary_external_id": "FB:FBgn0259685",
                        "gene_symbol": "crb",
                        "taxon": "NCBITaxon:7227",
                    },
                }
            ],
            "validation_findings": [],
            "metadata": {"validated": True},
        }
    )

    def _fake_dispatch(envelope, domain_pack, **kwargs):
        dispatched["envelope"] = envelope
        dispatched["domain_pack"] = domain_pack
        dispatched["kwargs"] = kwargs
        return SimpleNamespace(
            envelope=validated_envelope,
            matched_bindings=(SimpleNamespace(),),
            validator_results=(SimpleNamespace(),),
            appended_findings=(),
        )

    monkeypatch.setattr(
        validator_dispatch,
        "dispatch_active_validator_bindings",
        _fake_dispatch,
    )

    extractor_output = json.dumps(
        {
            "summary": "Retained crumbs.",
            "curatable_objects": [{"object_type": "gene_mention_evidence"}],
            "metadata": {},
            "run_summary": {"candidate_count": 1},
        }
    )

    result = await streaming_tools._dispatch_domain_envelope_validators_for_chat(
        extractor_output,
        history_scope_id="unit-run", producer_id="unit-invocation",
        runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
        expected_output_type=GeneExtractionResultEnvelope,
        specialist_name="Gene Extraction",
        tool_name="ask_gene_extractor_specialist",
    )

    payload = json.loads(result)
    assert payload["metadata"]["validated"] is True
    assert (
        payload["extracted_objects"][0]["payload"]["primary_external_id"]
        == "FB:FBgn0259685"
    )
    assert dispatched["envelope"] is source_envelope
    assert dispatched["domain_pack"].pack_id == "gene"
    assert dispatched["kwargs"]["source_envelope_revision"] == 1
    assert [event["type"] for event in emitted] == ["TOOL_START", "TOOL_COMPLETE"]
    assert emitted[0]["details"]["toolName"] == "dispatch_active_validator_bindings"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_builder_envelope", [False, True])
async def test_chat_domain_envelope_dispatch_uses_runtime_adapter_for_custom_agent(
    monkeypatch, is_builder_envelope,
):
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)

    from src.lib.curation_workspace import adapter_registry
    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    receipt = {
        "agent_id": "11111111-2222-3333-4444-555555555555",
        "agent_key": "ca_11111111-2222-3333-4444-555555555555",
        "agent_revision_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        "revision": 2,
        "fingerprint": "sha256:" + "a" * 64,
        "output_contract": {
            "output_state": "structured_extraction",
            "output_mode": "domain",
            "output_schema_key": "GeneExtractionResultEnvelope",
        },
    }

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda _agent_key: None,
    )

    source_envelope = SimpleNamespace(
        metadata={},
        domain_pack_id="gene",
        extracted_objects=[SimpleNamespace()],
    )
    observed_record = {}

    def fake_envelope_normalizer(record, *, stored, include_persistence_history=True):
        assert stored is False  # the chat runtime normalizes fresh output
        observed_record["agent_key"] = record.agent_key
        observed_record["adapter_key"] = record.adapter_key
        observed_record["execution_receipt"] = record.execution_receipt
        return source_envelope

    monkeypatch.setattr(
        domain_envelope_normalization,
        "domain_envelope_from_extraction_result",
        fake_envelope_normalizer,
    )
    monkeypatch.setattr(
        adapter_registry,
        "resolve_curation_domain_pack_by_id",
        lambda domain_pack_id: SimpleNamespace(pack_id=domain_pack_id),
    )

    validated_envelope = SimpleNamespace(
        metadata={},
        model_dump=lambda mode="json": {
            "envelope_id": "chat-runtime",
            "domain_pack_id": "gene",
            "extracted_objects": [{"object_type": "gene_mention_evidence", "payload": {}}],
            "validation_findings": [],
            "metadata": {},
        },
    )
    observed = {}

    def _fake_dispatch(envelope, domain_pack, **kwargs):
        observed["envelope"] = envelope
        observed["domain_pack"] = domain_pack
        observed["kwargs"] = kwargs
        return SimpleNamespace(
            envelope=validated_envelope,
            matched_bindings=(),
            validator_results=(),
            appended_findings=(),
        )

    monkeypatch.setattr(
        validator_dispatch,
        "dispatch_active_validator_bindings",
        _fake_dispatch,
    )

    result = await streaming_tools._dispatch_domain_envelope_validators_for_chat(
        _gene_extractor_domain_output(),
        history_scope_id="unit-run", producer_id="unit-invocation",
        runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
        expected_output_type=GeneExtractionResultEnvelope,
        specialist_name="Custom Gene Extraction",
        tool_name="ask_ca_11111111_2222_3333_4444_555555555555_specialist",
        adapter_key="gene",
        source_agent_key="ca_11111111-2222-3333-4444-555555555555",
        is_builder_envelope=is_builder_envelope,
        execution_receipt=receipt,
    )

    assert json.loads(result)["domain_pack_id"] == "gene"
    assert observed_record["agent_key"] == "ca_11111111-2222-3333-4444-555555555555"
    assert observed_record["adapter_key"] == "gene"
    assert observed_record["execution_receipt"].model_dump(mode="json", exclude_none=True) == receipt
    assert observed["domain_pack"].pack_id == "gene"
    assert observed["envelope"] is source_envelope
    assert emitted[0]["details"]["toolName"] == "dispatch_active_validator_bindings"


@pytest.mark.asyncio
async def test_chat_domain_envelope_dispatch_uses_real_gene_binding(
    monkeypatch,
    _repo_package_curation_registry,
):
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)

    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True},
    )

    captured_requests = []

    def _fake_validator_agent(request, *, binding, runtime_context=None):
        captured_requests.append(request)
        return _resolved_gene_validator_payload(request)

    monkeypatch.setattr(
        validator_dispatch,
        "run_package_scoped_validator_agent",
        _fake_validator_agent,
    )

    result = await streaming_tools._dispatch_domain_envelope_validators_for_chat(
        _gene_extractor_domain_output(),
        history_scope_id="unit-run", producer_id="unit-invocation",
        runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
        expected_output_type=GeneExtractionResultEnvelope,
        specialist_name="Gene Extraction",
        tool_name="ask_gene_extractor_specialist",
    )

    payload = json.loads(result)
    assert captured_requests
    request = captured_requests[0]
    assert request.validator_binding_id == "alliance_gene_reference_lookup"
    assert request.validator_agent.agent_id == "gene_validation"
    assert request.selected_inputs["mention"] == "crumbs"
    assert request.selected_inputs["data_provider_hint"] == "FB"
    assert request.selected_inputs["taxon_hint"] == "NCBITaxon:7227"
    assert request.selected_inputs["evidence_quotes"][0]["verified_quote"].startswith("Crumbs protein")
    # Dispatch retains the original extracted value until supervisor acceptance.
    assert payload["extracted_objects"][0]["payload"]["primary_external_id"] is None
    assert payload["validator_results"]
    assert any(f["details"].get("machine_review") == "pending" for f in payload["validation_findings"])
    assert payload["validation_findings"]
    assert emitted[0]["details"]["toolArgs"]["domain_pack_id"] == "gene"
    lookup_events = [
        event
        for event in emitted
        if event["details"]["toolName"] == "domain_validator_lookup"
    ]
    assert [event["type"] for event in lookup_events] == [
        "TOOL_START",
        "TOOL_COMPLETE",
    ]
    assert lookup_events[0]["details"]["toolArgs"] == {
        "gene_symbol": "crumbs",
        "method": "search_genes",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "tool_name,agent_key,adapter_key,envelope,expected_binding_ids,"
        "expected_selector_suppressed_binding_count"
    ),
    _chat_dispatch_domain_cases(),
)
async def test_chat_domain_envelope_dispatch_covers_launchable_active_validator_domains(
    monkeypatch,
    _repo_package_curation_registry,
    tool_name,
    agent_key,
    adapter_key,
    envelope,
    expected_binding_ids,
    expected_selector_suppressed_binding_count,
):
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)

    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda requested_agent_key: {
            "adapter_key": adapter_key,
            "domain_pack_id": envelope.domain_pack_id,
            "launchable": True,
        }
        if requested_agent_key == agent_key
        else None,
    )
    monkeypatch.setattr(
        domain_envelope_normalization,
        "domain_envelope_from_extraction_result",
        lambda _record, *, stored, include_persistence_history=True: envelope,
    )

    captured_requests = []

    def _fake_validator_agent(request, *, binding, runtime_context=None):
        captured_requests.append(request)
        return _generic_unresolved_validator_payload(request)

    monkeypatch.setattr(
        validator_dispatch,
        "run_package_scoped_validator_agent",
        _fake_validator_agent,
    )

    result = await streaming_tools._dispatch_domain_envelope_validators_for_chat(
        _chat_dispatch_probe_output(),
        history_scope_id="unit-run", producer_id="unit-invocation",
        runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
        expected_output_type=DomainEnvelopeExtractionResult,
        specialist_name=f"{agent_key} chat extraction",
        tool_name=tool_name,
    )

    payload = json.loads(result)
    captured_binding_ids = {
        request.validator_binding_id for request in captured_requests
    }
    assert captured_binding_ids == expected_binding_ids
    assert payload["domain_pack_id"] == envelope.domain_pack_id
    assert payload["validation_findings"]

    dispatch_complete = [
        event
        for event in emitted
        if event["details"].get("toolName") == "dispatch_active_validator_bindings"
        and event["type"] == "TOOL_COMPLETE"
    ][0]
    assert len(captured_requests) == len(expected_binding_ids)
    assert dispatch_complete["details"]["validatorAgentRunCount"] == len(
        captured_requests
    )
    assert dispatch_complete["details"]["matchedBindingCount"] == (
        dispatch_complete["details"]["validatorResultCount"]
        + expected_selector_suppressed_binding_count
    )
    assert dispatch_complete["details"]["validatorResultCount"] >= len(
        captured_requests
    )


@pytest.mark.asyncio
async def test_chat_domain_envelope_dispatch_surfaces_validator_lookup_errors(
    monkeypatch,
    _repo_package_curation_registry,
):
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)

    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True},
    )
    monkeypatch.setattr(
        validator_dispatch,
        "run_package_scoped_validator_agent",
        lambda request, *, binding, runtime_context=None: _errored_gene_validator_payload(request),
    )

    # A validator that could not RUN its lookup is NOT fatal: the dispatch records a
    # validator_error finding and the envelope still persists for curator review.
    serialized_envelope = (
        await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            _gene_extractor_domain_output(),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope,
            specialist_name="Gene Extraction",
            tool_name="ask_gene_extractor_specialist",
        )
    )

    envelope_payload = json.loads(serialized_envelope)
    finding_codes = [
        finding.get("code")
        for finding in envelope_payload.get("validation_findings", [])
    ]
    assert "domain_pack.validator_error" in finding_codes

    dispatch_complete = [
        event
        for event in emitted
        if event["details"].get("toolName") == "dispatch_active_validator_bindings"
        and event["type"] == "TOOL_COMPLETE"
    ][0]
    assert dispatch_complete["details"]["success"] is False

    lookup_complete = [
        event
        for event in emitted
        if event["details"].get("toolName") == "domain_validator_lookup"
        and event["type"] == "TOOL_COMPLETE"
    ][0]
    assert lookup_complete["details"]["success"] is False
    assert lookup_complete["details"]["outcome"] == "error"
    assert lookup_complete["details"]["error"].startswith(
        "Validator agent execution failed"
    )

    # The dispatch error is reported as a NON-FATAL specialist event, not a raised exception.
    specialist_error = [
        event
        for event in emitted
        if event["type"] == "SPECIALIST_ERROR"
    ][0]
    assert specialist_error["details"]["reason"] == "domain_validator_dispatch_error"
    assert specialist_error["details"]["fatal"] is False
    assert specialist_error["details"]["validatorDispatchErrors"][0]["reason"] == (
        "domain_validator_dispatch_failed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("issue_limit", [50, 75])
async def test_chat_domain_envelope_dispatch_honors_conformance_issue_limit(
    monkeypatch, _repo_package_curation_registry, issue_limit,
):
    from src.lib.agent_studio.profile_conformance import ProfileConformanceError
    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch

    monkeypatch.setenv("GENERIC_PROFILE_MAX_ISSUES", str(issue_limit))
    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)
    monkeypatch.setattr(
        extraction_results, "_get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True},
    )
    issues = [{"path": f"field[{i}]", "reason": "wrong_kind"} for i in range(90)]

    def fail_dispatch(*args, **kwargs):
        raise ProfileConformanceError(issues)

    monkeypatch.setattr(validator_dispatch, "dispatch_active_validator_bindings", fail_dispatch)
    with pytest.raises(streaming_tools.SpecialistOutputError):
        await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            _gene_extractor_domain_output(),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope,
            specialist_name="Gene Extraction",
            tool_name="ask_gene_extractor_specialist",
        )
    error = next(event for event in emitted if event["type"] == "SPECIALIST_ERROR")
    assert error["details"]["conformanceIssues"] == issues[:issue_limit]


@pytest.mark.asyncio
async def test_chat_domain_envelope_dispatch_fails_closed_without_tool_agent_key():
    with pytest.raises(streaming_tools.SpecialistOutputError, match="source agent"):
        await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            _gene_extractor_domain_output(),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope,
            specialist_name="Gene Extraction",
            tool_name=None,
        )


def test_chat_validator_runtime_context_requires_user_and_preserves_documentless_chat():
    context = streaming_tools._validator_runtime_context_for_chat(
        document_id="document-1",
        user_id="curator-1",
        authenticated_groups=["ZFIN"],
    )

    assert context is not None
    assert context.document_id == "document-1"
    assert context.user_id == "curator-1"
    assert context.authenticated_groups == ("ZFIN",)
    assert (
        streaming_tools._validator_runtime_context_for_chat(
            document_id="chat-runtime",
            user_id="curator-1",
        ).document_id is None
    )
    assert (
        streaming_tools._validator_runtime_context_for_chat(
            document_id="document-1",
            user_id=None,
        )
        is None
    )


@pytest.mark.asyncio
async def test_chat_domain_envelope_dispatch_fails_closed_without_curation_adapter(
    monkeypatch,
):
    from src.lib.curation_workspace import extraction_results

    monkeypatch.setattr(
        extraction_results,
        "_get_agent_curation_metadata",
        lambda agent_key: None,
    )

    with pytest.raises(streaming_tools.SpecialistOutputError, match="adapter ownership"):
        await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            _gene_extractor_domain_output(),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope,
            specialist_name="Gene Extraction",
            tool_name="ask_gene_extractor_specialist",
        )


@pytest.mark.parametrize("wrapped", [False, True])
def test_specialist_answer_handoff_preserves_exact_scientific_text(wrapped):
    """B2 disposition: authored answers are semantic handoffs, not retrieval pages."""
    answer = "β-catenin 表达 😀\n" * 5000
    output = json.dumps({"answer": answer}) if wrapped else answer
    result = streaming_tools._reduce_specialist_output_for_supervisor(
        output, expected_output_type=None,
    )
    assert result == (answer.strip() if wrapped else answer)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["stream", "creation"])
async def test_policy_failure_aborts_staged_workspace_without_finalization(monkeypatch, caplog, phase):
    from agents.models.openai_responses import ResponsesWebSocketError

    workspaces = []
    persisted = []

    def refuse():
        workspace = streaming_tools.get_active_extraction_builder_workspace()
        workspaces.append(workspace)
        # A stream can fail after work has already been staged.
        workspace.upsert_candidate(candidate_id="staged-only", staged_fields={})
        raise ResponsesWebSocketError({
            "type": "error", "status": 400, "error": {"type": "invalid_request_error",
            "code": "bio_policy", "message": "PRIVATE PROVIDER PAYLOAD", "param": None},
        })

    class RefusedStream:
        async def stream_events(self):
            if False:
                yield None
            refuse()

    def run_streamed(*args, **kwargs):
        if phase == "creation":
            refuse()
        return RefusedStream()

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _agent: None)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", run_streamed)
    monkeypatch.setattr(streaming_tools, "persist_inline_validated_extraction_result", lambda **kw: persisted.append(kw))
    agent = SimpleNamespace(name="PDF Specialist", tools=[], output_type=None, instructions="", model="gpt-4o")
    with pytest.raises(ResponsesWebSocketError):
        await streaming_tools.run_specialist_with_events(
            agent=agent, input_text="extract", specialist_name=agent.name, max_turns=3,
        )
    assert workspaces[0].state == "aborted"
    assert workspaces[0].finalization is None
    assert len(workspaces[0].candidates) == 1
    assert persisted == []
    assert not any(event["type"] == "FILE_READY" for event in streaming_tools.get_collected_events())
    records = [record for record in caplog.records if "stream error:" in record.message]
    assert len(records) == (1 if phase == "stream" else 0)
    assert all(record.sentry_skip_event for record in records)
    if phase == "stream":
        from src.lib.logging_config import JsonFormatter

        serialized = JsonFormatter().format(records[0])
        assert "PRIVATE PROVIDER PAYLOAD" not in serialized
        log = json.loads(serialized)
        assert {key: log[key] for key in ("error_type", "provider_error_type", "provider_error_code", "http_status")} == {
            "error_type": "ResponsesWebSocketError",
            "provider_error_type": "invalid_request_error",
            "provider_error_code": "bio_policy",
            "http_status": 400,
        }


@pytest.mark.parametrize("tool_name", sorted(streaming_tools.tool_roles.builder_finalization_tool_names()))
def test_current_empty_result_guidance_applies_without_rewriting_saved_prompt(tool_name):
    source = SimpleNamespace(instructions="Curator scientific scope stays intact.", tools=[SimpleNamespace(name=tool_name)])
    runtime = streaming_tools._with_builder_finalization_guidance(source)
    assert runtime is not source
    assert source.instructions == "Curator scientific scope stays intact."
    assert runtime.instructions.startswith(source.instructions)
    assert "candidate_ids=[]" in runtime.instructions
    assert tool_name in runtime.instructions
    assert runtime.tools is source.tools
    assert "unresolved_questions" in runtime.instructions
    assert "not a failure flag or an automatic retry request" in runtime.instructions
    assert "Redispatch only when useful new context" in runtime.instructions


@pytest.mark.asyncio
@pytest.mark.parametrize("chat", [False, True], ids=["ordered-flow", "chat"])
async def test_validator_batching_reminder_at_threshold_one(monkeypatch, chat):
    from src.lib.domain_packs import validator_result_storage
    from src.lib.flows.executor import _attach_saved_artifact_input_coverage_to_result
    from src.schemas.domain_validator import DomainValidatorResultBase

    tool_name = "ask_fixture_specialist"
    monkeypatch.setenv("BATCHING_NUDGE_THRESHOLD", "1")
    monkeypatch.setattr(streaming_tools, "BATCHING_NUDGE_THRESHOLD", streaming_tools.get_batching_nudge_threshold())
    monkeypatch.setattr(streaming_tools, "get_batching_config", lambda: {
        tool_name: {"entity": "items", "example": "Batch fixture items together."},
    })
    streaming_tools.reset_consecutive_call_tracker()
    typed = DomainValidatorResultBase.model_validate(
        _validator_result_payload(status="unresolved", missing_expected_fields=["results"])
    )
    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda *_: None)
    monkeypatch.setattr(streaming_tools, "_structured_specialist_finalization_required", lambda *a, **k: False)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", lambda *a, **k: _FakeRunResult(final_output=typed))
    monkeypatch.setattr(validator_result_storage, "persist_validator_result", lambda *a, **k: "validator-result:fixture")
    agent = SimpleNamespace(
        name="Fixture validator", tools=[], output_type=DomainValidatorResultBase, instructions="", model="gpt-4o",
    )
    receipt = await streaming_tools.run_specialist_with_events(
        agent, "validate this", agent.name, max_turns=3, tool_name=tool_name, inline_chat_persistence=chat,
    )
    if chat:
        assert "Batch fixture items together." in receipt
        return

    monkeypatch.syspath_prepend(str(REPO_ROOT))
    from trace_review.backend.src.analyzers.tool_calls import ToolResultParser

    coverage = {"total_candidate_count": 4, "returned_candidate_count": 2, "candidates_truncated": True}
    enriched = _attach_saved_artifact_input_coverage_to_result(receipt, coverage)
    parsed = ToolResultParser.parse(enriched, tool_name=tool_name)
    assert parsed["parse_status"] == "full"
    assert parsed["parsed"]["saved_artifact_input_coverage"] == coverage
    assert parsed["parsed"]["json_data"] == {
        **json.loads(receipt.split("\n", 1)[1]), "saved_artifact_input_coverage": coverage,
    }
    assert "2/4 (truncated)" in parsed["summary"]


@pytest.mark.asyncio
@pytest.mark.parametrize("storage_fails", [False, True])
async def test_nested_validator_original_is_durable_before_compact_handoff(monkeypatch, storage_fails):
    from src.schemas.domain_validator import DomainValidatorResultBase
    from src.lib.domain_packs import validator_result_storage
    payload = _validator_result_payload(status="unresolved", missing_expected_fields=["results"])
    payload["explanation"] = "Complete lookup explanation β😀 " * 500
    payload["unresolved_questions"] = ["Optional supplier qualification β😀"]
    payload["lookup_attempts"] = [{"provider": "fixture", "method": "lookup", "query": {
        "evidence": {"literal": "keep exactly"},
        "nested": {"original": "kept", "evidence_record_ids": ["ev2", "ev1", "ev2"]},
    }, "outcome": "not_found"}]
    typed = DomainValidatorResultBase.model_validate(payload)
    calls = []
    def persist(original, **identity):
        calls.append((original, identity))
        if storage_fails:
            raise RuntimeError("Database unavailable")
        return "validator-result:12345678-1234-1234-1234-123456789abc"
    monkeypatch.setattr(validator_result_storage, "persist_validator_result", persist)
    monkeypatch.setattr(streaming_tools, "get_current_user_id", lambda: "authenticated-owner")
    monkeypatch.setattr(streaming_tools, "get_current_session_id", lambda: "active-session")
    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda *_: None)
    monkeypatch.setattr(streaming_tools, "_structured_specialist_finalization_required", lambda *a, **k: False)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", lambda *a, **k: _FakeRunResult(final_output=typed))
    agent = SimpleNamespace(name="Fixture validator", tools=[], output_type=DomainValidatorResultBase, instructions="", model="gpt-4o")
    run = streaming_tools.run_specialist_with_events(agent, "validate this", "Fixture validator", max_turns=3, tool_name="validate_fixture", inline_chat_persistence=False)
    if storage_fails:
        with pytest.raises(streaming_tools.SpecialistOutputError, match="could not be saved"):
            await run
    else:
        handoff = await run
        assert "validator-result:12345678-1234-1234-1234-123456789abc" in handoff
        assert len(handoff) < len(payload["explanation"])
        assert json.loads(handoff.split("\n", 1)[1])["follow_up_question_count"] == 1
    assert len(calls) == 1
    assert calls[0][0] == typed.model_dump(mode="json")
    assert calls[0][1]["user_id"] == "authenticated-owner"
    assert calls[0][1]["session_id"] == "active-session"


@pytest.mark.asyncio
@pytest.mark.parametrize("specialist_wrapper", [False, True])
async def test_inline_validator_pdf_failure_reaches_terminal_owner_without_generic_event(
    monkeypatch, _repo_package_curation_registry, specialist_wrapper,
):
    from agr_ai_curation_runtime.document_errors import DocumentReadError
    from src.lib.curation_workspace import extraction_results
    from src.lib.domain_packs import validator_dispatch
    from src.lib.openai_agents.curator_errors import classify_failure

    emitted = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)
    monkeypatch.setattr(
        extraction_results, "_get_agent_curation_metadata",
        lambda agent_key: {"adapter_key": "gene", "launchable": True},
    )
    source_error = DocumentReadError(tool_name="read_chunk")
    if specialist_wrapper:
        wrapper = streaming_tools.SpecialistOutputError(
            specialist_name="Gene Extraction", output_type_name="response",
            message="sensitive validator wrapper",
        )
    else:
        wrapper = RuntimeError("sensitive validator wrapper")
    wrapper.__cause__ = source_error

    def fail_validator(request, *, binding, runtime_context=None):
        raise wrapper

    monkeypatch.setattr(validator_dispatch, "run_package_scoped_validator_agent", fail_validator)
    with pytest.raises(type(wrapper)) as raised:
        await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            _gene_extractor_domain_output(),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner", document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope,
            specialist_name="Gene Extraction",
            tool_name="ask_gene_extractor_specialist",
        )
    assert raised.value is wrapper
    assert not any(event["type"] == "SPECIALIST_ERROR" for event in emitted)
    failure = classify_failure(raised.value)
    assert failure.category == "pdf_read_failed"
    assert failure.message == "There was an error reading the PDF. We couldn't continue the extraction."


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace_phase", ["staged", "finalized", "post_finalization_validation"])
@pytest.mark.parametrize("failure_kind", ["provider", "timeout", "cancelled"])
async def test_stream_failure_preserves_original_error_and_finalized_workspace(
    monkeypatch, workspace_phase, failure_kind,
):
    from agents.models.openai_responses import ResponsesWebSocketError
    from src.lib.openai_agents.curator_errors import classify_failure

    failure = {
        "provider": ResponsesWebSocketError({
            "type": "error", "sequence_number": 56,
            "error": {"type": "server_error", "code": "server_error",
                      "message": "PRIVATE PROVIDER DETAIL", "param": None},
        }),
        "timeout": TimeoutError("PRIVATE TIMEOUT DETAIL"),
        "cancelled": asyncio.CancelledError("user stopped"),
    }[failure_kind]
    workspaces = []
    snapshots = []
    persisted = []
    emitted = []
    runs = []

    class FailingStream:
        is_complete = False

        async def stream_events(self):
            # Draining the completed SDK run cannot replay workspace writes.
            if self.is_complete:
                return
            workspace = streaming_tools.get_active_extraction_builder_workspace()
            workspaces.append(workspace)
            workspace.upsert_candidate(candidate_id="candidate-1", staged_fields={"value": "original"})
            if workspace_phase != "staged":
                workspace.finalize(candidate_ids=["candidate-1"])
                if workspace_phase == "post_finalization_validation":
                    workspace.record_validation_failure(errors=[{"message": "validation failed"}])
            snapshots.append(copy.deepcopy(workspace.snapshot(redact_payload=False)))
            self.is_complete = True
            if False:
                yield None
            raise failure

    def run_streamed(*args, **kwargs):
        runs.append(True)
        return FailingStream()

    monkeypatch.setattr(streaming_tools, "commit_pending_prompts", lambda _: None)
    monkeypatch.setattr(streaming_tools.Runner, "run_streamed", run_streamed)
    monkeypatch.setattr(streaming_tools, "add_specialist_event", emitted.append)
    monkeypatch.setattr(streaming_tools, "persist_inline_validated_extraction_result", lambda **kw: persisted.append(kw))
    agent = SimpleNamespace(name="PDF Specialist", tools=[], output_type=None, instructions="", model="gpt-4o")
    from src.lib.openai_agents.agents import supervisor_agent

    tool = supervisor_agent._create_streaming_tool(
        agent=agent, tool_name="run_flow_specialist", tool_description="Extract",
        specialist_name=agent.name, inline_chat_persistence=False,
        propagate_errors=True,
    )
    with pytest.raises(type(failure)) as caught:
        await tool.on_invoke_tool(
            tool_context(tool.name, run_config=None),
            json.dumps({"query": "extract"}),
        )
    assert caught.value is failure
    (workspace,) = workspaces
    if workspace_phase == "staged":
        assert workspace.state == ("cancelled" if failure_kind == "cancelled" else "aborted")
        assert workspace.finalization is None
    else:
        assert workspace.snapshot(redact_payload=False) == snapshots[0]
        assert workspace.finalization is not None
    assert len(runs) == 1
    assert persisted == []
    assert not any(event["type"] in {"FILE_READY", "SPECIALIST_RESULT"} for event in emitted)
    if failure_kind == "provider":
        outcome = classify_failure(caught.value)
        assert outcome.category == "provider_unavailable"
        assert "did not finish" in outcome.message


@pytest.mark.asyncio
@pytest.mark.parametrize("profile_mapped", [False, True])
async def test_ai9_trace_derived_decisions_cross_actual_finalizer(profile_mapped, _repo_package_curation_registry):
    """Rebind real sanitized lookup/decisions; no model or scientific oracle is run."""
    from pathlib import Path
    from agents import function_tool
    from agents.tool_context import ToolContext
    from src.lib.domain_packs.compact_runtime import runtime_for_schema
    from src.lib.domain_packs import validator_dispatch as dispatch
    from src.schemas.domain_validator import DomainValidationRequest

    fixture = json.loads((Path(__file__).parents[3] / "fixtures" / "ai9_compact_finalization.json").read_text())
    request = DomainValidationRequest(request_id="ai9-fixture", validator_binding_id="allele_mention_reference_validation",
        validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
        target={"domain_pack_id": "agr.alliance.allele", "object_id": "allele-mention-3"},
        selected_inputs={"mention": "Ai9", "taxon": "NCBITaxon:10090"},
        expected_result_fields={"curie": "allele.curie", "symbol": "allele.symbol", "taxon": "allele.taxon"})
    schema = _package_schema("AlleleResultEnvelope")
    runtime = runtime_for_schema([request], result_schema=schema,
        profile_request_ids=(request.request_id,) if profile_mapped else ())

    @function_tool
    def agr_curation_query(method: str, allele_symbol: str, data_provider: str, discovery_limit: int, limit: int) -> dict:
        return fixture["lookup_output"]

    tool = runtime.wrap_lookup_tool(agr_curation_query)
    args = json.dumps(fixture["lookup_input"])
    output = json.loads(await tool.on_invoke_tool(ToolContext(context=None, tool_name=tool.name,
        tool_call_id="trace-derived-search", tool_arguments=args), args))
    refs = [v["record_ref"] for v in output["validator_record_refs"]]
    assert len(refs) == 13

    def rebind(value):
        if isinstance(value, dict):
            return {k: refs[v] if k == "record_ref" else rebind(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebind(v) for v in value]
        return value

    state = dispatch._ValidatorFinalizationState()
    finalizer = dispatch._build_finalize_validator_result_tool(request, finalization_state=state,
        function_tool_factory=function_tool, result_schema=schema, profile_mapped=profile_mapped,
        compact_runtime=runtime)

    async def submit(name):
        args = json.dumps({"result": rebind(fixture["decisions"][name])})
        return await finalizer.on_invoke_tool(ToolContext(context=None, tool_name=finalizer.name,
            tool_call_id=name, tool_arguments=args), args)

    assert (await submit("resolved"))["status"] == "accepted"
    result = state.accepted_result
    assert result.status == "resolved" and result.is_complete
    assert result.resolved_values["curie"] == "MGI:3809523"
    assert result.lookup_attempts[0].outcome == "ambiguous"
    assert result.lookup_attempts[0].result_count == 13
    assert result.explanation == fixture["decisions"]["resolved"]["explanation"]
    wrong = await submit("wrong_full_format")
    assert wrong["status"] == "rejected"
    assert "Extra inputs are not permitted" in wrong["message"]
    assert "Permitted decision fields" in " ".join(wrong["repair_instructions"])
    assert (await submit("resolved"))["status"] == "accepted"
    assert (await submit("unresolved"))["status"] == "accepted"
    assert state.accepted_result.status == "unresolved"
    assert state.accepted_result.unresolved_questions == fixture["decisions"]["unresolved"]["unresolved_questions"]


def test_generic_finalizer_does_not_require_ceremonial_lookup_for_judgment(_repo_package_curation_registry):
    payload = _validator_result_payload(status="resolved", expected_fields=[], resolved_values={}, lookup_attempts=[])
    errors, _ = streaming_tools._lookup_provenance_finalization_errors(payload,
        output_type_name="ScientificAssessment", finalization_config=_finalization_config("ask_allele_validation_specialist"),
        tool_calls=[])
    assert errors == []


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome,label,severity", [
    ("empty", "No initial validator requests", "success"),
    ("requests", "Initial validation checks finished", "success"),
    ("stopped", "Initial validation paused; supervisor review remains pending", "warning"),
    ("error", "Initial validation failed", "error"),
    ("cancel", "Initial validation stopped", "warning"),
])
async def test_chat_initial_validation_reports_exact_outcome(monkeypatch, outcome, label, severity):
    from src.lib.curation_workspace import extraction_results
    from src.lib.validation_review.chat import ACTIVE_CHAT_REVIEW
    from src.lib.validation_review.stops import ReviewInterrupted

    events = []
    monkeypatch.setattr(streaming_tools, "add_specialist_event", events.append)
    monkeypatch.setattr(extraction_results, "_get_agent_curation_metadata",
                        lambda _: {"adapter_key": "gene", "launchable": True})
    envelope = SimpleNamespace(metadata={}, domain_pack_id="gene", extracted_objects=[])
    monkeypatch.setattr(domain_envelope_normalization, "domain_envelope_from_extraction_result",
                        lambda *a, **kw: envelope)
    monkeypatch.setattr(adapter_registry, "resolve_curation_domain_pack_by_id", lambda _: object())
    failure = RuntimeError("private failure") if outcome == "error" else ReviewInterrupted("stop")
    async def receive(*a, event_emitter, **kw):
        if outcome in {"error", "cancel"}:
            raise failure
        event_emitter({"event": "initial_validation_complete",
                       "status": "stopped" if outcome == "stopped" else "complete",
                       "request_count": 2 if outcome == "requests" else 0})
        return "retained source"
    token = ACTIVE_CHAT_REVIEW.set(SimpleNamespace(receive=receive))
    async def dispatch():
        return await streaming_tools._dispatch_domain_envelope_validators_for_chat(
            json.dumps({"summary": "source", "curatable_objects": [{"object_type": "gene_mention_evidence"}], "metadata": {}, "run_summary": {"candidate_count": 1}}),
            history_scope_id="unit-run", producer_id="unit-invocation",
            runtime_context=ValidatorRuntimeContext(user_id="unit-owner",
                document_id="00000000-0000-0000-0000-000000000001", authenticated_groups=None),
            expected_output_type=GeneExtractionResultEnvelope, specialist_name="Gene Extraction",
            tool_name="ask_gene_extractor_specialist")
    try:
        if outcome in {"error", "cancel"}:
            expected_error = streaming_tools.SpecialistOutputError if outcome == "error" else type(failure)
            with pytest.raises(expected_error) as exc:
                await dispatch()
            assert (exc.value.__cause__ if outcome == "error" else exc.value) is failure
        else:
            assert await dispatch() == "retained source"
    finally:
        ACTIVE_CHAT_REVIEW.reset(token)
    boundaries = [e for e in events if e["type"] in {"TOOL_START", "TOOL_COMPLETE"}]
    assert [e["type"] for e in boundaries] == ["TOOL_START", "TOOL_COMPLETE"]
    assert boundaries[-1]["details"]["friendlyName"] == "Gene Extraction: " + label
    assert boundaries[-1]["details"]["severity"] == severity
    assert "paused or finished" not in str(events)
    assert "private failure" not in str(boundaries)
