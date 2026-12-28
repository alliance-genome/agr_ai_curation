"""Query-path tests for package-owned agr_curation_query gene/allele branches."""

from types import SimpleNamespace


from agr_ai_curation_alliance.tools import agr_curation


def _unwrap_query_function(tool):
    """Extract wrapped agr_curation_query callable for direct unit testing."""
    return agr_curation._unwrap_function_tool_callable(tool, "agr_curation_query")


def test_get_gene_by_exact_symbol_branches(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    gene = SimpleNamespace(
        primaryExternalId="BAD:0001",
        geneSymbol=_Display("crb"),
        geneFullName=_Display("crumbs"),
        geneType={"name": "protein_coding_gene"},
    )

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "gene" and taxon_curie == "NCBITaxon:7227":
                return [{"entity_curie": "BAD:0001", "entity": entity_names[0]}]
            return []

        @staticmethod
        def get_gene(_curie):
            return gene

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227", "WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("FB:"))

    missing = query_fn(method="get_gene_by_exact_symbol")
    assert missing.status == "error"
    assert "requires gene_symbol" in (missing.message or "")

    unknown_provider = query_fn(
        method="get_gene_by_exact_symbol",
        gene_symbol="crb",
        data_provider="BAD",
    )
    assert unknown_provider.status == "error"
    assert "Unknown data_provider" in (unknown_provider.message or "")

    prefixed = query_fn(method="get_gene_by_exact_symbol", gene_symbol="FB:crb")
    assert prefixed.status == "ok"
    assert prefixed.count == 1
    assert prefixed.data[0]["taxon"] == "NCBITaxon:7227"
    assert "invalid_curie_prefixes:1" in (prefixed.warnings or [])


def test_get_gene_by_exact_symbol_detail_fetch_failure_is_transient(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "gene" and taxon_curie == "NCBITaxon:6239":
                return [{"entity_curie": "WB:WBGene00000001", "entity": entity_names[0]}]
            return []

        @staticmethod
        def get_gene(_curie):
            raise TimeoutError("detail timeout")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})

    result = query_fn(
        method="get_gene_by_exact_symbol",
        gene_symbol="unc-54",
        data_provider="WB",
    )

    assert result.status == "ok"
    assert result.lookup_status == "transient"
    assert result.failure_classification == "transient"
    assert result.lookup_attempts[0]["lookup_status"] == "success"
    assert result.lookup_attempts[0]["resolved_id"] == "WB:WBGene00000001"
    assert result.lookup_attempts[0]["resolved_label"] == "unc-54"
    detail_attempt = result.lookup_attempts[1]
    assert detail_attempt["lookup_status"] == "transient"
    assert detail_attempt["attempted_query"]["lookup_stage"] == "fetch_gene_details"
    assert detail_attempt["attempted_query"]["gene_id"] == "WB:WBGene00000001"
    assert detail_attempt["target_projection"]["resolved_id"] == "WB:WBGene00000001"
    assert detail_attempt["error"]["type"] == "TimeoutError"


def test_get_gene_by_exact_symbol_filters_obsolete_internal_gene_rows(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    # Keep the retired/internal Crumbs row in the fixture to mirror live FlyBase
    # history. The resolver must ignore it and return the current corpus-backed
    # crb identity, FB:FBgn0259685.
    old_gene = SimpleNamespace(
        primaryExternalId="FB:FBgn0000368",
        geneSymbol=_Display("crb"),
        geneFullName=_Display("crumbs"),
        geneType={"name": "gene"},
        obsolete=True,
        internal=True,
    )
    current_gene = SimpleNamespace(
        primaryExternalId="FB:FBgn0259685",
        geneSymbol=_Display("crb"),
        geneFullName=_Display("crumbs"),
        geneType={"name": "protein_coding_gene"},
        obsolete=False,
        internal=False,
    )

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            _ = entity_names
            if entity_type == "gene" and taxon_curie == "NCBITaxon:7227":
                return [
                    {"entity_curie": "FB:FBgn0000368", "entity": "crb"},
                    {"entity_curie": "FB:FBgn0259685", "entity": "crb"},
                ]
            return []

        @staticmethod
        def get_gene(curie):
            return {
                "FB:FBgn0000368": old_gene,
                "FB:FBgn0259685": current_gene,
            }.get(curie)

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)

    result = query_fn(
        method="get_gene_by_exact_symbol",
        gene_symbol="crb",
        data_provider="FB",
    )

    assert result.status == "ok"
    assert result.count == 1
    assert result.lookup_status == "success"
    assert result.data[0]["curie"] == "FB:FBgn0259685"


