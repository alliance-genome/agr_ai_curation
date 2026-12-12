"""Unit tests for core live typeahead service and Alliance ontology typeahead adapter."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from agr_ai_curation_alliance.typeahead import AllianceOntologyTypeaheadProvider
from src.lib.curation_workspace import session_mutation_service as mutation_module
from src.lib.curation_workspace import session_validation_service as validation_module
from src.lib.curation_workspace import typeahead_service as ta
from src.lib.curation_workspace.adapter_registry import (
    CurationAdapterRegistry,
    TypeaheadContext,
    TypeaheadCurrentCheck,
    TypeaheadHit,
    TypeaheadRateLimitError,
    TypeaheadScope,
    TypeaheadUnavailableError,
)
from src.lib.domain_packs.loader import load_domain_pack_metadata
from src.lib.domain_packs.materialization import (
    DomainPackMetadataReviewRowMaterializer,
    materialize_persisted_envelope_review_rows,
)
from src.lib.domain_packs.registry import LoadedDomainPack
from src.lib.domain_packs.validation_registry import DomainPackValidationRegistry
from src.lib.curation_workspace.models import (
    CurationCandidate,
    CurationDraft,
    CurationReviewSession,
    DomainEnvelopeModel,
)
from src.lib.domain_envelopes.persistence import (
    DomainEnvelopeCheckpointRequest,
    write_domain_envelope_checkpoint,
)
from src.schemas.curation_workspace import (
    CurationCandidateSource,
    CurationCandidateStatus,
    CurationEnvelopeFieldPatchOperation,
    CurationEnvelopeFieldPatchRequest,
    CurationSessionStatus,
    CurationTypeaheadRequest,
)
from src.schemas.domain_envelope import CuratableObjectEnvelope, DomainEnvelope, DomainEnvelopeStatus
from tests.validation_history_unit_support import isolated_validation_history as isolated_validation_history
from tests.unit.lib.curation_workspace.test_envelope_field_patch_service import (
    _create_document,
    db_session,  # noqa: F401
)

pytestmark = pytest.mark.usefixtures("isolated_validation_history")


def _make_ontology_pack(tmp_path: Path) -> LoadedDomainPack:
    pack_path = tmp_path / "fixture.disease_typeahead"
    pack_path.mkdir()
    metadata_path = pack_path / "domain_pack.yaml"
    metadata_path.write_text(
        """
pack_id: fixture.disease_typeahead
display_name: Fixture Disease Typeahead
version: 0.1.0
metadata_api_version: 1.0.0
status: active
object_definitions:
  - object_type: DiseaseAssertion
    display_name: Disease assertion
    fields:
      - field_path: disease_term
        field_type: object
        metadata:
          display:
            id: curie
            label: name
            mention: mention
      - field_path: disease_term.curie
        field_type: string
        metadata:
          editable: true
      - field_path: disease_term.name
        field_type: string
        metadata:
          editable: true
metadata:
  validator_bindings:
    active:
      - binding_id: disease_term_lookup
        validator_agent:
          package_id: fixture
          agent_id: ontology_term_validation
        applies_to:
          object_types:
            - DiseaseAssertion
          field_paths:
            - disease_term.curie
            - disease_term.name
        input_fields:
          ontology_term_type:
            source: literal
            value: DOTerm
          curie:
            source: payload
            path: disease_term.curie
        expected_result_fields:
          curie: disease_term.curie
          label: disease_term.name
