"""Unit tests for domain-neutral live typeahead service."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from src.api import curation_workspace as api
from src.lib.curation_workspace import cv_lookup_service as cv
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
from src.lib.domain_envelopes.patches import (
    EnvelopeFieldPatch,
    EnvelopeFieldPatchOperation,
    apply_curator_field_patch,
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


def _create_ontology_envelope_fixture(db, pack: LoadedDomainPack):
    now = datetime.now(timezone.utc)
    doc = _create_document(db)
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
    db.add(session)
    db.flush()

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
        db,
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
    env_row = db.get(DomainEnvelopeModel, "env-ta-1")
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
    db.add(candidate)
    db.flush()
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
    db.add(draft)
    db.commit()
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

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ):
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


@pytest.mark.parametrize("expected_revision, token_revision", [(2, 1), (1, 2)])
def test_typeahead_checks_stale_revision_before_object_lookup(
    db_session,  # noqa: F811
    tmp_path,
    expected_revision,
    token_revision,
):
    session, _, _ = _create_ontology_envelope_fixture(db_session, _make_ontology_pack(tmp_path))
    with pytest.raises(HTTPException) as error:
        ta._load_target_for_request(
            db_session, session.id, "env-ta-1", "missing", "disease_term.curie",
            expected_revision=expected_revision, token_revision=token_revision, release_read_tx=True,
        )
    assert db_session.in_transaction() is False
    assert error.value.status_code == 409
    assert error.value.detail == "Envelope revision changed. Please re-run your lookup selection."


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
    assert db_session.in_transaction() is False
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
    assert db_session.in_transaction() is False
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

    # The kill switch takes precedence over missing multiworker configuration.
    with monkeypatch.context() as disabled, pytest.raises(HTTPException) as disabled_exc:
        disabled.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "false")
        disabled.setenv("BACKEND_WORKERS", "2")
        disabled.delenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", raising=False)
        report = Mock()
        disabled.setattr(ta, "report_runtime_exception", report)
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
    report.assert_not_called()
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


@pytest.mark.parametrize("worker_env", ["BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"])
@pytest.mark.parametrize("reporter_raises", [False, True])
def test_multi_worker_requires_shared_signing_secret(
    db_session, monkeypatch, caplog, worker_env, reporter_raises  # noqa: F811
):
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.delenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", raising=False)
    for name in ("BACKEND_WORKERS", "WEB_CONCURRENCY", "UVICORN_WORKERS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(worker_env, "2")
    report = Mock(side_effect=RuntimeError("private-reporter-secret") if reporter_raises else None)
    monkeypatch.setattr(ta, "report_runtime_exception", report)
    session_id = uuid4()
    request = CurationTypeaheadRequest(object_id="private-object", field_path="private_field", query="private-query")

    with pytest.raises(HTTPException) as exc:
        asyncio.run(api.review_typeahead_search(session_id, "private-envelope", request, db_session))

    assert exc.value.status_code == 503
    assert exc.value.detail == {
        "error": "typeahead_misconfigured",
        "message": "WORKSPACE_TYPEAHEAD_SIGNING_SECRET must be configured when running multiple backend workers.",
    }
    report.assert_called_once()
    (error,) = report.call_args.args
    assert isinstance(error, RuntimeError)
    assert str(error) == "Multiworker typeahead requires a shared signing secret."
    assert error.__traceback__ is not None
    assert error.__cause__ is error.__context__ is None
    assert report.call_args.kwargs == {
        "component": "curation_workspace_typeahead",
        "operation": "typeahead_misconfigured",
        "context": {"multiworker": True},
        "fingerprint": ["curation_workspace_typeahead", "typeahead_misconfigured"],
        "include_request": False,
    }
    captured = f"{report.call_args!r} {caplog.text}"
    for marker in (
        str(session_id),
        "private-envelope",
        request.object_id,
        request.field_path,
        request.query,
        "private-reporter-secret",
    ):
        assert marker not in captured
    if reporter_raises:
        warnings = [record for record in caplog.records if record.name == ta.__name__]
        assert len(warnings) == 1
        assert warnings[0].sentry_skip_event is True


@pytest.mark.parametrize("workers, secret", [("2", "shared-worker-secret"), ("1", "")])
def test_valid_signing_configuration_is_quiet(db_session, tmp_path, monkeypatch, workers, secret):  # noqa: F811
    pack = _make_ontology_pack(tmp_path)
    session, _, _ = _create_ontology_envelope_fixture(db_session, pack)
    provider = _StubTypeaheadProvider()
    _wire_stub_provider(monkeypatch, pack, provider)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("BACKEND_WORKERS", workers)
    monkeypatch.delenv("WEB_CONCURRENCY", raising=False)
    monkeypatch.delenv("UVICORN_WORKERS", raising=False)
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", secret)
    report = Mock()
    monkeypatch.setattr(ta, "report_runtime_exception", report)
    resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-ta-1",
            CurationTypeaheadRequest(object_id="dis-1", field_path="disease_term", query="parkinson"),
        )
    )
    assert resp.status == "ok"
    report.assert_not_called()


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


def _make_routed_and_optional_pack(tmp_path: Path) -> LoadedDomainPack:
    pack_dir = tmp_path / "demo_routed_pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = pack_dir / "domain_pack.yaml"
    metadata_path.write_text(
        """
