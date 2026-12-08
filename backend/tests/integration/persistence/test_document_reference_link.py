"""A curator can link a document with no source reference (ALL-1482)."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import sentry_sdk
from fastapi import HTTPException
from sentry_sdk.transport import Transport
from sqlalchemy import select

from src.api import curation_workspace as api
from src.api import documents
from src.lib.curation_workspace import document_reference as service
from src.lib.curation_workspace.models import CurationActionLogEntry, CurationReviewSession
from src.lib.curation_workspace.session_queries import get_session_detail
from src.lib.observability.runtime import report_runtime_exception
from src.lib.observability.sentry import before_send
from src.lib.packages.document_source_provider_models import DevelopmentReaderUnavailable
from src.lib.document_sources.models import (
    DocumentSourceAccessDenied,
    DocumentSourceError,
    DocumentSourceLoginExpired,
    DocumentSourceReferenceNotFound,
    NormalizedSourceIdentifier,
    ProviderBearerKind,
    SourceReference,
)
from src.models.sql.database import SessionLocal
from src.models.sql.pdf_document import DocumentReferenceAuditLog, DocumentReferenceLink, PDFDocument
from src.schemas.curation_workspace import (
    CurationActionType,
    CurationDocumentReferenceRequest,
    CurationDocumentReferenceSource,
    CurationDocumentReferenceStatus,
    CurationSessionStatus,
)
from tests.integration.persistence.test_validation_history import (
    migrated as migrated,
    scope as scope,
)
from tests.pdf_document_test_support import ensure_test_pdf_owner

CURIE = "SOURCE:101"
TITLE = "A found paper"
CLAIMS = {"sub": "reference-linker", "email": "linker@example.invalid"}


class FakeProvider:
    provider_id = "fixture_source"

    def __init__(self, outcome):
        self.outcome = outcome
        self.tokens = []
        self.closed = False

    def normalize_identifier(self, identifier):
        if identifier.startswith("bad"):
            return NormalizedSourceIdentifier(
                original=identifier, normalized=None, error="Identifier is not recognized"
            )
        return NormalizedSourceIdentifier(original=identifier, normalized=identifier.upper())

    async def resolve_reference(self, identifier, *, request_bearer_token=None):
        self.tokens.append(request_bearer_token)
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome

    async def aclose(self):
        self.closed = True


def _found() -> SourceReference:
    return SourceReference(provider="fixture_source", reference_curie=CURIE, title=TITLE)


@pytest.fixture
def wired(monkeypatch):
    state = SimpleNamespace(
        provider=FakeProvider(_found()), token="curator-token", reports=[], capture_fails=False,
        bearer_kind=ProviderBearerKind.CURATOR,
    )

    async def context(*, request, user_claims):
        return SimpleNamespace(curator_token=state.token, bearer_kind=state.bearer_kind)

    def report(exc, **kwargs):
        state.reports.append((exc, kwargs))
        if state.capture_fails:
            raise RuntimeError("fake-reporting-secret")
        return True

    monkeypatch.setattr(service, "build_document_source_request_context", context)
    monkeypatch.setattr(
        service, "get_configured_document_source_provider", lambda: state.provider
    )
    monkeypatch.setattr(service, "report_runtime_exception", report)
    monkeypatch.setattr(api, "external_document_source_import_enabled", lambda: True)

    async def provision(_principal):
        return None

    monkeypatch.setattr(api, "provision_user_async", provision)
    return state


def _session(document_id) -> str:
    session_id = uuid4()
    with SessionLocal.begin() as db:
        owner_id = ensure_test_pdf_owner(db, auth_sub=CLAIMS["sub"])
        document = db.get(PDFDocument, document_id)
        if document is not None:
            document.user_id = owner_id
        db.add(
            CurationReviewSession(
                id=session_id,
                status=CurationSessionStatus.NEW,
                adapter_key="generic",
                document_id=document_id,
                created_by_id=CLAIMS["sub"],
                session_version=1,
                prepared_at=datetime.now(timezone.utc),
            )
        )
    return str(session_id)


def _document(scope):
    with SessionLocal() as db:
        document = db.get(PDFDocument, scope.document_id)
        link = document.reference_link
        return SimpleNamespace(
            source_provider=document.source_provider,
            source_provider_reference_curie=document.source_provider_reference_curie,
            linked_reference_curie=link.reference_curie if link else None,
            linked_reference_provider=link.provider if link else None,
            linked_reference_at=link.linked_at if link else None,
        )


def _set_imported(scope):
    with SessionLocal.begin() as db:
        document = db.get(PDFDocument, scope.document_id)
        document.source_provider = "fixture_source"
        document.source_provider_reference_curie = "SOURCE:IMPORTED"


async def _find(session_id, identifier="PMID:1"):
    with SessionLocal() as db:
        return await api.find_session_document_reference(
            session_id,
            CurationDocumentReferenceRequest(identifier=identifier),
            request=None,
            user=CLAIMS,
            db=db,
        )


async def _link(session_id, identifier="PMID:1"):
    with SessionLocal() as db:
        return await api.link_session_document_reference(
            session_id,
            CurationDocumentReferenceRequest(identifier=identifier),
            request=None,
            user=CLAIMS,
            db=db,
        )


async def _unlink(session_id):
    with SessionLocal() as db:
        return await api.unlink_session_document_reference(session_id, user=CLAIMS, db=db)


def _log_entries(session_id):
    with SessionLocal() as db:
        return list(
            db.scalars(
                select(CurationActionLogEntry).where(
                    CurationActionLogEntry.session_id == session_id
                )
            )
        )


@pytest.mark.asyncio
async def test_find_returns_the_paper_without_saving(scope, migrated, wired):
    session_id = _session(scope.document_id)

    result = await _find(session_id)

    assert result.status is CurationDocumentReferenceStatus.FOUND
    assert (result.reference_curie, result.reference_title) == (CURIE, TITLE)
    assert wired.provider.tokens == ["curator-token"]
    assert wired.provider.closed is True
    assert _document(scope).linked_reference_curie is None


@pytest.mark.asyncio
async def test_a_result_with_no_curie_is_not_found_and_hides_its_title(scope, migrated, wired):
    wired.provider.outcome = SourceReference(provider="fixture_source", title="A PubMed-only title")
    session_id = _session(scope.document_id)

    for result in (await _find(session_id), await _link(session_id)):
        assert result.status is CurationDocumentReferenceStatus.NOT_FOUND
        assert result.reference_title is None
        assert "A PubMed-only title" not in result.message
    assert _document(scope).linked_reference_curie is None
    assert wired.reports == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identifier", "outcome", "token", "status", "reported"),
    [
        ("bad-id", None, "curator-token", CurationDocumentReferenceStatus.INVALID_IDENTIFIER, False),
        ("PMID:1", DocumentSourceReferenceNotFound("x"), "curator-token",
         CurationDocumentReferenceStatus.NOT_FOUND, False),
        ("PMID:1", DocumentSourceAccessDenied("x"), "curator-token",
         CurationDocumentReferenceStatus.ACCESS_DENIED, False),
        ("PMID:1", None, None, CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE, False),
        ("PMID:1", DocumentSourceError("secret upstream detail"), "curator-token",
         CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE, True),
    ],
    ids=["invalid", "not-found", "access-denied", "no-token", "source-down"],
)
async def test_each_failure_has_its_own_outcome_and_saves_nothing(
    scope, migrated, wired, identifier, outcome, token, status, reported
):
    if outcome is not None:
        wired.provider.outcome = outcome
    wired.token = token
    session_id = _session(scope.document_id)

    result = await _link(session_id, identifier)

    assert result.status is status
    assert result.message
    assert "secret upstream detail" not in result.message
    assert result.reference_curie is None
    assert bool(wired.reports) is reported
    assert _document(scope).linked_reference_curie is None
    assert _log_entries(session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [documents.find_document_reference_endpoint, documents.link_document_reference_endpoint],
    ids=["find", "link"],
)
@pytest.mark.parametrize("bearer_kind", [ProviderBearerKind.CURATOR, ProviderBearerKind.SERVICE])
async def test_documents_reference_rejected_bearer(
    scope, migrated, wired, monkeypatch, endpoint, bearer_kind
):
    session_id = _session(scope.document_id)
    monkeypatch.setattr(documents, "external_document_source_import_enabled", lambda: True)
    wired.bearer_kind = bearer_kind
    wired.token = "fake-private-bearer"
    wired.provider.outcome = DocumentSourceLoginExpired("fake-private-provider-detail")

    result = await endpoint(
        payload=CurationDocumentReferenceRequest(identifier="PMID:1"),
        request=None,
        document_id=str(scope.document_id),
        user=CLAIMS,
    )

    assert wired.provider.tokens == [wired.token]
    assert wired.provider.closed
    assert _document(scope).linked_reference_curie is None
    with SessionLocal() as db:
        audit_ids = select(DocumentReferenceAuditLog.id).where(
            DocumentReferenceAuditLog.document_id == scope.document_id
        )
        assert db.scalar(audit_ids) is None
    assert _log_entries(session_id) == []
    if bearer_kind is ProviderBearerKind.CURATOR:
        assert result.status is CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE
        assert "Sign in again" in result.message
        assert wired.reports == []
    else:
        assert result.status is CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE
        assert result.message == "The literature source is unavailable. Try again later."
        (error, metadata), = wired.reports
        assert type(error) is RuntimeError
        assert str(error) == "Document-source reference lookup service bearer was rejected"
        assert error.__cause__ is None
        assert error.__context__ is None
        assert metadata == {
            "component": "document_reference",
            "operation": "reference_lookup_service_bearer_rejected",
            "level": "error",
            "tags": None,
            "context": {"exception_type": "DocumentSourceLoginExpired"},
            "include_request": False,
        }


@pytest.mark.asyncio
async def test_link_saves_the_servers_answer_and_every_session_sees_it(scope, migrated, wired):
    earlier_session = _session(scope.document_id)
    later_session = _session(scope.document_id)

    result = await _link(later_session)

    assert result.status is CurationDocumentReferenceStatus.LINKED
    document = _document(scope)
    assert document.linked_reference_curie == CURIE
    assert document.linked_reference_provider == "fixture_source"
    assert document.linked_reference_at is not None
    assert document.source_provider is None
    assert document.source_provider_reference_curie is None

    with SessionLocal() as db:
        for session_id in (earlier_session, later_session):
            ref = get_session_detail(db, session_id, owner_sub=CLAIMS["sub"]).document
            assert ref.reference_curie == CURIE
            assert ref.reference_source is CurationDocumentReferenceSource.CURATOR_LINK

    entry, = _log_entries(later_session)
    assert entry.action_type is CurationActionType.DOCUMENT_REFERENCE_LINKED
    assert CLAIMS["sub"] in entry.actor.values()
    assert entry.action_metadata == {
        "reference_curie": CURIE,
        "reference_title": TITLE,
        "provider": "fixture_source",
    }


@pytest.mark.asyncio
async def test_a_link_saved_during_the_lookup_wins_and_the_second_is_refused(
    scope, migrated, wired, monkeypatch
):
    session_id = _session(scope.document_id)
    original_resolve = wired.provider.resolve_reference

    async def resolve_after_another_curator_links(identifier, *, request_bearer_token=None):
        with SessionLocal.begin() as other:
            other.add(
                DocumentReferenceLink(
                    document_id=scope.document_id,
                    provider="fixture_source",
                    reference_curie="SOURCE:OTHER",
                    linked_at=datetime.now(timezone.utc),
                )
            )
        return await original_resolve(identifier, request_bearer_token=request_bearer_token)

    monkeypatch.setattr(wired.provider, "resolve_reference", resolve_after_another_curator_links)

    with pytest.raises(HTTPException) as refused:
        await _link(session_id)

    assert refused.value.status_code == 409
    assert _document(scope).linked_reference_curie == "SOURCE:OTHER"
    assert _log_entries(session_id) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_fails", [False, True], ids=["capture", "capture-fails"])
async def test_an_unavailable_development_reader_is_reported_as_no_token(
    scope, migrated, wired, monkeypatch, caplog, capture_fails
):
    async def context(*, request, user_claims):
        raise DevelopmentReaderUnavailable("fake-reader-secret") from ValueError("fake-resolver-secret")

    wired.capture_fails = capture_fails
    monkeypatch.setattr(service, "build_document_source_request_context", context)

    session_id = _session(scope.document_id)
    identifier = "SOURCE:private-lookup"
    result = await _find(session_id, identifier)

    assert result.status is CurationDocumentReferenceStatus.TOKEN_UNAVAILABLE
    assert result.message == "Your sign-in could not be used to reach the literature source. Sign in again and retry."
    assert wired.provider.tokens == []
    (exc, metadata), = wired.reports
    assert type(exc) is RuntimeError
    assert str(exc) == "Development document-source reader unavailable for reference lookup"
    assert exc.__traceback__ is not None
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert metadata == {
        "component": "document_reference",
        "operation": "development_reader_authentication_failed",
        "level": "error",
        "tags": {"failure_category": "development_reader_unavailable"},
        "context": {"exception_type": "DevelopmentReaderUnavailable"},
        "include_request": False,
    }
    warning, = [record for record in caplog.records if record.name == service.__name__]
    assert warning.sentry_skip_event is True
    for private_value in (
        "fake-reader-secret", "fake-resolver-secret", "fake-reporting-secret",
        identifier, session_id, CLAIMS["sub"], CLAIMS["email"],
    ):
        assert private_value not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("capture_fails", [False, True], ids=["capture", "capture-fails"])
@pytest.mark.parametrize("during_cleanup", [False, True], ids=["lookup", "cleanup"])
async def test_provider_failure_reporting_preserves_the_lookup_result(
    scope, migrated, wired, monkeypatch, caplog, capture_fails, during_cleanup
):
    identifier = "SOURCE:private-lookup"
    wired.capture_fails = capture_fails
    error = DocumentSourceError(f"fake-provider-secret at /references/{identifier}")
    error.__cause__ = ValueError("fake-transport-secret")
    if during_cleanup:
        monkeypatch.setattr(wired.provider, "aclose", AsyncMock(side_effect=error))
    else:
        wired.provider.outcome = error

    session_id = _session(scope.document_id)
    result = await _find(session_id, identifier)

    if during_cleanup:
        assert result.status is CurationDocumentReferenceStatus.FOUND
        assert (result.reference_curie, result.reference_title) == (CURIE, TITLE)
    else:
        assert result.status is CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE
        assert result.message == "The literature source is unavailable. Try again later."
        assert wired.provider.closed

    (exc, metadata), = wired.reports
    assert type(exc) is RuntimeError
    assert str(exc) == (
        "Document-source provider cleanup failed" if during_cleanup else "Document-source reference lookup failed"
    )
    assert exc.__traceback__ is not None
    assert exc.__cause__ is None
    assert exc.__context__ is None
    assert metadata["component"] == "document_reference"
    assert metadata["operation"] == ("provider_cleanup_failed" if during_cleanup else "find_document_reference")
    assert metadata["level"] == ("warning" if during_cleanup else "error")
    assert metadata["context"] == {"exception_type": "DocumentSourceError"}
    assert metadata["include_request"] is False
    warning, = [record for record in caplog.records if record.name == service.__name__]
    assert warning.sentry_skip_event is True
    for private_value in (
        "fake-provider-secret", "fake-transport-secret", "fake-reporting-secret",
        identifier, wired.token, session_id, CLAIMS["sub"], CLAIMS["email"],
    ):
        assert private_value not in str(exc)
        assert private_value not in repr(metadata)
        assert private_value not in caplog.text


@pytest.mark.asyncio
async def test_reference_failure_event_omits_private_request(scope, migrated, wired, monkeypatch):
    session_id = _session(scope.document_id)
    request_url = f"https://example.invalid/api/curation-workspace/sessions/{session_id}/document-reference/find"
    wired.provider.outcome = DocumentSourceError("fake-provider-secret")
    monkeypatch.setattr(service, "report_runtime_exception", report_runtime_exception)
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    with sentry_sdk.Client(
        dsn="https://public@example.invalid/1",
        transport=MemoryTransport,
        before_send=before_send,
        default_integrations=False,
        include_local_variables=False,
    ) as client, sentry_sdk.isolation_scope() as request_scope:
        request_scope.set_client(client)
        request_scope.add_event_processor(lambda event, hint: {**event, "request": {"url": request_url}})
        result = await _find(session_id)

    assert result.status is CurationDocumentReferenceStatus.SOURCE_UNAVAILABLE
    event, = events
    assert event["tags"]["operation"] == "find_document_reference"
    assert event["contexts"]["runtime_exception"]["exception_type"] == "DocumentSourceError"
    serialized = json.dumps(event)
    assert request_url not in serialized
    assert session_id not in serialized
    assert "request" not in event


def test_the_request_cannot_carry_a_reference():
    with pytest.raises(ValueError):
        CurationDocumentReferenceRequest(identifier="PMID:1", reference_curie="SOURCE:EVIL")


@pytest.mark.asyncio
async def test_a_linked_document_must_be_unlinked_before_linking_again(scope, migrated, wired):
    session_id = _session(scope.document_id)
    await _link(session_id)

    with pytest.raises(HTTPException) as refused:
        await _link(session_id)
    assert refused.value.status_code == 409
    assert isinstance(refused.value.detail, str)

    result = await _unlink(session_id)

    assert result.status is CurationDocumentReferenceStatus.UNLINKED
    document = _document(scope)
    assert document.linked_reference_curie is None
    assert document.linked_reference_provider is None
    assert document.linked_reference_at is None
    with SessionLocal() as db:
        assert get_session_detail(db, session_id, owner_sub=CLAIMS["sub"]).document.reference_curie is None
    assert [entry.action_type for entry in _log_entries(session_id)].count(
        CurationActionType.DOCUMENT_REFERENCE_UNLINKED
    ) == 1

    assert (await _link(session_id)).status is CurationDocumentReferenceStatus.LINKED


@pytest.mark.asyncio
async def test_an_imported_reference_cannot_be_linked_over_or_unlinked(scope, migrated, wired):
    session_id = _session(scope.document_id)
    _set_imported(scope)

    with SessionLocal() as db:
        ref = get_session_detail(db, session_id, owner_sub=CLAIMS["sub"]).document
    assert ref.reference_curie == "SOURCE:IMPORTED"
    assert ref.reference_source is CurationDocumentReferenceSource.IMPORTED

    for action in (_find, _link, _unlink):
        with pytest.raises(HTTPException) as refused:
            await action(session_id)
        assert refused.value.status_code == 409
    assert _document(scope).linked_reference_curie is None
    assert wired.provider.tokens == []


@pytest.mark.asyncio
async def test_unlinking_a_document_with_no_link_is_refused(scope, migrated, wired):
    with pytest.raises(HTTPException) as refused:
        await _unlink(_session(scope.document_id))
    assert refused.value.status_code == 409


@pytest.mark.asyncio
async def test_a_missing_session_is_not_found(migrated, wired):
    for action in (_find, _link, _unlink):
        with pytest.raises(HTTPException) as refused:
            await action(str(uuid4()))
        assert refused.value.status_code == 404


@pytest.mark.asyncio
async def test_endpoints_refuse_when_document_source_import_is_off(
    scope, migrated, wired, monkeypatch
):
    monkeypatch.setattr(api, "external_document_source_import_enabled", lambda: False)
    session_id = _session(scope.document_id)

    for action in (_find, _link, _unlink):
        with pytest.raises(HTTPException) as refused:
            await action(session_id)
        assert refused.value.status_code == 503
    assert wired.provider.tokens == []


def test_linking_does_not_change_a_submission_retry_fingerprint(scope, migrated, wired):
    from src.lib.curation_workspace.session_submission_service import (
        _document_intent_payload,
    )

    with SessionLocal() as db:
        document = db.get(PDFDocument, scope.document_id)
        before = _document_intent_payload(document)
        document.reference_link = DocumentReferenceLink(
            provider="fixture_source",
            reference_curie=CURIE,
            reference_title=TITLE,
            linked_at=datetime.now(timezone.utc),
        )
        after = _document_intent_payload(document)
        db.rollback()

    assert before == after
    assert not {"filename", "reference_curie", "reference_source", "reference_title"} & set(before)


def test_deleting_a_document_removes_its_link(scope, migrated):
    from sqlalchemy import text

    with SessionLocal.begin() as db:
        db.add(
            DocumentReferenceLink(
                document_id=scope.document_id,
                provider="fixture_source",
                reference_curie=CURIE,
                linked_at=datetime.now(timezone.utc),
            )
        )
    with SessionLocal.begin() as db:
        db.delete(db.get(PDFDocument, scope.document_id))
    with SessionLocal() as db:
        remaining = db.execute(
            text("SELECT count(*) FROM pdf_document_reference_links WHERE document_id = :id"),
            {"id": scope.document_id},
        ).scalar_one()
    assert remaining == 0
