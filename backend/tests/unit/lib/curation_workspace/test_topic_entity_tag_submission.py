"""Unit tests for KANBAN-2253 guarded ABC direct-submit adapter and token plumbing."""

from __future__ import annotations

import json
import logging
from pathlib import Path
import sys
from typing import Any
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
import sentry_sdk
from fastapi import HTTPException
from sentry_sdk.transport import Transport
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
    SubmissionPreviewConflictError,
)
from src.lib.openai_agents.config import (
    get_abc_topic_tag_submission_base_url,
    get_abc_topic_tag_submission_enabled,
    get_abc_topic_tag_submission_timeout_seconds,
)
from src.lib.observability.sentry import before_send
from src.models.sql.pdf_document import DocumentReferenceLink, PDFDocument
from src.schemas.curation_workspace import (
    CurationActionType,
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

pytest_plugins = ("tests.unit.lib.curation_workspace.test_session_service",)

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
    submission as abc_submission,
)
from agr_ai_curation_alliance.domain_packs.topic_entity_tag.export import (  # noqa: E402
    TopicTagExportAdapter,
)

SECRET_TOKEN = "eyJhbGciOiJSUzI1NiJ9.curator-secret-token-kanban-2253.sig"
ABC_BASE_URL = "https://stage-literature-rest.alliancegenome.org"
REFERENCE_CURIE = "AGRKB:101000000055784"
ACTOR_CLAIMS = {
    "sub": seeds.SESSION_OWNER,
    "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
    "email": "curator@alliancegenome.org",
    "cognito:groups": ["WormBaseCurator"],
}


def _wb_auth_context(token: str | None = SECRET_TOKEN) -> SubmissionAuthContext:
    return SubmissionAuthContext(
        bearer_token=token,
        authorized_group_ids=("WB",),
    )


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
    monkeypatch.delenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", raising=False)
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


@pytest.fixture
def runtime_capture(monkeypatch):
    capture = Mock()
    monkeypatch.setattr(abc_submission, "report_runtime_exception", capture)
    return capture


@pytest.fixture
def sentry_events(monkeypatch):
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "false")
    events = []

    class MemoryTransport(Transport):
        def capture_envelope(self, envelope):
            events.extend(item.get_event() for item in envelope.items if item.headers["type"] == "event")

    with sentry_sdk.Client(
        dsn="http://public@example.invalid/1", transport=MemoryTransport,
        before_send=before_send, default_integrations=False,
    ) as client, sentry_sdk.new_scope() as scope:
        scope.set_client(client)
        scope.add_event_processor(lambda event, hint: {**event, "request": {"url": ABC_BASE_URL}})
        yield events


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


def test_preflight_blocks_when_kill_switch_disabled_without_http_calls(monkeypatch, runtime_capture):
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "false")
    monkeypatch.setenv("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", "ftp://example.org")
    monkeypatch.setenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", "{")
    called = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request)
        raise AssertionError("No HTTP call should happen when kill switch is off")

    adapter = _mock_adapter(handler)
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is False
    assert any("disabled" in err.lower() for err in readiness.validation_errors)
    assert called == []
    runtime_capture.assert_not_called()


@pytest.mark.parametrize("submit", [False, True], ids=["readiness", "submit"])
@pytest.mark.parametrize(
    ("base_url", "reason"),
    [
        ("", "missing_base_url"),
        ("ftp://example.org", "invalid_base_url"),
        (f"https://example.org?token={SECRET_TOKEN}", "invalid_base_url"),
        ("https://example.org#frag", "invalid_base_url"),
        ("https://example.org?", "invalid_base_url"),
        ("https://example.org#", "invalid_base_url"),
        ("https://999.0.0.1", "invalid_base_url"),
        ("https://💥.invalid", "invalid_base_url"),
        ("https://example.org/has space", "invalid_base_url"),
        ("https://private-user@private-host.invalid", "invalid_base_url"),
        ("https://[private-host.invalid", "invalid_base_url"),
        ("https://private-host.invalid:bad-port", "invalid_base_url"),
        ("https://:8080", "invalid_base_url"),
    ],
)
def test_preflight_blocks_when_base_url_missing_or_invalid(
    monkeypatch, sentry_events, base_url, reason, submit
):
    _enable_abc_env(monkeypatch, base_url=base_url)
    monkeypatch.delenv("ABC_LITERATURE_API_BASE_URL", raising=False)

    adapter = _mock_adapter(lambda request: pytest.fail(f"Unexpected {request.method} to ABC"))
    payload = _canonical_payload()
    auth = _wb_auth_context()
    if submit:
        result = adapter.submit(payload=payload, auth_context=auth, idempotency_key=str(uuid4()))
        assert result.status is CurationSubmissionStatus.VALIDATION_ERRORS
    else:
        result = adapter.check_readiness(payload=payload, auth_context=auth)
        assert result.ready is False
    assert result.validation_errors == (
        "ABC submission base URL is not configured "
        "(set ABC_TOPIC_TAG_SUBMISSION_BASE_URL or ABC_LITERATURE_API_BASE_URL).",
    )
    assert result.response_message == result.validation_errors[0]
    _assert_one_sanitized_event(sentry_events, "preflight", reason)
    if base_url:
        assert base_url not in json.dumps(sentry_events, ensure_ascii=False)


@pytest.mark.parametrize(
    ("base_url", "reason", "error_count"),
    [
        (ABC_BASE_URL, "invalid_source_ids", 1),
        ("ftp://private-host.invalid", "invalid_base_url", 2),
    ],
)
def test_preflight_source_config_reports_once_even_with_invalid_url(
    monkeypatch, sentry_events, base_url, reason, error_count
):
    _enable_abc_env(monkeypatch, base_url=base_url)
    monkeypatch.setenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", '{"WB": "private-source"')
    adapter = _mock_adapter(lambda request: pytest.fail(f"Unexpected {request.method} to ABC"))

    readiness = adapter.check_readiness(payload=_canonical_payload(), auth_context=_wb_auth_context())

    assert not readiness.ready
    assert len(readiness.validation_errors) == error_count
    assert readiness.validation_errors[-1] == (
        "Invalid ABC_TOPIC_TAG_SOURCE_IDS_JSON: "
        "expected a valid JSON object mapping MODs to positive integers."
    )
    assert readiness.response_message == readiness.validation_errors[0]
    _assert_one_sanitized_event(sentry_events, "preflight", reason)


@pytest.mark.parametrize(
    ("config", "reason"),
    [
        ("{", "valid JSON object"),
        ("null", "JSON object"),
        ('[["WB", 242]]', "JSON object"),
        ('{"WB": true}', "positive integer"),
        ('{"WB": 242.0}', "positive integer"),
        ('{"WB": "242"}', "positive integer"),
        ('{"WB": 0}', "positive integer"),
        ('{"WB": 242, "FB": -1}', "positive integer"),
        ('{"UNKNOWN": 242}', "MOD keys"),
        ('{" ": 242}', "MOD keys"),
        ('{"wb": 242, " WB ": 243}', "duplicate MOD"),
        ('{"WB": 242, "WB": 243}', "duplicate MOD"),
    ],
)
def test_invalid_source_map_blocks_preflight_and_submit(monkeypatch, runtime_capture, config, reason):
    _enable_abc_env(monkeypatch)
    monkeypatch.setenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", config)
    adapter = _mock_adapter(lambda request: pytest.fail(f"Unexpected {request.method} to ABC"))
    payload = _canonical_payload()
    auth = _wb_auth_context()

    readiness = adapter.check_readiness(payload=payload, auth_context=auth)
    runtime_capture.assert_called_once()
    runtime_capture.reset_mock()
    runtime_capture.side_effect = RuntimeError("capture unavailable")
    result = adapter.submit(payload=payload, auth_context=auth, idempotency_key=str(uuid4()))

    runtime_capture.assert_called_once()
    (error,) = runtime_capture.call_args.args
    assert error.__context__ is None
    assert error.__cause__ is None
    assert runtime_capture.call_args.kwargs["include_request"] is False
    assert runtime_capture.call_args.kwargs["tags"] == {
        "phase": "preflight", "failure_type": "invalid_source_ids"
    }
    assert not readiness.ready
    assert result.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert result.validation_errors == readiness.validation_errors
    assert result.response_message == readiness.response_message
    assert any("ABC_TOPIC_TAG_SOURCE_IDS_JSON" in err and reason in err for err in result.validation_errors)


