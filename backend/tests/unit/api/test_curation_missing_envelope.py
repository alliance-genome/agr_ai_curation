"""HTTP behavior when SQLite permits a candidate with a dangling envelope reference."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from src.api import curation_workspace as api
from src.api.auth import _get_user_from_cookie_impl
from src.lib.curation_workspace import evidence_service
from src.lib.curation_workspace.export_adapters import DEFAULT_JSON_BUNDLE_TARGET_KEY
from src.lib.curation_workspace.models import CurationCandidate, CurationEvidenceRecord
from src.models.sql.database import get_db
from src.models.sql.validation_review import WorkspaceReviewOperation
from src.schemas.curation_workspace import CurationSubmissionReadinessBlocker, EvidenceAnchor
from tests.unit.lib.curation_workspace.test_session_service import (
    SESSION_OWNER,
    _create_domain_envelope_submission_session,
    _ready_main_file_id,
    db_session as db_session,
)


@pytest.fixture
def candidate(db_session, tmp_path, monkeypatch):
    seeded = _create_domain_envelope_submission_session(
        db_session,
        tmp_path=tmp_path,
        monkeypatch=monkeypatch,
        payload={"artifact": {"title": "Unit artifact"}},
        reviewed=False,
    )
    candidate = db_session.get(CurationCandidate, UUID(seeded["candidate_id"]))
    candidate.envelope_id = "missing-envelope"
    db_session.commit()
    db_session.expire_all()
    return candidate


@pytest.fixture
def client(db_session, monkeypatch):
    app = FastAPI()
    app.include_router(api.router)
    app.dependency_overrides[get_db] = lambda: db_session
    app.dependency_overrides[_get_user_from_cookie_impl] = lambda: {"sub": SESSION_OWNER}
    monkeypatch.setattr(api, "provision_user_async", AsyncMock(return_value=SimpleNamespace(id=1)))
    with TestClient(app, base_url="http://testserver/api/curation-workspace/") as client:
        yield client


def assert_missing_envelope(response, candidate):
    assert response.status_code == 409, response.text
    assert response.json() == {
        "detail": {
            "code": "domain_envelope.not_found",
            "message": (
                "This record's prepared details are missing and cannot be opened or updated. "
                "Refresh the page; if this persists, please report it via Curator Feedback."
            ),
            "candidate_id": str(candidate.id),
        }
    }


def test_workspace_load_requires_envelope_but_session_detail_loads(client, candidate):
    url = f"sessions/{candidate.session_id}"
    assert client.get(url).status_code == 200
    assert_missing_envelope(client.get(url, params={"include_workspace": True}), candidate)


@pytest.mark.parametrize("changes", [{}, {"notes": "Updated note"}], ids=["no-op", "notes"])
def test_draft_refuses_before_serializing(client, candidate, changes):
    response = client.patch(
        f"sessions/{candidate.session_id}/candidates/{candidate.id}/draft",
        json={
            "session_id": str(candidate.session_id),
            "candidate_id": str(candidate.id),
            "draft_id": str(candidate.draft.id),
            **changes,
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Candidate envelope is unavailable"
    assert candidate.draft.notes is None
    assert candidate.draft.version == 1


@pytest.mark.parametrize("route", ["manual", "resolve"])
def test_evidence_without_prepared_row(client, db_session, candidate, route, monkeypatch):
    file_id = _ready_main_file_id(db_session, candidate.session.document)
    anchor = EvidenceAnchor(
        anchor_kind="snippet",
        locator_quality="exact_quote",
        supports_decision="supports",
        snippet_text="Unit quote",
    )
    monkeypatch.setattr(
        evidence_service, "_resolve_anchor_against_document", lambda *args, **kwargs: (anchor, [])
    )
    fields = {"field_keys": ["artifact.title"]} if route == "manual" else {"field_key": "artifact.title"}
    response = client.post(
        f"evidence/{route}",
        json={
            "session_id": str(candidate.session_id),
            "candidate_id": str(candidate.id),
            "file_id": file_id,
            "anchor": anchor.model_dump(mode="json"),
            **fields,
        },
    )
    assert_missing_envelope(response, candidate)
    assert db_session.scalars(select(CurationEvidenceRecord)).all() == []


def test_submit_without_prepared_row_uses_readiness_blocker(client, candidate):
    response = client.post(
        f"sessions/{candidate.session_id}/submit",
        json={
            "session_id": str(candidate.session_id),
            "idempotency_key": str(uuid4()),
            "target_key": DEFAULT_JSON_BUNDLE_TARGET_KEY,
        },
    )
    assert response.status_code == 400, response.text
    blockers = response.json()["detail"]["blockers"]
    assert [CurationSubmissionReadinessBlocker.model_validate(b).code for b in blockers] == [
        "domain_envelope.not_found"
    ]


def test_validate_without_prepared_row_refuses_at_history_binding(client, db_session, candidate):
    # SQLite has no advisory locks. This test runs a single request on a private database.
    connection = db_session.connection().connection.driver_connection
    connection.create_function("hashtextextended", 2, lambda *_: 0)
    connection.create_function("pg_advisory_xact_lock", 1, lambda _: None)
    WorkspaceReviewOperation.__table__.create(db_session.get_bind())
    response = client.post(
        f"sessions/{candidate.session_id}/review-operations",
        json={
            "candidate_ids": [str(candidate.id)],
            "request_id": str(uuid4()),
        },
    )
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Historical validation history is unavailable for this record"


def test_decision_and_bulk_accept_refuse_before_serializing(client, candidate):
    ids = {"session_id": str(candidate.session_id), "candidate_id": str(candidate.id)}
    decision = client.post(f"candidates/{candidate.id}/decision", json={**ids, "action": "accept"})
    bulk = client.post(
        f"sessions/{candidate.session_id}/bulk-accept",
        json={
            "expected_updated_at": {str(candidate.id): candidate.updated_at.isoformat()},
        },
    )
    for response in (decision, bulk):
        assert response.status_code == 409, response.text
        assert response.json()["detail"] == f"Record {candidate.id} envelope is unavailable"
