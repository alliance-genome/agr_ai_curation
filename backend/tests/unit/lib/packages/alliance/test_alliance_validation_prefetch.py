"""Alliance package unit tests for validation prefetch planner and builder materialization."""

from __future__ import annotations

import json
import threading
import time
from types import SimpleNamespace
from typing import Any

import pytest

from agr_ai_curation_alliance.compact_adapter import build_compact_validator_runtime
from agr_ai_curation_alliance.tools.gene_builder_tools import (
    _patch_gene_mention_evidence_impl,
    _stage_gene_mention_evidence_impl,
)
from agr_ai_curation_alliance.validation_prefetch import (
    ALLIANCE_PACKAGE_ID,
    ALLIANCE_VALIDATION_PREFETCH_PLANNER,
)
from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
from src.lib.domain_packs.validation_prefetch import (
    PrefetchRecord,
    PrefetchStore,
    ValidationPrefetchCoordinator,
    active_prefetch_store,
    attach_prefetched_lookups,
    execute_prefetch_for_requests,
)
from src.lib.openai_agents.tools.evidence_workspace import (
    reset_active_evidence_records,
    set_active_evidence_records,
)
from src.lib.openai_agents.extraction_builder_workspace import (
    ExtractionBuilderWorkspace,
    reset_active_extraction_builder_workspace,
    set_active_extraction_builder_workspace,
)
from src.schemas.domain_validator import DomainValidationRequest


def _allow_all_policies(_tool_ids) -> None:
    return None


def _req(
    request_id: str,
    agent_id: str,
    *,
    selected_inputs: dict[str, Any] | None = None,
    input_values: dict[str, Any] | None = None,
) -> DomainValidationRequest:
    return DomainValidationRequest(
        request_id=request_id,
        validator_binding_id=f"binding_{agent_id}",
        validator_agent={"package_id": ALLIANCE_PACKAGE_ID, "agent_id": agent_id},
        target={
            "domain_pack_id": "gene",
            "object_id": f"obj_{request_id}",
            "input_values": input_values or {},
        },
        selected_inputs=selected_inputs or {},
        expected_result_fields={"identifier": "id"},
    )


def _fake_runner_factory(responses: dict[str, Any], calls: list[dict[str, Any]]):
    lock = threading.Lock()

    class _FakeRunner:
        def execute_tool(
            self,
            tool_id: str,
            *,
            kwargs: dict[str, Any] | None = None,
            priority: str = "normal",
            timeout_seconds: float | None = None,
        ):
            args = dict(kwargs or {})
            with lock:
                calls.append(
                    {
                        "tool_id": tool_id,
                        "kwargs": args,
                        "priority": priority,
                        "timeout_seconds": timeout_seconds,
                    }
                )
            method = str(args.get("method") or "")
            payload = responses.get(method, {"status": "ok", "data": []})
            if callable(payload):
                payload = payload(args)
            return SimpleNamespace(ok=True, result=payload)

    return _FakeRunner()


def test_alliance_adapter_registry_registers_prefetch_planner_and_all_seven_materializers():
    registry = load_curation_adapter_registry()
    assert registry.get_validation_prefetch_planner(ALLIANCE_PACKAGE_ID) is ALLIANCE_VALIDATION_PREFETCH_PLANNER
    for pack_id in (
        "agr.alliance.allele",
        "agr.alliance.disease",
        "gene",
        "generic",
        "agr.alliance.gene_expression",
        "agr.alliance.go",
        "agr.alliance.phenotype",
    ):
        assert callable(registry.get_builder_candidate_materializer_by_id(pack_id)), (
            f"Missing builder candidate materializer for {pack_id}"
        )


def test_alliance_planner_covers_all_eight_validator_families_and_biological_scope_safety(monkeypatch):
    monkeypatch.setenv("VALIDATION_PREFETCH_SEARCH_LIMIT", "15")
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    # 1. gene_validation (CURIE, structured provider/taxon coalescing, and NO free-text species mapping)
    g_curie = planner.plan_request(_req("g1", "gene_validation", selected_inputs={"proposed_gene_id": "MGI:98297"}))
    assert g_curie[0].arguments == {"method": "get_gene_by_id", "gene_id": "MGI:98297"}
    g_sym1 = planner.plan_request(
        _req("g2", "gene_validation", selected_inputs={"mention": "Shh", "data_provider_hint": "MGI"})
    )
    g_sym2 = planner.plan_request(
        _req("g3", "gene_validation", selected_inputs={"mention": "Ptch1", "taxon_id": "NCBITaxon:10090"})
    )
    assert g_sym1[0].arguments["limit"] == 15
    assert g_sym1[0].bulk_family == "gene_search" and g_sym1[0].bulk_group == "MGI"
    assert g_sym2[0].bulk_family == "gene_search" and g_sym2[0].bulk_group == "MGI"

    # Free-text species/organism strings and unrecognized taxa must NOT guess a data_provider filter.
    g_species_only = planner.plan_request(
        _req("g_species_only", "gene_validation", selected_inputs={"mention": "Shh", "species": "Mus musculus"})
    )
    assert "data_provider" not in g_species_only[0].arguments
    assert g_species_only[0].bulk_group == ""
    g_fission = planner.plan_request(
        _req("g_pombe", "gene_validation", selected_inputs={"mention": "cdc2", "species": "fission yeast"})
    )
    assert "data_provider" not in g_fission[0].arguments
    g_unknown_taxon = planner.plan_request(
        _req(
            "g_unk_taxon",
            "gene_validation",
            selected_inputs={"mention": "wg", "taxon_id": "NCBITaxon:999999", "species": "Drosophila"},
        )
    )
    assert "data_provider" not in g_unknown_taxon[0].arguments

    # 2. allele_validation (normalized_hint CURIE, mention CURIE, symbols omit limit)
    a_hint = planner.plan_request(
        _req("a0", "allele_validation", selected_inputs={"mention": "w[1118]", "normalized_hint": "FB:FBal0018186"})
    )
    assert a_hint[0].arguments == {"method": "get_allele_by_id", "allele_id": "FB:FBal0018186"}
    a_curie = planner.plan_request(_req("a1", "allele_validation", selected_inputs={"mention": "FB:FBal0001"}))
    assert a_curie[0].arguments == {"method": "get_allele_by_id", "allele_id": "FB:FBal0001"}
    a_sym1 = planner.plan_request(
        _req("a2", "allele_validation", selected_inputs={"mention": "w[1118]", "data_provider_hint": "FB"})
    )
    a_sym2 = planner.plan_request(
        _req("a3", "allele_validation", selected_inputs={"mention": "y[1]", "taxon_id": "NCBITaxon:7227"})
    )
    a_species_only = planner.plan_request(
        _req("a_species", "allele_validation", selected_inputs={"mention": "y[1]", "species": "Drosophila melanogaster"})
    )
    assert "limit" not in a_sym1[0].arguments
    assert a_sym1[0].bulk_group == "FB" and a_sym2[0].bulk_group == "FB"
    assert "data_provider" not in a_species_only[0].arguments and a_species_only[0].bulk_group == ""

    # 3. ontology_term_validation (CURIE, anatomy, life_stage, GO, phenotype mapping, repeated terms; omit limit)
    o_curie = planner.plan_request(
        _req("o1", "ontology_term_validation", selected_inputs={"curie": "DOID:162", "ontology_term_type": "DOTerm"})
    )
    o_anat = planner.plan_request(
        _req(
            "o2",
            "ontology_term_validation",
            selected_inputs={"label": "wing disc", "ontology_family": "anatomy", "data_provider": "FB"},
        )
    )
    assert o_anat[0].arguments["method"] == "search_anatomy_terms"
    assert "limit" not in o_anat[0].arguments
    o_stage = planner.plan_request(
        _req(
            "o3",
            "ontology_term_validation",
            selected_inputs={"label": "adult", "ontology_family": "life_stage", "data_provider": "WB"},
        )
    )
    assert o_stage[0].arguments["method"] == "search_life_stage_terms"
    o_go = planner.plan_request(
        _req(
            "o4",
            "ontology_term_validation",
            selected_inputs={"label": "kinase activity", "ontology_family": "go", "go_aspect": "molecular_function"},
        )
    )
    assert o_go[0].arguments["method"] == "search_go_terms"
    assert o_go[0].arguments["go_aspect"] == "molecular_function"
    o_pheno = planner.plan_request(
        _req(
            "o5",
            "ontology_term_validation",
            selected_inputs={
                "label": "embryonic lethality",
                "ontology_family": "phenotype",
                "data_provider": "MGI",
                "provider_taxon_ontology_mappings": [{"data_provider": "MGI", "ontology_term_type": "MPTerm"}],
            },
        )
    )
    assert o_pheno[0].arguments["method"] == "search_ontology_terms"
    assert o_pheno[0].arguments["ontology_term_type"] == "MPTerm"
    o_multi = planner.plan_request(
        _req("o6", "ontology_term_validation", selected_inputs={"terms": ["GO:0003674", "GO:0005515"]})
    )
    assert len(o_multi) == 2 and all(it.bulk_family == "ontology_curie" for it in o_multi)

    # 4. controlled_vocabulary_validation
    cv = planner.plan_request(
        _req(
            "cv1",
            "controlled_vocabulary_validation",
            selected_inputs={"vocabulary": "DiseaseRelation", "term_name": "is_model_of", "subset": "disease"},
        )
    )
    assert cv[0].arguments["method"] == "get_vocabulary_term"
    assert cv[0].arguments["limit"] == 15
    assert cv[0].arguments["subset"] == "disease"

    # 5. data_provider_validation
    dp = planner.plan_request(_req("dp1", "data_provider_validation", selected_inputs={"abbreviation": "MGI"}))
    assert dp[0].arguments == {"method": "get_data_provider", "abbreviation": "MGI"}

    # 6. agm_validation
    agm_c = planner.plan_request(_req("agm1", "agm_validation", selected_inputs={"subject_identifier": "MGI:12345"}))
    assert agm_c[0].arguments["method"] == "map_entity_curies_to_info"
    agm_l = planner.plan_request(
        _req("agm2", "agm_validation", selected_inputs={"subject_label": "C57BL/6J", "taxon": "NCBITaxon:10090"})
    )
    assert agm_l[0].arguments["method"] == "map_entity_names_to_curies"

    # 7. reference_validation: structured identifiers + title only; raw reference_mention left to validator LLM.
    ref = planner.plan_request(_req("ref1", "reference_validation", selected_inputs={"pmid": "PMID:12345678"}))
    assert ref[0].tool_id == "agr_literature_reference_lookup"
    assert ref[0].arguments == {"method": "get_literature_reference", "identifier": "PMID:12345678"}
    assert (
        planner.plan_request(
            _req("ref_raw", "reference_validation", selected_inputs={"reference_mention": "Smith et al., 2024"})
        )
        == []
    )

    # 8. composite experimental_condition_validation: CURIEs + CHEBITerm + data_provider,
    #    NO ZECOTerm guess for name-only class and NO unverified Unit/Quantity CV lookup.
    cond = planner.plan_request(
        _req(
            "ec1",
            "experimental_condition_validation",
            selected_inputs={
                "condition_components": {
                    "condition_class_curie": "ZECO:0000104",
                    "condition_class_name": "chemical treatment",
                    "condition_chemical_name": "ethanol",
                    "condition_unit": "mM",
                    "condition_quantity": "concentration",
                    "data_provider": "ZFIN",
                }
            },
        )
    )
    cond_methods = [it.arguments["method"] for it in cond]
    assert cond_methods == ["get_ontology_term", "search_ontology_terms", "get_data_provider"]
    assert cond[1].arguments["ontology_term_type"] == "CHEBITerm"

    # Bulk coalescing combines genes, alleles, and single-target ontology CURIEs
    # (composite experimental_condition CURIEs stay separate for per-component outcomes).
    coalesced = planner.coalesce(g_sym1 + g_sym2 + a_sym1 + a_sym2 + o_curie + o_multi + cond)
    bulk_methods = {c.arguments["method"]: c for c in coalesced if c.is_bulk}
    assert bulk_methods["search_genes_bulk"].arguments["gene_symbols"] == ["Shh", "Ptch1"]
    assert bulk_methods["search_genes_bulk"].arguments["limit"] == 15
    assert bulk_methods["search_alleles_bulk"].arguments["allele_symbols"] == ["w[1118]", "y[1]"]
    assert "limit" not in bulk_methods["search_alleles_bulk"].arguments
    assert bulk_methods["get_ontology_terms"].arguments["terms"] == [
        "DOID:162",
        "GO:0003674",
        "GO:0005515",
    ]
    assert cond[0].bulk_family is None