def test_preflight_blocks_when_curator_token_missing(monkeypatch, runtime_capture):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(token=None),
    )

    assert readiness.ready is False
    assert any("sign in" in err.lower() for err in readiness.validation_errors)
    runtime_capture.assert_not_called()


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
    monkeypatch, runtime_capture, reference_curie, expected_fragment
):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(reference_curie=reference_curie),
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is False
    assert any(expected_fragment in err.lower() for err in readiness.validation_errors)
    runtime_capture.assert_not_called()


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
        (
            [{"topic": "ATP:0000041", "mod_abbreviation": "UNKNOWN_MOD", "negated": False}],
            "not a supported alliance data provider",
        ),
        ([{"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": "false"}], "boolean negated"),
        ([{"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": 1}], "boolean negated"),
    ],
)
def test_preflight_blocks_invalid_tag_cardinality_and_fields(
    monkeypatch, runtime_capture, tags, expected_fragment
):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(lambda _req: (_ for _ in ()).throw(AssertionError("unexpected HTTP")))

    readiness = adapter.check_readiness(
        payload=_canonical_payload(tags=tags),
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is False
    assert any(expected_fragment in err.lower() for err in readiness.validation_errors)
    runtime_capture.assert_not_called()


@pytest.mark.parametrize(
    ("status_code", "body", "expected_message", "expect_capture"),
    [
        (404, {"detail": "Not found"}, f"Reference {REFERENCE_CURIE} was not found in ABC.", False),
        (401, {"detail": "Expired"}, "ABC rejected your Alliance login session; please sign in again.", False),
        (403, {"detail": "Forbidden"}, "ABC rejected your Alliance login session; please sign in again.", False),
        (
            422, {"detail": "Invalid reference"},
            f"Could not verify ABC corpus membership for {REFERENCE_CURIE} (HTTP 422). Please try again.",
            False,
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": "true"}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": 1}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB"}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": 123, "corpus": True}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": "true"}, {"mod_abbreviation": "FB", "corpus": True}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {"mod_corpus_associations": ["not-a-dict", {"mod_abbreviation": "FB", "corpus": True}]},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            200,
            {},
            f"ABC returned an unexpected corpus response for {REFERENCE_CURIE}. Please try again.",
            True,
        ),
        (
            503,
            {"detail": "Service unavailable"},
            f"Could not verify ABC corpus membership for {REFERENCE_CURIE} (HTTP 503). Please try again.",
            True,
        ),
    ],
)
def test_preflight_corpus_check_blocks_and_fails_closed(
    monkeypatch, runtime_capture, status_code, body, expected_message, expect_capture
):
    _enable_abc_env(monkeypatch)
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(status_code, json=body)

    adapter = _mock_adapter(handler)
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is False
    assert readiness.validation_errors == (expected_message,)
    assert len(seen_requests) == 1
    assert seen_requests[0].method == "GET"
    assert seen_requests[0].url.path == f"/reference/{REFERENCE_CURIE}"
    assert seen_requests[0].headers["authorization"] == f"Bearer {SECRET_TOKEN}"
    if expect_capture:
        runtime_capture.assert_called_once()
    else:
        runtime_capture.assert_not_called()


@pytest.mark.parametrize(
    ("body", "expected_status", "expected_members", "expected_warning"),
    [
        (
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": False}]},
            "outside_corpus",
            [],
            (
                "This paper is marked outside the WB corpus in ABC. "
                "Submitting this topic tag will move it into the WB corpus in ABC."
            ),
        ),
        (
            {
                "mod_corpus_associations": [
                    {"mod_abbreviation": "WB", "corpus": False},
                    {"mod_abbreviation": "FB", "corpus": True},
                    {"mod_abbreviation": "untrusted@example.org", "corpus": True},
                ]
            },
            "outside_corpus",
            ["FB"],
            (
                "This paper is marked outside the WB corpus in ABC (currently in: FB). "
                "Submitting this topic tag will move it into the WB corpus in ABC."
            ),
        ),
        (
            {"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": None}]},
            "unconfirmed_corpus",
            [],
            (
                "This paper is not yet confirmed in the WB corpus in ABC. "
                "Submitting this topic tag will add it to the WB corpus in ABC."
            ),
        ),
        (
            {"mod_corpus_associations": [{"mod_abbreviation": "FB", "corpus": True}]},
            "not_in_corpus",
            ["FB"],
            (
                "This paper is not yet in the WB corpus in ABC (currently in: FB). "
                "Submitting this topic tag will add it to the WB corpus in ABC."
            ),
        ),
        (
            {"mod_corpus_associations": []},
            "not_in_corpus",
            [],
            (
                "This paper is not yet in the WB corpus in ABC. "
                "Submitting this topic tag will add it to the WB corpus in ABC."
            ),
        ),
        (
            {"mod_corpus_associations": [{"mod_abbreviation": "AGR", "corpus": True}]},
            "not_in_corpus",
            [],
            (
                "This paper is not yet in the WB corpus in ABC. "
                "Submitting this topic tag will add it to the WB corpus in ABC."
            ),
        ),
    ],
)
def test_preflight_corpus_non_membership_warns_without_blocking(
    monkeypatch, runtime_capture, body, expected_status, expected_members, expected_warning
):
    _enable_abc_env(monkeypatch)
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        if request.method == "GET":
            return httpx.Response(200, json=body)
        if request.method == "POST":
            return httpx.Response(201, json={"outcome": "created", "topic_entity_tag_id": 98765})
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = _mock_adapter(handler)
    readiness = adapter.check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is True
    assert readiness.validation_errors == ()
    assert readiness.warnings == (expected_warning,)
    assert readiness.submission_state["preflight_ready"] is True
    assert readiness.submission_state["in_corpus"] is False
    assert readiness.submission_state["corpus_check_status"] == expected_status
    assert readiness.submission_state["corpus_member_mods"] == expected_members
    assert len(seen_requests) == 1
    runtime_capture.assert_not_called()

    # Non-blocking warning permits direct submit once the warning is confirmed and preserves it.
    result = adapter.submit(
        payload=_canonical_payload(),
        idempotency_key="idem-out-of-corpus",
        auth_context=_wb_auth_context(),
        confirmed_warnings=readiness.warnings,
    )
    assert result.status is CurationSubmissionStatus.ACCEPTED
    assert result.external_reference == "98765"
    assert result.warnings == (expected_warning,)


def test_preflight_corpus_check_fails_closed_on_network_errors(monkeypatch, runtime_capture):
    _enable_abc_env(monkeypatch)
    runtime_capture.side_effect = RuntimeError("capture unavailable")

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    timeout_readiness = _mock_adapter(timeout_handler).check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )
    assert timeout_readiness.ready is False
    assert "timed out" in timeout_readiness.validation_errors[0].lower()

    def connect_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    connect_readiness = _mock_adapter(connect_handler).check_readiness(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )
    assert connect_readiness.ready is False
    assert "could not reach abc" in connect_readiness.validation_errors[0].lower()
    assert connect_readiness.submission_state["corpus_check_status"] == "transport_error"
    assert runtime_capture.call_count == 2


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
        auth_context=_wb_auth_context(),
    )

    assert readiness.ready is True
    assert readiness.validation_errors == ()
    assert readiness.submission_state["in_corpus"] is True
    assert SECRET_TOKEN not in json.dumps(dict(readiness.submission_state))


# ---------------------------------------------------------------------------
# Direct submit mapping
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
        auth_context=_wb_auth_context(),
    )

    assert result.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert post_calls == 0


@pytest.mark.parametrize(
    ("config", "expected_source_id"),
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("{}", None),
        ('{"FB": 35}', None),
        ('{"FB": 35, "WB": 242}', 242),
        ('{"wb": 17}', 17),
    ],
)
def test_submit_selects_source_by_normalized_mod(monkeypatch, config, expected_source_id):
    _enable_abc_env(monkeypatch)
    if config is not None:
        monkeypatch.setenv("ABC_TOPIC_TAG_SOURCE_IDS_JSON", config)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]})
        assert request.method == "POST"
        assert request.url.path == "/topic_entity_tag/validate"
        body = json.loads(request.content)
        assert body["mod_abbreviation"] == "WB"
        if expected_source_id is None:
            assert "tag_source_id" not in body
        else:
            assert type(body["tag_source_id"]) is int
            assert body["tag_source_id"] == expected_source_id
        return httpx.Response(201, json=_abc_validate_response_body())

    tag = {"topic": "ATP:0000041", "mod_abbreviation": "wb", "negated": False}
    result = _mock_adapter(handler).submit(
        payload=_canonical_payload(tags=[tag]), idempotency_key="source-by-mod", auth_context=_wb_auth_context(),
    )
    assert result.status is CurationSubmissionStatus.ACCEPTED


