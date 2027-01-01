"""Regression tests for exporting structured validator candidate_matches (KANBAN-2376)."""

from __future__ import annotations

import csv
import io

from src.lib.flows import export_fields
from src.lib.flows.output_projection import (
    apply_projection_plan,
    default_projection_plan,
    finalize_output_projection,
)
from src.lib.openai_agents.tools.file_output_tools import _projection_content_for_file_type
from tests.reviewed_output_unit_support import (
    build_reviewed_output_bundle as build_flow_output_artifact_bundle,
    reviewed_output_reader as reviewed_output_reader,
)
from tests.unit.lib.flows.test_value_display import _envelope_step, _open_finding

import pytest

pytestmark = pytest.mark.usefixtures("reviewed_output_reader")


def _allele_association_object(
    pending_ref_id: str,
    *,
    mention: str,
    resolution_state: str = "unresolved",
    lookup_outcome: str = "ambiguous",
    allele_label: str | None = None,
    allele_identifier: str | None = None,
) -> dict:
    return {
        "object_type": "AllelePaperEvidenceAssociation",
        "pending_ref_id": pending_ref_id,
        "status": "validated" if resolution_state == "resolved" else "needs_review",
        "payload": {
            "association_kind": "allele_paper_evidence",
            "mention": mention,
            "resolution_state": resolution_state,
            "lookup_outcome": lookup_outcome,
            "allele_label": allele_label,
            "allele_identifier": allele_identifier,
            "allele_taxon": "NCBITaxon:10090" if resolution_state == "resolved" else None,
            "validator_explanation": "Matched." if resolution_state == "resolved" else "Candidate shortlist.",
            "validator_curator_message": None,
            "rationale": "Mouse allele reported in Methods.",
        },
    }


def _allele_finding(
    finding_id: str,
    field_path: str,
    pending_ref_id: str,
    *,
    status: str = "open",
    candidate_matches: list[dict],
) -> dict:
    finding = _open_finding(
        field_path,
        pending_ref_id=pending_ref_id,
        object_type="AllelePaperEvidenceAssociation",
    )
    finding["finding_id"] = finding_id
    finding["status"] = status
    finding["details"] = {"candidate_matches": candidate_matches}
    return finding


def test_allele_default_csv_exports_candidate_matches_ordered_deduped_and_excluding_rejected():
    objects = [
        _allele_association_object(
            "allele-nfatc1",
            mention="Nfatc1fl/fl",
            resolution_state="unresolved",
            lookup_outcome="ambiguous",
        ),
        _allele_association_object(
            "allele-ai47",
            mention="Ai47",
            resolution_state="unresolved",
            lookup_outcome="unresolved",
        ),
        _allele_association_object(
            "allele-tyr",
            mention="Tyrc-2J",
            resolution_state="resolved",
            lookup_outcome="matched",
            allele_label="Tyr<sup>c-2J</sup>",
            allele_identifier="MGI:1855985",
        ),
    ]
    nfatc1_candidates = [
        {
            "value": "MGI:6502862",
            "label": "Nfatc3<sup>tm1</sup>",
            "details": {"scientific_assessment": {"disposition": "excluded", "explanation": "Wrong gene."}},
        },
        {
            "value": "MGI:5295237",
            "label": "Nfatc1<sup>tm1Rao</sup>",
            "details": {"scientific_assessment": {"disposition": "plausible", "explanation": "Conditional allele."}},
        },
        {
            "value": "MGI:3831720",
            "label": "Nfatc1<sup>tm3Glm</sup>",
            "details": {"scientific_assessment": {"disposition": "plausible", "explanation": "Conditional allele."}},
        },
    ]
    ai47_candidates = [
        {
            "value": "MGI:5750793",
            "label": "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>",
            "details": {"scientific_assessment": {"disposition": "plausible", "explanation": "Exact Ai47 synonym."}},
        },
    ]
    tyr_candidates = [
        {
            "value": "MGI:1855985",
            "label": "Tyr<sup>c-2J</sup>",
            "details": {"scientific_assessment": {"disposition": "selected"}},
        },
    ]
    findings = [
        # Mirrored across allele_label and allele_identifier: must deduplicate cleanly.
        _allele_finding("f1", "allele_label", "allele-nfatc1", candidate_matches=nfatc1_candidates),
        _allele_finding("f2", "allele_identifier", "allele-nfatc1", candidate_matches=nfatc1_candidates),
        _allele_finding("f3", "allele_label", "allele-ai47", candidate_matches=ai47_candidates),
        # Resolved finding candidates should not clutter already-resolved rows.
        _allele_finding("f4", "allele_label", "allele-tyr", status="resolved", candidate_matches=tyr_candidates),
    ]

    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_envelope_step("allele_extractor", "agr.alliance.allele", objects, findings)],
        flow_name="Allele Export",
        output_format="csv",
    )
    plan = default_projection_plan(bundle, output_format="csv", row_source="object")
    refs = [col.field_ref for col in plan.columns]
    headers = [col.header for col in plan.columns]

    assert export_fields.CANDIDATE_MATCHES_REF in refs
    assert refs[-1] == "object.validation_status"
    assert "Candidate matches" in headers

    projection = finalize_output_projection(bundle, plan)
    csv_text = _projection_content_for_file_type(output_format="csv", projection=projection)
    parsed = list(csv.DictReader(io.StringIO(csv_text)))

    assert len(parsed) == 3
    assert parsed[0]["Candidate matches"] == (
        "Nfatc1<sup>tm1Rao</sup> (MGI:5295237); Nfatc1<sup>tm3Glm</sup> (MGI:3831720)"
    )
    assert "MGI:6502862" not in parsed[0]["Candidate matches"]
    assert parsed[1]["Allele paper/evidence association (lookup result)"] == "Unresolved by validator"
    assert parsed[1]["Candidate matches"] == "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup> (MGI:5750793)"
    assert parsed[2]["Candidate matches"] == ""


