"""Tests for prompt suggestion submission service."""

import pytest
from pydantic import ValidationError
from src.lib.agent_studio import suggestion_service as svc


def _build_suggestion(agent_id: str | None = "gene_expression_extractor"):
    return svc.PromptSuggestion(
        agent_id=agent_id,
        suggestion_type=svc.SuggestionType.IMPROVEMENT,
        summary="Improve exclusion handling",
        detailed_reasoning="Need better handling for marker-only statements.",
        proposed_change="Add explicit marker exclusion rule.",
        group_id="WB",
        trace_id="trace-123",
        conversation_context="Curator asked to remove marker-only annotation.",
    )


@pytest.mark.parametrize(
    "legacy_fields",
    [
        {"suggestion_type": "mod_specific", "group_id": "WB"},
        {"suggestion_type": "group_specific", "mod_id": "WB"},
    ],
)
def test_prompt_suggestion_rejects_legacy_mod_aliases(legacy_fields):
    with pytest.raises(ValidationError):
        svc.PromptSuggestion(
            agent_id="gene",
            summary="Legacy alias",
            detailed_reasoning="Legacy aliases are no longer accepted.",
            **legacy_fields,
        )


def test_format_suggestion_email_includes_optional_sections():
    message = {
        "suggestion_id": "s-1",
        "submitted_at": "2026-01-01T00:00:00",
        "submitted_by": "curator@example.org",
        "source": "manual",
        "agent_id": "gene_expression_extractor",
        "group_id": "WB",
        "suggestion_type": "improvement",
        "summary": "Improve extraction specificity",
        "detailed_reasoning": "Marker-only lines should be excluded.",
        "proposed_change": "Add marker exclusion bullet to prompt.",
        "trace_id": "trace-1",
        "conversation_context": "Sample context",
    }

    rendered = svc._format_suggestion_email(message)

    assert "PROMPT IMPROVEMENT SUGGESTION" in rendered
    assert "Agent:           gene_expression_extractor" in rendered
    assert "Group:           WB" in rendered
    assert "PROPOSED CHANGE" in rendered
    assert "DEBUG INFO" in rendered
    assert "CONVERSATION CONTEXT" in rendered


def test_format_suggestion_email_omits_optional_sections_when_missing():
    message = {
        "suggestion_id": "s-2",
        "submitted_at": "2026-01-01T00:00:00",
        "submitted_by": "curator@example.org",
        "source": "manual",
        "agent_id": "general",
        "suggestion_type": "general",
        "summary": "General note",
        "detailed_reasoning": "No optional fields should render.",
    }

    rendered = svc._format_suggestion_email(message)
    assert "PROPOSED CHANGE" not in rendered
    assert "DEBUG INFO" not in rendered
    assert "CONVERSATION CONTEXT" not in rendered


@pytest.mark.asyncio
async def test_submit_suggestion_logs_when_sns_disabled(monkeypatch):
    monkeypatch.delenv("FEEDBACK_USE_SNS", raising=False)
    monkeypatch.setenv("PROMPT_SUGGESTIONS_USE_SNS", "false")
    monkeypatch.delenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN", raising=False)

    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by="curator@example.org")

    assert result["status"] == "success"
    assert result["sns_status"] == "disabled"
    assert "suggestion_id" in result
    assert result["message"] == "Suggestion logged locally because prompt suggestion SNS is disabled."


