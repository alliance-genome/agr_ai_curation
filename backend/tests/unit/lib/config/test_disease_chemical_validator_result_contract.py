"""Chemical validator result contract and active disease pack binding checks."""

from pathlib import Path

import pytest
import yaml

from src.lib.config import agent_loader, prompt_loader, schema_discovery
from src.schemas.domain_validator import DomainValidatorResultBase

from ..packages import find_repo_root


REPO_ROOT = find_repo_root(Path(__file__))
REPO_PACKAGES_DIR = REPO_ROOT / "packages"

REQUIRED_SHARED_FIELDS = {
    "status",
    "request_id",
    "validator_binding_id",
    "validator_agent",
    "target",
    "resolved_values",
    "resolved_objects",
    "missing_expected_fields",
    "candidates",
    "lookup_attempts",
    "curator_message",
    "explanation",
}

LEGACY_TOP_LEVEL_FIELDS = {"results", "query_summary", "not_found"}


@pytest.fixture(autouse=True)
def _reset_loader_caches():
    agent_loader.reset_cache()
    prompt_loader.reset_cache()
    schema_discovery.reset_cache()
    yield
    agent_loader.reset_cache()
    prompt_loader.reset_cache()
    schema_discovery.reset_cache()


def _load_yaml(relative_path: str) -> dict:
    data = yaml.safe_load((REPO_ROOT / relative_path).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _base_payload(*, status: str = "resolved") -> dict:
    return {
        "status": status,
        "request_id": "request:chemical-contract",
        "validator_binding_id": "binding:example",
        "validator_agent": {
            "package_id": "agr.alliance",
            "agent_id": "chemical_validation",
        },
        "target": {
            "domain_pack_id": "agr.alliance.example",
            "object_type": "ExampleObject",
            "object_id": "object-1",
            "object_role": "validated_reference",
            "field_path": "payload.curie",
            "expected_fields": ["curie"],
            "input_values": {"curie": "EXAMPLE:1"},
        },
        "resolved_values": {"curie": "EXAMPLE:1"},
        "resolved_objects": [{"curie": "EXAMPLE:1", "name": "Example"}],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [
            {
                "provider": "ebi_chebi",
                "method": "contract_test",
                "query": {"curie": "EXAMPLE:1"},
                "result_count": 1,
                "outcome": "success",
            }
        ],
        "curator_message": "Resolved by contract test.",
        "explanation": "The validator found an unambiguous provider-backed match.",
    }


def test_chemical_agent_uses_shared_result_schema(monkeypatch):
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(REPO_PACKAGES_DIR))

    agents = agent_loader.load_agent_definitions(force_reload=True)
    schemas = schema_discovery.discover_agent_schemas(force_reload=True)

    agent = agents["chemical_validation"]
    schema = schemas["ChemicalValidationResult"]

    assert agent.folder_name == "chemical"
    assert agent.output_schema == "ChemicalValidationResult"
    assert agent.tools == ["get_agent_contract", "chebi_api_call"]
    assert any(_b.__qualname__ == DomainValidatorResultBase.__qualname__ for _b in type.mro(schema))
    assert REQUIRED_SHARED_FIELDS <= set(schema.model_fields)
    assert not (LEGACY_TOP_LEVEL_FIELDS & set(schema.model_fields))

    status_schema = schema.model_json_schema()["properties"]["status"]
    assert status_schema.get("enum") == ["resolved", "unresolved"]

    validated = schema.model_validate(_base_payload())
    assert validated.status == "resolved"

    with pytest.raises(ValueError):
        schema.model_validate(_base_payload(status="under_development"))


def test_chemical_prompt_uses_shared_fields():
    content = _load_yaml("packages/alliance/agents/chemical/prompt.yaml")["content"]

    assert "ChemicalValidationResult" in content
    assert "chebi_api_call" in content
    for field_name in REQUIRED_SHARED_FIELDS:
        assert f"`{field_name}`" in content, f"chemical prompt missing {field_name}"

    for fragment in [
        'status: "resolved"',
        'status: "unresolved"',
        "lookup_attempts[].outcome",
        "lookup_attempts[].query",
        "must always be a JSON object",
        "missing_expected_fields",
        "candidates",
        "ambiguous",
        "Submit only the decision fields declared by the active runtime",
    ]:
        assert fragment in content, f"chemical prompt missing {fragment}"

    assert "repair_action" not in content
    assert "no_repair_output" not in content
    assert 'status: "under_development"' not in content
    assert "results: List" not in content
    assert "query_summary:" not in content
    assert "not_found:" not in content


def test_active_disease_bindings_resolve_to_package_validators(monkeypatch):
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(REPO_PACKAGES_DIR))

    agents = agent_loader.load_agent_definitions(force_reload=True)
    schemas = schema_discovery.discover_agent_schemas(force_reload=True)

    domain_pack = _load_yaml("packages/alliance/domain_packs/disease/domain_pack.yaml")
    active_bindings = domain_pack["metadata"]["validator_bindings"]["active"]
    by_id = {binding["binding_id"]: binding for binding in active_bindings}
    for binding_id in ("disease_ontology_term_lookup", "disease_evidence_code_lookup"):
        assert by_id[binding_id]["validator_agent"]["agent_id"] == "ontology_term_validation"

    # A routed binding names its validator on each route.
    targets = [
        target
        for binding in active_bindings
        for target in binding.get("routes", {"": binding}).values()
    ]
    active_agent_ids = {target["validator_agent"]["agent_id"] for target in targets}

    assert {"ontology_term_validation", "controlled_vocabulary_validation", "data_provider_validation"} <= active_agent_ids
    for target in targets:
        agent_id = target["validator_agent"]["agent_id"]
        agent = agents[agent_id]
        schema = schemas[agent.output_schema]
        assert any(_b.__qualname__ == DomainValidatorResultBase.__qualname__ for _b in type.mro(schema))
        assert target["validator_agent"]["package_id"] == "agr.alliance"
        assert isinstance(target.get("expected_result_fields"), dict)