@pytest.mark.parametrize(
    ("http_status", "outcome", "note_input", "expect_note_key"),
    [
        (201, "created", "  Verified in Figure 2.  ", True),
        (200, "updated", "   ", False),
        (200, "unchanged", None, False),
    ],
)
def test_submit_sends_canonical_payload_and_maps_accepted_outcomes(
    monkeypatch, runtime_capture, http_status, outcome, note_input, expect_note_key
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
        auth_context=_wb_auth_context(),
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
    runtime_capture.assert_not_called()
    assert result.external_reference == "5234602"
    assert "5234602" in (result.response_message or "")
    assert result.submission_state is not None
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
        (
            201,
            {"tag": {"note": "Private upstream note"}},
            CurationSubmissionStatus.PENDING,
            "did not include topic_entity_tag_id",
        ),
    ],
)
def test_submit_maps_abc_error_statuses_cleanly(
    monkeypatch, runtime_capture, http_status, body, expected_status, expected_snippet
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
        auth_context=_wb_auth_context(),
    )

    assert result.status is expected_status
    assert expected_snippet in (result.response_message or "")
    assert SECRET_TOKEN not in repr(result)
    if expected_status is not CurationSubmissionStatus.PENDING:
        runtime_capture.assert_not_called()
    else:
        runtime_capture.assert_called_once()
        reason = "missing_tag_id" if http_status == 201 else "upstream_http_error"
        assert runtime_capture.call_args.kwargs["tags"] == {"phase": "write", "failure_type": reason}


@pytest.mark.parametrize("phase", ["preflight", "write"])
@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        (httpx.ReadTimeout, "timeout"),
        (httpx.ConnectError, "transport_error"),
        (httpx.Response(503, text="private upstream message"), "upstream_http_error"),
        (httpx.Response(429, text="private upstream message"), "upstream_http_error"),
        (httpx.Response(200, text="private non-JSON body"), "invalid_json"),
        (httpx.Response(200, json=["private response data"]), "invalid_body"),
    ],
)
def test_abc_outage_reports_one_sanitized_event(monkeypatch, sentry_events, phase, failure, reason):
    _enable_abc_env(monkeypatch)

    def handler(request):
        if phase == "write" and request.method == "GET":
            return httpx.Response(
                200, json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]}
            )
        if isinstance(failure, type):
            raise failure("private transport details", request=request)
        return failure

    adapter = _mock_adapter(handler)
    payload = _canonical_payload(tags=[
        {"topic": "ATP:0000041", "mod_abbreviation": "WB", "negated": False, "note": "private note"}
    ])
    if phase == "preflight":
        readiness = adapter.check_readiness(payload=payload, auth_context=_wb_auth_context())
        assert readiness.ready is False
    else:
        result = adapter.submit(
            payload=payload, auth_context=_wb_auth_context(), idempotency_key="private-key"
        )
        assert result.status is CurationSubmissionStatus.PENDING
        assert result.submission_state is not None
        assert result.submission_state["reconcile_reason"] == reason

    _assert_one_sanitized_event(sentry_events, phase, reason)


def _submit_with_acknowledgment(monkeypatch, status_code, body):
    _enable_abc_env(monkeypatch)

    def handler(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]}
            )
        return httpx.Response(status_code, json=body)

    return _mock_adapter(handler).submit(
        payload=_canonical_payload(), auth_context=_wb_auth_context(), idempotency_key="private-key"
    )


@pytest.mark.parametrize("status_code", [200, 201])
@pytest.mark.parametrize(
    ("body", "expected_id"),
    [
        ({"topic_entity_tag_id": 0, "tag": {"topic_entity_tag_id": 42}}, 0),
        ({"topic_entity_tag_id": " tag-42 "}, " tag-42 "),
        ({"tag": {"topic_entity_tag_id": 42}}, 42),
        ({"topic_entity_tag_id": None, "tag": {"topic_entity_tag_id": "tag-42"}}, "tag-42"),
    ],
)
def test_submit_accepts_scalar_tag_id(monkeypatch, runtime_capture, status_code, body, expected_id):
    result = _submit_with_acknowledgment(monkeypatch, status_code, body)

    assert result.status is CurationSubmissionStatus.ACCEPTED
    assert result.external_reference == str(expected_id).strip()
    assert result.submission_state is not None
    assert result.submission_state["topic_entity_tag_id"] == expected_id
    runtime_capture.assert_not_called()


@pytest.mark.parametrize("status_code", [200, 201])
@pytest.mark.parametrize("nested", [False, True], ids=["top", "nested"])
@pytest.mark.parametrize(
    ("receipt", "reason"),
    [
        ({}, "missing_tag_id"),
        ({"topic_entity_tag_id": None}, "missing_tag_id"),
        ({"topic_entity_tag_id": {}}, "invalid_tag_id"),
        ({"topic_entity_tag_id": []}, "invalid_tag_id"),
        ({"topic_entity_tag_id": 1.5}, "invalid_tag_id"),
        ({"topic_entity_tag_id": True}, "invalid_tag_id"),
        ({"topic_entity_tag_id": False}, "invalid_tag_id"),
        ({"topic_entity_tag_id": ""}, "invalid_tag_id"),
        ({"topic_entity_tag_id": "  "}, "invalid_tag_id"),
        ({"topic_entity_tag_id": {"id": "private tag ID"}}, "invalid_tag_id"),
    ],
)
def test_submit_rejects_malformed_tag_id(
    monkeypatch, sentry_events, status_code, nested, receipt, reason
):
    body = {"tag": receipt} if nested else dict(receipt)
    body["detail"] = "private response data"
    result = _submit_with_acknowledgment(monkeypatch, status_code, body)

    assert result.status is CurationSubmissionStatus.PENDING
    assert result.external_reference is None
    assert result.submission_state is not None
    assert result.submission_state["reconcile_reason"] == reason
    assert result.submission_state["http_status"] == status_code
    assert "topic_entity_tag_id" not in result.submission_state
    assert "topic_entity_tag_id" not in result.target_result_history[0]
    _assert_one_sanitized_event(sentry_events, "write", reason)


@pytest.mark.parametrize("status_code", [202, 204])
def test_unexpected_write_acknowledgment_reports_one_sanitized_event(
    monkeypatch, sentry_events, status_code
):
    result = _submit_with_acknowledgment(monkeypatch, status_code, None)
    assert result.status is CurationSubmissionStatus.PENDING
    assert result.submission_state is not None
    assert result.submission_state["http_status"] == status_code
    _assert_one_sanitized_event(sentry_events, "write", "unexpected_success_status")