@pytest.mark.asyncio
async def test_submit_suggestion_uses_default_boto3_client_when_no_profile(monkeypatch):
    monkeypatch.setenv("PROMPT_SUGGESTIONS_USE_SNS", "true")
    monkeypatch.setenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123:topic")
    monkeypatch.setenv("SNS_REGION", "us-west-2")
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    published = {}

    class FakeClient:
        def publish(self, **kwargs):
            published.update(kwargs)
            return {"MessageId": "msg-1"}

    monkeypatch.setattr(svc.boto3, "client", lambda service, region_name: FakeClient())

    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by="curator@example.org")

    assert result["status"] == "success"
    assert result["sns_status"] == "published"
    assert result["sns_message_id"] == "msg-1"
    assert published["TopicArn"] == "arn:aws:sns:us-east-1:123:topic"
    assert published["MessageAttributes"]["type"]["StringValue"] == "prompt_suggestion"
    assert published["MessageAttributes"]["agent_id"]["StringValue"] == "gene_expression_extractor"
    assert published["Subject"].startswith("[Prompt Suggestion] improvement: gene_expression_extractor")
    assert len(published["Subject"]) <= 100


@pytest.mark.asyncio
async def test_submit_suggestion_uses_profiled_session_when_profile_present(monkeypatch):
    monkeypatch.setenv("PROMPT_SUGGESTIONS_USE_SNS", "true")
    monkeypatch.setenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123:topic")
    monkeypatch.setenv("SNS_REGION", "us-east-1")
    monkeypatch.setenv("AWS_PROFILE", "developer")

    session_args = {}

    class FakeClient:
        def publish(self, **_kwargs):
            return {"MessageId": "msg-2"}

    class FakeSession:
        def __init__(self, profile_name):
            session_args["profile_name"] = profile_name

        def client(self, service, region_name):
            session_args["service"] = service
            session_args["region_name"] = region_name
            return FakeClient()

    monkeypatch.setattr(svc.boto3, "Session", FakeSession)
    monkeypatch.setattr(
        svc.boto3,
        "client",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("default client should not be used")),
    )

    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by="curator@example.org")

    assert result["sns_message_id"] == "msg-2"
    assert session_args == {
        "profile_name": "developer",
        "service": "sns",
        "region_name": "us-east-1",
    }


@pytest.mark.asyncio
async def test_submit_suggestion_returns_failure_when_publish_fails(monkeypatch):
    monkeypatch.setenv("PROMPT_SUGGESTIONS_USE_SNS", "true")
    monkeypatch.setenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN", "arn:aws:sns:us-east-1:123:topic")
    monkeypatch.delenv("AWS_PROFILE", raising=False)

    class FakeClient:
        def publish(self, **_kwargs):
            raise RuntimeError("sns unavailable")

    monkeypatch.setattr(svc.boto3, "client", lambda *_args, **_kwargs: FakeClient())

    result = await svc.submit_suggestion_sns(_build_suggestion(agent_id=None), submitted_by="curator@example.org")

    assert result["status"] == "failed"
    assert result["sns_status"] == "failed"
    assert "suggestion_id" not in result
    assert result["message"] == "Suggestion submission failed because prompt suggestion delivery is temporarily unavailable. Please try again."


@pytest.mark.asyncio
async def test_submit_suggestion_treats_missing_topic_as_failed_when_enabled(monkeypatch):
    monkeypatch.setenv("PROMPT_SUGGESTIONS_USE_SNS", "true")
    monkeypatch.delenv("PROMPT_SUGGESTIONS_SNS_TOPIC_ARN", raising=False)

    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by="curator@example.org")

    assert result["status"] == "failed"
    assert result["sns_status"] == "not_configured"
    assert "suggestion_id" not in result


@pytest.mark.asyncio
@pytest.mark.parametrize('mode,expected', [('disabled', None), ('unconfigured', 'suggestion_sns_not_configured'), ('failed', 'suggestion_sns_publish_failed')])
async def test_suggestion_delivery_incident_is_explicit_and_sanitized(monkeypatch, mode, expected):
    captures = []
    monkeypatch.setattr(svc, 'report_runtime_exception', lambda *a, **k: captures.append((a, k)))
    monkeypatch.delenv('FEEDBACK_USE_SNS', raising=False)
    monkeypatch.setenv('PROMPT_SUGGESTIONS_USE_SNS', 'false' if mode == 'disabled' else 'true')
    monkeypatch.delenv('PROMPT_SUGGESTIONS_SNS_TOPIC_ARN', raising=False)
    if mode == 'failed':
        monkeypatch.setenv('PROMPT_SUGGESTIONS_SNS_TOPIC_ARN', 'arn:private')
        monkeypatch.delenv('AWS_PROFILE', raising=False)
        def fail(*a, **kw):
            raise RuntimeError('PRIVATE TRANSPORT CREDENTIAL')
        monkeypatch.setattr(svc.boto3, 'client', fail)
    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by='private@example.org')
    assert len(captures) == (1 if expected else 0)
    if expected:
        assert captures[0][1]['operation'] == expected
        assert result['status'] == 'failed'
    assert 'PRIVATE TRANSPORT' not in str(captures)
    assert 'private@example.org' not in str(captures)


