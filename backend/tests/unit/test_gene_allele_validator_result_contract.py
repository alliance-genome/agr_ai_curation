"""Gene and allele validator contract coverage for shared result outputs."""

from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from src.lib.config import schema_discovery
from src.schemas.domain_validator import DomainValidatorResultBase


REPO_ROOT = Path(__file__).resolve().parents[3]
ALLIANCE_AGENTS_PATH = REPO_ROOT / "packages" / "alliance" / "agents"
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
CHAT_ERA_FIELDS = {
    "findings",
    "gene_curies",
    "allele_curies",
    "results",
    "query_summary",
    "not_found",
}


@pytest.fixture(autouse=True)
def _reset_schema_cache():
    schema_discovery.reset_cache()
    yield
    schema_discovery.reset_cache()


def _schemas() -> dict[str, type]:
    return schema_discovery.discover_agent_schemas(
        ALLIANCE_AGENTS_PATH, force_reload=True
    )


def _base_payload(status: str = "resolved") -> dict[str, object]:
    return {
        "status": status,
        "request_id": "validator-request:gene-1",
        "validator_binding_id": "gene.primary_id.lookup",
        "validator_agent": {
            "package_id": "agr.alliance",
            "agent_id": "gene_validation",
        },
        "target": {
            "domain_pack_id": "agr.alliance.gene",
            "object_type": "gene_mention_evidence",
            "object_id": "gene-mention-1",
            "field_path": "primary_external_id",
            "expected_fields": ["primary_external_id", "symbol"],
            "input_values": {"symbol": "daf-16", "species": "Caenorhabditis elegans"},
        },
        "resolved_values": {
            "primary_external_id": "WB:WBGene00000912",
            "symbol": "daf-16",
        },
        "resolved_objects": [],
        "missing_expected_fields": [],
        "candidates": [],
        "lookup_attempts": [],
        "curator_message": "Gene daf-16 resolved to WB:WBGene00000912.",
        "explanation": "The lookup returned one exact WB match for daf-16.",
    }


def test_gene_and_allele_validator_schemas_expose_shared_root_fields():
    schemas = _schemas()

    expected = {
        "GeneResultEnvelope": "gene_candidates",
        "AlleleResultEnvelope": "allele_candidates",
    }
    for schema_name, domain_candidate_field in expected.items():
        schema = schemas[schema_name]
        field_names = set(schema.model_fields)

        # Identity-robust subclass check: schema_discovery loads package schemas via
        # spec_from_file_location, binding them to whatever src.schemas.domain_validator
        # is current at load time. When an earlier test re-imported src.* (a test
        # isolation artifact), that differs from this module's import identity, so a
        # plain issubclass() spuriously fails. Match the base by qualified name.
        assert any(
            base.__qualname__ == DomainValidatorResultBase.__qualname__
            for base in type.mro(schema)
        ), f"{schema_name} must inherit DomainValidatorResultBase"
        assert REQUIRED_SHARED_FIELDS.issubset(field_names)
        assert domain_candidate_field in field_names
        assert CHAT_ERA_FIELDS.isdisjoint(field_names)


