"""Unit tests for package-owned AGR curation provider mapping behavior."""

import importlib
import json
from pathlib import Path

import pytest
from agr_ai_curation_alliance.tools import agr_curation
from src.lib import identifier_validation
from src.lib.observability.tool_results import ToolOutcome, classify_tool_result


@pytest.fixture(autouse=True)
def _seed_runtime_identifier_prefixes(monkeypatch, tmp_path: Path):
    identifier_validation.load_prefixes.cache_clear()
    prefix_file = (
        tmp_path / "runtime" / "state" / "identifier_prefixes" / "identifier_prefixes.json"
    )
    prefix_file.parent.mkdir(parents=True, exist_ok=True)
    prefix_file.write_text(json.dumps({"prefixes": ["FB", "WB"]}), encoding="utf-8")
    monkeypatch.setenv("AGR_RUNTIME_ROOT", str(tmp_path / "runtime"))
    yield
    identifier_validation.load_prefixes.cache_clear()


def test_non_provider_method_does_not_require_mapping(monkeypatch):
    """Methods that do not fan out by provider should not fail on missing map."""
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", "missing file")

    result = agr_curation._ensure_provider_mappings("get_gene_by_id")

    assert result is None


@pytest.mark.parametrize("method", [
    "get_gene_by_exact_symbol", "search_genes", "search_genes_bulk",
    "get_allele_by_exact_symbol", "search_alleles", "search_alleles_bulk",
])
@pytest.mark.parametrize("load_error", ["private mapping path", None])
def test_provider_method_requires_mapping(monkeypatch, method, load_error):
    """Both a failed load and an empty taxon map block provider fanout."""
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", load_error)

    result = agr_curation._ensure_provider_mappings(method)

    assert result is not None
    assert result.status == "error"
    assert "Provider mappings are unavailable" in result.message
    assert "private" not in str(result)
    assert result.lookup_status == result.failure_classification == "blocked"
    assert classify_tool_result(result) == ToolOutcome(False, "lookup_provider_mapping_failed")


def test_provider_method_succeeds_when_mapping_present(monkeypatch):
    """Provider-fanout methods should proceed when mapping is available."""
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = agr_curation._ensure_provider_mappings("search_alleles")

    assert result is None


def test_tool_schema_requires_only_method():
    """With strict_mode=False, only 'method' is required (optional params are truly optional)."""
    schema = getattr(agr_curation.agr_curation_query, "params_json_schema", {}) or {}
    assert schema.get("required") == ["method"]
    properties = schema.get("properties") or {}
    assert "force" not in properties
    assert "force_reason" not in properties


def test_optional_arg_keys_are_derived_from_tool_contract():
    """Forwarded payload keys should be derived, not manually duplicated."""
    assert "gene_symbol" in agr_curation._AGR_QUERY_OPTIONAL_ARG_KEYS
    assert "allele_symbol" in agr_curation._AGR_QUERY_OPTIONAL_ARG_KEYS
    assert "method" not in agr_curation._AGR_QUERY_OPTIONAL_ARG_KEYS


def test_groq_wrapper_schema_uses_compact_required_fields():
    """Groq wrapper should expose an all-required compact schema."""
    tool = agr_curation.create_groq_agr_curation_query_tool()
    schema = getattr(tool, "params_json_schema", {}) or {}
    assert sorted((schema.get("properties") or {}).keys()) == ["method", "payload_json"]
    assert schema.get("required") == ["method", "payload_json"]


def test_groq_wrapper_forwards_payload_json(monkeypatch):
    """Groq wrapper should decode payload_json and pass kwargs to AGR query callable."""
    captured = {}

    def _fake_query(method, **kwargs):
        captured["method"] = method
        captured["kwargs"] = kwargs
        return agr_curation.AgrQueryResult(status="ok", data={"method": method})

    monkeypatch.setattr(agr_curation, "_AGR_QUERY_CALLABLE", _fake_query)
    tool = agr_curation.create_groq_agr_curation_query_tool()
    wrapped = agr_curation._unwrap_function_tool_callable(tool, "agr_curation_query_groq")

    result = wrapped(
        method="search_genes",
        payload_json='{"gene_symbol":"norpA","data_provider":"FB","limit":10}',
    )

    assert result.status == "ok"
    assert captured["method"] == "search_genes"
    assert captured["kwargs"]["gene_symbol"] == "norpA"
    assert captured["kwargs"]["data_provider"] == "FB"
    assert captured["kwargs"]["limit"] == 10
    assert captured["kwargs"]["allele_symbol"] is None