def test_search_genes_detail_fetch_failure_is_transient(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type == "gene" and taxon_curie == "NCBITaxon:6239":
                return [
                    {
                        "entity_curie": "WB:WBGene00000001",
                        "entity": search_pattern,
                        "match_type": "exact",
                    }
                ]
            return []

        @staticmethod
        def get_gene(_curie):
            raise TimeoutError("detail timeout")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)
    result = query_fn(
        method="search_genes",
        gene_symbol="unc-54",
        data_provider="WB",
    )

    assert result.status == "ok"
    assert result.count == 0
    assert result.lookup_status == "transient"
    assert result.failure_classification == "transient"
    assert result.lookup_attempts[0]["lookup_status"] == "success"
    detail_attempt = result.lookup_attempts[1]
    assert detail_attempt["lookup_status"] == "transient"
    assert detail_attempt["attempted_query"]["lookup_stage"] == "fetch_gene_details"
    assert detail_attempt["attempted_query"]["gene_id"] == "WB:WBGene00000001"
    assert detail_attempt["target_projection"]["resolved_id"] == "WB:WBGene00000001"
    assert detail_attempt["target_projection"]["resolved_label"] == "unc-54"
    assert detail_attempt["error"]["type"] == "TimeoutError"


def test_search_genes_filters_obsolete_internal_gene_rows(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    # Keep the retired/internal Crumbs row in the fixture to mirror live FlyBase
    # history. The resolver must ignore it and return the current corpus-backed
    # crb identity, FB:FBgn0259685.
    old_gene = SimpleNamespace(
        primaryExternalId="FB:FBgn0000368",
        geneSymbol=_Display("crb"),
        geneFullName=_Display("crumbs"),
        taxon="NCBITaxon:7227",
        geneType={"name": "gene"},
        obsolete=True,
        internal=True,
    )
    current_gene = SimpleNamespace(
        primaryExternalId="FB:FBgn0259685",
        geneSymbol=_Display("crb"),
        geneFullName=_Display("crumbs"),
        taxon="NCBITaxon:7227",
        geneType={"name": "protein_coding_gene"},
        obsolete=False,
        internal=False,
    )

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = search_pattern, include_synonyms, limit
            if entity_type == "gene" and taxon_curie == "NCBITaxon:7227":
                return [
                    {
                        "entity_curie": "FB:FBgn0000368",
                        "entity": "crumbs",
                        "match_type": "exact",
                    },
                    {
                        "entity_curie": "FB:FBgn0259685",
                        "entity": "crumbs",
                        "match_type": "exact",
                    },
                ]
            return []

        @staticmethod
        def get_gene(curie):
            return {
                "FB:FBgn0000368": old_gene,
                "FB:FBgn0259685": current_gene,
            }.get(curie)

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)
    result = query_fn(
        method="search_genes",
        gene_symbol="Crumbs",
        data_provider="FB",
    )

    assert result.status == "ok"
    assert result.count == 1
    assert result.lookup_status == "success"
    assert result.data[0]["curie"] == "FB:FBgn0259685"


def test_search_genes_records_batch_setup_failure_when_retry_succeeds(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    gene = SimpleNamespace(
        primaryExternalId="WB:WBGene00000001",
        geneSymbol=_Display("unc-54"),
        geneFullName=_Display("myosin heavy chain"),
        taxon="NCBITaxon:6239",
        geneType={"name": "protein_coding_gene"},
    )

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type == "gene" and taxon_curie == "NCBITaxon:6239":
                return [
                    {
                        "entity_curie": "WB:WBGene00000001",
                        "entity": search_pattern,
                        "match_type": "exact",
                    }
                ]
            return []

        @staticmethod
        def create_session():
            raise RuntimeError("session factory down")

        @staticmethod
        def get_gene(_curie):
            return gene

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)
    result = query_fn(
        method="search_genes",
        gene_symbol="unc-54",
        data_provider="WB",
    )

    assert result.status == "ok"
    assert result.count == 1
    assert result.lookup_status == "success"
    assert result.data[0]["symbol"] == "unc-54"
    detail_attempt = result.lookup_attempts[1]
    assert detail_attempt["lookup_status"] == "transient"
    assert detail_attempt["attempted_query"]["lookup_stage"] == "batch_setup_gene_details"
    assert detail_attempt["attempted_query"]["retry_strategy"] == "per_curie"
    assert detail_attempt["attempted_query"]["gene_id"] == "WB:WBGene00000001"
    assert detail_attempt["error"]["type"] == "RuntimeError"