def test_gene_validator_accepts_resolved_shared_contract_payload():
    schema = _schemas()["GeneResultEnvelope"]
    payload = _base_payload("resolved")
    payload["resolved_objects"] = [
        {
            "gene_id": "WB:WBGene00000912",
            "symbol": "daf-16",
            "species": "Caenorhabditis elegans",
            "data_provider": "WB",
        }
    ]
    payload["candidates"] = [
        {
            "value": "WB:WBGene00000912",
            "label": "daf-16",
            "object_type": "gene",
            "score": 1.0,
            "matched_fields": {"symbol": "daf-16"},
            "details": {"data_provider": "WB"},
        }
    ]
    payload["lookup_attempts"] = [
        {
            "provider": "agr_curation_query",
            "method": "search_genes",
            "query": {"gene_symbol": "daf-16", "data_provider": "WB"},
            "result_count": 1,
            "outcome": "success",
            "message": "Exact symbol match.",
        }
    ]
    payload["gene_candidates"] = [
        {
            "gene_id": "WB:WBGene00000912",
            "symbol": "daf-16",
            "species": "Caenorhabditis elegans",
            "data_provider": "WB",
            "name": "abnormal dauer formation-16",
            "gene_type": "protein_coding",
            "cross_references": [{"prefix": "WB", "id": "WBGene00000912"}],
            "synonyms": ["daf16"],
            "match_type": "exact",
        }
    ]

    result = schema.model_validate(payload)

    assert result.status == "resolved"
    assert result.lookup_attempts[0].outcome == "success"
    assert result.candidates[0].value == "WB:WBGene00000912"
    assert result.missing_expected_fields == []
    assert result.curator_message == "Gene daf-16 resolved to WB:WBGene00000912."
    assert result.gene_candidates[0].symbol == "daf-16"


def test_allele_validator_accepts_unresolved_payload_with_missing_fields_and_candidates():
    schema = _schemas()["AlleleResultEnvelope"]
    payload = _base_payload("unresolved")
    payload.update(
        {
            "request_id": "validator-request:allele-1",
            "validator_binding_id": "allele.primary_id.lookup",
            "validator_agent": {
                "package_id": "agr.alliance",
                "agent_id": "allele_validation",
            },
            "target": {
                "domain_pack_id": "agr.alliance.allele",
                "object_type": "allele_mention_evidence",
                "field_path": "allele_identifier",
                "expected_fields": ["allele_identifier", "symbol"],
                "input_values": {"symbol": "Ulk1<tm1Thsn>", "species": "Mus musculus"},
            },
            "resolved_values": {},
            "resolved_objects": [],
            "missing_expected_fields": ["allele_identifier", "symbol"],
            "curator_message": (
                "Allele lookup returned multiple Ulk1 candidates; "
                "no exact identity was selected."
            ),
            "explanation": "The validator preserved database candidates instead of guessing.",
        }
    )
    payload["lookup_attempts"] = [
        {
            "provider": "agr_curation_query",
            "method": "search_alleles",
            "query": {"allele_symbol": "Ulk1", "data_provider": "MGI"},
            "result_count": 2,
            "outcome": "ambiguous",
            "message": "Multiple Ulk1 alleles matched.",
        }
    ]
    payload["candidates"] = [
        {
            "value": "MGI:5579670",
            "label": "Ulk1<sup>tm1Thsn</sup>",
            "object_type": "allele",
            "matched_fields": {"associated_gene": "Ulk1"},
            "details": {"data_provider": "MGI"},
        }
    ]
    payload["allele_candidates"] = [
        {
            "allele_id": "MGI:5579670",
            "symbol": "Ulk1<sup>tm1Thsn</sup>",
            "species": "Mus musculus",
            "data_provider": "MGI",
            "associated_gene": "Ulk1",
            "is_obsolete": False,
            "is_extinct": False,
            "fullname_attribution": {
                "value": "Test Lab",
                "confidence": "probable",
                "source": "fullname_suffix",
            },
            "match_type": "contains",
        }
    ]

    result = schema.model_validate(payload)

    assert result.status == "unresolved"
    assert result.missing_expected_fields == ["allele_identifier", "symbol"]
    assert result.lookup_attempts[0].result_count == 2
    assert result.candidates[0].object_type == "allele"
    assert result.curator_message.startswith("Allele lookup returned multiple")
    assert result.allele_candidates[0].associated_gene == "Ulk1"


def test_gene_and_allele_schemas_reject_chat_era_summary_fields():
    for schema_name, old_field in [
        ("GeneResultEnvelope", "results"),
        ("AlleleResultEnvelope", "not_found"),
    ]:
        schema = _schemas()[schema_name]
        payload = _base_payload("resolved")
        payload[old_field] = []

        with pytest.raises(ValidationError):
            schema.model_validate(payload)