def _assert_one_sanitized_event(events, phase, reason):
    (event,) = events
    assert event["tags"]["phase"] == phase
    assert event["tags"]["failure_type"] == reason
    assert event["fingerprint"] == ["abc_direct_submission", phase, reason]
    (error,) = event["exception"]["values"]
    assert error["value"] == "ABC topic entity tag submission operation failed."
    assert "request" not in event
    serialized = json.dumps(event)
    for private_value in (
        REFERENCE_CURIE, SECRET_TOKEN, ABC_BASE_URL, "private-key", "candidate-1", "session-1",
        "private note", "Confirmed expression in body wall muscle.", "ATP:0000041",
        "private transport details", "private upstream message", "private non-JSON body",
        "private response data", "private tag ID",
        "private-user", "private-host", "private-source",
    ):
        assert private_value not in serialized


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
        auth_context=_wb_auth_context(),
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

    warned_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )

    assert warned_preview.preview_proof
    assert warned_preview.submission.target_key == TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY
    assert warned_preview.submission.status is CurationSubmissionStatus.PREVIEW_READY
    assert warned_preview.submission.validation_errors == []
    assert warned_preview.submission.warnings == [
        (
            "This paper is marked outside the WB corpus in ABC. "
            "Submitting this topic tag will move it into the WB corpus in ABC."
        ),
    ]
    assert warned_preview.submission.submission_state["preflight_ready"] is True
    assert warned_preview.submission.submission_state["in_corpus"] is False
    assert warned_preview.submission.submission_state["corpus_check_status"] == "outside_corpus"
    assert warned_preview.submission.payload is not None
    assert warned_preview.submission.payload.payload_json["reference_curie"] == REFERENCE_CURIE
    assert warned_preview.submission.payload.payload_json["tags"] == [
        {
            "topic": "ATP:0000041",
            "mod_abbreviation": "WB",
            "negated": False,
            "note": "Curator confirmed expression.",
        }
    ]
    assert SECRET_TOKEN not in warned_preview.model_dump_json()
    summary = warned_preview.confirmation_summary
    assert summary is not None
    assert summary.ready_context is None
    assert [[(field.label, field.value) for field in group.fields] for group in summary.groups] == [
        [("Reference CURIE", REFERENCE_CURIE)],
        [("Topic", "ATP:0000041"), ("MOD", "WB"), ("Verdict", "Has data"), ("Note", "Curator confirmed expression.")],
    ]

    in_corpus = True
    ready_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert ready_preview.preview_proof
    assert ready_preview.submission.status is CurationSubmissionStatus.PREVIEW_READY
    assert ready_preview.submission.validation_errors == []
    assert ready_preview.submission.warnings == []
    assert ready_preview.submission.submission_state["in_corpus"] is True
    assert ready_preview.confirmation_summary is not None
    assert ready_preview.confirmation_summary.ready_context == "In corpus"
    assert ready_preview.confirmation_summary.groups == summary.groups
    assert SECRET_TOKEN not in ready_preview.model_dump_json()


def test_execute_submission_requires_recheck_when_new_corpus_warning_appears_after_preview(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    in_corpus = True
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
            )
        if request.method == "POST":
            post_calls += 1
            return httpx.Response(
                201,
                json={"outcome": "created", "topic_entity_tag_id": 55501},
            )
        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    # 1) Preview when in-corpus (0 warnings), then paper moves outside corpus before Submit -> 409 conflict.
    in_corpus_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            candidate_ids=[seeded["first_candidate_id"]],
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert in_corpus_preview.preview_proof
    assert in_corpus_preview.submission.warnings == []

    in_corpus = False
    stale_request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
        candidate_ids=[seeded["first_candidate_id"]],
        idempotency_key=in_corpus_preview.submission.submission_id,
        preview_proof=in_corpus_preview.preview_proof,
    )
    with pytest.raises(HTTPException) as exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            stale_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    # Even if corpus membership is restored, the invalidated preview key stays rejected until re-previewed.
    in_corpus = True
    with pytest.raises(HTTPException) as replay_exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            stale_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert replay_exc_info.value.status_code == 409
    assert replay_exc_info.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    # 2) Re-preview while outside corpus shows the warning; confirming that preview succeeds cleanly.
    in_corpus = False
    warned_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            candidate_ids=[seeded["first_candidate_id"]],
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert warned_preview.preview_proof
    assert len(warned_preview.submission.warnings) == 1
    assert "marked outside the WB corpus" in warned_preview.submission.warnings[0]

    executed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            candidate_ids=[seeded["first_candidate_id"]],
            idempotency_key=warned_preview.submission.submission_id,
            preview_proof=warned_preview.preview_proof,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert executed.submission.status is CurationSubmissionStatus.ACCEPTED
    assert executed.submission.external_reference == "55501"
    assert post_calls == 1


def _preview_request(db, seeded):
    preview = submission_module.submission_preview(
        db,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            candidate_ids=[seeded["first_candidate_id"]],
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert preview.submission.status is CurationSubmissionStatus.PREVIEW_READY
    db.commit()
    return CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        idempotency_key=preview.submission.submission_id,
        preview_proof=preview.preview_proof,
        target_key=preview.submission.target_key,
        candidate_ids=preview.submission.payload.candidate_ids,
    )


@pytest.fixture
def linked_preview(db_session, monkeypatch):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=None, note="Before")
    session = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    link = DocumentReferenceLink(
        document_id=session.document_id, provider="abc",
        reference_curie=REFERENCE_CURIE, linked_at=seeds._now(),
    )
    db_session.add(link)
    db_session.commit()
    posts = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(
                200, json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        body = json.loads(request.content)
        posts.append(body)
        return httpx.Response(201, json=_abc_validate_response_body(
            tag_id=5234602, outcome="created", note=body.get("note"), negated=body["negated"],
        ))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module, "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )
    request = _preview_request(db_session, seeded)

    def execute(current):
        return submission_module.execute_submission(
            db_session, seeded["session_id"], current,
            actor_claims=ACTOR_CLAIMS, auth_context=_wb_auth_context(),
        )

    return seeded, link, request, posts, execute


@pytest.mark.parametrize("change", [
    "relink", "note", "negated", "topic", "missing", "altered", "malformed", "key", "target", "selection",
])
def test_first_send_requires_current_preview(db_session, linked_preview, change):
    seeded, link, request, posts, execute = linked_preview
    edits = {"note": "After", "negated": True, "topic": "ATP:0000042"}
    if change == "relink":
        link.reference_curie = "AGRKB:101000000055785"
    elif change in edits:
        draft = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"])).draft
        draft.fields = [
            {**field, "value": edits[change]} if field["field_key"] == change else field
            for field in draft.fields
        ]
        draft.version += 1
    else:
        request = request.model_copy(update={
            "missing": {"preview_proof": None},
            "altered": {"preview_proof": str(uuid4())},
            "malformed": {"preview_proof": "invalid"},
            "key": {"idempotency_key": str(uuid4())},
            "target": {"target_key": "other"},
            "selection": {"candidate_ids": [seeded["second_candidate_id"]]},
        }[change])
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        execute(request)
    assert exc.value.status_code == 409
    assert "preview" in str(exc.value.detail).lower()
    assert posts == []
    assert db_session.scalars(select(SubmissionModel)).all() == []

    fresh = _preview_request(db_session, seeded)
    result = execute(fresh)
    assert result.submission.status is CurationSubmissionStatus.ACCEPTED
    assert execute(fresh).submission.submission_id == result.submission.submission_id
    assert posts == [{
        "reference_curie": link.reference_curie,
        "topic": "ATP:0000042" if change == "topic" else "ATP:0000041",
        "mod_abbreviation": "WB",
        "note": "After" if change == "note" else "Before",
        "negated": change == "negated",
    }]


def test_relink_during_staging_cannot_replace_the_checked_body(linked_preview, monkeypatch):
    _, link, request, posts, execute = linked_preview
    set_state = submission_module._set_attempt_state

    def relink_when_staged(row, state, **kwargs):
        if state == CurationSubmissionAttemptState.PENDING:
            link.reference_curie = "AGRKB:101000000055785"
        set_state(row, state, **kwargs)

    monkeypatch.setattr(submission_module, "_set_attempt_state", relink_when_staged)
    receipt = execute(request)
    assert link.reference_curie != REFERENCE_CURIE
    assert receipt.submission.payload.payload_json["reference_curie"] == REFERENCE_CURIE
    assert [post["reference_curie"] for post in posts] == [REFERENCE_CURIE]


def test_interrupted_send_reconciles_the_stored_preview_after_relink(db_session, linked_preview):
    _, link, request, posts, execute = linked_preview
    first = execute(request)
    db_session.rollback()  # The POST landed but the caller's finalization commit failed.
    assert db_session.scalar(select(SubmissionModel)).attempt_state == CurationSubmissionAttemptState.SENDING
    link.reference_curie = "AGRKB:101000000055785"
    db_session.commit()

    reconciled = execute(request)
    assert reconciled.submission.submission_id == first.submission.submission_id
    assert reconciled.submission.attempt_state == CurationSubmissionAttemptState.UNKNOWN
    assert reconciled.submission.payload.payload_json["reference_curie"] == REFERENCE_CURIE
    assert len(posts) == 1


def test_preview_tracks_canonical_fields_and_cannot_be_reused_after_cleanup(db_session, linked_preview):
    seeded, _, request, posts, execute = linked_preview
    draft = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"])).draft
    edits = {"topic": " ATP:0000041 ", "note": " Before ", "mod_abbreviation": " wb ", "rationale": "Edited"}
    draft.fields = [
        {**field, "value": edits[field["field_key"]]} if field["field_key"] in edits else field
        for field in draft.fields
    ]
    draft.version += 1
    db_session.commit()
    assert execute(request).submission.status is CurationSubmissionStatus.ACCEPTED
    db_session.commit()
    expires = db_session.scalar(select(SubmissionModel.retention_expires_at))
    assert submission_module.purge_expired_submission_attempts(db_session, before=expires) == 1
    db_session.commit()
    with pytest.raises(HTTPException) as exc:
        execute(request)
    assert exc.value.status_code == 409
    assert len(posts) == 1


def test_preview_does_not_authorize_another_owner_or_session(db_session, linked_preview):
    seeded, link, request, posts, _ = linked_preview
    with pytest.raises(HTTPException) as exc:
        submission_module.execute_submission(
            db_session, seeded["session_id"], request,
            actor_claims={**ACTOR_CLAIMS, "sub": "other-owner"}, auth_context=_wb_auth_context(),
        )
    assert exc.value.status_code == 404
    other = seeds._create_review_session(
        db_session, document_id=str(link.document_id), flow_run_id=None,
        status=CurationSessionStatus.NEW, prepared_at=seeds._now(), last_worked_at=None,
        reviewed_candidates=0, pending_candidates=1,
    )
    with pytest.raises(HTTPException) as exc:
        submission_module.execute_submission(
            db_session, other.id,
            request.model_copy(update={"session_id": str(other.id)}),
            actor_claims=ACTOR_CLAIMS, auth_context=_wb_auth_context(),
        )
    assert exc.value.status_code == 409
    assert posts == []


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
            auth_context=_wb_auth_context(),
        )

    assert exc.value.status_code == 400
    assert "AGRKB:" in exc.value.detail["message"]
    assert db_session.scalars(select(SubmissionModel)).all() == []