def test_search_genes_bulk_detail_fetch_failure_is_transient(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type == "gene" and taxon_curie == "NCBITaxon:6239":
                return [
                    {
                        "entity_curie": "WB:WBGene00000001",
                        "entity": search_pattern,
                        "match_type": "exact",
                    }
                ]
            return []

        @staticmethod
        def get_gene(_curie):
            raise TimeoutError("detail timeout")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)
    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["unc-54"],
        data_provider="WB",
    )

    item = result.data["items"][0]
    assert result.data["resolution_status"] == "detail_failure"
    assert item["status"] == "detail_failure"
    assert item["count"] == 0
    assert item["lookup_status"] == "transient"
    assert item["failure_classification"] == "detail_failure"
    detail_attempt = item["lookup_attempts"][1]
    assert detail_attempt["lookup_status"] == "transient"
    assert detail_attempt["attempted_query"]["lookup_stage"] == "fetch_gene_details"
    assert detail_attempt["attempted_query"]["gene_id"] == "WB:WBGene00000001"
    assert detail_attempt["error"]["type"] == "TimeoutError"


def test_search_genes_bulk_search_failure_is_transient_failure(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = entity_type, search_pattern, taxon_curie, include_synonyms, limit
            raise TimeoutError("search timeout")

        @staticmethod
        def get_gene(_curie):
            raise AssertionError("search failure should not fetch details")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["unc-54"],
        data_provider="WB",
    )

    item = result.data["items"][0]
    assert result.count == 0
    assert result.lookup_status == "transient"
    assert result.data["resolution_status"] == "transient_failure"
    assert result.data["status_counts"] == {"transient_failure": 1}
    assert item["status"] == "transient_failure"
    assert item["count"] == 0
    assert item["lookup_status"] == "transient"
    assert item["failure_classification"] == "transient"
    assert item["lookup_attempts"][0]["error"]["type"] == "TimeoutError"


def test_search_genes_queries_symbols_without_local_validation(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    gene = SimpleNamespace(
        primaryExternalId="BAD:0002",
        geneSymbol=_Display("unc-54"),
        geneFullName=_Display("myosin heavy chain"),
    )

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type != "gene":
                return []
            if taxon_curie == "NCBITaxon:6239":
                return [{"entity_curie": "BAD:0002", "entity": search_pattern, "match_type": "exact"}]
            raise RuntimeError("taxon failed")

        @staticmethod
        def get_gene(curie):
            if curie == "BAD:0002":
                return gene
            return None

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239", "FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "enrich_with_match_context", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("WB:"))

    spaced = query_fn(method="search_genes", gene_symbol="bad symbol", data_provider="WB")
    assert spaced.status == "ok"
    assert spaced.count == 1
    assert spaced.lookup_attempts[0]["attempted_query"]["gene_symbol"] == "bad symbol"

    unknown_provider = query_fn(
        method="search_genes",
        gene_symbol="unc-54",
        data_provider="BAD",
    )
    assert unknown_provider.status == "error"
    assert "Unknown data_provider" in (unknown_provider.message or "")

    success = query_fn(method="search_genes", gene_symbol="unc-54", include_synonyms=True, limit=5)
    assert success.status == "ok"
    assert success.count == 1
    assert success.data[0]["symbol"] == "unc-54"
    assert "invalid_curie_prefixes:1" in (success.warnings or [])


