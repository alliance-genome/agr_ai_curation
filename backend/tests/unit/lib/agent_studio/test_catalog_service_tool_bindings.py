"""Unit tests for catalog_service tool binding resolution."""

from tests.sdk_tool_context_support import tool_context
import asyncio
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
import sys

import pytest

from src.lib.flows.output_projection import build_flow_output_artifact_bundle
from src.lib.agent_studio import catalog_service


FORMATTER_RUNTIME_TOOLS = [
    "explain_formatter_capabilities",
    "inspect_output_artifacts",
    "inspect_output_rows",
    "inspect_field_values",
    "build_default_projection_plan",
    "validate_output_projection",
    "preview_output_projection",
    "finalize_and_save",
    "formatter_cannot_complete",
]


class _FakeTool:
    def __init__(self, name: str):
        self.name = name

    async def on_invoke_tool(self, context, arguments):
        return arguments


@dataclass(frozen=True)
class _FakeFunctionTool:
    name: str
    on_invoke_tool: object
    params_json_schema: dict = field(default_factory=dict)
    strict_json_schema: bool = False


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *_args, **_kwargs):
        return self

    def order_by(self, *_args, **_kwargs):
        return self

    def all(self):
        return self._rows


class _FakeDB:
    def __init__(self, rows):
        self._rows = rows

    def query(self, *_args, **_kwargs):
        return _FakeQuery(self._rows)


class _FakePromptBundle:
    hash = "hash-fake"
    layers = ()

    def render(self):
        return "instructions"

    def static_prefix(self):
        return "instructions"

    def runtime_suffix(self):
        return ""

    def to_manifest(self):
        return {"agent_id": "fake", "layers": [], "hash": self.hash}


def _formatter_bundle():
    return build_flow_output_artifact_bundle(
        completed_steps=[
            {
                "step": 1,
                "extraction_result_id": "extract-1",
                "agent_id": "gene_extractor",
                "agent_name": "Gene Extractor",
                "candidate": SimpleNamespace(
                    agent_key="gene_extractor",
                    adapter_key="gene",
                    candidate_count=1,
                    payload_json={
                        "domain_pack_id": "gene",
                        "envelope_id": "env-1",
                        "extracted_objects": [
                            {
                                "object_type": "Gene",
                                "object_id": "gene-1",
                                "status": "validated",
                                "payload": {
                                    "symbol": "BRCA1",
                                    "primary_external_id": "TEST:1",
                                },
                            }
                        ],
                    },
                ),
            }
        ],
        flow_name="Formatter Catalog Flow",
        flow_run_id="flow-run-1",
        document_id="doc-1",
        output_format="csv",
    )


def test_resolve_tools_rejects_unknown_binding(monkeypatch):
    monkeypatch.setattr(catalog_service, "TOOL_BINDINGS", {})

    with pytest.raises(ValueError, match="Unknown tool binding"):
        catalog_service.resolve_tools(
            ["nonexistent_tool"],
            catalog_service.ToolExecutionContext(),
        )


def test_resolve_tools_requires_execution_context(monkeypatch):
    monkeypatch.setattr(
        catalog_service,
        "TOOL_BINDINGS",
        {
            "search_document": {
                "binding": "context_factory",
                "required_context": ["document_id", "user_id"],
                "resolver": lambda _ctx: _FakeTool("search_document"),
            }
        },
    )

    with pytest.raises(ValueError, match="requires execution context"):
        catalog_service.resolve_tools(
            ["search_document"],
            catalog_service.ToolExecutionContext(document_id=None, user_id=None),
        )


def test_resolve_tools_canonicalizes_method_aliases(monkeypatch, registered_policy_db):
    monkeypatch.setattr(
        catalog_service,
        "METHOD_TOOL_ENTRIES",
        {"search_genes": {"parent_tool": "agr_curation_query"}},
    )
    monkeypatch.setattr(
        catalog_service,
        "TOOL_BINDINGS",
        {
            "agr_curation_query": {
                "binding": "static",
                "required_context": [],
                "resolver": lambda _ctx: _FakeTool("agr_curation_query"),
            }
        },
    )

    tools = catalog_service.resolve_tools(
        ["search_genes", "agr_curation_query"],
        catalog_service.ToolExecutionContext(),
    )

    assert len(tools) == 1
    assert tools[0].name == "agr_curation_query"


def test_runtime_formatter_tools_are_catalog_registered():
    registry = catalog_service.get_tool_registry()
    bindings = dict(catalog_service.TOOL_BINDINGS)

    for tool_id in FORMATTER_RUNTIME_TOOLS:
        tool = registry[tool_id]
        binding = bindings[tool_id]

        assert tool["category"] == "Output"
        assert tool["runtime_bound"] is True
        assert tool["package_backed"] is False
        assert tool["required_context"] == [
            "formatter_bundle",
            "formatter_output_format",
            "formatter_agent_id",
        ]
        assert binding["binding"] == "runtime_context_factory"
        assert binding["required_context"] == tool["required_context"]


