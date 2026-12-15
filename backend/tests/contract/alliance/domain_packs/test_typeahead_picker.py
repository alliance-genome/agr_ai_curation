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
from src.lib.curation_workspace.models import CurationCandidate, CurationDraft, CurationReviewSession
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
        alliance_ta._build_default_api_client_bundle()

    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "bearer")
    with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_API_TOKEN"):
        alliance_ta._build_default_api_client_bundle()

    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "invalid_mode")
    monkeypatch.setenv("AGR_TYPEAHEAD_API_TOKEN", "fake-token")
    with pytest.raises(TypeaheadUnavailableError, match="Unsupported AGR_TYPEAHEAD_AUTH_MODE"):
        alliance_ta._build_default_api_client_bundle()

    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "cognito_client_credentials")
    monkeypatch.setenv("AGR_TYPEAHEAD_API_URL", "https://curation.alliancegenome.org/api")
    for var in (
        "AGR_TYPEAHEAD_COGNITO_TOKEN_URL",
        "AGR_TYPEAHEAD_COGNITO_CLIENT_ID",
        "AGR_TYPEAHEAD_COGNITO_CLIENT_SECRET",
        "AGR_TYPEAHEAD_COGNITO_SCOPE",
    ):
        monkeypatch.delenv(var, raising=False)
    with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_COGNITO_TOKEN_URL"):
        alliance_ta._build_default_api_client_bundle()

    # Plaintext HTTP, backslash authority-confusion, userinfo, and bad port all fail closed.
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_SCOPE", "curation-api/admin")

    userinfo_prefix = "".join(("example-user", ":", "example-secret", "@"))
    for bad_token_url in (
        "http://example.org/oauth2/token",
        "http://localhost\\@evil.example/oauth2/token",
        f"https://{userinfo_prefix}auth.example.org/oauth2/token",
        "https://auth.example.org:notaport/oauth2/token",
    ):
        monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_TOKEN_URL", bad_token_url)
        with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_COGNITO_TOKEN_URL"):
            alliance_ta._build_default_api_client_bundle()

    # Downstream API URL must also enforce HTTPS (or explicit loopback) in M2M mode.
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_TOKEN_URL", "https://auth.example.org/oauth2/token")
    for bad_api_url in (
        "http://curation.alliancegenome.org/api",
        "http://localhost\\@evil.example/api",
        f"https://{userinfo_prefix}curation.alliancegenome.org/api",
    ):
        monkeypatch.setenv("AGR_TYPEAHEAD_API_URL", bad_api_url)
        with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_API_URL"):
            alliance_ta._build_default_api_client_bundle()

    monkeypatch.setenv("AGR_TYPEAHEAD_API_URL", "https://curation.alliancegenome.org/api")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_CLIENT_ID", "bad:client-id")
    with pytest.raises(TypeaheadUnavailableError, match="AGR_TYPEAHEAD_COGNITO_CLIENT_ID"):
        alliance_ta._build_default_api_client_bundle()

    fake_resolver = MagicMock()
    fake_resolver.get_connection_url.return_value = None
    monkeypatch.setattr("agr_ai_curation_runtime.get_curation_resolver", lambda: fake_resolver)
    with pytest.raises(TypeaheadUnavailableError, match="Curation database connection URL"):
        alliance_ta._build_default_db_client()


def test_cognito_client_credentials_caches_refreshes_and_redacts_errors(monkeypatch):
    import base64
    import requests
    from agr_ai_curation_alliance import typeahead as alliance_ta

    now = [1000.0]
    calls = []

    class _FakeResponse:
        def __init__(self, status_code, payload=None, json_error=False):
            self.status_code = status_code
            self._payload = payload
            self._json_error = json_error

        def json(self):
            if self._json_error:
                raise ValueError("not json")
            return self._payload

    responses = [
        _FakeResponse(200, {"access_token": "tok-1", "expires_in": 3600}),
        _FakeResponse(200, {"access_token": "tok-2", "expires_in": 3600}),
        # Missing, null, boolean, zero, and overflow expires_in must not invent a 3600s cache TTL.
        _FakeResponse(200, {"access_token": "tok-no-exp"}),
        _FakeResponse(200, {"access_token": "tok-overflow", "expires_in": 10**400}),
        _FakeResponse(200, {"access_token": "tok-bool", "expires_in": True}),
        _FakeResponse(200, {"access_token": "tok-zero", "expires_in": 0}),
    ]

    class _FakeSession:
        def __init__(self):
            self.closed = False

        def post(self, url, *, data, headers, timeout, allow_redirects):
            calls.append((url, data, headers, timeout, allow_redirects))
            return responses.pop(0)

        def close(self):
            self.closed = True

    fake_session = _FakeSession()
    provider = alliance_ta._CognitoClientCredentialsTokenProvider(
        token_url="https://auth.example.org/oauth2/token",
        client_id="m2m-client",
        client_secret="super-secret-value",
        scope="curation-api/admin",
        connect_timeout_seconds=0.5,
        read_timeout_seconds=3.0,
        refresh_skew_seconds=60,
        session_factory=lambda: fake_session,
        clock=lambda: now[0],
    )

    assert "super-secret-value" not in repr(provider)
    assert "m2m-client" not in repr(provider)
    assert "https://auth.example.org" not in repr(provider)

    # First call fetches token and verifies Basic auth, scope, timeout, and no redirects.
    assert provider.get_token() == "tok-1"
    assert len(calls) == 1
    url, data, headers, timeout, allow_redirects = calls[0]
    assert url == "https://auth.example.org/oauth2/token"
    assert data == {"grant_type": "client_credentials", "scope": "curation-api/admin"}
    expected_basic = base64.b64encode(b"m2m-client:super-secret-value").decode("ascii")
    assert headers["Authorization"] == f"Basic {expected_basic}"
    assert timeout == (0.5, 3.0)
    assert allow_redirects is False

    # Within TTL minus skew: cached token reused without another HTTP request.
    now[0] = 4539.0
    assert provider.get_token() == "tok-1"
    assert len(calls) == 1

    # Inside proactive refresh skew window (4600 - 60 = 4540): fetches fresh token.
    now[0] = 4540.0
    assert provider.get_token() == "tok-2"
    assert len(calls) == 2

    # Missing/malformed/overflow/zero expires_in returns token once without caching it.
    now[0] = 9000.0
    assert provider.get_token() == "tok-no-exp"
    assert provider.get_token() == "tok-overflow"
    assert provider.get_token() == "tok-bool"
    assert provider.get_token() == "tok-zero"
    assert len(calls) == 6

    # Invalid responses fail closed without leaking secrets.
    for bad_resp, match in (
        (_FakeResponse(401, {"error": "invalid_client super-secret-value"}), "HTTP 401"),
        (_FakeResponse(200, json_error=True), "invalid JSON"),
        (_FakeResponse(200, ["not-an-object"]), "JSON object"),
        (_FakeResponse(200, {"expires_in": 3600}), "missing access_token"),
        (_FakeResponse(200, {"access_token": "bad\r\ntok", "expires_in": 3600}), "invalid access_token"),
    ):
        responses.append(bad_resp)
        with pytest.raises(TypeaheadUnavailableError, match=match) as exc_info:
            provider.get_token()
        assert "super-secret-value" not in str(exc_info.value)

    # Default session installs _NoNetrcAuth so ~/.netrc cannot override Basic auth.
    netrc_provider = alliance_ta._CognitoClientCredentialsTokenProvider(
        token_url="https://auth.example.org/oauth2/token",
        client_id="m2m-client",
        client_secret="super-secret-value",
        scope="curation-api/admin",
        connect_timeout_seconds=0.5,
        read_timeout_seconds=1.0,
    )
    monkeypatch.setattr("requests.sessions.get_netrc_auth", lambda _url: ("wrong-user", "wrong-pass"))
    captured_auth = []

    def _fake_send(self, prepared, **kwargs):
        captured_auth.append(prepared.headers.get("Authorization"))
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b'{"access_token":"tok-netrc","expires_in":300}'
        return resp

    monkeypatch.setattr(requests.Session, "send", _fake_send)
    assert netrc_provider.get_token() == "tok-netrc"
    assert captured_auth == [f"Basic {expected_basic}"]
    netrc_provider.close()

    # Closed provider never resurrects a new session.
    with pytest.raises(TypeaheadUnavailableError, match="closed"):
        netrc_provider.get_token()
    assert netrc_provider._session is None

    provider.close()
    assert fake_session.closed is True