pack_id: demo.routed.pack
display_name: Demo Routed Pack
version: 1.0.0
metadata_api_version: 1.0.0
status: active
enum_definitions:
  - enum_id: DemoSubjectKind
    display_name: Demo Subject Kind
    values:
      - value: kind_a
        label: Kind Alpha
      - value: kind_b
        label: Kind Beta
      - value: unknown
        label: Unknown
object_definitions:
  - object_type: RoutedRecord
    display_name: Routed Record
    fields:
      - field_path: subject
        field_type: object
        metadata:
          display:
            id: subject_id
            label: subject_label
            mention: mention
      - field_path: subject.subject_id
        field_type: string
        metadata:
          editable: true
      - field_path: subject.subject_label
        field_type: string
        metadata:
          editable: true
      - field_path: subject.subject_kind
        field_type: enum
        enum_ref: DemoSubjectKind
        metadata:
          protected: true
      - field_path: subject.mention
        field_type: string
      - field_path: citation
        field_type: object
        metadata:
          display:
            id: primary_id
            mention: mention
            validated:
              - alt_id
      - field_path: citation.primary_id
        field_type: string
        metadata:
          editable: true
      - field_path: citation.alt_id
        field_type: string
        metadata:
          editable: true
      - field_path: citation.mention
        field_type: string
metadata:
  validator_bindings:
    active:
      - binding_id: routed_subject_lookup
        display_name: Routed subject lookup
        applies_to:
          object_types:
            - RoutedRecord
          field_paths:
            - subject.subject_id
            - subject.subject_kind
        route_by:
          source: payload
          path: subject.subject_kind
        routes:
          kind_a:
            validator_agent:
              package_id: demo.pkg
              agent_id: kind_a_validator
            input_fields:
              mention:
                source: payload
                path: subject.mention
            expected_result_fields:
              code: subject.subject_id
              name: subject.subject_label
          kind_b:
            validator_agent:
              package_id: demo.pkg
              agent_id: kind_b_validator
            input_fields:
              mention:
                source: payload
                path: subject.mention
            expected_result_fields:
              beta_id: subject.subject_id
              beta_label: subject.subject_label
        curator_override:
          allowed: true
      - binding_id: optional_citation_lookup
        display_name: Citation lookup
        validator_agent:
          package_id: demo.pkg
          agent_id: citation_validator
        applies_to:
          object_types:
            - RoutedRecord
          field_paths:
            - citation.primary_id
        input_fields:
          mention:
            source: payload
            path: citation.mention
        expected_result_fields:
          primary_id: citation.primary_id
        optional_result_fields:
          alt_id: citation.alt_id
        curator_override:
          allowed: false
