from types import SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from src.lib.benchmarks import dependencies as deps
from src.lib.benchmarks import runtime
from tests.unit.lib.benchmarks.test_runtime import _resolved_cell


@pytest.fixture
def configured(monkeypatch):
    from src.lib.benchmarks.system_snapshot import FrozenSystemAgent
    from tests.unit.lib.benchmarks.test_system_snapshot import bundle
    settings = {"benchmark_environment_id": "synthetic", "max_turns": 12}
    monkeypatch.setattr(deps, "execution_settings", lambda: dict(settings))
    registry = Mock(return_value="sha256:" + "a" * 64)
    pack = Mock(return_value="sha256:" + "b" * 64)
    monkeypatch.setattr(deps, "runtime_catalog_digest", registry)
    monkeypatch.setattr(deps, "domain_pack_digest", pack)
    system = FrozenSystemAgent(
        agent_key="extractor", model_id="model-a", model_temperature=0.2, model_reasoning=None,
        tool_ids=(), group_tool_policy={}, output_schema_key=None,
        prompt_layer_manifest=bundle().to_manifest(), curation_metadata={"domain_pack_id": "fixture"},
    )
    target = NS(system_agent_snapshots={"extractor": system},
                source_execution_receipts={})
    snapshot = deps.capture_dependencies(Mock(), NS(db_user_id=7, active_groups=()), target)
    return NS(settings=settings, registry=registry, pack=pack, snapshot=snapshot)


def test_dependency_snapshot_is_detached_and_honest_about_uncontrolled_inputs(configured):
    snapshot = configured.snapshot
    assert deps.BenchmarkDependencies.model_validate_json(snapshot.model_dump_json()) == snapshot
    assert snapshot.planned_cell_order == "case_configuration_repetition"
    assert snapshot.randomized is False
    assert snapshot.external_data == "live_not_snapshotted"
    assert snapshot.provider_revision == "not_pinned"
    assert snapshot.tool_implementation == "deployment_owned_not_snapshotted"
    deps.require_current_dependencies(snapshot)
    configured.settings["max_turns"] = 99
    assert snapshot.execution_settings["max_turns"] == 12
    with pytest.raises(TypeError):
        snapshot.execution_settings["max_turns"] = 99


@pytest.mark.parametrize("change", ["settings", "registry", "domain"])
@pytest.mark.parametrize("kind", ["agent", "flow"])
@pytest.mark.asyncio
async def test_dependency_drift_stops_before_runtime_or_provider_construction(configured, monkeypatch, change, kind):
    if change == "settings":
        configured.settings["max_turns"] = 13
    elif change == "registry":
        configured.registry.return_value = "sha256:" + "c" * 64
    else:
        configured.pack.return_value = "sha256:" + "d" * 64
    construct = Mock(side_effect=AssertionError("No provider construction after dependency drift"))
    flow = Mock(side_effect=AssertionError("No flow after dependency drift"))
    monkeypatch.setattr(runtime, "get_agent_by_id", construct)
    monkeypatch.setattr(runtime, "execute_flow", flow)
    cell = _resolved_cell(kind, "extractor", {}).model_copy(update={"dependencies": configured.snapshot})
    execute = runtime.execute_resolved_agent_cell if kind == "agent" else runtime.execute_resolved_flow_cell
    with pytest.raises(ValueError, match="dependencies changed"):
        await execute(cell, {}, "run")
    construct.assert_not_called()
    flow.assert_not_called()