def test_cognito_client_credentials_concurrency_401_403_and_failure_sharing(monkeypatch):
    import concurrent.futures
    import threading
    import time
    import requests
    from agr_ai_curation_alliance import typeahead as alliance_ta
    from agr_curation_api.exceptions import AGRAuthenticationError

    # 1) 8 concurrent callers during a token-endpoint timeout share ONE single-flight POST.
    timeout_posts = 0
    timeout_barrier = threading.Barrier(8)
    timeout_started = threading.Event()
    timeout_release = threading.Event()

    class _TimeoutSession:
        def post(self, *args, **kwargs):
            nonlocal timeout_posts
            timeout_posts += 1
            timeout_started.set()
            timeout_release.wait(timeout=2.0)
            raise requests.Timeout("timed out with super-secret")

        def close(self):
            pass

    timeout_provider = alliance_ta._CognitoClientCredentialsTokenProvider(
        token_url="http://127.0.0.1:9999/oauth2/token",
        client_id="m2m-client",
        client_secret="super-secret",
        scope="curation-api/admin",
        connect_timeout_seconds=0.5,
        read_timeout_seconds=1.0,
        session_factory=lambda: _TimeoutSession(),
    )

    def _call_timeout(_):
        timeout_barrier.wait(timeout=2.0)
        try:
            timeout_provider.get_token()
        except TypeaheadUnavailableError as exc:
            assert "super-secret" not in str(exc)
            return str(exc)
        return "unexpected"

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_call_timeout, i) for i in range(8)]
        assert timeout_started.wait(timeout=2.0)
        time.sleep(0.05)
        timeout_release.set()
        results = [f.result(timeout=5.0) for f in futs]
    assert timeout_posts == 1
    assert all("Timeout" in msg for msg in results)
    timeout_provider.close()

    # 2) Concurrent stale-token 401 recovery: 2 callers on tok-1 both recover via 1 refresh to tok-2.
    now = [1000.0]
    fetch_count = 0
    refresh_started = threading.Event()
    refresh_release = threading.Event()

    class _FakeResponse:
        def __init__(self, token):
            self.status_code = 200
            self._token = token

        def json(self):
            return {"access_token": self._token, "expires_in": 3600}

    class _MultiFetchSession:
        def post(self, *args, **kwargs):
            nonlocal fetch_count
            fetch_count += 1
            if fetch_count == 2:
                refresh_started.set()
                refresh_release.wait(timeout=2.0)
            return _FakeResponse(f"tok-{fetch_count}")

        def close(self):
            pass

    token_provider = alliance_ta._CognitoClientCredentialsTokenProvider(
        token_url="https://auth.example.org/oauth2/token",
        client_id="m2m-client",
        client_secret="m2m-secret",
        scope="curation-api/admin",
        connect_timeout_seconds=0.5,
        read_timeout_seconds=1.0,
        session_factory=lambda: _MultiFetchSession(),
        clock=lambda: now[0],
    )
    assert token_provider.get_token() == "tok-1"
    assert fetch_count == 1

    both_hit_401 = threading.Barrier(2)

    class _Stale401API:
        def ping(self):
            tok = token_provider.get_token()
            if tok == "tok-1":
                both_hit_401.wait(timeout=2.0)
                raise AGRAuthenticationError("Authentication failed", status_code=401)
            return f"ok:{tok}"

    class _FakeClient:
        def __init__(self, api):
            self.api = api
            self.closed = False

        def close(self):
            self.closed = True

    fake_client = _FakeClient(_Stale401API())
    monkeypatch.setattr(
        alliance_ta,
        "_build_default_api_client_bundle",
        lambda: (fake_client, token_provider),
    )
    clients = alliance_ta._AllianceTypeaheadClients()
    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(clients.call_api, lambda api: api.ping())
        f2 = pool.submit(clients.call_api, lambda api: api.ping())
        assert refresh_started.wait(timeout=2.0)
        time.sleep(0.05)
        refresh_release.set()
        assert f1.result(timeout=5.0) == "ok:tok-2"
        assert f2.result(timeout=5.0) == "ok:tok-2"
    assert fetch_count == 2

    # 3) HTTP 403 and token-provider errors (status_code=None) must NOT refresh or retry.
    for status_code in (403, None):
        calls_seen = []

        class _NoRetryAPI:
            def __init__(self, sc):
                self._sc = sc

            def ping(self):
                calls_seen.append(token_provider.get_token())
                raise AGRAuthenticationError("Forbidden or provider error", status_code=self._sc)

        no_retry_client = _FakeClient(_NoRetryAPI(status_code))
        monkeypatch.setattr(
            alliance_ta,
            "_build_default_api_client_bundle",
            lambda c=no_retry_client: (c, token_provider),
        )
        c_no_retry = alliance_ta._AllianceTypeaheadClients()
        before_fetches = fetch_count
        with pytest.raises(AGRAuthenticationError):
            c_no_retry.call_api(lambda api: api.ping())
        assert len(calls_seen) == 1
        assert fetch_count == before_fetches

    # 4) Proactive-refresh boundary 401 (fresh tok-3 minted during call) must NOT double-submit.
    boundary_calls = []

    class _BoundaryAPI:
        def ping(self):
            now[0] = 5000.0  # cross refresh threshold inside call
            tok = token_provider.get_token()
            boundary_calls.append(tok)
            raise AGRAuthenticationError("Fresh token rejected", status_code=401)

    boundary_client = _FakeClient(_BoundaryAPI())
    monkeypatch.setattr(
        alliance_ta,
        "_build_default_api_client_bundle",
        lambda: (boundary_client, token_provider),
    )
    c_boundary = alliance_ta._AllianceTypeaheadClients()
    before_fetches = fetch_count
    with pytest.raises(AGRAuthenticationError):
        c_boundary.call_api(lambda api: api.ping())
    assert boundary_calls == ["tok-3"]
    assert fetch_count == before_fetches + 1

    clients.close()
    assert fake_client.closed is True


def test_build_default_api_client_wires_cognito_client_credentials(monkeypatch):
    from agr_ai_curation_alliance import typeahead as alliance_ta

    monkeypatch.setenv("AGR_TYPEAHEAD_API_URL", "https://curation.alliancegenome.org/api")
    monkeypatch.setenv("AGR_TYPEAHEAD_AUTH_MODE", "cognito_client_credentials")
    monkeypatch.delenv("AGR_TYPEAHEAD_API_TOKEN", raising=False)
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_TOKEN_URL", "https://auth.example.org/oauth2/token")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_CLIENT_ID", "m2m-client")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_CLIENT_SECRET", "m2m-secret")
    monkeypatch.setenv("AGR_TYPEAHEAD_COGNITO_SCOPE", "curation-api/admin")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS", "2500")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS", "45")

    client, provider = alliance_ta._build_default_api_client_bundle()
    try:
        assert client.config.auth_mode == "bearer"
        assert client.config.auth_token is None
        assert client._token_provider is not None
        assert provider is not None
        assert provider._read_timeout_seconds == 2.5
        assert provider._refresh_skew_seconds == 45
    finally:
        client.close()
        if provider is not None:
            provider.close()


