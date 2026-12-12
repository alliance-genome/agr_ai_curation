"""Live ontology typeahead contracts against the installed Alliance domain packs."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from agr_ai_curation_alliance.typeahead import (
    ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER,
    AllianceOntologyTypeaheadProvider,
)
from src.lib.curation_workspace import cv_lookup_service as cv
from src.lib.curation_workspace import typeahead_service as ta
from src.lib.curation_workspace.adapter_registry import (
    CurationAdapterRegistry,
    TypeaheadContext,
    TypeaheadHit,
    TypeaheadScope,
    TypeaheadUnavailableError,
)
from src.lib.curation_workspace.models import CurationCandidate, CurationReviewSession
from src.lib.curation_workspace.session_submission_service import _field_policy_blockers
from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    apply_curator_field_patch,
)
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    write_domain_envelope_checkpoint,
)
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.schemas.curation_workspace import (
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationSessionStatus,
    CurationTypeaheadRequest,
)
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, DomainEnvelopeStatus
from tests.unit.lib.curation_workspace.test_envelope_field_patch_service import (
    _create_document,
    db_session,  # noqa: F401
)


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


def test_alliance_ontology_typeahead_provider_scopes_and_policies():
    fake_client = MagicMock()
    fake_client.api.autocomplete_ontology.return_value = [
        SimpleNamespace(
            locator="ECO:0000314",
            identifier="ECO:0000314",
            label="direct assay evidence used in manual assertion",
            synonyms=["IDA", "inferred from direct assay"],
            namespace="eco",
            subsets=["agr_eco_terms"],
            details={"abbreviation": "IDA"},
        )
    ]
    fake_client.db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="ECO:0000314",
        name="direct assay evidence used in manual assertion",
        namespace="eco",
        subsets=["agr_eco_terms"],
        obsolete=False,
    )

    provider = AllianceOntologyTypeaheadProvider(client_factory=lambda: fake_client)

    eco_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_evidence_code_lookup",
            object_type="DiseaseAnnotation",
            value_path="evidence_code_curies[0]",
            literal_inputs={"ontology_family": "evidence", "ontology_term_type": "ECOTerm"},
            row_inputs={},
        )
    )
    assert eco_scope.supported is True
    assert eco_scope.scope_data["subset"] == "agr_eco_terms"

    hits = provider.search(eco_scope, "IDA", 15)
    assert len(hits) == 1
    assert hits[0].locator == "ECO:0000314"
    assert hits[0].matched_synonym == "IDA"
    fake_client.api.autocomplete_ontology.assert_called_with(
        "ecoterm",
        "IDA",
        namespace=None,
        subset="agr_eco_terms",
        include_obsolete=False,
        include_internal=False,
        limit=15,
    )

    resolved = provider.resolve(eco_scope, "ECO:0000314")
    assert resolved == {
        "curie": "ECO:0000314",
        "name": "direct assay evidence used in manual assertion",
        "label": "direct assay evidence used in manual assertion",
        "namespace": "eco",
        "subsets": ["agr_eco_terms"],
    }
    fake_client.db.get_ontology_term_exact.assert_called_with(
        "ECO:0000314",
        ontology_type="ECOTerm",
        namespace=None,
        subset="agr_eco_terms",
        include_obsolete=False,
        include_internal=False,
    )

    # Obsolete and internal current term checks flag terms clearly.
    do_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_ontology_term_lookup",
            object_type="DiseaseAnnotation",
            value_path="disease_annotation_object",
            literal_inputs={"ontology_term_type": "DOTerm"},
            row_inputs={},
        )
    )
    fake_client.db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="DOID:4052", name="obsolete disease", namespace="disease_ontology", subsets=[], obsolete=True, internal=False
    )
    check = provider.check_current(do_scope, {"curie": "DOID:4052", "name": "obsolete disease"})
    assert check is not None
    assert check.status == "obsolete"
    assert "DOID:4052" in (check.warning or "")

    fake_client.db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="DOID:9999", name="internal term", namespace="disease_ontology", subsets=[], obsolete=False, internal=True
    )
    internal_check = provider.check_current(do_scope, {"curie": "DOID:9999", "name": "internal term"})
    assert internal_check is not None
    assert internal_check.status == "unverified"
    assert "internal" in (internal_check.warning or "").lower()


def test_alliance_uberon_slim_uses_direct_exact_db_lookup_and_caches(monkeypatch):
    import concurrent.futures
    import threading

    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", "2")
    monkeypatch.setenv("WORKSPACE_CV_CACHE_TTL_SECONDS", "300")
    fake_client = MagicMock()
    exact_records = {
        "UBERON:0001009": SimpleNamespace(
            curie="UBERON:0001009",
            name="circulatory system",
            namespace="uberon",
            subsets=[],
            obsolete=False,
            internal=False,
        ),
        "UBERON:0001016": SimpleNamespace(
            curie="UBERON:0001016",
            name="nervous system",
            namespace="uberon",
            subsets=[],
            obsolete=False,
            internal=False,
        ),
    }
    synonym_records = {
        "UBERON:0001009": SimpleNamespace(
            curie="UBERON:0001009",
            name="circulatory system",
            synonyms=["vascular system", "blood system", "extra synonym"],
        ),
        "UBERON:0001016": SimpleNamespace(
            curie="UBERON:0001016",
            name="nervous system",
            synonyms=["neural system"],
        ),
    }
    started = threading.Event()
    release = threading.Event()
    exact_calls = 0
    exact_lock = threading.Lock()

    def _exact(curie, **_kw):
        nonlocal exact_calls
        with exact_lock:
            exact_calls += 1
        if curie == "UBERON:0001009" and not release.is_set():
            started.set()
            release.wait(timeout=2.0)
        return exact_records.get(curie)

    fake_client.db.get_ontology_term_exact.side_effect = _exact
    fake_client.db.get_ontology_term.side_effect = lambda curie: synonym_records.get(curie)

    provider = AllianceOntologyTypeaheadProvider(client_factory=lambda: fake_client)
    uberon_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.gene_expression",
            binding_id="expression_anatomical_uberon_slim_validation",
            object_type="GeneExpressionAnnotation",
            value_path="expression_pattern.where_expressed.anatomical_structure_uberon_terms[0]",
            literal_inputs={
                "ontology_family": "uberon",
                "ontology_term_type": "UBERONTerm",
                "allowed_term_curies": ["UBERON:0001009", "UBERON:0001016"],
            },
            row_inputs={},
        )
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(provider.search, uberon_scope, "system", 10)
        assert started.wait(timeout=2.0)
        f2 = pool.submit(provider.search, uberon_scope, "vascular", 10)
        release.set()
        hits = f1.result(timeout=5.0)
        hits2 = f2.result(timeout=5.0)

    assert [h.locator for h in hits] == ["UBERON:0001009", "UBERON:0001016"]
    assert hits[0].synonyms == ("vascular system", "blood system")
    assert [h.locator for h in hits2] == ["UBERON:0001009"]
    assert hits2[0].matched_synonym == "vascular system"
    fake_client.api.autocomplete_ontology.assert_not_called()
    assert exact_calls == 2

    monkeypatch.setenv("WORKSPACE_CV_CACHE_TTL_SECONDS", "0")
    provider.search(uberon_scope, "system", 10)
    provider.search(uberon_scope, "system", 10)
    assert exact_calls == 6


def test_alliance_provider_isolates_verify_db_pool_from_search_db_saturation():
    import concurrent.futures
    import threading

    search_started = threading.Event()
    search_release = threading.Event()

    class _SlowSearchDB:
        def get_ontology_term_exact(self, curie, **_kw):
            search_started.set()
            search_release.wait(timeout=2.0)
            return SimpleNamespace(curie=curie, name="slow term", namespace="doid", subsets=[], obsolete=False, internal=False)

    class _FastVerifyDB:
        def get_ontology_term_exact(self, curie, **_kw):
            return SimpleNamespace(curie=curie, name="Parkinson's disease", namespace="doid", subsets=[], obsolete=False, internal=False)

    provider = AllianceOntologyTypeaheadProvider(
        verify_db_factory=_FastVerifyDB,
        search_db_factory=_SlowSearchDB,
    )
    do_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_ontology_term_lookup",
            object_type="DiseaseAnnotation",
            value_path="disease_annotation_object",
            literal_inputs={"ontology_term_type": "DOTerm"},
            row_inputs={},
        )
    )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        slow_check = pool.submit(provider.check_current, do_scope, {"curie": "DOID:4052"})
        assert search_started.wait(timeout=2.0)
        resolved = provider.resolve(do_scope, "DOID:14330")
        assert resolved is not None
        assert resolved["curie"] == "DOID:14330"
        search_release.set()
        assert slow_check.result(timeout=5.0) is not None


def test_alliance_provider_fails_closed_when_credentials_or_db_url_missing(monkeypatch):
    from agr_ai_curation_alliance import typeahead as alliance_ta

    monkeypatch.delenv("AGR_TYPEAHEAD_API_TOKEN", raising=False)
    monkeypatch.delenv("AGR_TYPEAHEAD_AUTH_MODE", raising=False)
    with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_API_TOKEN"):
        alliance_ta._build_default_api_client()

    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "bearer")
    with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_API_TOKEN"):
        alliance_ta._build_default_api_client()

    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "invalid_mode")
    monkeypatch.setenv("AGR_TYPEAHEAD_API_TOKEN", "fake-token")
    with pytest.raises(TypeaheadUnavailableError, match="Unsupported AGR_TYPEAHEAD_AUTH_MODE"):
        alliance_ta._build_default_api_client()

    fake_resolver = MagicMock()
    fake_resolver.get_connection_url.return_value = None
    monkeypatch.setattr("agr_ai_curation_runtime.get_curation_resolver", lambda: fake_resolver)
    with pytest.raises(TypeaheadUnavailableError, match="Curation database connection URL"):
        alliance_ta._build_default_db_client()


def test_stale_revision_returns_409_even_when_list_element_was_removed(
    db_session, monkeypatch  # noqa: F811
):
    class _EcoStubProvider:
        def scope(self, context: TypeaheadContext) -> TypeaheadScope:
            return TypeaheadScope(supported=True, scope_digest="eco-scope", scope_data={}, scope_label="ECO")

        def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
            return [TypeaheadHit(locator="ECO:0000314", label="IDA", identifier="ECO:0000314")]

        def resolve(self, scope: TypeaheadScope, locator: str):
            return {"curie": locator, "label": "IDA"}

        def check_current(self, scope: TypeaheadScope, current_identity):
            return None

    pack = ta.resolve_curation_domain_pack_by_id("agr.alliance.disease")
    assert pack is not None
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.NEW,
        adapter_key="disease_fixture",
        document_id=doc.id,
        created_by_id="curator-1",
        session_version=1,
        total_candidates=1,
        pending_candidates=1,
        reviewed_candidates=0,
        accepted_candidates=0,
        rejected_candidates=0,
        manual_candidates=0,
        warnings=[],
        tags=[],
        prepared_at=now,
        created_at=now,
        updated_at=now,
    )
    db_session.add(session)
    db_session.flush()

    env_v1 = DomainEnvelope(
        envelope_id="env-list-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="dis-1",
                object_type="DiseaseAnnotation",
                payload={"evidence_code_curies": [{"curie": "ECO:0000314"}, {"curie": "ECO:0000315"}]},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=env_v1,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="disease_fixture",
        ),
    )
    db_session.add(
        CurationCandidate(
            id=uuid4(),
            session_id=session.id,
            source=CurationCandidateSource.EXTRACTED,
            status=CurationCandidateStatus.PENDING,
            order=0,
            adapter_key="disease_fixture",
            object_id="dis-1",
            envelope_id="env-list-1",
            envelope_revision=1,
            display_label="item",
            normalized_payload={},
            candidate_metadata={},
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "ontology_term_validation", _EcoStubProvider())
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "list-secret")

    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-list-1",
            CurationTypeaheadRequest(
                object_id="dis-1",
                field_path="evidence_code_curies[1].curie",
                query="IDA",
            ),
        )
    )
    token_v1 = resp.options[0].candidate_key

    env_v2 = DomainEnvelope(
        envelope_id="env-list-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="dis-1",
                object_type="DiseaseAnnotation",
                payload={"evidence_code_curies": [{"curie": "ECO:0000314"}]},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=env_v2,
            expected_revision=1,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="disease_fixture",
        ),
    )
    db_session.commit()

    with pytest.raises(HTTPException) as conflict_exc:
        asyncio.run(
            ta.resolve_typeahead_selection(
                db_session,
                session.id,
                "env-list-1",
                object_id="dis-1",
                field_path="evidence_code_curies[1].curie",
                expected_revision=1,
                candidate_key=token_v1,
            )
        )
    assert conflict_exc.value.status_code == 409