def test_bulk_chunking_case_variants_and_skipped_or_failed_item_rejection(monkeypatch):
    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "2")
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    # Case variants can share a bulk call, with each exact input consuming one slot.
    items = (
        planner.plan_request(_req("r1", "gene_validation", selected_inputs={"mention": "Shh", "data_provider": "MGI"}))
        + planner.plan_request(_req("r2", "gene_validation", selected_inputs={"mention": "Gli1", "data_provider": "MGI"}))
        + planner.plan_request(_req("r3", "gene_validation", selected_inputs={"mention": "Ptch1", "data_provider": "MGI"}))
        + planner.plan_request(_req("r4", "gene_validation", selected_inputs={"mention": "SHH", "data_provider": "MGI"}))
    )
    calls = planner.coalesce(items)
    assert all(call.is_bulk for call in calls)
    assert [call.arguments["gene_symbols"] for call in calls] == [["Shh", "Gli1"], ["Ptch1", "SHH"]]

    # matches_bulk_record inspects actual data.items + input_cap_skipped + per-item status.
    bulk_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_alleles_bulk", "allele_symbols": ["a1", "a2", "a3"], "data_provider": "FB"},
        payload={
            "status": "ok",
            "coverage": {"input_cap_skipped": ["a3"]},
            "data": {
                "items": [
                    {"input": "a1", "lookup_status": "ok", "results": []},
                    {"input": "a2", "lookup_status": "transient", "results": []},
                ]
            },
        },
        duration_ms=5.0,
        is_bulk=True,
    )
    it_a1 = planner.plan_request(_req("ra1", "allele_validation", selected_inputs={"mention": "a1", "data_provider": "FB"}))[0]
    it_a2 = planner.plan_request(_req("ra2", "allele_validation", selected_inputs={"mention": "a2", "data_provider": "FB"}))[0]
    it_a3 = planner.plan_request(_req("ra3", "allele_validation", selected_inputs={"mention": "a3", "data_provider": "FB"}))[0]
    assert planner.matches_bulk_record(it_a1, bulk_rec) is True
    assert planner.matches_bulk_record(it_a2, bulk_rec) is False
    assert planner.matches_bulk_record(it_a3, bulk_rec) is False

    # Partially failed gene bulk item (ok top-level with transient attempt) must be rejected.
    partial_gene_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": ["Shh", "Gli1"], "data_provider": "MGI"},
        payload={
            "status": "ok",
            "data": {
                "items": [
                    {
                        "input": "Shh",
                        "lookup_status": "ok",
                        "lookup_attempts": [{"stage": "secondary_taxon", "lookup_status": "transient"}],
                        "results": [{"curie": "MGI:98297", "symbol": "Shh"}],
                    },
                    {"input": "Gli1", "lookup_status": "ok", "results": []},
                ]
            },
        },
        duration_ms=5.0,
        is_bulk=True,
    )
    it_shh = planner.plan_request(_req("rg1", "gene_validation", selected_inputs={"mention": "Shh", "data_provider": "MGI"}))[0]
    it_gli = planner.plan_request(_req("rg2", "gene_validation", selected_inputs={"mention": "Gli1", "data_provider": "MGI"}))[0]
    assert planner.matches_bulk_record(it_shh, partial_gene_rec) is False
    assert planner.matches_bulk_record(it_gli, partial_gene_rec) is True

    # Display-cap truncated bulk group (match_total_before_cap > len(results)) must be rejected.
    capped_gene_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": ["Shh", "Gli1"], "data_provider": "MGI"},
        payload={
            "status": "ok",
            "data": {
                "items": [
                    {"input": "Shh", "lookup_status": "ok", "results": [{"curie": "MGI:98297", "symbol": "Shh"}]},
                    {"input": "Gli1", "lookup_status": "ok", "match_total_before_cap": 1, "results": []},
                ]
            },
        },
        duration_ms=5.0,
        is_bulk=True,
    )
    assert planner.matches_bulk_record(it_shh, capped_gene_rec) is True
    assert planner.matches_bulk_record(it_gli, capped_gene_rec) is False

    # Scoped allele view derives BOTH lookup_status and failure_classification from retained items.
    allele_bulk_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_alleles_bulk", "allele_symbols": ["a1", "a2"], "data_provider": "FB"},
        payload={
            "status": "ok",
            "lookup_status": "ambiguous",
            "failure_classification": "ambiguous",
            "data": {
                "items": [
                    {"input": "a1", "lookup_status": "ambiguous", "results": [{"curie": "FB:FBal1"}, {"curie": "FB:FBal2"}]},
                    {"input": "a2", "lookup_status": "not_found", "results": []},
                ]
            },
        },
        duration_ms=5.0,
        is_bulk=True,
    )
    scoped_a2_view = planner.scope_bulk_view([it_a2], allele_bulk_rec)
    assert scoped_a2_view is not None
    assert scoped_a2_view["lookup_status"] == "not_found"
    assert scoped_a2_view["failure_classification"] == "not_found"


@pytest.mark.asyncio
@pytest.mark.parametrize("symbols", [["alpha", "beta", "gamma", "delta"], ["Shh", "SHH"]])
async def test_live_bulk_gene_provider_receipts_match_prefetch(monkeypatch, symbols):
    from agr_ai_curation_alliance.tools import agr_curation
    from src.lib import identifier_validation
    from src.lib.config.schema_discovery import resolve_output_schema
    from tests.sdk_tool_context_support import tool_context

    retained, skipped = symbols[:2], symbols[2:]
    curies = dict(zip(retained, ["MGI:100001", "MGI:100002"], strict=True))

    class DB:
        def search_entities(self, search_pattern, **kwargs):
            return [{"entity_curie": curies[search_pattern], "entity": search_pattern, "match_type": "exact"}]

        def get_gene(self, curie):
            return SimpleNamespace(primaryExternalId=curie)

    monkeypatch.setenv("AGR_BULK_SYMBOL_SOFT_CAP", "2")
    monkeypatch.setattr(identifier_validation, "load_prefixes", lambda: {"MGI"})
    monkeypatch.setattr(agr_curation, "get_curation_resolver", lambda: SimpleNamespace(get_db_client=DB))
    monkeypatch.setattr(agr_curation, "PROVIDER_TO_TAXON", {"MGI": "NCBITaxon:10090"})
    monkeypatch.setattr(agr_curation, "_GROUP_MAPPING_LOAD_ERROR", None)
    requests = [
        _req(f"r{i}", "gene_validation", selected_inputs={"mention": symbol, "data_provider": "MGI"})
        for i, symbol in enumerate(symbols)
    ]
    ids = [req.request_id for req in requests]
    schema = resolve_output_schema("GeneResultEnvelope")
    live = build_compact_validator_runtime(requests, result_schema=schema)
    tool = live.wrap_lookup_tool(agr_curation.agr_curation_query)
    query = {"method": "search_genes_bulk", "gene_symbols": symbols, "data_provider": "MGI"}
    args = json.dumps({**query, "validator_request_ids": ids})
    ctx = tool_context(tool.name, args, tool_call_id="call_bulk")
    view = json.loads(await tool.on_invoke_tool(ctx, args))
    assert view["validator_lookup_refs"] == [{"request_id": rid, "lookup_ref": "call_bulk"} for rid in ids]
    assert [item["input"] for item in view["data"]["items"]] == retained
    assert [(ref["request_id"], ref["value"], ref["source_path"]) for ref in view["validator_record_refs"]] == [
        (ids[i], curies[symbol], f"/data/items/{i}/results/0") for i, symbol in enumerate(retained)
    ]

    record = PrefetchRecord(
        tool_id=tool.name, arguments=query, payload=live.workspace.source_payloads(ids[0])["call_bulk"],
        duration_ms=5.0, is_bulk=True,
    )
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    scoped, remaps = {}, {}
    for req, symbol in zip(requests, symbols, strict=True):
        rid = req.request_id
        plan = planner.plan_request(req)
        # A skipped input is auditable but cannot satisfy a cache hit.
        assert planner.matches_bulk_record(plan[0], record) == (symbol in retained)
        scoped[rid], remaps[rid], _ = planner.scope_bulk_record_for_request(plan, record)
        [attempt] = live.workspace.lookup_attempts_for(rid, ["call_bulk"])
        if symbol in skipped:
            assert (attempt.outcome, attempt.result_count) == ("blocked", 0)
            assert attempt.coverage["complete"] is False
            assert attempt.coverage["input_cap_skipped"] == [symbol]
            assert scoped[rid]["lookup_status"] == "blocked"
            assert scoped[rid]["coverage"] == attempt.coverage
            assert live.workspace.records(rid) == []
        else:
            assert (attempt.outcome, attempt.result_count) == ("success", 1)
            assert attempt.coverage["complete"] is True
            assert "input_cap_skipped" not in attempt.coverage

    prefetched = build_compact_validator_runtime(requests, result_schema=schema)
    prefetched.seed_prefetched_lookup(
        ids, tool_name=tool.name, arguments=query, payload=record.payload, call_id=record.prefetch_id,
        per_request_payloads=scoped, per_request_ledger_path_remaps=remaps,
    )
    for rid in ids:
        assert prefetched.workspace.lookup_attempts_for(rid, [record.prefetch_id]) == (
            live.workspace.lookup_attempts_for(rid, ["call_bulk"])
        )
        assert prefetched.workspace.records(rid) == live.workspace.records(rid)