def test_allele_exact_paths(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class _Display:
        def __init__(self, text):
            self.displayText = text

    allele = SimpleNamespace(
        primaryExternalId="BAD:0003",
        alleleSymbol=_Display("Arx<tm1Gldn>"),
        alleleFullName=_Display("targeted mutation, Jackson"),
        taxon="NCBITaxon:10090",
    )

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "allele" and taxon_curie == "NCBITaxon:10090":
                return [
                    {"entity_curie": "BAD:0003", "entity": entity_names[0]},
                    {"entity_curie": "BAD:0003", "entity": entity_names[0]},
                ]
            return []

        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type == "allele" and taxon_curie == "NCBITaxon:10090":
                return [{"entity_curie": "BAD:0003", "entity": search_pattern, "match_type": "exact"}]
            return []

        @staticmethod
        def get_allele_candidate_details(identifiers):
            if "BAD:0003" in identifiers:
                return [
                    {
                        "curie": allele.primaryExternalId,
                        "symbol": allele.alleleSymbol.displayText,
                        "name": allele.alleleFullName.displayText,
                        "taxon": allele.taxon,
                        "synonyms": [],
                        "functional_impacts": [],
                        "mutation_types": [],
                        "genes": [],
                        "annotations_capped": [],
                    }
                ]
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"MGI": "NCBITaxon:10090"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:10090": "MGI"})
    monkeypatch.setattr(agr_curation, "enrich_with_match_context", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("MGI:"))

    missing_exact = query_fn(method="get_allele_by_exact_symbol")
    assert missing_exact.status == "error"

    unknown_provider = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="Arx<tm1Gldn>",
        data_provider="BAD",
    )
    assert unknown_provider.status == "error"
    assert "Unknown data_provider" in (unknown_provider.message or "")

    exact = query_fn(method="get_allele_by_exact_symbol", allele_symbol="Arx<tm1Gldn>", data_provider="MGI",
                     allele_attribution="fixture lab")
    assert exact.coverage["discovered_count"] == 1
    assert exact.coverage["unsupported_hints"] == ["allele_attribution"]
    assert "Unsupported hints for this attempt: allele_attribution" in exact.message
    assert exact.status == "ok"
    assert exact.count == 1
    assert exact.data[0]["matched_variant"] == "Arx<tm1Gldn>"
    assert "invalid_curie_prefixes:1" in (exact.warnings or [])



def test_get_allele_by_exact_symbol_detail_fetch_failure_is_transient(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "allele" and taxon_curie == "NCBITaxon:6239":
                return [{"entity_curie": "WB:WBVar00000001", "entity": entity_names[0]}]
            return []

        @staticmethod
        def get_allele_candidate_details(_identifiers):
            raise TimeoutError("detail timeout")

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})

    result = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="e1370",
        data_provider="WB",
    )

    assert result.status == "ok"
    assert result.lookup_status == "transient"
    assert result.failure_classification == "transient"
    assert result.coverage["source_failed"]
    assert result.coverage["detail_missing_count"] == 1
    assert result.lookup_attempts[0]["lookup_status"] == "transient"
    assert result.lookup_attempts[0]["candidate_count"] == 0
    assert "resolved_id" not in result.lookup_attempts[0]
    assert "1 match(es) could not be verified as active" in result.lookup_attempts[0]["explanation"]
    detail_attempt = result.lookup_attempts[1]
    assert detail_attempt["lookup_status"] == "transient"
    assert detail_attempt["attempted_query"]["lookup_stage"] == "fetch_allele_details"
    assert detail_attempt["attempted_query"]["allele_id"] == "WB:WBVar00000001"
    assert "target_projection" not in detail_attempt
    assert "resolved_id" not in detail_attempt
    assert "resolved_label" not in detail_attempt
    assert detail_attempt["error"]["type"] == "TimeoutError"
    assert detail_attempt["error"]["category"] == "timeout"


