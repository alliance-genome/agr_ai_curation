"""Unit tests for openai_agents output guardrail helpers."""

import importlib.util
from types import SimpleNamespace

import pytest
from agents import Agent

from src.lib.openai_agents import guardrails


def test_guardrails_module_constructs_no_sdk_agents_at_import(monkeypatch):
    assert not any(isinstance(value, Agent) for value in vars(guardrails).values())

    def _fail_agent_init(*_args, **_kwargs):
        raise AssertionError("Importing guardrails.py must not construct SDK Agent objects")

    monkeypatch.setattr(Agent, "__init__", _fail_agent_init)

    spec = importlib.util.spec_from_file_location(
        "src.lib.openai_agents._guardrails_import_probe",
        guardrails.__file__,
    )
    assert spec is not None and spec.loader is not None
    probe_module = importlib.util.module_from_spec(spec)
    probe_module.__package__ = "src.lib.openai_agents"
    spec.loader.exec_module(probe_module)

    assert not any(isinstance(value, Agent) for value in vars(probe_module).values())


def test_contains_negative_claim_matches_expected_phrases():
    assert guardrails._contains_negative_claim("This gene was not found in the document.") is True
    assert guardrails._contains_negative_claim("Found strong evidence in section 4.") is False


def test_enforce_uncited_negative_guardrail_requires_search_tool():
    answer = SimpleNamespace(answer="No results found for this query.")
    message = guardrails.enforce_uncited_negative_guardrail(answer, tools_called=["read_section"])

    assert message is not None
    assert "without using a search tool" in message


def test_enforce_uncited_negative_guardrail_allows_negative_with_search_tool():
    answer = SimpleNamespace(answer="No relevant evidence was found.")
    message = guardrails.enforce_uncited_negative_guardrail(
        answer,
        tools_called=["search_document", "read_section"],
    )
    assert message is None


def test_enforce_uncited_negative_guardrail_skips_positive_answers():
    answer = SimpleNamespace(answer="The paper reports expression in neurons.")
    message = guardrails.enforce_uncited_negative_guardrail(answer, tools_called=[])
    assert message is None


def test_tool_call_tracker_records_and_resets_calls():
    tracker = guardrails.ToolCallTracker()
    assert tracker.has_tool_calls() is False
    assert tracker.get_call_count() == 0

    tracker.record_call("search_document")
    tracker.record_call("read_section")

    assert tracker.has_tool_calls() is True
    assert tracker.get_call_count() == 2
    assert tracker.get_tool_names() == ["search_document", "read_section"]

    tracker.reset()
    assert tracker.has_tool_calls() is False
    assert tracker.get_call_count() == 0
    assert tracker.get_tool_names() == []


@pytest.mark.asyncio
async def test_tool_required_output_guardrail_enforces_minimum_calls():
    tracker = guardrails.ToolCallTracker()
    output_guardrail = guardrails.create_tool_required_output_guardrail(tracker, minimum_calls=1)

    blocked = await output_guardrail.guardrail_function(
        ctx=SimpleNamespace(context={}),
        agent=SimpleNamespace(name="tool-agent"),
        output=SimpleNamespace(answer="response"),
    )
    assert blocked.tripwire_triggered is True
    assert blocked.output_info["calls_made"] == 0

    tracker.record_call("search_document")

    allowed = await output_guardrail.guardrail_function(
        ctx=SimpleNamespace(context={}),
        agent=SimpleNamespace(name="tool-agent"),
        output=SimpleNamespace(answer="response"),
    )
    assert allowed.tripwire_triggered is False
    assert allowed.output_info["calls_made"] == 1
    assert allowed.output_info["tools_called"] == ["search_document"]