def test_registry_identity_uses_named_metadata_without_constructing_tools(monkeypatch):
    from src.lib.agent_studio import catalog_service

    metadata = {"version": "1", "exports": ["fixture"]}
    package = NS(package_id="fixture", manifest=NS(model_dump=lambda **kw: dict(metadata)))
    binding = NS(tool_id="lookup", binding_kind=NS(value="function"), import_path="fixture:lookup",
                 import_attribute_kind="callable", required_context=(), metadata={}, provider_adapters={},
                 source=NS(package_id="fixture", package_version="1"))
    registry = NS(package_registry=NS(runtime_version="1", loaded_packages=[package]), bindings=[binding])
    monkeypatch.setattr(catalog_service, "_load_package_tool_registry", lambda: registry)
    construct = Mock(side_effect=AssertionError("Do not instantiate tools to fingerprint metadata"))
    monkeypatch.setattr(catalog_service, "_instantiate_package_tool", construct)
    original = deps.runtime_catalog_digest()
    metadata["version"] = "2"
    assert deps.runtime_catalog_digest() != original
    metadata["version"] = "1"
    binding.import_path = "fixture:replacement"
    assert deps.runtime_catalog_digest() != original
    construct.assert_not_called()


def test_only_explicit_nonsecret_settings_are_recorded(monkeypatch):
    monkeypatch.setenv("BENCHMARK_ENVIRONMENT_ID", "test")
    monkeypatch.setenv("OPENAI_API_KEY", "SECRET_MUST_NOT_APPEAR")
    monkeypatch.setenv("AGENT_MAX_TURNS", "17")
    settings = deps.execution_settings()
    assert "SECRET_MUST_NOT_APPEAR" not in str(settings)
    assert settings["max_turns"] == 17
    assert settings["benchmark_environment_id"] == "test"


def test_historical_plans_do_not_get_invented_dependencies(monkeypatch):
    monkeypatch.setattr(deps, "runtime_catalog_digest", Mock(side_effect=AssertionError("no backfill")))
    deps.require_current_dependencies(None)
    assert "dependencies" not in _resolved_cell("agent", "extractor", {}).model_dump(mode="json")


def _resolve_with_dependencies(snapshot):
    from src.lib.benchmarks.suites import resolve_suite, validate_suite
    from tests.unit.lib.benchmarks.test_suites import _catalog, _payload

    catalog = _catalog()
    suite = validate_suite(_payload())
    targets = tuple(target.model_copy(update={"dependencies": snapshot}) for target in catalog.targets)
    return resolve_suite(suite, catalog.model_copy(update={"targets": targets}),
                         max_cases=100, max_configurations=100, max_repetitions=100, max_cells=10000)


def test_dependency_changes_change_frozen_cell_and_plan_identity(configured):
    from src.lib.benchmarks.models import ResolvedBenchmarkPlan

    first = _resolve_with_dependencies(configured.snapshot)
    changed = configured.snapshot.model_copy(update={"runtime_catalog_digest": "sha256:" + "e" * 64})
    second = _resolve_with_dependencies(changed)
    assert first.suite_digest == second.suite_digest
    assert first.catalog_digest != second.catalog_digest
    assert first.cells[0].cell_id != second.cells[0].cell_id
    assert first.plan_digest != second.plan_digest
    assert first.cells[0].dependencies == configured.snapshot
    assert ResolvedBenchmarkPlan.model_validate_json(first.model_dump_json()) == first


