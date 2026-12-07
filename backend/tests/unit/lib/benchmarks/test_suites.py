import json
from pathlib import Path
from typing import Any, Literal, cast

import pytest
from pydantic import ValidationError
import yaml

from src.lib.benchmarks.catalog import build_route_catalog
from src.lib.benchmarks.errors import BenchmarkCatalogError
from src.lib.benchmarks.models import (
    BenchmarkModelCatalogEntry,
    BenchmarkSuite,
    BenchmarkSuiteRoute,
)
from src.lib.benchmarks.suites import (
    load_checked_in_suites,
    load_suite,
    require_current_routes,
    resolve_suite,
    validate_suite,
)
from src.lib.config import models_loader


ROOT = Path(__file__).resolve().parents[5] / "packages" / "alliance" / "benchmarks"
ALLIANCE_ROOT = ROOT.parent


def test_explicit_curator_query_is_frozen_into_case_cell_and_plan_identity():
    from tests.unit.lib.benchmarks.test_suite_models import _suite_payload

    payload = _suite_payload()
    payload["cases"][0]["user_query"] = "Extract the requested evidence."
    payload["configurations"][0]["routes"]["agent:extractor"]["provider"] = "provider-a"
    suite = BenchmarkSuite.model_validate(payload)
    limits = dict(max_cases=1, max_configurations=1, max_repetitions=1, max_cells=1)
    plan = resolve_suite(suite, _catalog(), **limits)
    assert plan.cases[0].user_query == plan.cells[0].user_query == suite.cases[0].user_query
    changed_case = suite.cases[0].model_copy(update={"user_query": "Extract a different evidence type."})
    changed = resolve_suite(suite.model_copy(update={"cases": (changed_case,)}), _catalog(), **limits)
    assert changed.plan_digest != plan.plan_digest
    assert changed.cells[0].cell_id != plan.cells[0].cell_id


def _route(
    model: str = "model-a", effort: Literal["minimal", "low", "medium", "high", "xhigh"] | None = "high"
) -> BenchmarkSuiteRoute:
    return BenchmarkSuiteRoute(
        provider="provider-a", model=model, reasoning_effort=effort
    )


def _catalog():
    return build_route_catalog(
        models=[
            BenchmarkModelCatalogEntry(
                provider="provider-a",
                model="model-a",
                reasoning_efforts=("low", "high"),
            ),
            BenchmarkModelCatalogEntry(
                provider="provider-a", model="model-b", reasoning_efforts=()
            ),
        ],
        supervisor_default=_route(),
        agent_defaults={"extractor": _route()},
        model_validator_defaults={"semantic-check": _route()},
        agent_targets={"extractor"},
        flow_agents={"Extraction Flow": ["extractor"]},
        flow_model_validators={"Extraction Flow": ["semantic-check"]},
        agent_model_validators={},
    )


def _checked_in_catalog():
    models = [
        BenchmarkModelCatalogEntry(
            provider="openai",
            model=model,
            reasoning_efforts=("low", "medium", "high", "xhigh"),
        )
        for model in ("gpt-5.6-sol", "gpt-5.6-terra")
    ]
    models.extend(
        BenchmarkModelCatalogEntry(
            provider="openrouter", model=model, reasoning_efforts=()
        )
        for model in (
            "deepseek/deepseek-v4-pro-0813",
            "google/gemini-3.7-flash",
            "qwen/qwen3.8-27b",
        )
    )
    sol = BenchmarkSuiteRoute(
        provider="openai", model="gpt-5.6-sol", reasoning_effort="medium"
    )
    terra = BenchmarkSuiteRoute(
        provider="openai", model="gpt-5.6-terra", reasoning_effort="medium"
    )
    flow_agents, flow_validators = _real_flow_route_ids()
    chat_output_definition = yaml.safe_load(
        (ALLIANCE_ROOT / "agents" / "chat_output" / "agent.yaml").read_text(
            encoding="utf-8"
        )
    )
    chat_output_alias = chat_output_definition["agent_id"]
    flow_agent_ids = {
        agent_id for agents in flow_agents.values() for agent_id in agents
    } - {chat_output_alias}
    validator_ids = {
        binding for bindings in flow_validators.values() for binding in bindings
    }
    agent_defaults = {
        agent_id: sol for agent_id in flow_agent_ids | {"chat_output"}
    }
    agent_defaults.update(
        {"gene_validation": terra, "ontology_term_validation": terra}
    )
    return build_route_catalog(
        models=models,
        supervisor_default=sol,
        agent_defaults=agent_defaults,
        model_validator_defaults={binding: terra for binding in validator_ids},
        agent_targets={"gene_validation", "ontology_term_validation"},
        flow_agents=flow_agents,
        flow_model_validators=flow_validators,
        agent_model_validators={},
        agent_aliases={chat_output_alias: "chat_output"},
    )