def test_bulk_gene_partial_skip_preserves_owned_row_and_blocks_complete_coverage():
    from src.lib.config.schema_discovery import resolve_output_schema

    request = _req("mixed", "gene_validation", selected_inputs={"mention": "Shh", "proposed_symbol": "SHH"})
    runtime = build_compact_validator_runtime([request], result_schema=resolve_output_schema("GeneResultEnvelope"))
    record = PrefetchRecord(
        tool_id="agr_curation_query", arguments={"method": "search_genes_bulk", "gene_symbols": ["Shh", "SHH"]},
        payload={
            "status": "ok", "coverage": {"input_cap_skipped": ["SHH"]},
            "data": {"items": [{
                "input": "Shh", "lookup_status": "success", "coverage": {"complete": True},
                "results": [{"curie": "MGI:100001", "symbol": "Shh"}],
            }]},
        },
        duration_ms=5.0, is_bulk=True,
    )
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    plans = [
        planner.plan_request(_req(s, "gene_validation", selected_inputs={"mention": s}))[0]
        for s in record.arguments["gene_symbols"]
    ]
    scoped, _, _ = planner.scope_bulk_record_for_request(plans, record)
    for payload in (record.payload, scoped):
        capture = runtime.adapter(runtime.contracts["mixed"], record.tool_id, record.arguments, payload)
        assert (capture.attempt.outcome, capture.attempt.result_count) == ("blocked", 1)
        assert capture.attempt.coverage == {"complete": False, "input_cap_skipped": ["SHH"]}
        assert [row.candidate.value for row in capture.records] == ["MGI:100001"]


@pytest.mark.asyncio
@pytest.mark.parametrize("other_input", [None, "gamma", "alpha"], ids=["peer-skip", "owned-skip", "owned-group"])
async def test_live_bulk_gene_rejects_unexplained_omission_despite_other_skips(other_input):
    from agents import function_tool
    from src.lib.config.schema_discovery import resolve_output_schema
    from tests.sdk_tool_context_support import tool_context

    @function_tool(strict_mode=False)
    async def agr_curation_query(method: str, gene_symbols: list[str]) -> dict:
        return {
            "status": "ok", "coverage": {"input_cap_skipped": ["gamma"]},
            "data": {"items": [{"input": "alpha", "lookup_status": "not_found", "results": []}]},
        }

    requests = [
        _req("peer", "gene_validation", selected_inputs={"mention": "alpha"}),
        _req("missing", "gene_validation", selected_inputs={"mention": "beta", "proposed_symbol": other_input}),
    ]
    if other_input != "gamma":
        requests.append(_req("capped", "gene_validation", selected_inputs={"mention": "gamma"}))
    ids = [request.request_id for request in requests]
    live = build_compact_validator_runtime(requests, result_schema=resolve_output_schema("GeneResultEnvelope"))
    tool = live.wrap_lookup_tool(agr_curation_query)
    args = json.dumps({
        "method": "search_genes_bulk", "gene_symbols": ["alpha", " beta ", "gamma"], "validator_request_ids": ids,
    })
    with pytest.raises(ValueError, match="input group"):
        await tool.on_invoke_tool(tool_context(tool.name, args, tool_call_id="call_missing"), args)
    assert not any(live.workspace.has_lookup_call(rid, "call_missing") for rid in ids)


@pytest.mark.parametrize("other_input", ["gamma", "alpha"], ids=["planned-skip", "planned-group"])
def test_bulk_gene_prefetch_rejects_unexplained_omission_in_planned_inputs(other_input):
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    plans = [
        planner.plan_request(_req("mixed", "gene_validation", selected_inputs={"mention": symbol}))[0]
        for symbol in ("beta", other_input)
    ]
    record = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": ["alpha", "beta", "gamma"]},
        payload={
            "status": "ok", "coverage": {"input_cap_skipped": ["gamma"]},
            "data": {"items": [{"input": "alpha", "lookup_status": "not_found", "results": []}]},
        },
        duration_ms=5.0, is_bulk=True,
    )
    with pytest.raises(ValueError, match="missing input group"):
        planner.scope_bulk_record_for_request(plans, record)


@pytest.mark.asyncio
async def test_live_bulk_gene_audit_matches_scoped_prefetch():
    from agents import function_tool
    from agents.tool_context import ToolContext
    from src.lib.config.schema_discovery import discover_agent_schemas

    items: list[dict[str, Any]] = [
        {
            "input": "Missing", "lookup_status": "not_found", "results": [],
            "coverage": {"returned_count": 0, "complete": True},
        },
        {
            "input": "Unavailable", "lookup_status": "transient", "results": [],
            "coverage": {"returned_count": 0, "complete": False, "source_failed": True},
        },
        {
            "input": "GeneB", "lookup_status": "success", "results": [{"curie": "MGI:200000", "symbol": "GeneB"}],
            "coverage": {"returned_count": 1, "complete": True},
        },
        {
            "input": "GeneC", "lookup_status": "success", "results": [], "match_total_before_cap": 1,
            "coverage": {"returned_count": 0, "complete": False, "bulk_display_capped": True, "result_capped": True},
        },
    ]
    symbols = [item["input"] for item in items]
    request_ids = ["r_miss", "r_error", "r_hit", "r_capped"]
    requests = [
        _req(rid, "gene_validation", selected_inputs={"mention": symbol})
        for rid, symbol in zip(request_ids, symbols, strict=True)
    ]
    schema = discover_agent_schemas()["GeneResultEnvelope"]
    live = build_compact_validator_runtime(requests, result_schema=schema)
    prefetched = build_compact_validator_runtime(requests, result_schema=schema)
    record = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": symbols},
        payload={"status": "ok", "lookup_status": "success", "count": 1,
                 "data": {"resolved_count": 1, "items": items}},
        duration_ms=5.0,
        is_bulk=True,
    )

    @function_tool(strict_mode=False)
    async def agr_curation_query(method: str, gene_symbols: list[str]) -> dict:
        return record.payload

    lookup = live.wrap_lookup_tool(agr_curation_query)
    arguments = json.dumps({**record.arguments, "validator_request_ids": request_ids})
    context = ToolContext(context=None, tool_name=lookup.name, tool_call_id="call_live", tool_arguments=arguments)
    view = json.loads(await lookup.on_invoke_tool(context, arguments))
    assert [(ref["request_id"], ref["source_path"]) for ref in view["validator_record_refs"]] == [
        ("r_hit", "/data/items/2/results/0")
    ]

    # Compare capture directly because the cache excludes transient and truncated inputs.
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    scoped, remaps = {}, {}
    for request, item in zip(requests, items, strict=True):
        plan = planner.plan_request(request)
        if request.request_id in {"r_error", "r_capped"}:
            assert not planner.matches_bulk_record(plan[0], record)
        result = planner.scope_bulk_record_for_request(plan, record)
        assert result is not None
        scoped[request.request_id], remaps[request.request_id], _ = result
        assert scoped[request.request_id]["lookup_status"] == item["lookup_status"]
    prefetched.seed_prefetched_lookup(
        request_ids, tool_name=record.tool_id, arguments=record.arguments, payload=record.payload,
        call_id=record.prefetch_id, per_request_payloads=scoped, per_request_ledger_path_remaps=remaps,
    )

    expected_outcomes = ["not_found", "error", "success", "success"]
    for rid, item, expected in zip(request_ids, items, expected_outcomes, strict=True):
        [attempt] = live.workspace.lookup_attempts_for(rid, ["call_live"])
        assert (attempt.outcome, attempt.result_count, attempt.coverage) == (
            expected, len(item["results"]), item["coverage"]
        )
        assert prefetched.workspace.lookup_attempts_for(rid, [record.prefetch_id]) == [attempt]
        for runtime in (live, prefetched):
            assert [row.source_path for row in runtime.workspace.records(rid)] == (
                ["/data/items/2/results/0"] if rid == "r_hit" else []
            )