@pytest.mark.parametrize("setting,initial,changed", [
    ("benchmark_max_invocations_per_cell", 12, 3),
    ("extraction_fanout_min_items", 0, 10),
    ("extraction_fanout_items_per_writer", 5, 3),
    ("extraction_fanout_max_writers", 8, 4),
    ("extraction_fanout_max_plan_reminders", 1, 0),
    ("extraction_fanout_max_finalize_corrections", 1, 2),
    ("extraction_fanout_writer_reruns", 1, 2),
    ("extraction_fanout_writer_store_responses", False, True),
])
@pytest.mark.asyncio
async def test_execution_setting_drift_blocks_dispatch_and_changes_prepared_identity(
    monkeypatch, tmp_path, request, setting, initial, changed,
):
    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    monkeypatch.setattr(deps, "runtime_catalog_digest", lambda: "sha256:" + "a" * 64)
    dispatch = Mock()
    monkeypatch.setattr(runtime, "execute_flow", dispatch)
    curator = NS(db_user_id=7, active_groups=())
    target = NS(system_agent_snapshots={}, source_execution_receipts={})

    monkeypatch.setenv(setting.upper(), str(initial).lower())
    original = deps.capture_dependencies(Mock(), curator, target)
    first = _resolve_with_dependencies(original)
    deps.require_current_dependencies(original)

    monkeypatch.setenv(setting.upper(), str(changed).lower())
    with pytest.raises(ValueError, match="dependencies changed; prepare a new experiment revision"):
        await runtime.execute_resolved_flow_cell(first.cells[0], {}, "run")
    dispatch.assert_not_called()

    updated = deps.capture_dependencies(Mock(), curator, target)
    second = _resolve_with_dependencies(updated)
    assert original.execution_settings[setting] == initial
    assert updated.execution_settings[setting] == changed
    assert first.cells[0].cell_id != second.cells[0].cell_id
    assert first.plan_digest != second.plan_digest


def test_custom_source_domain_is_resolved_from_pinned_revision(configured, monkeypatch):
    from tests.unit.lib.benchmarks.test_source_revisions import source_receipt

    receipt = source_receipt()
    read = Mock(return_value=(NS(), NS(curation={"domain_pack_id": "custom-domain"}, credentials="not recorded")))
    monkeypatch.setattr("src.lib.agent_studio.execution_revision_service.get_execution_revision", read)
    curator = NS(db_user_id=7, active_groups=("group",))
    target = NS(system_agent_snapshots={}, source_execution_receipts={"agent:" + receipt.agent_key: receipt})
    session = Mock()
    snapshot = deps.capture_dependencies(session, curator, target)
    read.assert_called_once_with(session, receipt.agent_id, receipt.agent_revision_id, 7, active_group_ids=["group"])
    assert set(snapshot.domain_pack_digests) == {"custom-domain"}
    assert "not recorded" not in snapshot.model_dump_json()


def _write_and_load_models_yaml(tmp_path, request, yaml_text: str):
    from src.lib.config import models_loader

    path = tmp_path / "models.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(path, packages_dir=tmp_path / "no-packages", force_reload=True)


def _install_zero_dispatch_guards(monkeypatch):
    from src.lib.document_context import DocumentContext

    guards = {
        "doc_fetch": Mock(side_effect=AssertionError("No document fetch for stale model route")),
        "get_agent": Mock(side_effect=AssertionError("No agent construction for stale model route")),
        "get_benchmark_agent": Mock(side_effect=AssertionError("No custom agent construction for stale model route")),
        "run_agent": Mock(side_effect=AssertionError("No agent dispatch for stale model route")),
        "flow_recipe": Mock(side_effect=AssertionError("No flow recipe load for stale model route")),
        "execute_flow": Mock(side_effect=AssertionError("No flow dispatch for stale model route")),
    }
    monkeypatch.setattr(DocumentContext, "fetch", guards["doc_fetch"])
    monkeypatch.setattr(runtime, "get_agent_by_id", guards["get_agent"])
    monkeypatch.setattr(runtime, "get_benchmark_agent_by_id", guards["get_benchmark_agent"])
    monkeypatch.setattr(runtime, "run_agent_streamed", guards["run_agent"])
    monkeypatch.setattr(runtime, "_flow_from_recipe", guards["flow_recipe"])
    monkeypatch.setattr(runtime, "execute_flow", guards["execute_flow"])
    return guards