def _real_flow_route_ids() -> tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]]:
    """Derive flow route slots from the recipes a real install offers.

    Mirrors the per-recipe loop in
    src.lib.benchmarks.runtime_catalog.build_curator_route_catalog, which
    needs a database session: the recipes come from the same filtered
    loader, runtime-only agents have no model slot, and only agent-backed
    scheduled validators get a validator slot. Change both together.
    """
    from src.lib.agent_studio.flow_tools import build_flow_definition_from_recipe
    from src.lib.benchmarks.flow_catalog import load_benchmark_flow_templates
    from src.lib.benchmarks.runtime_catalog import RUNTIME_ONLY_AGENT_IDS
    from src.lib.flows.validation_attachments import (
        validation_schedule_from_node_data,
    )

    flow_agents: dict[str, tuple[str, ...]] = {}
    flow_validators: dict[str, tuple[str, ...]] = {}
    for recipe in load_benchmark_flow_templates(()):
        definition = build_flow_definition_from_recipe(
            steps=recipe["steps"], task_instructions=recipe["description"],
        )
        agents: set[str] = set()
        validators: set[str] = set()
        for node in definition.nodes:
            if node.type not in ("agent", "output"):
                continue
            if node.data.agent_id not in RUNTIME_ONLY_AGENT_IDS:
                agents.add(node.data.agent_id)
            schedule = validation_schedule_from_node_data(node.data.model_dump())
            validators.update(
                validator["validator_binding_id"]
                for validator in schedule["scheduled_validators"]
                if validator.get("validator_agent_id")
            )
        flow_agents[recipe["name"]] = tuple(sorted(agents))
        flow_validators[recipe["name"]] = tuple(sorted(validators))
    return flow_agents, flow_validators


def test_real_flow_catalog_offers_the_canary_flow_with_its_runtime_routes():
    flow_agents, flow_validators = _real_flow_route_ids()

    assert flow_agents["Gene Extraction"] == (
        "chat_output", "gene_extractor", "pdf_extraction",
    )
    assert flow_validators["Gene Extraction"] == ("alliance_gene_reference_lookup",)
    # Gene Curation used gene_validation as a step; a real install never offers it.
    assert "Gene Curation" not in flow_agents


def _payload() -> dict:
    return {
        "schema_version": 2,
        "suite_id": "suite-1",
        "cases": [
            {
                "case_id": "case-1",
                "target": {"kind": "flow", "id": "Extraction Flow"},
                "input": {
                    "resolver": "checked_in_fixture",
                    "reference": "case-1.json",
                    "version": "v1",
                    "digest": "sha256:" + "b" * 64,
                },
            }
        ],
        "configurations": [
            {
                "configuration_id": "defaults",
                "routes": {},
            },
            {
                "configuration_id": "low-extractor",
                "routes": {
                    "agent:extractor": {
                        "provider": "provider-a",
                        "model": "model-a",
                        "reasoning_effort": "low",
                    }
                },
            },
        ],
        "repetitions": 2,
    }


def _resolve(payload: dict):
    return resolve_suite(
        validate_suite(payload),
        _catalog(),
        max_cases=50,
        max_configurations=10,
        max_repetitions=5,
        max_cells=250,
    )


def test_yaml_and_ad_hoc_json_resolve_to_identical_plan(tmp_path):
    payload = _payload()
    path = tmp_path / "suite.yaml"
    path.write_text(json.dumps(payload), encoding="utf-8")

    from_yaml = resolve_suite(
        load_suite(path),
        _catalog(),
        max_cases=50,
        max_configurations=10,
        max_repetitions=5,
        max_cells=250,
    )
    from_json = _resolve(json.loads(json.dumps(payload)))

    assert from_yaml == from_json
    assert len(from_yaml.cells) == 4
    assert from_yaml.plan_digest.startswith("sha256:")
    assert all(len(cell.routes) == 3 for cell in from_yaml.cells)
    assert from_yaml.configurations[0].routes["supervisor"] == _route()