def test_runtime_formatter_tool_resolution_requires_bound_bundle_context():
    with pytest.raises(ValueError, match="formatter_bundle, formatter_output_format, formatter_agent_id"):
        catalog_service.resolve_tools(
            ["finalize_and_save"],
            catalog_service.ToolExecutionContext(),
        )


def test_runtime_formatter_tool_resolution_uses_projection_suite(registered_policy_db):
    tools = catalog_service.resolve_tools(
        ["inspect_output_artifacts", "finalize_and_save"],
        catalog_service.ToolExecutionContext(
            formatter_bundle=_formatter_bundle(),
            formatter_output_format="csv",
            formatter_agent_id="csv_formatter",
        ),
    )

    assert [tool.name for tool in tools] == [
        "inspect_output_artifacts",
        "finalize_and_save",
    ]


def test_runtime_formatter_filename_context_names_finalize_tool():
    context = catalog_service._build_runtime_context(
        runtime_kwargs={"document_name": "Tumor Terms.csv"},
        canonical_tool_ids=["finalize_and_save"],
    )

    assert "filename_hint" in context
    assert "finalize_and_save" in context
    assert "save_*_file" not in context


def test_build_tool_execution_context_uses_canonical_database_url(monkeypatch):
    resolver = SimpleNamespace(
        get_connection_url=lambda: "postgresql://example/db"
    )
    monkeypatch.setattr(catalog_service, "get_curation_resolver", lambda: resolver)

    context = catalog_service._build_tool_execution_context(
        {
            "document_id": "doc-1",
            "user_id": "user-1",
            "authenticated_groups": ["team-a"],
            "active_groups": ["prompt-overlay"],
        }
    )

    assert context.active_groups == ("team-a",)
    assert context.document_id == "doc-1"
    assert context.user_id == "user-1"
    assert context.database_url == "postgresql://example/db"


def test_search_document_documents_search_mode_parameter():
    tool = catalog_service.get_all_tools()["search_document"]
    parameters = {
        parameter["name"]: parameter
        for parameter in tool["documentation"]["parameters"]
    }

    assert parameters["search_mode"]["enum"] == [
        "auto",
        "hybrid",
        "lexical",
        "hybrid_lexical_first",
    ]
    assert parameters["search_mode"]["required"] is False
    assert "specific symbols and IDs" in parameters["search_mode"]["description"]


def test_pdf_evidence_tools_document_span_contract():
    tools = catalog_service.get_all_tools()
    record_parameters = {
        parameter["name"]: parameter
        for parameter in tools["record_evidence"]["documentation"]["parameters"]
    }
    read_chunk_summary = tools["read_chunk"]["documentation"]["summary"]
    workspace_summary = tools["update_recorded_evidence_metadata"][
        "documentation"
    ]["summary"]

    assert "snippets" in read_chunk_summary
    assert "selections" in record_parameters
    assert "span_ids" not in record_parameters
    assert "claimed_quote" not in record_parameters
    assert "to correct the quote or source provenance" in workspace_summary.lower()


def test_required_context_for_tool_ids_includes_document_requirements(monkeypatch):
    monkeypatch.setattr(
        catalog_service,
        "TOOL_BINDINGS",
        {
            "search_document": {
                "binding": "context_factory",
                "required_context": ["document_id", "user_id"],
                "resolver": lambda _ctx: _FakeTool("search_document"),
            },
            "agr_curation_query": {
                "binding": "static",
                "required_context": [],
                "resolver": lambda _ctx: _FakeTool("agr_curation_query"),
            },
        },
    )

    required = catalog_service._required_context_for_tool_ids(
        ["agr_curation_query", "search_document"]
    )
    assert required == ["document_id", "user_id"]


def test_create_db_agent_propagates_tool_resolution_errors(monkeypatch):
    fake_row = SimpleNamespace(
        id="agent-id",
        agent_key="ontology_term_validation",
        template_source="ontology_term_validation",
        instructions="do work",
        group_prompt_overrides={},
        group_rules_enabled=False,
        model_id="gpt-6.1-sol",
        model_temperature=0.1,
        model_reasoning="medium",
        output_schema_key=None,
        tool_ids=["curation_db_sql"],
        name="Disease Specialist",
    )
    monkeypatch.setattr(catalog_service, "_build_runtime_instructions", lambda **_kwargs: _FakePromptBundle())
    monkeypatch.setattr(catalog_service, "resolve_tools", lambda _tool_ids, _ctx: (_ for _ in ()).throw(ValueError("tool resolution failed")))

    from src.lib.openai_agents import config as agent_config
    monkeypatch.setattr(agent_config, "get_model_for_agent", lambda _model, **_kwargs: "mock-model")
    monkeypatch.setattr(agent_config, "build_model_settings", lambda **_kwargs: {"ok": True})

    with pytest.raises(ValueError, match="tool resolution failed"):
        catalog_service._create_db_agent(fake_row)


