from types import SimpleNamespace as NS
from unittest.mock import Mock
from uuid import uuid4

import pytest

from src.lib.benchmarks import flow_model_defaults as module
from src.lib.benchmarks.execution_context import BenchmarkCuratorContext
from src.lib.benchmarks.flow_stages import BenchmarkFlowStage
from tests.unit.lib.benchmarks.test_source_revisions import source_receipt


@pytest.fixture
def configured(monkeypatch):
    monkeypatch.setattr(module, "list_agents_visible_to_user", lambda *args, **kwargs: [
        NS(agent_key="system", model_id="model-a", model_reasoning="low"),
    ])
    monkeypatch.setattr(module, "list_models", lambda: [
        NS(model_id=model, supports_reasoning=True) for model in ("model-a", "model-b")
    ])
    monkeypatch.setattr(module, "get_agent_config", lambda name: NS(model="model-a", reasoning="low"))
    monkeypatch.setattr(module, "resolve_model_provider", lambda model: "fixture")
    return BenchmarkCuratorContext(subject="curator", auth_provider="oidc", db_user_id=42, active_groups=("group-a",))


def test_custom_stage_defaults_use_each_pinned_revision_and_report_coupling(configured, monkeypatch):
    first = source_receipt()
    second = first.model_copy(update={"agent_revision_id": uuid4(), "revision": 2})
    loader = Mock(side_effect=[(NS(), NS(model_id="model-a", model_reasoning="low")),
                             (NS(), NS(model_id="model-b", model_reasoning="high"))])
    monkeypatch.setattr(module, "get_execution_revision", loader)
    slot = f"agent:{first.agent_key}"
    stages = tuple(BenchmarkFlowStage(
        stage_id=str(index), node_id=str(index), title="Extractor", role="extraction",
        route_slot=slot, agent_id=receipt.agent_key, execution_receipt=receipt,
    ) for index, receipt in enumerate((first, second)))
    result, conflicts = module.stage_model_defaults(Mock(), configured, stages)
    assert [stage.default_route.model for stage in result] == ["model-a", "model-b"]
    assert conflicts == (slot,)
    assert [call.args[2] for call in loader.call_args_list] == [first.agent_revision_id, second.agent_revision_id]
    assert all(call.kwargs == {"active_group_ids": ["group-a"]} for call in loader.call_args_list)


def test_deterministic_step_has_no_model_default(configured):
    stage = BenchmarkFlowStage(stage_id="check", node_id="node", title="Check", role="validation", route_slot=None)
    result, conflicts = module.stage_model_defaults(Mock(), configured, (stage,))
    assert result == (stage,) and conflicts == ()


def test_hidden_system_agent_is_not_given_a_default(configured):
    stage = BenchmarkFlowStage(stage_id="hidden", node_id="node", title="Hidden", role="other", route_slot="agent:hidden", agent_id="hidden")
    with pytest.raises(ValueError, match="unavailable"):
        module.stage_model_defaults(Mock(), configured, (stage,))


def test_stage_defaults_apply_catalog_reasoning_map_and_refuse_unmapped_efforts(
    configured, monkeypatch, tmp_path, request,
):
    from src.lib.config import models_loader
    from src.lib.openai_agents.config import UnsupportedReasoningEffortError, resolve_model_provider

    catalog_path = tmp_path / "models.yaml"
    catalog_path.write_text(
        "models:\n"
        "  - model_id: sol-2\n"
        "    provider: openai\n"
        "    replaces: [sol-1]\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, medium, high]\n"
        "    reasoning_map:\n"
        "      xhigh: high\n"
        "  - model_id: plain-2\n"
        "    provider: openai\n"
        "    replaces: [plain-1]\n"
        "    supports_reasoning: false\n",
        encoding="utf-8",
    )
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(catalog_path, packages_dir=tmp_path / "no-packages", force_reload=True)
    monkeypatch.setattr(module, "list_models", models_loader.list_models)
    monkeypatch.setattr(module, "resolve_model_provider", resolve_model_provider)
    monkeypatch.setattr(module, "get_agent_config", lambda name: NS(model="sol-1", reasoning="xhigh"))
    monkeypatch.setattr(module, "list_agents_visible_to_user", lambda *args, **kwargs: [
        NS(agent_key="system", model_id="sol-1", model_reasoning="XHigh"),
        NS(agent_key="plain_sys", model_id="plain-1", model_reasoning="high"),
    ])

    first = source_receipt()
    second = first.model_copy(update={"agent_revision_id": uuid4(), "revision": 2})
    monkeypatch.setattr(module, "get_execution_revision", Mock(side_effect=[
        (NS(), NS(model_id="sol-1", model_reasoning="xhigh")),
        (NS(), NS(model_id="sol-2", model_reasoning="high")),
    ]))
    slot = f"agent:{first.agent_key}"
    stages = (
        BenchmarkFlowStage(stage_id="sup", node_id="sup", title="Supervisor", role="supervisor", route_slot="supervisor"),
        BenchmarkFlowStage(
            stage_id="sys", node_id="sys", title="System", role="extraction",
            route_slot="agent:system", agent_id="system",
        ),
        BenchmarkFlowStage(
            stage_id="plain", node_id="plain", title="Plain", role="other",
            route_slot="agent:plain_sys", agent_id="plain_sys",
        ),
        BenchmarkFlowStage(
            stage_id="c1", node_id="c1", title="Custom 1", role="extraction",
            route_slot=slot, agent_id=first.agent_key, execution_receipt=first,
        ),
        BenchmarkFlowStage(
            stage_id="c2", node_id="c2", title="Custom 2", role="extraction",
            route_slot=slot, agent_id=second.agent_key, execution_receipt=second,
        ),
    )

    result, conflicts = module.stage_model_defaults(Mock(), configured, stages)
    routes = {stage.stage_id: stage.default_route for stage in result}
    for stage_id in ("sup", "sys", "c1", "c2"):
        route = routes[stage_id]
        assert route is not None
        assert route.provider == "openai"
        assert route.model == "sol-2"
        assert route.reasoning_effort == "high"
    plain_route = routes["plain"]
    assert plain_route is not None
    assert plain_route.model == "plain-2"
    assert plain_route.reasoning_effort is None
    assert conflicts == ()

    # An unoffered saved effort with no reviewed reasoning_map entry is refused.
    monkeypatch.setattr(module, "list_agents_visible_to_user", lambda *args, **kwargs: [
        NS(agent_key="system", model_id="sol-1", model_reasoning="minimal"),
    ])
    with pytest.raises(UnsupportedReasoningEffortError, match="'minimal' is not offered by model 'sol-2'"):
        module.stage_model_defaults(Mock(), configured, (stages[1],))
