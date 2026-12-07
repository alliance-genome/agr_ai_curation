"""Packet views show what the reviewer judges, each quote once, without borrowing fields."""
from copy import deepcopy
from typing import Any, ClassVar

import pytest
from pydantic import Field

from src.lib.config.schema_discovery import resolve_output_schema
from src.lib.validation_history import store
from src.lib.validation_review.reads import (
    _PacketEvidence,
    _packet_answer,
    _verified_schema_from_descriptor,
)
from src.schemas.domain_validator import (
    DomainValidatorBaseModel,
    DomainValidatorResultBase,
    ValidatorCandidate,
    ValidatorPacketCandidateList,
    ValidatorPacketComponentList,
    ValidatorPacketContract,
)


QUOTE = "Mutant rats showed reduced kidney mass (Fig. 2)."


def _attempt(evidence, *, binding_id="rgd_go_evidence_policy", validator_agent=None):
    request = {
        "target": {"field_path": "go_annotations[0]"},
        "selected_inputs": {"evidence_quotes": evidence, "go_term": "GO:0001822"},
        "evidence": evidence,
    }
    if validator_agent is not None:
        request["validator_agent"] = validator_agent
    return {"input": {"binding_id": binding_id, "request": request}}


def _evidence(**extra):
    return {"evidence_record_id": "evidence-1", "verified_quote": QUOTE, "section": "Results", "page": 3,
            "chunk_id": "chunk-1", **extra}


def test_rgd_shaped_policy_verdict_is_inline_in_the_answer():
    evidence = _PacketEvidence()
    record = _evidence()
    result = {
        "status": "unresolved", "explanation": "Evidence is from a cited earlier paper.",
        "resolved_values": {}, "resolved_objects": [], "candidates": [], "missing_expected_fields": [],
        "lookup_attempts": [{"provider": "db", "method": "lookup", "query": {}, "result_count": 0,
                             "outcome": "not_found"}],
        "decision": "curator_review_required",
        "policy_violations": ["Evidence comes from a cited paper, not this study."],
        "negation_supported": False, "qualifiers_supported": True,
        "ambiguity": "The figure may show a different strain.",
        "primary_evidence_record_ids": ["evidence-1"],
        "component_checks": [{"name": "aspect", "lookup_attempts": [{"query": {"x": 1}}], "status": "resolved"}],
        "proposed_qualifiers": [],
    }
    answer = _packet_answer(
        _attempt([record]),
        {"state": "completed", "result": result},
        evidence,
        result_schema=DomainValidatorResultBase,
    )
    assert answer["additional_fields"] == {
        "decision": "curator_review_required",
        "policy_violations": ["Evidence comes from a cited paper, not this study."],
        "negation_supported": False, "qualifiers_supported": True,
        "ambiguity": "The figure may show a different strain.",
        "primary_evidence_record_ids": ["E1"],
        "component_checks": [{"name": "aspect", "status": "resolved"}],
    }
    assert "more_in_history" not in answer and "lookup_attempts" not in str(answer)
    assert answer["sent"] == {"evidence_quotes": ["E1"], "go_term": "GO:0001822"}


def test_same_quote_with_different_note_or_field_keeps_its_own_fields_but_not_the_quote_twice():
    evidence = _PacketEvidence()
    first = evidence.handle(_evidence(field_paths=["phenotype_terms"]))
    noted = evidence.handle(_evidence(evidence_record_id="evidence-2", agent_note="Only panel b.",
                                      field_paths=["phenotype_terms"]))
    other_field = evidence.handle(_evidence(field_paths=["condition_relations"]))
    same = evidence.handle(_evidence(evidence_record_id="evidence-3", field_paths=["phenotype_terms"],
                                     figure_reference="Fig. 2"))
    assert first == same and len({first, noted, other_field}) == 3
    assert evidence.entries[first] == {"verified_quote": QUOTE, "section": "Results", "page": 3,
                                       "figure_reference": "Fig. 2", "field_paths": ["phenotype_terms"]}
    assert evidence.entries[noted] == {"same_quote_as": first, "section": "Results", "page": 3,
                                       "agent_note": "Only panel b.", "field_paths": ["phenotype_terms"]}
    assert evidence.entries[other_field] == {"same_quote_as": first, "section": "Results", "page": 3,
                                             "field_paths": ["condition_relations"]}
    assert "agent_note" not in evidence.entries[first], "a note is never borrowed from another record"
    assert str(evidence.entries).count(QUOTE) == 1


def test_conflicting_locations_for_one_quote_stay_separate():
    evidence = _PacketEvidence()
    first = evidence.handle(_evidence())
    second = evidence.handle(_evidence(page=4))
    assert first != second
    assert evidence.entries[second] == {"same_quote_as": first, "section": "Results", "page": 4}