""".strip(),
        encoding="utf-8",
    )
    metadata = load_domain_pack_metadata(metadata_path)
    return LoadedDomainPack(
        pack_id=metadata.pack_id,
        display_name=metadata.display_name,
        version=metadata.version,
        pack_path=pack_path,
        metadata_path=metadata_path,
        metadata=metadata,
    )


def _create_ontology_envelope_fixture(db_session, pack: LoadedDomainPack):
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

    envelope = DomainEnvelope(
        envelope_id="env-ta-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="dis-1",
                object_type="DiseaseAssertion",
                payload={
                    "disease_term": {
                        "curie": "DOID:4052",
                        "name": "obsolete disease",
                        "resolution_state": "unresolved",
                        "lookup_outcome": "not_found",
                    }
                },
            )
        ],
    )
    checkpoint = write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="agr",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="disease_fixture",
        ),
    )
    assert checkpoint.revision == 1
    env_row = db_session.get(DomainEnvelopeModel, "env-ta-1")
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="disease_fixture",
        object_id="dis-1",
        envelope_id="env-ta-1",
        envelope_revision=1,
        display_label="obsolete disease",
        normalized_payload={"disease_term": {"curie": "DOID:4052", "name": "obsolete disease"}},
        candidate_metadata={},
        created_at=now,
        updated_at=now,
    )
    db_session.add(candidate)
    db_session.flush()
    draft = CurationDraft(
        id=uuid4(),
        candidate_id=candidate.id,
        adapter_key="disease_fixture",
        version=1,
        title="obsolete disease",
        fields=[
            {
                "field_key": "disease_term.curie",
                "label": "Disease CURIE",
                "value": "DOID:4052",
                "seed_value": "DOID:4052",
                "field_type": "string",
                "group_key": "disease_term",
                "group_label": "Disease",
                "order": 0,
                "required": True,
                "read_only": False,
                "dirty": False,
                "stale_validation": False,
                "evidence_anchor_ids": [],
                "metadata": {"source_field_path": "disease_term.curie"},
            },
            {
                "field_key": "disease_term.name",
                "label": "Disease Name",
                "value": "obsolete disease",
                "seed_value": "obsolete disease",
                "field_type": "string",
                "group_key": "disease_term",
                "group_label": "Disease",
                "order": 1,
                "required": True,
                "read_only": False,
                "dirty": False,
                "stale_validation": False,
                "evidence_anchor_ids": [],
                "metadata": {"source_field_path": "disease_term.name"},
            },
        ],
        created_at=now,
        updated_at=now,
    )
    db_session.add(draft)
    db_session.commit()
    return session, env_row, candidate


class _StubTypeaheadProvider:
    def __init__(self, *, supported: bool = True, unsupported_reason: str | None = None) -> None:
        self.supported = supported
        self.unsupported_reason = unsupported_reason
        self.search_calls: list[tuple[str, int]] = []
        self.resolve_calls: list[str] = []
        self.records: dict[str, dict[str, str]] = {
            "DOID:14330": {"curie": "DOID:14330", "label": "Parkinson's disease"},
        }
        self.search_error: Exception | None = None
        self.resolve_error: Exception | None = None

    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        if not self.supported:
            return TypeaheadScope(
                supported=False,
                scope_digest="unsupported-digest",
                unsupported_reason=self.unsupported_reason or "Unsupported test scope",
            )
        return TypeaheadScope(
            supported=True,
            scope_digest="doid-scope-digest",
            scope_data={"ontology_term_type": "DOTerm"},
            scope_label="Disease Ontology (DOID)",
        )

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        self.search_calls.append((query, limit))
        if self.search_error is not None:
            raise self.search_error
        if "parkinson" in query.lower() or "paralysis" in query.lower():
            return [
                TypeaheadHit(
                    locator="DOID:14330",
                    label="Parkinson's disease",
                    identifier="DOID:14330",
                    synonyms=("paralysis agitans",),
                    matched_synonym="paralysis agitans" if "paralysis" in query.lower() else None,
                    details={"curie": "DOID:14330"},
                )
            ]
        return []

    def resolve(self, scope: TypeaheadScope, locator: str):
        self.resolve_calls.append(locator)
        if self.resolve_error is not None:
            raise self.resolve_error
        return self.records.get(locator)

    def check_current(self, scope: TypeaheadScope, current_identity):
        if current_identity.get("curie") == "DOID:4052":
            return TypeaheadCurrentCheck(
                status="obsolete",
                warning="Current term DOID:4052 is obsolete. Select a replacement.",
            )
        return TypeaheadCurrentCheck(status="valid", warning=None)


def _wire_stub_provider(monkeypatch, pack: LoadedDomainPack, provider: _StubTypeaheadProvider):
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("fixture", "ontology_term_validation", provider)
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(ta, "resolve_curation_domain_pack_by_id", lambda _: pack)
    monkeypatch.setattr(
        "src.lib.curation_workspace.adapter_registry.resolve_curation_domain_pack_by_id",
        lambda _: pack,
    )
    monkeypatch.setattr(mutation_module, "resolve_curation_domain_pack_by_id", lambda _: pack)
    monkeypatch.setattr(validation_module, "resolve_curation_domain_pack_by_id", lambda _: pack)
    monkeypatch.setattr("src.lib.curation_workspace.cv_lookup_service.load_curation_adapter_registry", lambda: adapters)
    return adapters


def test_typeahead_end_to_end_search_sign_verify_and_save(db_session, tmp_path, monkeypatch):  # noqa: F811
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS", "3")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "unit-test-secret-key")

    # Materialization projects deduplicated typeahead_picker_paths for the 2-leaf binding.
    review = materialize_persisted_envelope_review_rows(
        db_session, "env-ta-1", materializer=DomainPackMetadataReviewRowMaterializer(pack.metadata)
    )
    assert review.rows[0].metadata["typeahead_picker_paths"] == ["disease_term"]

    # Initial open with short query skips upstream search but flags obsolete current value.
    short_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(
                object_id="dis-1",
                field_path="disease_term.curie",
                query="pa",
                include_current_status=True,
            ),
        )
    )
    assert short_resp.status == "query_too_short"
    assert short_resp.min_query_chars == 3
    assert short_resp.current_status == "obsolete"
    assert "DOID:4052" in (short_resp.current_warning or "")
    assert provider.search_calls == []

    # Live synonym search returns signed stateless candidate_key + synonym hint.
    ok_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(
                object_id="dis-1",
                field_path="disease_term.name",
                query="paralysis agitans",
            ),
        )
    )
    assert ok_resp.status == "ok"
    assert ok_resp.scope_label == "Disease Ontology (DOID)"
    assert len(ok_resp.options) == 1
    opt = ok_resp.options[0]
    assert opt.candidate_key.startswith("ta1.")
    assert opt.label == "Parkinson's disease"
    assert opt.identifier == "DOID:14330"
    assert opt.matched_synonym == "paralysis agitans"

    # Tampered signature is rejected with 422.
    with pytest.raises(HTTPException) as bad_sig:
        asyncio.run(
            ta.resolve_typeahead_selection(
                db_session,
                session.id,
                "env-ta-1",
                object_id="dis-1",
                field_path="disease_term.curie",
                expected_revision=1,
                candidate_key=opt.candidate_key[:-4] + "AAAA",
            )
        )
    assert bad_sig.value.status_code == 422

    # Valid selection runs exact DB lookup and atomically replaces both curie + name.
    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-ta-1",
            object_id="dis-1",
            field_path="disease_term.curie",
            expected_revision=1,
            candidate_key=opt.candidate_key,
        )
    )
    assert provider.resolve_calls == ["DOID:14330"]
    assert pre_resolved["value"] == {"curie": "DOID:14330", "name": "Parkinson's disease"}
    assert not pre_resolved["verified_candidate_key"].startswith("ta1.")

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    patch_req = CurationEnvelopeFieldPatchRequest(
        session_id=str(session.id),
        envelope_id="env-ta-1",
        object_id="dis-1",
        expected_revision=1,
        operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        field_path="disease_term.curie",
        candidate_key=opt.candidate_key,
    )
    patch_resp = mutation_module.patch_envelope_field(
        db_session, session.id, patch_req, actor, pre_resolved_picker=pre_resolved
    )
    assert patch_resp.envelope_revision == 2
    assert patch_resp.value == {"curie": "DOID:14330", "name": "Parkinson's disease"}

    stored_env = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-ta-1").envelope_json)
    stored_obj = stored_env.extracted_objects[0]
    assert stored_obj.payload["disease_term"]["curator_override"]["verified_on_server"] is True
    assert stored_obj.payload["disease_term"]["curator_override"]["selected_from"] == pre_resolved["verified_candidate_key"]

    # TypeaheadTarget.verified() re-verifies durably with ZERO network calls.
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    target = next(ta.typeahead_targets(reg, stored_env, stored_obj))
    calls_before = len(provider.resolve_calls)
    assert target.verified(stored_obj.payload["disease_term"]) is True
    assert len(provider.resolve_calls) == calls_before

    # Replaying old revision token fails cleanly with 409.
    with pytest.raises(HTTPException) as stale_err:
        asyncio.run(
            ta.resolve_typeahead_selection(
                db_session,
                session.id,
                "env-ta-1",
                object_id="dis-1",
                field_path="disease_term.curie",
                expected_revision=1,
                candidate_key=opt.candidate_key,
            )
        )
    assert stale_err.value.status_code == 409


def test_typeahead_kill_switch_unsupported_rate_limit_and_semaphore_fail_fast(
    db_session, tmp_path, monkeypatch  # noqa: F811
):
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)

    # Kill switch off -> 503 immediately.
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "false")
    with pytest.raises(HTTPException) as disabled_exc:
        asyncio.run(
            ta.search_typeahead(
                db_session,
                session.id,
                "env-ta-1",
                CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
            )
        )
    assert disabled_exc.value.status_code == 503
    assert disabled_exc.value.detail["error"] == "typeahead_disabled"
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")

    # Unsupported scope returns HTTP 200 status="unsupported" (distinct from no_match and 503).
    provider.supported = False
    provider.unsupported_reason = "ZFIN post-composed Entity-Quality phenotypes are not supported yet."
    unsup = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="eye"),
        )
    )
    assert unsup.status == "unsupported"
    assert "ZFIN" in (unsup.unsupported_reason or "")
    assert provider.search_calls == []
    provider.supported = True

    # Upstream 429 and 503 mapping.
    provider.search_error = TypeaheadRateLimitError("429")
    with pytest.raises(HTTPException) as rl_exc:
        asyncio.run(
            ta.search_typeahead(
                db_session,
                session.id,
                "env-ta-1",
                CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
            )
        )
    assert rl_exc.value.status_code == 429

    provider.search_error = TypeaheadUnavailableError("503")
    with pytest.raises(HTTPException) as unavail_exc:
        asyncio.run(
            ta.search_typeahead(
                db_session,
                session.id,
                "env-ta-1",
                CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
            )
        )
    assert unavail_exc.value.status_code == 503
    provider.search_error = None

    # Pre-dispatch semaphore saturation fails fast with 503 without calling provider.search.
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY", "1")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS", "25")

    async def _run_saturated():
        sem = ta._semaphore_for(ta._search_semaphores, 1)
        await sem.acquire()
        try:
            with pytest.raises(HTTPException) as busy_exc:
                await ta.search_typeahead(
                    db_session,
                    session.id,
                    "env-ta-1",
                    CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
                )
            assert busy_exc.value.status_code == 503
            assert busy_exc.value.detail["error"] == "typeahead_search_busy"
        finally:
            sem.release()

    calls_before = len(provider.search_calls)
    asyncio.run(_run_saturated())
    assert len(provider.search_calls) == calls_before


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

    # ECO enforces mandatory agr_eco_terms subset on both search and exact save.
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

    # ZFIN post-composed phenotypes explicitly report unsupported.
    zfin_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.phenotype",
            binding_id="phenotype_term_ontology_validator",
            object_type="PhenotypeAnnotation",
            value_path="phenotype_terms[0]",
            literal_inputs={
                "ontology_family": "phenotype",
                "provider_taxon_ontology_mappings": [
                    {"data_provider": "WB", "taxon_id": "NCBITaxon:6239", "ontology_term_type": "WBPhenotypeTerm"},
                    {"data_provider": "MGI", "taxon_id": "NCBITaxon:10090", "ontology_term_type": "MPTerm"},
                ],
            },
            row_inputs={"data_provider": "ZFIN", "taxon_id": "NCBITaxon:7955"},
        )
    )
    assert zfin_scope.supported is False
    assert "ZFIN" in (zfin_scope.unsupported_reason or "")

    # MGI phenotype resolves to MPTerm; GO cellular_component enforces namespace; UBERON slim enforces allowlist.
    mgi_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.phenotype",
            binding_id="phenotype_term_ontology_validator",
            object_type="PhenotypeAnnotation",
            value_path="phenotype_terms[0]",
            literal_inputs={
                "ontology_family": "phenotype",
                "provider_taxon_ontology_mappings": [
                    {"data_provider": "MGI", "taxon_id": "NCBITaxon:10090", "ontology_term_type": "MPTerm"},
                ],
            },
            row_inputs={"data_provider": "MGI", "taxon_id": "NCBITaxon:10090"},
        )
    )
    assert mgi_scope.supported is True
    assert mgi_scope.scope_data["ontology_term_type"] == "MPTerm"

    go_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.go",
            binding_id="go_term_validation",
            object_type="GOCuratableObject",
            value_path="go_term",
            literal_inputs={"ontology_family": "go"},
            row_inputs={"go_aspect": "cellular_component"},
        )
    )
    assert go_scope.supported is True
    assert go_scope.scope_data["namespace"] == "cellular_component"

    uberon_scope = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.gene_expression",
            binding_id="expression_anatomical_uberon_slim_validation",
            object_type="GeneExpressionAnnotation",
            value_path="expression_pattern.where_expressed.anatomical_structure_uberon_terms[0]",
            literal_inputs={
                "ontology_family": "uberon",
                "ontology_term_type": "UBERONTerm",
                "allowed_term_curies": ["UBERON:0001009", "UBERON:0000949"],
            },
            row_inputs={},
        )
    )
    assert uberon_scope.supported is True
    assert provider.resolve(uberon_scope, "UBERON:9999999") is None

    # Obsolete current term check flags obsolete terms clearly.
    fake_client.db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="DOID:4052", name="obsolete disease", namespace="disease_ontology", subsets=[], obsolete=True, internal=False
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
    check = provider.check_current(do_scope, {"curie": "DOID:4052", "name": "obsolete disease"})
    assert check is not None
    assert check.status == "obsolete"
    assert "DOID:4052" in (check.warning or "")

    # Internal current term check flags internal terms as unverified.
    fake_client.db.get_ontology_term_exact.return_value = SimpleNamespace(
        curie="DOID:9999", name="internal term", namespace="disease_ontology", subsets=[], obsolete=False, internal=True
    )
    internal_check = provider.check_current(do_scope, {"curie": "DOID:9999", "name": "internal term"})
    assert internal_check is not None
    assert internal_check.status == "unverified"
    assert "internal" in (internal_check.warning or "").lower()

    # FB anatomy matches agr_curation_api.db_methods.search_anatomy_terms (UBERONTerm).
    fb_anatomy = provider.scope(
        TypeaheadContext(
            domain_pack_id="agr.alliance.gene_expression",
            binding_id="expression_anatomical_structure_validation",
            object_type="GeneExpressionAnnotation",
            value_path="expression_pattern.where_expressed.anatomical_structure",
            literal_inputs={"ontology_family": "anatomy", "lookup_method": "search_anatomy_terms"},
            row_inputs={"data_provider": "FB"},
        )
    )
    assert fb_anatomy.supported is True
    assert fb_anatomy.scope_data["ontology_term_type"] == "UBERONTerm"


def test_alliance_phenotype_requires_matching_provider_and_taxon_pair():
    provider = AllianceOntologyTypeaheadProvider(client_factory=MagicMock)
    mappings = [
        {"data_provider": "WB", "taxon_id": "NCBITaxon:6239", "ontology_term_type": "WBPhenotypeTerm"},
        {"data_provider": "MGI", "taxon_id": "NCBITaxon:10090", "ontology_term_type": "MPTerm"},
    ]

    def _scope(data_provider, taxon_id):
        return provider.scope(
            TypeaheadContext(
                domain_pack_id="agr.alliance.phenotype",
                binding_id="phenotype_term_ontology_validator",
                object_type="PhenotypeAnnotation",
                value_path="phenotype_terms[0]",
                literal_inputs={
                    "ontology_family": "phenotype",
                    "provider_taxon_ontology_mappings": mappings,
                },
                row_inputs={"data_provider": data_provider, "taxon_id": taxon_id},
            )
        )

    # Contradictory and incomplete pairs MUST be unsupported.
    assert _scope("WB", "NCBITaxon:10090").supported is False
    assert _scope("FB", "NCBITaxon:6239").supported is False
    assert _scope("WB", None).supported is False
    assert _scope(None, "NCBITaxon:6239").supported is False
    assert _scope(None, None).supported is False

    # Valid matching pairs resolve cleanly.
    wb_scope = _scope("WB", "NCBITaxon:6239")
    assert wb_scope.supported is True
    assert wb_scope.scope_data["ontology_term_type"] == "WBPhenotypeTerm"
    mgi_scope = _scope("MGI", "NCBITaxon:10090")
    assert mgi_scope.supported is True
    assert mgi_scope.scope_data["ontology_term_type"] == "MPTerm"


def test_alliance_uberon_slim_uses_direct_exact_db_lookup_and_caches(monkeypatch):
    import concurrent.futures
    import threading

    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", "2")
    monkeypatch.setenv("WORKSPACE_CV_CACHE_TTL_SECONDS", "300")
    fake_client = MagicMock()
    # Match real agr_curation_api_client 0.18.0 ExactOntologyTermRecord (NO synonyms attribute).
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
    # Synonyms come from DatabaseMethods.get_ontology_term (OntologyTermResult).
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

    # Concurrent cold callers MUST coalesce into a single slim cache fill.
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

    # WORKSPACE_CV_CACHE_TTL_SECONDS=0 disables caching completely (both reads and writes).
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
        # Save verification MUST succeed immediately on its dedicated pool while search DB is occupied.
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


def test_multi_worker_requires_shared_signing_secret(db_session, tmp_path, monkeypatch):  # noqa: F811
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.delenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", raising=False)

    for worker_env in ("BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"):
        for clear_var in ("BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"):
            monkeypatch.delenv(clear_var, raising=False)
        monkeypatch.setenv(worker_env, "2")
        with pytest.raises(HTTPException) as exc:
            asyncio.run(
                ta.search_typeahead(
                    db_session,
                    session.id,
                    "env-ta-1",
                    CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
                )
            )
        assert exc.value.status_code == 503
        assert exc.value.detail["error"] == "typeahead_misconfigured"

    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "shared-worker-secret")
    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
        )
    )
    assert resp.status == "ok"


def test_typeahead_request_payload_limits_are_env_configurable(monkeypatch):
    from pydantic import ValidationError

    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS", "10")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS", "5")
    with pytest.raises(ValidationError):
        CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="x" * 11)
    with pytest.raises(ValidationError):
        CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="ok", scope_choice="abcdef")
    valid = CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="x" * 10, scope_choice="abcde")
    assert valid.query == "x" * 10
    assert valid.scope_choice == "abcde"


def test_typeahead_sentry_reporting_sanitizes_provider_errors_and_skips_rate_limits(
    db_session, tmp_path, monkeypatch  # noqa: F811
):
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "unit-secret")

    reported: list[tuple[Exception, dict]] = []
    monkeypatch.setattr(
        ta,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)),
    )

    # 503 provider failure carrying fake SQL, credentials, and curator text MUST be reported sanitized.
    provider.search_error = TypeaheadUnavailableError(
        "SELECT * FROM ontology WHERE password='supersecret_pw' AND term='curator_private_query_xyz'"
    )
    with pytest.raises(HTTPException) as exc_503:
        asyncio.run(
            ta.search_typeahead(
                db_session,
                session.id,
                "env-ta-1",
                CurationTypeaheadRequest(
                    object_id="dis-1",
                    field_path="disease_term",
                    query="curator_private_query_xyz",
                ),
            )
        )
    assert exc_503.value.status_code == 503
    assert len(reported) == 1
    reported_exc, reported_meta = reported[0]
    serialized = f"{reported_exc!r} {reported_meta!r}"
    assert "SELECT *" not in serialized
    assert "supersecret_pw" not in serialized
    assert "curator_private_query_xyz" not in serialized
    assert reported_meta["component"] == "curation_workspace_typeahead"

    # 429 rate limits must NOT be reported as unexpected Sentry errors.
    reported.clear()
    provider.search_error = TypeaheadRateLimitError("429")
    with pytest.raises(HTTPException) as exc_429:
        asyncio.run(
            ta.search_typeahead(
                db_session,
                session.id,
                "env-ta-1",
                CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
            )
        )
    assert exc_429.value.status_code == 429
    assert reported == []


def test_manual_patch_rejected_on_supported_typeahead_and_allowed_on_unsupported(
    db_session, tmp_path, monkeypatch  # noqa: F811
):
    from src.lib.curation_workspace import cv_lookup_service as cv

    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    manual_patch = CurationEnvelopeFieldPatchRequest(
        session_id=str(session.id),
        envelope_id="env-ta-1",
        object_id="dis-1",
        expected_revision=1,
        operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        field_path="disease_term.curie",
        value={"curie": "DOID:14330", "name": "Parkinson's disease"},
    )
    # Unsigned manual edit on a supported typeahead field MUST be rejected with 422.
    with pytest.raises(HTTPException) as manual_err:
        mutation_module.patch_envelope_field(db_session, session.id, manual_patch, actor)
    assert manual_err.value.status_code == 422

    # When curator_override_allowed is False, even an unsupported row scope MUST refuse manual edits
    # cleanly (422) rather than letting them into an impossible submission state.
    provider.supported = False
    stored_env = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-ta-1").envelope_json)
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    assert reg.bindings[0].curator_override_allowed is False
    with pytest.raises(HTTPException) as unsupported_refused:
        cv.reject_manual_picker_edit(
            reg,
            "DiseaseAssertion",
            "disease_term.curie",
            envelope=stored_env,
            obj=stored_env.extracted_objects[0],
        )
    assert unsupported_refused.value.status_code == 422

    # When curator_override_allowed is True AND the row scope is unsupported, manual override is allowed.
    object.__setattr__(reg.bindings[0], "curator_override_allowed", True)
    cv.reject_manual_picker_edit(
        reg,
        "DiseaseAssertion",
        "disease_term.curie",
        envelope=stored_env,
        obj=stored_env.extracted_objects[0],
    )


def test_stale_revision_returns_409_even_when_list_element_was_removed(
    db_session, monkeypatch  # noqa: F811
):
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

    provider = _StubTypeaheadProvider()
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("agr.alliance", "ontology_term_validation", provider)
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "list-secret")

    # Search at revision 1 for element index [1].
    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-list-1",
            CurationTypeaheadRequest(
                object_id="dis-1",
                field_path="evidence_code_curies[1].curie",
                query="parkinson",
            ),
        )
    )
    token_v1 = resp.options[0].candidate_key

    # Concurrently remove element [1] at revision 2.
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

    # Saving the revision-1 token for now-removed index [1] MUST return 409 (not 422).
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