def test_gene_and_allele_prompts_describe_shared_validator_policy():
    prompt_paths = [
        ALLIANCE_AGENTS_PATH / "gene" / "prompt.yaml",
        ALLIANCE_AGENTS_PATH / "allele" / "prompt.yaml",
    ]

    for prompt_path in prompt_paths:
        prompt = yaml.safe_load(prompt_path.read_text(encoding="utf-8"))["content"]

        assert '`status: "resolved"`' in prompt
        assert '`status: "unresolved"`' in prompt
        assert "`agr_curation_query`" in prompt
        for field_name in REQUIRED_SHARED_FIELDS - {"status"}:
            assert f"`{field_name}`" in prompt, f"{prompt_path} missing {field_name}"
        forbidden_fragments = [
            "under_development",
            "mark_under_development",
            "repair_action",
            "extractor_patch",
        ]
        for forbidden in forbidden_fragments:
            assert forbidden not in prompt


def test_gene_prompt_requires_shared_bulk_lookup_for_batch_requests():
    prompt = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "gene" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]

    required_fragments = [
        'mode: "domain_validator_batch"',
        "group compatible requests",
        'method: "search_genes_bulk"',
        "gene_symbols: [...]",
        "Do not call",
        "separately for each request",
        "Map each returned bulk item back to the matching request",
    ]
    for fragment in required_fragments:
        assert fragment in prompt


def test_gene_prompt_preserves_judgment_and_truthful_lookup_outcomes():
    prompt = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "gene" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]
    assert "Resolved-result lookup invariant" not in prompt
    assert 'Do not return `status: "resolved"` when every lookup attempt' not in prompt
    assert "Keep the actual search outcome unchanged" in prompt
    assert "Submit only the decision fields declared by the active runtime" in prompt
    assert "Do not invent a successful lookup or change a scientific judgment" in prompt


def test_gene_prompt_uses_extractor_handoff_context_for_disambiguation():
    prompt = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "gene" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]

    required_fragments = [
        "`identity_resolution_notes`",
        "you do not",
        "request-level `evidence` records",
        "more specific paper-supported search phrase",
        "paper context for focused follow-up lookups",
    ]
    for fragment in required_fragments:
        assert fragment in prompt

    for paper_specific_fragment in ("Actin 5C", "Opsin-1", "Crumbs (Crb)"):
        assert paper_specific_fragment not in prompt


def test_allele_prompt_selects_literal_entity_span_without_biological_renaming():
    prompt = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "allele" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]

    required_fragments = [
        "form the first query from the literal name of the entity being named",
        "Selecting an exact entity-name span from a larger phrase is not biological renaming",
        "Do not replace that span with a different biological name, symbol, or identifier from memory",
        "never use a whole sentence or surrounding prose as the search string",
        "Evidence text is context for judging candidates",
        "Keep supporting evidence quotes out of the `allele_symbol` argument",
        "Do not invent biological synonyms",
        # Species discipline: when the paper's species is known, the matching
        # data_provider is mandatory on the lookup -- only omit it when the
        # species is genuinely unknown. This keeps the search inside the correct
        # organism and prevents cross-species fuzzy hits.
        "When species is known, pass the matching `data_provider` on every lookup",
        "Only omit `data_provider` when the species is genuinely unknown",
        "across taxa",
        "For `LAMP-2A flox/flox`, search `LAMP-2A`",
        "For `BMAL1 cardiac-specific knockout mice`, search `BMAL1`",
        "do not substitute `Arntl`",
        "For `N fa-g`, search the complete `N fa-g` phrase",
    ]
    for fragment in required_fragments:
        assert fragment in prompt

    forbidden_fragments = [
        "Use `selected_inputs.mention` as the primary query.",
        "do not rewrite or normalize it before the first lookup",
        "`N fa-g` -> search `N[fa-g]`",
        "after stripping genotype notation",
        "Automatically tries original",
    ]
    for fragment in forbidden_fragments:
        assert fragment not in prompt