def _candidate(
    value,
    *,
    label=None,
    object_type="Entity",
    score=None,
    matched_fields=None,
    disposition="plausible",
    explanation="Candidate assessment.",
    evidence_ids=(),
    source_record=None,
    extra_details=None,
):
    details = {}
    if source_record is not None:
        details["source_record"] = source_record
    if extra_details:
        details.update(extra_details)
    if disposition is not None:
        details["scientific_assessment"] = {
            "disposition": disposition,
            "explanation": explanation,
            "evidence_record_ids": list(evidence_ids),
        }
        details["source_record_ref"] = f"vr:scope:{value}"
        details["source_call_id"] = "call-1"
    return {
        "value": str(value),
        "label": label,
        "object_type": object_type,
        "score": score,
        "matched_fields": matched_fields or {},
        "details": details,
    }


def test_custom_project_agnostic_packet_contract_trims_without_domain_hardcoding():
    class CustomCandidateRow(DomainValidatorBaseModel):
        item_key: str
        summary: str

    class CustomPart(DomainValidatorBaseModel):
        status: str
        candidates: list[ValidatorCandidate] = Field(default_factory=list)
        resolved_values: dict[str, Any] = Field(default_factory=dict)

    class CustomValidatorResult(DomainValidatorResultBase):
        __packet_contract__: ClassVar[ValidatorPacketContract] = ValidatorPacketContract(
            candidate_lists=(
                ValidatorPacketCandidateList(
                    field_name="custom_matches",
                    identity_fields=("item_key",),
                ),
            ),
            component_lists=(ValidatorPacketComponentList(field_name="parts"),),
            candidate_label_fields=("display_title",),
            candidate_detail_fields=("compact_cue",),
        )

        custom_matches: list[CustomCandidateRow] = Field(default_factory=list)
        parts: list[CustomPart] = Field(default_factory=list)
        verdict_note: str | None = None

    evidence = _PacketEvidence()
    record = _evidence()
    resolved_result = {
        "status": "resolved",
        "resolved_values": {"item_key": "ITEM:1"},
        "resolved_objects": [{"item_key": "ITEM:1", "summary": "Chosen item"}],
        "candidates": [
            _candidate("ITEM:1", label="Item 1", disposition="selected", evidence_ids=["evidence-1"]),
            _candidate("ITEM:2", label="Item 2", disposition="excluded"),
            _candidate("ITEM:3", label="Item 3", disposition="excluded"),
        ],
        "custom_matches": [
            {"item_key": "ITEM:1", "summary": "Chosen item"},
            {"item_key": "ITEM:2", "summary": "Other item 2"},
            {"item_key": "ITEM:3", "summary": "Other item 3"},
        ],
        "parts": [
            {
                "status": "resolved",
                "resolved_values": {"code": "PART:A"},
                "candidates": [
                    _candidate("PART:A", label="Part A", disposition="selected", source_record={"raw": "R" * 300}),
                    _candidate("PART:B", label="Part B", disposition="excluded", source_record={"raw": "S" * 300}),
                ],
            }
        ],
        "verdict_note": "Keep this verdict note.",
    }
    original_snapshot = deepcopy(resolved_result)
    answer = _packet_answer(
        _attempt([record], binding_id="custom.lookup"),
        {"state": "completed", "result": resolved_result},
        evidence,
        result_schema=CustomValidatorResult,
    )
    assert resolved_result == original_snapshot, "input completion payload must never be mutated"
    assert answer["additional_fields"]["custom_matches"] == [{"item_key": "ITEM:1", "summary": "Chosen item"}]
    assert answer["additional_fields"]["custom_matches_other_count"] == 2
    assert answer["additional_fields"]["verdict_note"] == "Keep this verdict note."
    assert answer["additional_fields"]["parts"] == [
        {
            "status": "resolved",
            "resolved_values": {"code": "PART:A"},
            "candidates": [
                {
                    "value": "PART:A",
                    "label": "Part A",
                    "object_type": "Entity",
                    "assessment": {"disposition": "selected", "explanation": "Candidate assessment."},
                    "details": {"source_record_ref": "vr:scope:PART:A", "source_call_id": "call-1"},
                }
            ],
            "candidates_other_count": 1,
        }
    ]
    assert "R" * 100 not in str(answer) and "S" * 100 not in str(answer)

    unresolved_result = {
        "status": "unresolved",
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            _candidate(
                "ITEM:1",
                label=None,
                score=0.82,
                disposition="plausible",
                source_record={"display_title": "Custom Title 1", "compact_cue": "Cue 1", "raw_blob": "B" * 300},
            ),
            _candidate(
                "ITEM:2",
                label="Already Labeled 2",
                score=0.71,
                disposition="plausible",
                source_record={"display_title": "Ignored Fallback", "compact_cue": "Cue 2", "raw_blob": "C" * 300},
            ),
        ],
        "custom_matches": [
            {"item_key": "ITEM:1", "summary": "Item 1"},
            {"item_key": "ITEM:2", "summary": "Item 2"},
        ],
        "verdict_note": "Ambiguous custom result.",
    }
    unresolved_answer = _packet_answer(
        _attempt([record], binding_id="custom.lookup"),
        {"state": "completed", "result": unresolved_result},
        _PacketEvidence(),
        result_schema=CustomValidatorResult,
    )
    assert [c["label"] for c in unresolved_answer["candidates"]] == ["Custom Title 1", "Already Labeled 2"]
    assert [c["compact_cue"] for c in unresolved_answer["candidates"]] == ["Cue 1", "Cue 2"]
    assert unresolved_answer["additional_fields"] == {"verdict_note": "Ambiguous custom result."}
    assert "B" * 100 not in str(unresolved_answer)