def test_plan_digests_are_stable_and_change_with_execution_inputs():
    first = _resolve(_payload())
    second = _resolve(_payload())
    changed = _payload()
    changed["cases"][0]["input"]["version"] = "v2"
    third = _resolve(changed)

    assert first.plan_digest == second.plan_digest
    assert first.suite_digest == second.suite_digest
    assert first.plan_digest != third.plan_digest
    assert first.suite_digest != third.suite_digest


def test_resolved_plan_is_deeply_immutable():
    plan = _resolve(_payload())
    original_digest = plan.plan_digest

    with pytest.raises(ValidationError, match="frozen"):
        plan.cases[0].target.id = "changed"
    with pytest.raises(TypeError, match="does not support item assignment"):
        cast(Any, plan.configurations[0].routes)["supervisor"] = _route(
            model="model-b"
        )
    with pytest.raises(TypeError, match="does not support item assignment"):
        cast(Any, plan.cells[0].routes)["supervisor"] = _route(model="model-b")
    with pytest.raises(ValidationError, match="frozen"):
        plan.cells[0].routes["supervisor"].model = "changed"

    assert plan.plan_digest == original_digest


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (
            lambda payload: payload["configurations"][0]["routes"].update(
                {"agent:unknown": {"provider": "provider-a", "model": "model-a"}}
            ),
            "not selected by any case target",
        ),
        (
            lambda payload: payload["configurations"][0]["routes"].update(
                {
                    "supervisor": {
                        "provider": "provider-a",
                        "model": "model-b",
                        "reasoning_effort": "high",
                    }
                }
            ),
            "not supported",
        ),
    ],
)
def test_plan_rejects_invalid_slots_and_capabilities(mutate, message):
    payload = _payload()
    mutate(payload)

    with pytest.raises(BenchmarkCatalogError, match=message):
        _resolve(payload)


@pytest.mark.parametrize(
    ("model", "message"),
    [
        (
            "model-old",
            "asks for model 'model-old', which the model catalog has replaced with "
            "'model-a'; a replaced version cannot be benchmarked. Route to 'model-a', "
            "or benchmark a new version before it replaces the current one "
            "(as a hidden catalog entry).",
        ),
        ("model-unknown", "uses unknown provider/model route 'provider-a/model-unknown'"),
    ],
    ids=["replaced", "unknown"],
)
def test_plan_rejects_unavailable_model(model, message, tmp_path, request):
    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n  - model_id: model-a\n    provider: provider-a\n    replaces: [model-old]\n",
        encoding="utf-8",
    )
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(path, packages_dir=tmp_path / "no-packages", force_reload=True)
    payload = _payload()
    payload["configurations"][1]["routes"]["agent:extractor"]["model"] = model

    with pytest.raises(BenchmarkCatalogError) as exc:
        _resolve(payload)

    assert str(exc.value) == f"configuration 'low-extractor' slot 'agent:extractor' {message}"


def test_require_current_routes_accepts_current_and_hidden_models(tmp_path, request):
    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n"
        "  - model_id: model-a\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [low, high]\n"
        "  - model_id: model-hidden\n"
        "    provider: provider-a\n"
        "    curator_visible: false\n"
        "    supports_reasoning: false\n",
        encoding="utf-8",
    )
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(path, packages_dir=tmp_path / "no-packages", force_reload=True)

    require_current_routes(
        {
            "supervisor": _route(model="model-a", effort="high"),
            "agent:extractor": _route(model="model-hidden", effort=None),
        }
    )


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        (
            BenchmarkSuiteRoute(provider="provider-a", model="model-old", reasoning_effort="high"),
            "frozen route slot 'agent:extractor' asks for model 'model-old', which the model catalog "
            "has replaced with 'model-a'; a replaced version cannot be benchmarked. Route to 'model-a', "
            "or benchmark a new version before it replaces the current one (as a hidden catalog entry). "
            "Prepare a new benchmark plan.",
        ),
        (
            BenchmarkSuiteRoute(provider="provider-a", model="model-unknown"),
            "frozen route slot 'agent:extractor' uses unknown provider/model route "
            "'provider-a/model-unknown'; prepare a new benchmark plan.",
        ),
        (
            BenchmarkSuiteRoute(provider="provider-b", model="model-a", reasoning_effort="high"),
            "frozen route slot 'agent:extractor' uses unknown provider/model route "
            "'provider-b/model-a'; prepare a new benchmark plan.",
        ),
        (
            BenchmarkSuiteRoute(provider="provider-a", model="model-a", reasoning_effort="low"),
            "frozen route slot 'agent:extractor' reasoning effort 'low' is not supported by 'model-a'; "
            "allowed values: high. Prepare a new benchmark plan.",
        ),
    ],
    ids=["replaced", "unknown", "provider-changed", "reasoning-remapped"],
)
def test_require_current_routes_rejects_stale_frozen_routes(route, expected, tmp_path, request):
    path = tmp_path / "models.yaml"
    path.write_text(
        "models:\n"
        "  - model_id: model-a\n"
        "    provider: provider-a\n"
        "    supports_reasoning: true\n"
        "    reasoning_options: [high]\n"
        "    reasoning_map:\n"
        "      low: high\n"
        "    replaces: [model-old]\n",
        encoding="utf-8",
    )
    request.addfinalizer(models_loader.reset_cache)
    models_loader.load_models(path, packages_dir=tmp_path / "no-packages", force_reload=True)

    with pytest.raises(BenchmarkCatalogError) as exc:
        require_current_routes({"agent:extractor": route})

    assert str(exc.value) == expected


