"""Unit tests for provider-neutral domain-envelope review-row materialization."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest

from src.lib.domain_packs.input_selectors import build_domain_validation_request
from src.lib.domain_packs.loader import (
    load_domain_fixture_pack,
    load_domain_pack_metadata,
)
from src.lib.domain_packs.materialization import (
    REVIEW_ROW_PROJECTION_TYPE,
    DomainEnvelopeMaterializationError,
    DomainPackMetadataReviewRowMaterializer,
    ValidatorResultMaterializationInput,
    _materialized_field_path,
    _set_payload_value,
    materialize_validator_results_into_envelope,
    project_validation_summary_projections,
)
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.validation_registry import (
    DomainPackValidationRegistry,
    ValidationBindingState,
)
from src.schemas.domain_envelope import (
    CuratableObjectEnvelope,
    CuratableObjectStatus,
    DefinitionState,
    DomainEnvelope,
    DomainEnvelopeStatus,
    FieldRef,
    ObjectRef,
    ValidationFinding,
    ValidationFindingSeverity,
    ValidationFindingStatus,
)
from src.schemas.domain_validator import DomainValidatorResultBase
from src.schemas.domain_pack_metadata import (
    DomainPackFieldDefinition,
    DomainPackFieldType,
    DomainPackMetadata,
    DomainPackObjectDefinition,
)


pytestmark = pytest.mark.provider_agnostic_domain_pack

PROVIDER_AGNOSTIC_PACK_PATH = (
    Path(__file__).resolve().parents[3]
    / "fixtures"
    / "domain_packs"
    / "provider_agnostic"
    / "museum.catalog"
)


def _metadata() -> DomainPackMetadata:
    return DomainPackMetadata(
        pack_id="fixture.pack",
        display_name="Fixture Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [],
                "under_development": [
                    {
                        "binding_id": "fixture.gene_symbol_lookup",
                        "display_name": "Gene symbol lookup",
                        "state_explanation": "Package-scoped lookup dispatch is pending.",
                        "applies_to": {
                            "domain_pack_id": "fixture.pack",
                            "object_types": ["GeneAssertion"],
                            "field_paths": ["gene.symbol"],
                        },
                    }
                ],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneAssertion",
                display_name="Gene assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "workspace_display": {
                        "primary_label_field": "gene.symbol",
                        "secondary_label_field": "condition.label",
                        "summary_fields": [
                            "gene.symbol",
                            "condition.label",
                            "evidence[0].quote",
                        ],
                    },
                    "provider_refs": {"schema": "fixture"},
                },
                fields=[
                    DomainPackFieldDefinition(
                        field_path="gene.symbol",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Gene symbol",
                        metadata={"provider_refs": {"slot": "gene_symbol"}},
                    ),
                    DomainPackFieldDefinition(
                        field_path="condition.label",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Condition",
                    ),
                    DomainPackFieldDefinition(
                        field_path="evidence[0].quote",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Evidence quote",
                    ),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="EvidenceQuote",
                display_name="Evidence quote",
                metadata={"object_role": "metadata_only"},
            ),
        ],
    )


def _validator_metadata() -> DomainPackMetadata:
    return DomainPackMetadata(
        pack_id="fixture.validator",
        display_name="Fixture Validator Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.allele_lookup",
                        "display_name": "Allele lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "allele_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.validator",
                            "object_types": ["AlleleMention"],
                            "field_paths": ["mention.text"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "mention.text",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "allele.primary_external_id",
                            "symbol": "allele.allele_symbol",
                            "taxon": "allele.taxon",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="AlleleMention",
                display_name="Allele mention",
                metadata={"object_role": "metadata_only"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention.text",
                        field_type=DomainPackFieldType.STRING,
                    )
                ],
            ),
            DomainPackObjectDefinition(
                object_type="Allele",
                display_name="Allele",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="allele_symbol",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="taxon",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                ],
            ),
            DomainPackObjectDefinition(
                object_type="AlleleCandidate",
                display_name="Allele candidate",
                metadata={"object_role": "metadata_only"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    )
                ],
            ),
        ],
    )


def _validator_envelope() -> DomainEnvelope:
    return DomainEnvelope(
        envelope_id="validator-env",
        domain_pack_id="fixture.validator",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="AlleleMention",
                object_id="allele-mention-1",
                payload={"mention": {"text": "crb 11A22"}},
            )
        ],
    )


def _validator_item(
    metadata: DomainPackMetadata,
    envelope: DomainEnvelope,
    *,
    status: Literal["resolved", "unresolved"] = "resolved",
    resolved_values: dict | None = None,
    resolved_objects: list[dict] | None = None,
    missing_expected_fields: list[str] | None = None,
    candidates: list[dict] | None = None,
    lookup_outcome: str = "success",
) -> ValidatorResultMaterializationInput:
    registry = DomainPackValidationRegistry.from_domain_pack(
        LoadedDomainPack(
            pack_id=metadata.pack_id,
            display_name=metadata.display_name,
            version=metadata.version,
            pack_path=Path("."),
            metadata_path=Path("."),
            metadata=metadata,
        )
    )
    match = registry.match_bindings(
        envelope,
        states=[ValidationBindingState.ACTIVE],
    )[0]
    selector_result = build_domain_validation_request(match)
    assert selector_result.request is not None
    request = selector_result.request
    values = resolved_values if resolved_values is not None else {
        "curie": "DEMO:Allele0001817",
        "symbol": "crb<sup>11A22</sup>",
        "taxon": "NCBITaxon:7227",
    }
    objects = resolved_objects if resolved_objects is not None else [
        {
            "object_type": "Allele",
            "canonical_id": values.get("curie"),
            "payload": {
                "primary_external_id": values.get("curie"),
                "allele_symbol": values.get("symbol"),
                "taxon": values.get("taxon"),
                "ignored_provider_extra": "not materialized",
            },
        }
    ]
    result = DomainValidatorResultBase.model_validate(
        {
            "status": status,
            "request_id": request.request_id,
            "validator_binding_id": request.validator_binding_id,
            "validator_agent": request.validator_agent,
            "target": request.target,
            "resolved_values": values if status == "resolved" else {},
            "resolved_objects": objects if status == "resolved" else [],
            "missing_expected_fields": missing_expected_fields or [],
            "candidates": candidates or [],
            "lookup_attempts": [
                {
                    "provider": "fixture_lookup",
                    "method": "exact_symbol",
                    "query": {"mention": request.selected_inputs["mention"]},
                    "result_count": 1 if lookup_outcome == "success" else 2,
                    "outcome": lookup_outcome,
                }
            ],
            "curator_message": None,
            "explanation": "Fixture validator decision.",
        }
    )
    from tests.validation_history_unit_support import result_with_history_receipt
    result_with_history_receipt(result)
    return ValidatorResultMaterializationInput(
        match=match,
        request=request,
        result=result,
    )


@pytest.mark.parametrize("finding_status", [ValidationFindingStatus.OPEN, ValidationFindingStatus.RESOLVED, ValidationFindingStatus.WAIVED])
def test_materialization_retains_open_review_status(finding_status):
    metadata = _metadata()
    envelope = DomainEnvelope(
        envelope_id="mixed-checks", domain_pack_id=metadata.pack_id,
        extracted_objects=[CuratableObjectEnvelope(
            object_type="Gene", pending_ref_id="g1", status=CuratableObjectStatus.VALIDATED,
            payload={"symbol": "example"},
        )],
        validation_findings=[ValidationFinding(
            code="reference_lookup", message="Reference check", status=finding_status,
            severity=ValidationFindingSeverity.WARNING,
            field_ref=FieldRef(object_ref=ObjectRef(object_type="Gene", pending_ref_id="g1"), field_path="symbol"),
        )],
    )
    result = materialize_validator_results_into_envelope(envelope, metadata, [])
    expected = CuratableObjectStatus.NEEDS_REVIEW if finding_status is ValidationFindingStatus.OPEN else CuratableObjectStatus.VALIDATED
    assert result.envelope.extracted_objects[0].status is expected
    assert envelope.extracted_objects[0].status is CuratableObjectStatus.VALIDATED
    assert result.envelope.validation_findings == envelope.validation_findings
    from src.lib.domain_packs.validation_findings import append_validation_findings_to_envelope
    before_selector = envelope.model_copy(update={"validation_findings": []})
    after_selector, _ = append_validation_findings_to_envelope(before_selector, envelope.validation_findings)
    assert after_selector.extracted_objects[0].status is expected


def test_metadata_materializer_regenerates_review_rows_from_envelope_objects():
    envelope = DomainEnvelope(
        envelope_id="env-1",
        domain_pack_id="fixture.pack",
        domain_pack_version="0.1.0",
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                object_id="gene-1",
                status=CuratableObjectStatus.PENDING,
                payload={
                    "gene": {"symbol": "abc-1"},
                    "condition": {"label": "Condition A"},
                    "evidence": [{"quote": "abc-1 was observed."}],
                },
            ),
            CuratableObjectEnvelope(
                object_type="EvidenceQuote",
                object_id="quote-1",
                payload={"quote": "supporting metadata"},
            ),
        ],
        validation_findings=[
            ValidationFinding(
                severity=ValidationFindingSeverity.WARNING,
                message="Review symbol case.",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="gene-1"),
                    field_path="gene.symbol",
                ),
            )
        ],
    )

    rows = DomainPackMetadataReviewRowMaterializer(_metadata()).materialize(
        envelope,
        envelope_revision=3,
    )

    assert len(rows) == 1
    row = rows[0]
    assert row.envelope_id == "env-1"
    assert row.object_id == "gene-1"
    assert row.envelope_revision == 3
    assert row.object_type == "GeneAssertion"
    assert row.object_role == "curatable_unit"
    assert row.status == "pending"
    assert row.validation_state == "warning"
    assert row.projection_type == REVIEW_ROW_PROJECTION_TYPE
    assert row.projection_key == "gene-1"
    assert row.display_label == "abc-1"
    assert row.secondary_label == "Condition A"
    assert [field.field_path for field in row.summary_fields] == [
        "gene.symbol",
        "condition.label",
        "evidence[0].quote",
    ]
    assert row.summary_fields[0].metadata["provider_refs"]["slot"] == "gene_symbol"
    assert row.summary_fields[0].metadata["unavailable_validator_capabilities"] == [
        {
            "validator_binding_id": "fixture.gene_symbol_lookup",
            "state": "under_development",
            "label": "Gene symbol lookup",
            "state_explanation": "Package-scoped lookup dispatch is pending.",
            "scope": "field",
            "affected_fields": ["gene.symbol"],
            "object_type": "GeneAssertion",
        }
    ]
    assert row.metadata["semantic_source"] == "domain_envelope.extracted_objects"
    assert row.metadata["payload_path"] == "extracted_objects[0].payload"
    assert row.metadata["evidence_record_ids"] == []
    assert row.metadata["metadata_refs"] == []
    assert row.metadata["unavailable_validator_capabilities"] == (
        row.summary_fields[0].metadata["unavailable_validator_capabilities"]
    )


def test_metadata_materializer_projects_provider_agnostic_fixture_pack_objects():
    metadata = load_domain_pack_metadata(PROVIDER_AGNOSTIC_PACK_PATH / "domain_pack.yaml")
    fixture_pack = load_domain_fixture_pack(
        PROVIDER_AGNOSTIC_PACK_PATH / "fixtures" / "smoke.yaml"
    )
    envelope = fixture_pack.fixtures[0].envelope

    rows = DomainPackMetadataReviewRowMaterializer(metadata).materialize(
        envelope,
        envelope_revision=1,
    )

    assert [row.object_id for row in rows] == ["artifact-1", "action-1"]
    assert [row.object_type for row in rows] == [
        "MuseumArtifact",
        "ConservationAction",
    ]
    assert {row.domain_pack_id for row in rows} == {"museum.catalog"}
    assert {row.schema_provider for row in rows} == {"json-schema"}
    assert rows[0].schema_ref["schema_id"] == "artifact.schema.json"
    assert rows[0].metadata["payload_path"] == "extracted_objects[0].payload"
    assert [field.field_path for field in rows[0].summary_fields] == [
        "artifact.accession_id",
        "artifact.title",
        "condition.status",
    ]
    workspace_fields = rows[0].metadata["workspace_fields"]
    assert [field["field_path"] for field in workspace_fields] == [
        "artifact.accession_id",
        "artifact.title",
        "condition.status",
        "curator_review.status",
        "curator_review.measurements",
        "related_artifacts[0].accession_id",
    ]
    assert workspace_fields[0]["metadata"]["workspace_group"] == {
        "id": "artifact_identity",
        "label": "Artifact identity",
        "order": 0,
        "field_order": 0,
    }
    assert workspace_fields[0]["metadata"]["required"] is True
    assert workspace_fields[0]["metadata"]["read_only"] is False


def test_workspace_display_group_requires_explicit_label():
    metadata = DomainPackMetadata(
        pack_id="fixture.pack",
        display_name="Fixture Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneAssertion",
                display_name="Gene assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "workspace_display": {
                        "groups": [
                            {
                                "id": "subject",
                                "fields": ["gene.symbol"],
                            }
                        ]
                    },
                },
                fields=[
                    DomainPackFieldDefinition(
                        field_path="gene.symbol",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Gene symbol",
                    )
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="env-review-1",
        domain_pack_id="fixture.pack",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                pending_ref_id="object-1",
                payload={"gene": {"symbol": "ABC-1"}},
            )
        ],
    )

    with pytest.raises(
        DomainEnvelopeMaterializationError,
        match=r"workspace_display\.groups\[0\]\.label",
    ):
        DomainPackMetadataReviewRowMaterializer(metadata).materialize(
            envelope,
            envelope_revision=1,
        )


def test_workspace_display_group_requires_object_entry():
    metadata = DomainPackMetadata(
        pack_id="fixture.pack",
        display_name="Fixture Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneAssertion",
                display_name="Gene assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "workspace_display": {
                        "groups": ["subject"],
                    },
                },
                fields=[
                    DomainPackFieldDefinition(
                        field_path="gene.symbol",
                        field_type=DomainPackFieldType.STRING,
                        display_name="Gene symbol",
                    )
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="env-review-1",
        domain_pack_id="fixture.pack",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                pending_ref_id="object-1",
                payload={"gene": {"symbol": "ABC-1"}},
            )
        ],
    )

    with pytest.raises(
        DomainEnvelopeMaterializationError,
        match=r"workspace_display\.groups\[0\] must be an object",
    ):
        DomainPackMetadataReviewRowMaterializer(metadata).materialize(
            envelope,
            envelope_revision=1,
        )


def test_workspace_field_without_definition_and_missing_value_uses_any_field_type():
    metadata = DomainPackMetadata(
        pack_id="fixture.pack",
        display_name="Fixture Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneAssertion",
                display_name="Gene assertion",
                metadata={
                    "object_role": "curatable_unit",
                    "workspace_display": {
                        "groups": [
                            {
                                "id": "subject",
                                "label": "Subject",
                                "fields": ["gene.missing"],
                            }
                        ]
                    },
                },
                fields=[],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="env-review-1",
        domain_pack_id="fixture.pack",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneAssertion",
                pending_ref_id="object-1",
                payload={"gene": {"symbol": "ABC-1"}},
            )
        ],
    )

    rows = DomainPackMetadataReviewRowMaterializer(metadata).materialize(
        envelope,
        envelope_revision=1,
    )

    workspace_fields = rows[0].metadata["workspace_fields"]
    assert workspace_fields[0]["field_path"] == "gene.missing"
    assert workspace_fields[0]["value"] is None
    assert workspace_fields[0]["field_type"] == "any"


def test_validator_result_materialization_creates_reference_object_and_finding():
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(metadata, envelope)
    item.result.lookup_attempts[0].coverage = {
        "discovered_count": 31, "returned_count": 20,
        "discovery_capped": False, "display_capped": True, "database_total": None,
    }

    # Canonical originals must survive beyond every former finding-preview cap.
    item.result.explanation = "β original 😀 " * 1000
    item.result.lookup_attempts[0].query = {
        f"key-{index}": ["exact " + str(n) for n in range(30)] for index in range(60)
    }

    result = materialize_validator_results_into_envelope(
        envelope,
        metadata,
        [item],
        source_envelope_revision=7,
    )

    originals = result.envelope.validator_results
    assert len(originals) == 1
    original_ref, original = next(iter(originals.items()))
    assert original["history_ref"] == item.result._history_ref
    assert original["result"]["status"] == item.result.status
    assert "request" not in original
    assert original["source_envelope_revision"] == 7
    reloaded = DomainEnvelope.model_validate_json(result.envelope.model_dump_json())
    assert reloaded.validator_results == originals
    assert all(f.details["validation_result_ref"] == original_ref for f in result.appended_findings)

    assert len(result.materialized_objects) == 1
    reference = result.materialized_objects[0]
    assert reference.object_type == "Allele"
    assert reference.status is CuratableObjectStatus.VALIDATED
    assert reference.payload == {
        "primary_external_id": "DEMO:Allele0001817",
        "allele_symbol": "crb<sup>11A22</sup>",
        "taxon": "NCBITaxon:7227",
    }
    assert reference.metadata["object_role"] == "validated_reference"
    assert reference.metadata["validator_materialization"] == {
        "source": "domain_validator_result",
        "request_id": item.request.request_id,
        "validator_binding_id": "fixture.allele_lookup",
        "validator_agent": {
            "package_id": "fixture.validators",
            "agent_id": "allele_validator",
        },
        "canonical_id": "DEMO:Allele0001817",
        "source_envelope_revision": 7,
    }
    assert result.envelope.extracted_objects[0].object_refs == [reference.to_object_ref()]

    finding = result.appended_findings[0]
    assert finding.status is ValidationFindingStatus.RESOLVED
    assert finding.code == "domain_pack.validator_resolved"
    assert finding.field_ref is not None
    assert finding.field_ref.field_path == "mention.text"
    assert finding.details["validation_request"]["input_selectors"]["mention"] == {
        "source": "payload",
        "path": "mention.text",
        "required": True,
    }
    assert finding.details["validation_result"]["resolved_values"]["curie"] == (
        "DEMO:Allele0001817"
    )
    assert finding.details["lookup_attempts"][0]["lookup_status"] == "success"
    assert finding.details["lookup_attempts"][0]["coverage"] == item.result.lookup_attempts[0].coverage

    summaries = project_validation_summary_projections(
        result.envelope,
        envelope_revision=1,
        object_id=reference.object_id,
    )
    assert {
        summary.field_path: summary.status.value
        for summary in summaries
        if summary.field_path is not None
    } == {
        "primary_external_id": "resolved",
        "allele_symbol": "resolved",
        "taxon": "resolved",
    }
    DomainEnvelope.model_validate(result.envelope.model_dump(mode="json"))


def test_validator_result_materialization_compacts_finding_audit_payloads():
    metadata = _validator_metadata()
    huge_quote = "crb 11A22 supporting evidence. " * 4000
    envelope = _validator_envelope().model_copy(
        update={
            "extracted_objects": [
                CuratableObjectEnvelope(
                    object_type="AlleleMention",
                    object_id="allele-mention-1",
                    payload={
                        "mention": {"text": "crb 11A22"},
                        "evidence_records": [
                            {
                                "evidence_record_id": "evidence-1",
                                "quote": huge_quote,
                            }
                        ],
                    },
                    evidence_record_ids=["evidence-1"],
                )
            ]
        }
    )
    item = _validator_item(
        metadata,
        envelope,
        candidates=[
            {
                "value": "DEMO:Allele0001817",
                "label": "crb 11A22",
                "details": {"raw_provider_payload": huge_quote},
            }
        ],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    finding = result.appended_findings[0]
    assert finding.details["validation_request"]["evidence_count"] == 1
    assert finding.details["validation_request"]["evidence_record_ids"] == [
        "evidence-1"
    ]
    assert "evidence" not in finding.details["validation_request"]
    assert finding.details["candidate_matches"][0]["details"][
        "raw_provider_payload"
    ].endswith("]")
    history_event = result.envelope.history[-1]
    assert "validation_details" not in history_event.details
    assert "validation_detail_keys" in history_event.details
    assert huge_quote not in str(finding.details)
    assert huge_quote not in str(history_event.details)


@pytest.mark.parametrize("prepopulated", [False, True], ids=["patched", "unchanged"])
def test_validator_result_materialization_promotes_builder_after_active_binding_resolves(
    prepopulated: bool,
):
    metadata = DomainPackMetadata(
        pack_id="fixture.target_patch",
        display_name="Fixture Target Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.gene_lookup",
                        "display_name": "Gene lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "gene_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.target_patch",
                            "object_types": ["GeneMention"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "mention",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "primary_external_id",
                            "symbol": "gene_symbol",
                            "taxon": "taxon",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneMention",
                display_name="Gene mention",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="taxon",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="target-patch-env",
        domain_pack_id="fixture.target_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneMention",
                pending_ref_id="gene-mention-1",
                status=CuratableObjectStatus.PENDING,
                definition_state=DefinitionState.IN_DEVELOPMENT,
                payload={
                    "mention": "crumbs",
                    **(
                        {
                            "primary_external_id": "FB:FBgn0259685",
                            "gene_symbol": "crb",
                            "taxon": "NCBITaxon:7227",
                        }
                        if prepopulated
                        else {}
                    ),
                },
            )
        ],
    )
    item = _validator_item(
        metadata,
        envelope,
        resolved_values={
            "curie": "FB:FBgn0259685",
            "symbol": "crb",
            "taxon": "NCBITaxon:7227",
        },
        resolved_objects=[
            {
                "gene_id": "FB:FBgn0259685",
                "symbol": "crb",
                "taxon": "NCBITaxon:7227",
                "species": "Drosophila melanogaster",
                "data_provider": "FB",
            }
        ],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert result.materialized_objects == ()
    patched = result.envelope.extracted_objects[0]
    assert patched.status is CuratableObjectStatus.VALIDATED
    assert patched.definition_state is DefinitionState.STABLE
    assert patched.payload == {
        "mention": "crumbs",
        "primary_external_id": "FB:FBgn0259685",
        "gene_symbol": "crb",
        "taxon": "NCBITaxon:7227",
    }
    patch_event = patched.metadata["validator_resolved_value_materialization"][0]
    assert patch_event["validator_binding_id"] == "fixture.gene_lookup"
    assert patch_event["selected_inputs"] == {"mention": "crumbs"}
    assert patch_event["input_selectors"]["mention"] == {
        "source": "payload",
        "path": "mention",
        "required": True,
    }
    assert patch_event["original_values"] == (
        {
            "primary_external_id": "FB:FBgn0259685",
            "gene_symbol": "crb",
            "taxon": "NCBITaxon:7227",
        }
        if prepopulated
        else {}
    )
    finding = result.appended_findings[0]
    assert finding.status is ValidationFindingStatus.RESOLVED
    assert finding.details["validation_result"]["resolved_values"]["curie"] == (
        "FB:FBgn0259685"
    )

    replay = materialize_validator_results_into_envelope(
        result.envelope, metadata, [item]
    )
    assert len(
        replay.envelope.extracted_objects[0].metadata[
            "validator_resolved_value_materialization"
        ]
    ) == 1


def test_validator_result_materialization_preserves_in_development_definition_state():
    metadata = DomainPackMetadata(
        pack_id="fixture.target_patch",
        display_name="Fixture Target Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.target_patch",
                            "object_types": ["FixtureMention"],
                        },
                        "input_fields": {
                            "mention": {"source": "payload", "path": "mention"}
                        },
                        "expected_result_fields": {"curie": "identifier"},
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="FixtureMention",
                display_name="Fixture mention",
                definition_state=DefinitionState.IN_DEVELOPMENT,
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="identifier",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="target-patch-env",
        domain_pack_id="fixture.target_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="FixtureMention",
                pending_ref_id="fixture-mention-1",
                status=CuratableObjectStatus.PENDING,
                definition_state=DefinitionState.IN_DEVELOPMENT,
                payload={"mention": "example"},
            )
        ],
    )
    item = _validator_item(
        metadata,
        envelope,
        resolved_values={"curie": "FIXTURE:1"},
        resolved_objects=[],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    patched = result.envelope.extracted_objects[0]
    assert patched.status is CuratableObjectStatus.VALIDATED
    assert patched.definition_state is DefinitionState.IN_DEVELOPMENT


def test_validator_result_materialization_projects_expected_result_fields_to_target_fields():
    metadata = DomainPackMetadata(
        pack_id="fixture.target_patch",
        display_name="Fixture Target Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.gene_lookup",
                        "display_name": "Gene lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "gene_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.target_patch",
                            "object_types": ["GeneMention"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "mention",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "primary_external_id",
                            "symbol": "gene_symbol",
                            "taxon": "taxon",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneMention",
                display_name="Gene mention",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="taxon",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="target-patch-env",
        domain_pack_id="fixture.target_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneMention",
                pending_ref_id="gene-mention-1",
                status=CuratableObjectStatus.PENDING,
                payload={"mention": "crumbs"},
            )
        ],
    )
    item = _validator_item(
        metadata,
        envelope,
        resolved_values={
            "curie": "FB:FBgn0259685",
            "symbol": "crb",
            "taxon": "NCBITaxon:7227",
        },
        resolved_objects=[],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    field_findings = []
    field_paths = set()
    for finding in result.appended_findings:
        if finding.field_ref is None:
            continue
        field_findings.append(finding)
        field_paths.add(finding.field_ref.field_path)
    assert field_paths == {
        "primary_external_id",
        "gene_symbol",
        "taxon",
    }
    assert all(
        finding.details["validation_metadata"][
            "generated_from_expected_result_field"
        ]
        for finding in field_findings
    )
    assert {
        finding.details["validation_metadata"]["materialized_result_field"]
        for finding in field_findings
    } == {"curie", "symbol", "taxon"}

    summaries = project_validation_summary_projections(
        result.envelope,
        envelope_revision=1,
        object_id="gene-mention-1",
    )
    field_summaries = {
        summary.field_path: summary.status.value
        for summary in summaries
        if summary.field_path is not None
    }
    assert field_summaries == {
        "primary_external_id": "resolved",
        "gene_symbol": "resolved",
        "taxon": "resolved",
    }


def test_validator_result_materialization_warns_for_unmapped_expected_result_fields():
    metadata = DomainPackMetadata(
        pack_id="fixture.target_patch",
        display_name="Fixture Target Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.gene_lookup",
                        "display_name": "Gene lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "gene_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.target_patch",
                            "object_types": ["GeneMention"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "mention",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "primary_external_id",
                            "symbol": "gene_symbol",
                            "provider_status": "provider.status",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneMention",
                display_name="Gene mention",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="target-patch-env",
        domain_pack_id="fixture.target_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneMention",
                pending_ref_id="gene-mention-1",
                status=CuratableObjectStatus.PENDING,
                payload={"mention": "crumbs"},
            )
        ],
    )
    item = _validator_item(
        metadata,
        envelope,
        resolved_values={
            "curie": "FB:FBgn0259685",
            "symbol": "crb",
            "provider_status": "active",
        },
        resolved_objects=[],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert result.envelope.extracted_objects[0].payload == {
        "mention": "crumbs",
        "primary_external_id": "FB:FBgn0259685",
        "gene_symbol": "crb",
    }
    warning = next(
        finding
        for finding in result.appended_findings
        if finding.code == "domain_pack.validator_expected_field_unmapped"
    )
    assert warning.status is ValidationFindingStatus.OPEN
    assert warning.severity is ValidationFindingSeverity.WARNING
    assert warning.object_ref is not None
    assert warning.object_ref.pending_ref_id == "gene-mention-1"
    assert warning.details["failure_classification"] == (
        "unmapped_expected_result_field"
    )
    assert warning.details["validation_metadata"]["unmapped_expected_result_fields"] == [
        {"result_field": "provider_status", "field_path": "provider.status"}
    ]


def test_validator_result_materialization_propagates_materializes_to_field_paths():
    """A resolved value also lands on the field's declared ``materializes_to_field_paths``.

    Mirrors the gene-expression case where the resolved subject gene must propagate to
    ``entity_assayed`` so the LinkML "entity_assayed must match subject" contract sees a match.
    The mirror targets are declared metadata, so the materializer stays domain-agnostic.
    """
    metadata = DomainPackMetadata(
        pack_id="fixture.mirror_patch",
        display_name="Fixture Mirror Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.subject_lookup",
                        "display_name": "Subject lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "gene_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.mirror_patch",
                            "object_types": ["Annotation"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "mention",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "subject.primary_external_id",
                            "symbol": "subject.gene_symbol",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="Annotation",
                display_name="Annotation",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="mention",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="subject.primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                        metadata={
                            "materializes_to_field_paths": [
                                "experiment.entity_assayed.primary_external_id",
                            ],
                        },
                    ),
                    DomainPackFieldDefinition(
                        field_path="subject.gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                        metadata={
                            "materializes_to_field_paths": [
                                "experiment.entity_assayed.gene_symbol",
                            ],
                        },
                    ),
                    DomainPackFieldDefinition(
                        field_path="experiment.entity_assayed.primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="experiment.entity_assayed.gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="mirror-patch-env",
        domain_pack_id="fixture.mirror_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="Annotation",
                pending_ref_id="annotation-1",
                status=CuratableObjectStatus.PENDING,
                payload={
                    "mention": "pef-1",
                    "experiment": {
                        "entity_assayed": {
                            "primary_external_id": "UNRESOLVED:pef-1",
                            "gene_symbol": "STALE",
                        }
                    },
                },
            )
        ],
    )
    item = _validator_item(
        metadata,
        envelope,
        resolved_values={
            "curie": "WB:WBGene00003969",
            "symbol": "pef-1",
        },
        resolved_objects=[
            {
                "gene_id": "WB:WBGene00003969",
                "symbol": "pef-1",
            }
        ],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    patched = result.envelope.extracted_objects[0]
    assert patched.payload["subject"]["primary_external_id"] == "WB:WBGene00003969"
    assert patched.payload["subject"]["gene_symbol"] == "pef-1"
    # The declared materializes_to mirrors must receive the same resolved values so the
    # entity_assayed-must-match-subject contract sees a match instead of the stale values.
    entity_assayed = patched.payload["experiment"]["entity_assayed"]
    assert entity_assayed["primary_external_id"] == "WB:WBGene00003969"
    assert entity_assayed["gene_symbol"] == "pef-1"
    summaries = project_validation_summary_projections(
        result.envelope,
        envelope_revision=1,
        object_id="annotation-1",
    )
    assert {
        summary.field_path: summary.status.value
        for summary in summaries
        if summary.field_path is not None
    } == {
        "subject.primary_external_id": "resolved",
        "subject.gene_symbol": "resolved",
        "experiment.entity_assayed.primary_external_id": "resolved",
        "experiment.entity_assayed.gene_symbol": "resolved",
    }


def test_validator_result_materialization_merges_multiple_target_payload_patches():
    # Plain fields (no resolvable value around them) merge partial patches.
    metadata = DomainPackMetadata(
        pack_id="fixture.target_patch",
        display_name="Fixture Target Patch Pack",
        version="0.1.0",
        metadata_api_version="1.0.0",
        metadata={
            "validator_bindings": {
                "active": [
                    {
                        "binding_id": "fixture.gene_lookup",
                        "display_name": "Gene lookup",
                        "validator_agent": {
                            "package_id": "fixture.validators",
                            "agent_id": "gene_validator",
                        },
                        "applies_to": {
                            "domain_pack_id": "fixture.target_patch",
                            "object_types": ["GeneMention"],
                        },
                        "input_fields": {
                            "mention": {
                                "source": "payload",
                                "path": "paper_text",
                            }
                        },
                        "expected_result_fields": {
                            "curie": "primary_external_id",
                            "symbol": "gene_symbol",
                            "taxon": "taxon",
                        },
                    }
                ],
                "under_development": [],
            }
        },
        object_definitions=[
            DomainPackObjectDefinition(
                object_type="GeneMention",
                display_name="Gene mention",
                metadata={"object_role": "validated_reference"},
                fields=[
                    DomainPackFieldDefinition(
                        field_path="paper_text",
                        field_type=DomainPackFieldType.STRING,
                        required=True,
                    ),
                    DomainPackFieldDefinition(
                        field_path="primary_external_id",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="gene_symbol",
                        field_type=DomainPackFieldType.STRING,
                    ),
                    DomainPackFieldDefinition(
                        field_path="taxon",
                        field_type=DomainPackFieldType.STRING,
                    ),
                ],
            )
        ],
    )
    envelope = DomainEnvelope(
        envelope_id="target-patch-env",
        domain_pack_id="fixture.target_patch",
        extracted_objects=[
            CuratableObjectEnvelope(
                object_type="GeneMention",
                pending_ref_id="gene-mention-1",
                status=CuratableObjectStatus.PENDING,
                payload={"paper_text": "crumbs"},
            )
        ],
    )
    first_item = _validator_item(
        metadata,
        envelope,
        resolved_values={"curie": "FB:FBgn0259685"},
        resolved_objects=[],
    )
    second_item = _validator_item(
        metadata,
        envelope,
        resolved_values={"symbol": "crb", "taxon": "NCBITaxon:7227"},
        resolved_objects=[],
    )

    result = materialize_validator_results_into_envelope(
        envelope,
        metadata,
        [first_item, second_item],
    )

    assert result.envelope.extracted_objects[0].payload == {
        "paper_text": "crumbs",
        "primary_external_id": "FB:FBgn0259685",
        "gene_symbol": "crb",
        "taxon": "NCBITaxon:7227",
    }
    assert len(
        result.envelope.extracted_objects[0].metadata["validator_resolved_value_materialization"]
    ) == 2


def test_validator_result_materialization_is_deterministic_for_existing_reference():
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(metadata, envelope)

    first_result = materialize_validator_results_into_envelope(
        envelope,
        metadata,
        [item],
        source_envelope_revision=7,
    )
    second_result = materialize_validator_results_into_envelope(
        first_result.envelope,
        metadata,
        [item],
        source_envelope_revision=7,
    )

    first_reference = first_result.materialized_objects[0]
    assert second_result.materialized_objects == ()
    assert [
        domain_object.object_id
        for domain_object in second_result.envelope.extracted_objects
        if domain_object.object_type == "Allele"
    ] == [first_reference.object_id]
    assert second_result.appended_findings == ()


@pytest.mark.parametrize(("lookup_outcome", "classification"), [
    # The lookup outcome says why the fields are missing; it decides.
    ("not_found", "not_found"),
    # Lookups that found something the validator rejected, filling nothing.
    ("success", "rejected_candidates"),
])
def test_unresolved_validator_result_materializes_missing_field_finding(lookup_outcome, classification):
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    envelope = envelope.model_copy(
        update={
            "extracted_objects": [
                envelope.extracted_objects[0].model_copy(
                    update={"definition_state": DefinitionState.IN_DEVELOPMENT}
                )
            ]
        }
    )
    item = _validator_item(
        metadata,
        envelope,
        status="unresolved",
        missing_expected_fields=["curie", "symbol"],
        lookup_outcome=lookup_outcome,
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert result.materialized_objects == ()
    assert (
        result.envelope.extracted_objects[0].definition_state
        is DefinitionState.IN_DEVELOPMENT
    )
    finding = result.appended_findings[0]
    assert finding.status is ValidationFindingStatus.OPEN
    assert finding.code == "domain_pack.validator_unresolved"
    assert finding.details["failure_classification"] == classification
    assert finding.details["missing_expected_fields"] == ["curie", "symbol"]
    assert finding.details["lookup_attempts"][0]["lookup_status"] == (
        "not_found" if lookup_outcome == "not_found" else "success"
    )


def test_errored_validator_result_materializes_validator_error_finding():
    """A validator that could not RUN its lookup yields a distinct validator_error finding.

    This is the non-fatal path: outcome 'error' (e.g. a flaky validator tool call) must surface as
    a separate, more prominent finding the curator reviews, not as validator_unresolved and not as a
    raised exception that loses the extraction.
    """
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(
        metadata,
        envelope,
        status="unresolved",
        missing_expected_fields=["curie", "symbol"],
        lookup_outcome="error",
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert result.materialized_objects == ()
    finding = result.appended_findings[0]
    assert finding.code == "domain_pack.validator_error"
    assert finding.status is ValidationFindingStatus.OPEN
    assert finding.severity in (
        ValidationFindingSeverity.ERROR,
        ValidationFindingSeverity.BLOCKER,
    )


def test_ambiguous_validator_result_preserves_candidate_diagnostics():
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(
        metadata,
        envelope,
        status="unresolved",
        candidates=[
            {
                "value": "DEMO:Allele0001817",
                "label": "crb<sup>11A22</sup>",
                "object_type": "Allele",
                "score": 0.71,
            },
            {
                "value": "DEMO:Allele9999999",
                "label": "crb-like",
                "object_type": "Allele",
                "score": 0.62,
            },
        ],
        lookup_outcome="ambiguous",
    )
    # Returned rows and retained candidates are different quantities.
    item.result.lookup_attempts[0].result_count = 26

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    finding = result.appended_findings[0]
    assert finding.details["failure_classification"] == "ambiguous"
    assert [candidate["value"] for candidate in finding.details["candidate_matches"]] == [
        "DEMO:Allele0001817",
        "DEMO:Allele9999999",
    ]
    assert finding.details["lookup_attempts"][0]["candidate_count"] == 26


def test_invalid_resolved_object_materializes_open_finding_without_reference():
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(
        metadata,
        envelope,
        resolved_objects=[
            {
                "object_type": "AlleleCandidate",
                "canonical_id": "DEMO:Allele0001817",
                "payload": {"primary_external_id": "DEMO:Allele0001817"},
            }
        ],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert result.materialized_objects == ()
    assert len(result.envelope.extracted_objects) == 1
    finding = result.appended_findings[0]
    assert finding.status is ValidationFindingStatus.OPEN
    assert finding.code == "domain_pack.validator_materialization_invalid"
    assert finding.details["failure_classification"] == "invalid_materialization_input"
    assert "not a validated_reference" in finding.details["materialization_error"]


def test_qualified_resolved_values_materialize_when_resolved_object_is_diagnostic():
    """Qualified scalar results materialize independently of diagnostic objects.

    A scalar validator binding can resolve values into resolved_values while reporting
    the raw lookup hit in resolved_objects as *diagnostic context only* -- a shape like
    ``{object_type, resolved_id, provider_data, projection_type}`` with no
    ``canonical_id``/``payload``. When the binding's qualified paths unambiguously
    name a validated-reference type, the materializer uses resolved_values rather
    than requiring that internal wrapper from the validator.
    """
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(
        metadata,
        envelope,
        resolved_objects=[
            {
                "source": {"method": "search_genes", "tool_name": "agr_curation_query"},
                "provider": "alliance_curation_db",
                "object_type": "Gene",
                "resolved_id": "WB:WBGene00001675",
                "provider_data": {
                    "curie": "WB:WBGene00001675",
                    "symbol": "gpa-13",
                    "name": "G Protein, Alpha subunit 13",
                },
                "projection_key": "WB:WBGene00001675",
                "projection_type": "gene_reference",
                "projection_status": "resolved",
            }
        ],
    )

    result = materialize_validator_results_into_envelope(envelope, metadata, [item])

    assert len(result.materialized_objects) == 1
    assert result.materialized_objects[0].object_type == "Allele"
    assert result.materialized_objects[0].payload == {
        "primary_external_id": "DEMO:Allele0001817",
        "allele_symbol": "crb<sup>11A22</sup>",
        "taxon": "NCBITaxon:7227",
    }
    assert not any(
        finding.code
        in {
            "domain_pack.validator_materialization_invalid",
            "domain_pack.validator_expected_field_unmapped",
        }
        for finding in result.appended_findings
    )


def test_validator_materialization_rejects_invalid_source_revision():
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    item = _validator_item(metadata, envelope)

    with pytest.raises(DomainEnvelopeMaterializationError):
        materialize_validator_results_into_envelope(
            envelope,
            metadata,
            [item],
            source_envelope_revision=0,
        )


def _multivalued_declared_fields() -> dict[str, DomainPackFieldDefinition]:
    return {
        "evidence_code_curies": DomainPackFieldDefinition(
            field_path="evidence_code_curies",
            field_type=DomainPackFieldType.STRING,
            metadata={"multivalued": True},
        ),
        "legacy_scalar_list": DomainPackFieldDefinition(
            field_path="legacy_scalar_list",
            field_type=DomainPackFieldType.STRING,
        ),
        "object.curie": DomainPackFieldDefinition(
            field_path="object.curie",
            field_type=DomainPackFieldType.STRING,
        ),
    }


def test_set_payload_value_writes_scalar_paths_unchanged():
    payload: dict[str, object] = {}

    _set_payload_value(payload, "object.curie", "DOID:1")

    assert payload == {"object": {"curie": "DOID:1"}}


def test_set_payload_value_overwrites_existing_indexed_slot():
    payload = {"evidence_code_curies": ["ECO:0000315", "wrong"]}

    _set_payload_value(payload, "evidence_code_curies[1]", "ECO:0000316")

    assert payload == {
        "evidence_code_curies": ["ECO:0000315", "ECO:0000316"]
    }


def test_set_payload_value_extends_list_to_reach_index():
    payload = {"evidence_code_curies": ["ECO:0000315"]}

    _set_payload_value(payload, "evidence_code_curies[2]", "ECO:0000501")

    assert payload == {
        "evidence_code_curies": ["ECO:0000315", None, "ECO:0000501"]
    }


def test_set_payload_value_creates_indexed_list_when_absent():
    payload: dict[str, object] = {}

    _set_payload_value(payload, "evidence_code_curies[0]", "ECO:0000315")

    assert payload == {"evidence_code_curies": ["ECO:0000315"]}


def test_set_payload_value_raises_for_index_into_non_list_value():
    payload = {"evidence_code_curies": "not-a-list"}

    with pytest.raises(DomainEnvelopeMaterializationError):
        _set_payload_value(payload, "evidence_code_curies[0]", "ECO:0000315")


def test_materialized_field_path_resolves_index_for_declared_multivalued_field():
    declared_fields = _multivalued_declared_fields()

    assert (
        _materialized_field_path(
            "evidence_code_curies[2]", declared_fields=declared_fields
        )
        == "evidence_code_curies[2]"
    )


def test_materialized_field_path_rejects_index_for_non_multivalued_field():
    declared_fields = _multivalued_declared_fields()

    # A field that is not declared `multivalued: true` does not materialize an indexed
    # write path (the legacy [0] convention writes its scalar slot in place instead).
    assert (
        _materialized_field_path(
            "legacy_scalar_list[0]", declared_fields=declared_fields
        )
        is None
    )


def test_materialized_field_path_resolves_bare_field_unchanged():
    declared_fields = _multivalued_declared_fields()

    assert (
        _materialized_field_path(
            "evidence_code_curies", declared_fields=declared_fields
        )
        == "evidence_code_curies"
    )


@pytest.mark.parametrize("policy", [None, {"mode": "fields", "decision_fields": ["gene.symbol"]}])
def test_custom_review_policy_preserves_all_summary_fields(policy):
    metadata = _metadata()
    display = metadata.object_definitions[0].metadata["workspace_display"]
    if policy is not None:
        display["review_policy"] = policy
    envelope = DomainEnvelope(
        envelope_id="custom-review-policy",
        domain_pack_id=metadata.pack_id,
        domain_pack_version=metadata.version,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[CuratableObjectEnvelope(
            object_type="GeneAssertion",
            object_id="record",
            status=CuratableObjectStatus.PENDING,
            payload={"gene": {"symbol": "demo"}, "condition": {"label": "context"}, "evidence": [{"quote": "support"}]},
        )],
    )
    rows = DomainPackMetadataReviewRowMaterializer(metadata).materialize(envelope, envelope_revision=1)
    assert rows[0].metadata["workspace_display"].get("review_policy") == policy
    assert {field.field_path for field in rows[0].summary_fields} == {
        "gene.symbol", "condition.label", "evidence[0].quote",
    }


@pytest.mark.asyncio
async def test_trace_derived_ai9_materialization_preserves_judgment_and_original():
    """Replay actual lookup/decision into a synthetic host envelope, without an LLM."""
    import json
    from agents import function_tool
    from agents.tool_context import ToolContext
    from src.lib.config.schema_discovery import discover_agent_schemas
    from src.lib.domain_packs.compact_runtime import runtime_for_schema

    fixture = json.loads((Path(__file__).parents[3] / "fixtures" / "ai9_compact_finalization.json").read_text())
    metadata = _validator_metadata()
    envelope = _validator_envelope()
    envelope.extracted_objects[0].payload = {"mention": {"text": "Ai9"}}
    item = _validator_item(metadata, envelope)
    schemas = discover_agent_schemas(Path(__file__).parents[5] / "packages" / "alliance" / "agents")
    runtime = runtime_for_schema([item.request], result_schema=schemas["AlleleResultEnvelope"])
    assert runtime is not None

    @function_tool
    def agr_curation_query(method: str, allele_symbol: str, data_provider: str, discovery_limit: int, limit: int) -> dict:
        return fixture["lookup_output"]

    tool = runtime.wrap_lookup_tool(agr_curation_query)
    args = json.dumps(fixture["lookup_input"])
    output = json.loads(await tool.on_invoke_tool(ToolContext(context=None, tool_name=tool.name,
        tool_call_id="trace-derived-search", tool_arguments=args), args))
    refs = [row["record_ref"] for row in output["validator_record_refs"]]

    def rebind(value):
        if isinstance(value, dict):
            return {k: refs[v] if k == "record_ref" else rebind(v) for k, v in value.items()}
        if isinstance(value, list):
            return [rebind(v) for v in value]
        return value

    decision = rebind(fixture["decisions"]["resolved"])
    decision["request_id"] = item.request.request_id
    # Synthetic qualification added only to exercise transport, not historical evidence.
    decision["unresolved_questions"] = ["Confirm the experimental background if needed."]
    assembled = runtime.assemble(decision)
    from tests.validation_history_unit_support import result_with_history_receipt
    result_with_history_receipt(assembled)
    materialized = materialize_validator_results_into_envelope(envelope, metadata, [
        ValidatorResultMaterializationInput(match=item.match, request=item.request, result=assembled),
    ])
    reference = next(obj for obj in materialized.materialized_objects if obj.object_type == "Allele")
    assert reference.payload["primary_external_id"] == "MGI:3809523"
    descriptor = next(iter(materialized.envelope.validator_results.values()))
    assert descriptor["history_ref"] == assembled._history_ref
    original = assembled.model_dump(mode="json")
    assert original["status"] == "resolved" and original["output_issues"] == []
    assert original["lookup_attempts"][0]["outcome"] == "ambiguous"
    assert original["lookup_attempts"][0]["result_count"] == 13
    assert original["unresolved_questions"] == decision["unresolved_questions"]
    for actual, expected in zip(original["candidates"], decision["candidates"], strict=True):
        assert actual["details"]["scientific_assessment"]["explanation"] == expected["explanation"]
    serialized = DomainEnvelope.model_validate_json(materialized.envelope.model_dump_json())
    assert serialized.validator_results == materialized.envelope.validator_results
    assert any(summary.status.value == "resolved" for summary in project_validation_summary_projections(
        serialized, envelope_revision=1, object_id=reference.object_id,
    ))


def test_materialized_candidate_assessments_and_search_counts_survive_workspace_reload(monkeypatch):
    from dataclasses import replace

    from src.lib.curation_workspace.validation_runtime import domain_envelope_field_validation_results
    from src.schemas.domain_validator import CandidateSearchSummary
    from tests.validation_history_unit_support import result_with_history_receipt

    class FixtureSearchResult(DomainValidatorResultBase):
        search_summary: CandidateSearchSummary

    metadata = _validator_metadata()
    envelope = _validator_envelope()
    # Longer than a preview. Distinct reasons for repeat evidence on the same
    # identifier must survive workspace deduplication as well.
    reasons = [
        ("plausible", "Evidence from the first lookup. " * 60),
        ("plausible", "Additional distinguishing evidence from the second lookup."),
        ("excluded", "Source evidence excludes this candidate."),
    ]
    candidates = [
        {"value": identifier, "label": identifier, "details": {
            "scientific_assessment": {"disposition": disposition, "explanation": reason},
        }}
        for identifier, (disposition, reason) in zip(("TEST:1", "TEST:1", "TEST:2"), reasons, strict=True)
    ]
    item = _validator_item(metadata, envelope, status="unresolved", candidates=candidates, lookup_outcome="success")
    counts = {"discovered_count": 91, "displayed_count": 20, "assessed_count": 3,
              "retained_count": 1, "resolved_count": 0, "search_incomplete": True}
    monkeypatch.setattr("src.lib.domain_packs.materialization._VALIDATION_DETAIL_MAPPING_LIMIT", 2)
    typed_result = FixtureSearchResult(**item.result.model_dump(), search_summary=counts)
    result = materialize_validator_results_into_envelope(
        envelope, metadata, [replace(item, result=result_with_history_receipt(typed_result))],
    )
    persisted = DomainEnvelope.model_validate_json(result.envelope.model_dump_json())
    assert next(iter(persisted.validator_results.values()))["result"]["search_summary"] == counts
    assert result.appended_findings[0].details["failure_classification"] == "unresolved"
    projected, _ = domain_envelope_field_validation_results(
        persisted, envelope_revision=1, object_id="allele-mention-1", field_keys=["mention.text"],
    )
    field = projected["mention.text"]
    assert field.status.value == "unresolved"
    assert field.candidate_searches[item.request.request_id].model_dump() == counts
    assert [match.scientific_assessment for match in field.candidate_matches] == [
        row["details"]["scientific_assessment"] for row in candidates
    ]