def test_candidate_matches_export_respects_env_operational_limit(monkeypatch):
    monkeypatch.setenv("FLOW_PROJECTION_MAX_CANDIDATE_MATCHES", "2")
    objects = [_allele_association_object("allele-il1b", mention="Il1b-/-")]
    candidates = [
        {
            "value": f"MGI:{100 + index}",
            "label": f"Il1b<sup>tm{index}</sup>",
            "details": {"scientific_assessment": {"disposition": "plausible"}},
        }
        for index in range(5)
    ]
    findings = [_allele_finding("f1", "allele_label", "allele-il1b", candidate_matches=candidates)]

    bundle = build_flow_output_artifact_bundle(
        completed_steps=[_envelope_step("allele_extractor", "agr.alliance.allele", objects, findings)],
        flow_name="Allele Cap",
        output_format="csv",
    )
    plan = default_projection_plan(bundle, output_format="csv", row_source="object")
    rows = apply_projection_plan(bundle, plan).rows
    col_key = next(col.key for col in plan.columns if col.field_ref == export_fields.CANDIDATE_MATCHES_REF)
    assert rows[0][col_key] == "Il1b<sup>tm0</sup> (MGI:100); Il1b<sup>tm1</sup> (MGI:101); +3 more"


def test_candidate_matches_field_does_not_alter_catalog_fingerprint():
    fields = [{"ref": "object.attribute.count", "label": "Count", "value_type": "integer"}]
    catalog = export_fields.source_catalog(fields, {"receipt": 1})
    refs = [field["ref"] for field in catalog["fields"]]
    assert export_fields.CANDIDATE_MATCHES_REF in refs
    assert refs[-2:] == [export_fields.REVIEW_UNCERTAINTY_REF, export_fields.REVIEW_REASON_REF]
    without = export_fields.catalog_fingerprint([*fields, *export_fields.COMMON_FIELDS], {"receipt": 1})
    assert catalog["schema_fingerprint"] == without