@pytest.mark.asyncio
async def test_live_bulk_gene_context_only_collision_matches_scoped_prefetch():
    from agents import function_tool
    from agents.tool_context import ToolContext
    from agr_ai_curation_alliance.domain_packs import load_alliance_domain_pack_registry
    from agr_ai_curation_alliance.domain_packs.disease import DISEASE_DOMAIN_PACK_ID
    from src.lib.config.schema_discovery import discover_agent_schemas
    from src.lib.domain_packs.input_selectors import build_domain_validation_request
    from src.lib.domain_packs.validation_registry import (
        DomainPackValidationRegistry,
        ValidationBindingState,
    )
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope

    pack = load_alliance_domain_pack_registry().get_pack(DISEASE_DOMAIN_PACK_ID)
    assert pack is not None
    pack_registry = DomainPackValidationRegistry.from_domain_pack(pack)
    envelope = DomainEnvelope(
        envelope_id="disease-context-collision-env",
        domain_pack_id="agr.alliance.disease",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneDiseaseAnnotation",
                pending_ref_id="gene-disease-collision-1",
                payload={
                    "data_provider": {"mention": "MGI"},
                    "source_mentions": ["GeneB"],
                    "with_gene_identifiers": [
                        {"mention": "Missing"},
                        {"mention": "GeneB"},
                    ],
                },
            )
        ],
    )
    matches = [
        match
        for match in pack_registry.match_bindings(envelope, states=[ValidationBindingState.ACTIVE])
        if match.binding.binding_id == "disease_with_gene_validation"
        and match.field_definition is not None
    ]
    requests = [build_domain_validation_request(match).request for match in matches]
    assert len(requests) == 2
    r_miss, r_hit = requests
    assert r_miss is not None and r_hit is not None
    assert r_miss.selected_inputs["mention"] == "Missing"
    assert r_miss.selected_inputs["source_mentions"] == ["GeneB"]
    assert r_miss.input_selectors["source_mentions"].get("context_only") is True
    assert r_miss.input_selectors["data_provider"].get("context_only") is True
    assert r_hit.selected_inputs["mention"] == "GeneB"

    bulk_payload = {
        "status": "ok",
        "lookup_status": "success",
        "returned_count": 1,
        "count": 1,
        "data": {
            "total_matches": 1,
            "resolved_count": 1,
            "items": [
                {
                    "input": "Missing",
                    "lookup_status": "not_found",
                    "results": [],
                    "coverage": {"returned_count": 0, "complete": True},
                },
                {
                    "input": "GeneB",
                    "lookup_status": "success",
                    "results": [
                        {
                            "curie": "MGI:200000",
                            "symbol": "GeneB",
                            "name": "gene beta",
                            "taxon": "NCBITaxon:10090",
                        }
                    ],
                    "coverage": {"returned_count": 1, "complete": True},
                },
            ],
        },
    }
    schema = discover_agent_schemas()["GeneResultEnvelope"]
    live = build_compact_validator_runtime(requests, result_schema=schema)
    prefetched = build_compact_validator_runtime(requests, result_schema=schema)

    @function_tool(strict_mode=False)
    async def agr_curation_query(method: str, gene_symbols: list[str], data_provider: str | None = None) -> dict:
        return bulk_payload

    lookup = live.wrap_lookup_tool(agr_curation_query)
    live_args = {
        "method": "search_genes_bulk",
        "gene_symbols": ["Missing", "GeneB"],
        "data_provider": "MGI",
        "validator_request_ids": [r_miss.request_id, r_hit.request_id],
    }
    encoded_args = json.dumps(live_args)
    context = ToolContext(context=None, tool_name=lookup.name, tool_call_id="call_live", tool_arguments=encoded_args)
    live_view = json.loads(await lookup.on_invoke_tool(context, encoded_args))

    # Run the real prefetch pipeline end-to-end on the exact same requests and response.
    adapter_registry = load_curation_adapter_registry()
    store = PrefetchStore()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory({"search_genes_bulk": bulk_payload}, calls)
    execute_prefetch_for_requests(
        requests,
        store=store,
        runner=runner,
        registry=adapter_registry,
        tool_policy_checker=_allow_all_policies,
    )
    provider_payload: dict[str, Any] = {}
    seeded = attach_prefetched_lookups(
        prefetched,
        provider_payload,
        requests,
        store=store,
        registry=adapter_registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    assert seeded == [r_miss.request_id, r_hit.request_id]
    prefetch_call_id = provider_payload["prefetched_lookups"][0]["lookup_ref"]

    # Both live and prefetch views expose only r_hit's record at its original response index.
    expected_refs = [(r_hit.request_id, "/data/items/1/results/0")]
    assert [(ref["request_id"], ref["source_path"]) for ref in live_view["validator_record_refs"]] == expected_refs
    assert [
        (ref["request_id"], ref["source_path"])
        for ref in provider_payload["prefetched_lookups"][0]["result"]["validator_record_refs"]
    ] == expected_refs
    assert {ref["request_id"]: ref["lookup_ref"] for ref in live_view["validator_lookup_refs"]} == {
        r_miss.request_id: "call_live",
        r_hit.request_id: "call_live",
    }

    # Ledger attempts, records, original source_paths, and call identifiers match between live and prefetch.
    for req_id, expected_outcome, expected_count, expected_paths in (
        (r_miss.request_id, "not_found", 0, []),
        (r_hit.request_id, "success", 1, ["/data/items/1/results/0"]),
    ):
        [live_attempt] = live.workspace.lookup_attempts_for(req_id, ["call_live"])
        [prefetch_attempt] = prefetched.workspace.lookup_attempts_for(req_id, [prefetch_call_id])
        assert (live_attempt.method, live_attempt.outcome, live_attempt.result_count, live_attempt.coverage) == (
            "search_genes_bulk",
            expected_outcome,
            expected_count,
            bulk_payload["data"]["items"][0 if req_id == r_miss.request_id else 1]["coverage"],
        )
        assert (prefetch_attempt.method, prefetch_attempt.outcome, prefetch_attempt.result_count, prefetch_attempt.coverage) == (
            live_attempt.method,
            live_attempt.outcome,
            live_attempt.result_count,
            live_attempt.coverage,
        )
        assert [row.source_path for row in live.workspace.records(req_id)] == expected_paths
        assert [row.source_path for row in prefetched.workspace.records(req_id)] == expected_paths


@pytest.mark.asyncio
async def test_live_bulk_gene_ownership_uses_structural_query_and_excludes_context_and_extra_fields():
    from agents import function_tool
    from agents.tool_context import ToolContext
    from src.lib.config.schema_discovery import discover_agent_schemas

    schema = discover_agent_schemas()["GeneResultEnvelope"]
    bulk_payload = {
        "status": "ok",
        "lookup_status": "success",
        "returned_count": 1,
        "count": 1,
        "data": {
            "items": [
                {
                    "input": "Missing",
                    "lookup_status": "not_found",
                    "results": [],
                    "coverage": {"returned_count": 0, "complete": True},
                },
                {
                    "input": "GeneB",
                    "lookup_status": "success",
                    "results": [{"curie": "MGI:200000", "symbol": "GeneB"}],
                    "coverage": {"returned_count": 1, "complete": True},
                },
            ]
        },
    }

    @function_tool(strict_mode=False)
    async def agr_curation_query(method: str, gene_symbols: list[str]) -> dict:
        return bulk_payload

    # Non-query fields (gene_name, species) and whitespace-padded gene_symbol still
    # select only the structural query fields.
    r_extra = _req(
        "r_extra",
        "gene_validation",
        selected_inputs={
            "mention": "Missing",
            "proposed_symbol": "NotSubmitted",
            "gene_name": "GeneB",
            "species": "GeneB",
        },
    )
    r_gene_symbol = _req(
        "r_gene_symbol",
        "gene_validation",
        selected_inputs={
            "gene_symbol": "  Missing  ",
            "evidence_quotes": [{"verified_quote": "GeneB"}],
        },
    )
    r_hit = _req("r_hit", "gene_validation", selected_inputs={"mention": "GeneB"})
    live = build_compact_validator_runtime([r_extra, r_gene_symbol, r_hit], result_schema=schema)
    lookup = live.wrap_lookup_tool(agr_curation_query)
    args = json.dumps({
        "method": "search_genes_bulk",
        "gene_symbols": ["Missing", "GeneB"],
        "validator_request_ids": ["r_extra", "r_gene_symbol", "r_hit"],
    })
    ctx = ToolContext(context=None, tool_name=lookup.name, tool_call_id="call_extra", tool_arguments=args)
    view = json.loads(await lookup.on_invoke_tool(ctx, args))
    assert [(ref["request_id"], ref["source_path"]) for ref in view["validator_record_refs"]] == [
        ("r_hit", "/data/items/1/results/0")
    ]
    for rid in ("r_extra", "r_gene_symbol"):
        [attempt] = live.workspace.lookup_attempts_for(rid, ["call_extra"])
        assert (attempt.outcome, attempt.result_count) == ("not_found", 0)
        assert live.workspace.records(rid) == []

    # A request's own non-context proposed_symbol remains an owned structural query in live bulk calls.
    r_proposed = _req(
        "r_proposed",
        "gene_validation",
        selected_inputs={"mention": "Missing", "proposed_symbol": "GeneB"},
    )
    proposed_rt = build_compact_validator_runtime([r_proposed], result_schema=schema)
    proposed_lookup = proposed_rt.wrap_lookup_tool(agr_curation_query)
    proposed_args = json.dumps({"method": "search_genes_bulk", "gene_symbols": ["Missing", "GeneB"]})
    proposed_view = json.loads(
        await proposed_lookup.on_invoke_tool(
            ToolContext(
                context=None,
                tool_name=proposed_lookup.name,
                tool_call_id="call_proposed",
                tool_arguments=proposed_args,
            ),
            proposed_args,
        )
    )
    assert [(ref["request_id"], ref["source_path"]) for ref in proposed_view["validator_record_refs"]] == [
        ("r_proposed", "/data/items/1/results/0")
    ]
    [proposed_attempt] = proposed_rt.workspace.lookup_attempts_for("r_proposed", ["call_proposed"])
    assert (proposed_attempt.outcome, proposed_attempt.result_count) == ("success", 1)
    assert [row.source_path for row in proposed_rt.workspace.records("r_proposed")] == ["/data/items/1/results/0"]

    # When multiple owned inputs return zero rows, preserve transient/capped outcomes instead of false not_found.
    for first_status, first_cov, expected_outcome in (
        ("transient", {"returned_count": 0, "complete": False, "source_failed": True}, "error"),
        ("success", {"returned_count": 0, "complete": False, "bulk_display_capped": True, "result_capped": True}, "success"),
    ):
        mixed_payload = {
            "status": "ok",
            "lookup_status": first_status,
            "returned_count": 0,
            "data": {
                "items": [
                    {"input": "Missing", "lookup_status": first_status, "results": [], "coverage": first_cov},
                    {
                        "input": "GeneB",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"returned_count": 0, "complete": True},
                    },
                ]
            },
        }

        @function_tool(strict_mode=False)
        async def agr_mixed_query(method: str, gene_symbols: list[str]) -> dict:
            return mixed_payload

        agr_mixed_query.name = "agr_curation_query"
        mixed_rt = build_compact_validator_runtime([r_proposed], result_schema=schema)
        mixed_lookup = mixed_rt.wrap_lookup_tool(agr_mixed_query)
        await mixed_lookup.on_invoke_tool(
            ToolContext(
                context=None,
                tool_name=mixed_lookup.name,
                tool_call_id=f"call_mixed_{first_status}",
                tool_arguments=proposed_args,
            ),
            proposed_args,
        )
        [mixed_attempt] = mixed_rt.workspace.lookup_attempts_for("r_proposed", [f"call_mixed_{first_status}"])
        assert (mixed_attempt.outcome, mixed_attempt.result_count) == (expected_outcome, 0)
        assert mixed_attempt.coverage["complete"] is False

    # If a request marks its only gene field context_only, both prefetch and live reject ownership.
    r_ctx_only = DomainValidationRequest(
        request_id="r_ctx_only",
        validator_binding_id="binding_gene_validation",
        validator_agent={"package_id": ALLIANCE_PACKAGE_ID, "agent_id": "gene_validation"},
        target={"domain_pack_id": "gene", "object_id": "obj_ctx"},
        selected_inputs={"mention": "GeneB"},
        input_selectors={"mention": {"source": "payload", "path": "mention", "context_only": True}},
        expected_result_fields={"identifier": "id"},
    )
    assert ALLIANCE_VALIDATION_PREFETCH_PLANNER.plan_request(r_ctx_only) == []
    ctx_runtime = build_compact_validator_runtime([r_ctx_only], result_schema=schema)
    ctx_lookup = ctx_runtime.wrap_lookup_tool(agr_curation_query)
    ctx_args = json.dumps({"method": "search_genes_bulk", "gene_symbols": ["Missing", "GeneB"]})
    with pytest.raises(ValueError, match="no input group belonging to this validator request"):
        await ctx_lookup.on_invoke_tool(
            ToolContext(context=None, tool_name=ctx_lookup.name, tool_call_id="call_ctx", tool_arguments=ctx_args),
            ctx_args,
        )

    # Standalone gene requests without structured mention/gene_symbol keys still capture bulk groups.
    standalone_runtime = build_compact_validator_runtime(None, result_schema=schema, input_text="GeneB")
    standalone_lookup = standalone_runtime.wrap_lookup_tool(agr_curation_query)
    standalone_args = json.dumps({"method": "search_genes_bulk", "gene_symbols": ["Missing", "GeneB"]})
    standalone_view = json.loads(
        await standalone_lookup.on_invoke_tool(
            ToolContext(
                context=None,
                tool_name=standalone_lookup.name,
                tool_call_id="call_standalone",
                tool_arguments=standalone_args,
            ),
            standalone_args,
        )
    )
    assert [ref["source_path"] for ref in standalone_view["validator_record_refs"]] == ["/data/items/1/results/0"]

    # Context-only selectors are also excluded for bulk allele lookup ownership.
    allele_schema = discover_agent_schemas()["AlleleResultEnvelope"]
    allele_payload = {
        "status": "ok",
        "lookup_status": "ambiguous",
        "returned_count": 1,
        "data": {
            "items": [
                {
                    "input": "MissingAllele",
                    "lookup_status": "not_found",
                    "results": [],
                    "coverage": {"discovered_count": 0, "returned_count": 0},
                },
                {
                    "input": "AlleleB",
                    "lookup_status": "ambiguous",
                    "results": [{"curie": "MGI:999999", "symbol": "AlleleB<tm1>"}],
                    "coverage": {"discovered_count": 1, "returned_count": 1},
                },
            ]
        },
    }

    @function_tool(strict_mode=False)
    async def agr_allele_query(method: str, allele_symbols: list[str]) -> dict:
        return allele_payload

    agr_allele_query.name = "agr_curation_query"
    a_miss = DomainValidationRequest(
        request_id="a_miss",
        validator_binding_id="disease_subject_validation",
        validator_agent={"package_id": ALLIANCE_PACKAGE_ID, "agent_id": "allele_validation"},
        target={"domain_pack_id": "agr.alliance.disease", "object_id": "obj_a1"},
        selected_inputs={"mention": "MissingAllele", "source_mentions": ["AlleleB"]},
        input_selectors={
            "mention": {"source": "payload", "path": "disease_annotation_subject.mention"},
            "source_mentions": {"source": "payload", "path": "source_mentions", "allow_multiple": True, "context_only": True},
        },
        expected_result_fields={"curie": "disease_annotation_subject.subject_identifier"},
    )
    a_hit = DomainValidationRequest(
        request_id="a_hit",
        validator_binding_id="disease_subject_validation",
        validator_agent={"package_id": ALLIANCE_PACKAGE_ID, "agent_id": "allele_validation"},
        target={"domain_pack_id": "agr.alliance.disease", "object_id": "obj_a2"},
        selected_inputs={"mention": "AlleleB"},
        input_selectors={"mention": {"source": "payload", "path": "disease_annotation_subject.mention"}},
        expected_result_fields={"curie": "disease_annotation_subject.subject_identifier"},
    )
    allele_rt = build_compact_validator_runtime([a_miss, a_hit], result_schema=allele_schema)
    allele_lookup = allele_rt.wrap_lookup_tool(agr_allele_query)
    allele_args = json.dumps({
        "method": "search_alleles_bulk",
        "allele_symbols": ["MissingAllele", "AlleleB"],
        "validator_request_ids": ["a_miss", "a_hit"],
    })
    allele_view = json.loads(
        await allele_lookup.on_invoke_tool(
            ToolContext(context=None, tool_name=allele_lookup.name, tool_call_id="call_allele", tool_arguments=allele_args),
            allele_args,
        )
    )
    assert [(ref["request_id"], ref["source_path"]) for ref in allele_view["validator_record_refs"]] == [
        ("a_hit", "/data/items/1/results/0")
    ]
    [allele_miss_attempt] = allele_rt.workspace.lookup_attempts_for("a_miss", ["call_allele"])
    assert (allele_miss_attempt.outcome, allele_miss_attempt.result_count) == ("not_found", 0)
    assert allele_rt.workspace.records("a_miss") == []