@pytest.mark.asyncio
async def test_submit_suggestion_reports_sentry_when_disabled_while_feedback_sns_enabled(monkeypatch):
    captures = []
    monkeypatch.setattr(svc, 'report_runtime_exception', lambda *a, **k: captures.append((a, k)))
    monkeypatch.setenv('FEEDBACK_USE_SNS', 'true')
    monkeypatch.setenv('PROMPT_SUGGESTIONS_USE_SNS', 'false')
    monkeypatch.setenv('PROMPT_SUGGESTIONS_SNS_TOPIC_ARN', 'arn:aws:sns:us-east-1:123456789012:prompt-suggestions')

    result = await svc.submit_suggestion_sns(_build_suggestion(), submitted_by='private@example.org')

    assert result['status'] == 'success'
    assert result['sns_status'] == 'disabled'
    assert len(captures) == 1
    assert captures[0][1]['component'] == 'notification_delivery'
    assert captures[0][1]['operation'] == 'suggestion_sns_disabled_while_feedback_sns_enabled'
    assert captures[0][1]['level'] == 'warning'
    assert captures[0][1]['include_request'] is False
    assert captures[0][1]['context']['topic_configured'] is True
    assert 'private@example.org' not in str(captures)
    assert 'arn:aws:sns' not in str(captures)


@pytest.mark.parametrize(
    'feedback_sns,prompt_sns,topic,expected_ok,expected_captures',
    [
        ('false', 'false', None, True, 0),
        ('true', 'true', 'arn:aws:sns:us-east-1:123456789012:prompt-suggestions', True, 0),
        (' TRUE ', ' TRUE ', ' arn:aws:sns:us-east-1:123456789012:prompt-suggestions ', True, 0),
        ('true', 'false', None, False, 1),
        ('true', 'false', 'arn:aws:sns:us-east-1:123456789012:prompt-suggestions', False, 1),
        ('false', 'true', None, False, 1),
        ('true', 'true', '   ', False, 1),
    ],
)
def test_startup_prompt_suggestion_sns_config_check(
    monkeypatch, feedback_sns, prompt_sns, topic, expected_ok, expected_captures
):
    captures = []
    monkeypatch.setattr(svc, 'report_runtime_exception', lambda *a, **k: captures.append((a, k)))
    monkeypatch.setenv('FEEDBACK_USE_SNS', feedback_sns)
    monkeypatch.setenv('PROMPT_SUGGESTIONS_USE_SNS', prompt_sns)
    if topic is None:
        monkeypatch.delenv('PROMPT_SUGGESTIONS_SNS_TOPIC_ARN', raising=False)
    else:
        monkeypatch.setenv('PROMPT_SUGGESTIONS_SNS_TOPIC_ARN', topic)

    ok = svc.check_prompt_suggestion_sns_config_at_startup()

    assert ok is expected_ok
    assert len(captures) == expected_captures
    if expected_captures:
        assert captures[0][1]['component'] == 'notification_delivery'
        assert captures[0][1]['operation'] == 'suggestion_sns_misconfigured_at_startup'
        assert captures[0][1]['level'] == 'warning'
        assert captures[0][1]['include_request'] is False
        assert 'arn:aws:sns' not in str(captures)