def test_stale_revision_returns_409_even_when_list_element_was_removed(
    db_session, monkeypatch  # noqa: F811
):
    class _EcoStubProvider:
        def scope(self, context: TypeaheadContext) -> TypeaheadScope:
            return TypeaheadScope(supported=True, scope_digest="eco-scope", scope_data={}, scope_label="ECO")

        def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
            return [TypeaheadHit(locator="ECO:0000314", label="IDA", identifier="ECO:0000314")]

        def resolve(
            self,
            scope: TypeaheadScope,
            locator: str,
            *,
            secondary_locator: str | None = None,
        ):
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


def test_alliance_entity_and_reference_providers_registered_with_shared_client_pool():
    from agr_ai_curation_alliance.typeahead import (
        ALLIANCE_AGM_TYPEAHEAD_PROVIDER,
        ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER,
        ALLIANCE_GENE_TYPEAHEAD_PROVIDER,
        ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER,
        ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER,
    )
    from src.lib.curation_workspace.adapter_registry import build_curation_adapter_registry

    registry = build_curation_adapter_registry()
    assert registry.get_typeahead_provider("agr.alliance", "ontology_term_validation") is ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER
    assert registry.get_typeahead_provider("agr.alliance", "gene_validation") is ALLIANCE_GENE_TYPEAHEAD_PROVIDER
    assert registry.get_typeahead_provider("agr.alliance", "allele_validation") is ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER
    assert registry.get_typeahead_provider("agr.alliance", "agm_validation") is ALLIANCE_AGM_TYPEAHEAD_PROVIDER
    assert registry.get_typeahead_provider("agr.alliance", "reference_validation") is ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER
    # All five module singletons share one client container (bounded verify + search pools).
    shared = ALLIANCE_ONTOLOGY_TYPEAHEAD_PROVIDER._clients
    for provider in (
        ALLIANCE_GENE_TYPEAHEAD_PROVIDER,
        ALLIANCE_ALLELE_TYPEAHEAD_PROVIDER,
        ALLIANCE_AGM_TYPEAHEAD_PROVIDER,
        ALLIANCE_REFERENCE_TYPEAHEAD_PROVIDER,
    ):
        assert provider._clients is shared


def test_alliance_entity_typeahead_species_scope_cross_species_and_compact_allele():
    from agr_ai_curation_alliance.typeahead import AllianceEntityTypeaheadProvider

    search_calls: list[dict] = []
    exact_calls: list[dict] = []

    class _FakeEntityAPI:
        def autocomplete_entities(self, entity_type, query, **kwargs):
            search_calls.append({"entity_type": entity_type, "query": query, **kwargs})
            return [
                SimpleNamespace(
                    locator="FB:FBal0001815",
                    secondary_locator="AGRKB:101000000123456",
                    label="crb<sup>4</sup>",
                    identifier="FB:FBal0001815",
                    taxon_curie="NCBITaxon:7227",
                    synonyms=["crb4"],
                    details={},
                )
            ]

    class _FakeEntityDB:
        def get_entity_exact(self, identifier, **kwargs):
            exact_calls.append({"identifier": identifier, **kwargs})
            if kwargs.get("include_obsolete"):
                return SimpleNamespace(
                    id=1,
                    entity_type=kwargs["entity_type"],
                    curie="AGRKB:101000000123456",
                    primary_external_id=identifier,
                    symbol="crb<sup>4</sup>",
                    format_text="crb<up>4</up>",
                    taxon_curie="NCBITaxon:7227",
                    data_provider="FB",
                    obsolete=(identifier == "FB:FBal0000000"),
                    internal=False,
                )
            if kwargs.get("secondary_identifier") != "AGRKB:101000000123456":
                return None
            return SimpleNamespace(
                id=1,
                entity_type=kwargs["entity_type"],
                curie="AGRKB:101000000123456",
                primary_external_id="FB:FBal0001815",
                symbol="crb<sup>4</sup>",
                format_text="crb<up>4</up>",
                taxon_curie="NCBITaxon:7227",
                data_provider="FB",
                obsolete=False,
                internal=False,
            )

    fake_client = SimpleNamespace(api=_FakeEntityAPI(), db=_FakeEntityDB())
    allele_provider = AllianceEntityTypeaheadProvider("allele", client_factory=lambda: fake_client)

    # Default row-species scope (FB -> NCBITaxon:7227) with All species toggle OFF.
    fb_scope = allele_provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_subject_materialization",
            object_type="DiseaseAnnotation",
            value_path="disease_annotation_subject",
            literal_inputs={},
            row_inputs={"data_provider_hint": "FB"},
        )
    )
    assert fb_scope.supported is True
    assert fb_scope.scope_data["taxa"] == ["NCBITaxon:7227"]
    assert fb_scope.scope_toggle_label == "All species"
    assert fb_scope.scope_toggle_active is False
    assert fb_scope.scope_toggle_choice == "all"

    hits = allele_provider.search(fb_scope, "crb4", 15)
    assert len(hits) == 1
    assert hits[0].label == "crb<sup>4</sup>"
    assert hits[0].locator == "FB:FBal0001815"
    assert hits[0].secondary_locator == "AGRKB:101000000123456"
    assert search_calls[-1]["expand_compact_allele"] is True
    assert search_calls[-1]["taxa"] == ("NCBITaxon:7227",)

    resolved = allele_provider.resolve(
        fb_scope,
        "FB:FBal0001815",
        secondary_locator="AGRKB:101000000123456",
    )
    assert resolved is not None
    assert resolved["curie"] == "FB:FBal0001815"
    assert resolved["symbol"] == "crb<sup>4</sup>"
    assert exact_calls[-1]["secondary_identifier"] == "AGRKB:101000000123456"
    assert exact_calls[-1]["taxa"] == ("NCBITaxon:7227",)

    # Disagreement on secondary_locator fails closed.
    assert allele_provider.resolve(fb_scope, "FB:FBal0001815", secondary_locator="AGRKB:999") is None

    # Obsolete entity check_current surfaces warning.
    obs_check = allele_provider.check_current(fb_scope, {"subject_identifier": "FB:FBal0000000"})
    assert obs_check is not None and obs_check.status == "obsolete"

    # Cross-species with_gene_identifiers defaults to All species ON, with toggle to narrow to row species.
    gene_provider = AllianceEntityTypeaheadProvider("gene", client_factory=lambda: fake_client)
    cross_scope = gene_provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_with_gene_validation",
            object_type="DiseaseAnnotation",
            value_path="with_gene_identifiers[0]",
            literal_inputs={},
            row_inputs={"data_provider": "MGI"},
        )
    )
    assert cross_scope.scope_data["taxa"] == []
    assert cross_scope.scope_toggle_label == "All species"
    assert cross_scope.scope_toggle_active is True
    assert cross_scope.scope_toggle_choice == "narrow"

    narrowed = gene_provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.disease",
            binding_id="disease_with_gene_validation",
            object_type="DiseaseAnnotation",
            value_path="with_gene_identifiers[0]",
            literal_inputs={},
            row_inputs={"data_provider": "MGI"},
            scope_choice="narrow",
        )
    )
    assert narrowed.scope_data["taxa"] == ["NCBITaxon:10090"]
    assert narrowed.scope_toggle_active is False
    assert narrowed.scope_toggle_choice == "default"