@pytest.mark.parametrize(
    ("write_status", "write_body"),
    [
        (None, None),
        (202, None),
        (204, None),
        (200, {"topic_entity_tag_id": {}, "tag": {"topic_entity_tag_id": 42}}),
        (201, {"tag": {"topic_entity_tag_id": []}}),
    ],
)
def test_retry_after_uncertain_write_preserves_intervening_abc_edit(
    db_session, monkeypatch, caplog, runtime_capture, write_status, write_body
):
    _enable_abc_env(monkeypatch)
    runtime_capture.side_effect = RuntimeError("capture unavailable")
    seeded = _seed_topic_tag_session(db_session, note="Initial note", negated=False)
    abc_tag: dict[str, Any] = {}
    write_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal write_count
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        if request.method == "POST" and request.url.path == "/topic_entity_tag/validate":
            write_count += 1
            abc_tag.update(json.loads(request.content))
            if write_count == 1:
                if write_status is None:
                    raise httpx.ReadTimeout("ABC timed out after writing", request=request)
                return httpx.Response(write_status, json=write_body)
            return httpx.Response(
                200,
                json=_abc_validate_response_body(
                    tag_id=5234602,
                    outcome="updated",
                    note=abc_tag["note"],
                    negated=abc_tag["negated"],
                ),
            )
        raise AssertionError(f"Unexpected request {request.method} {request.url}")

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    with caplog.at_level(logging.DEBUG):
        first = submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert "Check the tag in ABC" in first.submission.response_message
    assert write_count == 1
    assert abc_tag["note"] == "Initial note"
    assert abc_tag["negated"] is False
    assert first.submission.status is CurationSubmissionStatus.PENDING
    assert first.submission.attempt_state is CurationSubmissionAttemptState.UNKNOWN
    assert first.submission.external_reference is None
    assert first.submission.completed_at is None
    assert first.session.status is not CurationSessionStatus.SUBMITTED
    db_session.commit()
    db_session.expire_all()
    stored = db_session.get(SubmissionModel, UUID(first.submission.submission_id))
    assert stored is not None
    assert stored.status is CurationSubmissionStatus.PENDING
    assert stored.attempt_state is CurationSubmissionAttemptState.UNKNOWN
    assert stored.external_reference is None
    assert stored.completed_at is None

    # A second curator changes the tag in ABC after the original write landed.
    abc_tag.update(note="Revised by another curator", negated=True)

    with caplog.at_level(logging.DEBUG):
        retried = submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            first.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=first.submission.submission_id,
                reason="Reconcile uncertain ABC write",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert write_count == 1
    assert abc_tag["note"] == "Revised by another curator"
    assert abc_tag["negated"] is True
    assert retried.submission.submission_id == first.submission.submission_id
    assert retried.submission.status is CurationSubmissionStatus.PENDING
    assert retried.submission.attempt_state is CurationSubmissionAttemptState.UNKNOWN
    assert retried.submission.completed_at is None
    assert retried.submission.external_reference is None
    assert "no duplicate mutation was sent" in retried.submission.response_message
    runtime_capture.assert_called_once()

    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    assert session_row.status is not CurationSessionStatus.SUBMITTED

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


def test_preflight_evaluation_repr_and_str_never_expose_raw_bearer_token(monkeypatch):
    _enable_abc_env(monkeypatch)
    adapter = _mock_adapter(
        lambda _req: httpx.Response(
            200,
            json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
        )
    )

    evaluation = adapter._evaluate_preflight(
        payload=_canonical_payload(),
        auth_context=_wb_auth_context(),
    )

    assert evaluation.readiness.ready is True
    assert SECRET_TOKEN not in repr(evaluation)
    assert SECRET_TOKEN not in str(evaluation)


def test_preflight_and_execute_reject_cross_mod_curator_before_any_abc_http_call(
    db_session, monkeypatch, runtime_capture
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    http_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        http_calls.append(request)
        raise AssertionError("No ABC HTTP call should occur for unauthorized MOD")

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    zfin_claims = {
        "sub": seeds.SESSION_OWNER,
        "iss": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
        "email": "zfin-curator@alliancegenome.org",
        "cognito:groups": ["ZFINCurator"],
    }
    zfin_auth = SubmissionAuthContext(
        bearer_token=SECRET_TOKEN,
        authorized_group_ids=("ZFIN",),
    )

    preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
        ),
        actor_claims=zfin_claims,
        auth_context=zfin_auth,
    )
    assert preview.submission.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert any("not authorized to submit wb" in err.lower() for err in preview.submission.validation_errors)

    with pytest.raises(HTTPException) as exc:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            CurationSubmissionExecuteRequest(
                session_id=seeded["session_id"],
                idempotency_key=str(uuid4()),
                target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            ),
            actor_claims=zfin_claims,
            auth_context=zfin_auth,
        )
    assert exc.value.status_code == 400
    assert "not authorized to submit wb" in exc.value.detail["message"].lower()
    assert db_session.scalars(select(SubmissionModel)).all() == []
    assert http_calls == []
    runtime_capture.assert_not_called()