def test_get_agent_metadata_derives_required_params_from_tool_bindings(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="pdf_extraction",
        name="PDF Specialist",
        description="Reads documents",
        tool_ids=["search_document", "read_section"],
    )
    monkeypatch.setattr(catalog_service, "_get_db_agent_row", lambda _agent_id, _kwargs: fake_row)

    metadata = catalog_service.get_agent_metadata("pdf_extraction")

    assert metadata["requires_document"] is True
    assert metadata["required_params"] == ["document_id", "user_id"]


def test_get_agent_metadata_merges_registry_required_params_for_system_agents(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="curation_prep",
        name="Curation Prep Agent",
        description="Prepares curation candidates",
        tool_ids=[],
    )
    monkeypatch.setattr(catalog_service, "_get_db_agent_row", lambda _agent_id, _kwargs: fake_row)
    monkeypatch.setattr(
        catalog_service,
        "AGENT_REGISTRY",
        {
            "curation_prep": {
                "requires_document": True,
                "required_params": ["document_id"],
            }
        },
    )

    metadata = catalog_service.get_agent_metadata("curation_prep")

    assert metadata["display_name"] == "Curation Prep Agent"
    assert metadata["requires_document"] is True
    assert metadata["required_params"] == ["document_id"]


def test_get_agent_metadata_db_lookup_prefers_db_user_id(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="pdf_extraction",
        name="PDF Specialist",
        description="Reads documents",
        tool_ids=["search_document", "finalize_gene_extraction"],
    )
    observed = {"user_id": None, "active_group_ids": None, "closed": False}

    fake_db = SimpleNamespace(close=lambda: observed.__setitem__("closed", True))
    monkeypatch.setattr("src.models.sql.database.SessionLocal", lambda: fake_db)

    def _fake_get_agent_by_key(db, agent_id, user_id, active_group_ids):
        assert db is fake_db
        assert agent_id == "pdf_extraction"
        observed["user_id"] = user_id
        observed["active_group_ids"] = active_group_ids
        return fake_row

    monkeypatch.setattr("src.lib.agent_studio.agent_service.get_agent_by_key", _fake_get_agent_by_key)

    metadata = catalog_service.get_agent_metadata(
        "pdf_extraction",
        user_id="9",
        db_user_id=42,
    )

    assert observed["user_id"] == 42
    assert observed["active_group_ids"] == []
    assert observed["closed"] is True
    assert metadata["display_name"] == "PDF Specialist"


def test_get_agent_metadata_db_lookup_coerces_string_user_id(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="gene_validation",
        name="Gene Specialist",
        description="Curates genes",
        tool_ids=["agr_curation_query"],
    )
    observed = {"user_id": None, "active_group_ids": None}

    fake_db = SimpleNamespace(close=lambda: None)
    monkeypatch.setattr("src.models.sql.database.SessionLocal", lambda: fake_db)

    def _fake_get_agent_by_key(db, agent_id, user_id, active_group_ids):
        assert db is fake_db
        assert agent_id == "gene_validation"
        observed["user_id"] = user_id
        observed["active_group_ids"] = active_group_ids
        return fake_row

    monkeypatch.setattr("src.lib.agent_studio.agent_service.get_agent_by_key", _fake_get_agent_by_key)

    metadata = catalog_service.get_agent_metadata("gene_validation", user_id="17")

    assert observed["user_id"] == 17
    assert observed["active_group_ids"] == []
    assert metadata["required_params"] == []


def test_get_agent_metadata_inherits_curation_from_custom_agent_template(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="ca_custom_gene_extractor",
        name="Custom Gene Extractor",
        description="Custom extraction agent",
        tool_ids=["search_document", "finalize_gene_extraction"],
        template_source="gene_extractor",
        group_rules_component="gene_extractor",
        output_schema_key="GeneExtractionResultEnvelope",
    )
    fake_curation = SimpleNamespace(
        adapter_key="gene",
        domain_pack_id="gene",
        launchable=True,
    )
    fake_definition = SimpleNamespace(
        curation=fake_curation,
        structured_finalization={"tool_name": "finalize_gene_extraction"},
    )

    monkeypatch.setattr(catalog_service, "_get_db_agent_row", lambda _agent_id, _kwargs: fake_row)
    monkeypatch.setattr(
        catalog_service,
        "get_agent_definition",
        lambda agent_id: fake_definition if agent_id == "gene_extractor" else None,
    )
    monkeypatch.setattr(catalog_service, "get_agent_by_folder", lambda _agent_id: None)

    metadata = catalog_service.get_agent_metadata("ca_custom_gene_extractor")

    assert metadata["display_name"] == "Custom Gene Extractor"
    assert metadata["curation"] == {
        "adapter_key": "gene",
        "domain_pack_id": "gene",
        "launchable": True,
    }