def test_allele_prompt_allows_abstention_and_requires_source_identity_support():
    prompt = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "allele" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]
    for guidance in (
        "A clear unresolved result is a successful validation outcome",
        "A single fuzzy result is not sufficient evidence of identity",
        "does not independently connect the record to the paper mention",
        "return unresolved and retain the candidates",
        "Do not reject every fuzzy match",
        "delta glyph variation or explicit superscript markup",
    ):
        assert guidance in prompt
    assert "final say on allele identity" not in prompt
    assert "rather than as something to hand back" not in prompt
    assert "NFAT-GFP" not in prompt  # The policy must not hardcode this paper's trap.


def test_allele_prompt_requires_source_clue_accounting_and_attribution_refinement():
    # Inspect the actual no-DB assembled prompt, including locked runtime text.
    from tests.unit.lib.prompts.phase_c_harness import assembled_prompt_text

    prompt = assembled_prompt_text("allele")
    for requirement in (
        "compare the candidate against all supplied distinguishing clues",
        "gene, species, allele design",
        "supplier or originating laboratory",
        "Explain any material discrepancy",
        "A matching synonym and successful ID lookup do not establish paper identity",
        "use it as a separate `allele_attribution` clue",
        "do not append supplier text",
        "retain plausible candidates and return unresolved",
        "stating what supplier/catalog or source evidence is missing",
        "A supplier may distribute an allele created by another laboratory",
        "Missing attribution is unknown, not a conflict",
        "Resolve a direct identifier through a unique database record without requiring a paper quote",
        "Complete the finalization tool required by the active runtime contract",
    ):
        assert requirement in prompt
    # Runtime selects the finalizer; base instructions must not demand a
    # different named tool from the active validator/batch runtime.
    base = yaml.safe_load(
        (ALLIANCE_AGENTS_PATH / "allele" / "prompt.yaml").read_text(encoding="utf-8")
    )["content"]
    assert "finalize_allele_lookup" not in base
    assert "finalize_validator_result" not in base


def test_mgi_allele_prompt_requires_independent_support_without_disabling_discovery():
    from tests.unit.lib.prompts.phase_c_harness import assembled_prompt_text

    prompt = assembled_prompt_text("allele", group_id="MGI")
    for requirement in (
        "Keep literal-name and database-synonym searches",
        "an exact synonym match—even a unique result—is insufficient",
        "This applies even when no conflicting clue is apparent",
        "it is not independent evidence connecting",
        "even if only one candidate remains",
        "A source-supplied explicit allele ID or full official designation",
        "BMAL1 fl/fl cardiac-specific mice",
        "p53 -/- knockout mice",
        "Do not select `Arntl<sup>tm1Bra</sup>` merely because",
        "An attribution match alone is a clue, not confirmation",
        "supplier and\ncreator are distinct roles",
    ):
        assert requirement in prompt
    for obsolete in ("Trust it.", "✓ (matches", "Selected Arntl", "select floxed allele"):
        assert obsolete not in prompt
    assert "Synonym matches identify candidates, not confirmed alleles" not in assembled_prompt_text("allele")