""".strip(),
        encoding="utf-8",
    )
    loaded_meta = load_domain_pack_metadata(metadata_path)
    return LoadedDomainPack(
        pack_id=loaded_meta.pack_id,
        display_name=loaded_meta.display_name,
        version=loaded_meta.version,
        pack_path=pack_dir,
        metadata_path=metadata_path,
        metadata=loaded_meta,
    )


class _RoutedScopeStubProvider:
    def __init__(self, prefix: str, *, id_key: str, label_key: str) -> None:
        self.prefix = prefix
        self.id_key = id_key
        self.label_key = label_key
        self.resolved_secondary: list[str | None] = []

    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        all_mode = context.scope_choice == "all"
        digest = f"{self.prefix}:{'all' if all_mode else 'default'}"
        return TypeaheadScope(
            supported=True,
            scope_digest=digest,
            scope_data={"mode": "all" if all_mode else "default"},
            scope_label=f"All {self.prefix}" if all_mode else f"Default {self.prefix}",
            scope_toggle_label="All scopes",
            scope_toggle_active=all_mode,
            scope_toggle_choice="default" if all_mode else "all",
        )

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        return [
            TypeaheadHit(
                locator=f"{self.prefix}:100",
                secondary_locator=f"SEC:{self.prefix}:100",
                label=f"{self.prefix}<sup>100</sup>",
                identifier=f"{self.prefix}:100",
                details={"subtitle": scope.scope_label},
            )
        ]

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ):
        self.resolved_secondary.append(secondary_locator)
        if secondary_locator != f"SEC:{self.prefix}:100":
            return None
        return {
            self.id_key: locator,
            self.label_key: f"{self.prefix}<sup>100</sup>",
        }

    def check_current(self, scope: TypeaheadScope, current_identity):
        return TypeaheadCurrentCheck(status="valid", warning=None)


class _OptionalCitationStubProvider:
    def scope(self, context: TypeaheadContext) -> TypeaheadScope:
        return TypeaheadScope(supported=True, scope_digest="cit:default", scope_label="Citations")

    def search(self, scope: TypeaheadScope, query: str, limit: int) -> list[TypeaheadHit]:
        return [
            TypeaheadHit(locator="CIT:1", label="Paper One", identifier="CIT:1"),
            TypeaheadHit(locator="CIT:2", label="Paper Two", identifier="CIT:2"),
        ]

    def resolve(
        self,
        scope: TypeaheadScope,
        locator: str,
        *,
        secondary_locator: str | None = None,
    ):
        if locator == "CIT:1":
            return {"primary_id": "CIT:1", "alt_id": "ALT:1"}
        if locator == "CIT:2":
            return {"primary_id": "CIT:2", "alt_id": None}
        return None

    def check_current(self, scope: TypeaheadScope, current_identity):
        return TypeaheadCurrentCheck(status="valid", warning=None)


def test_routed_binding_switches_route_syncs_companion_field_and_verifies_toggled_scope(
    db_session, tmp_path, monkeypatch  # noqa: F811
):
    pack = _make_routed_and_optional_pack(tmp_path)
    now = datetime.now(timezone.utc)
    doc = _create_document(db_session)
    session = CurationReviewSession(
        id=uuid4(),
        status=CurationSessionStatus.IN_PROGRESS,
        adapter_key="demo_routed",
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
        envelope_id="env-routed-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="rec-1",
                object_type="RoutedRecord",
                payload={
                    "subject": {
                        "subject_id": None,
                        "subject_label": None,
                        "subject_kind": "unknown",
                        "mention": "item100",
                    },
                    "citation": {
                        "primary_id": "CIT:OLD",
                        "alt_id": "ALT:OLD",
                        "mention": "old citation",
                    },
                },
                metadata={},
            )
        ],
    )
    write_domain_envelope_checkpoint(
        db_session,
        DomainEnvelopeCheckpointRequest(
            project_key="demo",
            envelope=envelope,
            expected_revision=0,
            document_id=doc.id,
            session_id=session.id,
            adapter_key="demo_routed",
        ),
    )
    candidate = CurationCandidate(
        id=uuid4(),
        session_id=session.id,
        source=CurationCandidateSource.EXTRACTED,
        status=CurationCandidateStatus.PENDING,
        order=0,
        adapter_key="demo_routed",
        object_id="rec-1",
        envelope_id="env-routed-1",
        envelope_revision=1,
        display_label="Record 1",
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
            adapter_key="demo_routed",
            version=1,
            title="Record 1",
            fields=[],
            created_at=now,
            updated_at=now,
        )
    )
    db_session.commit()

    provider_a = _RoutedScopeStubProvider("ALPHA", id_key="code", label_key="name")
    provider_b = _RoutedScopeStubProvider("BETA", id_key="beta_id", label_key="beta_label")
    provider_cit = _OptionalCitationStubProvider()
    adapters = CurationAdapterRegistry()
    adapters.register_typeahead_provider("demo.pkg", "kind_a_validator", provider_a)
    adapters.register_typeahead_provider("demo.pkg", "kind_b_validator", provider_b)
    adapters.register_typeahead_provider("demo.pkg", "citation_validator", provider_cit)
    monkeypatch.setattr(ta, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(cv, "load_curation_adapter_registry", lambda: adapters)
    monkeypatch.setattr(ta, "resolve_curation_domain_pack_by_id", lambda pid: pack if pid == pack.pack_id else None)
    monkeypatch.setattr(
        mutation_module,
        "resolve_curation_domain_pack_by_id",
        lambda pid: pack if pid == pack.pack_id else None,
    )
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_ENABLED", "true")
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "routed-secret")

    # 1) Unrouted row (subject_kind='unknown') still exposes both enum-labeled routes.
    init_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-routed-1",
            CurationTypeaheadRequest(
                object_id="rec-1",
                field_path="subject",
                query="",
                include_current_status=True,
            ),
        )
    )
    assert [(r.value, r.label) for r in init_resp.available_routes] == [
        ("kind_a", "Kind Alpha"),
        ("kind_b", "Kind Beta"),
    ]
    assert init_resp.active_route == "kind_a"
    assert init_resp.scope_toggle_label == "All scopes"
    assert init_resp.scope_toggle_active is False
    assert init_resp.scope_toggle_choice == "all"

    # 2) Switch to route 'kind_b' + toggle 'all' scope, search, resolve with secondary_locator, and save.
    search_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-routed-1",
            CurationTypeaheadRequest(
                object_id="rec-1",
                field_path="subject",
                query="beta",
                route_choice="kind_b",
                scope_choice="all",
            ),
        )
    )
    assert search_resp.status == "ok"
    assert search_resp.active_route == "kind_b"
    assert search_resp.scope_toggle_active is True
    assert search_resp.scope_toggle_choice == "default"
    token = search_resp.options[0].candidate_key

    pre_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-routed-1",
            object_id="rec-1",
            field_path="subject",
            expected_revision=1,
            candidate_key=token,
        )
    )
    assert provider_b.resolved_secondary == ["SEC:BETA:100"]
    assert pre_resolved["value"] == {"subject_id": "BETA:100", "subject_label": "BETA<sup>100</sup>"}
    assert pre_resolved["companion_updates"] == {"subject.subject_kind": "kind_b"}

    actor = {"sub": "curator-1", "email": "curator@example.org"}
    patch_req = CurationEnvelopeFieldPatchRequest(
        session_id=str(session.id),
        envelope_id="env-routed-1",
        object_id="rec-1",
        expected_revision=1,
        operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
        field_path="subject.subject_id",
        candidate_key=token,
    )
    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        patch_req,
        actor,
        pre_resolved_picker=pre_resolved,
    )
    db_session.commit()

    stored_env = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-routed-1").envelope_json)
    stored_obj = stored_env.extracted_objects[0]
    assert stored_obj.payload["subject"]["subject_id"] == "BETA:100"
    assert stored_obj.payload["subject"]["subject_label"] == "BETA<sup>100</sup>"
    assert stored_obj.payload["subject"]["subject_kind"] == "kind_b"
    # Verify ALL-1518 curator_value lineage captures companion route_by_path atomically.
    lineage_obj = envelope.extracted_objects[0].model_copy(
        update={"metadata": {"validation_history": {"target_id": "tgt-rec-1", "fields": {}}}}
    )
    lineage_env = envelope.model_copy(update={"extracted_objects": [lineage_obj]})
    lineage_res = apply_curator_field_patch(
        lineage_env,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-routed-1",
            expected_revision=1,
            object_id="rec-1",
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
    change_paths = {c["path"] for c in lineage_res.envelope.history[-1].details["curator_value"]["changes"]}
    assert "subject.subject_kind" in change_paths
    assert "subject.subject_id" in change_paths
    # Durable verification succeeds for the toggled 'all' scope under the newly persisted route.
    reg = DomainPackValidationRegistry.from_domain_pack(pack)
    subj_target = ta.require_typeahead_picker(reg, stored_env, stored_obj, "subject")
    assert subj_target.verified(stored_obj.payload["subject"]) is True

    # 3) Forged companion_updates without verified_candidate_key are rejected by patches.py.
    forged = apply_curator_field_patch(
        stored_env,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-routed-1",
            expected_revision=2,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": "BETA:100", "subject_label": "BETA<sup>100</sup>"},
            value={"subject_id": "BETA:101", "subject_label": "BETA<sup>101</sup>"},
            companion_updates={"subject.subject_kind": "kind_a"},
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert not forged.accepted
    assert any("companion_updates" in err for err in forged.errors)

    # 4) Optional result fields clear stale alt_id when the verified record returns None.
    cit_resp = asyncio.run(
        ta.search_typeahead(
            db_session,
            session.id,
            "env-routed-1",
            CurationTypeaheadRequest(object_id="rec-1", field_path="citation.primary_id", query="Paper"),
        )
    )
    cit2_token = cit_resp.options[1].candidate_key
    cit_resolved = asyncio.run(
        ta.resolve_typeahead_selection(
            db_session,
            session.id,
            "env-routed-1",
            object_id="rec-1",
            field_path="citation.primary_id",
            expected_revision=2,
            candidate_key=cit2_token,
        )
    )
    assert cit_resolved["value"] == {"primary_id": "CIT:2", "alt_id": None}
    mutation_module.patch_envelope_field(
        db_session,
        session.id,
        CurationEnvelopeFieldPatchRequest(
            session_id=str(session.id),
            envelope_id="env-routed-1",
            object_id="rec-1",
            expected_revision=2,
            operation=CurationEnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            field_path="citation.primary_id",
            candidate_key=cit2_token,
        ),
        actor,
        pre_resolved_picker=cit_resolved,
    )
    stored_env_v3 = DomainEnvelope.model_validate(db_session.get(DomainEnvelopeModel, "env-routed-1").envelope_json)
    assert stored_env_v3.extracted_objects[0].payload["citation"]["primary_id"] == "CIT:2"
    assert stored_env_v3.extracted_objects[0].payload["citation"]["alt_id"] is None


def _make_routed_with_dependent_scope_pack(tmp_path: Path) -> LoadedDomainPack:
    pack_dir = tmp_path / "demo_dependent_scope_pack"
    pack_dir.mkdir(parents=True, exist_ok=True)
    metadata_path = pack_dir / "domain_pack.yaml"
    metadata_path.write_text(
        """