def test_bulk_gene_scope_rejects_missing_input_status():
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    plan = planner.plan_request(_req("r_a", "gene_validation", selected_inputs={"mention": "GeneA"}))
    record = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={"method": "search_genes_bulk", "gene_symbols": ["GeneA"]},
        payload={"status": "ok", "data": {"items": [{"input": "GeneA", "results": []}]}},
        duration_ms=5.0,
        is_bulk=True,
    )
    with pytest.raises(ValueError, match="lookup_status"):
        planner.scope_bulk_record_for_request(plan, record)


@pytest.mark.parametrize("extra_field", ["gene_name", "proposed_symbol"])
def test_bulk_gene_seeding_prevents_cross_request_grounding_and_records_exact_per_request_count(extra_field):
    from src.lib.config.schema_discovery import discover_agent_schemas
    GeneResultEnvelope = discover_agent_schemas()["GeneResultEnvelope"]

    registry = load_curation_adapter_registry()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_genes_bulk": {
                "status": "ok",
                "lookup_status": "ok",
                "returned_count": 1,
                "data": {
                    "total_matches": 1,
                    "resolved_count": 1,
                    "items": [
                        {"input": "GeneA", "lookup_status": "not_found", "results": []},
                        {
                            "input": "GeneB",
                            "lookup_status": "ok",
                            "results": [
                                {
                                    "curie": "MGI:200000",
                                    "symbol": "GeneB",
                                    "name": "gene beta",
                                    "taxon_curie": "NCBITaxon:10090",
                                    "data_provider": "MGI",
                                }
                            ],
                        },
                    ]
                },
            }
        },
        calls,
    )
    store = PrefetchStore()
    # Request A mentions GeneA (0 matches) AND carries another string "GeneB" in selected_inputs;
    # bulk scoping must NEVER cross-ground GeneB's record onto r_a or report result_count=1/success!
    r_a = _req(
        "r_a",
        "gene_validation",
        selected_inputs={"mention": "GeneA", extra_field: "GeneB", "data_provider": "MGI"},
    )
    r_b = _req(
        "r_b",
        "gene_validation",
        selected_inputs={"mention": "GeneB", "data_provider": "MGI"},
    )
    execute_prefetch_for_requests(
        [r_a, r_b],
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )
    compact_runtime = build_compact_validator_runtime([r_a, r_b], result_schema=GeneResultEnvelope)
    payload: dict[str, Any] = {}
    seeded = attach_prefetched_lookups(
        compact_runtime,
        payload,
        [r_a, r_b],
        store=store,
        registry=registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    assert seeded == ["r_a", "r_b"]
    # Exactly one real bulk lookup seeded.
    assert len(payload["prefetched_lookups"]) == 1
    assert payload["prefetched_lookups"][0]["query"]["method"] == "search_genes_bulk"
    refs = payload["prefetched_lookups"][0]["result"]["validator_record_refs"]
    assert [row["request_id"] for row in refs] == ["r_b"]
    # Verify source_path aligns with index 1 in BOTH view_payload and raw bulk ledger!
    assert refs[0]["source_path"] == "/data/items/1/results/0"
    ledger_ref = refs[0]["record_ref"]
    assert compact_runtime.workspace._records[ledger_ref][2].source_path == "/data/items/1/results/0"
    # Check ledger lookup_attempts per request: r_a is not_found (0), r_b is success (1),
    # sharing the exact real bulk call_id.
    call_id_a, rec_a = compact_runtime.workspace._lookups["r_a"][0]
    call_id_b, rec_b = compact_runtime.workspace._lookups["r_b"][0]
    assert call_id_a == call_id_b == payload["prefetched_lookups"][0]["lookup_ref"]
    assert rec_a.method == "search_genes_bulk"
    assert rec_a.outcome == "not_found" and rec_a.result_count == 0
    assert rec_b.method == "search_genes_bulk"
    assert rec_b.outcome == "success" and rec_b.result_count == 1
    # Scoped gene view must NOT carry contradictory bulk-wide summary fields (total_matches / resolved_count).
    assert "total_matches" not in payload["prefetched_lookups"][0]["result"]["data"]
    assert "resolved_count" not in payload["prefetched_lookups"][0]["result"]["data"]


def test_bulk_ontology_projection_isolates_requests_enforces_term_type_and_preserves_not_found():
    from src.lib.config.schema_discovery import discover_agent_schemas
    OntologyTermValidationResult = discover_agent_schemas()["OntologyTermValidationResult"]

    registry = load_curation_adapter_registry()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "get_ontology_terms": {
                "status": "ok",
                "count": 2,
                "returned_count": 2,
                "candidate_count": 2,
                "explanation": "Bulk query matched 2 terms.",
                "lookup_attempts": [{"lookup_status": "ok"}],
                "data": [
                    {"curie": "DOID:162", "name": "cancer", "ontology_type": "DOTerm", "is_obsolete": False},
                    {"curie": "ECO:0000314", "name": "direct assay evidence", "ontology_type": "ECOTerm", "is_obsolete": False},
                ],
            }
        },
        calls,
    )
    store = PrefetchStore()

    r_found = _req("r_found", "ontology_term_validation", selected_inputs={"curie": "DOID:162", "ontology_term_type": "DOTerm"})
    r_missing = _req("r_missing", "ontology_term_validation", selected_inputs={"curie": "DOID:9999999", "ontology_term_type": "DOTerm"})
    r_wrong_type = _req("r_wrong", "ontology_term_validation", selected_inputs={"curie": "ECO:0000314", "ontology_term_type": "DOTerm"})

    execute_prefetch_for_requests(
        [r_found, r_missing, r_wrong_type],
        store=store,
        runner=runner,
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )
    # Single bulk DB call executed for all 3 CURIEs.
    assert len(calls) == 1
    assert calls[0]["kwargs"]["method"] == "get_ontology_terms"

    # Seed through REAL Alliance CompactValidatorRuntime + capture_lookup.
    compact_runtime = build_compact_validator_runtime(
        [r_found, r_missing, r_wrong_type],
        result_schema=OntologyTermValidationResult,
    )
    payload: dict[str, Any] = {}
    seeded = attach_prefetched_lookups(
        compact_runtime,
        payload,
        [r_found, r_missing, r_wrong_type],
        store=store,
        registry=registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    assert seeded == ["r_found", "r_missing", "r_wrong"]
    # Single real bulk get_ontology_terms lookup preserved in ledger (no fabricated get_ontology_term calls).
    assert len(payload["prefetched_lookups"]) == 1
    entry = payload["prefetched_lookups"][0]
    assert entry["query"]["method"] == "get_ontology_terms"
    assert [r["request_id"] for r in entry["result"]["validator_record_refs"]] == ["r_found"]
    # Contradictory bulk-wide diagnostics are omitted from the scoped model view.
    assert "candidate_count" not in entry["result"]
    assert "explanation" not in entry["result"]
    assert "lookup_attempts" not in entry["result"]
    # Verify ontology source_path aligns when a second item is selected (index 1 in raw, index 0 in filtered view).
    r_eco = _req("r_eco", "ontology_term_validation", selected_inputs={"curie": "ECO:0000314", "ontology_term_type": "ECOTerm"})
    rt_eco = build_compact_validator_runtime([r_eco], result_schema=OntologyTermValidationResult)
    eco_payload: dict[str, Any] = {}
    attach_prefetched_lookups(
        rt_eco,
        eco_payload,
        [r_eco],
        store=store,
        registry=registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    eco_ref = eco_payload["prefetched_lookups"][0]["result"]["validator_record_refs"][0]
    assert eco_ref["source_path"] == "/data/0"  # index 0 in filtered 1-item view
    assert rt_eco.workspace._records[eco_ref["record_ref"]][2].source_path == "/data/1"  # index 1 in raw bulk ledger

    # Malformed cached bulk ontology payloads (None, [None], "not-a-list") are never matched or seeded.
    for malformed_data in (None, [None], "not-a-list"):
        bad_store = PrefetchStore()
        bad_store.put(
            PrefetchRecord(
                tool_id="agr_curation_query",
                arguments={"method": "get_ontology_terms", "terms": ["DOID:162", "ECO:0000314"]},
                payload={"status": "ok", "data": malformed_data},
                duration_ms=1.0,
                is_bulk=True,
            )
        )
        rt_bad = build_compact_validator_runtime([r_eco], result_schema=OntologyTermValidationResult)
        bad_payload: dict[str, Any] = {}
        assert (
            attach_prefetched_lookups(
                rt_bad,
                bad_payload,
                [r_eco],
                store=bad_store,
                registry=registry,
                allowed_tool_names={"agr_curation_query"},
                tool_policy_checker=_allow_all_policies,
            )
            == []
        )
        assert "prefetched_lookups" not in bad_payload
    # Per-request ledger records actual bulk method & single call_id while accurately reflecting outcome/count.
    cid_f, att_found = compact_runtime.workspace._lookups["r_found"][0]
    cid_m, att_missing = compact_runtime.workspace._lookups["r_missing"][0]
    cid_w, att_wrong = compact_runtime.workspace._lookups["r_wrong"][0]
    assert cid_f == cid_m == cid_w == entry["lookup_ref"]
    assert att_found.method == "get_ontology_terms" and att_found.outcome == "success" and att_found.result_count == 1
    assert att_missing.method == "get_ontology_terms" and att_missing.outcome == "not_found" and att_missing.result_count == 0
    assert att_wrong.method == "get_ontology_terms" and att_wrong.outcome == "not_found" and att_wrong.result_count == 0


def test_real_gene_builder_stage_and_patch_trigger_prefetch_and_seed_real_compact_runtime():
    from src.lib.config.schema_discovery import discover_agent_schemas
    GeneResultEnvelope = discover_agent_schemas()["GeneResultEnvelope"]

    registry = load_curation_adapter_registry()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_genes_bulk": {
                "status": "ok",
                "lookup_status": "ok",
                "returned_count": 2,
                "data": {
                    "total_matches": 1,
                    "resolved_count": 1,
                    "items": [
                        {
                            "input": "Shh",
                            "lookup_status": "ok",
                            "results": [
                                {
                                    "curie": "MGI:98297",
                                    "symbol": "Shh",
                                    "name": "sonic hedgehog",
                                    "taxon_curie": "NCBITaxon:10090",
                                    "data_provider": "MGI",
                                }
                            ],
                        },
                        {
                            "input": "Gli1",
                            "lookup_status": "ok",
                            "results": [
                                {
                                    "curie": "MGI:95727",
                                    "symbol": "Gli1",
                                    "name": "GLI-Kruppel family member GLI1",
                                    "taxon_curie": "NCBITaxon:10090",
                                    "data_provider": "MGI",
                                }
                            ],
                        },
                    ]
                },
            },
            "get_data_provider": {"status": "ok", "data": [{"abbreviation": "MGI"}]},
        },
        calls,
    )

    ws = ExtractionBuilderWorkspace(run_id="real-gene-builder-run", document_id="doc-1")
    evidence = [
        {
            "evidence_record_id": "ev-1",
            "entity": "Shh",
            "verified_quote": "Shh and Gli1 were analyzed in mouse embryos.",
            "page": 2,
            "section": "Results",
            "chunk_id": "chunk-1",
        }
    ]
    coord = ValidationPrefetchCoordinator(
        workspace=ws,
        evidence_records_provider=lambda: evidence,
        runner_provider=lambda: runner,
        adapter_registry=registry,
        tool_policy_checker=_allow_all_policies,
        coalesce_ms=80,
        max_concurrency=2,
    )
    ws.set_mutation_observer(coord)

    ws_token = set_active_extraction_builder_workspace(ws)
    ev_token = set_active_evidence_records(evidence)
    try:
        # Exercise the REAL Alliance gene builder stage + patch entry points (which use CANDIDATE_STATUS_VALID).
        res1 = _stage_gene_mention_evidence_impl(
            pending_ref_id="g-shh",
            mention="Shh",
            evidence_record_ids=["ev-1"],
            identity_resolution_notes=["Mouse symbol stated in Results."],
            confidence="high",
            rationale="Shh is explicitly studied in the paper.",
            species="Mus musculus",
            taxon_hint="NCBITaxon:10090",
            data_provider_hint="MGI",
        )
        assert res1.status == "ok"
        res2 = _stage_gene_mention_evidence_impl(
            pending_ref_id="g-gli",
            mention="Gli2",
            evidence_record_ids=["ev-1"],
            identity_resolution_notes=["Mouse symbol stated in Results."],
            confidence="high",
            rationale="Initial staged symbol before patch.",
            species="Mus musculus",
            taxon_hint="NCBITaxon:10090",
            data_provider_hint="MGI",
        )
        assert res2.status == "ok"
        res2_patch = _patch_gene_mention_evidence_impl(
            candidate_id=res2.data["candidate_id"],
            pending_ref_id="g-gli",
            updates=[
                {"field_path": "mention", "string_value": "Gli1"},
                {"field_path": "rationale", "string_value": "Corrected to Gli1 via patch."},
            ],
        )
        assert res2_patch.status == "ok"

        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if any(c["kwargs"].get("method") == "search_genes_bulk" for c in calls):
                break
            time.sleep(0.02)

        store = coord.drain_in_flight(timeout_seconds=2.0)
        bulk_calls = [c for c in calls if c["kwargs"].get("method") == "search_genes_bulk"]
        assert len(bulk_calls) == 1
        assert bulk_calls[0]["priority"] == "prefetch"
        assert set(bulk_calls[0]["kwargs"]["gene_symbols"]) == {"Shh", "Gli1"}
        assert "Gli2" not in bulk_calls[0]["kwargs"]["gene_symbols"]

        # Verify seeding through REAL Alliance CompactValidatorRuntime + capture_lookup.
        req_shh = _req("req-shh", "gene_validation", selected_inputs={"mention": "Shh", "data_provider_hint": "MGI"})
        req_gli1 = _req("req-gli1", "gene_validation", selected_inputs={"mention": "Gli1", "data_provider_hint": "MGI"})
        compact_runtime = build_compact_validator_runtime(
            [req_shh, req_gli1],
            result_schema=GeneResultEnvelope,
        )
        provider_payload: dict[str, Any] = {}
        with active_prefetch_store(store):
            seeded = attach_prefetched_lookups(
                compact_runtime,
                provider_payload,
                [req_shh, req_gli1],
                registry=registry,
                allowed_tool_names={"agr_curation_query"},
                tool_policy_checker=_allow_all_policies,
            )
        assert seeded == ["req-shh", "req-gli1"]
        refs = {
            row["request_id"]: row["value"]
            for row in provider_payload["prefetched_lookups"][0]["result"]["validator_record_refs"]
        }
        assert refs == {"req-shh": "MGI:98297", "req-gli1": "MGI:95727"}
    finally:
        reset_active_evidence_records(ev_token)
        reset_active_extraction_builder_workspace(ws_token)
        coord.close()


