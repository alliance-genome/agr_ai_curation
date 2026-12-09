"""Alliance package unit tests for validation prefetch planner and builder materialization."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from typing import Any

from agr_ai_curation_alliance.validation_prefetch import (
    ALLIANCE_PACKAGE_ID,
    ALLIANCE_VALIDATION_PREFETCH_PLANNER,
)
from src.lib.curation_workspace.adapter_registry import load_curation_adapter_registry
from src.lib.domain_packs.compact_decisions import CanonicalValidatorRecord, DecisionContract
from src.lib.domain_packs.compact_runtime import CapturedValidatorLookup, CompactValidatorRuntime
from src.lib.domain_packs.validation_prefetch import (
    PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION,
    PrefetchRecord,
    ValidationPrefetchCoordinator,
    active_prefetch_store,
    attach_prefetched_lookups,
)
from src.lib.openai_agents.extraction_builder_workspace import ExtractionBuilderWorkspace
from src.schemas.domain_validator import (
    DomainValidationRequest,
    ValidatorCandidate,
    ValidatorLookupAttempt,
)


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


def test_alliance_planner_covers_all_eight_validator_families_and_bulk_coalescing():
    planner = ALLIANCE_VALIDATION_PREFETCH_PLANNER

    # 1. gene_validation (CURIE + two symbols for bulk coalescing)
    g_curie = planner.plan_request(_req("g1", "gene_validation", selected_inputs={"proposed_gene_id": "MGI:98297"}))
    assert g_curie[0].arguments == {"method": "get_gene_by_id", "gene_id": "MGI:98297"}
    g_sym1 = planner.plan_request(
        _req("g2", "gene_validation", selected_inputs={"mention": "Shh", "species": "Mus musculus"})
    )
    g_sym2 = planner.plan_request(
        _req("g3", "gene_validation", selected_inputs={"mention": "Ptch1", "taxon_id": "NCBITaxon:10090"})
    )
    assert g_sym1[0].bulk_family == "gene_search" and g_sym1[0].bulk_group == "MGI"
    assert g_sym2[0].bulk_family == "gene_search" and g_sym2[0].bulk_group == "MGI"

    # 2. allele_validation (CURIE + two symbols for bulk coalescing)
    a_curie = planner.plan_request(_req("a1", "allele_validation", selected_inputs={"mention": "FB:FBal0001"}))
    assert a_curie[0].arguments == {"method": "get_allele_by_id", "allele_id": "FB:FBal0001"}
    a_sym1 = planner.plan_request(
        _req("a2", "allele_validation", selected_inputs={"mention": "w[1118]", "data_provider_hint": "FB"})
    )
    a_sym2 = planner.plan_request(
        _req("a3", "allele_validation", selected_inputs={"mention": "y[1]", "species": "Drosophila melanogaster"})
    )

    # 3. ontology_term_validation (CURIE, anatomy, life_stage, GO, phenotype mapping, repeated terms)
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
    assert cv[0].arguments["subset"] == "disease"

    # 5. data_provider_validation
    dp = planner.plan_request(_req("dp1", "data_provider_validation", selected_inputs={"abbreviation": "MGI"}))
    assert dp[0].arguments == {"method": "get_data_provider", "abbreviation": "MGI"}

    # 6. agm_validation (CURIE and label+taxon)
    agm_c = planner.plan_request(_req("agm1", "agm_validation", selected_inputs={"subject_identifier": "MGI:12345"}))
    assert agm_c[0].arguments["method"] == "map_entity_curies_to_info"
    agm_l = planner.plan_request(
        _req("agm2", "agm_validation", selected_inputs={"subject_label": "C57BL/6J", "taxon": "NCBITaxon:10090"})
    )
    assert agm_l[0].arguments["method"] == "map_entity_names_to_curies"

    # 7. reference_validation
    ref = planner.plan_request(_req("ref1", "reference_validation", selected_inputs={"pmid": "PMID:12345678"}))
    assert ref[0].tool_id == "agr_literature_reference_lookup"
    assert ref[0].arguments == {"method": "get_literature_reference", "identifier": "PMID:12345678"}

    # 8. composite experimental_condition_validation
    cond = planner.plan_request(
        _req(
            "ec1",
            "experimental_condition_validation",
            selected_inputs={
                "condition_components": {
                    "condition_class_curie": "ZECO:0000104",
                    "condition_chemical_name": "ethanol",
                    "condition_unit": "mM",
                    "condition_quantity": "concentration",
                    "data_provider": "ZFIN",
                }
            },
        )
    )
    cond_methods = [it.arguments["method"] for it in cond]
    assert "get_ontology_term" in cond_methods
    assert "search_ontology_terms" in cond_methods
    assert cond_methods.count("get_vocabulary_term") == 2
    assert "get_data_provider" in cond_methods

    # Bulk coalescing combines genes, alleles, and all ontology CURIEs across ontology + condition requests.
    coalesced = planner.coalesce(g_sym1 + g_sym2 + a_sym1 + a_sym2 + o_curie + o_multi + cond)
    bulk_methods = {c.arguments["method"]: c for c in coalesced if c.is_bulk}
    assert bulk_methods["search_genes_bulk"].arguments["gene_symbols"] == ["Shh", "Ptch1"]
    assert bulk_methods["search_alleles_bulk"].arguments["allele_symbols"] == ["w[1118]", "y[1]"]
    assert bulk_methods["get_ontology_terms"].arguments["terms"] == [
        "DOID:162",
        "GO:0003674",
        "GO:0005515",
        "ZECO:0000104",
    ]

    gene_bulk_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments=bulk_methods["search_genes_bulk"].arguments,
        payload={"data": []},
        duration_ms=10.0,
        is_bulk=True,
    )
    ont_bulk_rec = PrefetchRecord(
        tool_id="agr_curation_query",
        arguments=bulk_methods["get_ontology_terms"].arguments,
        payload={"data": []},
        duration_ms=10.0,
        is_bulk=True,
    )
    assert planner.matches_bulk_record(g_sym1[0], gene_bulk_rec) is True
    assert planner.matches_bulk_record(o_curie[0], ont_bulk_rec) is True
    assert planner.matches_bulk_record(cond[0], ont_bulk_rec) is True


def test_coordinator_materializes_staged_gene_candidates_coalesces_bulk_and_cancels_discarded():
    registry = load_curation_adapter_registry()
    calls: list[dict[str, Any]] = []
    runner = _fake_runner_factory(
        {
            "search_genes_bulk": {
                "status": "ok",
                "data": [
                    {"curie": "MGI:98297", "symbol": "Shh"},
                    {"curie": "MGI:95727", "symbol": "Gli1"},
                ],
            },
            "get_data_provider": {"status": "ok", "data": [{"abbreviation": "MGI"}]},
        },
        calls,
    )

    ws = ExtractionBuilderWorkspace(run_id="coord-gene-run", document_id="doc-1")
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
        coalesce_ms=80,
        max_concurrency=2,
    )
    ws.set_mutation_observer(coord)

    def _gene_stage(pending_ref: str, mention: str) -> dict[str, Any]:
        return {
            "domain_pack_id": "gene",
            "object_type": "GeneMentionEvidence",
            "pending_ref_id": pending_ref,
            "mention": mention,
            "confidence": "high",
            "identity_resolution_notes": ["Mouse symbol stated in Results."],
            "rationale": f"{mention} is explicitly studied in the paper.",
            "species": "Mus musculus",
            "taxon_hint": "NCBITaxon:10090",
            "data_provider_hint": "MGI",
        }

    try:
        ws.stage_candidate(
            id_prefix="gene",
            pending_ref_id="g-shh",
            staged_fields=_gene_stage("g-shh", "Shh"),
            evidence_record_ids=["ev-1"],
        )
        ws.stage_candidate(
            id_prefix="gene",
            pending_ref_id="g-gli1",
            staged_fields=_gene_stage("g-gli1", "Gli1"),
            evidence_record_ids=["ev-1"],
        )
        c_drop = ws.stage_candidate(
            id_prefix="gene",
            pending_ref_id="g-drop",
            staged_fields=_gene_stage("g-drop", "DroppedGene"),
            evidence_record_ids=["ev-1"],
        )
        # Discard before the 80ms debounce window fires so DroppedGene is never queried.
        ws.discard_candidate(c_drop.candidate_id, reason="false positive")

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
        assert "DroppedGene" not in bulk_calls[0]["kwargs"]["gene_symbols"]

        # Verify dispatch-time seeding matches the prefetched bulk record.
        req_shh = _req("req-shh", "gene_validation", selected_inputs={"mention": "Shh", "data_provider_hint": "MGI"})
        req_gli1 = _req("req-gli1", "gene_validation", selected_inputs={"mention": "Gli1", "data_provider_hint": "MGI"})

        def _gene_adapter(contract, name, arguments, payload):
            wanted = contract.request.selected_inputs["mention"]
            return CapturedValidatorLookup(
                attempt=ValidatorLookupAttempt(
                    provider=name,
                    method=arguments["method"],
                    query=arguments,
                    result_count=len(payload["data"]),
                    outcome="success",
                ),
                records=[
                    CanonicalValidatorRecord(
                        candidate=ValidatorCandidate(value=row["curie"], label=row["symbol"]),
                        values={"identifier": row["curie"]},
                    )
                    for row in payload["data"]
                    if row["symbol"] == wanted
                ],
            )

        compact_runtime = CompactValidatorRuntime(
            [DecisionContract(req_shh, profile_mapped=True), DecisionContract(req_gli1, profile_mapped=True)],
            _gene_adapter,
        )
        provider_payload: dict[str, Any] = {"instructions": "Base instructions."}
        with active_prefetch_store(store):
            seeded_count = attach_prefetched_lookups(
                compact_runtime,
                provider_payload,
                [req_shh, req_gli1],
                registry=registry,
            )
        assert seeded_count == 1
        assert len(provider_payload["prefetched_lookups"]) == 1
        assert PREFETCH_DEVELOPER_GROUNDING_INSTRUCTION in provider_payload["instructions"]
        assert store.snapshot_stats()["seeded_requests"] == 2
    finally:
        coord.close()