pack_id: demo.dependent.pack
display_name: Demo Dependent Scope Pack
version: 1.0.0
metadata_api_version: 1.0.0
status: active
enum_definitions:
  - enum_id: DemoKind
    display_name: Demo Kind
    values:
      - value: kind_a
        label: Kind Alpha
      - value: kind_b
        label: Kind Beta
      - value: unknown
        label: Unknown
object_definitions:
  - object_type: DependentRecord
    display_name: Dependent Record
    fields:
      - field_path: subject
        field_type: object
        metadata:
          display:
            id: subject_id
            label: subject_label
            mention: mention
      - field_path: subject.subject_id
        field_type: string
        metadata:
          editable: true
      - field_path: subject.subject_label
        field_type: string
        metadata:
          editable: true
      - field_path: subject.subject_kind
        field_type: enum
        enum_ref: DemoKind
        metadata:
          protected: true
      - field_path: subject.mention
        field_type: string
      - field_path: relation
        field_type: object
        metadata:
          display:
            id: id
            label: name
            mention: mention
      - field_path: relation.id
        field_type: string
      - field_path: relation.name
        field_type: string
        metadata:
          protected: true
      - field_path: relation.mention
        field_type: string
metadata:
  validator_bindings:
    active:
      - binding_id: routed_subject_lookup
        display_name: Routed subject lookup
        applies_to:
          object_types:
            - DependentRecord
          field_paths:
            - subject.subject_id
            - subject.subject_kind
        route_by:
          source: payload
          path: subject.subject_kind
        routes:
          kind_a:
            validator_agent:
              package_id: demo.pkg
              agent_id: kind_a_validator
            input_fields:
              mention:
                source: payload
                path: subject.mention
            expected_result_fields:
              code: subject.subject_id
              name: subject.subject_label
          kind_b:
            validator_agent:
              package_id: demo.pkg
              agent_id: kind_b_validator
            input_fields:
              mention:
                source: payload
                path: subject.mention
            expected_result_fields:
              beta_id: subject.subject_id
              beta_label: subject.subject_label
        curator_override:
          allowed: true
      - binding_id: dependent_relation_lookup
        display_name: Dependent relation lookup
        validator_agent:
          package_id: demo.pkg
          agent_id: relation_validator
        applies_to:
          object_types:
            - DependentRecord
          field_paths:
            - relation.name
        input_fields:
          allowed_names:
            source: payload_keyed_literal
            path: subject.subject_kind
            key_map:
              kind_a:
                - rel_only_a
                - rel_shared
              kind_b:
                - rel_only_b
                - rel_shared
        expected_result_fields:
          id: relation.id
          name: relation.name
        curator_override:
          allowed: false