def test_get_allele_by_exact_symbol_excludes_obsolete_and_internal_consistently_with_get_allele_by_id(
    monkeypatch,
):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "allele" and taxon_curie == "NCBITaxon:7227":
                if entity_names == ["vg<sup>1</sup>"]:
                    # Live Alliance DB maps vg<sup>1</sup> to obsolete+internal FB:FBal0017868.
                    return [
                        {
                            "entity_curie": "FB:FBal0017868",
                            "is_obsolete": False,
                            "entity": "vg<sup>1</sup>",
                        }
                    ]
                if entity_names == ["mixed<sup>1</sup>"]:
                    return [
                        {
                            "entity_curie": "FB:FBal0017868",
                            "is_obsolete": False,
                            "entity": "mixed<sup>1</sup>",
                        },
                        {
                            "entity_curie": "FB:FBal0000002",
                            "is_obsolete": True,
                            "entity": "mixed<sup>1</sup>",
                        },
                        {
                            "entity_curie": "FB:FBal0000003",
                            "is_obsolete": False,
                            "entity": "mixed<sup>1</sup>",
                        },
                    ]
            return []

        @staticmethod
        def get_allele_candidate_details(identifiers):
            # Active/public contract: excludes FB:FBal0017868 (obsolete=True, internal=True).
            if "FB:FBal0000003" in identifiers:
                return [
                    {
                        "curie": "FB:FBal0000003",
                        "symbol": "mixed<sup>1</sup>",
                        "name": "active allele",
                        "taxon": "NCBITaxon:7227",
                        "synonyms": [],
                        "functional_impacts": [],
                        "mutation_types": [],
                        "genes": [],
                        "annotations_capped": [],
                    }
                ]
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"FB": "NCBITaxon:7227"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:7227": "FB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("FB:"))

    exact = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="vg<sup>1</sup>",
        data_provider="FB",
    )
    by_id = query_fn(method="get_allele_by_id", allele_id="FB:FBal0017868")

    assert exact.status == "ok"
    assert exact.count == 0
    assert exact.data == []
    assert exact.lookup_status == "not_found"
    assert by_id.lookup_status == "not_found"
    assert exact.coverage["discovered_count"] == 0
    assert exact.coverage["returned_count"] == 0
    assert exact.coverage["detail_missing_count"] == 0
    assert exact.coverage["source_failed"] is False
    assert exact.lookup_attempts[0]["lookup_status"] == "not_found"
    assert "resolved_id" not in exact.lookup_attempts[0]
    assert "Excluded 1 obsolete or internal match(es)." in exact.lookup_attempts[0]["explanation"]

    mixed = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="mixed<sup>1</sup>",
        data_provider="FB",
    )
    assert mixed.status == "ok"
    assert mixed.lookup_status == "success"
    assert mixed.count == 1
    assert [row["curie"] for row in mixed.data] == ["FB:FBal0000003"]
    assert mixed.coverage["discovered_count"] == 1
    assert mixed.coverage["detail_missing_count"] == 0
    assert "Excluded 2 obsolete or internal match(es)." in mixed.lookup_attempts[0]["explanation"]


def test_get_allele_by_exact_symbol_excludes_internal_symbol_annotations_and_handles_taxon_mismatch(
    monkeypatch,
):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type != "allele":
                return []
            if entity_names == ["secret_internal<sup>1</sup>"] and taxon_curie == "NCBITaxon:7227":
                return [
                    {"entity_curie": "FB:FBal0000010", "is_obsolete": False, "entity": "secret_internal<sup>1</sup>"},
                    {"entity_curie": "FB:FBal0000011", "is_obsolete": False, "entity": "secret_internal<sup>1</sup>"},
                ]
            if entity_names == ["cross<sup>1</sup>"]:
                # Returned under mouse first (taxon mismatch), then under fly (true taxon).
                return [{"entity_curie": "FB:FBal0000012", "is_obsolete": False, "entity": "cross<sup>1</sup>"}]
            return []

        @staticmethod
        def get_allele_candidate_details(identifiers):
            rows = {
                # Active allele whose only symbol annotation is internal -> public symbol is None.
                "FB:FBal0000010": {
                    "curie": "FB:FBal0000010",
                    "symbol": None,
                    "name": "internal symbol only",
                    "taxon": "NCBITaxon:7227",
                },
                # Active allele matched via an internal symbol annotation; public symbol differs.
                "FB:FBal0000011": {
                    "curie": "FB:FBal0000011",
                    "symbol": "public_other<sup>1</sup>",
                    "name": "different public symbol",
                    "taxon": "NCBITaxon:7227",
                },
                "FB:FBal0000012": {
                    "curie": "FB:FBal0000012",
                    "symbol": "cross<sup>1</sup>",
                    "name": "fly allele",
                    "taxon": "NCBITaxon:7227",
                },
            }
            return [rows[curie] for curie in identifiers if curie in rows]

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(
        agr_curation,
        "PROVIDER_TO_TAXON",
        {"MGI": "NCBITaxon:10090", "FB": "NCBITaxon:7227"},
    )
    monkeypatch.setattr(
        agr_curation,
        "TAXON_TO_PROVIDER",
        {"NCBITaxon:10090": "MGI", "NCBITaxon:7227": "FB"},
    )
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("FB:"))

    internal_only = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="secret_internal<sup>1</sup>",
        data_provider="FB",
    )
    assert internal_only.status == "ok"
    assert internal_only.lookup_status == "not_found"
    assert internal_only.count == 0
    assert internal_only.data == []
    assert "Excluded 2 obsolete or internal match(es)." in internal_only.lookup_attempts[0]["explanation"]

    # Multi-taxon scan: mouse sees taxon mismatch (must not poison seen_curies or inactive count),
    # then fly verifies and resolves FB:FBal0000012 cleanly.
    cross = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="cross<sup>1</sup>",
    )
    assert cross.status == "ok"
    assert cross.lookup_status == "success"
    assert cross.count == 1
    assert [row["curie"] for row in cross.data] == ["FB:FBal0000012"]
    assert "Excluded" not in cross.lookup_attempts[0]["explanation"]
    assert cross.lookup_attempts[0]["lookup_status"] == "not_found"
    assert cross.lookup_attempts[1]["lookup_status"] == "success"