def test_get_agent_metadata_does_not_inherit_curation_when_custom_agent_no_longer_looks_extractable(monkeypatch):
    fake_row = SimpleNamespace(
        agent_key="ca_repurposed_gene_extractor",
        name="Repurposed Agent",
        description="No longer an extraction agent",
        tool_ids=[],
        template_source="gene_extractor",
        group_rules_component="gene_extractor",
        output_schema_key=None,
    )
    fake_curation = SimpleNamespace(adapter_key="gene", launchable=True)
    fake_definition = SimpleNamespace(
        curation=fake_curation,
        structured_finalization={"tool_name": "finalize_gene_extraction"},
    )

    monkeypatch.setattr(catalog_service, "_get_db_agent_row", lambda _agent_id, _kwargs: fake_row)
    monkeypatch.setattr(
        "src.lib.config.agent_loader.get_agent_definition",
        lambda agent_id: fake_definition if agent_id == "gene_extractor" else None,
    )

    metadata = catalog_service.get_agent_metadata("ca_repurposed_gene_extractor")

    assert metadata["display_name"] == "Repurposed Agent"
    assert metadata["curation"] is None


def test_create_db_agent_does_not_require_a_curation_lookup_call(monkeypatch):
    fake_row = SimpleNamespace(
        id="agent-id",
        agent_key="ca_custom_gene_validation",
        template_source="gene_validation",
        instructions="validate genes",
        group_prompt_overrides={},
        group_rules_enabled=False,
        model_id="gpt-6.1-sol",
        model_temperature=0.1,
        model_reasoning=None,
        output_schema_key=None,
        tool_ids=["agr_curation_query"],
        name="Gene Validation Agent (Custom)",
    )

    monkeypatch.setattr(catalog_service, "_build_runtime_instructions", lambda **_kwargs: _FakePromptBundle())
    monkeypatch.setattr(catalog_service, "prompt_templates_for_bundle", lambda _bundle: ())
    monkeypatch.setattr(
        catalog_service,
        "resolve_tools",
        lambda _tool_ids, _ctx: [_FakeTool("agr_curation_query")],
    )

    from src.lib.openai_agents import config as agent_config
    monkeypatch.setattr(agent_config, "get_model_for_agent", lambda _model, **_kwargs: "mock-model")
    monkeypatch.setattr(agent_config, "build_model_settings", lambda **_kwargs: {"ok": True})

    from src.lib.openai_agents import guardrails as guardrails_mod

    captured = {}

    class _DummyTracker:
        pass

    def _fake_guardrail(*, tracker, minimum_calls, error_message):
        captured["tracker"] = tracker
        captured["minimum_calls"] = minimum_calls
        captured["error_message"] = error_message
        return {"kind": "tool_required", "minimum_calls": minimum_calls}

    class _FakeAgent:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            for key, value in kwargs.items():
                setattr(self, key, value)

    monkeypatch.setattr(guardrails_mod, "ToolCallTracker", _DummyTracker)
    monkeypatch.setattr(guardrails_mod, "create_tool_required_output_guardrail", _fake_guardrail)
    monkeypatch.setattr(catalog_service, "CatalogAgent", _FakeAgent)

    built = catalog_service._create_db_agent(fake_row)

    assert captured == {}
    assert built.kwargs["output_guardrails"] == []
    assert [tool.name for tool in built.tools] == ["agr_curation_query"]


@pytest.mark.parametrize("retired_alias", ["gene", "allele", "chemical"])
def test_create_db_agent_rejects_retired_custom_template_parent(retired_alias):
    fake_row = SimpleNamespace(
        agent_key="ca_stale_template",
        visibility="private",
        template_source=retired_alias,
        group_rules_component=retired_alias,
    )

    with pytest.raises(ValueError, match="retired agent ID"):
        catalog_service._create_db_agent(fake_row)


def test_validate_active_agent_output_schemas_passes(monkeypatch):
    db = _FakeDB([
        ("gene", "Gene Validation Agent", "GeneResultEnvelope"),
        ("orthologs", "Orthologs Agent", "OrthologsResult"),
    ])
    monkeypatch.setattr(
        catalog_service,
        "_resolve_output_schema",
        lambda schema_key: object() if schema_key in {"GeneResultEnvelope", "OrthologsResult"} else None,
    )

    catalog_service.validate_active_agent_output_schemas(db)


