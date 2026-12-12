"""Live ontology typeahead contracts against the installed Alliance domain packs."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import HTTPException

from agr_ai_curation_alliance.typeahead import ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER
from src.lib.curation_workspace import cv_lookup_service as cv
from src.lib.curation_workspace import typeahead_service as ta
from src.lib.curation_workspace.session_submission_service import _field_policy_blockers
from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    apply_curator_field_patch,
)
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope


def _context(pack: str, object_type: str, payload: dict):
    loaded = ta.resolve_curation_domain_pack_by_id("agr.alliance." + pack)
    assert loaded is not None
    registry = DomainPackValidationRegistry.from_domain_pack(loaded)
    envelope = DomainEnvelope(
        envelope_id="env-contract",
        domain_pack_id=loaded.pack_id,
        extracted_objects=[
            CuratableObjectEnvelope(object_type=object_type, object_id="item-1", payload=payload)
        ],
    )
    return registry, envelope, envelope.extracted_objects[0]


@pytest.mark.parametrize(
    "pack,object_type,payload,path,expected_type,expected_namespace,expected_subset",
    [
        (
            "disease",
            "DiseaseAnnotation",
            {"disease_annotation_object": {"mention": "Parkinson disease"}},
            "disease_annotation_object.curie",
            "DOTerm",
            None,
            None,
        ),
        (
            "disease",
            "DiseaseAnnotation",
            {"evidence_code_curies": [{"mention": "IDA"}]},
            "evidence_code_curies[0].curie",
            "ECOTerm",
            None,
            "agr_eco_terms",
        ),
        (
            "go",
            "GOCuratableObject",
            {
                "provider_context": {"provider_key": "RGD"},
                "go_term": {"mention": "mitochondrion", "aspect": "cellular_component"},
            },
            "go_term.curie",
            "GOTerm",
            "cellular_component",
            None,
        ),
        (
            "phenotype",
            "PhenotypeAnnotation",
            {
                "phenotype_terms": [
                    {
                        "mention": "abnormal eye",
                        "ontology_lookup_hint": {"data_provider": "MGI", "taxon_id": "NCBITaxon:10090"},
                    }
                ],
            },
            "phenotype_terms[0]",
            "MPTerm",
            None,
            None,
        ),
        (
            "phenotype",
            "PhenotypeAnnotation",
            {
                "phenotype_terms": [
                    {
                        "mention": "dumpy",
                        "ontology_lookup_hint": {"data_provider": "WB", "taxon_id": "NCBITaxon:6239"},
                    }
                ],
            },
            "phenotype_terms[0]",
            "WBPhenotypeTerm",
            None,
            None,
        ),
        (
            "gene_expression",
            "GeneExpressionAnnotation",
            {
                "data_provider": {"abbreviation": "MGI", "mention": "mouse"},
                "expression_experiment": {"expression_assay_used": {"mention": "in situ"}},
            },
            "expression_experiment.expression_assay_used",
            "MMOTerm",
            None,
            None,
        ),
        (
            "gene_expression",
            "GeneExpressionAnnotation",
            {
                "data_provider": {"abbreviation": "MGI", "mention": "mouse"},
                "expression_pattern": {"where_expressed": {"anatomical_structure": {"mention": "brain"}}},
            },
            "expression_pattern.where_expressed.anatomical_structure",
            "EMAPATerm",
            None,
            None,
        ),
        (
            "gene_expression",
            "GeneExpressionAnnotation",
            {
                "data_provider": {"abbreviation": "FB", "mention": "fly"},
                "expression_pattern": {"where_expressed": {"anatomical_structure": {"mention": "wing"}}},
            },
            "expression_pattern.where_expressed.anatomical_structure",
            "UBERONTerm",
            None,
            None,
        ),
        (
            "gene_expression",
            "GeneExpressionAnnotation",
            {
                "data_provider": {"abbreviation": "WB", "mention": "worm"},
                "expression_pattern": {"when_expressed": {"developmental_stage_start": {"mention": "L4"}}},
            },
            "expression_pattern.when_expressed.developmental_stage_start",
            "WBLSTerm",
            None,
            None,
        ),
        (
            "gene_expression",
            "GeneExpressionAnnotation",
            {
                "data_provider": {"abbreviation": "WB", "mention": "worm"},
                "expression_pattern": {"where_expressed": {"cellular_component": {"mention": "nucleus"}}},
            },
            "expression_pattern.where_expressed.cellular_component",
            "GOTerm",
            "cellular_component",
            None,
        ),
    ],
)
def test_real_alliance_packs_derive_exact_typeahead_scopes_and_reject_manual_edits(
    pack, object_type, payload, path, expected_type, expected_namespace, expected_subset
):
    registry, envelope, obj = _context(pack, object_type, payload)
    target = ta.require_typeahead_picker(registry, envelope, obj, path)
    scope = target.resolve_scope()
    assert scope.supported is True
    assert scope.scope_data["ontology_term_type"] == expected_type
    assert scope.scope_data["namespace"] == expected_namespace
    assert scope.scope_data["subset"] == expected_subset

    # Supported Alliance typeahead targets MUST reject unsigned manual edits.
    with pytest.raises(HTTPException) as err:
        cv.reject_manual_picker_edit(registry, object_type, path, envelope=envelope, obj=obj)
    assert err.value.status_code == 422


def test_real_phenotype_pack_rejects_contradictory_and_zfin_scopes_and_refuses_zfin_manual_edit():
    # ZFIN post-composed phenotypes have curator_override.allowed=false on phenotype_terms,
    # so unsupported rows surface the explicit ZFIN notice in the picker and refuse manual
    # identity writes with 422 (never accepting an override that cannot pass submission).
    zfin_reg, zfin_env, zfin_obj = _context(
        "phenotype",
        "PhenotypeAnnotation",
        {
            "phenotype_terms": [
                {
                    "mention": "small eye",
                    "ontology_lookup_hint": {"data_provider": "ZFIN", "taxon_id": "NCBITaxon:7955"},
                }
            ],
        },
    )
    zfin_target = ta.require_typeahead_picker(zfin_reg, zfin_env, zfin_obj, "phenotype_terms[0]")
    zfin_scope = zfin_target.resolve_scope()
    assert zfin_scope.supported is False
    assert "ZFIN" in (zfin_scope.unsupported_reason or "")
    with pytest.raises(HTTPException) as zfin_err:
        cv.reject_manual_picker_edit(
            zfin_reg, "PhenotypeAnnotation", "phenotype_terms[0]", envelope=zfin_env, obj=zfin_obj
        )
    assert zfin_err.value.status_code == 422
    assert "ZFIN" in str(zfin_err.value.detail)

    # Contradictory provider/taxon combinations MUST be unsupported (never fall back to either half).
    for provider, taxon in (
        ("WB", "NCBITaxon:10090"),
        ("FB", "NCBITaxon:6239"),
        ("MGI", None),
        (None, "NCBITaxon:10090"),
    ):
        reg, env, obj = _context(
            "phenotype",
            "PhenotypeAnnotation",
            {
                "phenotype_terms": [
                    {
                        "mention": "abnormal",
                        "ontology_lookup_hint": {"data_provider": provider, "taxon_id": taxon},
                    }
                ],
            },
        )
        target = ta.require_typeahead_picker(reg, env, obj, "phenotype_terms[0]")
        assert target.resolve_scope().supported is False


def test_real_gene_expression_uberon_slim_loads_all_26_allowed_curies():
    registry, envelope, obj = _context(
        "gene_expression",
        "GeneExpressionAnnotation",
        {
            "expression_pattern": {
                "where_expressed": {
                    "anatomical_structure_uberon_terms": [{"mention": "nervous system"}],
                }
            }
        },
    )
    target = ta.require_typeahead_picker(
        registry,
        envelope,
        obj,
        "expression_pattern.where_expressed.anatomical_structure_uberon_terms[0]",
    )
    scope = target.resolve_scope()
    assert scope.supported is True
    assert scope.scope_data["ontology_term_type"] == "UBERONTerm"
    assert len(scope.scope_data["allowed_term_curies"]) == 26


def test_gene_expression_changing_data_provider_invalidates_stale_anatomy_override(monkeypatch):
    """Changing verified data_provider.abbreviation (WB -> MGI) while mention stays 'WB'
    MUST recompute anatomy scope from WBBTTerm to EMAPATerm, invalidate target.verified(),
    and raise a submission readiness blocker.
    """
    registry, envelope, obj = _context(
        "gene_expression",
        "GeneExpressionAnnotation",
        {
            "data_provider": {"mention": "WB", "abbreviation": "WB"},
            "expression_pattern": {
                "where_expressed": {
                    "anatomical_structure": {"mention": "linker cell"},
                }
            },
        },
    )
    path = "expression_pattern.where_expressed.anatomical_structure"
    target_wb = ta.require_typeahead_picker(registry, envelope, obj, path)
    wb_scope = target_wb.resolve_scope()
    assert wb_scope.scope_data["ontology_term_type"] == "WBBTTerm"

    fake_db = MagicMock()
    fake_db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="WBbt:0005062",
        name="linker cell",
        namespace="worm_anatomy",
        subsets=[],
        obsolete=False,
        internal=False,
    )
    monkeypatch.setattr(ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER, "_get_verify_db", lambda: fake_db)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "contract-test-secret")

    # Apply verified WormBase anatomy override.
    resolved_identity = target_wb.provider.resolve(wb_scope, "WBbt:0005062")
    assert resolved_identity is not None
    patch_payload = ta._build_verified_patch_payload(target_wb, obj, wb_scope, resolved_identity)
    patch_result = apply_curator_field_patch(
        envelope,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=envelope.envelope_id,
            object_id=obj.object_id,
            expected_revision=1,
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path=patch_payload["field_path"],
            before=patch_payload["before"],
            value=patch_payload["value"],
            verified_candidate_key=patch_payload["verified_candidate_key"],
            verified_binding_id=patch_payload["verified_binding_id"],
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert patch_result.accepted, patch_result.errors
    updated_obj = patch_result.envelope.extracted_objects[0]
    anatomy_value = updated_obj.payload["expression_pattern"]["where_expressed"]["anatomical_structure"]
    assert target_wb.verified(anatomy_value) is True

    def _blockers(current_env, current_obj):
        assert target_wb.match.policy is not None
        return _field_policy_blockers(
            registry=registry,
            envelope=current_env,
            object_id=current_obj.object_id,
            domain_object=current_obj,
            field_definitions={},
            field_policies={target_wb.match.policy.field_path: target_wb.match.policy},
            projection_ref={},
        )[0]

    assert not _blockers(patch_result.envelope, updated_obj)

    # Now curator changes data_provider via CV picker from WB -> MGI (mention stays "WB"!).
    updated_obj.payload["data_provider"]["abbreviation"] = "MGI"
    target_mgi = ta.require_typeahead_picker(registry, patch_result.envelope, updated_obj, path)
    assert target_mgi.resolve_scope().scope_data["ontology_term_type"] == "EMAPATerm"
    assert target_mgi.verified(anatomy_value) is False

    blockers = _blockers(patch_result.envelope, updated_obj)
    assert blockers
    assert blockers[0].code == "domain_envelope.curator_override_not_allowed"
    assert "Select a verified option" in blockers[0].message