def test_post_submit_curator_edit_rejects_reused_key_and_updates_with_new_key(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(
        db_session,
        reference_curie=REFERENCE_CURIE,
        note="Initial note",
        negated=False,
    )
    posted_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        body = json.loads(request.content.decode("utf-8"))
        posted_bodies.append(body)
        outcome = "created" if len(posted_bodies) == 1 else "updated"
        return httpx.Response(
            201 if outcome == "created" else 200,
            json=_abc_validate_response_body(
                tag_id=5234602,
                outcome=outcome,
                note=body.get("note"),
                negated=body["negated"],
            ),
        )

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    first = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert first.submission.status is CurationSubmissionStatus.ACCEPTED
    assert first.submission.submission_state["outcome"] == "created"

    # Curator edits negated and note after initial submission.
    candidate = db_session.get(CurationCandidate, UUID(seeded["first_candidate_id"]))
    assert candidate is not None
    updated_fields = []
    for field in candidate.draft.fields:
        copied = dict(field)
        if copied["field_key"] == "negated":
            copied["value"] = True
        elif copied["field_key"] == "note":
            copied["value"] = "Updated after second read."
        updated_fields.append(copied)
    candidate.draft.fields = updated_fields
    candidate.draft.version += 1
    db_session.add(candidate.draft)
    db_session.commit()

    # Reusing the first idempotency key with edited content must conflict (409).
    with pytest.raises(HTTPException) as exc:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert exc.value.status_code == 409
    assert len(posted_bodies) == 1

    # A newly confirmed preview sends the edited fields.
    second = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        _preview_request(db_session, seeded),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert second.submission.status is CurationSubmissionStatus.ACCEPTED
    assert second.submission.external_reference == "5234602"
    assert second.submission.submission_state["outcome"] == "updated"
    assert posted_bodies[1] == {
        "reference_curie": REFERENCE_CURIE,
        "topic": "ATP:0000041",
        "mod_abbreviation": "WB",
        "negated": True,
        "note": "Updated after second read.",
    }


def test_session_adapter_direct_submit_supported_tracks_registered_transports(db_session):
    from src.lib.curation_workspace import session_queries, session_serializers

    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    detail = session_queries.get_session_detail(
        db_session,
        seeded["session_id"],
        owner_sub=seeds.SESSION_OWNER,
    )
    assert detail.adapter.adapter_key == TOPIC_ENTITY_TAG_ADAPTER_KEY
    assert detail.adapter.direct_submit_supported is True

    for non_direct_adapter_key in (
        "gene",
        "allele",
        "disease",
        "phenotype",
        "gene_expression",
        "go",
        "generic",
        "reference",
    ):
        assert session_serializers._adapter_supports_direct_submit(non_direct_adapter_key) is False


def test_retry_submission_requires_recheck_when_new_corpus_warning_appears_after_failure(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    in_corpus = {"value": True}
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "mod_corpus_associations": [
                        {"mod_abbreviation": "WB", "corpus": in_corpus["value"]},
                        {"mod_abbreviation": "FB", "corpus": True},
                    ]
                },
            )
        post_calls += 1
        # Confirmed upstream rejection on initial attempt so retry is eligible.
        return httpx.Response(401, json={"detail": "Expired session token"})

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    failed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert failed.submission.status is CurationSubmissionStatus.FAILED
    assert failed.submission.attempt_state is CurationSubmissionAttemptState.FAILED
    assert post_calls == 1

    # Reference is moved out of WB corpus before the curator retries.
    in_corpus["value"] = False
    with pytest.raises(HTTPException) as exc:
        submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            failed.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=failed.submission.submission_id,
                reason="Retry after transient 503",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 1
    db_session.rollback()
    db_session.expire_all()
    stored = db_session.get(SubmissionModel, UUID(failed.submission.submission_id))
    assert stored is not None
    assert stored.attempt_state is CurationSubmissionAttemptState.FAILED
    assert stored.status is CurationSubmissionStatus.CONFLICT
    assert stored.submission_state["preview_conflict_blocked"] is True
    assert any("marked outside the WB corpus" in warning for warning in stored.warnings)

    # Even if the paper moves back into the corpus, retrying the invalidated attempt is blocked.
    in_corpus["value"] = True
    with pytest.raises(HTTPException) as retry_again_exc:
        submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            failed.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=failed.submission.submission_id,
                reason="Retry after paper returned to corpus",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert retry_again_exc.value.status_code == 409
    assert retry_again_exc.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 1


@pytest.mark.parametrize("confirmed_warnings", [None, frozenset()])
def test_direct_submit_blocks_before_post_when_prepost_check_finds_unconfirmed_corpus_warning(
    monkeypatch, confirmed_warnings
):
    _enable_abc_env(monkeypatch)
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": False}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55509))

    adapter = _mock_adapter(handler)
    with pytest.raises(SubmissionPreviewConflictError) as exc_info:
        adapter.submit(
            payload=_canonical_payload(),
            idempotency_key="prepost-warning-1",
            auth_context=_wb_auth_context(),
            confirmed_warnings=confirmed_warnings,
        )

    assert post_calls == 0
    assert exc_info.value.status is CurationSubmissionStatus.CONFLICT
    assert len(exc_info.value.unconfirmed_warnings) == 1
    assert "marked outside the WB corpus" in exc_info.value.unconfirmed_warnings[0]
    assert exc_info.value.submission_state is not None
    assert exc_info.value.submission_state["target_status"] == "conflict"
    assert exc_info.value.submission_state["in_corpus"] is False

    # Re-calling with the confirmed warning proceeds to POST.
    accepted = adapter.submit(
        payload=_canonical_payload(),
        idempotency_key="prepost-warning-2",
        auth_context=_wb_auth_context(),
        confirmed_warnings=exc_info.value.unconfirmed_warnings,
    )
    assert accepted.status is CurationSubmissionStatus.ACCEPTED
    assert accepted.external_reference == "55509"
    assert post_calls == 1