def test_agent_studio_resolves_package_owned_validator_schema(monkeypatch):
    from src.lib.config import schema_discovery

    repo_root = Path(__file__).resolve().parents[5]
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(repo_root / "packages"))
    schema_discovery.reset_cache()

    resolved = catalog_service._resolve_output_schema("GeneResultEnvelope")

    assert resolved is schema_discovery.get_agent_schema("GeneResultEnvelope")
    assert resolved.__module__.startswith("agent_schemas.agr_alliance.gene")


def test_validate_active_agent_output_schemas_raises_for_unknown(monkeypatch):
    db = _FakeDB([
        ("gene", "Gene Validation Agent", "GeneResultEnvelope"),
        ("bad_agent", "Bad Agent", "MissingEnvelope"),
    ])
    monkeypatch.setattr(
        catalog_service,
        "_resolve_output_schema",
        lambda schema_key: object() if schema_key == "GeneResultEnvelope" else None,
    )

    with pytest.raises(RuntimeError, match="bad_agent \\(Bad Agent\\) -> MissingEnvelope"):
        catalog_service.validate_active_agent_output_schemas(db)


def test_import_package_binding_target_adds_runtime_helper_paths():
    # Reimport in a child interpreter: restoring sys.modules in-process cannot
    # restore exception-class aliases held by already imported package modules.
    import subprocess

    script = """
from pathlib import Path
from types import SimpleNamespace
import sys
from src.lib.agent_studio import catalog_service
repo_root = catalog_service._HOST_RUNTIME_ROOT_DIR.parent
package_path = repo_root / "packages" / "alliance"
python_package_root = (
    package_path / "python" / "src" / "agr_ai_curation_alliance"
).resolve(strict=False)
binding = SimpleNamespace(
    tool_id="search_document",
    import_path=(
        "agr_ai_curation_alliance.tools.documents:create_search_document_tool"
    ),
    source=SimpleNamespace(package_id="agr.alliance"),
)
package = SimpleNamespace(
    package_path=package_path,
    manifest=SimpleNamespace(python_package_root="python/src/agr_ai_curation_alliance"),
)
blocked_paths = {
    catalog_service._HOST_RUNTIME_ROOT_DIR.resolve(strict=False),
    catalog_service._HOST_RUNTIME_SRC_DIR.resolve(strict=False),
    package_path.resolve(strict=False),
    python_package_root.resolve(strict=False),
    python_package_root.parent.resolve(strict=False),
}

catalog_service._get_loaded_package_for_binding = lambda _binding: package
sys.path = [entry for entry in sys.path if entry and Path(entry).resolve(strict=False) not in blocked_paths]
for module_name in list(sys.modules):
    if module_name == "agr_ai_curation_runtime" or module_name.startswith(
        ("agr_ai_curation_runtime.", "agr_ai_curation_alliance.")
    ):
        sys.modules.pop(module_name, None)

imported = catalog_service._import_package_binding_target(binding)

assert callable(imported)
assert str(catalog_service._HOST_RUNTIME_SRC_DIR) in sys.path
assert str(catalog_service._HOST_RUNTIME_ROOT_DIR) in sys.path
assert str(package_path) in sys.path
assert str(python_package_root.parent) in sys.path
"""
    completed = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