def test_gene_zero_hit_prefetch_fallback_uses_structured_proposed_symbol_only_and_skips_parenthetical_and_hits():
    from src.lib.config.schema_discovery import get_agent_schema

    GeneResultEnvelope = get_agent_schema("GeneResultEnvelope")
    registry = load_curation_adapter_registry()
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    req_prop = _req(
        "g-prop",
        "gene_validation",
        selected_inputs={"mention": "Drosophila wingless", "proposed_symbol": "wg", "data_provider": "FB"},
    )
    req_hit = _req(
        "g-hit",
        "gene_validation",
        selected_inputs={"mention": "timeless", "proposed_symbol": "tim", "data_provider": "FB"},
    )
    req_prop_curie = _req(
        "g-curie-prop",
        "gene_validation",
        selected_inputs={"mention": "mystery gene", "proposed_symbol": "FB:FBgn0000123", "data_provider": "FB"},
    )
    # Parenthetical mentions without structured proposed_symbol MUST NOT trigger regex fallback!
    req_sufu = _req("g-sufu", "gene_validation", selected_inputs={"mention": "Su(fu)", "data_provider": "FB"})
    req_sudx = _req(
        "g-sudx",
        "gene_validation",
        selected_inputs={"mention": "Suppressor of deltex (Su(dx))", "data_provider": "FB"},
    )
    req_crumbs_no_prop = _req(
        "g-crumbs-nop",
        "gene_validation",
        selected_inputs={"mention": "crumbs (crb)", "data_provider": "FB"},
    )
    req_wt = _req("g-wt", "gene_validation", selected_inputs={"mention": "foo (WT)", "data_provider": "FB"})

    calls: list[dict[str, Any]] = []

    def _bulk_resp(args):
        items = []
        for sym in args["gene_symbols"]:
            if sym == "timeless":
                items.append(
                    {
                        "input": sym,
                        "status": "resolved",
                        "lookup_status": "ok",
                        "results": [{"curie": "FB:FBgn0014396", "symbol": "tim", "name": "timeless", "taxon": "NCBITaxon:7227"}],
                        "coverage": {"returned_count": 1, "complete": True, "result_capped": False, "source_failed": False},
                    }
                )
            else:
                items.append(
                    {
                        "input": sym,
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"returned_count": 0, "complete": True, "result_capped": False, "source_failed": False},
                    }
                )
        return {"status": "ok", "lookup_status": "ok", "data": {"items": items}}

    def _single_resp(args):
        sym = args["gene_symbol"]
        if sym == "wg":
            return {
                "status": "ok",
                "lookup_status": "ok",
                "data": [{"curie": "FB:FBgn0284084", "symbol": "wg", "name": "wingless", "taxon": "NCBITaxon:7227"}],
                "coverage": {"returned_count": 1, "complete": True, "result_capped": False, "source_failed": False},
            }
        raise AssertionError(f"Unexpected fallback search_genes call for {sym!r}")

    store = PrefetchStore()
    execute_prefetch_for_requests(
        [req_prop, req_hit, req_prop_curie, req_sufu, req_sudx, req_crumbs_no_prop, req_wt],
        store=store,
        runner=_fake_runner_factory(
            {"search_genes_bulk": _bulk_resp, "search_genes": _single_resp},
            calls,
        ),
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )

    single_fallback_symbols = [
        c["kwargs"]["gene_symbol"]
        for c in calls
        if c["kwargs"].get("method") == "search_genes"
    ]
    assert single_fallback_symbols == ["wg"]

    # Verify attach_prefetched_lookups attaches BOTH the 0-hit primary AND the fallback records cleanly!
    compact_runtime = build_compact_validator_runtime(
        [req_prop, req_hit, req_sufu],
        result_schema=GeneResultEnvelope,
    )
    provider_payload: dict[str, Any] = {}
    with active_prefetch_store(store):
        seeded = attach_prefetched_lookups(
            compact_runtime,
            provider_payload,
            [req_prop, req_hit, req_sufu],
            registry=registry,
            allowed_tool_names={"agr_curation_query"},
            tool_policy_checker=_allow_all_policies,
        )
    assert seeded == ["g-prop", "g-hit", "g-sufu"]
    assert [r.candidate.value for _, r in compact_runtime.workspace.scoped_record_entries("g-prop")] == ["FB:FBgn0284084"]
    assert [r.candidate.value for _, r in compact_runtime.workspace.scoped_record_entries("g-hit")] == ["FB:FBgn0014396"]
    assert compact_runtime.workspace.scoped_record_entries("g-sufu") == ()
    assert len(compact_runtime.workspace.lookup_attempts("g-hit")) == 1
    assert len(compact_runtime.workspace.lookup_attempts("g-prop")) == 2
    assert len(compact_runtime.workspace.lookup_attempts("g-sufu")) == 1

    # Verify negative _payload_result_count / incomplete coverage cases NEVER trigger fallback.
    incomplete_or_failed_payloads = [
        # Single lookup with complete=False and detail_missing_count > 0
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": [],
            "coverage": {"returned_count": 0, "complete": False, "detail_missing_count": 2, "source_failed": False},
        },
        # Single lookup with failed / timeout / unknown status
        {"status": "failed", "lookup_status": "failed", "data": []},
        {"status": "timeout", "lookup_status": "timeout", "data": []},
        {"status": "partial", "data": []},
        # Bulk lookup with empty items list
        {"status": "ok", "lookup_status": "not_found", "data": {"items": []}},
        # Bulk lookup with per-entry source_failed=True (real bulk status="no_matches")
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": {
                "items": [
                    {
                        "input": "Drosophila wingless",
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"returned_count": 0, "source_failed": True, "complete": False},
                    }
                ]
            },
        },
        # Bulk lookup with per-entry bulk_display_capped=True (real bulk status="no_matches")
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": {
                "items": [
                    {
                        "input": "Drosophila wingless",
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"returned_count": 0, "bulk_display_capped": True, "complete": False},
                    }
                ]
            },
        },
        # Absent coverage, empty coverage {}, missing complete, and contradictory returned_count
        {"status": "ok", "lookup_status": "not_found", "data": []},
        {"status": "ok", "lookup_status": "not_found", "data": [], "coverage": {}},
        {"status": "ok", "lookup_status": "not_found", "data": [], "coverage": {"returned_count": 0}},
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": [],
            "coverage": {"complete": True, "returned_count": 2},
        },
        # Bulk item with absent coverage, empty coverage, missing complete, contradictory returned_count
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": {
                "items": [
                    {
                        "input": "Drosophila wingless",
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                    }
                ]
            },
        },
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": {
                "items": [
                    {
                        "input": "Drosophila wingless",
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"complete": True, "returned_count": 2},
                    }
                ]
            },
        },
        # Missing returned_count in coverage (single & bulk) must NOT default to 0
        {"status": "ok", "lookup_status": "not_found", "data": [], "coverage": {"complete": True}},
        {
            "status": "ok",
            "lookup_status": "not_found",
            "data": {
                "items": [
                    {
                        "input": "Drosophila wingless",
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {"complete": True},
                    }
                ]
            },
        },
        # data=None with status="ok" (not explicitly "not_found")
        {"status": "ok", "data": None, "coverage": {"complete": True}},
        # data=None with status="not_found" but complete=False
        {"status": "ok", "lookup_status": "not_found", "data": None, "coverage": {"complete": False}},
    ]
    for bad_payload in incomplete_or_failed_payloads:
        assert planner.plan_zero_hit_fallback(req_prop, [bad_payload]) == [], f"Unexpected fallback for {bad_payload}"

    # Positive check: data=None with explicit lookup_status="not_found" and clean complete=True DOES trigger fallback.
    clean_none_payload = {
        "status": "ok",
        "lookup_status": "not_found",
        "data": None,
        "coverage": {"returned_count": 0, "complete": True, "source_failed": False},
    }
    fb_items = planner.plan_zero_hit_fallback(req_prop, [clean_none_payload])
    assert len(fb_items) == 1
    assert fb_items[0].arguments["gene_symbol"] == "wg"