def _unwrap_function_tool(tool):
    """Extract decorated function from FunctionTool wrapper for unit testing."""
    return agr_curation._unwrap_function_tool_callable(tool, "agr_curation_query")


def test_missing_groups_file_does_not_expose_configuration(monkeypatch, caplog):
    """The host owns reporting when an invocation actually needs the map."""
    from src.lib.config import groups_loader as gl_module

    module = importlib.import_module("agr_ai_curation_alliance.tools.agr_curation")
    monkeypatch.setenv("GROUPS_CONFIG_PATH", "/tmp/does-not-exist-groups.yaml")
    gl_module.reset_cache()
    # Force DEFAULT_GROUPS_PATH to update for the reload
    monkeypatch.setattr(gl_module, "DEFAULT_GROUPS_PATH", gl_module._get_default_groups_path())
    reloaded = importlib.reload(module)

    assert reloaded.PROVIDER_TO_TAXON == {}
    assert reloaded._GROUP_MAPPING_LOAD_ERROR == "lookup_provider_mapping_failed"
    assert "does-not-exist" not in str(reloaded._provider_metadata_warnings())
    assert "does-not-exist" not in caplog.text
    assert all(getattr(record, "sentry_skip_event", False) for record in caplog.records
               if record.levelname in {"WARNING", "ERROR"})
    monkeypatch.delenv("GROUPS_CONFIG_PATH", raising=False)
    gl_module.reset_cache()
    importlib.reload(module)


def test_query_returns_db_not_configured_error(monkeypatch):
    """agr_curation_query should return clear error when DB resolver has no client."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class Resolver:
        @staticmethod
        def get_db_client():
            return None

        @staticmethod
        def get_connection_url():
            return None

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    result = query_fn(method="search_genes", gene_symbol="abc")

    assert result.status == "error"
    assert "not configured" in (result.message or "").lower()
    assert result.lookup_status == result.failure_classification == "blocked"
    assert classify_tool_result(result) == ToolOutcome(False)


def test_query_returns_runtime_unavailable_error_when_db_is_configured(monkeypatch):
    """agr_curation_query should distinguish configured DBs from missing runtime dependencies."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class Resolver:
        @staticmethod
        def get_db_client():
            return None

        @staticmethod
        def get_connection_url():
            return "postgresql://db.invalid:5432/agr"

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    result = query_fn(method="search_genes", gene_symbol="abc")

    assert result.status == "error"
    assert "configured" in (result.message or "").lower()
    assert "runtime" in (result.message or "").lower()
    assert result.lookup_status == result.failure_classification == "blocked"
    assert "db.invalid" not in str(result)
    assert classify_tool_result(str(result)) == ToolOutcome(False, "lookup_client_initialization_failed")