def test_execute_submission_blocks_before_post_when_final_prepost_check_finds_new_corpus_warning(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    # GET #1: preview (in corpus), GET #2: initial service check_readiness (still in corpus),
    # GET #3+: final pre-POST check inside adapter.submit and subsequent fresh preview (outside corpus).
    corpus_sequence = [True, True, False]
    get_calls = 0
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET":
            in_corpus = corpus_sequence[min(get_calls, len(corpus_sequence) - 1)]
            get_calls += 1
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55511))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    in_corpus_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            candidate_ids=[seeded["first_candidate_id"]],
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert in_corpus_preview.preview_proof
    assert in_corpus_preview.submission.warnings == []

    first_request = CurationSubmissionExecuteRequest(
        session_id=seeded["session_id"],
        mode=SubmissionMode.DIRECT_SUBMIT,
        target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
        candidate_ids=[seeded["first_candidate_id"]],
        idempotency_key=in_corpus_preview.submission.submission_id,
        preview_proof=in_corpus_preview.preview_proof,
    )
    with pytest.raises(HTTPException) as exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            first_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert get_calls == 3
    assert post_calls == 0

    # Simulate FastAPI rollback on HTTPException; definite no-write outcome and audit log must survive.
    db_session.rollback()
    db_session.expire_all()
    stored = db_session.scalar(
        select(SubmissionModel).where(
            SubmissionModel.idempotency_key == in_corpus_preview.submission.submission_id
        )
    )
    assert stored is not None
    assert stored.attempt_state is CurationSubmissionAttemptState.FAILED
    assert stored.status is CurationSubmissionStatus.CONFLICT
    assert stored.submission_state["preview_conflict_blocked"] is True
    assert stored.external_reference is None
    assert stored.completed_at is not None
    assert any("marked outside the WB corpus" in warning for warning in stored.warnings)
    assert [entry["state"] for entry in stored.attempt_state_history] == [
        "pending",
        "sending",
        "failed",
    ]
    executed_logs = db_session.scalars(
        select(ActionLogModel).where(
            ActionLogModel.session_id == UUID(seeded["session_id"]),
            ActionLogModel.action_type == CurationActionType.SUBMISSION_EXECUTED,
        )
    ).all()
    assert len(executed_logs) == 1
    conflict_log = executed_logs[0]
    assert conflict_log.previous_session_status is None
    assert conflict_log.new_session_status is None
    conflict_metadata = conflict_log.action_metadata
    assert conflict_metadata == {
        "target_key": first_request.target_key,
        "mode": first_request.mode.value,
        "submission_status": "conflict",
        "submitted_candidate_ids": first_request.candidate_ids,
        "submitted_candidate_count": 1,
        "external_reference": None,
        "validation_error_count": len(stored.validation_errors),
        "submission_state": stored.submission_state,
        "target_result_history_count": len(stored.target_result_history),
        "submission_id": str(stored.id),
        "idempotency_key": first_request.idempotency_key,
        "attempt_state": "failed",
        "idempotent_replay": False,
    }
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    assert session_row.status is not CurationSessionStatus.SUBMITTED

    # Replaying the invalidated key must still raise HTTP 409 (not 200) and add no duplicate audit log.
    with pytest.raises(HTTPException) as replay_exc:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            first_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert replay_exc.value.status_code == 409
    assert replay_exc.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0
    assert (
        len(
            db_session.scalars(
                select(ActionLogModel).where(
                    ActionLogModel.session_id == UUID(seeded["session_id"]),
                    ActionLogModel.action_type == CurationActionType.SUBMISSION_EXECUTED,
                )
            ).all()
        )
        == 1
    )

    # Retention cleanup deleting the FAILED row must not make the consumed preview key reusable.
    expires = stored.retention_expires_at
    assert expires is not None
    assert submission_module.purge_expired_submission_attempts(db_session, before=expires) == 1
    db_session.commit()
    with pytest.raises(HTTPException) as purged_exc:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            first_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert purged_exc.value.status_code == 409
    assert purged_exc.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    # Re-preview surfaces the out-of-corpus warning; confirming that preview succeeds with 1 POST.
    warned_preview = submission_module.submission_preview(
        db_session,
        seeded["session_id"],
        CurationSubmissionPreviewRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            candidate_ids=[seeded["first_candidate_id"]],
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert warned_preview.preview_proof
    assert len(warned_preview.submission.warnings) == 1
    assert "marked outside the WB corpus" in warned_preview.submission.warnings[0]

    executed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        CurationSubmissionExecuteRequest(
            session_id=seeded["session_id"],
            mode=SubmissionMode.DIRECT_SUBMIT,
            target_key=TOPIC_ENTITY_TAG_ABC_SUBMISSION_TARGET_KEY,
            candidate_ids=[seeded["first_candidate_id"]],
            idempotency_key=warned_preview.submission.submission_id,
            preview_proof=warned_preview.preview_proof,
        ),
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert executed.submission.status is CurationSubmissionStatus.ACCEPTED
    assert executed.submission.external_reference == "55511"
    accepted_log = executed.action_log_entry
    assert accepted_log.new_session_status is CurationSessionStatus.SUBMITTED
    assert accepted_log.metadata.keys() == conflict_metadata.keys()
    assert accepted_log.metadata["submission_status"] == "accepted"
    assert accepted_log.metadata["external_reference"] == "55511"
    assert accepted_log.metadata["idempotent_replay"] is False
    assert post_calls == 1


@pytest.mark.parametrize(
    ("flip_timing", "include_preview_proof"),
    [
        ("before_resume_check", True),
        ("before_resume_check", False),
        ("before_prepost_check", True),
        ("before_prepost_check", False),
    ],
)
def test_resumed_pending_delivery_requires_recheck_when_new_corpus_warning_appears(
    db_session, monkeypatch, flip_timing, include_preview_proof
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    # GET #1: preview (True)
    # GET #2: first attempt initial check_readiness before crash at PENDING (True)
    # GET #3: resumed pre-claim check_readiness (False if before_resume_check, else True)
    # GET #4+: final pre-POST check / fresh preview (False)
    corpus_sequence = (
        [True, True, False]
        if flip_timing == "before_resume_check"
        else [True, True, True, False]
    )
    get_calls = 0
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET":
            in_corpus = corpus_sequence[min(get_calls, len(corpus_sequence) - 1)]
            get_calls += 1
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55512))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)

    # Simulate a crash right after committing the PENDING row, before claiming SENDING.
    real_set_state = submission_module._set_attempt_state

    def crash_before_sending(row, state, **kwargs):
        if state == CurationSubmissionAttemptState.SENDING:
            raise RuntimeError("Simulated worker crash after staging PENDING")
        real_set_state(row, state, **kwargs)

    monkeypatch.setattr(submission_module, "_set_attempt_state", crash_before_sending)
    with pytest.raises(RuntimeError, match="Simulated worker crash"):
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    monkeypatch.setattr(submission_module, "_set_attempt_state", real_set_state)

    db_session.rollback()
    db_session.expire_all()
    staged = db_session.scalar(
        select(SubmissionModel).where(
            SubmissionModel.idempotency_key == request.idempotency_key
        )
    )
    assert staged is not None
    assert staged.attempt_state is CurationSubmissionAttemptState.PENDING
    assert post_calls == 0

    resumed_request = (
        request
        if include_preview_proof
        else request.model_copy(update={"preview_proof": None})
    )
    with pytest.raises(HTTPException) as exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            resumed_request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    db_session.rollback()
    db_session.expire_all()
    stored = db_session.get(SubmissionModel, staged.id)
    assert stored is not None
    assert stored.attempt_state is CurationSubmissionAttemptState.FAILED
    assert stored.status is CurationSubmissionStatus.CONFLICT
    assert stored.submission_state["preview_conflict_blocked"] is True
    assert stored.external_reference is None
    assert stored.completed_at is not None
    assert any("marked outside the WB corpus" in warning for warning in stored.warnings)
    session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
    assert session_row is not None
    assert session_row.status is not CurationSessionStatus.SUBMITTED

    # Fresh preview with the warning followed by confirmed submit succeeds once.
    fresh_request = _preview_request(db_session, seeded)
    executed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        fresh_request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert executed.submission.status is CurationSubmissionStatus.ACCEPTED
    assert executed.submission.external_reference == "55512"
    assert post_calls == 1


def test_resumed_pending_delivery_fails_closed_when_preview_audit_log_is_missing(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55514))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    real_set_state = submission_module._set_attempt_state

    def crash_before_sending(row, state, **kwargs):
        if state == CurationSubmissionAttemptState.SENDING:
            raise RuntimeError("Simulated crash before SENDING")
        real_set_state(row, state, **kwargs)

    monkeypatch.setattr(submission_module, "_set_attempt_state", crash_before_sending)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    monkeypatch.setattr(submission_module, "_set_attempt_state", real_set_state)

    # Remove the SUBMISSION_PREVIEWED audit row to simulate missing confirmation metadata.
    preview_rows = db_session.scalars(
        select(ActionLogModel).where(
            ActionLogModel.session_id == UUID(seeded["session_id"]),
            ActionLogModel.action_type == CurationActionType.SUBMISSION_PREVIEWED,
        )
    ).all()
    for preview_row in preview_rows:
        db_session.delete(preview_row)
    db_session.commit()

    with pytest.raises(HTTPException) as exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request.model_copy(update={"preview_proof": None}),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    db_session.rollback()
    db_session.expire_all()
    stored = db_session.scalar(
        select(SubmissionModel).where(
            SubmissionModel.idempotency_key == request.idempotency_key
        )
    )
    assert stored is not None
    assert stored.attempt_state is CurationSubmissionAttemptState.FAILED
    assert stored.status is CurationSubmissionStatus.CONFLICT
    assert stored.submission_state["preview_conflict_blocked"] is True


def test_resumed_pending_delivery_replays_succeeded_when_concurrent_request_wins(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    get_calls = 0
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET":
            in_corpus = get_calls < 2
            get_calls += 1
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55515))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    real_set_state = submission_module._set_attempt_state

    def crash_before_sending(row, state, **kwargs):
        if state == CurationSubmissionAttemptState.SENDING:
            raise RuntimeError("Simulated crash before SENDING")
        real_set_state(row, state, **kwargs)

    monkeypatch.setattr(submission_module, "_set_attempt_state", crash_before_sending)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    monkeypatch.setattr(submission_module, "_set_attempt_state", real_set_state)

    # Simulate a concurrent worker completing the PENDING row to SUCCEEDED while this request's
    # pre-claim check_readiness runs and observes an outside-corpus warning.
    real_check_readiness = adapter.check_readiness

    def check_readiness_while_peer_completes(*, payload, auth_context=None):
        readiness = real_check_readiness(payload=payload, auth_context=auth_context)
        peer_row = db_session.scalar(
            select(SubmissionModel).where(
                SubmissionModel.idempotency_key == request.idempotency_key
            )
        )
        assert peer_row is not None
        peer_row.status = CurationSubmissionStatus.ACCEPTED
        peer_row.external_reference = "55515"
        peer_row.response_message = "Created topic entity tag 55515 in ABC."
        peer_row.completed_at = seeds._now()
        real_set_state(
            peer_row,
            CurationSubmissionAttemptState.SUCCEEDED,
            occurred_at=seeds._now(),
            message="Concurrent peer confirmed accepted.",
        )
        db_session.add(peer_row)
        db_session.commit()
        return readiness

    monkeypatch.setattr(adapter, "check_readiness", check_readiness_while_peer_completes)

    replayed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert replayed.submission.status is CurationSubmissionStatus.ACCEPTED
    assert replayed.submission.attempt_state is CurationSubmissionAttemptState.SUCCEEDED
    assert replayed.submission.external_reference == "55515"
    assert replayed.action_log_entry.metadata["idempotent_replay"] is True
    assert replayed.action_log_entry.metadata["external_reference"] == "55515"
    assert post_calls == 0


