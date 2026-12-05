"""Unit tests for KANBAN-2253 guarded ABC direct-submit adapter and token plumbing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sys
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.lib.curation_workspace import session_submission_service as submission_module
from src.lib.curation_workspace.models import (
    CurationActionLogEntry as ActionLogModel,
    CurationCandidate,
    CurationReviewSession as ReviewSessionModel,
    CurationSubmissionRecord as SubmissionModel,
)
from src.lib.curation_workspace.submission_adapters import (
    SubmissionAuthContext,
    SubmissionAdapterRegistry,
)
from src.lib.openai_agents.config import (
    get_abc_topic_tag_submission_base_url,
    get_abc_topic_tag_submission_enabled,
    get_abc_topic_tag_submission_timeout_seconds,
)
from src.models.sql.pdf_document import PDFDocument
from src.schemas.curation_workspace import (
    CurationCandidateStatus,
    CurationSessionStatus,
    CurationSubmissionAttemptState,
    CurationSubmissionExecuteRequest,
    CurationSubmissionPreviewRequest,
    CurationSubmissionRetryRequest,
    CurationSubmissionStatus,
    SubmissionMode,
    SubmissionPayloadContract,
)
from tests.unit.lib.curation_workspace import test_session_service as seeds
from tests.unit.lib.curation_workspace.test_session_service import (  # noqa: F401
    db_session,
)

REPO_ROOT = Path(__file__).resolve().parents[5]
ALLIANCE_PYTHON_SRC = REPO_ROOT / "packages" / "alliance" / "python" / "src"
if str(ALLIANCE_PYTHON_SRC) not in sys.path:
    sys.path.insert(0, str(ALLIANCE_PYTHON_SRC))

from agr_ai_curation_alliance.domain_packs.topic_entity_tag import (  # noqa: E402
    TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
    TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
    TOPIC_ENTITY_TAG_ADAPTER_KEY,
    TopicTagAbcSubmissionAdapter,
    abc_topic_tag_submission_base_url,
    abc_topic_tag_submission_enabled,
    abc_topic_tag_submission_timeout_seconds,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag.export import (  # noqa: E402
    TopicTagExportAdapter,
)

SECRET_TOKEN = "eyJhbGciOiJSUzI1NiJ9.curator-secret-token-kanban-2253.sig"
ABC_BASE_URL = "https://stage-literature-rest.alliancegenome.org"
REFERENCE_CURIE = "AGRKB:101000000055784"
ACTOR_CLAIMS = {
    "sub": seeds.SESSION_OWNER,
    "email": "curator@alliancegenome.org",
    "cognito:groups": ["WB"],
}


def _canonical_payload(
    *,
    reference_curie: str | None = REFERENCE_CURIE,
    tags: list[dict[str, Any]] | None = None,
    adapter_key: str = TOPIC_ENTITY_TAG_ADAPTER_KEY,
    target_key: str = TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
    bundle_type: str = TOPIC_ENTITY_TAG_ABC_BUNDLE_TYPE,
) -> SubmissionPayloadContract:
    if tags is None:
        tags = [
            {
                "topic": "ATP:0000041",
                "mod_abbreviation": "WB",
                "negated": False,
                "note": "Confirmed expression in body wall muscle.",
            }
        ]
    return SubmissionPayloadContract(
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=target_key,
        adapter_key=adapter_key,
        candidate_ids=["candidate-1"],
        payload_json={
            "schema_version": 1,
            "bundle_type": bundle_type,
            "adapter_key": adapter_key,
            "target_key": target_key,
            "session_id": "session-1",
            "reference_curie": reference_curie,
            "tags": tags,
        },
    )


def _enable_abc_env(monkeypatch, *, base_url: str = ABC_BASE_URL, timeout: str = "15") -> None:
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "true")
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", base_url)
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", timeout)


def _mock_adapter(handler) -> TopicTagAbcSubmissionAdapter:
    transport = httpx.MockTransport(handler)
    return TopicTagAbcSubmissionAdapter(
        http_client_factory=lambda timeout: httpx.Client(
            transport=transport,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
    )


def _abc_validate_response_body(
    *,
    tag_id: int = 5234602,
    outcome: str = "created",
    note: str | None = "Confirmed expression in body wall muscle.",
    negated: bool = False,
) -> dict[str, Any]:
    return {
        "topic_entity_tag_id": tag_id,
        "outcome": outcome,
        "replaced": False,
        "deleted_tag_ids": [],
        "tag": {
            "topic_entity_tag_id": tag_id,
            "reference_curie": REFERENCE_CURIE,
            "topic": "ATP:0000041",
            "negated": negated,
            "note": note,
            "data_novelty": "ATP:0000334",
            "data_context": "ATP:0000335",
            "tag_source": {
                "tag_source_id": 42,
                "source_method": "abc_validate",
                "validation_type": "professional_biocurator",
            },
            "created_by": "curator@alliancegenome.org",
            "updated_by": "curator@alliancegenome.org",
            "date_created": "2026-12-05T12:00:00Z",
            "date_updated": "2026-12-05T12:00:00Z",
        },
    }


def _seed_topic_tag_session(
    db,
    *,
    reference_curie: str | None = REFERENCE_CURIE,
    note: str | None = "  Curator confirmed expression.  ",
    negated: bool = False,
) -> dict[str, str]:
    seeded = seeds._create_decision_session(
        db,
        first_candidate_status=CurationCandidateStatus.ACCEPTED,
    )
    session_row = db.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    session_row.adapter_key = TOPIC_ENTITY_TAG_ADAPTER_KEY
    document = db.get(PDFDocument, session_row.document_id)
    assert document is not None
    document.source_provider_reference_curie = reference_curie

    candidate = db.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert candidate is not None
    candidate.adapter_key = TOPIC_ENTITY_TAG_ADAPTER_KEY
    fields = [
        {"field_key": "topic", "label": "Topic", "value": "ATP:0000041", "order": 0},
        {
            "field_key": "topic_name",
            "label": "Topic name",
            "value": "gene expression in wild type",
            "order": 1,
        },
        {"field_key": "mod_abbreviation", "label": "MOD", "value": "WB", "order": 2},
        {"field_key": "negated", "label": "Negated", "value": negated, "order": 3},
        {"field_key": "rationale", "label": "Rationale", "value": "Agent rationale.", "order": 4},
        {"field_key": "note", "label": "Note", "value": note, "order": 5},
    ]
    candidate.draft.fields = fields
    db.add(session_row)
    db.add(document)
    db.add(candidate)
    db.add(candidate.draft)
    db.commit()
    return seeded


# ---------------------------------------------------------------------------
# Operational limits parity (backend config + isolated alliance package)
# ---------------------------------------------------------------------------


def test_operational_limit_getters_match_across_backend_and_alliance_package(monkeypatch):
    monkeypatch.delenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", raising=False)
    monkeypatch.delenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", raising=False)
    monkeypatch.delenv("ABC_LITERATURE_API_BASE_URL", raising=False)
    monkeypatch.delenv("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", raising=False)

    assert get_abc_topic_tag_submission_enabled() is False
    assert abc_topic_tag_submission_enabled() is False
    assert get_abc_topic_tag_submission_base_url() == ""
    assert abc_topic_tag_submission_base_url() == ""
    assert get_abc_topic_tag_submission_timeout_seconds() == 20.0
    assert abc_topic_tag_submission_timeout_seconds() == 20.0

    # Fallback to ABC_LITERATURE_API_BASE_URL when explicit override is blank.
    monkeypatch.setenv("ABC_LITERATURE_API_BASE_URL", f"{ABC_BASE_URL}/")
    assert get_abc_topic_tag_submission_base_url() == ABC_BASE_URL
    assert abc_topic_tag_submission_base_url() == ABC_BASE_URL

    # Explicit override wins and strips trailing slash.
    override_url = "https://literature-rest.alliancegenome.org/"
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "true")
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", override_url)
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", "35.5")
    assert get_abc_topic_tag_submission_enabled() is True
    assert abc_topic_tag_submission_enabled() is True
    assert get_abc_topic_tag_submission_base_url() == override_url.rstrip("/")
    assert abc_topic_tag_submission_base_url() == override_url.rstrip("/")
    assert get_abc_topic_tag_submission_timeout_seconds() == 35.5
    assert abc_topic_tag_submission_timeout_seconds() == 35.5

    # Invalid timeout falls back safely to 20.0.
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", "-5")
    assert get_abc_topic_tag_submission_timeout_seconds() == 20.0
    assert abc_topic_tag_submission_timeout_seconds() == 20.0


# ---------------------------------------------------------------------------
# Export adapter mode/target guards
# ---------------------------------------------------------------------------


def test_topic_tag_export_adapter_enforces_mode_target_boundaries():
    adapter = TopicTagExportAdapter(adapter_key=TOPIC_ENTITY_TAG_ADAPTER_KEY)
    context = {
        "session_id": "session-1",
        "candidate_count": 0,
        "candidate_ids": [],
        "domain_envelopes": [],
        "domain_envelope_candidates": [],
    }

    with pytest.raises(ValueError, match="does not support export target"):
        adapter.build_submission_payload(
            mode=SubmissionMode.EXPORT,
            target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            payload_context=context,
        )

    with pytest.raises(ValueError, match="does not support direct-submit target"):
        adapter.build_submission_payload(
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key="review_export_bundle",
            payload_context=context,
        )

    with pytest.raises(ValueError, match="does not support direct-submit target"):
        adapter.build_submission_payload(
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key="topic_entity_tag_tsv",
            payload_context=context,
        )


# ---------------------------------------------------------------------------
# Pre-flight readiness checks
# ---------------------------------------------------------------------------


def test_preflight_blocks_when_kill_switch_disabled_without_http_calls(monkeypatch):
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "false")
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", ABC_BASE_URL)
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        raise AssertionError("No HTTP call should happen when kill switch is off")

    adapter = _mock_adapter(handler)
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert readiness.ready is False
    assert any("disabled" in err.lower() for err in readiness.validation_errors)
    assert called == []


def test_preflight_blocks_when_base_url_missing_or_invalid(monkeypatch):
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "true")
    monkeypatch.delenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", raising=False)
    monkeypatch.delenv("ABC_LITERATURE_API_BASE_URL", raising=False)

    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )
    assert readiness.ready is False
    assert any("base url" in err.lower() for err in readiness.validation_errors)

    # Non-HTTP schemes and query-bearing base URLs are also rejected.
    for invalid_url in ("ftp://example.org", "https://example.org?bad=1"):
        monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", invalid_url)
        invalid_readiness = adapter.check_readiness(
            payload=_canonical_payload(),
            auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
        )
        assert invalid_readiness.ready is False
        assert any("base url" in err.lower() for err in invalid_readiness.validation_errors)


def test_preflight_blocks_when_curator_token_missing(monkeypatch):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=None),
    )

    assert readiness.ready is False
    assert any("sign in" in err.lower() for err in readiness.validation_errors)


@pytest.mark.parametrize(
    ("reference_curie", "expected_fragment"),
    [
        (None, "linked to an abc reference"),
        ("   ", "linked to an abc reference"),
        ("PMID:23970418", "valid abc agrkb:"),
        ("AGRKB:../secret", "valid abc agrkb:"),
    ],
)
def test_preflight_blocks_missing_or_invalid_reference_curie(
    monkeypatch, reference_curie, expected_fragment
):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(reference_curie=reference_curie),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert readiness.ready is False
    assert any(expected_fragment in err.lower() for err in readiness.validation_errors)


@pytest.mark.parametrize(
    ("tags", "expected_fragment"),
    [
        ([], "no accepted topic entity tag"),
        (
            [
                {"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": False},
                {"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": True},
            ],
            "only one topic entity tag",
        ),
        ([{"topic": "", "mod_abbreviation": "WB", "negated": False}], "topic curie"),
        ([{"topic": "ATP:0000041", "mod_abbreviation": "", "negated": False}], "mod abbreviation"),
        ([{"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": "false"}], "boolean negated"),
        ([{"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": 1}], "boolean negated"),
    ],
)
def test_preflight_blocks_invalid_tag_cardinality_and_fields(
    monkeypatch, tags, expected_fragment
):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(tags=tags),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert readiness.ready is False
    assert any(expected_fragment in err.lower() for err in readiness.validation_errors)


@pytest.mark.parametrize(
    ("status_code", "body", "expected_message"),
    [
        (404, {"detail": "Not found"}, f"Reference {REFERENCE_CURIE} was not found in ABC."),
        (401, {"detail": "Expired"}, "ABC rejected your Alliance login session; please sign in again."),
        (403, {"detail": "Forbidden"}, "ABC rejected your Alliance login session; please sign in again."),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": False}]},
            "This paper is marked outside the WB corpus in ABC. Move it into the WB corpus in ABC before submitting a topic tag.",
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": None}]},
            "This paper is not yet in the WB corpus in ABC. Add it to the WB corpus in ABC before submitting a topic tag.",
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "FB", "corpus": True}]},
            "This paper is not yet in the WB corpus in ABC. Add it to the WB corpus in ABC before submitting a topic tag.",
        ),
        (
            503,
            {"detail": "Service unavailable"},
            f"Could not verify ABC corpus membership for {REFERENCE_CURIE} (HTTP 503). Please try again.",
        ),
    ],
)
def test_preflight_corpus_check_blocks_and_fails_closed(
    monkeypatch, status_code, body, expected_message
):
    _enable_abc_env(monkeypatch)
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(status_code, json=body)

    adapter = _mock_adapter(handler)
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert readiness.ready is False
    assert readiness.validation_errors == (expected_message,)
    assert len(seen_requests) == 1
    assert seen_requests[0].method == "GET"
    assert seen_requests[0].url.path == f"/reference/{REFERENCE_CURIE}"
    assert seen_requests[0].headers["authorization"] == f"Bearer {SECRET_TOKEN}"


def test_preflight_corpus_check_fails_closed_on_network_errors(monkeypatch):
    _enable_abc_env(monkeypatch)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    timeout_readiness = _mock_adapter(timeout_handler).check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )
    assert timeout_readiness.ready is False
    assert "timed out" in timeout_readiness.validation_errors[0].lower()

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    connect_readiness = _mock_adapter(connect_handler).check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )
    assert connect_readiness.ready is False
    assert "could not reach abc" in connect_readiness.validation_errors[0].lower()


def test_preflight_passes_when_reference_is_in_mod_corpus(monkeypatch):
    _enable_abc_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == f"/reference/{REFERENCE_CURIE}"
        return httpx.Response(
            200,
            json={
                "curie": REFERENCE_CURIE,
                "mod_corpus_associations": [
                    {"mod_abbreviation": "FB", "corpus": False},
                    {"mod_abbreviation": "WB", "corpus": True},
                ],
            },
        )

    readiness = _mock_adapter(handler).check_readiness(
        payload=_canonical_payload(),
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert readiness.ready is True
    assert readiness.validation_errors == ()
    assert readiness.submission_state["in_corpus"] is True
    assert SECRET_TOKEN not in json.dumps(dict(readiness.submission_state))


# ---------------------------------------------------------------------------
# Direct submit & reconcile mapping
# ---------------------------------------------------------------------------


def test_direct_submit_bypasses_no_preflight_guard_when_called_directly(monkeypatch):
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "false")
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", ABC_BASE_URL)
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "POST":
            post_calls += 1
        raise AssertionError("No HTTP request should be issued when disabled")

    result = _mock_adapter(handler).submit(
        payload=_canonical_payload(),
        idempotency_key="direct-disabled-1",
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert result.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert post_calls == 0


@pytest.mark.parametrize(
    ("http_status", "outcome", "note_input", "expect_note_key"),
    [
        (201, "created", "  Verified in Figure 2.  ", True),
        (200, "updated", "   ", False),
        (200, "unchanged", None, False),
    ],
)
def test_submit_sends_canonical_payload_and_maps_accepted_outcomes(
    monkeypatch, http_status, outcome, note_input, expect_note_key
):
    _enable_abc_env(monkeypatch)
    captured_posts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == f"Bearer {SECRET_TOKEN}"
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        if request.method == "POST":
            assert request.url.path == "/topic_entity_tag/validate"
            body = json.loads(request.content.decode("utf-8"))
            captured_posts.append(body)
            return httpx.Response(
                http_status,
                json=_abc_validate_response_body(
                    tag_id=5234602,
                    outcome=outcome,
                    note=body.get("note"),
                ),
            )
        raise AssertionError(f"Unexpected request {request.method} {request.url}")

    tag = {
        "topic": "ATP:0000041",
        "mod_abbreviation": "WB",
        "negated": False,
    }
    if note_input is not None:
        tag["note"] = note_input

    result = _mock_adapter(handler).submit(
        payload=_canonical_payload(tags=[tag]),
        idempotency_key="idem-accept-1",
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert len(captured_posts) == 1
    sent = captured_posts[0]
    expected_keys = {"reference_curie", "topic", "mod_abbreviation", "negated"}
    if expect_note_key:
        expected_keys.add("note")
        assert sent["note"] == "Verified in Figure 2."
    else:
        assert "note" not in sent
    assert set(sent.keys()) == expected_keys
    for forbidden in (
        "data_context",
        "created_by",
        "updated_by",
        "rationale",
        "topic_name",
        "confidence_level",
        "confidence_score",
    ):
        assert forbidden not in sent

    assert result.status is CurationSubmissionStatus.ACCEPTED
    assert result.external_reference == "5234602"
    assert "5234602" in (result.response_message or "")
    assert result.submission_state["outcome"] == outcome
    assert result.submission_state["topic_entity_tag_id"] == 5234602
    assert result.submission_state["data_context"] == "ATP:0000335"
    assert result.submission_state["data_novelty"] == "ATP:0000334"
    assert result.submission_state["tag_source"]["tag_source_id"] == 42
    assert SECRET_TOKEN not in json.dumps(dict(result.submission_state))


@pytest.mark.parametrize(
    ("http_status", "body", "expected_status", "expected_snippet"),
    [
        (401, {"detail": "Invalid token"}, CurationSubmissionStatus.FAILED, "sign in again"),
        (
            403,
            {"detail": "You do not have permission to write WB topic entity tags"},
            CurationSubmissionStatus.VALIDATION_ERRORS,
            "You do not have permission to write WB topic entity tags",
        ),
        (
            400,
            {"detail": "Invalid topic curie"},
            CurationSubmissionStatus.VALIDATION_ERRORS,
            "Invalid topic curie",
        ),
        (
            404,
            {"detail": "Reference not found"},
            CurationSubmissionStatus.VALIDATION_ERRORS,
            "Reference not found",
        ),
        (
            422,
            {"detail": [{"loc": ["body", "topic"], "msg": "Field required"}]},
            CurationSubmissionStatus.VALIDATION_ERRORS,
            "body.topic: Field required",
        ),
        (
            409,
            {"detail": "Conflicting tag state"},
            CurationSubmissionStatus.CONFLICT,
            "Conflicting tag state",
        ),
        (
            503,
            {"detail": "Upstream overloaded"},
            CurationSubmissionStatus.PENDING,
            "HTTP 503",
        ),
    ],
)
def test_submit_maps_abc_error_statuses_cleanly(
    monkeypatch, http_status, body, expected_status, expected_snippet
):
    _enable_abc_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        return httpx.Response(http_status, json=body)

    result = _mock_adapter(handler).submit(
        payload=_canonical_payload(),
        idempotency_key=f"idem-err-{http_status}",
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert result.status is expected_status
    assert expected_snippet in (result.response_message or "")
    assert SECRET_TOKEN not in repr(result)


def test_submit_scrubs_secret_token_even_if_abc_echoes_it_in_error_detail(monkeypatch):
    _enable_abc_env(monkeypatch)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        return httpx.Response(400, json={"detail": f"Echoed secret {SECRET_TOKEN}"})

    result = _mock_adapter(handler).submit(
        payload=_canonical_payload(),
        idempotency_key="idem-scrub-1",
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert result.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert SECRET_TOKEN not in (result.response_message or "")
    assert all(SECRET_TOKEN not in err for err in result.validation_errors)
    assert "[REDACTED]" in (result.response_message or "")


# ---------------------------------------------------------------------------
# End-to-end DB-backed preview, execute, timeout -> retry reconcile, zero leak
# ---------------------------------------------------------------------------


def test_submission_preview_runs_abc_readiness_and_auto_selects_target(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    in_corpus = False

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(
            200,
            json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
        )

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    blocked_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )

    assert blocked_preview.submission.target_key == TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY
    assert blocked_preview.submission.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert blocked_preview.submission.validation_errors == [
        "This paper is marked outside the WB corpus in ABC. Move it into the WB corpus in ABC before submitting a topic tag.",
    ]
    assert blocked_preview.submission.payload is not None
    assert blocked_preview.submission.payload.payload_json["reference_curie"] == REFERENCE_CURIE
    assert blocked_preview.submission.payload.payload_json["tags"] == [
        {
            "topic": "ATP:0000041",
            "mod_abbreviation": "WB",
            "negated": False,
            "note": "Curator confirmed expression.",
        }
    ]
    assert SECRET_TOKEN not in blocked_preview.model_dump_json()

    in_corpus = True
    ready_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
    )
    assert ready_preview.submission.status is CurationSubmissionStatus.PREVIEW_READY
    assert ready_preview.submission.validation_errors == []
    assert ready_preview.submission.submission_state["in_corpus"] is True
    assert SECRET_TOKEN not in ready_preview.model_dump_json()


def test_execute_submission_blocks_before_persisting_when_preflight_fails(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=None)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    with pytest.raises(HTTPException) as exc:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
        )

    assert exc.value.status_code == 400
    assert "AGRKB:" in exc.value.detail["message"]
    assert db_session.scalars(select(SubmissionModel)).all() == []


def test_execute_timeout_then_retry_reconciles_idempotently_with_zero_token_leakage(
    db_session, monkeypatch, caplog
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    post_attempts: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        if request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            post_attempts.append(body)
            if len(post_attempts) == 1:
                raise httpx.ReadTimeout("ABC timed out after writing", request=request)
            return httpx.Response(
                200,
                json=_abc_validate_response_body(
                    tag_id=5234602,
                    outcome="unchanged",
                    note=body.get("note"),
                ),
            )
        raise AssertionError(f"Unexpected request {request.method} {request.url}")

    adapter = _mock_adapter(handler)
    reconcile_calls = 0
    original_reconcile = adapter.reconcile

    def spy_reconcile(*, payload, idempotency_key, auth_context=None):
        nonlocal reconcile_calls
        reconcile_calls += 1
        return original_reconcile(
            payload=payload,
            idempotency_key=idempotency_key,
            auth_context=auth_context,
        )

    monkeypatch.setattr(adapter, "reconcile", spy_reconcile)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    idempotency_key = str(uuid4())
    with caplog.at_level(logging.DEBUG):
        first = submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=idempotency_key,
                target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
        )

    assert len(post_attempts) == 1
    assert first.submission.status is CurationSubmissionStatus.PENDING
    assert first.submission.attempt_state is CurationSubmissionAttemptState.UNKNOWN
    assert first.submission.completed_at is None
    assert first.session.status is not CurationSessionStatus.SUBMITTED

    with caplog.at_level(logging.DEBUG):
        retried = submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            first.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=first.submission.submission_id,
                reason="Reconcile timed-out ABC write",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=SubmissionAuthContext(bearer_token=SECRET_TOKEN),
        )

    assert reconcile_calls == 1
    assert len(post_attempts) == 2
    assert post_attempts[0] == post_attempts[1]
    assert retried.submission.status is CurationSubmissionStatus.ACCEPTED
    assert retried.submission.attempt_state is CurationSubmissionAttemptState.SUCCEEDED
    assert retried.submission.external_reference == "5234602"
    assert retried.submission.submission_state["outcome"] == "unchanged"

    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    assert session_row.status is CurationSessionStatus.SUBMITTED

    # Security invariant: raw curator token never appears in DB, HTTP responses, or logs.
    assert SECRET_TOKEN not in first.model_dump_json()
    assert SECRET_TOKEN not in retried.model_dump_json()
    for row in db_session.scalars(select(SubmissionModel)).all():
        serialized = json.dumps(
            {
                "payload": row.payload,
                "submission_state": row.submission_state,
                "response_message": row.response_message,
                "validation_errors": row.validation_errors,
                "warnings": row.warnings,
                "target_result_history": row.target_result_history,
                "attempt_state_history": row.attempt_state_history,
            },
            default=str,
        )
        assert SECRET_TOKEN not in serialized
    for action_row in db_session.scalars(select(ActionLogModel)).all():
        serialized = json.dumps(
            {
                "actor": action_row.actor,
                "message": action_row.message,
                "action_metadata": action_row.action_metadata,
            },
            default=str,
        )
        assert SECRET_TOKEN not in serialized
    for record in caplog.records:
        assert SECRET_TOKEN not in record.getMessage()
