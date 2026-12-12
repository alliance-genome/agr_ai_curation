"""Unit tests for domain-neutral live typeahead service."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import HTTPException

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
    provider.unsupported_reason = "Post-composed Entity-Quality phenotypes are not supported yet."
    unsup = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="eye"),
        )
    )
    assert unsup.status == "unsupported"
    assert "Post-composed" in (unsup.unsupported_reason or "")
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

    # 503 provider failure carrying fake SQL, sensitive markers, and curator text MUST be reported sanitized.
    provider.search_error = TypeaheadUnavailableError(
        "SELECT * FROM ontology WHERE cred_value='dummy_redact_marker' AND term='curator_private_query_xyz'"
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
    assert "dummy_redact_marker" not in serialized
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


def test_patch_envelope_field_rejects_unverified_typeahead_candidate_key(
    db_session, tmp_path, monkeypatch  # noqa: F811
):
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    patch_req = CurationEnvelopeFieldPatchRequest(
        session_id=str(session.id),
        envelope_id="env-ta-1",
        object_id="dis-1",
        expected_revision=1,
        operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        field_path="disease_term.curie",
        candidate_key="ta1.bad",
    )
    with pytest.raises(HTTPException) as exc:
        mutation_module.patch_envelope_field(db_session, session.id, patch_req, actor)
    assert exc.value.status_code == 422