@pytest.mark.asyncio
async def test_resolve_package_tool_executes_through_package_runner(monkeypatch):
    calls = []

    class _Tracker:
        def record_call(self, tool_name):
            calls.append(tool_name)

    fake_tool = _FakeFunctionTool(
        name="agr_curation_query",
        on_invoke_tool=None,
    )
    binding = SimpleNamespace(
        tool_id="agr_curation_query",
        required_context=(),
    )
    runner = SimpleNamespace(
        execute_tool=lambda tool_id, **kwargs: SimpleNamespace(
            ok=True,
            result={
                "tool_id": tool_id,
                "kwargs": kwargs.get("kwargs"),
                "context": kwargs.get("context"),
            },
            error=None,
        )
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service,
        "_instantiate_package_tool",
        lambda _binding, execution_context=None: fake_tool,
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_runner", lambda: runner)

    resolved = catalog_service._resolve_package_tool(
        "agr_curation_query",
        catalog_service.ToolExecutionContext(tool_tracker=_Tracker())
    )

    assert resolved is not fake_tool
    result = await resolved.on_invoke_tool(None, '{"method":"search_genes"}')

    assert calls == ["agr_curation_query"]
    assert result == {
        "tool_id": "agr_curation_query",
        "kwargs": {"method": "search_genes"},
        "context": {"active_groups": []},
    }


@pytest.mark.asyncio
async def test_resolve_package_tool_forwards_runtime_request_context(monkeypatch):
    fake_tool = _FakeFunctionTool(
        name="agr_curation_query",
        on_invoke_tool=None,
    )
    binding = SimpleNamespace(
        tool_id="agr_curation_query",
        required_context=(),
    )
    runner = SimpleNamespace(
        execute_tool=lambda tool_id, **kwargs: SimpleNamespace(
            ok=True,
            result=kwargs.get("context"),
            error=None,
        )
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service,
        "_instantiate_package_tool",
        lambda _binding, execution_context=None: fake_tool,
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_runner", lambda: runner)
    monkeypatch.setattr(
        catalog_service,
        "_current_package_tool_request_context",
        lambda: {
            "trace_id": "trace-123",
            "session_id": "session-456",
            "user_id": "runtime-user",
            "output_filename_stem": "focus_genes_publication",
        },
    )

    resolved = catalog_service._resolve_package_tool(
        "agr_curation_query",
        catalog_service.ToolExecutionContext(user_id="catalog-user", active_groups=("team-a",)),
    )

    result = await resolved.on_invoke_tool(
        None,
        '{"method":"search_genes","symbol":"crb"}',
    )

    assert result == {
        "active_groups": ["team-a"],
        "trace_id": "trace-123",
        "session_id": "session-456",
        "user_id": "runtime-user",
        "output_filename_stem": "focus_genes_publication",
    }


def test_resolve_tools_rejects_removed_raw_file_save_tools():
    with pytest.raises(ValueError, match="removed"):
        catalog_service.resolve_tools(
            ["save_csv_file"],
            catalog_service.ToolExecutionContext(),
        )


def test_resolve_package_tool_rejects_removed_raw_file_save_tools(monkeypatch):
    monkeypatch.setattr(
        catalog_service,
        "_get_package_tool_binding",
        lambda _tool_id: (_ for _ in ()).throw(AssertionError("should not load binding")),
    )

    with pytest.raises(ValueError, match="removed"):
        catalog_service._resolve_package_tool(
            "save_json_file",
            catalog_service.ToolExecutionContext(),
        )


@pytest.mark.asyncio
async def test_resolve_package_tool_raises_for_runner_failure(monkeypatch):
    fake_tool = _FakeFunctionTool(name="agr_curation_query", on_invoke_tool=None)
    binding = SimpleNamespace(
        tool_id="agr_curation_query",
        required_context=(),
    )
    runner = SimpleNamespace(
        execute_tool=lambda tool_id, **kwargs: SimpleNamespace(
            ok=False,
            result=None,
            error=SimpleNamespace(message=f"{tool_id} failed"),
        )
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service,
        "_instantiate_package_tool",
        lambda _binding, execution_context=None: fake_tool,
    )
    monkeypatch.setattr(catalog_service, "_get_package_tool_runner", lambda: runner)

    resolved = catalog_service._resolve_package_tool(
        "agr_curation_query",
        catalog_service.ToolExecutionContext(document_id="doc-1", user_id="user-1"),
    )

    with pytest.raises(RuntimeError, match="agr_curation_query failed"):
        await resolved.on_invoke_tool(None, '{"method":"search_genes"}')


@pytest.mark.asyncio
async def test_resolve_package_tool_falls_back_when_thread_creation_is_unavailable(monkeypatch):
    calls = []

    class _Tracker:
        def record_call(self, tool_name):
            calls.append(("track", tool_name))

    async def _inline_on_invoke(_ctx, input_str):
        return {
            "status": "verified",
            "tool_name": "record_evidence",
            "input": input_str,
        }

    fake_tool = _FakeFunctionTool(
        name="record_evidence",
        on_invoke_tool=_inline_on_invoke,
    )
    binding = SimpleNamespace(
        tool_id="record_evidence",
        required_context=("document_id", "user_id"),
    )

    async def _explode_to_thread(*args, **kwargs):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service,
        "_instantiate_package_tool",
        lambda _binding, execution_context=None: fake_tool,
    )
    monkeypatch.setattr(
        catalog_service,
        "_get_package_tool_runner",
        lambda: (_ for _ in ()).throw(AssertionError("runner should not be used")),
    )
    monkeypatch.setattr(asyncio, "to_thread", _explode_to_thread)

    resolved = catalog_service._resolve_package_tool(
        "record_evidence",
        catalog_service.ToolExecutionContext(
            document_id="doc-1",
            user_id="user-1",
            tool_tracker=_Tracker(),
        ),
    )

    result = await resolved.on_invoke_tool(None, '{"entity":"crb","span_ids":["chunk-1:s0000:c0000-c0011:abc12345"]}')

    assert result == {
        "status": "verified",
        "tool_name": "record_evidence",
        "input": '{"entity":"crb","span_ids":["chunk-1:s0000:c0000-c0011:abc12345"]}',
    }
    assert calls == [("track", "record_evidence")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_id,input_payload",
    [
        ("search_document", '{"query":"genes"}'),
        ("read_chunk", '{"chunk_index":42}'),
        ("read_section", '{"section_title":"Results"}'),
        ("read_subsection", '{"section_title":"Results","subsection":"Expression"}'),
    ],
)
async def test_resolve_package_tool_executes_document_tools_inline(
    monkeypatch,
    tool_id,
    input_payload,
):
    calls = []

    class _Tracker:
        def record_call(self, tool_name):
            calls.append(("track", tool_name))

    async def _inline_on_invoke(_ctx, input_str):
        calls.append(("invoke", input_str))
        return {
            "summary": "Found 1 chunks",
            "chunk": {"chunk_id": "chunk-1", "chunk_index": 42},
            "input": input_str,
        }

    fake_tool = _FakeFunctionTool(name=tool_id, on_invoke_tool=_inline_on_invoke)
    binding = SimpleNamespace(
        tool_id=tool_id,
        required_context=("document_id", "user_id"),
    )

    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service,
        "_instantiate_package_tool",
        lambda _binding, execution_context=None: fake_tool,
    )
    monkeypatch.setattr(
        catalog_service,
        "_get_package_tool_runner",
        lambda: (_ for _ in ()).throw(AssertionError("runner should not be used")),
    )

    async def _explode_to_thread(*args, **kwargs):
        raise AssertionError("to_thread should not be used")

    monkeypatch.setattr(asyncio, "to_thread", _explode_to_thread)

    resolved = catalog_service._resolve_package_tool(
        tool_id,
        catalog_service.ToolExecutionContext(
            document_id="doc-1",
            user_id="user-1",
            tool_tracker=_Tracker(),
        ),
    )

    result = await resolved.on_invoke_tool(None, input_payload)

    assert result == {
        "summary": "Found 1 chunks",
        "chunk": {"chunk_index": 42} if tool_id == "read_chunk" else {"chunk_id": "chunk-1", "chunk_index": 42},
        "input": input_payload,
    }
    assert calls == [
        ("track", tool_id),
        ("invoke", input_payload),
    ]