def test_shared_call_id_primary_and_fallback_merge_paged_view_without_duplicates():
    from src.lib.config.schema_discovery import get_agent_schema

    GeneResultEnvelope = get_agent_schema("GeneResultEnvelope")
    registry = load_curation_adapter_registry()

    req_b = _req(
        "req-B",
        "gene_validation",
        selected_inputs={"mention": "wg", "data_provider": "FB"},
    )
    req_a = _req(
        "req-A",
        "gene_validation",
        selected_inputs={"mention": "Drosophila wingless", "proposed_symbol": "wg", "data_provider": "FB"},
    )

    store = PrefetchStore()
    primary_zero_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={
            "method": "search_genes",
            "gene_symbol": "Drosophila wingless",
            "include_synonyms": True,
            "limit": 20,
            "data_provider": "FB",
        },
        payload={
            "status": "ok",
            "lookup_status": "not_found",
            "data": [],
            "coverage": {"returned_count": 0, "complete": True, "result_capped": False, "source_failed": False},
        },
        duration_ms=1.0,
        is_bulk=False,
        ok=True,
    )
    shared_wg_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments={
            "method": "search_genes",
            "gene_symbol": "wg",
            "include_synonyms": True,
            "limit": 20,
            "data_provider": "FB",
        },
        payload={
            "status": "ok",
            "lookup_status": "ok",
            "data": [{"curie": "FB:FBgn0284084", "symbol": "wg", "name": "wingless", "taxon": "NCBITaxon:7227"}],
            "coverage": {"returned_count": 1, "complete": True, "result_capped": False, "source_failed": False},
        },
        duration_ms=1.0,
        is_bulk=False,
        ok=True,
    )
    store.put(primary_zero_rec)
    store.put(shared_wg_rec)

    compact_runtime = build_compact_validator_runtime(
        [req_b, req_a],
        result_schema=GeneResultEnvelope,
    )
    provider_payload: dict[str, Any] = {}
    seeded = attach_prefetched_lookups(
        compact_runtime,
        provider_payload,
        [req_b, req_a],
        store=store,
        registry=registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    assert seeded == ["req-B", "req-A"]

    # Primary (req-B) and fallback (req-A) use distinct lookup_refs so Phase 2
    # never overwrites Phase 1's stored paged view or emits duplicate lookup_refs.
    primary_ref = shared_wg_rec.prefetch_id
    fallback_ref = f"{shared_wg_rec.prefetch_id}:fallback"
    lookup_refs = [v["lookup_ref"] for v in provider_payload["prefetched_lookups"]]
    assert len(lookup_refs) == len(set(lookup_refs))
    assert primary_ref in lookup_refs
    assert fallback_ref in lookup_refs

    primary_view = next(v for v in provider_payload["prefetched_lookups"] if v["lookup_ref"] == primary_ref)
    fallback_view = next(v for v in provider_payload["prefetched_lookups"] if v["lookup_ref"] == fallback_ref)
    assert {r["request_id"] for r in primary_view["result"]["validator_lookup_refs"]} == {"req-B"}
    assert {r["request_id"] for r in primary_view["result"]["validator_record_refs"]} == {"req-B"}
    assert {r["request_id"] for r in fallback_view["result"]["validator_lookup_refs"]} == {"req-A"}
    assert {r["request_id"] for r in fallback_view["result"]["validator_record_refs"]} == {"req-A"}

    # Paging each stored lookup_ref in compact_runtime retains its own intact catalog!
    paged_b = compact_runtime._bounded_lookup_view(
        compact_runtime._lookup_views[primary_ref],
        {"offset": 0, "limit": 5},
    )
    paged_a = compact_runtime._bounded_lookup_view(
        compact_runtime._lookup_views[fallback_ref],
        {"offset": 0, "limit": 5},
    )
    assert {r["request_id"] for r in paged_b["validator_lookup_refs"]} == {"req-B"}
    assert {r["request_id"] for r in paged_b["validator_record_refs"]} == {"req-B"}
    assert {r["request_id"] for r in paged_a["validator_lookup_refs"]} == {"req-A"}
    assert {r["request_id"] for r in paged_a["validator_record_refs"]} == {"req-A"}

    # Re-attaching is idempotent (neither primary nor fallback re-registers).
    second_seeded = attach_prefetched_lookups(
        compact_runtime,
        provider_payload,
        [req_b, req_a],
        store=store,
        registry=registry,
        allowed_tool_names={"agr_curation_query"},
        tool_policy_checker=_allow_all_policies,
    )
    assert second_seeded == []


def test_xenbase_provider_and_taxon_preserve_scope_in_primary_coalescing_and_fallback(monkeypatch):
    monkeypatch.setenv("VALIDATION_PREFETCH_SEARCH_LIMIT", "15")
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    registry = load_curation_adapter_registry()

    # Initial gene planning: XB provider hint and NCBITaxon:8355 both scope to XB;
    # free-text Xenopus species and unknown taxon controls remain unscoped.
    g_xb_provider = planner.plan_request(
        _req("xb-g1", "gene_validation", selected_inputs={"mention": "pax6", "data_provider_hint": "xb"})
    )
    g_xb_taxon = planner.plan_request(
        _req("xb-g2", "gene_validation", selected_inputs={"mention": "sox2", "taxon_id": "NCBITaxon:8355"})
    )
    g_free_text = planner.plan_request(
        _req("xb-g3", "gene_validation", selected_inputs={"mention": "noggin", "species": "Xenopus laevis"})
    )
    g_unknown_taxon = planner.plan_request(
        _req(
            "xb-g4",
            "gene_validation",
            selected_inputs={"mention": "bmp4", "taxon_id": "NCBITaxon:999999", "species": "Xenopus laevis"},
        )
    )
    assert g_xb_provider[0].arguments["data_provider"] == "XB"
    assert g_xb_provider[0].bulk_group == "XB"
    assert g_xb_taxon[0].arguments["data_provider"] == "XB"
    assert g_xb_taxon[0].bulk_group == "XB"
    assert "data_provider" not in g_free_text[0].arguments and g_free_text[0].bulk_group == ""
    assert "data_provider" not in g_unknown_taxon[0].arguments and g_unknown_taxon[0].bulk_group == ""

    # Allele planning with XB and NCBITaxon:8355 plus controls.
    a_xb_provider = planner.plan_request(
        _req("xb-a1", "allele_validation", selected_inputs={"mention": "pax6[tm1]", "data_provider": "XB"})
    )
    a_xb_taxon = planner.plan_request(
        _req("xb-a2", "allele_validation", selected_inputs={"mention": "sox2[cr1]", "taxon_hint": "NCBITaxon:8355"})
    )
    a_free_text = planner.plan_request(
        _req("xb-a3", "allele_validation", selected_inputs={"mention": "nog[1]", "species": "Xenopus laevis"})
    )
    a_unknown_taxon = planner.plan_request(
        _req("xb-a4", "allele_validation", selected_inputs={"mention": "bmp4[1]", "taxon_id": "NCBITaxon:999999"})
    )
    assert a_xb_provider[0].arguments["data_provider"] == "XB"
    assert a_xb_provider[0].bulk_group == "XB"
    assert a_xb_taxon[0].arguments["data_provider"] == "XB"
    assert a_xb_taxon[0].bulk_group == "XB"
    assert "data_provider" not in a_free_text[0].arguments and a_free_text[0].bulk_group == ""
    assert "data_provider" not in a_unknown_taxon[0].arguments and a_unknown_taxon[0].bulk_group == ""

    # Ontology anatomy/life_stage and AGM lookups also preserve XB from provider or taxon.
    o_anat = planner.plan_request(
        _req(
            "xb-o1",
            "ontology_term_validation",
            selected_inputs={"label": "neural plate", "ontology_family": "anatomy", "taxon_id": "NCBITaxon:8355"},
        )
    )
    o_stage = planner.plan_request(
        _req(
            "xb-o2",
            "ontology_term_validation",
            selected_inputs={"label": "NF stage 10", "ontology_family": "life_stage", "data_provider": "XB"},
        )
    )
    agm_xb = planner.plan_request(
        _req("xb-agm1", "agm_validation", selected_inputs={"subject_label": "J-strain", "data_provider": "XB"})
    )
    assert o_anat[0].arguments["method"] == "search_anatomy_terms"
    assert o_anat[0].arguments["data_provider"] == "XB"
    assert o_stage[0].arguments["method"] == "search_life_stage_terms"
    assert o_stage[0].arguments["data_provider"] == "XB"
    assert agm_xb[0].arguments["method"] == "map_entity_names_to_curies"
    assert agm_xb[0].arguments["data_provider"] == "XB"

    # Coalescing keeps XB-scoped searches separate from unscoped free-text/unknown-taxon controls.
    coalesced = planner.coalesce(
        g_xb_provider
        + g_xb_taxon
        + g_free_text
        + g_unknown_taxon
        + a_xb_provider
        + a_xb_taxon
        + a_free_text
        + a_unknown_taxon
    )
    gene_bulks = [c for c in coalesced if c.is_bulk and c.arguments["method"] == "search_genes_bulk"]
    allele_bulks = [c for c in coalesced if c.is_bulk and c.arguments["method"] == "search_alleles_bulk"]
    assert len(gene_bulks) == 2
    gene_bulk_by_provider = {c.arguments.get("data_provider"): c.arguments["gene_symbols"] for c in gene_bulks}
    assert gene_bulk_by_provider == {
        "XB": ["pax6", "sox2"],
        None: ["noggin", "bmp4"],
    }
    assert len(allele_bulks) == 2
    allele_bulk_by_provider = {c.arguments.get("data_provider"): c.arguments["allele_symbols"] for c in allele_bulks}
    assert allele_bulk_by_provider == {
        "XB": ["pax6[tm1]", "sox2[cr1]"],
        None: ["nog[1]", "bmp4[1]"],
    }

    # End-to-end primary + zero-hit secondary symbol search preserves data_provider="XB"
    # for XB and NCBITaxon:8355, and omits data_provider for free-text / unknown-taxon controls.
    req_xb_provider = _req(
        "fb-xb-p",
        "gene_validation",
        selected_inputs={
            "mention": "Xenopus paired box 6",
            "proposed_symbol": "pax6",
            "data_provider_hint": "XB",
        },
    )
    req_xb_taxon = _req(
        "fb-xb-t",
        "gene_validation",
        selected_inputs={
            "mention": "Xenopus SRY-box 2",
            "proposed_symbol": "sox2",
            "taxon_id": "NCBITaxon:8355",
        },
    )
    req_free_text = _req(
        "fb-free",
        "gene_validation",
        selected_inputs={
            "mention": "Xenopus noggin",
            "proposed_symbol": "nog",
            "species": "Xenopus laevis",
        },
    )
    req_unknown_taxon = _req(
        "fb-unk",
        "gene_validation",
        selected_inputs={
            "mention": "Xenopus bmp4",
            "proposed_symbol": "bmp4",
            "taxon_id": "NCBITaxon:999999",
            "species": "Xenopus laevis",
        },
    )

    calls: list[dict[str, Any]] = []

    def _zero_hit_bulk(args):
        return {
            "status": "ok",
            "lookup_status": "ok",
            "data": {
                "items": [
                    {
                        "input": sym,
                        "status": "no_matches",
                        "lookup_status": "not_found",
                        "results": [],
                        "coverage": {
                            "returned_count": 0,
                            "complete": True,
                            "result_capped": False,
                            "source_failed": False,
                        },
                    }
                    for sym in args["gene_symbols"]
                ]
            },
        }

    def _fallback_single(args):
        return {
            "status": "ok",
            "lookup_status": "ok",
            "data": [],
            "coverage": {
                "returned_count": 0,
                "complete": True,
                "result_capped": False,
                "source_failed": False,
            },
        }

    store = PrefetchStore()
    execute_prefetch_for_requests(
        [req_xb_provider, req_xb_taxon, req_free_text, req_unknown_taxon],
        store=store,
        runner=_fake_runner_factory(
            {"search_genes_bulk": _zero_hit_bulk, "search_genes": _fallback_single},
            calls,
        ),
        registry=registry,
        tool_policy_checker=_allow_all_policies,
    )

    primary_bulks = [c["kwargs"] for c in calls if c["kwargs"].get("method") == "search_genes_bulk"]
    assert {c.get("data_provider"): c["gene_symbols"] for c in primary_bulks} == {
        "XB": ["Xenopus paired box 6", "Xenopus SRY-box 2"],
        None: ["Xenopus noggin", "Xenopus bmp4"],
    }

    secondary_singles = {
        c["kwargs"]["gene_symbol"]: c["kwargs"].get("data_provider")
        for c in calls
        if c["kwargs"].get("method") == "search_genes"
    }
    assert secondary_singles == {
        "pax6": "XB",
        "sox2": "XB",
        "nog": None,
        "bmp4": None,
    }


def test_prefetch_provider_inference_follows_configured_groups(monkeypatch):
    from agr_ai_curation_alliance import provider_mappings

    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    monkeypatch.setattr(
        provider_mappings,
        "list_groups",
        lambda: [
            SimpleNamespace(group_id="XB", taxon="NCBITaxon:8355", name="Xenbase", species="Xenopus laevis"),
            SimpleNamespace(group_id="CUSTOM", taxon="NCBITaxon:424242", name="Custom", species="Custom sp."),
            SimpleNamespace(group_id="NOTAXON", taxon=None, name="No Taxon", species=None),
        ],
    )

    custom_by_provider = planner.plan_request(
        _req("c1", "gene_validation", selected_inputs={"mention": "foo", "data_provider_hint": "custom"})
    )
    custom_by_taxon = planner.plan_request(
        _req("c2", "gene_validation", selected_inputs={"mention": "bar", "taxon_id": "NCBITaxon:424242"})
    )
    no_taxon_group = planner.plan_request(
        _req("c3", "gene_validation", selected_inputs={"mention": "baz", "data_provider": "NOTAXON"})
    )
    unconfigured = planner.plan_request(
        _req("c4", "gene_validation", selected_inputs={"mention": "qux", "data_provider": "MGI"})
    )

    assert custom_by_provider[0].arguments["data_provider"] == "CUSTOM"
    assert custom_by_taxon[0].arguments["data_provider"] == "CUSTOM"
    assert "data_provider" not in no_taxon_group[0].arguments
    assert "data_provider" not in unconfigured[0].arguments


def test_prefetch_provider_inference_propagates_group_loading_errors(monkeypatch):
    from agr_ai_curation_alliance import provider_mappings

    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    def _boom():
        raise RuntimeError("groups.yaml unreadable")

    monkeypatch.setattr(provider_mappings, "list_groups", _boom)

    with pytest.raises(RuntimeError, match="groups.yaml unreadable"):
        planner.plan_request(
            _req("err-1", "gene_validation", selected_inputs={"mention": "pax6", "data_provider_hint": "XB"})
        )


def test_prefetch_provider_inference_excludes_ambiguous_duplicate_taxa(monkeypatch):
    from agr_ai_curation_alliance import provider_mappings

    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER
    monkeypatch.setattr(
        provider_mappings,
        "list_groups",
        lambda: [
            SimpleNamespace(group_id="MODA", taxon="NCBITaxon:10090", name="Mod A", species="Mus musculus"),
            SimpleNamespace(group_id="MODB", taxon="NCBITaxon:10090", name="Mod B", species="Mus musculus"),
            SimpleNamespace(group_id="XB", taxon="NCBITaxon:8355", name="Xenbase", species="Xenopus laevis"),
        ],
    )

    by_duplicate_taxon = planner.plan_request(
        _req("dup-1", "gene_validation", selected_inputs={"mention": "Shh", "taxon_id": "NCBITaxon:10090"})
    )
    by_explicit_a = planner.plan_request(
        _req("dup-2", "gene_validation", selected_inputs={"mention": "Shh", "data_provider": "MODA"})
    )
    by_explicit_b = planner.plan_request(
        _req("dup-3", "gene_validation", selected_inputs={"mention": "Shh", "data_provider": "MODB"})
    )
    by_unique_taxon = planner.plan_request(
        _req("dup-4", "gene_validation", selected_inputs={"mention": "pax6", "taxon_id": "NCBITaxon:8355"})
    )

    assert "data_provider" not in by_duplicate_taxon[0].arguments
    assert by_duplicate_taxon[0].bulk_group == ""
    assert by_explicit_a[0].arguments["data_provider"] == "MODA"
    assert by_explicit_b[0].arguments["data_provider"] == "MODB"
    assert by_unique_taxon[0].arguments["data_provider"] == "XB"


def test_prefetch_preserves_sgd_species_taxon_alias_only_when_sgd_configured_and_unambiguous(monkeypatch):
    from agr_ai_curation_alliance import provider_mappings

    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    # With default config/groups.yaml (SGD configured on NCBITaxon:559292), NCBITaxon:4932 resolves to SGD.
    sgd_alias_default = planner.plan_request(
        _req("sgd-1", "gene_validation", selected_inputs={"mention": "CDC28", "taxon_id": "NCBITaxon:4932"})
    )
    assert sgd_alias_default[0].arguments["data_provider"] == "SGD"
    assert sgd_alias_default[0].bulk_group == "SGD"

    # When SGD is absent from configured groups, NCBITaxon:4932 must NOT resolve to SGD.
    monkeypatch.setattr(
        provider_mappings,
        "list_groups",
        lambda: [
            SimpleNamespace(group_id="XB", taxon="NCBITaxon:8355", name="Xenbase", species="Xenopus laevis"),
        ],
    )
    sgd_alias_unconfigured = planner.plan_request(
        _req("sgd-2", "gene_validation", selected_inputs={"mention": "CDC28", "taxon_id": "NCBITaxon:4932"})
    )
    assert "data_provider" not in sgd_alias_unconfigured[0].arguments

    # When another configured group claims NCBITaxon:4932 alongside SGD, the alias is ambiguous and excluded.
    monkeypatch.setattr(
        provider_mappings,
        "list_groups",
        lambda: [
            SimpleNamespace(group_id="SGD", taxon="NCBITaxon:559292", name="SGD", species="S. cerevisiae"),
            SimpleNamespace(group_id="YEAST2", taxon="NCBITaxon:4932", name="Yeast 2", species="S. cerevisiae"),
        ],
    )
    sgd_alias_ambiguous = planner.plan_request(
        _req("sgd-3", "gene_validation", selected_inputs={"mention": "CDC28", "taxon_id": "NCBITaxon:4932"})
    )
    assert "data_provider" not in sgd_alias_ambiguous[0].arguments