""".strip(),
        encoding="utf-8",
    )
    loaded_meta = load_domain_pack_metadata(metadata_path)
    return LoadedDomainPack(
        pack_id=loaded_meta.pack_id,
        display_name=loaded_meta.display_name,
        version=loaded_meta.version,
        pack_path=pack_dir,
        metadata_path=metadata_path,
        metadata=loaded_meta,
    )


def test_routed_selection_settles_selector_unrouted_flags_dependent_scope_and_blocks_bad_companion(
    tmp_path,
):
    from src.schemas.domain_envelope import (
        FieldRef,
        ObjectRef,
        ValidationFinding,
        ValidationFindingSeverity,
        ValidationFindingStatus,
    )

    pack = _make_routed_with_dependent_scope_pack(tmp_path)
    envelope = DomainEnvelope(
        envelope_id="env-dep-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="rec-1",
                object_type="DependentRecord",
                payload={
                    "subject": {
                        "subject_id": None,
                        "subject_label": None,
                        "subject_kind": "unknown",
                        "mention": "item100",
                        "resolution_state": "unresolved",
                        "lookup_outcome": "unresolved",
                    },
                    "relation": {
                        "id": "REL:1",
                        "name": "rel_only_a",
                        "mention": "rel_only_a",
                        "resolution_state": "resolved",
                        "lookup_outcome": "matched",
                    },
                },
            )
        ],
        validation_findings=[
            ValidationFinding(
                finding_id="f-unrouted",
                field_ref=FieldRef(
                    object_ref=ObjectRef(object_id="rec-1", object_type="DependentRecord"),
                    field_path="subject.subject_kind",
                ),
                severity=ValidationFindingSeverity.BLOCKER,
                status=ValidationFindingStatus.OPEN,
                code="selector_unrouted",
                message="Subject kind 'unknown' did not match a validation route.",
                details={"validation_metadata": {"validator_binding_id": "routed_subject_lookup"}},
            )
        ],
    )

    # 1) Invalid companion field path or undeclared route value MUST be rejected even with verified_candidate_key.
    bad_path = apply_curator_field_patch(
        envelope,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dep-1",
            expected_revision=1,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": None, "subject_label": None},
            value={"subject_id": "BETA:1", "subject_label": "Beta 1"},
            verified_candidate_key="verified-key-1",
            verified_binding_id="routed_subject_lookup",
            companion_updates={"relation.name": "rel_only_b"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert not bad_path.accepted
    assert any("companion field_path" in err for err in bad_path.errors)

    bad_route = apply_curator_field_patch(
        envelope,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dep-1",
            expected_revision=1,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": None, "subject_label": None},
            value={"subject_id": "BETA:1", "subject_label": "Beta 1"},
            verified_candidate_key="verified-key-1",
            verified_binding_id="routed_subject_lookup",
            companion_updates={"subject.subject_kind": "undeclared_kind"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert not bad_route.accepted
    assert any("companion field_path" in err for err in bad_route.errors)

    # 2) Valid routed selection from 'unknown' -> 'kind_b' settles open selector_unrouted finding on
    # subject.subject_kind AND preserves historical relation='rel_only_a' while emitting an open
    # dependent_scope_changed BLOCKER on 'relation'.
    res = apply_curator_field_patch(
        envelope,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dep-1",
            expected_revision=1,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": None, "subject_label": None},
            value={"subject_id": "BETA:1", "subject_label": "Beta 1"},
            verified_candidate_key="verified-key-1",
            verified_binding_id="routed_subject_lookup",
            companion_updates={"subject.subject_kind": "kind_b"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert res.accepted, res.errors
    unrouted = next(f for f in res.envelope.validation_findings if f.finding_id == "f-unrouted")
    assert unrouted.status is ValidationFindingStatus.RESOLVED
    assert res.envelope.extracted_objects[0].payload["relation"]["name"] == "rel_only_a"
    dep_findings = [
        f
        for f in res.envelope.validation_findings
        if f.code == "domain_envelope.dependent_scope_changed"
    ]
    assert len(dep_findings) == 1
    assert dep_findings[0].status is ValidationFindingStatus.OPEN
    assert dep_findings[0].severity is ValidationFindingSeverity.BLOCKER
    assert dep_findings[0].field_ref is not None
    assert dep_findings[0].field_ref.field_path == "relation"

    # 3) Switching from kind_a -> kind_b -> kind_a opens a blocker on kind_b and resolves it when kind_a is restored!
    env_a = envelope.model_copy(
        update={
            "validation_findings": [],
            "extracted_objects": [
                envelope.extracted_objects[0].model_copy(
                    update={
                        "payload": {
                            **envelope.extracted_objects[0].payload,
                            "subject": {
                                **envelope.extracted_objects[0].payload["subject"],
                                "subject_kind": "kind_a",
                                "subject_id": "ALPHA:1",
                                "subject_label": "Alpha 1",
                            },
                        }
                    }
                )
            ],
        }
    )
    res_to_b = apply_curator_field_patch(
        env_a,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dep-1",
            expected_revision=1,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": "ALPHA:1", "subject_label": "Alpha 1"},
            value={"subject_id": "BETA:1", "subject_label": "Beta 1"},
            verified_candidate_key="verified-key-2",
            verified_binding_id="routed_subject_lookup",
            companion_updates={"subject.subject_kind": "kind_b"},
        ),
        current_revision=1,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert res_to_b.accepted, res_to_b.errors
    assert any(
        f.code == "domain_envelope.dependent_scope_changed" and f.status is ValidationFindingStatus.OPEN
        for f in res_to_b.envelope.validation_findings
    )
    res_back = apply_curator_field_patch(
        res_to_b.envelope,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-dep-1",
            expected_revision=2,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": "BETA:1", "subject_label": "Beta 1"},
            value={"subject_id": "ALPHA:1", "subject_label": "Alpha 1"},
            verified_candidate_key="verified-key-3",
            verified_binding_id="routed_subject_lookup",
            companion_updates={"subject.subject_kind": "kind_a"},
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert res_back.accepted, res_back.errors
    dep_after = [
        f
        for f in res_back.envelope.validation_findings
        if f.code == "domain_envelope.dependent_scope_changed"
    ]
    assert dep_after and all(f.status is ValidationFindingStatus.RESOLVED for f in dep_after)


def test_restore_selected_and_withdraw_override_restore_routed_companion_atomically(
    tmp_path, monkeypatch
):
    from src.lib.validation_history import curator_values, projection

    pack = _make_routed_with_dependent_scope_pack(tmp_path)
    original_env = DomainEnvelope(
        envelope_id="env-restore-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        metadata={"validation_history": {"artifact_id": "art-1"}},
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="rec-1",
                object_type="DependentRecord",
                payload={
                    "subject": {
                        "subject_id": "ALPHA:1",
                        "subject_label": "Alpha 1",
                        "subject_kind": "kind_a",
                        "mention": "item1",
                        "resolution_state": "resolved",
                        "lookup_outcome": "matched",
                    },
                    "relation": {
                        "id": "REL:1",
                        "name": "rel_only_a",
                        "mention": "rel_only_a",
                    },
                },
            )
        ],
    )
    # Current envelope has been overridden to kind_b / BETA:2
    current_env = DomainEnvelope(
        envelope_id="env-restore-1",
        domain_pack_id=pack.pack_id,
        status=DomainEnvelopeStatus.EXTRACTED,
        metadata={"validation_history": {"artifact_id": "art-1"}},
        extracted_objects=[
            CuratableObjectEnvelope(
                object_id="rec-1",
                object_type="DependentRecord",
                payload={
                    "subject": {
                        "subject_id": "BETA:2",
                        "subject_label": "Beta 2",
                        "subject_kind": "kind_b",
                        "mention": "item1",
                        "resolution_state": "resolved",
                        "lookup_outcome": "curator_override",
                    },
                    "relation": {
                        "id": "REL:1",
                        "name": "rel_only_a",
                        "mention": "rel_only_a",
                    },
                },
            )
        ],
    )

    monkeypatch.setattr(
        projection,
        "read_published_projection",
        lambda scope, reference, current=False: (original_env, {"ready": True}),
    )
    monkeypatch.setattr(curator_values.selections, "require_ready", lambda manifest: None)

    companion_restore: dict[str, object] = {}
    restored = curator_values.resolve_curator_identity(
        None,
        envelope=current_env,
        object_id="rec-1",
        value_path="subject",
        identity_keys=("subject_id", "subject_label"),
        action="restore_selected",
        reference={"artifact_id": "art-1", "publication_id": "pub-1"},
        companion_paths=("subject.subject_kind",),
        companion_updates_out=companion_restore,
    )
    assert restored == {"subject_id": "ALPHA:1", "subject_label": "Alpha 1"}
    assert companion_restore == {"subject.subject_kind": "kind_a"}

    # Applying the restored identity with selected_value_action='restore_selected' + companion_updates succeeds
    # without needing verified_candidate_key and restores subject.subject_kind atomically.
    patch_res = apply_curator_field_patch(
        current_env,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-restore-1",
            expected_revision=2,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": "BETA:2", "subject_label": "Beta 2"},
            value=restored,
            selected_value_action="restore_selected",
            selection_reference={"artifact_id": "art-1", "publication_id": "pub-1"},
            companion_updates=companion_restore,
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert patch_res.accepted, patch_res.errors
    assert patch_res.envelope.extracted_objects[0].payload["subject"]["subject_kind"] == "kind_a"
    assert patch_res.envelope.extracted_objects[0].payload["subject"]["subject_id"] == "ALPHA:1"

    # When the historical selection had subject_kind ABSENT, restore_selected MUST remove it
    # atomically via ABSENT_COMPANION instead of leaving the newer route behind.
    absent_env = original_env.model_copy(
        update={
            "extracted_objects": [
                original_env.extracted_objects[0].model_copy(
                    update={
                        "payload": {
                            "subject": {
                                "subject_id": "ALPHA:1",
                                "subject_label": "Alpha 1",
                                "mention": "item1",
                            },
                            "relation": original_env.extracted_objects[0].payload["relation"],
                        }
                    }
                )
            ]
        }
    )
    monkeypatch.setattr(
        projection,
        "read_published_projection",
        lambda scope, reference, current=False: (absent_env, {"ready": True}),
    )
    absent_companion: dict[str, object] = {}
    restored_absent = curator_values.resolve_curator_identity(
        None,
        envelope=current_env,
        object_id="rec-1",
        value_path="subject",
        identity_keys=("subject_id", "subject_label"),
        action="restore_selected",
        reference={"artifact_id": "art-1", "publication_id": "pub-0"},
        companion_paths=("subject.subject_kind",),
        companion_updates_out=absent_companion,
    )
    absent_patch_res = apply_curator_field_patch(
        current_env,
        pack,
        EnvelopeFieldPatch(
            envelope_id="env-restore-1",
            expected_revision=2,
            object_id="rec-1",
            field_path="subject.subject_id",
            operation=EnvelopeFieldPatchOperation.REPLACE_IDENTITY,
            before={"subject_id": "BETA:2", "subject_label": "Beta 2"},
            value=restored_absent,
            selected_value_action="restore_selected",
            selection_reference={"artifact_id": "art-1", "publication_id": "pub-0"},
            companion_updates=absent_companion,
        ),
        current_revision=2,
        actor_id="curator-1",
        actor_display_name="Curator",
    )
    assert absent_patch_res.accepted, absent_patch_res.errors
    assert "subject_kind" not in absent_patch_res.envelope.extracted_objects[0].payload["subject"]