def test_plan_enforces_all_approved_limits():
    suite = validate_suite(_payload())
    for kwargs, message in (
        ({"max_cases": 0}, "positive"),
        ({"max_configurations": 1}, "configurations"),
        ({"max_repetitions": 1}, "repetitions"),
        ({"max_cells": 3}, "cells"),
    ):
        limits = {
            "max_cases": 50,
            "max_configurations": 10,
            "max_repetitions": 5,
            "max_cells": 250,
            **kwargs,
        }
        with pytest.raises((BenchmarkCatalogError, ValueError), match=message):
            resolve_suite(suite, _catalog(), **limits)


def test_every_checked_in_suite_is_v2_and_deterministic():
    suites = load_checked_in_suites(ROOT)

    assert {suite.suite_id for suite in suites} == {
        "flow-canary-gene-extraction-v2",
        "isolated-gene-agent-v2",
        "isolated-ontology-agent-v2",
    }
    assert all(suite.schema_version == 2 for suite in suites)
    assert all(
        suite == load_suite(path)
        for suite, path in zip(
            suites, sorted((ROOT / "suites").glob("*.yaml")), strict=True
        )
    )
    for suite in suites:
        first = resolve_suite(
            suite,
            _checked_in_catalog(),
            max_cases=50,
            max_configurations=10,
            max_repetitions=5,
            max_cells=250,
        )
        second = resolve_suite(
            suite,
            _checked_in_catalog(),
            max_cases=50,
            max_configurations=10,
            max_repetitions=5,
            max_cells=250,
        )
        assert first == second
        assert first.plan_digest == second.plan_digest
        assert all(cell.routes for cell in first.cells)
        if suite.suite_id == "flow-canary-gene-extraction-v2":
            expected_slots = {
                "supervisor",
                "agent:chat_output",
                "agent:gene_extractor",
                "agent:pdf_extraction",
                "validator:alliance_gene_reference_lookup",
            }
            assert all(
                set(configuration.routes) == expected_slots
                for configuration in suite.configurations
            )
            assert all(set(cell.routes) == expected_slots for cell in first.cells)


def test_reading_scope_preserves_default_plan_identity_and_pins_selected_files():
    from tests.unit.lib.benchmarks.test_suite_models import _suite_payload

    payload = _suite_payload()
    payload["configurations"][0]["routes"]["agent:extractor"]["provider"] = "provider-a"
    limits = dict(max_cases=1, max_configurations=1, max_repetitions=1, max_cells=1)

    def resolve():
        return resolve_suite(validate_suite(payload), _catalog(), **limits)

    original = resolve()
    assert "reading_scope" not in original.cells[0].model_dump(mode="json")
    payload["cases"][0]["reading_scope"] = "all"
    assert resolve() == original
    payload["cases"][0]["reading_scope"] = ["opaque/2"]
    scoped = resolve()
    assert scoped.cases[0].reading_scope == scoped.cells[0].reading_scope == ("opaque/2",)
    assert scoped.plan_digest != original.plan_digest
    assert scoped.cells[0].cell_id != original.cells[0].cell_id
    payload["cases"][0]["reading_scope"] = []
    with pytest.raises(BenchmarkCatalogError):
        resolve()