def test_allele_prompt_and_contract_resolve_explicit_official_symbols_with_distributor_or_suffix(monkeypatch):
    """KANBAN-2380 / ALL-2034: explicit official symbols resolve despite /J suffix or JAX distributor."""
    from agr_ai_curation_alliance import compact_contracts as cc
    from src.lib.domain_packs.compact_runtime import compact_finalization_instruction, runtime_for_schema
    from src.schemas.domain_validator import DomainValidationRequest
    from tests.unit.lib.prompts.phase_c_harness import assembled_prompt_text

    base_prompt = assembled_prompt_text("allele")
    mgi_prompt = assembled_prompt_text("allele", group_id="MGI")

    # Base prompt covers official-symbol resolution cleanly (v0.15.6 runs without active_groups)
    # while keeping gray-zone synonym/shorthand strictness and contradiction abstention pinned.
    assert "explicit official allele symbol" in base_prompt
    assert "matching the database record's official symbol rather than a synonym" in base_prompt
    assert "repository/substrain suffix (such as `/J`)" in base_prompt
    assert "uncorroborated difference between that distributor and the database creator" in base_prompt
    assert "does not block direct resolution of an explicit official allele symbol" in base_prompt
    assert "Keep requiring independent corroboration for informal synonyms, shorthand, or generic knockout/floxed mentions" in base_prompt
    assert "still return unresolved if a supplied stock/catalog number, molecular design, or source detail contradicts the candidate" in base_prompt
    # Keep MGI-specific examples in MGI group rules, not the base prompt.
    assert "Il22<tm1.1(icre)Stck>/J" not in base_prompt
    assert "Esr1<tm1Ksk>" not in base_prompt
    assert "Ptprc<a>" not in base_prompt

    # MGI group rules carry concrete examples, direct-resolution policy, contradiction abstention,
    # fast-path escalation scoping, and preserved gray-zone strictness.
    mgi_normalized = " ".join(mgi_prompt.split())
    assert "Il22<tm1.1(icre)Stck>/J" in mgi_prompt
    assert "Esr1<tm1Ksk>" in mgi_prompt
    assert "Ptprc<a>" in mgi_prompt
    assert "The Jackson" in mgi_prompt
    assert "resolve directly in full validation" in mgi_normalized
    assert "do not require database confirmation of JAX distribution" in mgi_normalized
    assert (
        "Always return unresolved if a supplied stock/catalog number, molecular design, "
        "or source detail contradicts the record." in mgi_normalized
    )
    assert (
        "During fast-path screening, still escalate an unconfirmed distributor/supplier "
        "relationship to full validation" in mgi_normalized
    )
    assert "an exact synonym match—even a unique result—is insufficient" in mgi_prompt
    assert "or author list alone" in mgi_prompt

    # Compact domain contract agrees with both base and MGI prompts, and MGI fast-path
    # rubric context explicitly keeps distributor escalation intact.
    request = DomainValidationRequest(
        request_id="official-symbol",
        validator_binding_id="identity",
        validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
        target={"domain_pack_id": "test"},
        selected_inputs={"mention": "Il22tm1.1(icre)Stck/J"},
        expected_result_fields={"curie": "allele_id"},
    )
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(REPO_ROOT / "packages"))
    runtime = runtime_for_schema([request], result_schema=_schemas()["AlleleResultEnvelope"])
    assert runtime is not None
    instruction = compact_finalization_instruction(runtime, tool_name="finalize_validator_result")
    assert "full official allele symbol" in instruction
    assert "like /J" in instruction
    assert "an uncorroborated distributor differing from the creator does not block an explicit official symbol" in instruction
    assert "creator attribution alone does not establish supplier distribution" in instruction

    cc._load_allele_group_rule_content.cache_clear()
    try:
        mgi_rubric = cc._build_fast_path_rubric(
            "AlleleResultEnvelope", request, authenticated_groups=("MGI",)
        )
    finally:
        cc._load_allele_group_rule_content.cache_clear()
    assert mgi_rubric is not None
    assert mgi_rubric.group_rules_context is not None
    assert "During fast-path screening," in mgi_rubric.group_rules_context
    assert "still escalate an unconfirmed distributor/supplier relationship to full validation" in mgi_rubric.group_rules_context