@pytest.mark.parametrize("kind", ["agent", "flow"])
@pytest.mark.asyncio
async def test_catalog_only_model_replacement_blocks_dispatch_without_dependency_drift(
    configured, monkeypatch, tmp_path, request, kind,
):
    from src.lib.benchmarks.errors import BenchmarkCatalogError
    from src.lib.benchmarks.suites import resolve_suite, validate_suite
    from tests.unit.lib.benchmarks.test_suites import _catalog, _payload

    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    payload = _payload()
    if kind == "agent":
        payload["cases"][0]["target"] = {"kind": "agent", "id": "extractor"}
        payload["cases"][0]["user_query"] = "Extract records."
    catalog = _catalog()
    targets = tuple(target.model_copy(update={"dependencies": configured.snapshot}) for target in catalog.targets)
    plan = resolve_suite(
        validate_suite(payload),
        catalog.model_copy(update={"targets": targets}),
        max_cases=10, max_configurations=10, max_repetitions=10, max_cells=100,
    )
    cell = plan.cells[0]

    # Catalog-only edit after preparation: model-a is replaced by model-a-v2.
    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a-v2\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "    replaces: [model-a]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    # Dependency digests do not cover catalog-only model edits.
    deps.require_current_dependencies(cell.dependencies)

    guards = _install_zero_dispatch_guards(monkeypatch)
    execute = runtime.execute_resolved_agent_cell if kind == "agent" else runtime.execute_resolved_flow_cell
    with pytest.raises(BenchmarkCatalogError) as exc:
        await execute(cell, {"messages": [{"role": "user", "content": "Extract records."}]}, "run-1")

    assert "model-a" in str(exc.value)
    assert "replaced with 'model-a-v2'" in str(exc.value)
    assert "Prepare a new benchmark plan." in str(exc.value)
    for guard in guards.values():
        guard.assert_not_called()


@pytest.mark.parametrize(
    ("kind", "routes", "expected_slot"),
    [
        (
            "agent",
            {
                "agent:extractor": {"provider": "provider-a", "model": "model-b"},
                "validator:semantic-check": {"provider": "provider-a", "model": "model-a", "reasoning_effort": "high"},
            },
            "validator:semantic-check",
        ),
        (
            "flow",
            {
                "supervisor": {"provider": "provider-a", "model": "model-b"},
                "agent:extractor": {"provider": "provider-a", "model": "model-b"},
                "validator:semantic-check": {"provider": "provider-a", "model": "model-a", "reasoning_effort": "high"},
            },
            "validator:semantic-check",
        ),
        (
            "agent",
            {
                "agent:extractor": {"provider": "provider-a", "model": "model-a", "reasoning_effort": "high"},
            },
            "agent:extractor",
        ),
    ],
    ids=["agent-secondary-validator-slot", "flow-secondary-validator-slot", "historical-no-dependencies"],
)
@pytest.mark.asyncio
async def test_catalog_replacement_refuses_secondary_slots_and_historical_cells(
    monkeypatch, tmp_path, request, kind, routes, expected_slot,
):
    from src.lib.benchmarks.errors import BenchmarkCatalogError
    from src.lib.benchmarks.models import BenchmarkSuiteRoute

    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a-v2\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "    replaces: [model-a]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    guards = _install_zero_dispatch_guards(monkeypatch)
    cell = _resolved_cell(
        kind,
        "extractor" if kind == "agent" else "Extraction Flow",
        {slot: BenchmarkSuiteRoute.model_validate(route) for slot, route in routes.items()},
    )
    execute = runtime.execute_resolved_agent_cell if kind == "agent" else runtime.execute_resolved_flow_cell
    with pytest.raises(BenchmarkCatalogError) as exc:
        await execute(cell, {"messages": [{"role": "user", "content": "Extract records."}]}, "run-1")

    assert f"frozen route slot '{expected_slot}'" in str(exc.value)
    assert "replaced with 'model-a-v2'" in str(exc.value)
    assert "Prepare a new benchmark plan." in str(exc.value)
    for guard in guards.values():
        guard.assert_not_called()