def test_resumed_pending_delivery_finalizes_unready_transport_instead_of_stranding_pending(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    get_calls = 0
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET":
            get_calls += 1
            if get_calls <= 2:
                return httpx.Response(
                    200,
                    json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
                )
            return httpx.Response(404, json={"detail": "Reference not found"})
        post_calls += 1
        raise AssertionError("POST must not be issued when reference is missing")

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    real_set_state = submission_module._set_attempt_state

    def crash_before_sending(row, state, **kwargs):
        if state == CurationSubmissionAttemptState.SENDING:
            raise RuntimeError("Simulated crash before SENDING")
        real_set_state(row, state, **kwargs)

    monkeypatch.setattr(submission_module, "_set_attempt_state", crash_before_sending)
    with pytest.raises(RuntimeError, match="Simulated crash"):
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    monkeypatch.setattr(submission_module, "_set_attempt_state", real_set_state)

    resumed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert resumed.submission.status is CurationSubmissionStatus.VALIDATION_ERRORS
    assert resumed.submission.attempt_state is CurationSubmissionAttemptState.FAILED
    assert post_calls == 0


def test_retry_submission_blocks_before_post_when_final_prepost_check_finds_new_corpus_warning(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    # GET #1: preview (True)
    # GET #2: initial execute check_readiness (True)
    # GET #3: initial execute pre-POST check (True) -> POST #1 returns 401 FAILED
    # GET #4: retry initial check_readiness (True)
    # GET #5+: retry final pre-POST check & fresh preview (False)
    corpus_sequence = [True, True, True, True, False]
    get_calls = 0
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal get_calls, post_calls
        if request.method == "GET":
            in_corpus = corpus_sequence[min(get_calls, len(corpus_sequence) - 1)]
            get_calls += 1
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": in_corpus}]},
            )
        post_calls += 1
        if post_calls == 1:
            return httpx.Response(401, json={"detail": "Expired session token"})
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55513))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)
    failed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    db_session.commit()
    assert failed.submission.status is CurationSubmissionStatus.FAILED
    assert failed.submission.attempt_state is CurationSubmissionAttemptState.FAILED
    assert post_calls == 1

    with pytest.raises(HTTPException) as exc_info:
        submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            failed.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=failed.submission.submission_id,
                reason="Retry after refreshed login",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert get_calls == 5
    assert post_calls == 1

    db_session.rollback()
    db_session.expire_all()
    stored = db_session.get(SubmissionModel, UUID(failed.submission.submission_id))
    assert stored is not None
    assert stored.attempt_state is CurationSubmissionAttemptState.FAILED
    assert stored.status is CurationSubmissionStatus.CONFLICT
    assert stored.submission_state["preview_conflict_blocked"] is True
    assert stored.external_reference is None
    assert stored.completed_at is not None
    assert any("marked outside the WB corpus" in warning for warning in stored.warnings)
    retried_logs = db_session.scalars(
        select(ActionLogModel).where(
            ActionLogModel.session_id == UUID(seeded["session_id"]),
            ActionLogModel.action_type == CurationActionType.SUBMISSION_RETRIED,
        )
    ).all()
    assert len(retried_logs) == 1
    assert retried_logs[0].action_metadata["submission_status"] == "conflict"
    assert retried_logs[0].action_metadata["original_submission_id"] == failed.submission.submission_id
    assert retried_logs[0].action_metadata["retry_reason"] == "Retry after refreshed login"

    # Retrying again on the invalidated attempt still raises 409 without another POST or audit row.
    with pytest.raises(HTTPException) as second_retry_exc:
        submission_module.retry_submission(
            db_session,
            seeded["session_id"],
            failed.submission.submission_id,
            CurationSubmissionRetryRequest(
                submission_id=failed.submission.submission_id,
                reason="Retry again without fresh preview",
            ),
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    assert second_retry_exc.value.status_code == 409
    assert second_retry_exc.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 1
    assert (
        len(
            db_session.scalars(
                select(ActionLogModel).where(
                    ActionLogModel.session_id == UUID(seeded["session_id"]),
                    ActionLogModel.action_type == CurationActionType.SUBMISSION_RETRIED,
                )
            ).all()
        )
        == 1
    )

    # Confirming a fresh preview with the outside-corpus warning succeeds on POST #2.
    fresh_request = _preview_request(db_session, seeded)
    executed = submission_module.execute_submission(
        db_session,
        seeded["session_id"],
        fresh_request,
        actor_claims=ACTOR_CLAIMS,
        auth_context=_wb_auth_context(),
    )
    assert executed.submission.status is CurationSubmissionStatus.ACCEPTED
    assert executed.submission.external_reference == "55513"
    assert post_calls == 2


def test_concurrent_reconcile_raises_409_without_duplicate_audit_when_peer_commits_preview_conflict(
    db_session, monkeypatch
):
    _enable_abc_env(monkeypatch)
    seeded = _seed_topic_tag_session(db_session, reference_curie=REFERENCE_CURIE)
    post_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal post_calls
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"mod_corpus_associations": [{"mod_abbreviation": "WB", "corpus": True}]},
            )
        post_calls += 1
        return httpx.Response(201, json=_abc_validate_response_body(tag_id=55516))

    adapter = _mock_adapter(handler)
    monkeypatch.setattr(
        submission_module,
        "_submission_adapter_registry",
        lambda: SubmissionAdapterRegistry(adapters=(adapter,)),
    )

    request = _preview_request(db_session, seeded)

    # First request transitions row to SENDING and pauses before submit completes.
    real_submit = adapter.submit

    def raise_base_after_sending(*, payload, idempotency_key, auth_context=None, confirmed_warnings=None):
        _ = payload, idempotency_key, auth_context, confirmed_warnings
        raise KeyboardInterrupt("Pause owner while row is SENDING")

    monkeypatch.setattr(adapter, "submit", raise_base_after_sending)
    with pytest.raises(KeyboardInterrupt, match="Pause owner"):
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )
    monkeypatch.setattr(adapter, "submit", real_submit)

    db_session.rollback()
    db_session.expire_all()
    in_flight = db_session.scalar(
        select(SubmissionModel).where(
            SubmissionModel.idempotency_key == request.idempotency_key
        )
    )
    assert in_flight is not None
    assert in_flight.attempt_state is CurationSubmissionAttemptState.SENDING

    # While concurrent request runs reconcile(), the owner finishes and commits a preview conflict.
    real_reconcile = adapter.reconcile

    def reconcile_while_peer_commits_conflict(*, payload, idempotency_key, auth_context=None):
        reconcile_result = real_reconcile(
            payload=payload,
            idempotency_key=idempotency_key,
            auth_context=auth_context,
        )
        owner_row = db_session.scalar(
            select(SubmissionModel).where(
                SubmissionModel.idempotency_key == idempotency_key
            )
        )
        session_row = db_session.get(ReviewSessionModel, UUID(seeded["session_id"]))
        assert owner_row is not None
        assert session_row is not None
        conflict_result = submission_module._build_preview_conflict_result(
            idempotency_key=idempotency_key,
            target_key=payload.target_key,
            transport_key=adapter.transport_key,
            readiness_result=None,
            unconfirmed_warnings=(
                "This paper is marked outside the WB corpus in ABC. "
                "Submitting this topic tag will move it into the WB corpus in ABC.",
            ),
            occurred_at=seeds._now(),
        )
        submission_module._commit_preview_conflict_no_write(
            db=db_session,
            session_row=session_row,
            submission_row=owner_row,
            payload=payload,
            result=conflict_result,
            domain_context=None,
            actor_claims=ACTOR_CLAIMS,
            action_type=CurationActionType.SUBMISSION_EXECUTED,
            target_key=payload.target_key,
            mode=SubmissionMode.DIRECT_SUBMIT,
            idempotency_key=idempotency_key,
            action_metadata=None,
            occurred_at=seeds._now(),
        )
        return reconcile_result

    monkeypatch.setattr(adapter, "reconcile", reconcile_while_peer_commits_conflict)

    with pytest.raises(HTTPException) as exc_info:
        submission_module.execute_submission(
            db_session,
            seeded["session_id"],
            request,
            actor_claims=ACTOR_CLAIMS,
            auth_context=_wb_auth_context(),
        )

    assert exc_info.value.status_code == 409
    assert exc_info.value.detail["error"] == "submission_preview_conflict"
    assert post_calls == 0

    db_session.rollback()
    db_session.expire_all()
    executed_logs = db_session.scalars(
        select(ActionLogModel).where(
            ActionLogModel.session_id == UUID(seeded["session_id"]),
            ActionLogModel.action_type == CurationActionType.SUBMISSION_EXECUTED,
        )
    ).all()
    assert len(executed_logs) == 1
    assert executed_logs[0].action_metadata["submission_status"] == "conflict"
    assert executed_logs[0].action_metadata["idempotent_replay"] is False