@pytest.mark.parametrize("tool_id", ["search_document", "record_evidence", "read_section"])
def test_direct_validator_constructor_refuses_paper_tools_before_resolution(monkeypatch, tool_id):
    from src.lib.packages import tool_roles
    fake_row = SimpleNamespace(
        id="validator-id", agent_key="custom-validator", template_source="gene_validation",
        instructions="Check supplied context", group_prompt_overrides={}, group_rules_enabled=False,
        model_id="gpt-6.1-sol", model_temperature=0.1, model_reasoning="medium",
        output_schema_key="fixture-validator", tool_ids=[tool_id], name="Validator",
    )
    monkeypatch.setattr(tool_roles, "is_validator_output_schema", lambda key: key == "fixture-validator")
    monkeypatch.setattr(catalog_service, "_build_runtime_instructions", lambda **kwargs: _FakePromptBundle())
    monkeypatch.setattr(catalog_service, "resolve_tools", lambda *args: pytest.fail("forbidden tool was resolved"))
    with pytest.raises(ValueError, match="cannot read papers"):
        catalog_service._create_db_agent(fake_row, document_id="doc", user_id="owner")


@pytest.mark.asyncio
async def test_runtime_formatter_context_enforces_enabled_evidence(registered_policy_db):
    import json
    bundle = _formatter_bundle()
    context = catalog_service._build_tool_execution_context({
        "database_url": "unused", "formatter_bundle": bundle,
        "formatter_output_format": "csv", "formatter_agent_id": "csv_formatter",
        "formatter_include_evidence": True,
    })
    tool = catalog_service.resolve_tools(["validate_output_projection"], context)[0]
    plan = {"format": "csv", "row_source": "object",
            "columns": [{"key": "label", "field_ref": "object.label"}]}
    raw = await tool.on_invoke_tool(tool_context(tool.name), json.dumps({"plan_json": json.dumps(plan)}))
    result = json.loads(raw)
    assert result["status"] == "invalid"
    assert "object.supporting_evidence" in json.dumps(result)


def _real_read_chunk_tool(monkeypatch, *, chunk_count):
    """The package read_chunk tool with its real function_tool wrapper over a fake store."""
    import agr_ai_curation_alliance.tools.weaviate_search as weaviate_search  # pyright: ignore[reportMissingImports]

    async def _missing(**kwargs):
        assert kwargs["chunk_index"] >= 0, "a negative index must not reach the store lookup"
        return None

    from src.lib.document_files.readable import ReadableFiles
    from tests.readable_files_support import single_file

    readable = single_file("doc-1", chunk_count) if chunk_count else ReadableFiles("doc-1", ())
    monkeypatch.setattr(weaviate_search, "get_chunk_by_index", _missing)
    # Source binding needs the persistence layer; covered in test_document_references.py.
    monkeypatch.setattr(weaviate_search, "scoped_document_tool", lambda tool, **_kwargs: tool)
    monkeypatch.setattr(weaviate_search, "current_readable_files", lambda: readable)
    return weaviate_search.create_read_chunk_tool("doc-1", "user-1")