def test_get_allele_by_exact_symbol_partial_detail_failure_reports_transient_without_false_resolution(
    monkeypatch,
):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            if entity_type == "allele" and taxon_curie == "NCBITaxon:6239":
                return [
                    {"entity_curie": "WB:WBVar00000001", "is_obsolete": False, "entity": entity_names[0]},
                    {"entity_curie": "WB:WBVar00000002", "is_obsolete": False, "entity": entity_names[0]},
                ]
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("WB:"))
    monkeypatch.setattr(
        agr_curation,
        "_fetch_allele_details_bulk",
        lambda _db, _curies: (
            {
                "WB:WBVar00000001": {
                    "curie": "WB:WBVar00000001",
                    "symbol": "e1370",
                    "name": "active allele",
                    "taxon": "NCBITaxon:6239",
                }
            },
            {
                "WB:WBVar00000002": [
                    {
                        "lookup_status": "transient",
                        "error": TimeoutError("synthetic-private-detail-value"),
                    }
                ]
            },
        ),
    )

    result = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="e1370",
        data_provider="WB",
    )
    assert result.status == "ok"
    assert result.lookup_status == "transient"
    assert result.failure_classification == "transient"
    assert result.count == 1
    assert [row["curie"] for row in result.data] == ["WB:WBVar00000001"]
    assert result.coverage["source_failed"] is True
    assert result.coverage["discovered_count"] == 2
    assert result.coverage["detail_missing_count"] == 1
    assert result.lookup_attempts[0]["lookup_status"] == "transient"
    assert result.lookup_attempts[0]["candidate_count"] == 1
    assert "resolved_id" not in result.lookup_attempts[0]
    assert "verified 1 active candidate(s), while 1 match(es) could not be verified as active" in (
        result.lookup_attempts[0]["explanation"]
    )
    detail_attempt = result.lookup_attempts[1]
    assert detail_attempt["attempted_query"]["allele_id"] == "WB:WBVar00000002"
    assert "target_projection" not in detail_attempt
    assert "resolved_id" not in detail_attempt
    assert "resolved_label" not in detail_attempt
    assert "could not complete" in (result.explanation or "")
    assert "resolved" not in (result.explanation or "").lower()
    assert [p["projection_status"] for p in (result.result_projections or [])] == ["candidate"]
    assert "secret" not in str(result.lookup_attempts)


