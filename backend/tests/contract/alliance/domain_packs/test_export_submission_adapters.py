"""Contract tests for Alliance domain export and submission adapters."""

from __future__ import annotations

import csv
import io
import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest
import yaml

from src.lib.curation_workspace.export_adapters import (
    DEFAULT_JSON_BUNDLE_TARGET_KEY,
    build_default_export_adapter_registry,
)
from src.lib.curation_workspace.submission_adapters import (
    build_default_submission_adapter_registry,
)
from src.lib.domain_packs.loader import load_domain_fixture_pack
from src.lib.domain_packs.resolvable_values import unresolved_value
from src.schemas.curation_workspace import (
    CurationSubmissionStatus,
    SubmissionMode,
    SubmissionPayloadContract,
)


REPO_ROOT = Path(__file__).resolve().parents[5]
ALLIANCE_PYTHON_SRC = REPO_ROOT / "packages" / "alliance" / "python" / "src"
if str(ALLIANCE_PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PYTHON_SRC))

from agr_ai_curation_alliance.domain_packs.allele import (  # noqa: E402
    ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
    AllelePaperEvidenceExportAdapter,
    AllelePaperEvidenceSubmissionAdapter,
)
from agr_ai_curation_alliance.domain_packs.disease import (  # noqa: E402
    DISEASE_EXPORT_TARGET_ID,
    DiseaseAnnotationExportAdapter,
    DiseaseAnnotationSubmissionBlockerAdapter,
    build_disease_annotation_export_payload,
)
from agr_ai_curation_alliance.domain_packs.gene_expression import (  # noqa: E402
    GENE_EXPRESSION_ADAPTER_KEY,
    GENE_EXPRESSION_DOMAIN_PACK_ID,
    GENE_EXPRESSION_TARGET_KEY,
    GeneExpressionExportAdapter,
    GeneExpressionSubmissionAdapter,
)
from agr_ai_curation_alliance.domain_packs.phenotype import (  # noqa: E402
    PHENOTYPE_EXPORT_TARGET_ID,
    PhenotypeAnnotationExportAdapter,
    PhenotypeAnnotationSubmissionBlockerAdapter,
    build_phenotype_annotation_export_payload,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag import (  # noqa: E402
    TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
    TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
    TOPIC_ENTITY_TAG_ADAPTER_KEY,
    TopicTagAbcSubmissionAdapter,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag.export import (  # noqa: E402
    TopicTagExportAdapter,
)


FIXTURE_PATH = (
    REPO_ROOT
    / "backend"
    / "tests"
    / "fixtures"
    / "domain_packs"
    / "export_submission"
    / "projection_fixtures.yaml"
)
GENE_EXPRESSION_FIXTURE_PATH = (
    REPO_ROOT
    / "packages"
    / "alliance"
    / "domain_packs"
    / "gene_expression"
    / "fixtures"
    / "tmem67_pending.yaml"
)


def _fixtures() -> dict[str, Any]:
    return yaml.safe_load(FIXTURE_PATH.read_text(encoding="utf-8"))


def _payload_context(candidate: dict[str, Any]) -> dict[str, Any]:
    return {
        "session_id": "session-1",
        "candidate_ids": [candidate["candidate_id"]],
        "candidate_count": 1,
        "candidates": [],
        "domain_envelope_candidates": [candidate],
        "domain_envelopes": [],
        "readiness_blockers": [],
        "warnings": [],
    }


def _gene_expression_fixture_candidate() -> dict[str, Any]:
    fixture_pack = load_domain_fixture_pack(GENE_EXPRESSION_FIXTURE_PATH)
    envelope = fixture_pack.fixtures[0].envelope
    annotation = envelope.extracted_objects[0]
    object_id = annotation.pending_ref_id or annotation.object_id
    assert object_id is not None
    return {
        "candidate_id": "candidate-tmem67-contract",
        "adapter_key": GENE_EXPRESSION_ADAPTER_KEY,
        "display_label": "Tmem67 expression",
        "secondary_label": "metanephros",
        "semantic_source": "domain_envelope.extracted_objects",
        "projection_ref": {
            "envelope_id": envelope.envelope_id,
            "object_id": object_id,
            "envelope_revision": 1,
        },
        "envelope_id": envelope.envelope_id,
        "envelope_revision": 1,
        "domain_pack_id": envelope.domain_pack_id,
        "domain_pack_version": envelope.domain_pack_version,
        "object_id": object_id,
        "object_type": annotation.object_type,
        "object_role": annotation.object_role,
        "object_status": annotation.status.value,
        "definition_state": annotation.definition_state.value,
        "payload": annotation.payload,
        "object": annotation.model_dump(mode="json"),
        "schema_ref": (
            annotation.schema_ref.model_dump(mode="json")
            if annotation.schema_ref is not None
            else {}
        ),
        "object_model_ref": {},
        "model_field_ref": {},
        "projection_refs": [],
        "provider_refs": {},
        "metadata": {"semantic_source": "domain_envelope.extracted_objects"},
    }


def test_alliance_default_registries_expose_domain_export_and_submission_adapters():
    export_registry = build_default_export_adapter_registry()
    submission_registry = build_default_submission_adapter_registry()

    assert isinstance(
        export_registry.require("allele"),
        AllelePaperEvidenceExportAdapter,
    )
    assert isinstance(
        export_registry.require("disease"),
        DiseaseAnnotationExportAdapter,
    )
    assert isinstance(
        export_registry.require("phenotype"),
        PhenotypeAnnotationExportAdapter,
    )
    assert isinstance(
        export_registry.require(GENE_EXPRESSION_ADAPTER_KEY),
        GeneExpressionExportAdapter,
    )
    assert isinstance(
        export_registry.require(TOPIC_ENTITY_TAG_ADAPTER_KEY),
        TopicTagExportAdapter,
    )
    assert isinstance(
        submission_registry.require(ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY),
        AllelePaperEvidenceSubmissionAdapter,
    )
    assert isinstance(
        submission_registry.require(DISEASE_EXPORT_TARGET_ID),
        DiseaseAnnotationSubmissionBlockerAdapter,
    )
    assert isinstance(
        submission_registry.require(PHENOTYPE_EXPORT_TARGET_ID),
        PhenotypeAnnotationSubmissionBlockerAdapter,
    )
    assert isinstance(
        submission_registry.require(GENE_EXPRESSION_TARGET_KEY),
        GeneExpressionSubmissionAdapter,
    )
    assert isinstance(
        submission_registry.require(TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY),
        TopicTagAbcSubmissionAdapter,
    )


def test_allele_submission_adapter_records_read_only_handoff_without_mutation():
    adapter = AllelePaperEvidenceSubmissionAdapter()
    payload = SubmissionPayloadContract(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
        adapter_key="allele",
        candidate_ids=["candidate-1"],
        payload_json={
            "bundle_type": "alliance_allele_paper_evidence_association",
            "plans": [
                {
                    "submission_plan": {
                        "status": "ready",
                        "target_key": ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
                        "operations": [
                            {
                                "operation": "insert",
                                "target_table": "public.allele_reference",
                                "mutates_base_rows": False,
                            }
                        ],
                        "blockers": [],
                    }
                }
            ],
        },
    )

    result = adapter.submit(payload=payload, idempotency_key="allele-handoff-1")

    assert result.status == CurationSubmissionStatus.MANUAL_REVIEW_REQUIRED
    assert result.submission_state == {
        "plan_count": 1,
        "operation_count": 1,
        "idempotency_key": "allele-handoff-1",
        "target_status": "manual_review_required",
        "target_key": ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
        "target_transport": "alliance_allele_paper_evidence_submission",
        "external_reference": (
            "alliance:allele:allele_verified_association_targets:1:1"
        ),
        "write_mode": "read_only_handoff",
    }
    assert result.warnings == (
        "Read-only handoff recorded; no curation database rows were mutated.",
        "No Alliance curation DB rows were mutated.",
    )


def test_allele_submission_adapter_rejects_non_object_plan_in_mixed_bundle():
    adapter = AllelePaperEvidenceSubmissionAdapter()
    payload = SubmissionPayloadContract(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
        adapter_key="allele",
        candidate_ids=["candidate-1"],
        payload_json={
            "bundle_type": "alliance_allele_paper_evidence_association",
            "plans": [
                {
                    "submission_plan": {
                        "status": "ready",
                        "target_key": ALLELE_ASSOCIATION_SUBMISSION_TARGET_KEY,
                        "operations": [{"operation": "insert"}],
                        "blockers": [],
                    }
                },
                "malformed-plan",
            ],
        },
    )

    result = adapter.submit(payload=payload, idempotency_key="allele-handoff-2")

    assert result.status == CurationSubmissionStatus.VALIDATION_ERRORS
    assert result.validation_errors == ("plans[1] must be an object.",)
    assert result.submission_state["plan_count"] == 2


def test_gene_expression_export_adapter_projects_fixture_to_schema_pinned_target_payload():
    candidate = _gene_expression_fixture_candidate()
    adapter = GeneExpressionExportAdapter()

    submission_payload = adapter.build_submission_payload(
        mode=SubmissionMode.EXPORT,
        target_key=GENE_EXPRESSION_TARGET_KEY,
        payload_context=_payload_context(candidate),
    )

    payload = submission_payload.payload_json
    assert payload is not None
    assert payload["payload_status"] == "ready"
    assert payload["domain_pack_id"] == GENE_EXPRESSION_DOMAIN_PACK_ID
    assert payload["schema_ref"] == {
        "class": "GeneExpressionAnnotation",
        "name": "GeneExpressionAnnotation",
        "provider": "alliance_linkml",
        "schema_id": "alliance.linkml.GeneExpressionAnnotation",
        "source_file": "model/schema/expression.yaml",
        "uri": (
            "https://github.com/alliance-genome/agr_curation_schema/blob/"
            "1b11d0888f19eba4ca72022200bb7d96b30d4a52/model/schema/expression.yaml"
        ),
        "version": "1b11d0888f19eba4ca72022200bb7d96b30d4a52",
    }
    annotation = payload["gene_expression_annotations"][0]
    assert annotation["source_payload"]["relation"] == {
        "name": "is_expressed_in",
        "mention": "is_expressed_in",
        "resolution_state": "resolved",
        "lookup_outcome": "matched",
        "validator_explanation": None,
    }
    assert annotation["target_rows"]["geneexpressionannotation"]["lookups"][
        "evidenceitem_id"
    ]["match"] == {"id": 203506}
    assert annotation["target_rows"]["geneexpressionexperiment"]["lookups"][
        "singlereference_id"
    ]["match"] == {"id": 203506}
    assert annotation["target_rows"]["geneexpressionexperiment"]["lookups"][
        "entityassayed_id"
    ]["match"] == {"primaryexternalid": "MGI:1923928"}
    assert annotation["term_projections"]["anatomical_structure"] == {
        "curie": "EMAPA:17373",
        "name": "metanephros",
    }


def test_disease_export_adapter_projects_complete_envelope_to_target_payload():
    candidate = _fixtures()["disease"]["candidate"]
    adapter = DiseaseAnnotationExportAdapter()

    submission_payload = adapter.build_submission_payload(
        mode=SubmissionMode.EXPORT,
        target_key=DISEASE_EXPORT_TARGET_ID,
        payload_context=_payload_context(candidate),
    )

    payload = submission_payload.payload_json
    assert payload is not None
    assert payload["payload_status"] == "ready"
    assert payload["semantic_source"] == "domain_envelope.extracted_objects"
    assert payload["adapter_blockers"] == []
    annotation = payload["disease_annotations"][0]
    assert annotation["target_class"] == "GeneDiseaseAnnotation"
    assert annotation["target_tables"] == [
        "public.diseaseannotation",
        "public.genediseaseannotation",
    ]
    assert annotation["linkml_payload"]["disease_annotation_object"]["curie"] == (
        "DOID:0050730"
    )
    # Only validated identities are exported; no paper wording or contract keys.
    assert annotation["linkml_payload"]["relation"] == {"name": "is_implicated_in"}
    assert annotation["linkml_payload"]["evidence_codes"] == [{"curie": "ECO:0000314"}]
    assert annotation["linkml_payload"]["disease_annotation_subject"] == {
        "subject_type": "gene",
        "primary_external_id": "SGD:S000004578",
        "label": "RAD52",
    }
    assert annotation["db_projection"]["lookup_columns"]["dataprovider_id"] == {
        "lookup_by": "abbreviation",
        "table": "public.organization",
        "value": "SGD",
    }


def test_phenotype_export_adapter_projects_complete_envelope_to_target_payload():
    candidate = _fixtures()["phenotype"]["candidate"]

    payload = build_phenotype_annotation_export_payload(
        domain_envelope_candidates=[candidate],
    )

    assert payload["payload_status"] == "ready"
    assert not any(
        blocker.get("field_path") == "data_provider.abbreviation"
        and blocker.get("code") == "alliance.phenotype.export.required_context_missing"
        for blocker in payload["adapter_blockers"]
    )
    annotation = payload["phenotype_annotations"][0]
    assert annotation["target_class"] == "AGMPhenotypeAnnotation"
    assert "public.phenotypeannotation_ontologyterm" in annotation["target_tables"]
    assert annotation["linkml_payload"]["phenotype_terms"] == [
        {
            "curie": "MP:0003733",
            "label": "abnormal retina inner nuclear layer morphology",
        }
    ]
    assert annotation["db_projection"]["lookup_columns"]["phenotypeterms_id"] == {
        "lookup_by": "curie",
        "table": "public.ontologyterm",
        "value": "MP:0003733",
    }


def _override_identity(candidate: dict[str, Any], field_path: str, identity: dict[str, Any]) -> dict[str, Any]:
    """Apply one curator override in the full-identity patch shape (every identity key,
    validated keys included) and return the candidate carrying the patched object."""

    from agr_ai_curation_alliance.domain_packs import load_alliance_domain_pack_registry
    from src.lib.domain_envelopes.patches import (
        EnvelopeFieldPatch,
        EnvelopeFieldPatchOperation,
        EnvelopeFieldPatchStatus,
        apply_curator_field_patch,
    )
    from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, parse_field_path

    current: Any = candidate["payload"]
    for part in parse_field_path(field_path.rpartition(".")[0]):
        current = current[part]
    envelope = DomainEnvelope(
        envelope_id=candidate["envelope_id"],
        domain_pack_id=candidate["domain_pack_id"],
        extracted_objects=[CuratableObjectEnvelope(
            object_type=candidate["object_type"], object_id=candidate["object_id"],
            payload=deepcopy(candidate["payload"]),
        )],
    )
    result = apply_curator_field_patch(
        envelope,
        load_alliance_domain_pack_registry().get_pack(candidate["domain_pack_id"]),
        EnvelopeFieldPatch(
            envelope_id=envelope.envelope_id, expected_revision=1, object_id=candidate["object_id"],
            field_path=field_path, operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={key: current.get(key) for key in identity}, value=identity,
        ),
        current_revision=1,
        actor_id="curator-7",
        actor_display_name="Curator Seven",
    )
    assert result.status is EnvelopeFieldPatchStatus.ACCEPTED, result.errors
    [patched] = result.envelope.extracted_objects
    return {**candidate, "payload": patched.payload, "object": {"metadata": patched.metadata}}


def test_disease_export_carries_curator_overridden_values():
    """ALL-1283: a curator override exports like a validated value: the curator's identity,
    never the paper wording or the extractor's proposal."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    candidate["payload"]["disease_annotation_subject"] = unresolved_value(
        "Rad52p", identity_keys=("subject_identifier", "subject_label"), outcome="not_found",
        subject_type="gene", proposed_subject_identifier="SGD:S000000001",
    )
    candidate["payload"]["disease_annotation_object"] = unresolved_value(
        "breast carcinoma", identity_keys=("curie", "name"), outcome="not_found",
        proposed_curie="DOID:0000001",
    )
    candidate["payload"]["evidence_code_curies"] = [unresolved_value("IDA", identity_keys=("curie", "name"))]
    candidate["payload"]["with_gene_identifiers"] = [
        unresolved_value("TP53", identity_keys=("primary_external_id", "gene_symbol", "taxon")),
    ]

    candidate = _override_identity(
        candidate, "disease_annotation_subject.subject_identifier",
        {"subject_identifier": "SGD:S000004578", "subject_label": "RAD52"},
    )
    candidate = _override_identity(
        candidate, "disease_annotation_object.curie", {"curie": "DOID:1612", "name": "breast cancer"},
    )
    candidate = _override_identity(
        candidate, "evidence_code_curies[0].curie",
        {"curie": "ECO:0000314", "name": "direct assay evidence used in manual assertion"},
    )
    candidate = _override_identity(
        candidate, "with_gene_identifiers[0].primary_external_id",
        {"primary_external_id": "HGNC:11998", "gene_symbol": "TP53", "taxon": "NCBITaxon:9606"},
    )

    payload = build_disease_annotation_export_payload(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "ready", payload["adapter_blockers"]
    linkml = payload["disease_annotations"][0]["linkml_payload"]
    assert linkml["disease_annotation_subject"] == {
        "subject_type": "gene", "primary_external_id": "SGD:S000004578", "label": "RAD52",
    }
    assert linkml["disease_annotation_object"] == {"curie": "DOID:1612", "name": "breast cancer"}
    assert linkml["evidence_codes"] == [{"curie": "ECO:0000314"}]
    assert linkml["with_or_from"] == [{"gene": {"primary_external_id": "HGNC:11998"}}]
    assert "DOID:0000001" not in str(payload) and "breast carcinoma" not in str(linkml)


def test_disease_export_blocks_a_present_subject_without_a_subject_type():
    """Review S7: a resolved subject with no subject_type has no export target; it blocks
    instead of being dropped from an otherwise ready payload."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    del candidate["payload"]["disease_annotation_subject"]["subject_type"]

    payload = build_disease_annotation_export_payload(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "blocked"
    assert payload["disease_annotations"] == []
    [blocker] = payload["adapter_blockers"]
    assert (blocker["code"], blocker["field_path"]) == (
        "alliance.disease.export.missing_subject_type", "disease_annotation_subject.subject_type",
    )


def test_phenotype_export_carries_a_curator_override_to_another_species():
    """Review S6: the subject's taxon is part of its identity, so overriding a worm subject
    to a mouse gene exports the curator's taxon, not the old one."""

    candidate = deepcopy(_fixtures()["phenotype"]["candidate"])
    candidate["payload"]["phenotype_annotation_subject"] = {
        "subject_type": "gene", "subject_identifier": "WB:WBGene00000898", "subject_label": "daf-2",
        "taxon": "NCBITaxon:6239", "mention": "insulin receptor", "resolution_state": "resolved",
        "lookup_outcome": "matched", "validator_explanation": "Exact label match.",
    }
    candidate["payload"]["phenotype_terms"] = [unresolved_value(
        "thinner inner nuclear layer", identity_keys=("curie", "label"), outcome="not_found",
    )]

    candidate = _override_identity(
        candidate, "phenotype_annotation_subject.subject_identifier",
        {"subject_identifier": "MGI:96575", "subject_label": "Insr", "taxon": "NCBITaxon:10090"},
    )
    candidate = _override_identity(
        candidate, "phenotype_terms[0].curie",
        {"curie": "MP:0003733", "label": "abnormal retina inner nuclear layer morphology"},
    )

    payload = build_phenotype_annotation_export_payload(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "ready", payload["adapter_blockers"]
    linkml = payload["phenotype_annotations"][0]["linkml_payload"]
    assert linkml["phenotype_annotation_subject"] == {
        "subject_type": "gene", "primary_external_id": "MGI:96575", "label": "Insr",
        "taxon": "NCBITaxon:10090",
    }
    assert linkml["phenotype_terms"] == [
        {"curie": "MP:0003733", "label": "abnormal retina inner nuclear layer morphology"},
    ]
    subject = candidate["payload"]["phenotype_annotation_subject"]
    assert subject["overruled_taxon"] == "NCBITaxon:6239"


def test_phenotype_export_blocks_a_present_subject_without_a_subject_type():
    candidate = deepcopy(_fixtures()["phenotype"]["candidate"])
    del candidate["payload"]["phenotype_annotation_subject"]["subject_type"]

    payload = build_phenotype_annotation_export_payload(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "blocked"
    assert payload["phenotype_annotations"] == []
    [blocker] = payload["adapter_blockers"]
    assert (blocker["code"], blocker["field_path"]) == (
        "alliance.phenotype.export.missing_subject_type", "phenotype_annotation_subject.subject_type",
    )


def test_disease_export_blocks_incomplete_subject_context_with_field_details():
    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    del candidate["payload"]["disease_annotation_subject"]

    payload = build_disease_annotation_export_payload(
        domain_envelope_candidates=[candidate],
    )

    assert payload["payload_status"] == "blocked"
    assert payload["disease_annotations"] == []
    assert payload["adapter_blockers"][0]["field_path"] == "disease_annotation_subject"


def test_disease_export_blocks_every_unresolved_value_and_never_exports_paper_wording():
    """ALL-1283: an unresolved value blocks the export; its paper wording never becomes
    the exported identity."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    candidate["payload"]["disease_annotation_object"] = unresolved_value(
        "breast carcinoma",
        identity_keys=("curie", "name"),
        outcome="not_found",
        explanation="No Disease Ontology term matched.",
        proposed_curie="DOID:0050730",
    )
    candidate["payload"]["evidence_code_curies"].append(
        unresolved_value("IMP", identity_keys=("curie", "name"))
    )

    payload = build_disease_annotation_export_payload(
        domain_envelope_candidates=[candidate],
    )

    assert payload["payload_status"] == "blocked"
    assert payload["disease_annotations"] == []
    unresolved = {
        blocker["field_path"]: blocker
        for blocker in payload["adapter_blockers"]
        if blocker["code"] == "alliance.disease.export.unresolved_value"
    }
    assert set(unresolved) == {"disease_annotation_object", "evidence_code_curies[1]"}
    assert unresolved["disease_annotation_object"]["details"] == {
        "lookup_outcome": "not_found",
        "paper_wording": "breast carcinoma",
    }
    assert "DOID:0050730" not in str(payload["disease_annotations"])


def test_disease_export_reads_the_relation_from_its_value_only():
    """Regression (ALL-1283, export.py :210-213): the relation is never read from another
    field such as a legacy flat ``disease_relation_name`` or ``relation.name``."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    del candidate["payload"]["disease_relation"]
    candidate["payload"]["disease_relation_name"] = "is_implicated_in"
    candidate["payload"]["relation"] = {"name": "is_implicated_in"}

    payload = build_disease_annotation_export_payload(
        domain_envelope_candidates=[candidate],
    )

    assert payload["payload_status"] == "blocked"
    assert payload["disease_annotations"] == []
    assert [blocker["field_path"] for blocker in payload["adapter_blockers"]] == [
        "disease_relation"
    ]


def test_disease_export_applies_the_legacy_rule_to_values_stored_before_the_contract():
    """A value without contract state exports only when a validator write-back event
    covers it; otherwise it blocks as legacy, unverified."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    candidate["payload"]["disease_annotation_object"] = {
        "curie": "DOID:0050730",
        "name": "breast cancer",
    }

    blocked = build_disease_annotation_export_payload(domain_envelope_candidates=[candidate])
    assert blocked["payload_status"] == "blocked"
    [legacy_blocker] = blocked["adapter_blockers"]
    assert legacy_blocker["field_path"] == "disease_annotation_object"
    assert legacy_blocker["details"]["lookup_outcome"] == "legacy_unverified"

    candidate["object"] = {
        "metadata": {
            "validator_resolved_value_materialization": [
                {"materialized_field_paths": ["disease_annotation_object.curie"]}
            ]
        }
    }
    covered = build_disease_annotation_export_payload(domain_envelope_candidates=[candidate])
    assert covered["payload_status"] == "ready"
    assert covered["disease_annotations"][0]["linkml_payload"]["disease_annotation_object"] == {
        "curie": "DOID:0050730",
        "name": "breast cancer",
    }


@pytest.mark.parametrize(
    ("fixture_key", "builder", "expected_code"),
    (
        (
            "disease",
            build_disease_annotation_export_payload,
            "alliance.disease.export.payload_malformed",
        ),
        (
            "phenotype",
            build_phenotype_annotation_export_payload,
            "alliance.phenotype.export.payload_malformed",
        ),
    ),
)
def test_export_blocks_malformed_candidate_payload_with_object_details(
    fixture_key,
    builder,
    expected_code: str,
):
    candidate = deepcopy(_fixtures()[fixture_key]["candidate"])
    candidate["payload"] = "not-a-mapping"

    payload = builder(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "blocked"
    assert payload["adapter_blockers"][0]["field_path"] == "payload"
    assert payload["adapter_blockers"][0]["code"] == expected_code
    assert payload["adapter_blockers"][0]["details"] == {
        "observed_payload_type": "str"
    }


@pytest.mark.parametrize(
    ("export_adapter", "target_key", "submit_adapter", "payload_key"),
    (
        (
            DiseaseAnnotationExportAdapter(),
            DISEASE_EXPORT_TARGET_ID,
            DiseaseAnnotationSubmissionBlockerAdapter(),
            "disease",
        ),
        (
            PhenotypeAnnotationExportAdapter(),
            PHENOTYPE_EXPORT_TARGET_ID,
            PhenotypeAnnotationSubmissionBlockerAdapter(),
            "phenotype",
        ),
    ),
)
def test_submission_adapters_return_explicit_non_writing_blockers(
    export_adapter,
    target_key: str,
    submit_adapter,
    payload_key: str,
):
    candidate = _fixtures()[payload_key]["candidate"]
    submission_payload = export_adapter.build_submission_payload(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=target_key,
        payload_context=_payload_context(candidate),
    )

    result = submit_adapter.submit(
        payload=submission_payload,
        idempotency_key="test-submit",
    )

    assert result.status is CurationSubmissionStatus.MANUAL_REVIEW_REQUIRED
    assert result.external_reference is None
    assert result.submission_state["write_behavior"]["status"] == "blocked"
    assert result.submission_state["candidate_ids"] == [candidate["candidate_id"]]
    assert result.target_result_history[0]["status"] == "blocked"


def test_disease_export_blocks_an_emptied_evidence_code_list():
    """W2-B1: a curator who removed every evidence code gets a curator-facing blocker."""

    candidate = deepcopy(_fixtures()["disease"]["candidate"])
    candidate["payload"]["evidence_code_curies"] = []

    payload = build_disease_annotation_export_payload(domain_envelope_candidates=[candidate])

    assert payload["payload_status"] == "blocked"
    assert [(blocker["code"], blocker["field_path"]) for blocker in payload["adapter_blockers"]] == [
        ("alliance.disease.export.required_context_missing", "evidence_code_curies"),
    ]


def test_topic_tag_exports_resolve_evidence_within_each_accepted_envelope():
    adapter = build_default_export_adapter_registry().require("topic_entity_tag")
    candidates, envelopes, expected_rows = [], [], []
    for number in (1, 2):
        tag_id = f"tag-{number}"
        record = {
            "evidence_record_id": "shared-id",
            "verified_quote": f'α\t"quote"\n{number}',
            "page": number,
        }
        fields = {
            "topic": "ATP:0000041",
            "mod_abbreviation": "WB",
            "negated": False,
            "rationale": f"Reason {number}",
            "note": f"Curator note {number}",
        }
        obj = {"payload": fields, "evidence_record_ids": ["shared-id"]}
        envelopes.append(
            {
                "envelope_id": tag_id,
                "extracted_objects": [obj],
                "metadata": {
                    "evidence_records": [
                        {
                            "evidence_record_id": "unused",
                            "verified_quote": "unselected",
                        },
                        record,
                    ]
                },
            }
        )
        candidates.append(
            {
                "candidate_id": tag_id,
                "envelope_id": tag_id,
                "payload": fields,
                "object": obj,
            }
        )
        expected_rows.append(
            [
                "ATP:0000041",
                "WB",
                "false",
                fields["note"],
                fields["rationale"],
                [record],
            ]
        )

    context = {
        "session_id": "session-1",
        "candidate_count": 2,
        "candidate_ids": ["tag-1", "tag-2"],
        "domain_envelopes": envelopes,
        "domain_envelope_candidates": candidates,
    }

    def export():
        return adapter.build_submission_payload(
            mode=SubmissionMode.EXPORT,
            target_key="topic_entity_tag_tsv",
            payload_context=context,
        )

    tsv = export()
    assert tsv.filename == "topic_entity_tag-session-1.tsv"
    assert tsv.content_type == "text/tab-separated-values"
    header, *rows = csv.reader(io.StringIO(tsv.payload_text), dialect="excel-tab")
    assert header == ["topic", "mod", "negated", "note", "rationale", "evidence"]
    assert [[*row[:-1], json.loads(row[-1])] for row in rows] == expected_rows

    bundle = adapter.build_submission_payload(
        mode=SubmissionMode.EXPORT,
        target_key=DEFAULT_JSON_BUNDLE_TARGET_KEY,
        payload_context=context,
    )
    assert bundle.payload_text is not None
    assert "unselected" not in bundle.payload_text
    assert isinstance(bundle.payload_json, dict)
    for envelope, candidate, expected in zip(
        bundle.payload_json["domain_envelopes"],
        bundle.payload_json["domain_envelope_candidates"],
        expected_rows,
        strict=True,
    ):
        assert envelope["metadata"]["evidence_records"] == expected[-1]
        assert (
            envelope["extracted_objects"][0]["metadata_refs"]
            == candidate["object"]["metadata_refs"]
        )
        assert (
            candidate["object"]["metadata_refs"][0]["metadata_path"]
            == "evidence_records[0]"
        )

    envelopes[1]["metadata"]["evidence_records"].clear()
    with pytest.raises(ValueError, match="missing"):
        export()


def test_topic_tag_direct_submit_payload_strips_non_abc_fields_and_blank_notes():
    adapter = build_default_export_adapter_registry().require(TOPIC_ENTITY_TAG_ADAPTER_KEY)
    context = {
        "session_id": "session-1",
        "document": {
            "document_id": "doc-1",
            "title": "Expression study",
            "reference_curie": "AGRKB:101000000055784",
        },
        "candidate_count": 1,
        "candidate_ids": ["tag-1"],
        "domain_envelopes": [],
        "domain_envelope_candidates": [
            {
                "candidate_id": "tag-1",
                "envelope_id": "env-1",
                "payload": {
                    "topic": "ATP:0000041",
                    "topic_name": "gene expression in wild type",
                    "mod_abbreviation": "WB",
                    "negated": False,
                    "note": "   ",
                    "rationale": "Internal agent rationale",
                    "data_context": "should-not-pass",
                    "created_by": "should-not-pass",
                    "updated_by": "should-not-pass",
                    "confidence_level": "high",
                    "confidence_score": 0.99,
                },
                "object": {},
            }
        ],
    }

    payload = adapter.build_submission_payload(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
        payload_context=context,
    )

    assert payload.mode == SubmissionMode.DIRECT_SUBMIT
    assert payload.target_key == TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY
    assert payload.payload_json == {
        "schema_version": 1,
        "bundle_type": TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
        "adapter_key": TOPIC_ENTITY_TAG_ADAPTER_KEY,
        "target_key": TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
        "session_id": "session-1",
        "reference_curie": "AGRKB:101000000055784",
        "tags": [
            {
                "topic": "ATP:0000041",
                "mod_abbreviation": "WB",
                "negated": False,
            }
        ],
    }