def _resolve_real_read_chunk(monkeypatch, base_tool):
    binding = SimpleNamespace(tool_id="read_chunk", required_context=("document_id", "user_id"))
    monkeypatch.setattr(catalog_service, "_get_package_tool_binding", lambda _tool_id: binding)
    monkeypatch.setattr(
        catalog_service, "_instantiate_package_tool", lambda _binding, execution_context=None: base_tool,
    )
    monkeypatch.setattr(
        catalog_service,
        "_get_package_tool_runner",
        lambda: (_ for _ in ()).throw(AssertionError("read_chunk runs inline")),
    )
    return catalog_service._resolve_package_tool(
        "read_chunk", catalog_service.ToolExecutionContext(document_id="doc-1", user_id="user-1"),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("chunk_index", [-1, 349])
async def test_inline_read_chunk_returns_an_index_outside_the_document_to_the_model(monkeypatch, chunk_index):
    """The runtime closure the agent calls: SDK argument validation, the tool body and the model view."""
    resolved = _resolve_real_read_chunk(monkeypatch, _real_read_chunk_tool(monkeypatch, chunk_count=349))
    arguments = json.dumps({"chunk_index": chunk_index})

    result = await resolved.on_invoke_tool(tool_context("read_chunk", arguments), arguments)

    assert result == {
        "summary": (
            f"Invalid read_chunk request: chunk_index {chunk_index} does not exist; "
            "this document has chunks 0 to 348."
        ),
        "error_code": "invalid_result_cursor",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chunk_count", "arguments"),
    [(349, '{"chunk_index": 100}'), (0, '{"chunk_index": -1}'), (349, '{"chunk_index": "3"}'), (349, "{}")],
)
async def test_inline_read_chunk_source_and_argument_failures_still_end_the_run(
    monkeypatch, chunk_count, arguments
):
    from agr_ai_curation_runtime.document_errors import DocumentReadError

    resolved = _resolve_real_read_chunk(monkeypatch, _real_read_chunk_tool(monkeypatch, chunk_count=chunk_count))

    with pytest.raises(DocumentReadError):
        await resolved.on_invoke_tool(tool_context("read_chunk", arguments), arguments)


@pytest.mark.parametrize("chunk_index", [-1, 349])
def test_package_runner_entrypoint_returns_an_index_outside_the_document(monkeypatch, chunk_index):
    from src.lib.packages.package_runner_entrypoint import _execute_tool_target

    tool = _real_read_chunk_tool(monkeypatch, chunk_count=349)
    request = SimpleNamespace(tool_id="read_chunk", kwargs={"chunk_index": chunk_index}, args=[])

    result = _execute_tool_target(tool, request)

    assert result.summary == (
        f"Invalid read_chunk request: chunk_index {chunk_index} does not exist; "
        "this document has chunks 0 to 348."
    )
    assert result.error_code == "invalid_result_cursor"

@pytest.mark.asyncio
async def test_agent_binding_requires_policy_at_declaration_and_each_invocation(
    monkeypatch, registered_policy_db,
):
    from unittest.mock import AsyncMock

    from sqlalchemy import text
    from src.lib.openai_agents import streaming_tools

    invoke = AsyncMock(return_value="ok")
    instance = SimpleNamespace(name="example", on_invoke_tool=invoke)
    monkeypatch.setattr(catalog_service, "TOOL_BINDINGS", {
        "example": {"resolver": lambda _context: instance},
    })
    context = catalog_service.ToolExecutionContext()
    with pytest.raises(ValueError, match="Missing ToolPolicy.*example"):
        catalog_service.resolve_tools(["example"], context)

    with registered_policy_db.begin() as db:
        db.execute(text("INSERT INTO tool_policies VALUES ('example')"))
    [tool] = catalog_service.resolve_tools(["example"], context)
    assert await tool.on_invoke_tool(None, "{}") == "ok"

    replacement = SimpleNamespace(name="example", on_invoke_tool=AsyncMock())
    monkeypatch.setattr(streaming_tools, "_tool_provider_adapter_factories",
                        lambda _adapter: {"example": lambda: replacement})
    [rebuilt] = streaming_tools._adapt_tools_with_provider_adapter([tool], "test_adapter")
    with registered_policy_db.begin() as db:
        db.execute(text("DELETE FROM tool_policies WHERE tool_key = 'example'"))
    for bound in (tool, rebuilt):
        with pytest.raises(ValueError, match="Missing ToolPolicy.*example"):
            await bound.on_invoke_tool(None, "{}")
    invoke.assert_awaited_once()
    replacement.on_invoke_tool.assert_not_awaited()
