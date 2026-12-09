"""Fixed output plans use the existing validated saver without a formatter run."""

from tests.sdk_tool_context_support import tool_context
import json
from types import SimpleNamespace

import pytest

from tests.reviewed_output_unit_support import (
    build_reviewed_output_bundle as build_flow_output_artifact_bundle,
    reviewed_output_reader as reviewed_output_reader,
)


from src.lib.context import get_current_flow_output_attachment
from src.lib.flows import executor
from src.lib.openai_agents.tools import output_formatter_tools
from src.lib.openai_agents.tools.output_formatter_tools import build_output_formatter_tools
from .test_profile_projection import profile_step, _selected_plan  # noqa: F401

pytestmark = pytest.mark.usefixtures("reviewed_output_reader")


@pytest.mark.asyncio
@pytest.mark.parametrize("format", ["csv", "tsv", "json"])
@pytest.mark.parametrize("empty", [False, True])
@pytest.mark.parametrize("save_failure", [False, True])
@pytest.mark.parametrize("custom", [False, True])
async def test_direct_export_reuses_validation_and_saver(monkeypatch, profile_step, format, empty, save_failure, custom):  # noqa: F811 - pytest injects the imported shared fixture
    monkeypatch.setenv("FLOW_SELECTED_FIELDS_DIRECT_EXPORT", "true")
    step, _, profile = profile_step
    step["node_id"] = "stocks"
    if empty:
        step["candidate"]["payload_json"]["curatable_objects"] = []
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Stock", profile_resolver=lambda _: profile)
    plan = _selected_plan(bundle, format)
    saved = []
    expected_agent_id = "custom_exporter" if custom else f"{format}_formatter"

    async def save(output_format, projection, descriptor, agent_id):
        saved.append((output_format, projection, descriptor, agent_id, get_current_flow_output_attachment()))
        if save_failure:
            raise RuntimeError("Storage unavailable")
        return {"file_id": "saved", "download_url": "/api/files/saved/download"}

    def get_agent(agent_id, **kwargs):
        assert agent_id == expected_agent_id
        assert kwargs["authenticated_groups"] == ["TEAM"]
        assert kwargs["formatter_projection_plan"] == plan.model_dump(mode="json")
        return SimpleNamespace(tools=build_output_formatter_tools(
            bundle=bundle, output_format=format, formatter_agent_id=agent_id,
            configured_plan=kwargs["formatter_projection_plan"], save_projected_output=save,
        ))

    monkeypatch.setattr(executor, "get_agent_by_id", get_agent)
    monkeypatch.setattr(executor, "_build_terminal_flow_artifact_bundle", lambda **_: bundle)
    monkeypatch.setattr(executor, "_create_streaming_tool", lambda **_: pytest.fail("Formatter model must not run"))
    before = get_current_flow_output_attachment()
    tool = executor._make_flow_runtime_formatter_tool(
        agent_id=expected_agent_id, agent_name="Export", output_format=format,
        tool_name="export", tool_description="Export saved fields", specialist_name="Export",
        base_context={"authenticated_groups": ["TEAM"]}, step_instruction_prefix="",
        completed_steps=[step], flow_name="Stock", flow_run_id="run-1", document_id="doc-1",
        node_data={"export_execution_mode": "direct", "projection_plan": plan.model_dump(mode="json")}, source_node_ids=["stocks"],
    )
    reports = []
    monkeypatch.setattr(
        output_formatter_tools, "report_payload_contract_violation",
        lambda violation, **kwargs: reports.append((violation, kwargs)),
    )
    if save_failure:
        # One reported failure fails the branch with its reason; nothing is re-raised.
        result = json.loads(await tool.on_invoke_tool(tool_context("export", run_config=None), json.dumps({"query": "Export"})))
        assert result["status"] == "failed"
        assert result["code"] == "save_failed"
        assert "Storage unavailable" in executor._flow_formatter_failure_reason({"output": json.dumps(result)})
        assert executor._formatter_failure_reported(json.dumps(result))
        assert len(reports) == 1
        assert reports[0][0].category == "output_delivery_failure"
    else:
        result = json.loads(await tool.on_invoke_tool(tool_context("export", run_config=None), json.dumps({"query": "Export"})))
        assert result["status"] == "ok"
        assert result["download_url"] == "/api/files/saved/download"
    assert len(saved) == 1
    assert saved[0][0] == format
    assert saved[0][3] == expected_agent_id
    assert [column.key for column in saved[0][1].columns] == [column.key for column in plan.columns]
    assert saved[0][1].total_count == (0 if empty else 1)
    if not empty:
        if format == "json":
            assert saved[0][1].rows[0]["stocks sources"] == [
                {"name": "A", "identifier": "A:1"}, {"name": "B"}, {"identifier": "C:3"},
            ]
        else:
            # CSV/TSV cells hold display text for structured values, never JSON.
            assert saved[0][1].rows[0]["stocks sources"] == "A (A:1) | B | C:3"
    assert saved[0][4]["source_keys"] == [a.source_key for a in bundle.artifacts if a.source_key]
    assert get_current_flow_output_attachment() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,enabled,expected", [(None, True, "ai"), ("ai", True, "ai"), ("direct", False, "unavailable"), ("direct", True, "requires")])
async def test_explicit_mode_controls_prompt_bypass(monkeypatch, profile_step, mode, enabled, expected):  # noqa: F811
    monkeypatch.setenv("FLOW_SELECTED_FIELDS_DIRECT_EXPORT", str(enabled).lower())
    step, _, profile = profile_step
    bundle = build_flow_output_artifact_bundle(completed_steps=[step], flow_name="Stock", profile_resolver=lambda _: profile)
    monkeypatch.setattr(executor, "_build_terminal_flow_artifact_bundle", lambda **_: bundle)
    monkeypatch.setattr(executor, "get_agent_by_id", lambda *a, **kw: SimpleNamespace(tools=[]))
    async def invoke(*args):
        return "AI instructions executed"
    monkeypatch.setattr(executor, "_create_streaming_tool", lambda **_: SimpleNamespace(on_invoke_tool=invoke))
    data = {"custom_instructions": "Combine stocks by supplier"}
    if mode is not None:
        data["export_execution_mode"] = mode
    tool = executor._make_flow_runtime_formatter_tool(
        agent_id="csv_formatter", agent_name="Export", output_format="csv",
        tool_name="export", tool_description="Export", specialist_name="Export",
        base_context={}, step_instruction_prefix=data["custom_instructions"], completed_steps=[step],
        flow_name="Stock", flow_run_id="run", document_id="doc", node_data=data,
    )
    if expected == "ai":
        assert await tool.on_invoke_tool(tool_context("export", run_config=None), '{"query":"Export"}') == "AI instructions executed"
    else:
        with pytest.raises(ValueError, match=expected):
            await tool.on_invoke_tool(tool_context("export", run_config=None), '{"query":"Export"}')
    assert data["custom_instructions"] == "Combine stocks by supplier"