@pytest.mark.parametrize("agent_name", [
    "agm", "allele", "chemical", "controlled_vocabulary", "data_provider",
    "experimental_condition", "gene", "gene_ontology", "go_annotations",
    "ontology_term", "orthologs", "reference", "rgd_go_evidence_policy",
])
def test_validator_prompt_finalization_uses_active_submission_contract(agent_name):
    import re

    prompt = yaml.safe_load((ALLIANCE_AGENTS_PATH / agent_name / "prompt.yaml").read_text())["content"]
    assert "Submit only the decision fields declared by the active runtime finalization tool" in prompt
    assert not re.search(r"call `finalize_[^`]+` with the complete", prompt)
    if agent_name == "rgd_go_evidence_policy":
        assert "`decision:" not in prompt
    assert "do not reconstruct the full result or author lookup_attempts" in prompt


@pytest.mark.parametrize("mention,profile,discovery_capped", [("H2-Ab1 f/f", False, True), ("2D2", True, False)])
def test_allele_contract_preserves_supported_resolution_and_partial_assessment(monkeypatch, mention, profile, discovery_capped):
    from src.lib.domain_packs.compact_runtime import compact_finalization_instruction, runtime_for_schema
    from src.schemas.domain_validator import DomainValidationRequest

    request = DomainValidationRequest(
        request_id="test", validator_binding_id="identity",
        validator_agent={"package_id": "agr.alliance", "agent_id": "allele_validation"},
        target={"domain_pack_id": "test"}, selected_inputs={"mention": mention},
        evidence=[{"evidence_record_id": "control-source", "quote": f"Our {mention} line carries allele MGI:fixture1."}],
        expected_result_fields={"curie": "allele_id"},
    )
    monkeypatch.setenv("AGR_RUNTIME_PACKAGES_DIR", str(REPO_ROOT / "packages"))
    runtime = runtime_for_schema(
        [request], result_schema=_schemas()["AlleleResultEnvelope"], profile_request_ids=["test"] if profile else [],
    )
    assert runtime is not None
    instruction = compact_finalization_instruction(runtime, tool_name="finalize_validator_result")
    assert "exact synonym, a direct ID lookup, or a capped search" in instruction
    assert "independent discriminating source evidence" in instruction

    # The sibling input has a failed search. Only the two records for this mention
    # belong in the request-level coverage, and only one received an assessment.
    rows = [{"curie": "MGI:fixture1", "symbol": mention}, {"curie": "MGI:fixture2", "symbol": "other"}]
    payload = {"lookup_status": "transient", "data": {"items": [
        {"input": "unrelated", "lookup_status": "transient", "results": []},
        {"input": mention, "lookup_status": "ambiguous", "results": rows,
         "coverage": {"discovered_count": 2, "display_capped": False, "discovery_capped": discovery_capped}},
    ]}}
    lookup = runtime.adapter(runtime.contracts["test"], "agr_curation_query", {"method": "search_alleles_bulk"}, payload)
    refs = runtime.workspace.record_lookup("test", call_id="bulk", attempt=lookup.attempt, records=lookup.records)
    decision = {
        "request_id": "test", "status": "resolved", "explanation": "Independent source evidence identifies this line.",
        "candidates": [{"record_ref": refs[0], "disposition": "selected", "explanation": "The source gives its official ID.",
                        "evidence_record_ids": ["control-source"]}],
        "slots": {"curie": {"kind": "record", "record_ref": refs[0], "field": "curie"}},
    }
    result = runtime.assemble(decision)
    assert result.status == "resolved" and result.resolved_values["curie"] == "MGI:fixture1"
    assert result.search_summary.model_dump() == {
        "discovered_count": 2, "displayed_count": 2, "assessed_count": 1,
        "retained_count": 1, "resolved_count": 1, "search_incomplete": True,
    }
    decision["candidates"].append({"record_ref": refs[1], "disposition": "excluded", "explanation": "Different line."})
    fully_assessed = runtime.assemble(decision)
    assert fully_assessed.search_summary.search_incomplete is discovery_capped
    assert fully_assessed.search_summary.assessed_count == 2
    assert fully_assessed.search_summary.resolved_count == 1