@pytest.mark.parametrize(
    ("post_yaml", "expected_fragment"),
    [
        (
            "models:\n"
            "  - model_id: model-b\n"
            "    provider: provider-a\n"
            "    supports_reasoning: false\n",
            "unknown provider/model route 'provider-a/model-a'",
        ),
        (
            "models:\n"
            "  - model_id: model-a\n"
            "    provider: provider-a\n"
            "    supports_reasoning: true\n"
            "    reasoning_options: [high]\n"
            "    reasoning_map:\n"
            "      low: high\n",
            "reasoning effort 'low' is not supported by 'model-a'",
        ),
    ],
    ids=["model-removed", "reasoning-effort-remapped"],
)
@pytest.mark.asyncio
async def test_catalog_only_removal_and_reasoning_remap_block_dispatch(
    monkeypatch, tmp_path, request, post_yaml, expected_fragment,
):
    from src.lib.benchmarks.errors import BenchmarkCatalogError
    from src.lib.benchmarks.models import BenchmarkSuiteRoute

    _write_and_load_models_yaml(tmp_path, request, post_yaml)
    guards = _install_zero_dispatch_guards(monkeypatch)
    cell = _resolved_cell(
        "flow",
        "Extraction Flow",
        {
            "supervisor": BenchmarkSuiteRoute(provider="provider-a", model="model-a", reasoning_effort="low"),
        },
    )
    with pytest.raises(BenchmarkCatalogError, match=expected_fragment):
        await runtime.execute_resolved_flow_cell(cell, {}, "run-1")

    for guard in guards.values():
        guard.assert_not_called()


@pytest.mark.parametrize("kind", ["agent", "flow"])
@pytest.mark.asyncio
async def test_catalog_replacement_shared_with_validation_review_model_names_replacement(
    monkeypatch, tmp_path, request, kind,
):
    from src.lib.benchmarks.errors import StaleBenchmarkRouteError
    from src.lib.benchmarks.suites import resolve_suite, validate_suite
    from tests.unit.lib.benchmarks.test_suites import _catalog, _payload

    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    monkeypatch.setenv("VALIDATION_REVIEW_MODEL", "model-a")
    monkeypatch.setattr(deps, "runtime_catalog_digest", lambda: "sha256:" + "a" * 64)
    curator = NS(db_user_id=7, active_groups=())
    target = NS(system_agent_snapshots={}, source_execution_receipts={})
    snapshot = deps.capture_dependencies(Mock(), curator, target)
    assert snapshot.execution_settings["validation_review_model"] == "model-a"

    payload = _payload()
    if kind == "agent":
        payload["cases"][0]["target"] = {"kind": "agent", "id": "extractor"}
        payload["cases"][0]["user_query"] = "Extract records."
    catalog = _catalog()
    targets = tuple(item.model_copy(update={"dependencies": snapshot}) for item in catalog.targets)
    plan = resolve_suite(
        validate_suite(payload),
        catalog.model_copy(update={"targets": targets}),
        max_cases=10, max_configurations=10, max_repetitions=10, max_cells=100,
    )
    cell = plan.cells[0]

    # Replace model-a with model-a-v2; validation_review_model also resolves to model-a-v2.
    _write_and_load_models_yaml(
        tmp_path,
        request,
        "models:\n"
        "  - model_id: model-a-v2\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "    replaces: [model-a]\n"
        "  - model_id: model-b\n"
        "    provider: provider-a\n"
        "    supports_reasoning: false\n",
    )
    assert deps.execution_settings()["validation_review_model"] == "model-a-v2"

    guards = _install_zero_dispatch_guards(monkeypatch)
    execute = runtime.execute_resolved_agent_cell if kind == "agent" else runtime.execute_resolved_flow_cell
    with pytest.raises(StaleBenchmarkRouteError) as exc:
        await execute(cell, {"messages": [{"role": "user", "content": "Extract records."}]}, "run-1")

    assert exc.value.model == "model-a"
    assert exc.value.replacement_model == "model-a-v2"
    assert "replaced with 'model-a-v2'" in str(exc.value)
    for guard in guards.values():
        guard.assert_not_called()