def test_disease_subject_routed_typeahead_syncs_subject_type_and_lineage(
    db_session, monkeypatch  # noqa: F811
):
    from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack
    from agr_ai_curation_alliance.typeahead import AllianceEntityTypeaheadProvider
    from src.lib.curation_workspace import session_mutation_service as mutation_module
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.schemas.curation_workspace import (
        CurationEnvelopeFieldPatchOperation,
        CurationEnvelopeFieldPatchRequest,
    )

    pack = get_alliance_domain_pack("agr.alliance.disease")
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="disease",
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

    envelope = DomainEnvelope(
        envelope_id="env-dis-subj-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="dis-subj-1",
                object_type="DiseaseAnnotation",
                payload={
                    "data_provider": {"abbreviation": "FB", "mention": "FlyBase"},
                    "disease_annotation_subject": {
                        "subject_type": "gene",
                        "subject_identifier": "FB:FBgn0000370",
                        "subject_label": "crb",
                        "mention": "crb4",
                    },
                },
                metadata={},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="disease",
        ),
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="disease",
        object_id="dis-subj-1",
        envelope_id="env-dis-subj-1",
        envelope_revision=1,
        display_label="Disease row",
        normalized_payload={},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        CurationDraft(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="disease",
            version=1,
            title="Disease row",
            fields=[],
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    class _FakeAPI:
        def autocomplete_entities(self, entity_type, query, **kwargs):
            return [
                SimpleNamespace(
                    locator="FB:FBal0001815",
                    secondary_locator="AGRKB:101000000123456",
                    label="crb<sup>4</sup>",
                    identifier="FB:FBal0001815",
                    taxon_curie="NCBITaxon:7227",
                    synonyms=["crb4"],
                    details={},
                )
            ]

    class _FakeDB:
        def get_entity_exact(self, identifier, **kwargs):
            return SimpleNamespace(
                id=42,
                entity_type=kwargs["entity_type"],
                curie="AGRKB:101000000123456",
                primary_external_id="FB:FBal0001815",
                symbol="crb<sup>4</sup>",
                format_text="crb<up>4</up>",
                taxon_curie="NCBITaxon:7227",
                data_provider="FB",
                obsolete=False,
                internal=False,
            )

    fake_client = SimpleNamespace(api=_FakeAPI(), db=_FakeDB())
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "gene_validation", AllianceEntityTypeaheadProvider("gene", client_factory=lambda: fake_client))
    adapters.register_typeahead_provider("agr.alliance", "allele_validation", AllianceEntityTypeaheadProvider("allele", client_factory=lambda: fake_client))
    adapters.register_typeahead_provider("agr.alliance", "agm_validation", AllianceEntityTypeaheadProvider("agm", client_factory=lambda: fake_client))
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "disease-subject-secret")

    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-dis-subj-1",
            CurationTypeaheadRequest(
                object_id="dis-subj-1",
                field_path="disease_annotation_subject",
                query="crb4",
                route_choice="allele",
            ),
        )
    )
    assert [(r.value, r.label) for r in resp.available_routes] == [
        ("gene", "Gene"),
        ("allele", "Allele"),
        ("agm", "Affected genomic model"),
    ]
    assert resp.active_route == "allele"
    assert resp.scope_label == "Fruit fly (FB) alleles"
    token = resp.options[0].candidate_key

    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-dis-subj-1",
            object_id="dis-subj-1",
            field_path="disease_annotation_subject",
            expected_revision=1,
            candidate_key=token,
        )
    )
    assert pre_resolved["value"] == {
        "subject_identifier": "FB:FBal0001815",
        "subject_label": "crb<sup>4</sup>",
    }
    assert pre_resolved["companion_updates"] == {"disease_annotation_subject.subject_type": "allele"}

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        CurationEnvelopeFieldPatchRequest(
            session_id=str(session.id),
            envelope_id="env-dis-subj-1",
            object_id="dis-subj-1",
            expected_revision=1,
            operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path="disease_annotation_subject.subject_identifier",
            candidate_key=token,
        ),
        actor,
        pre_resolved_picker=pre_resolved,
    )

    stored = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-dis-subj-1").envelope_json)
    subj = stored.extracted_objects[0].payload["disease_annotation_subject"]
    assert subj["subject_type"] == "allele"
    assert subj["subject_identifier"] == "FB:FBal0001815"
    assert subj["subject_label"] == "crb<sup>4</sup>"
    assert subj["curator_override"]["verified_on_server"] is True
    lineage_obj = envelope.extracted_objects[0].model_copy(
        update={"metadata": {"validation_history": {"target_id": "tgt-dis-subj-1", "fields": {}}}}
    )
    lineage_res = apply_curator_field_patch(
        envelope.model_copy(update={"extracted_objects": [lineage_obj]}),
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dis-subj-1",
            expected_revision=1,
            object_id="dis-subj-1",
            field_path=pre_resolved["field_path"],
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before=pre_resolved["before"],
            value=pre_resolved["value"],
            verified_candidate_key=pre_resolved["verified_candidate_key"],
            verified_binding_id=pre_resolved["verified_binding_id"],
            companion_updates=pre_resolved["companion_updates"],
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert lineage_res.accepted
    lineage_paths = {c["path"] for c in lineage_res.envelope.history[-1].details["curator_value"]["changes"]}
    assert "disease_annotation_subject.subject_type" in lineage_paths
    assert "disease_annotation_subject.subject_identifier" in lineage_paths
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    assert ta.require_typeahead_picker(reg, stored, stored.extracted_objects[0], "disease_annotation_subject").verified(subj) is True


def test_gene_expression_reference_two_step_resolution_and_mirror(
    db_session, monkeypatch  # noqa: F811
):
    from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack
    from agr_ai_curation_alliance.typeahead import AllianceReferenceTypeaheadProvider
    from src.lib.curation_workspace import session_mutation_service as mutation_module
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.schemas.curation_workspace import (
        CurationEnvelopeFieldPatchOperation,
        CurationEnvelopeFieldPatchRequest,
    )

    pack = get_alliance_domain_pack("agr.alliance.gene_expression")
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="gene_expression",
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

    envelope = DomainEnvelope(
        envelope_id="env-expr-ref-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="expr-1",
                object_type="GeneExpressionAnnotation",
                payload={
                    "single_reference": {
                        "reference_id": None,
                        "curie": None,
                        "title": None,
                        "mention": "Smith et al., 2024",
                    },
                    "expression_experiment": {
                        "single_reference": {
                            "reference_id": None,
                            "curie": None,
                            "title": None,
                        }
                    },
                },
                metadata={},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="gene_expression",
        ),
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="gene_expression",
        object_id="expr-1",
        envelope_id="env-expr-ref-1",
        envelope_revision=1,
        display_label="Expression row",
        normalized_payload={},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        CurationDraft(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="gene_expression",
            version=1,
            title="Expression row",
            fields=[],
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    ref_db_calls: list[dict] = []

    class _FakeRefAPI:
        def autocomplete_references(self, query, *, limit=15):
            return [
                SimpleNamespace(
                    locator="AGRKB:101000000999888",
                    secondary_locator="PMID:38123456",
                    label="Expression of crb in Drosophila embryos",
                    identifier="PMID:38123456",
                    details={
                        "title": "Expression of crb in Drosophila embryos",
                        "short_citation": "Smith et al., 2024",
                        "cross_references": ["PMID:38123456", "DOI:10.1000/test"],
                    },
                )
            ]

    class _FakeRefDB:
        def get_reference_exact(self, curie, **kwargs):
            ref_db_calls.append({"curie": curie, **kwargs})
            if curie != "AGRKB:101000000999888":
                return None
            return SimpleNamespace(
                reference_id=987654,
                curie="AGRKB:101000000999888",
                short_citation="Smith et al., 2024",
                cross_references=[],
                source="curation_db",
                obsolete=False,
            )

    fake_client = SimpleNamespace(api=_FakeRefAPI(), db=_FakeRefDB())
    ref_provider = AllianceReferenceTypeaheadProvider(client_factory=lambda: fake_client)
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "reference_validation", ref_provider)
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "expr-ref-secret")

    search_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-expr-ref-1",
            CurationTypeaheadRequest(
                object_id="expr-1",
                field_path="single_reference",
                query="38123456",
            ),
        )
    )
    assert search_resp.status == "ok"
    assert search_resp.options[0].identifier == "PMID:38123456"
    assert "Smith et al., 2024" in str(search_resp.options[0].details.get("subtitle"))
    assert "AGRKB:101000000999888" in str(search_resp.options[0].details.get("subtitle"))
    token = search_resp.options[0].candidate_key

    # Two-step save-time resolution: exact curation-db integer reference.id + canonical literature metadata.
    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-expr-ref-1",
            object_id="expr-1",
            field_path="single_reference",
            expected_revision=1,
            candidate_key=token,
        )
    )
    assert ref_db_calls[-1]["curie"] == "AGRKB:101000000999888"
    assert ref_db_calls[-1]["include_obsolete"] is False
    assert pre_resolved["value"] == {
        "reference_id": 987654,
        "curie": "AGRKB:101000000999888",
        "title": "Expression of crb in Drosophila embryos",
    }

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        CurationEnvelopeFieldPatchRequest(
            session_id=str(session.id),
            envelope_id="env-expr-ref-1",
            object_id="expr-1",
            expected_revision=1,
            operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path="single_reference.reference_id",
            candidate_key=token,
        ),
        actor,
        pre_resolved_picker=pre_resolved,
    )

    stored = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-expr-ref-1").envelope_json)
    payload = stored.extracted_objects[0].payload
    assert payload["single_reference"]["reference_id"] == 987654
    assert isinstance(payload["single_reference"]["reference_id"], int)
    assert payload["single_reference"]["curie"] == "AGRKB:101000000999888"
    assert payload["single_reference"]["title"] == "Expression of crb in Drosophila embryos"
    # Experiment mirror updated cleanly alongside single_reference.
    mirror = payload["expression_experiment"]["single_reference"]
    assert mirror["reference_id"] == 987654
    assert mirror["curie"] == "AGRKB:101000000999888"
    assert mirror["title"] == "Expression of crb in Drosophila embryos"
    assert mirror["curator_override"]["verified_on_server"] is True
    # Lineage records both single_reference and mirrored expression_experiment.single_reference changes.
    lineage_obj = envelope.extracted_objects[0].model_copy(
        update={"metadata": {"validation_history": {"target_id": "tgt-expr-1", "fields": {}}}}
    )
    lineage_res = apply_curator_field_patch(
        envelope.model_copy(update={"extracted_objects": [lineage_obj]}),
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-expr-ref-1",
            expected_revision=1,
            object_id="expr-1",
            field_path=pre_resolved["field_path"],
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before=pre_resolved["before"],
            value=pre_resolved["value"],
            verified_candidate_key=pre_resolved["verified_candidate_key"],
            verified_binding_id=pre_resolved["verified_binding_id"],
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert lineage_res.accepted
    lineage_paths = {c["path"] for c in lineage_res.envelope.history[-1].details["curator_value"]["changes"]}
    assert "single_reference.reference_id" in lineage_paths
    assert "expression_experiment.single_reference.reference_id" in lineage_paths
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    assert ta.require_typeahead_picker(reg, stored, stored.extracted_objects[0], "single_reference").verified(payload["single_reference"]) is True

    # Fail closed if secondary PMID became obsolete / disappeared between search and save.
    assert ref_provider.resolve(
        ref_provider.scope(
            TypeaheadContext("agr.alliance.gene_expression", "source_reference_validation", "GeneExpressionAnnotation", "single_reference", {}, {})
        ),
        "AGRKB:101000000999888",
        secondary_locator="PMID:99999999",
    ) is None


def test_standalone_gene_root_level_typeahead_and_materialization(db_session, monkeypatch):  # noqa: F811
    from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack
    from agr_ai_curation_alliance.typeahead import AllianceEntityTypeaheadProvider
    from src.lib.curation_workspace import session_mutation_service as mutation_module
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.lib.domain_packs.materialization import (
        DomainPackMetadataReviewRowMaterializer,
        materialize_persisted_envelope_review_rows,
    )
    from src.schemas.curation_workspace import (
        CurationEnvelopeFieldPatchOperation,
        CurationEnvelopeFieldPatchRequest,
    )

    from src.schemas.domain_envelope import (
        FieldRef,
        ObjectRef,
        ValidationFinding,
        ValidationFindingSeverity,
        ValidationFindingStatus,
    )

    pack = get_alliance_domain_pack("gene")
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="gene",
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

    envelope = DomainEnvelope(
        envelope_id="env-gene-root-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="gene-1",
                object_type="gene_mention_evidence",
                payload={
                    "mention": "daf-16",
                    "gene_symbol": "daf-16",
                    "primary_external_id": "WB:WBGene00000912",
                    "taxon": "NCBITaxon:6239",
                    "taxon_hint": "NCBITaxon:6239",
                    "data_provider_hint": "WB",
                    "identity_resolution_notes": ["matched"],
                    "confidence": "high",
                    "evidence_record_id": "ev-1",
                    "verified_quote": "daf-16 regulates longevity",
                    "page": 1,
                    "section": "Abstract",
                    "chunk_id": "chunk-1",
                },
            )
        ],
        validation_findings=[
            ValidationFinding(
                finding_id="f-gene-id",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="gene-1", object_type="gene_mention_evidence"),
                    field_path="primary_external_id",
                ),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="validator_unresolved",
                message="Gene ID unresolved",
                details={"validation_metadata": {"validator_binding_id": "alliance_gene_reference_lookup"}},
            ),
            ValidationFinding(
                finding_id="f-gene-sym",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="gene-1", object_type="gene_mention_evidence"),
                    field_path="gene_symbol",
                ),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="validator_unresolved",
                message="Gene symbol unresolved",
                details={"validation_metadata": {"validator_binding_id": "alliance_gene_reference_lookup"}},
            ),
            ValidationFinding(
                finding_id="f-gene-obj",
                object_ref=ObjectRef(object_id="gene-1", object_type="gene_mention_evidence"),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="validator_unresolved",
                message="Gene validation incomplete",
                details={
                    "validation_metadata": {"validator_binding_id": "alliance_gene_reference_lookup"},
                    "validation_request": {
                        "expected_result_fields": {
                            "curie": "primary_external_id",
                            "symbol": "gene_symbol",
                            "taxon": "taxon",
                        }
                    },
                    "validation_result": {
                        "field_resolution_statuses": {
                            "primary_external_id": "not_found",
                            "gene_symbol": "not_found",
                            "taxon": "not_found",
                        }
                    },
                },
            ),
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="gene",
        ),
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="gene",
        object_id="gene-1",
        envelope_id="env-gene-root-1",
        envelope_revision=1,
        display_label="daf-16",
        normalized_payload={},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        CurationDraft(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="gene",
            version=1,
            title="daf-16",
            fields=[],
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    class _FakeGeneAPI:
        def autocomplete_entities(self, entity_type, query, **kwargs):
            return [
                SimpleNamespace(
                    locator="WB:WBGene00000913",
                    secondary_locator="AGRKB:101000000000913",
                    label="daf-18",
                    identifier="WB:WBGene00000913",
                    taxon_curie="NCBITaxon:6239",
                    synonyms=["PTEN"],
                    details={},
                )
            ]

    class _FakeGeneDB:
        def get_entity_exact(self, identifier, **kwargs):
            return SimpleNamespace(
                id=913,
                entity_type="gene",
                curie="AGRKB:101000000000913",
                primary_external_id="WB:WBGene00000913",
                symbol="daf-18",
                format_text="daf-18",
                taxon_curie="NCBITaxon:6239",
                data_provider="WB",
                obsolete=False,
                internal=False,
            )

    fake_client = SimpleNamespace(api=_FakeGeneAPI(), db=_FakeGeneDB())
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "gene_validation", AllianceEntityTypeaheadProvider("gene", client_factory=lambda: fake_client))
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "gene-root-secret")

    review = materialize_persisted_envelope_review_rows(
        db_session,
        "env-gene-root-1",
        materializer=DomainPackMetadataReviewRowMaterializer(pack.metadata),
    )
    assert review.rows[0].metadata["typeahead_picker_paths"] == [""]

    # Unsigned manual edit on root gene identity MUST be rejected.
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    with pytest.raises(HTTPException) as err:
        cv.reject_manual_picker_edit(
            reg, "gene_mention_evidence", "primary_external_id", envelope=envelope, obj=envelope.extracted_objects[0]
        )
    assert err.value.status_code == 422

    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-gene-root-1",
            CurationTypeaheadRequest(object_id="gene-1", field_path="primary_external_id", query="daf-18"),
        )
    )
    assert resp.status == "ok"
    assert resp.scope_label == "Worm (NCBITaxon:6239) genes"
    token = resp.options[0].candidate_key

    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-gene-root-1",
            object_id="gene-1",
            field_path="primary_external_id",
            expected_revision=1,
            candidate_key=token,
        )
    )
    assert pre_resolved["value"] == {
        "primary_external_id": "WB:WBGene00000913",
        "gene_symbol": "daf-18",
        "taxon": "NCBITaxon:6239",
    }

    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        CurationEnvelopeFieldPatchRequest(
            session_id=str(session.id),
            envelope_id="env-gene-root-1",
            object_id="gene-1",
            expected_revision=1,
            operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path="primary_external_id",
            candidate_key=token,
        ),
        {"sub": "curator-1", "email": "curator@example.org"},
        pre_resolved_picker=pre_resolved,
    )
    stored = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-gene-root-1").envelope_json)
    stored_obj = stored.extracted_objects[0]
    assert stored_obj.payload["primary_external_id"] == "WB:WBGene00000913"
    assert stored_obj.payload["gene_symbol"] == "daf-18"
    assert ta.require_typeahead_picker(reg, stored, stored_obj, "primary_external_id").verified(stored_obj.payload) is True
    # All root-level identity AND object-level validator findings MUST settle to RESOLVED.
    assert stored.validation_findings
    assert all(f.status is ValidationFindingStatus.RESOLVED for f in stored.validation_findings)


