"""Prove TraceReview consumes bounded outputs as serialized by the installed SDK."""

import importlib
import json
from pathlib import Path

import pytest
from agents.items import ItemHelpers

from agr_ai_curation_runtime.tool_result_bounds import detail_chunk


@pytest.mark.parametrize("surface", ["builder", "groq", "captured_write"])
def test_sdk_bounded_details_survive_trace_analysis(monkeypatch, surface):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5]))
    monkeypatch.syspath_prepend(str(
        Path(__file__).resolve().parents[5] / "packages/alliance/python/src"
    ))
    from agr_ai_curation_alliance.tools.agr_curation import AgrQueryResult

    analyzer = importlib.import_module(
        "trace_review.backend.src.analyzers.tool_calls"
    ).ToolCallAnalyzer
    content = ('Ω 表达 😀 O\'Brien "quoted" \\ path\n status=\'error\' data={} ' * 500)
    cursor = None
    chunks = []
    while True:
        page = detail_chunk(
            {"candidate": content}, path="candidate", cursor=cursor,
            extra={"result_ref": "opaque-ref", "page": {"next_cursor": None}},
        )
        if surface == "builder":
            output = AgrQueryResult(status="ok", data=page, count=1, lookup_status="success")
            # The model text is compact JSON of the set fields; TraceReview reads it whole.
            expected = {"json_data": {"status": "ok", "data": page, "count": 1, "lookup_status": "success"}}
        else:
            output = page
            expected = {"json_data": page}
        raw = ItemHelpers._convert_tool_output(output)
        observations = [{
            "id": "gen-1", "type": "GENERATION", "name": "OpenAI-generation",
            "input": [
                {"type": "function_call", "call_id": "call-1", "name": surface,
                 "arguments": json.dumps({"detail_cursor": cursor})},
                {"type": "function_call_output", "call_id": "call-1", "output": raw},
            ], "output": {},
        }]
        result = analyzer.extract_tool_calls(observations)["tool_calls"][0]["tool_result"]
        assert result["raw"] == raw
        assert result["parse_status"] == "full"
        assert result["parsed"] == expected
        detail = page["detail"]
        chunks.append(detail["content"])
        cursor = detail["next_cursor"]
        if detail["complete"]:
            break
    assert len(chunks) == 1
    assert "".join(chunks) == content


def test_export_detail_json_survives_trace_review(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5]))
    analyzer = importlib.import_module('trace_review.backend.src.analyzers.tool_calls').ToolCallAnalyzer
    payload = {'status': 'ok', 'file_id': 'file-reference', 'diagnostics_sha256': 'a' * 64,
               'offset': 0, 'text': '{"warnings":["Ω evidence association"]}', 'next_offset': None}
    raw = json.dumps(payload, ensure_ascii=False)
    observations = [{'id': 'gen', 'type': 'GENERATION', 'name': 'OpenAI-generation',
        'input': [{'type': 'function_call', 'call_id': 'read', 'name': 'read_export_details', 'arguments': '{}'},
                  {'type': 'function_call_output', 'call_id': 'read', 'output': raw}], 'output': {}}]
    result = analyzer.extract_tool_calls(observations)['tool_calls'][0]['tool_result']
    assert result['parse_status'] == 'full'
    assert result['parsed'] == {'json_data': payload}


def test_terminal_flow_call_keeps_its_result_without_another_generation(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5]))
    analyzer = importlib.import_module("trace_review.backend.src.analyzers.tool_calls").ToolCallAnalyzer
    call = {"type": "function_call", "name": "ask_export", "arguments": '{"query":"export"}',
            "call_id": "last-step"}
    receipt = {"status": "ok", "status_code": 201, "saved_file": True}
    observations = [
        {"id": "gen", "type": "GENERATION", "model": "supervisor-model",
         "startTime": "2026-01-01T00:00:00Z", "endTime": "2026-01-01T00:00:01Z",
         "output": {"object": "response", "output": [call]}},
        {"id": "step", "type": "TOOL", "name": call["name"],
         "startTime": "2026-01-01T00:00:01Z", "endTime": "2026-01-01T00:00:09Z",
         "metadata": {"tool_call_id": call["call_id"]}, "output": receipt},
    ]
    calls = analyzer.extract_tool_calls(observations)["tool_calls"]
    [terminal] = calls
    assert terminal["call_id"] == "last-step"
    assert terminal["name"] == call["name"]
    assert terminal["input"] == {"query": "export"}
    assert terminal["model"] == "supervisor-model"
    assert terminal["id"] == "step"
    assert terminal["time"] == "2026-01-01T00:00:01Z"
    assert terminal["duration"] == "8.00s"
    assert terminal["status"] == "ok"
    assert terminal["status_code"] == 201
    assert terminal["output"] == receipt
    assert terminal["tool_result"]["parsed"] == {"json_data": receipt}


def test_nested_formatter_save_counted_once_without_span_call_id(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5]))
    analyzer = importlib.import_module("trace_review.backend.src.analyzers.tool_calls").ToolCallAnalyzer
    save = {"type": "function_call", "name": "finalize_and_save", "arguments": "{}", "call_id": "save"}
    step = {"type": "function_call", "name": "ask_export", "arguments": "{}", "call_id": "export"}
    receipt = {"status": "ok", "saved_file": True}
    observations = [
        {"id": "supervisor", "type": "GENERATION", "output": {"object": "response", "output": [step]}},
        {"id": "step-span", "type": "TOOL", "name": step["name"],
         "metadata": {"tool_call_id": step["call_id"]}, "output": receipt},
        {"id": "formatter", "type": "GENERATION", "parentObservationId": "step-span",
         "output": {"object": "response", "output": [save]}},
        {"id": "save-span", "type": "TOOL", "parentObservationId": "formatter",
         "name": save["name"], "output": receipt},
    ]
    calls = analyzer.extract_tool_calls(observations)["tool_calls"]
    assert sorted(call["id"] for call in calls) == ["save-span", "step-span"]
    [execution] = [call for call in calls if call["name"] == save["name"]]
    assert execution["output"] == receipt
