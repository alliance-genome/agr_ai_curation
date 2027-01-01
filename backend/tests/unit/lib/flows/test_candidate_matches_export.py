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