def test_materialized_single_candidate_allele_exports_unresolved_label_and_candidate_matches():
    from src.lib.domain_packs.input_selectors import build_domain_validation_request
    from src.lib.domain_packs.materialization import (
        ValidatorResultMaterializationInput,
        materialize_validator_results_into_envelope,
    )
    from src.lib.domain_packs.resolvable_values import unresolved_value
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope
    from src.schemas.domain_validator import CandidateSearchSummary, DomainValidatorResultBase
    from tests.validation_history_unit_support import result_with_history_receipt

    class AlleleSearchResult(DomainValidatorResultBase):
        search_summary: CandidateSearchSummary

    pack = export_fields.packaged_domain_pack(
        "allele", {"curation": {"domain_pack_id": "agr.alliance.allele"}}
    )
    assert pack is not None
    envelope = DomainEnvelope(
        envelope_id="env-ai47",
        domain_pack_id=pack.metadata.pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                pending_ref_id="allele-mention-1",
                status="pending",
                payload={
                    "mention": {"text": "Ai47"},
                    "allele": unresolved_value(
                        "Ai47", identity_keys=("primary_external_id", "allele_symbol", "taxon")
                    ),
                },
            ),
            CuratableObjectEnvelope(
                object_type="AllelePaperEvidenceAssociation",
                pending_ref_id="allele-ai47",
                status="pending",
                object_refs=[{"object_type": "AlleleMention", "pending_ref_id": "allele-mention-1"}],
                payload={
                    "association_kind": "allele_paper_evidence",
                    **unresolved_value(
                        "Ai47", identity_keys=("allele_identifier", "allele_label", "allele_taxon")
                    ),
                    "rationale": "Reporter line reported in Methods.",
                },
            ),
        ],
    )
    from src.lib.domain_packs.validation_registry import (
        DomainPackValidationRegistry,
        ValidationBindingState,
    )

    [match] = DomainPackValidationRegistry.from_domain_pack(pack).match_bindings(
        envelope, states=[ValidationBindingState.ACTIVE]
    )
    request = build_domain_validation_request(match).request
    assert request is not None

    validator_result = result_with_history_receipt(
        AlleleSearchResult.model_validate(
            {
                "status": "unresolved",
                "request_id": request.request_id,
                "validator_binding_id": request.validator_binding_id,
                "validator_agent": request.validator_agent.model_dump(),
                "target": request.target.model_dump(),
                "resolved_values": {},
                "resolved_objects": [],
                "missing_expected_fields": ["curie", "symbol", "taxon"],
                "candidates": [
                    {
                        "value": "MGI:5750793",
                        "label": "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup>",
                        "details": {
                            "scientific_assessment": {
                                "disposition": "plausible",
                                "explanation": "Sole exact synonym hit for Ai47.",
                            }
                        },
                    }
                ],
                "lookup_attempts": [
                    {
                        "provider": "agr_curation_query",
                        "method": "search_alleles",
                        "query": {"allele_symbol": "Ai47"},
                        "result_count": 1,
                        "outcome": "ambiguous",
                    }
                ],
                "curator_message": "Single plausible candidate MGI:5750793 requires confirmation.",
                "explanation": "Synonym-only hit.",
                "search_summary": {
                    "discovered_count": 1,
                    "displayed_count": 1,
                    "assessed_count": 1,
                    "retained_count": 1,
                    "resolved_count": 0,
                    "search_incomplete": False,
                },
            }
        )
    )
    materialized = materialize_validator_results_into_envelope(
        envelope,
        pack.metadata,
        [ValidatorResultMaterializationInput(match=match, request=request, result=validator_result)],
    )
    assoc = next(
        obj
        for obj in materialized.envelope.extracted_objects
        if obj.object_type == "AllelePaperEvidenceAssociation"
    )
    assert assoc.payload["lookup_outcome"] == "unresolved"

    dumped = materialized.envelope.model_dump(mode="json")
    bundle = build_flow_output_artifact_bundle(
        completed_steps=[
            _envelope_step(
                "allele_extractor",
                "agr.alliance.allele",
                dumped["extracted_objects"],
                dumped["validation_findings"],
            )
        ],
        flow_name="Allele Materialized Export",
        output_format="csv",
    )
    plan = default_projection_plan(bundle, output_format="csv", row_source="object")
    projection = finalize_output_projection(bundle, plan)
    csv_text = _projection_content_for_file_type(output_format="csv", projection=projection)
    parsed = list(csv.DictReader(io.StringIO(csv_text)))

    assert len(parsed) == 1
    assert parsed[0]["Allele paper/evidence association (lookup result)"] == "Unresolved by validator"
    assert parsed[0]["Candidate matches"] == "Gt(ROSA)26Sor<sup>tm47(CAG-EGFP*)Hze</sup> (MGI:5750793)"