def test_query_returns_mapping_error_for_provider_methods(monkeypatch):
    """agr_curation_query should fail fast on provider methods when mapping is unavailable."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class Resolver:
        @staticmethod
        def get_db_client():
            return object()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", "missing groups.yaml")

    result = query_fn(method="search_genes", gene_symbol="abc")

    assert result.status == "error"
    assert "provider mappings are unavailable" in (result.message or "").lower()


def test_query_search_genes_bulk_returns_per_symbol_results(monkeypatch):
    """search_genes_bulk should return list-in/list-out payload in one tool call."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    class _Gene:
        def __init__(self, curie, symbol, name):
            self.primaryExternalId = curie
            self.geneSymbol = _Display(symbol)
            self.geneFullName = _Display(name)
            self.geneType = None

    gene_rows = {
        "FB:FBgn0000117": _Gene("FB:FBgn0000117", "crb", "crumbs"),
        "FB:FBgn0002942": _Gene("FB:FBgn0002942", "ninaE", "neither inactivation nor afterpotential E"),
    }

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            if entity_type != "gene" or taxon_curie != "NCBITaxon:7227":
                return []
            if search_pattern == "crb":
                return [{"entity_curie": "FB:FBgn0000117", "entity": "crb", "match_type": "exact"}]
            if search_pattern == "ninaE":
                return [{"entity_curie": "FB:FBgn0002942", "entity": "ninaE", "match_type": "exact"}]
            return []

        @staticmethod
        def get_gene(curie):
            return gene_rows.get(curie)

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["crb", "ninaE"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert result.count == 2
    assert result.data["method"] == "search_genes_bulk"
    assert result.data["requested_count"] == 2
    assert result.data["resolved_count"] == 2
    assert result.data["total_matches"] == 2
    assert result.data["resolved_input_count"] == 2
    assert result.data["unresolved_input_count"] == 0
    assert result.data["resolution_status"] == "resolved"
    assert len(result.data["items"]) == 2
    assert result.data["items"][0]["status"] == "resolved"
    assert result.data["items"][0]["count"] == 1
    assert result.data["items"][1]["status"] == "resolved"
    assert result.data["items"][1]["count"] == 1


def test_query_search_genes_bulk_all_not_found_is_no_matches(monkeypatch):
    """All-not-found gene bulk lookup should not look like entity resolution success."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = entity_type, search_pattern, taxon_curie, include_synonyms, limit
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["missing-a", "missing-b"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert result.count == 0
    assert result.lookup_status == "not_found"
    assert result.failure_classification == "not_found"
    assert result.data["requested_count"] == 2
    assert result.data["resolved_count"] == 0
    assert result.data["total_matches"] == 0
    assert result.data["resolution_status"] == "no_matches"
    assert result.data["status_counts"] == {"no_matches": 2}
    assert [item["status"] for item in result.data["items"]] == [
        "no_matches",
        "no_matches",
    ]
    assert [item["count"] for item in result.data["items"]] == [0, 0]


def test_search_genes_bulk_applies_symbol_soft_cap_and_warning(monkeypatch):
    """Oversized gene bulk lookup should process a deterministic prefix and warn."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)
    searched_symbols = []

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = entity_type, taxon_curie, include_synonyms, limit
            searched_symbols.append(search_pattern)
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "2")
    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["alpha", "beta", " gamma ", "alpha", "GAMMA", "gamma"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert result.warnings == ["bulk_symbol_cap_applied:2:4"]
    assert result.coverage == {"input_cap_skipped": ["gamma", "GAMMA"]}
    assert searched_symbols == ["alpha", "beta"]
    assert [item["input"] for item in result.data["items"]] == ["alpha", "beta"]
    assert result.data["requested_count"] == 2


def test_search_genes_bulk_under_symbol_soft_cap_has_no_cap_warning(monkeypatch):
    """Under-cap gene bulk lookup should keep processing and warning behavior unchanged."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)
    searched_symbols = []

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = entity_type, taxon_curie, include_synonyms, limit
            searched_symbols.append(search_pattern)
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "3")
    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["alpha", "beta"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert not [
        warning
        for warning in (result.warnings or [])
        if warning.startswith("bulk_symbol_cap_applied:")
    ]
    assert searched_symbols == ["alpha", "beta"]
    assert [item["input"] for item in result.data["items"]] == ["alpha", "beta"]
    assert result.data["requested_count"] == 2


@pytest.mark.parametrize("cap_value", ["not-an-int", "0", "-1"])
def test_bulk_symbol_soft_cap_invalid_env_fails_loudly(monkeypatch, cap_value):
    """Invalid cap configuration should surface instead of silently defaulting."""
    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", cap_value)

    with pytest.raises(ValueError):
        agr_curation._bulk_symbol_soft_cap()


@pytest.mark.parametrize("peer_status", ["no_matches", "transient_failure", "detail_failure"])
def test_query_search_genes_bulk_mixed_results_are_partial(monkeypatch, caplog, peer_status):
    """Only a source failure alongside a hit signals an operational problem."""
    from src.lib.observability.tool_results import classify_tool_result

    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    class _Gene:
        def __init__(self, curie, symbol, name):
            self.primaryExternalId = curie
            self.geneSymbol = _Display(symbol)
            self.geneFullName = _Display(name)
            self.geneType = None

    gene = _Gene("FB:FBgn0000117", "crb", "crumbs")

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if search_pattern == "private-query":
                if peer_status == "transient_failure":
                    raise TimeoutError("SELECT private_sql FROM private_provider")
                if peer_status == "detail_failure":
                    return [{"entity_curie": "FB:private", "entity": search_pattern}]
            if (
                entity_type == "gene"
                and taxon_curie == "NCBITaxon:7227"
                and search_pattern == "crb"
            ):
                return [{"entity_curie": "FB:FBgn0000117", "entity": "crb", "match_type": "exact"}]
            return []

        @staticmethod
        def get_gene(curie):
            if curie == "FB:private":
                raise TimeoutError("SELECT private_sql FROM private_provider")
            if curie == "FB:FBgn0000117":
                return gene
            return None

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["crb", "private-query"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert result.count == 1
    assert result.data["requested_count"] == 2
    assert result.data["resolved_count"] == 1
    assert result.data["resolved_input_count"] == 1
    assert result.data["unresolved_input_count"] == 1
    assert result.data["resolution_status"] == "partial"
    assert result.data["status_counts"] == {"resolved": 1, peer_status: 1}
    assert result.data["items"][0]["status"] == "resolved"
    assert result.data["items"][0]["results"][0]["symbol"] == "crb"
    assert result.data["items"][1]["status"] == peer_status
    assert result.data["items"][1]["count"] == 0
    assert result.lookup_status == "success"
    assert result.failure_classification is None
    failed = peer_status != "no_matches"
    assert result.data["items"][1]["coverage"]["source_failed"] is failed
    assert result.model_dump().get("partial_source_failure") is (True if failed else None)
    outcome = classify_tool_result(result)
    assert outcome.success
    assert outcome.operational_code == ("lookup_partial_source_failure" if failed else None)
    assert classify_tool_result(str(result)) == outcome
    assert "private-query" not in caplog.text
    assert "private_sql" not in caplog.text
    assert "private_provider" not in caplog.text


def test_query_search_genes_bulk_searches_spaced_symbols(monkeypatch):
    """Spaced bulk gene inputs should be queried rather than locally blocked."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def search_entities(*_args, **_kwargs):
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["bad one", "bad two"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert result.count == 0
    assert result.lookup_status == "not_found"
    assert result.failure_classification == "not_found"
    assert result.data["requested_count"] == 2
    assert result.data["resolved_count"] == 0
    assert result.data["resolution_status"] == "no_matches"
    assert result.data["status_counts"] == {"no_matches": 2}
    assert [item["status"] for item in result.data["items"]] == [
        "no_matches",
        "no_matches",
    ]
    assert all(item["lookup_status"] == "not_found" for item in result.data["items"])


def test_search_genes_bulk_uses_batched_detail_lookup(monkeypatch):
    """Gene bulk query should aggregate CURIE detail lookup into one batched call per taxon."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)
    captured = {"calls": []}

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type != "gene" or taxon_curie != "NCBITaxon:7227":
                return []
            if search_pattern == "crb":
                return [{"entity_curie": "FB:FBgn0000117", "entity": "crb", "match_type": "exact"}]
            if search_pattern == "ninaE":
                return [{"entity_curie": "FB:FBgn0002942", "entity": "ninaE", "match_type": "exact"}]
            return []

        @staticmethod
        def get_gene(_curie):
            raise AssertionError("Per-CURIE get_gene should not be used in batched bulk path")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    def _fake_batch_fetch(_db, curies, *, bulk_result_owns_reporting):
        assert bulk_result_owns_reporting
        captured["calls"].append(list(curies))
        return {
            "FB:FBgn0000117": {
                "curie": "FB:FBgn0000117",
                "symbol": "crb",
                "name": "crumbs",
                "taxon": "NCBITaxon:7227",
                "gene_type": "protein_coding_gene",
            },
            "FB:FBgn0002942": {
                "curie": "FB:FBgn0002942",
                "symbol": "ninaE",
                "name": "neither inactivation nor afterpotential E",
                "taxon": "NCBITaxon:7227",
                "gene_type": "protein_coding_gene",
            },
        }, {}

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(agr_curation, "_fetch_gene_details_bulk", _fake_batch_fetch)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["crb", "ninaE"],
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert len(captured["calls"]) == 1
    assert set(captured["calls"][0]) == {"FB:FBgn0000117", "FB:FBgn0002942"}
    assert result.data["items"][0]["results"][0]["name"] == "crumbs"
    assert result.data["items"][1]["results"][0]["symbol"] == "ninaE"


def test_search_genes_uses_batched_detail_lookup(monkeypatch):
    """Single gene search should batch detail lookup instead of per-CURIE fetches."""
    query_fn = _unwrap_function_tool(agr_curation.agr_curation_query)
    captured = {"calls": []}

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type != "gene" or taxon_curie != "NCBITaxon:7227" or search_pattern != "Actin":
                return []
            return [
                {"entity_curie": "FB:FBgn0000044", "entity": "Actin", "match_type": "exact"},
                {"entity_curie": "FB:FBgn0000046", "entity": "Actin", "match_type": "exact"},
            ]

        @staticmethod
        def get_gene(_curie):
            raise AssertionError("Per-CURIE get_gene should not be used in single search path")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    def _fake_batch_fetch(_db, curies):
        captured["calls"].append(list(curies))
        return {
            "FB:FBgn0000044": {
                "curie": "FB:FBgn0000044",
                "symbol": "Act57B",
                "name": "Actin 57B",
                "taxon": "NCBITaxon:7227",
                "gene_type": "protein_coding_gene",
            },
            "FB:FBgn0000046": {
                "curie": "FB:FBgn0000046",
                "symbol": "Act87E",
                "name": "Actin 87E",
                "taxon": "NCBITaxon:7227",
                "gene_type": "protein_coding_gene",
            },
        }, {}

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)
    monkeypatch.setattr(agr_curation, "_fetch_gene_details_bulk", _fake_batch_fetch)

    result = query_fn(
        method="search_genes",
        gene_symbol="Actin",
        data_provider="FB",
        limit=10,
    )

    assert result.status == "ok"
    assert captured["calls"] == [["FB:FBgn0000044", "FB:FBgn0000046"]]
    assert [entry["symbol"] for entry in result.data] == ["Act57B", "Act87E"]


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_raises", [False, True])
async def test_groq_partial_outage_reports_once_per_fresh_lookup(monkeypatch, reporter_raises):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from src.lib.observability import tool_results
    from tests.sdk_tool_context_support import tool_context

    class DB:
        def search_entities(self, search_pattern, **kwargs):
            if search_pattern == "hit":
                return [{"entity_curie": "FB:1", "entity": "hit"}]
            raise TimeoutError("SELECT private_sql FROM private_provider")

        def get_gene(self, curie):
            return SimpleNamespace(primaryExternalId=curie)

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=DB))
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)
    report = Mock(return_value=True, side_effect=RuntimeError("private reporter") if reporter_raises else None)
    monkeypatch.setattr(tool_results, "report_runtime_exception", report)
    state = tool_results.ToolFailureState()
    tool = agr_curation.create_groq_agr_curation_query_tool()

    async def invoke(call_id, **view):
        payload = {"gene_symbols": ["hit", "private-query"], "data_provider": "FB", **view}
        args = json.dumps({"method": "search_genes_bulk", "payload_json": json.dumps(payload)})
        output = await tool.on_invoke_tool(tool_context(tool.name, args, tool_call_id=call_id), args)
        outcome = tool_results.classify_tool_result(output)
        assert outcome.success and outcome.operational_code == "lookup_partial_source_failure"
        state.capture(code=outcome.operational_code, tool_name=tool.name,
                      invocation_id=call_id, trace_id=None, session_id=None)
        result = tool_results.result_mapping(output)
        assert result is not None
        return result

    full = await invoke("full")
    detail = await invoke("detail", detail_path="data.items.0")
    assert json.loads(detail["detail"]["content"]) == full["data"]["items"][0]
    page = await invoke("page", result_offset=1, result_sha256=detail["result_sha256"])
    assert page["count"] == full["count"] == 1
    assert page["data"]["items"] == full["data"]["items"][1:]
    stale = await invoke("stale", result_sha256="stale")
    assert stale["status"] == "invalid_request" and stale["error_code"] == "stale_result_cursor"
    invalid = await invoke("invalid", result_offset=-1)
    assert invalid["error_code"] == "invalid_result_cursor"
    assert report.call_count == 5
    assert all(call.kwargs["include_request"] is False for call in report.call_args_list)
    assert "private" not in repr(report.call_args_list)


@pytest.mark.parametrize("view", [{"result_offset": 0}, {"detail_path": "message"}, {"result_sha256": "stale"}])
def test_groq_configuration_failure_survives_fresh_lookup_views(monkeypatch, view):
    from types import SimpleNamespace

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=object))
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {})
    tool = agr_curation.create_groq_agr_curation_query_tool()
    wrapped = agr_curation._unwrap_function_tool_callable(tool, "agr_curation_query_groq")
    output = wrapped(method="search_genes", payload_json=json.dumps(view))
    assert classify_tool_result(output) == ToolOutcome(False, "lookup_provider_mapping_failed")
    if "result_sha256" in view:
        assert output["error_code"] == "stale_result_cursor"


def test_groq_wrapper_pages_unicode_and_preserves_full_capture(monkeypatch):
    from src.lib.openai_agents.tool_result_bounds import full_tool_results_requested

    data = [{"id": i, "text": "β😀表达" * 10} for i in range(30)]
    complete = agr_curation.AgrQueryResult(status="ok", data=data)
    monkeypatch.setattr(agr_curation, "_AGR_QUERY_CALLABLE", lambda **kwargs: complete)
    tool = agr_curation.create_groq_agr_curation_query_tool()
    invoke = agr_curation._unwrap_function_tool_callable(tool, "agr_curation_query_groq")
    result = invoke(method="search_genes", payload_json="{}")
    rows = result.data
    assert rows == data
    with full_tool_results_requested():
        assert invoke(method="search_genes", payload_json="{}") is complete
    invalid = invoke(method="search_genes", payload_json='{"result_offset": -1}')
    assert invalid["error_code"] == "invalid_result_cursor"


def test_groq_wrapper_reads_oversized_record_exactly_and_checks_hash(monkeypatch):
    import json
    import hashlib
    from agr_ai_curation_runtime.tool_result_bounds import canonical_json

    data = [{"id": "gene", "text": "β😀表达" * 1000}]
    complete = agr_curation.AgrQueryResult(status="ok", data=data)
    monkeypatch.setattr(agr_curation, "_AGR_QUERY_CALLABLE", lambda **kwargs: complete)
    invoke = agr_curation._unwrap_function_tool_callable(
        agr_curation.create_groq_agr_curation_query_tool(), "agr_curation_query_groq",
    )
    first = invoke(method="search_genes", payload_json="{}")
    assert first is complete
    view = {"detail_path": "data.0", "result_sha256": hashlib.sha256(canonical_json(complete).encode()).hexdigest()}
    parts = []
    while True:
        result = invoke(method="search_genes", payload_json=json.dumps(view))
        detail = result["detail"]
        parts.append(detail["content"])
        if detail["complete"]:
            break
        view["detail_cursor"] = detail["next_cursor"]
    assert "".join(parts) == canonical_json(data[0])
    data[0]["text"] = "changed"
    assert invoke(method="search_genes", payload_json=json.dumps(view))["error_code"] == "stale_result_cursor"