def _verified_schema(name: str):
    schema = resolve_output_schema(name)
    assert schema is not None
    descriptor = {"key": name, "sha256": store.canonical(schema.model_json_schema())[0]}
    verified = _verified_schema_from_descriptor(descriptor)
    assert verified is schema
    return verified


@pytest.mark.parametrize(
    ("schema_name", "list_field", "id_field", "chosen_id", "other_id", "extra_verdict"),
    [
        ("GeneResultEnvelope", "gene_candidates", "gene_id", "GENE:00001234", "GENE:00009999", {}),
        (
            "AlleleResultEnvelope",
            "allele_candidates",
            "allele_id",
            "ALLELE:3689906",
            "ALLELE:9999999",
            {
                "search_summary": {
                    "discovered_count": 3,
                    "displayed_count": 3,
                    "assessed_count": 3,
                    "retained_count": 2,
                    "resolved_count": 1,
                    "search_incomplete": False,
                }
            },
        ),
        (
            "AgmValidationResult",
            "agm_candidates",
            "agm_id",
            "AGM:1",
            "AGM:2",
            {"unresolved_explanations": ["Secondary note."]},
        ),
        ("OntologyTermValidationResult", "ontology_term_candidates", "curie", "ZP:0000123", "ZP:0000999", {}),
        (
            "ControlledVocabularyValidationResult",
            "controlled_vocabulary_candidates",
            "internal_id",
            101,
            202,
            {},
        ),
        (
            "DataProviderValidationResult",
            "data_provider_candidates",
            "abbreviation",
            "PROV_A",
            "PROV_B",
            {"mismatch_explanations": ["Taxon checked."]},
        ),
        (
            "ReferenceValidationResult",
            "candidate_references",
            "curie",
            "REFKB:101000000924191",
            "REFKB:101000000999999",
            {"source": "literature_es", "match_type": "exact_identifier"},
        ),
    ],
)
def test_packaged_extra_candidate_lists_trim_on_resolved_and_drop_duplicates_on_unresolved(
    schema_name, list_field, id_field, chosen_id, other_id, extra_verdict,
):
    schema = _verified_schema(schema_name)
    validator_agent = {"package_id": "fixture.pkg", "agent_id": schema_name}
    chosen_row = {id_field: chosen_id, "label": "Chosen", "detail": "chosen-detail"}
    other_row = {id_field: other_id, "label": "Other", "detail": "other-detail"}

    # Resolved with multiple candidates -> keeps chosen row + <field>_other_count.
    resolved_result = {
        "status": "resolved",
        "validator_agent": validator_agent,
        "resolved_values": {id_field: chosen_id},
        "resolved_objects": [{id_field: chosen_id}],
        "candidates": [
            _candidate(chosen_id, label="Chosen", disposition="selected"),
            _candidate(other_id, label="Other", disposition="plausible"),
            *([_candidate("ALLELE:EXCLUDED", label="Excluded", disposition="excluded")]
              if schema_name == "AlleleResultEnvelope" else []),
        ],
        list_field: [chosen_row, other_row],
        **extra_verdict,
    }
    resolved_answer = _packet_answer(
        _attempt([_evidence()], binding_id=schema_name, validator_agent=validator_agent),
        {"state": "completed", "result": resolved_result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert "candidates" not in resolved_answer
    assert resolved_answer["additional_fields"][list_field] == [chosen_row]
    assert resolved_answer["additional_fields"][f"{list_field}_other_count"] == 1
    for key, value in extra_verdict.items():
        assert resolved_answer["additional_fields"][key] == value

    # Resolved with a single candidate (0 others) -> omits <field>_other_count.
    single_resolved = {
        **resolved_result,
        "candidates": [_candidate(chosen_id, label="Chosen", disposition="selected")],
        list_field: [chosen_row],
    }
    single_answer = _packet_answer(
        _attempt([_evidence()], binding_id=schema_name, validator_agent=validator_agent),
        {"state": "completed", "result": single_resolved},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert single_answer["additional_fields"][list_field] == [chosen_row]
    assert f"{list_field}_other_count" not in single_answer["additional_fields"]

    # Unresolved with top-level candidates covering the list -> drops duplicate extra list.
    unresolved_result = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            _candidate(chosen_id, label="Chosen", score=0.7, disposition="plausible"),
            _candidate(other_id, label="Other", score=0.6, disposition="plausible"),
        ],
        list_field: [chosen_row, other_row],
        **extra_verdict,
    }
    unresolved_answer = _packet_answer(
        _attempt([_evidence()], binding_id=schema_name, validator_agent=validator_agent),
        {"state": "completed", "result": unresolved_result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert [c["value"] for c in unresolved_answer["candidates"]] == [str(chosen_id), str(other_id)]
    assert list_field not in (unresolved_answer.get("additional_fields") or {})
    for key, value in extra_verdict.items():
        assert unresolved_answer["additional_fields"][key] == value

    # Fail-safe: unresolved with empty top-level candidates keeps the extra list.
    no_top_candidates = {**unresolved_result, "candidates": []}
    preserved_answer = _packet_answer(
        _attempt([_evidence()], binding_id=schema_name, validator_agent=validator_agent),
        {"state": "completed", "result": no_top_candidates},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert preserved_answer["additional_fields"][list_field] == [chosen_row, other_row]


def test_resolved_duplicate_id_across_lookups_keeps_only_selected_row_and_multi_term_keeps_all_selected():
    schema = _verified_schema("OntologyTermValidationResult")
    validator_agent = {"package_id": "fixture.pkg", "agent_id": "ontology_term_validation"}
    duplicate_id_result = {
        "status": "resolved",
        "validator_agent": validator_agent,
        "resolved_values": {"curie": "GO:0005634"},
        "resolved_objects": [{"curie": "GO:0005634", "name": "nucleus"}],
        "candidates": [
            _candidate("GO:0005634", label="nucleus", disposition="selected"),
            _candidate("GO:0005634", label="nucleus", disposition="excluded"),
            _candidate("GO:0005737", label="cytoplasm", disposition="excluded"),
        ],
        "ontology_term_candidates": [
            {"curie": "GO:0005634", "label": "nucleus", "match_type": "exact_label"},
            {"curie": "GO:0005634", "label": "nucleus", "match_type": "synonym"},
            {"curie": "GO:0005737", "label": "cytoplasm", "match_type": "partial_label"},
        ],
    }
    dup_answer = _packet_answer(
        _attempt([_evidence()], binding_id="ontology_term", validator_agent=validator_agent),
        {"state": "completed", "result": duplicate_id_result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert dup_answer["additional_fields"]["ontology_term_candidates"] == [
        {"curie": "GO:0005634", "label": "nucleus", "match_type": "exact_label"}
    ]
    assert dup_answer["additional_fields"]["ontology_term_candidates_other_count"] == 2

    multi_term_result = {
        "status": "resolved",
        "validator_agent": validator_agent,
        "resolved_values": {"terms": [{"curie": "GO:0005634"}, {"curie": "GO:0005737"}]},
        "resolved_objects": [{"curie": "GO:0005634"}, {"curie": "GO:0005737"}],
        "candidates": [
            _candidate("GO:0005634", label="nucleus", disposition="selected"),
            _candidate("GO:0005737", label="cytoplasm", disposition="selected"),
            _candidate("GO:0005886", label="plasma membrane", disposition="excluded"),
        ],
        "ontology_term_candidates": [
            {"curie": "GO:0005634", "label": "nucleus"},
            {"curie": "GO:0005737", "label": "cytoplasm"},
            {"curie": "GO:0005886", "label": "plasma membrane"},
        ],
    }
    multi_answer = _packet_answer(
        _attempt([_evidence()], binding_id="ontology_term", validator_agent=validator_agent),
        {"state": "completed", "result": multi_term_result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert [row["curie"] for row in multi_answer["additional_fields"]["ontology_term_candidates"]] == [
        "GO:0005634",
        "GO:0005737",
    ]
    assert multi_answer["additional_fields"]["ontology_term_candidates_other_count"] == 1


def test_resolved_allele_aligns_non_excluded_rows_and_drops_plausible_duplicate_id():
    schema = _verified_schema("AlleleResultEnvelope")
    validator_agent = {"package_id": "fixture.pkg", "agent_id": "allele_validation"}
    result = {
        "status": "resolved",
        "validator_agent": validator_agent,
        "resolved_values": {"allele_id": "ALLELE:1"},
        "resolved_objects": [{"allele_id": "ALLELE:1", "symbol": "a1"}],
        "candidates": [
            _candidate("ALLELE:1", label="a1", disposition="selected"),
            _candidate("ALLELE:1", label="a1-alt", disposition="plausible"),
            _candidate("ALLELE:2", label="b2", disposition="excluded"),
        ],
        "allele_candidates": [
            {"allele_id": "ALLELE:1", "symbol": "a1", "match_type": "exact"},
            {"allele_id": "ALLELE:1", "symbol": "a1-alt", "match_type": "synonym"},
        ],
    }
    answer = _packet_answer(
        _attempt([_evidence()], binding_id="allele_validation", validator_agent=validator_agent),
        {"state": "completed", "result": result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert answer["additional_fields"]["allele_candidates"] == [
        {"allele_id": "ALLELE:1", "symbol": "a1", "match_type": "exact"}
    ]
    assert answer["additional_fields"]["allele_candidates_other_count"] == 1

    # Unresolved Allele with an excluded + plausible pair sharing ALLELE:1 drops duplicate allele_candidates.
    unresolved = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            _candidate("ALLELE:1", label="a1", disposition="excluded"),
            _candidate("ALLELE:1", label="a1", disposition="plausible"),
            _candidate("ALLELE:2", label="b2", disposition="plausible"),
        ],
        "allele_candidates": [
            {"allele_id": "ALLELE:1", "symbol": "a1"},
            {"allele_id": "ALLELE:2", "symbol": "b2"},
        ],
    }
    unresolved_answer = _packet_answer(
        _attempt([_evidence()], binding_id="allele_validation", validator_agent=validator_agent),
        {"state": "completed", "result": unresolved},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert "allele_candidates" not in (unresolved_answer.get("additional_fields") or {})


def test_resolved_without_explicit_selection_never_matches_arbitrary_non_identity_values():
    gene_schema = _verified_schema("GeneResultEnvelope")
    gene_agent = {"package_id": "fixture.pkg", "agent_id": "gene_validation"}
    gene_result = {
        "status": "resolved",
        "validator_agent": gene_agent,
        "resolved_values": {"symbol": "GENE:00009999"},
        "resolved_objects": [],
        "candidates": [
            {"value": "GENE:00001234", "label": "GENE:00009999", "details": {}},
            {"value": "GENE:00009999", "label": "other-gene", "details": {}},
        ],
        "gene_candidates": [
            {"gene_id": "GENE:00001234", "symbol": "GENE:00009999"},
            {"gene_id": "GENE:00009999", "symbol": "other-gene"},
        ],
    }
    gene_answer = _packet_answer(
        _attempt([_evidence()], binding_id="gene_validation", validator_agent=gene_agent),
        {"state": "completed", "result": gene_result},
        _PacketEvidence(),
        result_schema=gene_schema,
    )
    assert len(gene_answer["additional_fields"]["gene_candidates"]) == 2
    assert "gene_candidates_other_count" not in gene_answer["additional_fields"]

    cond_schema = _verified_schema("ExperimentalConditionValidationResult")
    cond_agent = {"package_id": "fixture.pkg", "agent_id": "experimental_condition_validation"}
    cond_result = {
        "status": "resolved",
        "validator_agent": cond_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [],
        "component_validations": [
            {
                "component_type": "unit",
                "status": "resolved",
                "resolved_values": {"term_name": "42", "abbreviation": "42"},
                "candidates": [
                    {"value": "7", "label": "42", "details": {"source_record": {"raw": "R" * 200}}},
                    {"value": "42", "label": "unrelated", "details": {"source_record": {"raw": "S" * 200}}},
                ],
                "lookup_attempts": [],
                "explanation": "Matched unit without internal_id; abbreviation belongs to data_provider only.",
            }
        ],
    }
    cond_answer = _packet_answer(
        _attempt([_evidence()], binding_id="experimental_condition", validator_agent=cond_agent),
        {"state": "completed", "result": cond_result},
        _PacketEvidence(),
        result_schema=cond_schema,
    )
    comp = cond_answer["additional_fields"]["component_validations"][0]
    assert [c["value"] for c in comp["candidates"]] == ["7", "42"]
    assert "candidates_other_count" not in comp
    assert "source_record" not in str(comp)


def test_unresolved_reference_validation_preserves_citation_cues_when_dropping_duplicate_list():
    schema = _verified_schema("ReferenceValidationResult")
    validator_agent = {"package_id": "fixture.pkg", "agent_id": "reference_validation"}
    ref_one = {
        "reference_id": 101000000924191,
        "curie": "AGRKB:101000000924191",
        "title": "Suppressed Helicobacter pylori study",
        "short_citation": "Hahm KB et al., 1997",
        "cross_references": ["PMID:27528223", "DOI:10.1000/example-1"],
        "pmid": "PMID:27528223",
        "source": "literature_es",
    }
    ref_two = {
        "reference_id": 101000000924192,
        "curie": "AGRKB:101000000924192",
        "title": "Follow-up Helicobacter pylori cohort",
        "short_citation": "Smith J et al., 2001",
        "cross_references": ["PMID:27528224"],
        "source": "literature_es",
    }
    ref_three = {
        "reference_id": 101000000924193,
        "curie": "AGRKB:101000000924193",
        "title": "Third reference from extra row only",
        "short_citation": "Lee K et al., 2005",
        "cross_references": ["PMID:27528225"],
        "source": "literature_es",
    }
    ref_four = {
        "reference_id": 101000000924194,
        "curie": "AGRKB:101000000924194",
        "title": "Distinct full paper title when label is short citation",
        "short_citation": "Lee 2020",
        "cross_references": ["PMID:27528226"],
        "source": "literature_es",
    }
    result = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "missing_expected_fields": ["curie"],
        "explanation": "Four candidate references matched the title query.",
        "match_type": "ambiguous",
        "source": "literature_es",
        "ambiguity": {"query": "Helicobacter pylori", "candidate_count": 4, "source": "literature_es"},
        "candidates": [
            # Compact-runtime shape: details.source_record
            _candidate(
                ref_one["curie"],
                label=ref_one["title"],
                object_type="Reference",
                score=0.91,
                matched_fields={"title": ref_one["title"]},
                disposition="plausible",
                explanation="Strong title match.",
                evidence_ids=["evidence-1"],
                source_record=ref_one,
            ),
            # Direct-details shape (legacy / manual fixture): details has citation directly
            {
                "value": ref_two["curie"],
                "label": ref_two["title"],
                "object_type": "Reference",
                "score": 0.74,
                "matched_fields": {},
                "details": ref_two,
            },
            # Sparse candidate where title + citation live only on candidate_references row
            {
                "value": ref_three["curie"],
                "label": None,
                "object_type": "Reference",
                "score": 0.55,
                "matched_fields": {},
                "details": {},
            },
            # Candidate whose label holds short_citation while title is distinct
            {
                "value": ref_four["curie"],
                "label": ref_four["short_citation"],
                "object_type": "Reference",
                "score": 0.63,
                "matched_fields": {},
                "details": {},
            },
        ],
        "candidate_references": [ref_one, ref_two, ref_three, ref_four],
    }
    answer = _packet_answer(
        _attempt([_evidence()], binding_id="source_reference_validation", validator_agent=validator_agent),
        {"state": "completed", "result": result},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert "candidate_references" not in answer["additional_fields"]
    assert answer["additional_fields"]["ambiguity"] == result["ambiguity"]
    assert answer["candidates"] == [
        {
            "value": "AGRKB:101000000924191",
            "label": "Suppressed Helicobacter pylori study",
            "object_type": "Reference",
            "score": 0.91,
            "matched_fields": {"title": "Suppressed Helicobacter pylori study"},
            "short_citation": "Hahm KB et al., 1997",
            "cross_references": ["PMID:27528223", "DOI:10.1000/example-1"],
            "assessment": {
                "disposition": "plausible",
                "explanation": "Strong title match.",
                "evidence": ["E1"],
            },
        },
        {
            "value": "AGRKB:101000000924192",
            "label": "Follow-up Helicobacter pylori cohort",
            "object_type": "Reference",
            "score": 0.74,
            "short_citation": "Smith J et al., 2001",
            "cross_references": ["PMID:27528224"],
        },
        {
            "value": "AGRKB:101000000924193",
            "label": "Third reference from extra row only",
            "object_type": "Reference",
            "score": 0.55,
            "short_citation": "Lee K et al., 2005",
            "cross_references": ["PMID:27528225"],
        },
        {
            "value": "AGRKB:101000000924194",
            "label": "Lee 2020",
            "object_type": "Reference",
            "score": 0.63,
            "title": "Distinct full paper title when label is short citation",
            "short_citation": "Lee 2020",
            "cross_references": ["PMID:27528226"],
        },
    ]

    # Ambiguous multi-row correspondence (two distinct rows sharing one CURIE vs one candidate)
    # must preserve candidate_references rather than silently discarding a row.
    ambiguous_correspondence = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            {"value": "AGRKB:1", "label": None, "object_type": "Reference", "details": {}},
        ],
        "candidate_references": [
            {"curie": "AGRKB:1", "title": "First observation", "short_citation": "A 2020"},
            {"curie": "AGRKB:1", "title": "Second observation", "short_citation": "B 2021"},
        ],
    }
    preserved = _packet_answer(
        _attempt([_evidence()], binding_id="source_reference_validation", validator_agent=validator_agent),
        {"state": "completed", "result": ambiguous_correspondence},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert preserved["additional_fields"]["candidate_references"] == ambiguous_correspondence["candidate_references"]

    # Reverse ambiguity (two top-level candidates sharing one CURIE vs one extra row):
    # neither candidate should receive cues from the single extra row, and the extra row stays preserved.
    reverse_ambiguous = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            {"value": "AGRKB:1", "label": "First label", "score": 0.9, "object_type": "Reference", "details": {}},
            {"value": "AGRKB:1", "label": "Second label", "score": 0.4, "object_type": "Reference", "details": {}},
        ],
        "candidate_references": [
            {"curie": "AGRKB:1", "title": "Second observation title", "short_citation": "B 2021"},
        ],
    }
    reverse_preserved = _packet_answer(
        _attempt([_evidence()], binding_id="source_reference_validation", validator_agent=validator_agent),
        {"state": "completed", "result": reverse_ambiguous},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert all("short_citation" not in c and "title" not in c for c in reverse_preserved["candidates"])
    assert reverse_preserved["additional_fields"]["candidate_references"] == reverse_ambiguous["candidate_references"]

    # Cross-identifier ambiguity: one row carrying both curie="AGRKB:42" and reference_id=42
    # matches two candidates ("AGRKB:42" and "42"), so neither receives cues and the row is kept.
    cross_id_ambiguous = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {},
        "resolved_objects": [],
        "candidates": [
            {"value": "AGRKB:42", "label": "Candidate A", "score": 0.9, "object_type": "Reference", "details": {}},
            {"value": "42", "label": "Candidate B", "score": 0.4, "object_type": "Reference", "details": {}},
        ],
        "candidate_references": [
            {"curie": "AGRKB:42", "reference_id": 42, "title": "Shared observation", "short_citation": "C 2022"},
        ],
    }
    cross_preserved = _packet_answer(
        _attempt([_evidence()], binding_id="source_reference_validation", validator_agent=validator_agent),
        {"state": "completed", "result": cross_id_ambiguous},
        _PacketEvidence(),
        result_schema=schema,
    )
    assert all("short_citation" not in c and "title" not in c for c in cross_preserved["candidates"])
    assert cross_preserved["additional_fields"]["candidate_references"] == cross_id_ambiguous["candidate_references"]

    # Equal-length cross-identifier ambiguity (with or without scientific_assessment): two rows
    # both carrying curie="AGRKB:42" and reference_id=42 must not swap citations onto candidates.
    for assessed in (False, True):
        details = {"scientific_assessment": {"disposition": "plausible", "explanation": "Lookup matched."}} if assessed else {}
        swapped_cross_id = {
            "status": "unresolved",
            "validator_agent": validator_agent,
            "resolved_values": {},
            "resolved_objects": [],
            "candidates": [
                {"value": "AGRKB:42", "label": "First title", "score": 0.3, "object_type": "Reference", "details": details},
                {"value": "42", "label": "Second title", "score": 0.9, "object_type": "Reference", "details": details},
            ],
            "candidate_references": [
                {"curie": "AGRKB:42", "reference_id": 42, "title": "Second title", "short_citation": "Second citation"},
                {"curie": "AGRKB:42", "reference_id": 42, "title": "First title", "short_citation": "First citation"},
            ],
        }
        swapped_preserved = _packet_answer(
            _attempt([_evidence()], binding_id="source_reference_validation", validator_agent=validator_agent),
            {"state": "completed", "result": swapped_cross_id},
            _PacketEvidence(),
            result_schema=schema,
        )
        assert all("short_citation" not in c and "title" not in c for c in swapped_preserved["candidates"])
        assert swapped_preserved["additional_fields"]["candidate_references"] == swapped_cross_id["candidate_references"]


def test_experimental_condition_component_validations_strip_source_records_and_trim_resolved_components():
    schema = _verified_schema("ExperimentalConditionValidationResult")
    validator_agent = {"package_id": "fixture.pkg", "agent_id": "experimental_condition_validation"}
    component_only_evidence = _evidence(
        evidence_record_id="comp-evidence-2",
        verified_quote="Treated with 10 mM NaCl in embryo medium.",
        section="Methods",
        page=5,
    )
    stripped_source_evidence = _evidence(
        evidence_record_id="leaked-from-source-record",
        verified_quote="Should never appear in packet evidence.",
        section="RawDB",
        page=99,
    )
    result = {
        "status": "unresolved",
        "validator_agent": validator_agent,
        "resolved_values": {"condition_class_curie": "ZECO:0000105"},
        "resolved_objects": [],
        "missing_expected_fields": ["condition_chemical_curie"],
        "candidates": [],
        "explanation": "Condition class resolved; chemical component remains ambiguous.",
        "unresolved_components": ["condition_chemical"],
        "component_validations": [
            {
                "component_type": "condition_class",
                "field_path": "condition_class",
                "required": True,
                "status": "resolved",
                "selected_inputs": {"condition_class_name": "chemical treatment"},
                "resolved_values": {"curie": "ZECO:0000105", "name": "chemical treatment"},
                "missing_expected_fields": [],
                "candidates": [
                    _candidate(
                        "ZECO:0000105",
                        label="chemical treatment",
                        object_type="OntologyTerm",
                        score=1.0,
                        disposition="selected",
                        explanation="Exact condition class match.",
                        evidence_ids=["evidence-1"],
                        source_record={"raw_db_blob": "X" * 500, "leaked": stripped_source_evidence},
                    ),
                    _candidate(
                        "ZECO:0000111",
                        label="biological treatment",
                        object_type="OntologyTerm",
                        score=0.2,
                        disposition="excluded",
                        explanation="Wrong class.",
                        source_record={"raw_db_blob": "Y" * 500},
                    ),
                    _candidate(
                        "ZECO:0000160",
                        label="temperature exposure",
                        object_type="OntologyTerm",
                        score=0.1,
                        disposition="excluded",
                        explanation="Not temperature.",
                        source_record={"raw_db_blob": "Z" * 500},
                    ),
                ],
                "lookup_attempts": [{"provider": "lookup_tool", "method": "search_ontology_terms", "query": {}}],
                "explanation": "Exact match to ZECO:0000105.",
            },
            {
                "component_type": "condition_chemical",
                "field_path": "condition_chemical",
                "required": True,
                "status": "unresolved",
                "selected_inputs": {
                    "condition_chemical_name": "NaCl",
                    "evidence_quotes": [component_only_evidence],
                },
                "resolved_values": {},
                "missing_expected_fields": ["curie"],
                "candidates": [
                    _candidate(
                        "CHEBI:26710",
                        label="sodium chloride",
                        object_type="OntologyTerm",
                        score=0.8,
                        matched_fields={"name": "sodium chloride"},
                        disposition="plausible",
                        explanation="Common salt match.",
                        evidence_ids=["comp-evidence-2"],
                        source_record={"raw_db_blob": "W" * 500, "synonyms": ["table salt"] * 20},
                    ),
                    _candidate(
                        "CHEBI:99999",
                        label="sodium chloride hydrate",
                        object_type="OntologyTerm",
                        score=0.6,
                        disposition="plausible",
                        explanation="Hydrate variant.",
                        source_record={"raw_db_blob": "V" * 500},
                    ),
                ],
                "lookup_attempts": [{"provider": "lookup_tool", "method": "search_ontology_terms", "query": {}}],
                "explanation": "Two ChEBI terms remain plausible.",
            },
            {
                "component_type": "unit",
                "field_path": "unit",
                "required": True,
                "status": "resolved",
                "selected_inputs": {"condition_unit": "mM"},
                "resolved_values": {"internal_id": 42, "term_name": "mM"},
                "missing_expected_fields": [],
                # Hand-constructed resolved component without scientific_assessment -> resolved_values fallback
                "candidates": [
                    {"value": "42", "label": "mM", "object_type": "VocabularyTerm", "details": {"source_record": {"big": "U" * 400}}},
                    {"value": "43", "label": "uM", "object_type": "VocabularyTerm", "details": {"source_record": {"big": "T" * 400}}},
                ],
                "lookup_attempts": [],
                "explanation": "Matched mM.",
            },
            {
                "component_type": "quantity",
                "field_path": "quantity",
                "required": False,
                "status": "not_checked",
                "selected_inputs": {"condition_quantity": "10"},
                "resolved_values": {},
                "missing_expected_fields": [],
                "candidates": [],
                "lookup_attempts": [],
                "explanation": "Supplemental quantity.",
            },
        ],
    }

    evidence = _PacketEvidence()
    original = deepcopy(result)
    answer = _packet_answer(
        _attempt([_evidence()], binding_id="experimental_condition", validator_agent=validator_agent),
        {"state": "completed", "result": result},
        evidence,
        result_schema=schema,
    )
    assert result == original, "saved completion dict must stay untouched"

    serialized = str(answer)
    assert "'source_record'" not in serialized and '"source_record"' not in serialized
    assert "lookup_attempts" not in serialized
    assert "Should never appear in packet evidence." not in str(evidence.entries)
    for blob in ("X" * 100, "Y" * 100, "Z" * 100, "W" * 100, "V" * 100, "U" * 100, "T" * 100):
        assert blob not in serialized

    class_comp, chem_comp, unit_comp, qty_comp = answer["additional_fields"]["component_validations"]
    assert class_comp["candidates"] == [
        {
            "value": "ZECO:0000105",
            "label": "chemical treatment",
            "object_type": "OntologyTerm",
            "score": 1.0,
            "assessment": {
                "disposition": "selected",
                "explanation": "Exact condition class match.",
                "evidence": ["E1"],
            },
            "details": {
                "source_record_ref": "vr:scope:ZECO:0000105",
                "source_call_id": "call-1",
            },
        }
    ]
    assert class_comp["candidates_other_count"] == 2

    assert chem_comp["selected_inputs"]["evidence_quotes"] == ["E2"]
    assert [c["value"] for c in chem_comp["candidates"]] == ["CHEBI:26710", "CHEBI:99999"]
    assert chem_comp["candidates"][0]["assessment"]["evidence"] == ["E2"]
    assert chem_comp["candidates"][0]["details"] == {
        "source_record_ref": "vr:scope:CHEBI:26710",
        "source_call_id": "call-1",
    }
    assert "candidates_other_count" not in chem_comp

    assert unit_comp["candidates"] == [{"value": "42", "label": "mM", "object_type": "VocabularyTerm"}]
    assert unit_comp["candidates_other_count"] == 1

    assert qty_comp["candidates"] == []
    assert "candidates_other_count" not in qty_comp