def test_standalone_allele_mirrored_review_row_typeahead_and_non_identity_leaf_policy(
    db_session, monkeypatch  # noqa: F811
):
    from agr_ai_curation_alliance.domain_packs.loader import get_alliance_domain_pack
    from agr_ai_curation_alliance.typeahead import AllianceEntityTypeaheadProvider
    from src.lib.curation_workspace import session_mutation_service as mutation_module
    from src.lib.curation_workspace.models import DomainEnvelopeModel
    from src.lib.domain_packs.materialization import (
        DomainPackMetadataReviewRowMaterializer,
        materialize_persisted_envelope_review_rows,
    )
    from src.schemas.curation_workspace import (
        CurationEnvelopeFieldPatchOperation,
        CurationEnvelopeFieldPatchRequest,
    )
    from src.schemas.domain_envelope import (
        FieldRef,
        ObjectRef,
        ValidationFinding,
        ValidationFindingSeverity,
        ValidationFindingStatus,
    )

    pack = get_alliance_domain_pack("agr.alliance.allele")
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="allele",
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

    mention_obj = CuratableObjectEnvelope(
        object_id="mention-1",
        object_type="AlleleMention",
        payload={
            "mention": {"text": "crb4"},
            "taxon": {"curie": "NCBITaxon:7227"},
            "allele": {
                "primary_external_id": "FB:FBal0000000",
                "allele_symbol": "old-crb",
                "taxon": "NCBITaxon:7227",
            },
        },
    )
    assoc_obj = CuratableObjectEnvelope(
        object_id="assoc-1",
        object_type="AllelePaperEvidenceAssociation",
        object_refs=[ObjectRef(object_id="mention-1", object_type="AlleleMention")],
        payload={
            "association_kind": "allele_paper_evidence",
            "allele_identifier": "FB:FBal0000000",
            "allele_label": "old-crb",
            "allele_taxon": "NCBITaxon:7227",
            "mention": "crb4",
            "rationale": "Studied allele",
        },
    )
    envelope = DomainEnvelope(
        envelope_id="env-allele-mirror-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[mention_obj, assoc_obj],
        validation_findings=[
            ValidationFinding(
                finding_id="f-allele-mention-text",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="mention-1", object_type="AlleleMention"),
                    field_path="mention.text",
                ),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="validator_unresolved",
                message="Allele mention unresolved",
                details={"validation_metadata": {"validator_binding_id": "allele_mention_reference_validation"}},
            ),
            ValidationFinding(
                finding_id="f-allele-id",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="mention-1", object_type="AlleleMention"),
                    field_path="allele.primary_external_id",
                ),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="validator_unresolved",
                message="Allele ID unresolved",
                details={"validation_metadata": {"validator_binding_id": "allele_mention_reference_validation"}},
            ),
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="allele",
        ),
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="allele",
        object_id="assoc-1",
        envelope_id="env-allele-mirror-1",
        envelope_revision=1,
        display_label="old-crb",
        normalized_payload={},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    db_session.add(
        CurationDraft(
            id=uuid4(),
            candidate_id=candidate.id,
            adapter_key="allele",
            version=1,
            title="old-crb",
            fields=[],
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    class _FakeAlleleAPI:
        def autocomplete_entities(self, entity_type, query, **kwargs):
            return [
                SimpleNamespace(
                    locator="FB:FBal0001815",
                    secondary_locator="AGRKB:101000000123456",
                    label="crb<sup>4</sup>",
                    identifier="FB:FBal0001815",
                    taxon_curie="NCBITaxon:7227",
                    synonyms=["crb4"],
                    details={},
                )
            ]

    class _FakeAlleleDB:
        def get_entity_exact(self, identifier, **kwargs):
            if kwargs.get("include_obsolete") and identifier == "FB:FBal0000000":
                return SimpleNamespace(
                    id=1,
                    entity_type="allele",
                    curie="AGRKB:101000000000000",
                    primary_external_id="FB:FBal0000000",
                    symbol="old-crb",
                    format_text="old-crb",
                    taxon_curie="NCBITaxon:7227",
                    data_provider="FB",
                    obsolete=True,
                    internal=False,
                )
            return SimpleNamespace(
                id=2,
                entity_type="allele",
                curie="AGRKB:101000000123456",
                primary_external_id="FB:FBal0001815",
                symbol="crb<sup>4</sup>",
                format_text="crb<up>4</up>",
                taxon_curie="NCBITaxon:7227",
                data_provider="FB",
                obsolete=False,
                internal=False,
            )

    fake_client = SimpleNamespace(api=_FakeAlleleAPI(), db=_FakeAlleleDB())
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "allele_validation", AllianceEntityTypeaheadProvider("allele", client_factory=lambda: fake_client))
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "allele-mirror-secret")

    review = materialize_persisted_envelope_review_rows(
        db_session,
        "env-allele-mirror-1",
        materializer=DomainPackMetadataReviewRowMaterializer(pack.metadata),
    )
    assoc_row = next(r for r in review.rows if r.object_id == "assoc-1")
    assert assoc_row.metadata["typeahead_picker_paths"] == [""]

    # Unsigned manual edit on BOTH mirrored AllelePaperEvidenceAssociation AND backing
    # AlleleMention.allele MUST be rejected (no free-text bypass of mirrored picker!).
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    with pytest.raises(HTTPException) as err:
        cv.reject_manual_picker_edit(
            reg, "AllelePaperEvidenceAssociation", "allele_identifier", envelope=envelope, obj=assoc_obj
        )
    assert err.value.status_code == 422
    with pytest.raises(HTTPException) as mention_err:
        cv.reject_manual_picker_edit(
            reg, "AlleleMention", "allele.primary_external_id", envelope=envelope, obj=mention_obj
        )
    assert mention_err.value.status_code == 422

    # Initial check_current reads allele_identifier and flags obsolete current allele.
    init_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-allele-mirror-1",
            CurationTypeaheadRequest(
                object_id="assoc-1",
                field_path="allele_identifier",
                query="",
                include_current_status=True,
            ),
        )
    )
    assert init_resp.current_status == "obsolete"
    assert "FB:FBal0000000" in (init_resp.current_warning or "")

    # Search, resolve, and save through _mirror_pass_through updates BOTH AlleleMention and AllelePaperEvidenceAssociation.
    search_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-allele-mirror-1",
            CurationTypeaheadRequest(object_id="assoc-1", field_path="allele_identifier", query="crb4"),
        )
    )
    token = search_resp.options[0].candidate_key
    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-allele-mirror-1",
            object_id="assoc-1",
            field_path="allele_identifier",
            expected_revision=1,
            candidate_key=token,
        )
    )
    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        CurationEnvelopeFieldPatchRequest(
            session_id=str(session.id),
            envelope_id="env-allele-mirror-1",
            object_id="assoc-1",
            expected_revision=1,
            operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path="allele_identifier",
            candidate_key=token,
        ),
        {"sub": "curator-1", "email": "curator@example.org"},
        pre_resolved_picker=pre_resolved,
    )
    stored = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-allele-mirror-1").envelope_json)
    stored_mention = next(o for o in stored.extracted_objects if o.object_id == "mention-1")
    stored_assoc = next(o for o in stored.extracted_objects if o.object_id == "assoc-1")
    assert stored_mention.payload["allele"]["primary_external_id"] == "FB:FBal0001815"
    assert stored_mention.payload["allele"]["allele_symbol"] == "crb<sup>4</sup>"
    assert stored_assoc.payload["allele_identifier"] == "FB:FBal0001815"
    assert stored_assoc.payload["allele_label"] == "crb<sup>4</sup>"
    assert stored_assoc.payload["allele_taxon"] == "NCBITaxon:7227"
    assert ta.require_typeahead_picker(reg, stored, stored_assoc, "allele_identifier").verified(stored_assoc.payload) is True
    # Mirrored selection MUST settle both allele identity findings AND the owning mention.text finding!
    assert stored.validation_findings
    assert all(f.status is ValidationFindingStatus.RESOLVED for f in stored.validation_findings)

    # Editable non-identity leaves on GeneExpressionAnnotation.single_reference (pmid, doi) MUST stay allowed.
    expr_reg, expr_env, expr_obj = _context(
        "gene_expression",
        "GeneExpressionAnnotation",
        {"single_reference": {"reference_id": 1, "curie": "AGRKB:1", "title": "Paper", "pmid": "PMID:1", "doi": "DOI:1"}},
    )
    cv.reject_manual_picker_edit(expr_reg, "GeneExpressionAnnotation", "single_reference.pmid", envelope=expr_env, obj=expr_obj)
    cv.reject_manual_picker_edit(expr_reg, "GeneExpressionAnnotation", "single_reference.doi", envelope=expr_env, obj=expr_obj)