def test_get_allele_by_exact_symbol_honors_explicit_taxon_id_and_rejects_conflict(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)
    queried_taxa = []

    class FakeDb:
        @staticmethod
        def map_entity_names_to_curies(entity_type, entity_names, taxon_curie):
            queried_taxa.append(taxon_curie)
            if entity_type == "allele" and taxon_curie == "NCBITaxon:6239" and entity_names == ["e1370"]:
                return [{"entity_curie": "WB:WBVar00000001", "is_obsolete": False, "entity": "e1370"}]
            return []

        @staticmethod
        def get_allele_candidate_details(identifiers):
            if "WB:WBVar00000001" in identifiers:
                return [
                    {
                        "curie": "WB:WBVar00000001",
                        "symbol": "e1370",
                        "name": "worm allele",
                        "taxon": "NCBITaxon:6239",
                    }
                ]
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(
        agr_curation,
        "PROVIDER_TO_TAXON",
        {"WB": "NCBITaxon:6239", "FB": "NCBITaxon:7227"},
    )
    monkeypatch.setattr(
        agr_curation,
        "TAXON_TO_PROVIDER",
        {"NCBITaxon:6239": "WB", "NCBITaxon:7227": "FB"},
    )
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda curie: curie.startswith("WB:"))

    fly_only = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="e1370",
        taxon_id="NCBITaxon:7227",
    )
    assert fly_only.status == "ok"
    assert fly_only.lookup_status == "not_found"
    assert fly_only.count == 0
    assert fly_only.data == []
    assert queried_taxa == ["NCBITaxon:7227"]

    worm_only = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="e1370",
        taxon_id="NCBITaxon:6239",
    )
    assert worm_only.status == "ok"
    assert worm_only.lookup_status == "success"
    assert worm_only.count == 1
    assert [row["curie"] for row in worm_only.data] == ["WB:WBVar00000001"]

    conflict = query_fn(
        method="get_allele_by_exact_symbol",
        allele_symbol="e1370",
        data_provider="WB",
        taxon_id="NCBITaxon:7227",
    )
    assert conflict.status == "error"
    assert conflict.lookup_status == "blocked"
    assert "conflicts with data_provider" in (conflict.message or "")


def test_fuzzy_allele_synthetic_attempt_does_not_claim_identity_resolution():
    row = {"curie": "FB:FBti0099824", "symbol": "NFAT insertion", "matched_on": "NFAT-GFP", "match_type": "fuzzy_synonym"}
    result = agr_curation._lookup_response(
        method="search_alleles", data=[row], count=1,
        attempted_query={"method": "search_alleles", "allele_symbol": "Nfa-g"},
    )
    attempt = result.lookup_attempts[0]
    assert attempt["lookup_status"] == "ambiguous"
    assert attempt["target_projection"]["projection_status"] == "candidate"
    assert "resolved_id" not in attempt and "resolved_label" not in attempt
    assert "unconfirmed candidates" in attempt["explanation"]
    assert "resolved 'Nfa-g'" not in attempt["explanation"]
    failed = {"lookup_status": "transient", "explanation": "First search timed out."}
    result = agr_curation._lookup_response(
        method="search_alleles", data=[row], count=1, attempts=[failed],
    )
    assert result.lookup_attempts == [failed]


def test_search_genes_bulk_caps_total_matches_and_reports_truncation(monkeypatch):
    query_fn = _unwrap_query_function(agr_curation.agr_curation_query)

    per_symbol = 250

    class FakeDb:
        @staticmethod
        def search_entities(entity_type, search_pattern, taxon_curie, include_synonyms, limit):
            _ = include_synonyms, limit
            if entity_type == "gene" and taxon_curie == "NCBITaxon:6239":
                return [
                    {
                        "entity_curie": f"WB:WBGene{search_pattern}{index:05d}",
                        "entity": search_pattern,
                        "match_type": "contains",
                    }
                    for index in range(per_symbol)
                ]
            return []

    class Resolver:
        @staticmethod
        def get_db_client():
            return FakeDb()

    def fake_fetch_gene_details_bulk(_db, curies, *, bulk_result_owns_reporting):
        assert bulk_result_owns_reporting
        details = {
            curie: {"curie": curie, "symbol": curie, "name": curie}
            for curie in curies
        }
        return details, {}

    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: Resolver())
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"WB": "NCBITaxon:6239"})
    monkeypatch.setattr(agr_curation, "TAXON_TO_PROVIDER", {"NCBITaxon:6239": "WB"})
    monkeypatch.setattr(agr_curation, "is_valid_curie", lambda _curie: True)
    monkeypatch.setattr(agr_curation, "_fetch_gene_details_bulk", fake_fetch_gene_details_bulk)

    result = query_fn(
        method="search_genes_bulk",
        gene_symbols=["aaa", "bbb", "ccc"],
        data_provider="WB",
        limit=per_symbol,
    )

    totals = result.data["bulk_match_totals"]
    assert totals["total_count"] == 3 * per_symbol
    assert totals["returned_count"] == 500
    assert totals["total_match_cap"] == 500
    assert totals["truncated"] is True

    returned_rows = sum(len(item["results"]) for item in result.data["items"])
    assert returned_rows == 500
    assert sum(item["count"] for item in result.data["items"]) == 500
    assert result.data["total_matches"] == 500