def test_disease_subject_switch_flags_dependent_relation_scope_and_settles_unrouted_blocker():
    from src.lib.curation_workspace.session_submission_service import _finding_blocks_readiness
    from src.schemas.domain_envelope import (
        FieldRef,
        ValidationFinding,
        ValidationFindingSeverity,
        ValidationFindingStatus,
    )

    registry, envelope, obj = _context(
        "disease",
        "DiseaseAnnotation",
        {
            "data_provider": {"abbreviation": "MGI", "mention": "MGI"},
            "disease_annotation_subject": {
                "subject_type": "unknown",
                "subject_identifier": None,
                "subject_label": None,
                "mention": "Snca",
            },
            "disease_relation": {
                "id": "REL:model",
                "name": "is_model_of",
                "resolution_state": "resolved",
                "lookup_outcome": "matched",
            },
        },
    )
    envelope = envelope.model_copy(
        update={
            "validation_findings": [
                ValidationFinding(
                    finding_id="f-dis-unrouted",
                    field_ref=FieldRef(
                        object_ref=obj.to_object_ref(),
                        field_path="disease_annotation_subject.subject_type",
                    ),
                    severity=ValidationFindingSeverity.BLOCKER,
                    status=ValidationFindingStatus.OPEN,
                    code="selector_unrouted",
                    message="Subject type 'unknown' is unrouted.",
                    details={"validation_metadata": {"validator_binding_id": "disease_subject_materialization"}},
                )
            ]
        }
    )

    # Selecting a Gene subject settles selector_unrouted AND preserves 'is_model_of' while
    # opening a domain_envelope.dependent_scope_changed BLOCKER on disease_relation that
    # ACTUALLY blocks submission readiness (_finding_blocks_readiness == True)!
    res = apply_curator_field_patch(
        envelope,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=envelope.envelope_id,
            expected_revision=1,
            object_id=obj.object_id,
            field_path="disease_annotation_subject.subject_identifier",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_identifier": None, "subject_label": None},
            value={"subject_identifier": "MGI:1277151", "subject_label": "Snca"},
            verified_candidate_key="verified-gene-key",
            verified_binding_id="disease_subject_materialization",
            companion_updates={"disease_annotation_subject.subject_type": "gene"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert res.accepted, res.errors
    unrouted = next(f for f in res.envelope.validation_findings if f.finding_id == "f-dis-unrouted")
    assert unrouted.status is ValidationFindingStatus.RESOLVED
    assert res.envelope.extracted_objects[0].payload["disease_relation"]["name"] == "is_model_of"
    dep = [f for f in res.envelope.validation_findings if f.code == "domain_envelope.dependent_scope_changed"]
    assert len(dep) == 1
    assert dep[0].status is ValidationFindingStatus.OPEN
    assert dep[0].severity is ValidationFindingSeverity.BLOCKER
    assert _finding_blocks_readiness(dep[0]) is True
    assert dep[0].field_ref is not None
    assert dep[0].field_ref.field_path == "disease_relation"

    # Multi-hop switch allele -> gene -> agm -> allele MUST keep a single active finding
    # and resolve cleanly when returning to the original 'allele' scope!
    _, allele_env, allele_obj = _context(
        "disease",
        "DiseaseAnnotation",
        {
            "data_provider": {"abbreviation": "MGI", "mention": "MGI"},
            "disease_annotation_subject": {
                "subject_type": "allele",
                "subject_identifier": "MGI:1",
                "subject_label": "Snca<tm1>",
                "mention": "Snca",
            },
            "disease_relation": {
                "id": "REL:imp",
                "name": "is_implicated_in",
                "vocabulary": "Disease Relation",
                "resolution_state": "resolved",
                "lookup_outcome": "matched",
            },
        },
    )
    hop1 = apply_curator_field_patch(
        allele_env,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=allele_env.envelope_id,
            expected_revision=1,
            object_id=allele_obj.object_id,
            field_path="disease_annotation_subject.subject_identifier",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_identifier": "MGI:1", "subject_label": "Snca<tm1>"},
            value={"subject_identifier": "MGI:2", "subject_label": "Snca"},
            verified_candidate_key="k1",
            verified_binding_id="disease_subject_materialization",
            companion_updates={"disease_annotation_subject.subject_type": "gene"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert hop1.accepted
    hop2 = apply_curator_field_patch(
        hop1.envelope,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=allele_env.envelope_id,
            expected_revision=2,
            object_id=allele_obj.object_id,
            field_path="disease_annotation_subject.subject_identifier",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_identifier": "MGI:2", "subject_label": "Snca"},
            value={"subject_identifier": "MGI:3", "subject_label": "Snca-AGM"},
            verified_candidate_key="k2",
            verified_binding_id="disease_subject_materialization",
            companion_updates={"disease_annotation_subject.subject_type": "agm"},
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert hop2.accepted
    open_after_hop2 = [
        f
        for f in hop2.envelope.validation_findings
        if f.code == "domain_envelope.dependent_scope_changed" and f.status is ValidationFindingStatus.OPEN
    ]
    assert len(open_after_hop2) == 1
    hop3 = apply_curator_field_patch(
        hop2.envelope,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=allele_env.envelope_id,
            expected_revision=3,
            object_id=allele_obj.object_id,
            field_path="disease_annotation_subject.subject_identifier",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_identifier": "MGI:3", "subject_label": "Snca-AGM"},
            value={"subject_identifier": "MGI:1", "subject_label": "Snca<tm1>"},
            verified_candidate_key="k3",
            verified_binding_id="disease_subject_materialization",
            companion_updates={"disease_annotation_subject.subject_type": "allele"},
        ),
        current_revision=3,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert hop3.accepted
    assert all(
        f.status is ValidationFindingStatus.RESOLVED
        for f in hop3.envelope.validation_findings
        if f.code == "domain_envelope.dependent_scope_changed"
    )

    # Derived dependent-scope findings MUST be stripped by projection.derived_finding on rebuild,
    # and once disease_relation is replaced by a verified override for the new scope, repeated
    # flag_dependent_scope_changes calls MUST NOT emit or accumulate duplicate findings.
    from src.lib.domain_envelopes.patches import flag_dependent_scope_changes
    from src.lib.validation_history.projection import derived_finding

    assert derived_finding(dep[0]) is True
    assert dep[0].finding_id == f"dependent-scope:{obj.object_id}:disease_relation_cv_lookup:disease_relation"

    gene_env = hop1.envelope
    gene_obj = gene_env.extracted_objects[0]
    rel_picker = next(p for p in cv.picker_targets(registry, gene_env, gene_obj) if p.value_path == "disease_relation")
    from src.lib.domain_packs.input_selectors import binding_literal_inputs
    rel_scope = binding_literal_inputs(rel_picker.match)
    assert rel_scope is not None
    rel_identity = {"name": "is_implicated_in", "id": "REL:imp", "vocabulary": "Disease Relation"}
    rel_key = rel_picker.candidate_key(rel_scope, rel_identity)
    replaced = apply_curator_field_patch(
        gene_env,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=gene_env.envelope_id,
            expected_revision=2,
            object_id=gene_obj.object_id,
            field_path="disease_relation.name",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"name": "is_implicated_in", "id": "REL:imp", "vocabulary": "Disease Relation"},
            value=rel_identity,
            verified_candidate_key=rel_key,
            verified_binding_id=rel_picker.match.binding.binding_id,
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert replaced.accepted, replaced.errors
    stripped_env = replaced.envelope.model_copy(
        update={
            "validation_findings": [
                f for f in replaced.envelope.validation_findings if not derived_finding(f)
            ]
        }
    )
    for _ in range(3):
        stripped_env = flag_dependent_scope_changes(
            stripped_env,
            stripped_env.extracted_objects[0],
            prior_payload=allele_obj.payload,
            registry=registry,
            changed_paths={"disease_annotation_subject.subject_type"},
        )
    assert not any(
        f.code == "domain_envelope.dependent_scope_changed"
        for f in stripped_env.validation_findings
    )

    # Historical restoration (`restore_selected`) switching Allele -> Gene MUST retain the
    # dependent-scope blocker across `apply_overlays()` replay so submission remains blocked.
    from unittest.mock import patch as mock_patch
    from src.lib.validation_history import curator_authority

    vh_allele_obj = allele_obj.model_copy(
        update={
            "payload": {
                **allele_obj.payload,
                "disease_relation": {
                    "id": "REL:model",
                    "name": "is_model_of",
                    "vocabulary": "Disease Relation",
                    "resolution_state": "resolved",
                    "lookup_outcome": "matched",
                },
            },
            "metadata": {"validation_history": {"target_id": "t-dis-1", "fields": {}}},
        }
    )
    vh_allele_env = allele_env.model_copy(update={"extracted_objects": [vh_allele_obj]})
    restored_res = apply_curator_field_patch(
        vh_allele_env,
        registry.domain_pack,
        EnvelopeFieldPatch(
            envelope_id=vh_allele_env.envelope_id,
            expected_revision=1,
            object_id=vh_allele_obj.object_id,
            field_path="disease_annotation_subject.subject_identifier",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_identifier": "MGI:1", "subject_label": "Snca<tm1>"},
            value={"subject_identifier": "MGI:2", "subject_label": "Snca"},
            selected_value_action="restore_selected",
            selection_reference={"artifact_id": "art-1", "publication_id": "pub-1"},
            companion_updates={"disease_annotation_subject.subject_type": "gene"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert restored_res.accepted, restored_res.errors
    restore_body = restored_res.envelope.history[-1].details["curator_value"]
    assert restore_body["action"] == "restore_selected"
    with (
        mock_patch.object(curator_authority, "active_overlays", return_value=[(1, restore_body)]),
        mock_patch.object(curator_authority.store, "_require_active_target", return_value=None),
    ):
        replayed = curator_authority.apply_overlays(
            None, "art-1", vh_allele_env, {}, registry=registry
        )
    replayed_dep = [
        f
        for f in replayed.validation_findings
        if f.code == "domain_envelope.dependent_scope_changed" and f.status is ValidationFindingStatus.OPEN
    ]
    assert len(replayed_dep) == 1
    assert _finding_blocks_readiness(replayed_dep[0]) is True


def test_entity_and_reference_providers_fail_closed_on_missing_canonical_fields_and_respect_verify_limit(
    monkeypatch,
):
    from agr_ai_curation_alliance.typeahead import (
        AllianceEntityTypeaheadProvider,
        AllianceReferenceTypeaheadProvider,
    )

    # 1) Entity provider MUST NOT substitute canonical_id when symbol and format_text are both missing.
    fake_entity_db = SimpleNamespace(
        get_entity_exact=lambda identifier, **kw: SimpleNamespace(
            id=1,
            entity_type="gene",
            curie="AGRKB:101000000000001",
            primary_external_id="MGI:1",
            symbol=None,
            format_text=None,
            taxon_curie="NCBITaxon:10090",
            data_provider="MGI",
            obsolete=False,
            internal=False,
        )
    )
    entity_provider = AllianceEntityTypeaheadProvider(
        "gene", client_factory=lambda: SimpleNamespace(api=MagicMock(), db=fake_entity_db)
    )
    gene_scope = entity_provider.scope(
        TypeaheadContext("agr.alliance.disease", "disease_subject_materialization", "DiseaseAnnotation", "disease_annotation_subject", {}, {})
    )
    resolved_entity = entity_provider.resolve(gene_scope, "MGI:1")
    assert resolved_entity is not None
    assert resolved_entity["symbol"] is None
    assert resolved_entity["label"] is None

    # 2) Reference provider MUST NOT substitute short_citation for missing title, MUST pass
    # include_internal=False in check_current, and MUST respect WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS.
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS", "5")
    seen_ref_limits: list[int] = []
    seen_check_kwargs: list[dict] = []

    class _RefAPI:
        def autocomplete_references(self, query, *, limit=15):
            seen_ref_limits.append(limit)
            return [
                SimpleNamespace(
                    locator="AGRKB:101000000999888",
                    secondary_locator=None,
                    label="Smith et al., 2024",
                    identifier="AGRKB:101000000999888",
                    details={"title": None, "short_citation": "Smith et al., 2024", "cross_references": []},
                )
            ]

    class _RefDB:
        def get_reference_exact(self, curie, **kwargs):
            seen_check_kwargs.append(kwargs)
            return SimpleNamespace(
                reference_id=123,
                curie=curie,
                short_citation="Smith et al., 2024",
                obsolete=False,
            )

    ref_provider = AllianceReferenceTypeaheadProvider(
        client_factory=lambda: SimpleNamespace(api=_RefAPI(), db=_RefDB())
    )
    ref_scope = ref_provider.scope(
        TypeaheadContext("agr.alliance.gene_expression", "source_reference_validation", "GeneExpressionAnnotation", "single_reference", {}, {})
    )
    resolved_ref = ref_provider.resolve(ref_scope, "AGRKB:101000000999888")
    assert seen_ref_limits == [5]
    assert resolved_ref is not None
    assert resolved_ref["title"] is None
    assert resolved_ref["short_citation"] == "Smith et al., 2024"

    ref_provider.check_current(ref_scope, {"curie": "AGRKB:101000000999888"})
    assert seen_check_kwargs[-1]["include_internal"] is False
    assert seen_check_kwargs[-1]["include_obsolete"] is True
