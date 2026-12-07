"""Tests for Sentry observability setup and redaction."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import subprocess
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from src.lib.observability import sentry
from src.lib.security.redaction import active_secret_redaction


@pytest.fixture(autouse=True)
def reset_sentry(monkeypatch):
    sentry._reset_sentry_for_tests()
    for key in (
        "SENTRY_DSN",
        "SENTRY_ENVIRONMENT",
        "SENTRY_RELEASE",
        "SENTRY_LOG_EVENT_LEVEL",
        "SENTRY_TRACES_SAMPLE_RATE",
        "SENTRY_PROFILES_SAMPLE_RATE",
        "SENTRY_ALLOW_INSECURE_DSN",
        "SENTRY_SEND_DEFAULT_PII",
        "SENTRY_AI_AGENTS_MONITORING_ENABLED",
        "SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED",
        "SENTRY_OPENAI_INTEGRATION_ENABLED",
        "SENTRY_GEN_AI_STREAM_SPANS_ENABLED",
        "SENTRY_OPENAI_INCLUDE_PROMPTS",
        "SENTRY_AI_CONTENT_CAPTURE_TIER",
        "SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS",
        "SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS",
        "SENTRY_TRANSACTION_RETAINED_SPANS_MAX",
        "SENTRY_CONTENT_REDACTION_ENABLED",
        "SENTRY_STRUCTURED_ERROR_MAX_ENTRIES",
        "SENTRY_STRUCTURED_ERROR_MAX_CHARS",
        "APP_ENV",
        "ENVIRONMENT",
        "GIT_SHA",
    ):
        monkeypatch.delenv(key, raising=False)
    yield
    sentry._reset_sentry_for_tests()


def test_get_sentry_settings_defaults_to_disabled():
    settings = sentry.get_sentry_settings()

    assert settings.environment == "local"
    assert settings.release is None
    assert settings.log_event_level is None
    assert settings.traces_sample_rate is None
    assert settings.profiles_sample_rate is None
    assert settings.allow_insecure_dsn is False
    assert settings.send_default_pii is False
    assert settings.ai_agents_monitoring_enabled is False
    assert settings.openai_agents_integration_enabled is False
    assert settings.openai_integration_enabled is False
    assert settings.gen_ai_stream_spans_enabled is False
    assert settings.openai_include_prompts is False
    assert settings.ai_content_capture_tier == 2
    assert settings.ai_content_tier1_preview_max_chars == 2000
    assert settings.ai_content_preview_max_chars == 2000
    assert settings.transaction_retained_spans_max == 50


@pytest.mark.parametrize("entry_limit", [200, 3, 250])
def test_structured_diagnostic_entry_limit(monkeypatch, entry_limit):
    from src.lib.agent_studio.profile_conformance import ProfileConformanceError

    if entry_limit != 200:
        monkeypatch.setenv("SENTRY_STRUCTURED_ERROR_MAX_ENTRIES", str(entry_limit))
    issues = [{"path": f"field[{i}]", "message": "wrong kind"} for i in range(260)]
    error = ProfileConformanceError(issues)
    event = sentry.before_send({}, {"exc_info": (type(error), error, None)})
    assert event is not None
    detail = event["contexts"]["error_detail"]
    assert detail["issues"] == issues[:entry_limit]
    assert detail["issues_omitted"] == 260 - entry_limit


@pytest.mark.parametrize("configured_chars,max_chars", [(60000, 60000), (1000, 1000), (80000, 80000), (0, 256)])
def test_structured_diagnostic_character_limit(monkeypatch, configured_chars, max_chars):
    from src.lib.agent_studio.profile_conformance import ProfileConformanceError

    if configured_chars != 60000:
        monkeypatch.setenv("SENTRY_STRUCTURED_ERROR_MAX_CHARS", str(configured_chars))
    issues = [{"message": "x" * 1000} for _ in range(70)]
    error = ProfileConformanceError(issues)
    event = sentry.before_send({}, {"exc_info": (type(error), error, None)})
    assert event is not None
    detail = event["contexts"]["error_detail"]
    assert len(json.dumps(detail)) <= max_chars
    assert detail["exception_type"] == "ProfileConformanceError"
    if max_chars == 80000:
        assert detail["issues"] == issues
    else:
        assert len(detail["issues"]) < len(issues)


@pytest.mark.parametrize("redaction", [False, True])
def test_structured_diagnostics_honor_content_switch_and_always_scrub_credentials(monkeypatch, redaction):
    from src.lib.agent_studio.profile_conformance import ProfileConformanceError

    if redaction:
        monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    token = "sk-" + "a" * 32
    error = ProfileConformanceError([{"message": "published literature " + token}])
    event = sentry.before_send({}, {"exc_info": (type(error), error, None)})
    assert event is not None
    detail = event["contexts"]["error_detail"]
    encoded = json.dumps(detail)
    assert token not in encoded
    assert ("published literature" in encoded) is not redaction


def test_get_sentry_settings_parses_env(monkeypatch):
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "dev")
    monkeypatch.setenv("SENTRY_RELEASE", "abc123")
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "error")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.25")
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", "0.5")
    monkeypatch.setenv("SENTRY_ALLOW_INSECURE_DSN", "true")
    monkeypatch.setenv("SENTRY_SEND_DEFAULT_PII", "true")
    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_INTEGRATION_ENABLED", "true")
    monkeypatch.setenv("SENTRY_GEN_AI_STREAM_SPANS_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_INCLUDE_PROMPTS", "true")
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "1")
    monkeypatch.setenv("SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS", "1024")
    monkeypatch.setenv("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS", "4096")
    monkeypatch.setenv("SENTRY_TRANSACTION_RETAINED_SPANS_MAX", "512")

    settings = sentry.get_sentry_settings()

    assert settings.environment == "dev"
    assert settings.release == "abc123"
    assert settings.log_event_level == logging.ERROR
    assert settings.traces_sample_rate == 0.25
    assert settings.profiles_sample_rate == 0.5
    assert settings.allow_insecure_dsn is True
    assert settings.send_default_pii is True
    assert settings.ai_agents_monitoring_enabled is True
    assert settings.openai_agents_integration_enabled is True
    assert settings.openai_integration_enabled is True
    assert settings.gen_ai_stream_spans_enabled is True
    assert settings.openai_include_prompts is True
    assert settings.ai_content_capture_tier == 1
    assert settings.ai_content_tier1_preview_max_chars == 1024
    assert settings.ai_content_preview_max_chars == 4096
    assert settings.transaction_retained_spans_max == 512


def test_get_sentry_settings_rejects_invalid_log_event_level(monkeypatch, caplog):
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "private-log-setting")

    with caplog.at_level(logging.WARNING):
        settings = sentry.get_sentry_settings()

    assert settings.log_event_level is None
    assert "Log-event promotion remains disabled" in caplog.text
    assert "private-log-setting" not in caplog.text


def test_before_send_redacts_sensitive_and_document_content(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    fake_api_key = "sk-" + "testsecret" + "0123456789"
    event = {
        "message": f"raw prompt leaked {fake_api_key}",
        "request": {
            "url": "https://example.org/api/chat?token=secret&query=paper",
            "query_string": "token=secret&query=paper",
            "headers": {
                "Authorization": "synthetic-auth-header-placeholder",
                "X-Request-ID": "req-123",
            },
            "cookies": {"session": "cookie"},
            "data": {"prompt": "curator entered unpublished text"},
        },
        "extra": {
            "document_text": "PDF-derived text",
            "note": "unknown curator free text",
            "query": "paper search string",
            "safe_count": 3,
            "nested": {"api_key": "sk-" + "abcdefghijklmnopqrstuvwxyz"},
        },
        "contexts": {"runtime": {"name": "python"}, "custom": {"payload": "free text"}},
        "breadcrumbs": {"values": [{"message": "search query", "data": {"q": "term"}}]},
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "value": "contains raw text",
                    "stacktrace": {"frames": [{"filename": "app.py", "vars": {"x": "secret"}}]},
                }
            ]
        },
        "threads": {"values": [{"stacktrace": {"frames": [{"vars": {"prompt": "text"}}]}}]},
    }

    scrubbed = sentry.before_send(event)

    assert scrubbed["message"] == "[Filtered]"
    assert scrubbed["request"]["url"] == "https://example.org/api/chat"
    assert "query_string" not in scrubbed["request"]
    assert "cookies" not in scrubbed["request"]
    assert "data" not in scrubbed["request"]
    assert scrubbed["request"]["headers"]["Authorization"] == "[Filtered]"
    assert scrubbed["request"]["headers"]["X-Request-ID"] == "req-123"
    assert scrubbed["extra"]["document_text"] == "[Filtered]"
    assert scrubbed["extra"]["note"] == "[Filtered]"
    assert scrubbed["extra"]["query"] == "[Filtered]"
    assert scrubbed["extra"]["safe_count"] == 3
    assert scrubbed["extra"]["nested"]["api_key"] == "[Filtered]"
    assert scrubbed["contexts"]["runtime"]["name"] == "[Filtered]"
    assert scrubbed["contexts"]["custom"]["payload"] == "[Filtered]"
    assert "message" not in scrubbed["breadcrumbs"]["values"][0]
    assert "data" not in scrubbed["breadcrumbs"]["values"][0]
    assert scrubbed["exception"]["values"][0]["value"] == "[Filtered]"
    assert "vars" not in scrubbed["exception"]["values"][0]["stacktrace"]["frames"][0]
    assert "vars" not in scrubbed["threads"]["values"][0]["stacktrace"]["frames"][0]


def test_before_send_scrubs_active_bare_delegated_secret():
    token = "distinctive-opaque-delegated-token"
    event = {"tags": {"upstream_failure": f"rejected {token}"}}

    with active_secret_redaction(token):
        scrubbed = sentry.before_send(event)

    assert scrubbed is not None
    assert token not in json.dumps(scrubbed)
    assert scrubbed["tags"]["upstream_failure"] == f"rejected {sentry._REDACTED}"


def test_before_send_promoted_log_uses_safe_code_metadata_not_message_content(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    fake_secret = "sk-" + "abcdefghijklmnopqrstuvwxyz"
    record = logging.LogRecord(
        name="src.api.documents",
        level=logging.ERROR,
        pathname="/app/src/api/documents.py",
        lineno=1519,
        msg=f"curator document failure {fake_secret}",
        args=(),
        exc_info=None,
        func="upload_document_endpoint",
    )

    scrubbed = sentry.before_send(
        {"message": record.getMessage(), "level": "error"},
        {"log_record": record},
    )

    assert scrubbed is not None
    assert scrubbed["message"] == "[Filtered]"
    assert scrubbed["logentry"] == {
        "message": "ERROR log from src.api.documents at documents.py:1519"
    }
    assert scrubbed["tags"] == {
        "log.logger_name": "src.api.documents",
        "log.level": "ERROR",
    }
    assert scrubbed["contexts"]["log_event"] == {
        "logger_name": "src.api.documents",
        "level_name": "ERROR",
        "module": "documents",
        "function": "upload_document_endpoint",
        "source_file": "documents.py",
        "line_number": 1519,
    }
    assert scrubbed["fingerprint"] == [
        "ai-curation-log-v1",
        "src.api.documents",
        "documents",
        "upload_document_endpoint",
        "documents.py",
        "1519",
    ]
    assert fake_secret not in repr(scrubbed)
    assert "curator document failure" not in repr(scrubbed)


def test_before_send_drops_log_event_already_reported_explicitly():
    record = logging.LogRecord(
        name="src.api.documents",
        level=logging.ERROR,
        pathname="/app/src/api/documents.py",
        lineno=1519,
        msg="safe log template",
        args=(),
        exc_info=None,
    )
    record.sentry_skip_event = True

    assert sentry.before_send(
        {"message": record.getMessage()},
        {"log_record": record},
    ) is None


def test_before_send_drops_only_exact_httpcore_close_after_loop_cleanup():
    event = {
        "logger": "asyncio",
        "exception": {
            "values": [
                {
                    "type": "RuntimeError",
                    "mechanism": {"type": "logging", "handled": True},
                    "stacktrace": {
                        "frames": [
                            {"module": "httpx._client", "function": "aclose", "in_app": False},
                            {
                                "module": "httpx._transports.default",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "httpcore._async.connection_pool",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "httpcore._async.connection_pool",
                                "function": "_close_connections",
                                "in_app": False,
                            },
                            {
                                "module": "httpcore._async.connection",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "httpcore._async.http11",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "httpcore._backends.anyio",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "anyio.streams.tls",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "anyio._backends._asyncio",
                                "function": "aclose",
                                "in_app": False,
                            },
                            {
                                "module": "asyncio.selector_events",
                                "function": "close",
                                "in_app": False,
                            },
                            {
                                "module": "asyncio.base_events",
                                "function": "call_soon",
                                "in_app": False,
                            },
                            {
                                "module": "asyncio.base_events",
                                "function": "_check_closed",
                                "in_app": False,
                            },
                        ]
                    },
                }
            ]
        },
    }

    assert sentry.before_send(event) is None

    event["exception"]["values"][0]["stacktrace"]["frames"].append(
        {"module": "src.lib.client", "function": "close", "in_app": True}
    )
    assert sentry.before_send(event) is not None


def test_before_send_drops_the_same_close_after_loop_cleanup_from_the_openai_httpx2_client():
    frames = [
        ("httpx2._client", "aclose"),
        ("httpx2._transports.default", "aclose"),
        ("httpcore2._async.connection_pool", "aclose"),
        ("httpcore2._async.connection_pool", "_close_connections"),
        ("httpcore2._async.connection", "aclose"),
        ("httpcore2._async.http11", "aclose"),
        ("httpcore2._backends.anyio", "aclose"),
        ("anyio.streams.tls", "aclose"),
        ("anyio._backends._asyncio", "aclose"),
        ("asyncio.selector_events", "close"),
        ("asyncio.base_events", "call_soon"),
        ("asyncio.base_events", "_check_closed"),
    ]
    event = {
        "logger": "asyncio",
        "exception": {"values": [{
            "type": "RuntimeError",
            "mechanism": {"type": "logging", "handled": True},
            "stacktrace": {"frames": [
                {"module": module, "function": function, "in_app": False}
                for module, function in frames
            ]},
        }]},
    }

    assert sentry.before_send(event) is None

    # A mixed httpx/httpx2 chain is not the known cleanup path.
    event["exception"]["values"][0]["stacktrace"]["frames"][0]["module"] = "httpx._client"
    assert sentry.before_send(event) is not None


def test_before_send_preserves_request_url_identifiers_but_strips_query_string():
    event = {
        "request": {
            "url": (
                "https://example.org/api/agent-studio/trace/"
                "01784cd8-7512-4830-b5f5-a427502ab923/context"
                "?token=secret"
            ),
            "query_string": "token=secret",
        },
    }

    scrubbed = sentry.before_send(event)

    assert scrubbed["request"]["url"] == (
        "https://example.org/api/agent-studio/trace/"
        "01784cd8-7512-4830-b5f5-a427502ab923/context"
    )
    assert "01784cd8-7512-4830-b5f5-a427502ab923" in scrubbed["request"]["url"]
    assert "token=secret" not in scrubbed["request"]["url"]
    assert "query_string" not in scrubbed["request"]


def test_before_send_preserves_sentry_trace_context_and_redacts_custom_contexts(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    event = {
        "contexts": {
            "trace": {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "0123456789abcdef",
                "parent_span_id": "fedcba9876543210",
                "op": "queue.process",
                "status": "internal_error",
                "type": "trace",
                "description": "curator prompt text should not survive",
            },
            "background_task": {
                "task_name": "src.api.chat_common.generate_title_for_user_text",
                "curator_note": "free text",
            },
            "custom": {"payload": "curator entered unpublished text"},
        },
        "exception": {"values": [{"type": "RuntimeError", "value": "raw exception text"}]},
    }

    scrubbed = sentry.before_send(event)

    assert scrubbed["contexts"]["trace"] == {
        "trace_id": "0123456789abcdef0123456789abcdef",
        "span_id": "0123456789abcdef",
        "parent_span_id": "fedcba9876543210",
        "op": "queue.process",
        "status": "internal_error",
        "type": "trace",
    }
    assert "description" not in scrubbed["contexts"]["trace"]
    assert scrubbed["contexts"]["background_task"]["task_name"] == "[Filtered]"
    assert scrubbed["contexts"]["background_task"]["curator_note"] == "[Filtered]"
    assert scrubbed["contexts"]["custom"]["payload"] == "[Filtered]"
    assert scrubbed["exception"]["values"][0]["value"] == "[Filtered]"


def test_before_send_omits_malformed_trace_context_fields():
    event = {
        "contexts": {
            "trace": {
                "trace_id": "not-a-valid-trace-id",
                "span_id": "not-a-span",
                "parent_span_id": "fedcba9876543210",
                "op": "search curator prompt text",
                "origin": "auto.http.starlette",
                "status": "unknown",
                "type": "trace",
                "sampled": "yes",
                "client_sample_rate": 0.25,
                "exclusive_time": True,
            }
        }
    }

    scrubbed = sentry.before_send(event)

    assert scrubbed["contexts"]["trace"] == {
        "parent_span_id": "fedcba9876543210",
        "origin": "auto.http.starlette",
        "status": "unknown",
        "type": "trace",
        "client_sample_rate": 0.25,
    }


def test_before_send_preserves_safe_runtime_exception_context_without_raw_ids(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    event = {
        "contexts": {
            "runtime_exception": {
                "component": "execute_flow_stream",
                "operation": "event_generator_failed",
                "session_id": "session-flow-error",
                "turn_id": "turn-flow-error",
                "trace_id": "trace-flow-error",
                "flow_id": "fb6a3770-ec3b-49ac-9d85-d38ea43cb4f8",
                "flow_run_id": "flow-run-123",
                "document_id": None,
                "stages_completed": ["parsing", "chunking"],
                "stages_completed_count": 2,
                "validate_first": False,
                "extraction_strategy": "auto",
                "logger_name": "src.api.documents",
                "level_name": "ERROR",
                "status_code": 500,
                "prompt": "curator free text",
                "notes": {"raw_text": "should not survive"},
            }
        },
        "exception": {"values": [{"type": "RuntimeError", "value": "raw exception text"}]},
    }

    scrubbed = sentry.before_send(event)
    runtime_context = scrubbed["contexts"]["runtime_exception"]

    assert runtime_context["component"] == "execute_flow_stream"
    assert runtime_context["operation"] == "event_generator_failed"
    assert runtime_context["session_id"] == (
        "sha256:" + hashlib.sha256(b"session-flow-error").hexdigest()[:16]
    )
    assert runtime_context["turn_id"] == (
        "sha256:" + hashlib.sha256(b"turn-flow-error").hexdigest()[:16]
    )
    assert runtime_context["trace_id"] == (
        "sha256:" + hashlib.sha256(b"trace-flow-error").hexdigest()[:16]
    )
    assert runtime_context["flow_id"] == (
        "sha256:" + hashlib.sha256(b"fb6a3770-ec3b-49ac-9d85-d38ea43cb4f8").hexdigest()[:16]
    )
    assert runtime_context["flow_run_id"] == (
        "sha256:" + hashlib.sha256(b"flow-run-123").hexdigest()[:16]
    )
    assert "document_id" not in runtime_context
    assert runtime_context["stages_completed"] == ["parsing", "chunking"]
    assert runtime_context["stages_completed_count"] == 2
    assert runtime_context["validate_first"] is False
    assert runtime_context["extraction_strategy"] == "auto"
    assert runtime_context["logger_name"] == "src.api.documents"
    assert runtime_context["level_name"] == "ERROR"
    assert runtime_context["status_code"] == 500
    assert runtime_context["prompt"] == "[Filtered]"
    assert runtime_context["notes"]["raw_text"] == "[Filtered]"
    assert scrubbed["exception"]["values"][0]["value"] == "[Filtered]"


@pytest.mark.parametrize(
    "operation",
    ["paper_delete_db_pool_exhausted", "file_removal_db_pool_exhausted"],
)
def test_before_send_preserves_document_pool_exhaustion_context_under_redaction(monkeypatch, operation):
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    valid_hash = sentry.hash_sentry_identifier("doc-pool-error")

    preserved = sentry.before_send(
        {
            "contexts": {
                "runtime_exception": {
                    "component": "documents",
                    "operation": operation,
                    "document_id_hash": valid_hash,
                    "exception_type": "TimeoutError",
                    "unexpected": "private-detail",
                }
            }
        }
    )["contexts"]["runtime_exception"]
    assert preserved == {
        "component": "documents",
        "operation": operation,
        "document_id_hash": valid_hash,
        "exception_type": "TimeoutError",
    }

    malformed = sentry.before_send(
        {
            "contexts": {
                "runtime_exception": {
                    "component": "documents",
                    "operation": operation,
                    "document_id_hash": "sha256:truncated",
                    "exception_type": "raw detail with spaces",
                }
            }
        }
    )["contexts"]["runtime_exception"]
    assert malformed == {
        "component": "documents",
        "operation": operation,
    }


def test_before_send_hashes_a_review_stops_artifact_and_episode_ids():
    """v0.11.6: a source integrity stop names its review by hashed identifiers, like every runtime ID."""
    event = {"contexts": {"runtime_exception": {
        "component": "validation_review", "operation": "source_projection_invalid",
        "stage": "selection_source", "artifact_id": "artifact-fixture", "episode_id": "episode-fixture",
    }}}

    runtime_context = sentry.before_send(event)["contexts"]["runtime_exception"]

    assert runtime_context["artifact_id"] == "sha256:" + hashlib.sha256(b"artifact-fixture").hexdigest()[:16]
    assert runtime_context["episode_id"] == "sha256:" + hashlib.sha256(b"episode-fixture").hexdigest()[:16]
    assert runtime_context["stage"] == "selection_source"
    assert runtime_context["operation"] == "source_projection_invalid"


def test_before_send_transaction_uses_same_redaction_policy(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    event = {
        "transaction": "GET /api/chat",
        "request": {"url": "https://example.org/api/chat?prompt=raw"},
        "extra": {"payload": "curator free text", "attempt": 2},
        "contexts": {
            "trace": {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "0123456789abcdef",
                "op": "http.server",
                "status": "ok",
                "type": "trace",
                "data": {
                    "gen_ai.operation.name": "chat",
                    "gen_ai.provider.name": "openai",
                    "gen_ai.conversation.id": "session-123",
                    "gen_ai.response.streaming": True,
                    "ai_curation.workflow": "assistant_chat",
                    "ai_curation.trace.id_hash": "sha256:0123456789abcdef",
                    "ai_curation.document.id_hash": "sha256:abcdef0123456789",
                    "ai_curation.agent.input": "What genes are involved? sk-workflowsecret0123456789",
                    "ai_curation.error.event_count": 1,
                    "ai_curation.unreviewed.raw": "should not survive",
                },
            }
        },
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "parent_span_id": "0123456789abcdef",
                "op": "db.query",
                "status": "ok",
                "description": "SELECT * FROM curator_prompt_text",
                "data": {"prompt": "raw curator text", "row_count": 2},
                "tags": {"paper_title": "free text"},
                "start_timestamp": 1.25,
                "timestamp": 1.75,
            },
            "unexpected span text",
        ],
    }

    scrubbed = sentry.before_send_transaction(event)

    assert scrubbed["request"]["url"] == "https://example.org/api/chat"
    assert scrubbed["extra"]["payload"] == "[Filtered]"
    assert scrubbed["extra"]["attempt"] == 2
    assert scrubbed["contexts"]["trace"]["trace_id"] == "0123456789abcdef0123456789abcdef"
    trace_data = scrubbed["contexts"]["trace"]["data"]
    assert trace_data["gen_ai.operation.name"] == "chat"
    assert trace_data["gen_ai.provider.name"] == "openai"
    assert trace_data["gen_ai.conversation.id"].startswith("sha256:")
    assert trace_data["gen_ai.response.streaming"] is True
    assert trace_data["ai_curation.workflow"] == "assistant_chat"
    assert trace_data["ai_curation.trace.id_hash"] == "sha256:0123456789abcdef"
    assert trace_data["ai_curation.document.id_hash"] == "sha256:abcdef0123456789"
    assert trace_data["ai_curation.agent.input"] == "What genes are involved? [Filtered]"
    assert trace_data["ai_curation.error.event_count"] == 1
    assert "ai_curation.unreviewed.raw" not in trace_data
    assert scrubbed["spans"][0] == {
        "trace_id": "0123456789abcdef0123456789abcdef",
        "span_id": "fedcba9876543210",
        "parent_span_id": "0123456789abcdef",
        "op": "db.query",
        "status": "ok",
        "description": "[Filtered]",
        "data": {"prompt": "[Filtered]", "row_count": 2},
        "tags": {"paper_title": "[Filtered]"},
        "start_timestamp": 1.25,
        "timestamp": 1.75,
    }
    assert len(scrubbed["spans"]) == 1


@pytest.mark.parametrize(
    "transaction",
    [
        "/api/batches/{batch_id}",
        "/health",
        "/health/ready",
        "/weaviate/documents/pdf-extraction-health",
        "/weaviate/documents/{document_id}/status",
    ],
)
def test_before_send_transaction_drops_successful_routine_traffic(transaction):
    event = {
        "transaction": transaction,
        "contexts": {"trace": {"status": "ok"}},
    }

    assert sentry.before_send_transaction(event) is None


@pytest.mark.parametrize(
    "transaction",
    [
        "/health/ready",
        "/api/batches/{batch_id}",
    ],
)
def test_before_send_transaction_keeps_failed_routine_and_substantive_traffic(transaction):
    failed_routine = {
        "transaction": transaction,
        "contexts": {"trace": {"status": "unavailable"}},
    }
    successful_chat = {
        "transaction": "/api/chat",
        "contexts": {"trace": {"status": "ok"}},
    }

    assert sentry.before_send_transaction(failed_routine) is not None
    assert sentry.before_send_transaction(successful_chat) is not None


@pytest.mark.parametrize(
    "trace_context",
    [None, {}, {"status": "unknown"}, {"status": "unset"}],
)
def test_before_send_transaction_keeps_routine_traffic_with_ambiguous_status(
    trace_context,
):
    event = {"transaction": "/health/ready"}
    if trace_context is not None:
        event["contexts"] = {"trace": trace_context}

    assert sentry.before_send_transaction(event) is not None


def test_before_send_transaction_preserves_only_valid_correlation_hash_tags():
    event = {
        "transaction": "/api/chat",
        "tags": {
            "ai_curation.chat.session_id_hash": "sha256:0123456789abcdef",
            "ai_curation.document.id_hash": "raw-document-id",
        },
    }

    scrubbed = sentry.before_send_transaction(event)

    assert scrubbed is not None
    assert scrubbed["tags"]["ai_curation.chat.session_id_hash"] == (
        "sha256:0123456789abcdef"
    )
    assert scrubbed["tags"]["ai_curation.document.id_hash"] == "[Filtered]"


def test_before_send_transaction_limits_spans_while_preserving_gen_ai(monkeypatch):
    monkeypatch.setenv("SENTRY_TRANSACTION_RETAINED_SPANS_MAX", "50")
    spans = [
        {
            "trace_id": "0123456789abcdef0123456789abcdef",
            "span_id": f"{index:016x}",
            "parent_span_id": "0123456789abcdef",
            "op": "http.client",
            "status": "ok",
            "description": f"request {index}",
            "start_timestamp": float(index),
            "timestamp": float(index) + 0.1,
        }
        for index in range(53)
    ]
    spans.extend(
        [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "aaaaaaaaaaaaaaaa",
                "parent_span_id": "0123456789abcdef",
                "op": "db.query",
                "status": "internal_error",
                "description": "failed query",
                "start_timestamp": 53.0,
                "timestamp": 53.1,
            },
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "bbbbbbbbbbbbbbbb",
                "parent_span_id": "0123456789abcdef",
                "op": "gen_ai.invoke_agent",
                "description": "invoke_agent Gene Extractor",
                "data": {"gen_ai.agent.name": "Gene Extractor"},
                "start_timestamp": 54.0,
                "timestamp": 54.1,
            },
        ]
    )
    event = {
        "contexts": {
            "trace": {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "0123456789abcdef",
                "op": "http.server",
                "status": "ok",
                "type": "trace",
            }
        },
        "spans": spans,
    }

    scrubbed = sentry.before_send_transaction(event)
    retained_spans = scrubbed["spans"]
    retained_ids = {span["span_id"] for span in retained_spans}
    trace_data = scrubbed["contexts"]["trace"]["data"]

    assert len(retained_spans) == 50
    assert "aaaaaaaaaaaaaaaa" in retained_ids
    assert "bbbbbbbbbbbbbbbb" in retained_ids
    assert "0000000000000034" not in retained_ids
    assert trace_data["ai_curation.sentry.spans.total_before_redactor"] == 55
    assert trace_data["ai_curation.sentry.spans.retained_by_redactor"] == 50
    assert trace_data["ai_curation.sentry.spans.dropped_by_redactor"] == 5


def test_before_send_transaction_preserves_safe_gen_ai_metadata_without_content(monkeypatch):
    # KANBAN-1771: content redaction is OFF by default since v0.9.18.
    # This test covers the redaction machinery itself, which must keep
    # working when an operator switches it back on, so it opts in.
    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "0")
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "parent_span_id": "0123456789abcdef",
                "op": "gen_ai.invoke_agent",
                "origin": "manual",
                "description": "invoke_agent Supervisor Agent",
                "start_timestamp": "2026-06-29T17:26:17.287356Z",
                "timestamp": "2026-06-29T17:26:17.287383Z",
                "same_process_as_parent": True,
                "data": {
                    "gen_ai.agent.name": "Supervisor Agent",
                    "gen_ai.operation.name": "invoke_agent",
                    "gen_ai.request.model": "gpt-5.5",
                    "gen_ai.response.model": "gpt-5.5-2026-06-01",
                    "gen_ai.tool.name": "lookup_gene",
                    "gen_ai.conversation.id": "conversation-123",
                    "gen_ai.usage.input_tokens": 123,
                    "gen_ai.usage.output_tokens": 45,
                    "gen_ai.response.streaming": True,
                    "gen_ai.request.messages": [{"content": "curator paper text"}],
                    "gen_ai.response.text": "model output text",
                    "gen_ai.tool.input": {"query": "raw curator query"},
                    "gen_ai.tool.output": {"body": "raw tool body"},
                    "untrusted_note": "free text",
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["gen_ai.agent.name"] == "Supervisor Agent"
    assert data["gen_ai.operation.name"] == "invoke_agent"
    assert data["gen_ai.request.model"] == "gpt-5.5"
    assert data["gen_ai.response.model"] == "gpt-5.5-2026-06-01"
    assert data["gen_ai.tool.name"] == "lookup_gene"
    assert data["gen_ai.conversation.id"].startswith("sha256:")
    assert data["gen_ai.usage.input_tokens"] == 123
    assert data["gen_ai.usage.output_tokens"] == 45
    assert data["gen_ai.response.streaming"] is True
    assert data["gen_ai.request.messages"] == "[Filtered]"
    assert data["gen_ai.response.text"] == "[Filtered]"
    assert data["gen_ai.tool.input"] == "[Filtered]"
    assert data["gen_ai.tool.output"] == "[Filtered]"
    assert data["untrusted_note"] == "[Filtered]"
    assert scrubbed["spans"][0]["description"] == "invoke_agent Supervisor Agent"
    assert scrubbed["spans"][0]["start_timestamp"] == "2026-06-29T17:26:17.287356Z"
    assert scrubbed["spans"][0]["timestamp"] == "2026-06-29T17:26:17.287383Z"
    assert scrubbed["spans"][0]["same_process_as_parent"] is True
    assert scrubbed["spans"][0]["origin"] == "manual"


def test_before_send_transaction_default_tier2_still_filters_upstream_gen_ai_content():
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {
                    "gen_ai.request.messages": [
                        {"role": "user", "content": "curator paper text"}
                    ],
                    "gen_ai.response.text": "model output text",
                    "ai_curation.agent.input": "manual AI Curation input",
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["gen_ai.request.messages"] == "[Filtered]"
    assert data["gen_ai.response.text"] == "[Filtered]"
    assert data["ai_curation.agent.input"] == "manual AI Curation input"


def test_before_send_transaction_drops_unknown_ai_curation_span_keys():
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {
                    "ai_curation.workflow": "specialist_tool",
                    "ai_curation.unreviewed.new_shape": "should not survive",
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["ai_curation.workflow"] == "specialist_tool"
    assert "ai_curation.unreviewed.new_shape" not in data


def test_before_send_transaction_hashes_preferred_agent_identifier():
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {"ai_curation.agent.id": "private-agent-123"},
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)

    assert scrubbed["spans"][0]["data"]["ai_curation.agent.id"] == sentry._hash_identifier(
        "private-agent-123"
    )


def test_before_send_transaction_tier2_preserves_ai_curation_content_with_secret_scrubbing(monkeypatch):
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "2")
    monkeypatch.setenv("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS", "256")
    fake_secret = "sk-" + "test" + "secret" + "0123456789"
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "parent_span_id": "0123456789abcdef",
                "op": "gen_ai.invoke_agent",
                "description": "invoke_agent Gene Extractor",
                "data": {
                    "gen_ai.agent.name": "Gene Extractor",
                    "gen_ai.request.messages": [
                        {"role": "user", "content": f"What genes are involved? {fake_secret}"}
                    ],
                    "gen_ai.tool.input": {"query": "find genes", "api_key": fake_secret},
                    "ai_curation.workflow": "specialist_tool",
                    "ai_curation.agent.key": "gene_extractor",
                    "ai_curation.tool.name": "ask_gene_extractor_specialist",
                    "ai_curation.document.present": True,
                    "ai_curation.document.id_hash": "sha256:0123456789abcdef",
                    "ai_curation.finalization.required": True,
                    "ai_curation.finalization.detail": {
                        "tool_calls": [
                            {
                                "name": "record_evidence",
                                "args": {
                                    "query": f"gene {fake_secret}",
                                    "api_key": fake_secret,
                                    "authorization": "Bearer abcdefghijklmnop",
                                    "cookie": "sentry_session=secret",
                                    "dsn": "https://example.invalid/project/1",
                                },
                            }
                        ]
                    },
                    "ai_curation.agent.input": {
                        "prompt": f"Extract genes from this paper {fake_secret}",
                        "token": "secret-token",
                        "headers": {"Authorization": "Basic abcdefghijklmnop"},
                    },
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["gen_ai.request.messages"] == "[Filtered]"
    assert data["gen_ai.tool.input"] == "[Filtered]"
    assert data["ai_curation.workflow"] == "specialist_tool"
    assert data["ai_curation.agent.key"] == "gene_extractor"
    assert data["ai_curation.tool.name"] == "ask_gene_extractor_specialist"
    assert data["ai_curation.document.present"] is True
    assert data["ai_curation.document.id_hash"] == "sha256:0123456789abcdef"
    assert data["ai_curation.finalization.required"] is True
    assert data["ai_curation.finalization.detail"] == {
        "tool_calls": [
            {
                "name": "record_evidence",
                "args": {
                    "query": "gene [Filtered]",
                    "api_key": "[Filtered]",
                    "authorization": "[Filtered]",
                    "cookie": "[Filtered]",
                    "dsn": "[Filtered]",
                },
            }
        ]
    }
    assert data["ai_curation.agent.input"] == {
        "prompt": "Extract genes from this paper [Filtered]",
        "token": "[Filtered]",
        "headers": {"Authorization": "[Filtered]"},
    }
    assert fake_secret not in str(data)


def test_before_send_transaction_bounds_large_nested_ai_curation_content(monkeypatch):
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "2")
    monkeypatch.setenv("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS", "300")
    fake_secret = "sk-" + "nested" + "secret" + "0123456789"
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {
                    "ai_curation.agent.input": [
                        {
                            "role": "user",
                            "content": f"Find genes {fake_secret} " + ("paper text " * 200),
                        }
                        for _ in range(6)
                    ],
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    preview = scrubbed["spans"][0]["data"]["ai_curation.agent.input"]

    assert isinstance(preview, str)
    assert len(preview) < 360
    assert "[truncated " in preview
    assert fake_secret not in preview
    assert "[Filtered]" in preview


def test_before_send_transaction_tier1_uses_reduced_content_preview(monkeypatch):
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "1")
    monkeypatch.setenv("SENTRY_AI_CONTENT_TIER1_PREVIEW_MAX_CHARS", "256")
    monkeypatch.setenv("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS", "4096")
    long_text = "x" * 300
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {
                    "ai_curation.agent.input": long_text,
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    retained = scrubbed["spans"][0]["data"]["ai_curation.agent.input"]

    assert retained.startswith("x" * 256)
    assert retained.endswith("...[truncated 44 chars]")


def test_before_send_transaction_preserves_curation_prep_handoff_metadata(monkeypatch):
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "2")
    monkeypatch.setenv("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS", "256")
    fake_secret = "sk-" + "prep" + "secret" + "0123456789"
    event = {
        "spans": [
            {
                "trace_id": "0123456789abcdef0123456789abcdef",
                "span_id": "fedcba9876543210",
                "op": "gen_ai.invoke_agent",
                "data": {
                    "ai_curation.workflow": "curation_handoff",
                    "ai_curation.curation_prep.source_kind": "flow",
                    "ai_curation.curation_prep.status": "success",
                    "ai_curation.curation_handoff.status": "success",
                    "ai_curation.curation_prep.envelope_ref_count": 2,
                    "ai_curation.curation_prep.extraction_result_count": 3,
                    "ai_curation.curation_prep.review_row_count": 5,
                    "ai_curation.curation_prep.warning_count": 1,
                    "ai_curation.curation_handoff.adapter_count": 2,
                    "ai_curation.curation_handoff.review_session_count": 2,
                    "ai_curation.agent.output": {
                        "review_session_count": 2,
                        "adapter_keys": ["gene", "allele"],
                        "api_key": fake_secret,
                        "note": "handoff ready " + ("details " * 80),
                    },
                    "ai_curation.curation_prep.unreviewed_raw": "drop me",
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["ai_curation.workflow"] == "curation_handoff"
    assert data["ai_curation.curation_prep.source_kind"] == "flow"
    assert data["ai_curation.curation_prep.status"] == "success"
    assert data["ai_curation.curation_handoff.status"] == "success"
    assert data["ai_curation.curation_prep.envelope_ref_count"] == 2
    assert data["ai_curation.curation_prep.extraction_result_count"] == 3
    assert data["ai_curation.curation_prep.review_row_count"] == 5
    assert data["ai_curation.curation_prep.warning_count"] == 1
    assert data["ai_curation.curation_handoff.adapter_count"] == 2
    assert data["ai_curation.curation_handoff.review_session_count"] == 2
    assert isinstance(data["ai_curation.agent.output"], str)
    assert "[truncated " in data["ai_curation.agent.output"]
    assert fake_secret not in data["ai_curation.agent.output"]
    assert "[Filtered]" in data["ai_curation.agent.output"]
    assert "ai_curation.curation_prep.unreviewed_raw" not in data


def test_hash_identifier_preserves_existing_hashed_identifier():
    assert sentry._hash_identifier("sha256:0123456789abcdef") == "sha256:0123456789abcdef"


def test_gen_ai_conversation_scope_sets_hashed_conversation_id(monkeypatch):
    calls = []

    class FakeScope:
        def get_conversation_id(self):
            calls.append(("get", None))
            return None

        def remove_conversation_id(self):
            calls.append(("remove", None))

    fake_scope = FakeScope()
    fake_sentry_sdk = SimpleNamespace(get_current_scope=lambda: fake_scope)
    fake_sentry_ai = SimpleNamespace(
        set_conversation_id=lambda conversation_id: calls.append(
            ("set", conversation_id)
        )
    )
    fake_modules = {
        "sentry_sdk": fake_sentry_sdk,
        "sentry_sdk.ai": fake_sentry_ai,
    }

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])

    with sentry.gen_ai_conversation_scope("session-123"):
        calls.append(("inside", None))

    assert calls == [
        ("get", None),
        ("set", sentry._hash_identifier("session-123")),
        ("inside", None),
        ("remove", None),
    ]


def test_gen_ai_conversation_scope_restores_previous_id(monkeypatch):
    calls = []

    class FakeScope:
        def get_conversation_id(self):
            return "sha256:previous123456"

        def set_conversation_id(self, conversation_id):
            calls.append(("restore", conversation_id))

    fake_scope = FakeScope()
    fake_sentry_sdk = SimpleNamespace(get_current_scope=lambda: fake_scope)
    fake_sentry_ai = SimpleNamespace(
        set_conversation_id=lambda conversation_id: calls.append(
            ("set", conversation_id)
        )
    )
    fake_modules = {
        "sentry_sdk": fake_sentry_sdk,
        "sentry_sdk.ai": fake_sentry_ai,
    }

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])

    with sentry.gen_ai_conversation_scope("session-456"):
        pass

    assert calls == [
        ("set", sentry._hash_identifier("session-456")),
        ("restore", "sha256:previous123456"),
    ]


def test_gen_ai_conversation_scope_skips_when_ai_monitoring_disabled(monkeypatch):
    imported = []

    def fake_import(name: str):
        imported.append(name)
        raise AssertionError("Sentry SDK should not be imported")

    monkeypatch.setattr(sentry.importlib, "import_module", fake_import)

    with sentry.gen_ai_conversation_scope("session-123"):
        pass

    assert imported == []


def test_gen_ai_invoke_agent_span_sets_minimal_metadata(monkeypatch):
    calls = []

    class FakeSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

    class FakeSpanContext:
        def __enter__(self):
            calls.append(("enter", None, None))
            return FakeSpan()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type, exc))

    def fake_start_span(**kwargs):
        calls.append(("start", kwargs, None))
        return FakeSpanContext()

    fake_sentry_sdk = SimpleNamespace(start_span=fake_start_span)

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.gen_ai_invoke_agent_span(
        agent_name="Supervisor Agent",
        model="gpt-5.5",
        conversation_id="session-123",
    ):
        calls.append(("inside", None, None))

    assert calls[0] == (
        "start",
        {"op": "gen_ai.invoke_agent", "name": "invoke_agent Supervisor Agent"},
        None,
    )
    assert ("data", "gen_ai.operation.name", "invoke_agent") in calls
    assert ("data", "gen_ai.agent.name", "Supervisor Agent") in calls
    assert ("data", "gen_ai.provider.name", "openai") in calls
    assert ("data", "gen_ai.request.model", "gpt-5.5") in calls
    assert ("data", "gen_ai.response.streaming", True) in calls
    assert ("data", "ai_curation.content.capture_tier", 2) in calls
    assert (
        "data",
        "gen_ai.conversation.id",
        sentry._hash_identifier("session-123"),
    ) in calls
    assert calls[-1] == ("exit", None, None)


def test_pdf_processing_span_is_bounded_and_content_redacted(monkeypatch):
    calls = []
    document_text = "The curator PDF says a sensitive sentence"

    class FakeSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

        def set_tag(self, key, value):
            calls.append(("tag", key, value))

        def set_status(self, value):
            calls.append(("status", value))

    class FakeSpanContext:
        def __enter__(self):
            return FakeSpan()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type))

    fake_sentry_sdk = SimpleNamespace(
        start_span=lambda **kwargs: calls.append(("start", kwargs)) or FakeSpanContext()
    )
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.pdf_processing_stage_span(
        stage="external_request",
        document_id="document-123",
        selection={
            "extraction_methods": ["grobid", "marker"],
            "chunking_method": "by_title",
            "merge_enabled": True,
            "download_variant": "merged",
            "cache_hit": False,
            "document_text": document_text,
        },
    ) as span:
        sentry.set_pdf_processing_span_outcome(
            span,
            outcome="completed",
            duration_ms=123.45,
        )

    assert ("data", "ai_curation.pdf.stage", "external_request") in calls
    assert ("tag", "ai_curation.pdf.stage", "external_request") in calls
    assert ("data", "ai_curation.pdf.extraction_methods", "grobid marker") in calls
    assert ("data", "ai_curation.pdf.chunking_method", "by_title") in calls
    assert ("data", "ai_curation.pdf.merge_enabled", True) in calls
    assert ("data", "ai_curation.pdf.cache_hit", False) in calls
    assert ("data", "ai_curation.pdf.stage_outcome", "completed") in calls
    assert ("tag", "ai_curation.pdf.stage_outcome", "completed") in calls
    assert ("data", "ai_curation.pdf.stage_duration_ms", 123.5) in calls
    assert (
        "tag",
        "ai_curation.document.id_hash",
        sentry._hash_identifier("document-123"),
    ) in calls
    assert ("status", "ok") in calls
    assert document_text not in str(calls)


def test_gen_ai_invoke_agent_span_sets_ai_curation_metadata(monkeypatch):
    calls = []

    class FakeSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

    class FakeSpanContext:
        def __enter__(self):
            return FakeSpan()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type, exc))

    fake_sentry_sdk = SimpleNamespace(start_span=lambda **_kwargs: FakeSpanContext())

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.gen_ai_invoke_agent_span(
        agent_name="Gene Extractor",
        model="gpt-5.5",
        conversation_id="session-123",
        provider_name="ai_curation",
        response_streaming=False,
        workflow="specialist_tool",
        tool_name="ask_gene_extractor_specialist",
        agent_key="gene_extractor",
        agent_source="runtime",
        specialist_name="Gene Extractor",
        trace_id="trace-123",
        flow_run_id="flow-run-123",
        document_id="document-123",
        document_present=True,
        finalization_required=True,
        finalization_tool="finalize_gene_extraction",
        finalization_attempt=2,
        finalization_status="accepted",
        validation_status="valid",
        validation_error_count=0,
        tool_call_count=3,
        candidate_count=4,
        input_preview="What genes are involved?",
        span_data={"ai_curation.domain_pack.id": "alliance"},
    ):
        pass

    assert ("data", "gen_ai.provider.name", "ai_curation") in calls
    assert ("data", "gen_ai.response.streaming", False) in calls
    assert ("data", "ai_curation.workflow", "specialist_tool") in calls
    assert ("data", "ai_curation.tool.name", "ask_gene_extractor_specialist") in calls
    assert ("data", "ai_curation.agent.key", "gene_extractor") in calls
    assert ("data", "ai_curation.agent.source", "runtime") in calls
    assert ("data", "ai_curation.specialist.name", "Gene Extractor") in calls
    assert (
        "data",
        "ai_curation.trace.id_hash",
        sentry._hash_identifier("trace-123"),
    ) in calls
    assert (
        "data",
        "ai_curation.flow.run_id_hash",
        sentry._hash_identifier("flow-run-123"),
    ) in calls
    assert (
        "data",
        "ai_curation.document.id_hash",
        sentry._hash_identifier("document-123"),
    ) in calls
    assert ("data", "ai_curation.document.present", True) in calls
    assert ("data", "ai_curation.finalization.required", True) in calls
    assert ("data", "ai_curation.finalization.tool", "finalize_gene_extraction") in calls
    assert ("data", "ai_curation.finalization.attempt", 2) in calls
    assert ("data", "ai_curation.finalization.status", "accepted") in calls
    assert ("data", "ai_curation.validation.status", "valid") in calls
    assert ("data", "ai_curation.validation.error_count", 0) in calls
    assert ("data", "ai_curation.tool_call.count", 3) in calls
    assert ("data", "ai_curation.candidate.count", 4) in calls
    assert ("data", "ai_curation.agent.input", "What genes are involved?") in calls
    assert ("data", "ai_curation.domain_pack.id", "alliance") in calls


def test_gen_ai_invoke_agent_span_pre_scrubs_ai_curation_content(monkeypatch):
    calls = []
    fake_secret = "sk-" + "test" + "secret" + "0123456789"

    class FakeSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

    class FakeSpanContext:
        def __enter__(self):
            return FakeSpan()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type, exc))

    fake_sentry_sdk = SimpleNamespace(start_span=lambda **_kwargs: FakeSpanContext())

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "2")
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.gen_ai_invoke_agent_span(
        agent_name="Gene Extractor",
        model="gpt-5.5",
        conversation_id="session-123",
        input_preview={
            "prompt": f"Find genes {fake_secret}",
            "authorization": "Bearer abcdefghijklmnop",
        },
        output_preview={
            "answer": f"Found gene. token {fake_secret}",
            "cookie": "session=secret",
        },
        span_data={
            "ai_curation.finalization.detail": {
                "api_key": fake_secret,
                "dsn": "https://example.invalid/project/1",
                "tool_calls": [{"args": {"query": f"gene {fake_secret}"}}],
            },
            "ai_curation.unreviewed.raw": fake_secret,
        },
    ):
        pass

    data = {call[1]: call[2] for call in calls if call[0] == "data"}

    assert data["ai_curation.agent.input"] == {
        "prompt": "Find genes [Filtered]",
        "authorization": "[Filtered]",
    }
    assert data["ai_curation.agent.output"] == {
        "answer": "Found gene. token [Filtered]",
        "cookie": "[Filtered]",
    }
    assert data["ai_curation.finalization.detail"] == {
        "api_key": "[Filtered]",
        "dsn": "[Filtered]",
        "tool_calls": [{"args": {"query": "gene [Filtered]"}}],
    }
    assert "ai_curation.unreviewed.raw" not in data
    assert fake_secret not in str(data)


def test_gen_ai_invoke_agent_span_skips_when_ai_monitoring_disabled(monkeypatch):
    imported = []

    def fake_import(name: str):
        imported.append(name)
        raise AssertionError("Sentry SDK should not be imported")

    monkeypatch.setattr(sentry.importlib, "import_module", fake_import)

    with sentry.gen_ai_invoke_agent_span(
        agent_name="Supervisor Agent",
        model="gpt-5.5",
        conversation_id="session-123",
    ):
        pass

    assert imported == []


def test_gen_ai_workflow_transaction_sets_parent_metadata(monkeypatch):
    calls = []
    fake_secret = "sk-" + "workflow" + "secret" + "0123456789"

    class FakeTransaction:
        def set_data(self, key, value):
            calls.append(("data", key, value))

        def set_tag(self, key, value):
            calls.append(("tag", key, value))

        def set_status(self, status):
            calls.append(("status", status))

    class FakeTransactionContext:
        def __enter__(self):
            calls.append(("enter", None))
            return FakeTransaction()

        def __exit__(self, exc_type, exc, tb):
            calls.append(("exit", exc_type))

    def fake_start_transaction(**kwargs):
        calls.append(("start", kwargs))
        return FakeTransactionContext()

    fake_sentry_sdk = SimpleNamespace(start_transaction=fake_start_transaction)

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SENTRY_AI_CONTENT_CAPTURE_TIER", "2")
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.gen_ai_workflow_transaction(
        name="/api/chat/stream",
        workflow="assistant_chat_stream",
        conversation_id="session-123",
        document_id="document-123",
        document_present=True,
        trace_id="trace-123",
        input_preview={"message": f"What genes? {fake_secret}"},
        span_data={"ai_curation.validation.status": "warning"},
    ) as transaction:
        sentry.set_sentry_span_status(transaction, "ok")

    data = {call[1]: call[2] for call in calls if call[0] == "data"}
    tags = {call[1]: call[2] for call in calls if call[0] == "tag"}

    assert calls[0] == ("start", {"op": "http.server", "name": "/api/chat/stream"})
    assert data["gen_ai.operation.name"] == "chat"
    assert data["gen_ai.provider.name"] == "openai"
    assert data["gen_ai.response.streaming"] is True
    assert data["ai_curation.content.capture_tier"] == 2
    assert data["ai_curation.workflow"] == "assistant_chat_stream"
    assert data["gen_ai.conversation.id"] == sentry._hash_identifier("session-123")
    assert data["ai_curation.chat.session_id_hash"] == sentry._hash_identifier("session-123")
    assert data["ai_curation.document.id_hash"] == sentry._hash_identifier("document-123")
    assert data["ai_curation.document.present"] is True
    assert data["ai_curation.trace.id_hash"] == sentry._hash_identifier("trace-123")
    assert tags == {
        "ai_curation.chat.session_id_hash": sentry._hash_identifier("session-123"),
        "ai_curation.document.id_hash": sentry._hash_identifier("document-123"),
        "ai_curation.trace.id_hash": sentry._hash_identifier("trace-123"),
    }
    assert data["ai_curation.agent.input"] == {"message": "What genes? [Filtered]"}
    assert data["ai_curation.validation.status"] == "warning"
    assert ("status", "ok") in calls
    assert calls[-1] == ("exit", None)
    assert fake_secret not in str(data)


def test_gen_ai_workflow_transaction_reuses_active_sentry_span(monkeypatch):
    calls = []

    class FakeActiveSpan:
        def set_data(self, key, value):
            calls.append(("data", key, value))

        def set_tag(self, key, value):
            calls.append(("tag", key, value))

        def set_status(self, status):
            calls.append(("status", status))

    active_span = FakeActiveSpan()

    def fake_start_transaction(**_kwargs):
        raise AssertionError("Existing Sentry HTTP transaction should be reused")

    fake_sentry_sdk = SimpleNamespace(
        get_current_scope=lambda: SimpleNamespace(span=active_span),
        start_transaction=fake_start_transaction,
    )

    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setattr(
        sentry.importlib,
        "import_module",
        lambda name: fake_sentry_sdk if name == "sentry_sdk" else None,
    )

    with sentry.gen_ai_workflow_transaction(
        name="/api/chat",
        workflow="assistant_chat",
        conversation_id="session-123",
    ) as transaction:
        sentry.set_redacted_ai_span_data(transaction, "ai_curation.agent.input", "compact")
        sentry.set_sentry_span_status(transaction, "ok")

    assert transaction is not active_span
    assert [call for call in calls if call[0] == "data"] == []
    assert ("tag", "ai_curation.chat.session_id_hash", sentry._hash_identifier("session-123")) in calls
    assert ("status", "ok") in calls


def test_before_send_transaction_can_opt_into_gen_ai_content(monkeypatch):
    monkeypatch.setenv("SENTRY_OPENAI_INCLUDE_PROMPTS", "true")
    fake_secret = "sk-" + "test" + "secret" + "0123456789"
    event = {
        "spans": [
            {
                "trace_id": "trace-for-ai-test",
                "span_id": "fedcba9876543210",
                "data": {
                    "gen_ai.request.messages": [
                        {
                            "role": "user",
                            "content": f"curator paper text {fake_secret}",
                        }
                    ],
                    "gen_ai.tool.input": {"api" + "_key": fake_secret},
                },
            }
        ],
    }

    scrubbed = sentry.before_send_transaction(event)
    data = scrubbed["spans"][0]["data"]

    assert data["gen_ai.request.messages"] == [
        {"role": "user", "content": "curator paper text [Filtered]"}
    ]
    assert data["gen_ai.tool.input"]["api_key"] == "[Filtered]"


@pytest.mark.parametrize("dsn", [None, " \t "])
def test_initialize_sentry_skips_without_dsn(monkeypatch, caplog, dsn):
    if dsn is not None:
        monkeypatch.setenv("SENTRY_DSN", dsn)
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "private-log-setting")
    caplog.set_level(logging.INFO, logger=sentry.__name__)
    imported = []

    def fake_import(name: str):
        imported.append(name)
        raise AssertionError("Sentry SDK should not be imported without DSN")

    monkeypatch.setattr(sentry.importlib, "import_module", fake_import)

    assert sentry.initialize_sentry_if_configured() is False
    assert imported == []
    assert not caplog.records


@pytest.mark.parametrize("dsn", [
    "http://private-key@example.invalid/1",
    "https://private-key@[invalid/1",
    "https://private-key@ /1",
    "https://private-key@exam ple.invalid/1",
    "https://private-key@example.invalid/invalid-project",
])
def test_initialize_sentry_rejects_unsafe_or_invalid_dsn(monkeypatch, caplog, dsn):
    monkeypatch.setenv("SENTRY_DSN", dsn)

    with pytest.raises(RuntimeError, match="Sentry") as caught:
        sentry.initialize_sentry_if_configured()

    assert "private-key" not in str(caught.value) + caplog.text
    assert caught.value.__context__ is None
    assert not sentry._INITIALIZED


def test_initialize_sentry_calls_sdk_with_safe_options(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger=sentry.__name__)
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeFastApiIntegration:
        def __init__(self, **kwargs):
            calls["fastapi_integration"] = kwargs

    class FakeStarletteIntegration:
        def __init__(self, **kwargs):
            calls["starlette_integration"] = kwargs

    class FakeLoggingIntegration:
        def __init__(self, **kwargs):
            calls["logging_integration"] = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(
            FastApiIntegration=FakeFastApiIntegration
        ),
        "sentry_sdk.integrations.logging": SimpleNamespace(
            LoggingIntegration=FakeLoggingIntegration
        ),
        "sentry_sdk.integrations.starlette": SimpleNamespace(
            StarletteIntegration=FakeStarletteIntegration
        ),
    }

    def fake_import(name: str):
        return fake_modules[name]

    monkeypatch.setattr(sentry.importlib, "import_module", fake_import)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ENVIRONMENT", "dev")
    monkeypatch.setenv("SENTRY_RELEASE", "release-1")
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", "0.125")

    assert sentry.initialize_sentry_if_configured() is True

    assert "release-1" not in caplog.text
    init = calls["init"]
    assert init["dsn"] == "https://public@example.invalid/1"
    assert init["environment"] == "dev"
    assert init["release"] == "release-1"
    assert init["traces_sample_rate"] == 0.125
    assert init["before_send"] is sentry.before_send
    assert init["before_send_transaction"] is sentry.before_send_transaction
    assert init["include_local_variables"] is False
    assert init["max_request_body_size"] == "never"
    assert init["send_default_pii"] is False
    assert len(init["integrations"]) == 3
    assert init["stream_gen_ai_spans"] is False
    assert calls["starlette_integration"] == {
        "failed_request_status_codes": set(),
    }
    assert calls["fastapi_integration"] == {
        "failed_request_status_codes": set(),
    }
    assert calls["logging_integration"] == {
        "level": logging.INFO,
        "event_level": None,
    }
    assert calls["tags"] == {"app": "ai-curation", "component": "backend"}


def test_initialize_sentry_omits_tracing_when_unset(monkeypatch):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(LoggingIntegration=FakeIntegration),
        "sentry_sdk.integrations.starlette": SimpleNamespace(StarletteIntegration=FakeIntegration),
    }
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")

    assert sentry.initialize_sentry_if_configured() is True
    assert "traces_sample_rate" not in calls["init"]
    assert "profiles_sample_rate" not in calls["init"]


def test_initialize_sentry_promotes_configured_error_logs(monkeypatch):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            pass

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeLoggingIntegration:
        def __init__(self, **kwargs):
            calls["logging_integration"] = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(
            LoggingIntegration=FakeLoggingIntegration
        ),
        "sentry_sdk.integrations.starlette": SimpleNamespace(
            StarletteIntegration=FakeIntegration
        ),
    }
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "ERROR")

    assert sentry.initialize_sentry_if_configured() is True
    assert calls["logging_integration"] == {
        "level": logging.INFO,
        "event_level": logging.ERROR,
    }


@pytest.mark.parametrize(
    "monitoring,agents,openai,expected",
    [
        (False, True, True, set()),
        (True, False, False, set()),
        (True, True, False, {"openai_agents"}),
        (True, False, True, {"openai"}),
        (True, True, True, {"openai_agents", "openai"}),
    ],
)
def test_installed_openai_integrations(monkeypatch, monitoring, agents, openai, expected):
    monkeypatch.setenv("SENTRY_DSN", "https://public@127.0.0.1/1")
    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", str(monitoring).lower())
    monkeypatch.setenv("SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED", str(agents).lower())
    monkeypatch.setenv("SENTRY_OPENAI_INTEGRATION_ENABLED", str(openai).lower())
    # The SDK caches integration setup and patches libraries process-wide.
    script = textwrap.dedent(
        """
        import json
        import sentry_sdk
        from src.lib.observability import sentry

        assert sentry.initialize_sentry_if_configured()
        print(json.dumps(sorted(sentry_sdk.get_client().integrations)))
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    installed = set(json.loads(result.stdout))
    assert installed & {"openai_agents", "openai"} == expected
    assert {"fastapi", "httpx"} <= installed


def test_initialize_sentry_adds_ai_integrations_when_enabled(monkeypatch):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class FakeOpenAIAgentsIntegration:
        def __init__(self, **kwargs):
            calls["openai_agents_integration"] = kwargs

    class FakeOpenAIIntegration:
        def __init__(self, **kwargs):
            calls["openai_integration"] = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(LoggingIntegration=FakeIntegration),
        "sentry_sdk.integrations.starlette": SimpleNamespace(StarletteIntegration=FakeIntegration),
        "sentry_sdk.integrations.openai_agents": SimpleNamespace(
            OpenAIAgentsIntegration=FakeOpenAIAgentsIntegration,
        ),
        "sentry_sdk.integrations.openai": SimpleNamespace(
            OpenAIIntegration=FakeOpenAIIntegration,
        ),
    }
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_SEND_DEFAULT_PII", "true")
    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_INTEGRATION_ENABLED", "true")
    monkeypatch.setenv("SENTRY_GEN_AI_STREAM_SPANS_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_INCLUDE_PROMPTS", "true")

    assert sentry.initialize_sentry_if_configured() is True

    init = calls["init"]
    assert init["send_default_pii"] is True
    assert init["stream_gen_ai_spans"] is True
    assert len(init["integrations"]) == 5
    assert calls["openai_agents_integration"] == {}
    assert calls["openai_integration"] == {"include_prompts": True}


def test_initialize_sentry_streaming_requires_ai_monitoring_master_flag(monkeypatch):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(LoggingIntegration=FakeIntegration),
        "sentry_sdk.integrations.starlette": SimpleNamespace(StarletteIntegration=FakeIntegration),
    }
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_GEN_AI_STREAM_SPANS_ENABLED", "true")

    assert sentry.initialize_sentry_if_configured() is True
    assert calls["init"]["stream_gen_ai_spans"] is False


@pytest.mark.parametrize("failure", ["import", "constructor"])
def test_initialize_sentry_optional_ai_integration_failure_is_non_fatal(
    monkeypatch,
    caplog,
    failure,
):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["init"] = kwargs

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class BrokenAgentsIntegration:
        def __init__(self):
            raise ValueError("private-optional-sdk-error")

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(LoggingIntegration=FakeIntegration),
        "sentry_sdk.integrations.starlette": SimpleNamespace(StarletteIntegration=FakeIntegration),
        "sentry_sdk.integrations.openai": SimpleNamespace(OpenAIIntegration=FakeIntegration),
        "sentry_sdk.integrations.openai_agents": SimpleNamespace(OpenAIAgentsIntegration=BrokenAgentsIntegration),
    }

    def fake_import(name: str):
        if failure == "import" and name == "sentry_sdk.integrations.openai_agents":
            raise ImportError("private-optional-sdk-error")
        return fake_modules[name]

    monkeypatch.setattr(sentry.importlib, "import_module", fake_import)
    monkeypatch.setenv("SENTRY_DSN", "https://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_AI_AGENTS_MONITORING_ENABLED", "true")
    monkeypatch.setenv("SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED", "true")
    caplog.set_level(logging.WARNING)

    assert sentry.initialize_sentry_if_configured() is True
    assert len(calls["init"]["integrations"]) == 3
    assert (BrokenAgentsIntegration in calls["init"]["disabled_integrations"]) == (failure == "constructor")
    assert "Optional Sentry integration sentry_sdk.integrations.openai_agents.OpenAIAgentsIntegration" in caplog.text
    assert "private-optional-sdk-error" not in caplog.text


@pytest.mark.parametrize("failing_call", ["init", "set_tag"])
def test_initialize_sentry_sdk_failure_aborts_startup(monkeypatch, caplog, failing_call):
    import sentry_sdk
    from main import create_app

    dsn = "https://private-key@example.invalid/1"
    monkeypatch.setenv("SENTRY_DSN", dsn)
    monkeypatch.setattr(sentry_sdk, "init", Mock())
    monkeypatch.setattr(sentry_sdk, "set_tag", Mock())
    getattr(sentry_sdk, failing_call).side_effect = ValueError(f"Rejected option for {dsn}")

    with pytest.raises(RuntimeError, match="Sentry SDK initialization failed") as caught:
        create_app()

    assert "private-key" not in str(caught.value) + caplog.text
    assert caught.value.__context__ is None
    assert not sentry._INITIALIZED


def test_initialize_sentry_import_failure_aborts_startup(monkeypatch, caplog):
    def broken_import(name: str):
        raise ImportError("private-import-error")

    monkeypatch.setattr(sentry.importlib, "import_module", broken_import)
    monkeypatch.setenv("SENTRY_DSN", "https://private-key@example.invalid/1")

    with pytest.raises(RuntimeError, match="Sentry SDK initialization failed") as caught:
        sentry.initialize_sentry_if_configured()

    assert "private-" not in str(caught.value) + caplog.text
    assert caught.value.__context__ is None
    assert not sentry._INITIALIZED


def test_initialize_sentry_allows_http_only_with_explicit_flag(monkeypatch):
    calls = {}

    class FakeSentrySdk:
        def init(self, **kwargs):
            calls["dsn"] = kwargs["dsn"]

        def set_tag(self, key, value):
            calls.setdefault("tags", {})[key] = value

    class FakeIntegration:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    fake_modules = {
        "sentry_sdk": FakeSentrySdk(),
        "sentry_sdk.integrations.fastapi": SimpleNamespace(FastApiIntegration=FakeIntegration),
        "sentry_sdk.integrations.logging": SimpleNamespace(LoggingIntegration=FakeIntegration),
        "sentry_sdk.integrations.starlette": SimpleNamespace(StarletteIntegration=FakeIntegration),
    }
    monkeypatch.setattr(sentry.importlib, "import_module", lambda name: fake_modules[name])
    monkeypatch.setenv("SENTRY_DSN", "http://public@example.invalid/1")
    monkeypatch.setenv("SENTRY_ALLOW_INSECURE_DSN", "true")

    assert sentry.initialize_sentry_if_configured() is True
    assert calls["dsn"] == "http://public@example.invalid/1"


def test_sanitized_http_exception_emits_one_real_sentry_event_with_framework_integrations():
    """Regression test for duplicate handled-HTTPException events from Starlette."""

    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import logging

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        from src.lib.http_errors import raise_sanitized_http_exception
        from src.lib.observability import sentry

        events = []

        def transport(event):
            events.append(event)

        sentry_sdk.init(
            dsn="http://public@example.invalid/1",
            transport=transport,
            include_local_variables=False,
            send_default_pii=False,
            before_send=sentry.before_send,
            integrations=[
                StarletteIntegration(failed_request_status_codes=set()),
                FastApiIntegration(failed_request_status_codes=set()),
                LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
            ],
            default_integrations=True,
        )

        app = FastAPI()

        @app.get("/sanitized")
        def sanitized():
            try:
                raise RuntimeError("synthetic sanitized failure")
            except Exception as exc:
                raise_sanitized_http_exception(
                    logging.getLogger("test.api"),
                    status_code=500,
                    detail="safe detail",
                    log_message="safe log",
                    exc=exc,
                )

        response = TestClient(app, raise_server_exceptions=False).get("/sanitized")
        if response.status_code != 500:
            raise AssertionError(f"unexpected status {response.status_code}")
        if len(events) != 1:
            raise AssertionError(f"expected one Sentry event, got {len(events)}")
        values = events[0].get("exception", {}).get("values", [])
        exception_types = [value.get("type") for value in values]
        if exception_types != ["RuntimeError"]:
            raise AssertionError(f"unexpected exception chain {exception_types!r}")
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_pdf_conversion_timeouts_have_one_capture_owner_with_logging_enabled():
    script = textwrap.dedent('''
        import asyncio
        import logging
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration
        from src.lib.observability import sentry
        from src.lib.pdf_jobs import upload_execution_service as module

        events = []
        sentry_sdk.init(dsn="http://public@example.invalid/1", transport=events.append,
            before_send=sentry.before_send, include_local_variables=False,
            integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.ERROR)],
            default_integrations=False)
        service = module.UploadExecutionService(pipeline_tracker=SimpleNamespace())
        service._execute_provider_conversion_unbounded = AsyncMock(side_effect=asyncio.TimeoutError())
        service._sync_provider_conversion_sql_failure = AsyncMock()
        service._mark_failed_and_sync_tracker = AsyncMock()
        module.pdf_job_service.get_job_by_id = lambda **_kwargs: None
        request = SimpleNamespace(document_id="private-doc", user_id="private-user", job_id="private-job")
        async def run():
            await service.execute_provider_conversion(request)
            await service.execute_provider_conversion(request)
        # Let attribution and index reconciliation succeed so only conversion timeouts fail.
        with (
            patch("src.models.sql.database.SessionLocal") as session_factory,
            patch.object(module, "update_document_status_detailed", return_value={"success": True}),
        ):
            db = session_factory.return_value.__enter__.return_value
            db.query.return_value.join.return_value.filter.return_value.one_or_none.return_value = None
            asyncio.run(run())
        sentry_sdk.flush(timeout=1)
        assert len(events) == 2, [(e.get("tags"), e.get("logentry")) for e in events]
        assert all(e["tags"]["failure_stage"] == "timeout" for e in events)
        assert all(e["tags"]["alert_type"] == "background_task_failure" for e in events)
        assert all(e["tags"]["ai_curation.document.id_hash"] == sentry.hash_sentry_identifier("private-doc") for e in events)
        assert all("document_id" not in e["tags"] for e in events)
        assert "private-doc" not in repr(events)
        assert "private-user" not in repr(events)
        assert "private-job" not in repr(events)
        assert any(b.get("category") == module.__name__ for b in events[0].get("breadcrumbs", {}).get("values", []))
    ''')
    completed = subprocess.run([sys.executable, "-c", script], text=True, capture_output=True)
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_real_sentry_logging_integration_promotes_redacted_error_with_safe_grouping():
    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import logging

        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration

        from src.lib.observability import sentry

        events = []
        fake_secret = "sk-" + "abcdefghijklmnopqrstuvwxyz"

        sentry_sdk.init(
            dsn="http://public@example.invalid/1",
            transport=events.append,
            include_local_variables=False,
            send_default_pii=False,
            before_send=sentry.before_send,
            integrations=[
                LoggingIntegration(level=logging.INFO, event_level=logging.ERROR),
            ],
            default_integrations=True,
        )

        logging.getLogger("src.api.synthetic").error(
            "curator content must not survive %s",
            fake_secret,
        )
        sentry_sdk.flush(timeout=1)

        if len(events) != 1:
            raise AssertionError(f"expected one promoted log event, got {len(events)}")
        event = events[0]
        title = event.get("logentry", {}).get("message", "")
        if not title.startswith("ERROR log from src.api.synthetic at "):
            raise AssertionError(f"unexpected logentry {event.get('logentry')!r}")
        if event.get("tags", {}).get("log.logger_name") != "src.api.synthetic":
            raise AssertionError(f"missing safe logger tag: {event.get('tags')!r}")
        context = event.get("contexts", {}).get("log_event", {})
        if context.get("level_name") != "ERROR":
            raise AssertionError(f"missing safe log context: {context!r}")
        if event.get("fingerprint", [None])[0] != "ai-curation-log-v1":
            raise AssertionError(f"missing safe fingerprint: {event.get('fingerprint')!r}")
        if fake_secret in repr(event) or "curator content" in repr(event):
            raise AssertionError("raw promoted log content survived redaction")
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_real_sentry_request_url_preserves_trace_id_path_parameter_without_query_string():
    """Regression test for private operational IDs staying useful without query secrets."""

    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import logging

        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.logging import LoggingIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        from src.lib.http_errors import raise_sanitized_http_exception
        from src.lib.observability import sentry

        events = []
        trace_id = "01784cd8-7512-4830-b5f5-a427502ab923"

        def transport(event):
            events.append(event)

        sentry_sdk.init(
            dsn="http://public@example.invalid/1",
            transport=transport,
            include_local_variables=False,
            send_default_pii=False,
            before_send=sentry.before_send,
            integrations=[
                StarletteIntegration(failed_request_status_codes=set()),
                FastApiIntegration(failed_request_status_codes=set()),
                LoggingIntegration(level=logging.INFO, event_level=None),
            ],
            default_integrations=True,
        )

        app = FastAPI()

        @app.get("/api/agent-studio/trace/{trace_id}/context")
        def trace_context(trace_id: str):
            try:
                raise RuntimeError("synthetic trace context failure")
            except Exception as exc:
                raise_sanitized_http_exception(
                    logging.getLogger("test.agent_studio.trace_context"),
                    status_code=500,
                    detail="safe detail",
                    log_message="safe log",
                    exc=exc,
                )

        response = TestClient(app, raise_server_exceptions=False).get(
            f"/api/agent-studio/trace/{trace_id}/context"
        )
        if response.status_code != 500:
            raise AssertionError(f"unexpected status {response.status_code}")
        if len(events) != 1:
            raise AssertionError(f"expected one Sentry event, got {len(events)}")
        url = events[0].get("request", {}).get("url")
        expected = f"http://testserver/api/agent-studio/trace/{trace_id}/context"
        if url != expected:
            raise AssertionError(f"unexpected sanitized url {url!r}")
        if trace_id not in repr(events[0]):
            raise AssertionError("raw trace id was removed from Sentry event")
        if "token=secret" in repr(events[0]):
            raise AssertionError("query secret survived in Sentry event")
        """
    )

    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
    )

    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_real_sentry_fastapi_integration_does_not_parse_multipart_upload_before_preflight():
    """Real initialize_sentry_if_configured() must not invoke request.form() on upload rejections."""

    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import os
        from types import SimpleNamespace
        from uuid import uuid4

        from fastapi import FastAPI, HTTPException
        from fastapi.testclient import TestClient
        import sentry_sdk
        from sentry_sdk.integrations.fastapi import FastApiIntegration
        from sentry_sdk.integrations.starlette import StarletteIntegration

        from src.api import documents as documents_api
        from src.lib.document_files import supplement_upload as upload_mod
        from src.lib.observability import sentry

        events = []
        real_init = sentry_sdk.init

        def _init_with_memory_transport(**kwargs):
            return real_init(**kwargs, transport=events.append)

        sentry_sdk.init = _init_with_memory_transport
        os.environ["SENTRY_DSN"] = "http://public@example.invalid/1"
        os.environ["SENTRY_ALLOW_INSECURE_DSN"] = "true"

        initialized = sentry.initialize_sentry_if_configured()
        if initialized is not True:
            raise AssertionError(f"expected Sentry initialization, got {initialized!r}")
        client_obj = sentry_sdk.get_client()
        if client_obj.get_integration(FastApiIntegration) is None:
            raise AssertionError("FastApiIntegration was not enabled")
        if client_obj.get_integration(StarletteIntegration) is None:
            raise AssertionError("StarletteIntegration was not enabled")
        if client_obj.options["max_request_body_size"] != "never":
            raise AssertionError(
                f"unexpected max_request_body_size: {client_obj.options['max_request_body_size']!r}"
            )

        app = FastAPI()
        app.include_router(documents_api.router, prefix="/api")

        async def _provision(_principal):
            return SimpleNamespace(id=7, auth_sub="user-sub-7")

        documents_api.provision_user_async = _provision
        app.dependency_overrides[documents_api.get_auth_dependency().dependency] = lambda: {
            "sub": "user-sub-7",
            "email": "curator@example.org",
        }

        form_calls = []
        body_calls = []

        async def _fail_if_form_parsed(self, **_kwargs):
            form_calls.append(True)
            raise AssertionError("request.form() must not be called by Sentry or preflight")

        async def _fail_if_body_read(self):
            body_calls.append(True)
            raise AssertionError("request.body() must not be called by Sentry or preflight")

        documents_api.Request.form = _fail_if_form_parsed
        documents_api.Request.body = _fail_if_body_read

        client = TestClient(app)
        doc_id = uuid4()
        payload = {"file": ("Table_S1.csv", b"col_a,col_b\\n1,2\\n", "text/csv")}

        def _not_found(*_args, **_kwargs):
            raise HTTPException(status_code=404, detail="Document not found")

        upload_mod._load_paper_upload_snapshot = _not_found
        resp_404 = client.post(
            f"/api/weaviate/documents/{doc_id}/files/upload",
            files=payload,
        )
        if resp_404.status_code != 404:
            raise AssertionError(f"expected 404, got {resp_404.status_code}: {resp_404.text}")
        if form_calls or body_calls:
            raise AssertionError(
                f"unexpected body parsing on 404: form={form_calls!r}, body={body_calls!r}"
            )

        upload_mod._load_paper_upload_snapshot = lambda *_a, **_kw: upload_mod._PaperUploadSnapshot(
            status="processing",
            filename="paper.pdf",
            live_file_count=1,
            ready_text_bytes=100,
            reference_curie=None,
            reference_source=None,
            reference_provider=None,
            live_provider_file_ids=frozenset(),
            removed_provider_file_ids=frozenset(),
            has_active_job=False,
        )
        resp_409 = client.post(
            f"/api/weaviate/documents/{doc_id}/files/upload",
            files=payload,
        )
        if resp_409.status_code != 409:
            raise AssertionError(f"expected 409, got {resp_409.status_code}: {resp_409.text}")
        if resp_409.json()["detail"]["code"] != "paper_not_completed":
            raise AssertionError(f"unexpected 409 payload: {resp_409.json()!r}")
        if form_calls or body_calls:
            raise AssertionError(
                f"unexpected body parsing on 409: form={form_calls!r}, body={body_calls!r}"
            )
        """
    )

    child_env = os.environ.copy()
    child_env.pop("PYTHONOPTIMIZE", None)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
        timeout=60,
        env=child_env,
    )

    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_reset_sentry_sdk_state_closes_active_client_and_clears_scope_processors():
    """Shared test isolation closes active clients, restores NonRecordingClient, and strips processors."""

    sentry_sdk = pytest.importorskip("sentry_sdk")
    from sentry_sdk.client import NonRecordingClient
    from tests.conftest import _reset_sentry_sdk_state

    events: list[dict] = []
    sentry_sdk.init(
        dsn="http://public@example.invalid/1",
        transport=events.append,
        default_integrations=False,
        include_local_variables=False,
    )
    active_client = sentry_sdk.get_client()
    assert active_client.is_active() is True

    close_timeouts: list[float | None] = []
    real_close = active_client.close

    def _spy_close(timeout=None, callback=None):
        close_timeouts.append(timeout)
        return real_close(timeout=timeout, callback=callback)

    active_client.close = _spy_close  # type: ignore[method-assign]

    def _marker_processor(event, _hint):
        return event

    sentry_sdk.get_global_scope().add_event_processor(_marker_processor)
    sentry_sdk.get_isolation_scope().add_event_processor(_marker_processor)
    sentry._INITIALIZED = True

    _reset_sentry_sdk_state()

    assert close_timeouts == [0]
    reset_client = sentry_sdk.get_client()
    assert isinstance(reset_client, NonRecordingClient)
    assert reset_client.is_active() is False
    assert sentry_sdk.get_global_scope()._event_processors == []
    assert sentry_sdk.get_isolation_scope()._event_processors == []
    assert sentry._INITIALIZED is False


@pytest.mark.parametrize(
    "raw_value",
    ["off", "false", "none", "not-a-rate", "nan", "inf", "-inf", "-1", "-0.01", "1.01", "4"],
)
def test_get_sentry_settings_invalid_sample_rates_fall_back_to_disabled(
    monkeypatch,
    caplog,
    raw_value,
):
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", raw_value)
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", raw_value)

    with caplog.at_level(logging.WARNING, logger=sentry.__name__):
        settings = sentry.get_sentry_settings()

    assert settings.traces_sample_rate is None
    assert settings.profiles_sample_rate is None
    assert "Invalid sample rate for SENTRY_TRACES_SAMPLE_RATE; leaving disabled" in caplog.text
    assert "Invalid sample rate for SENTRY_PROFILES_SAMPLE_RATE; leaving disabled" in caplog.text
    if raw_value == "not-a-rate":
        assert raw_value not in caplog.text


@pytest.mark.parametrize("raw_value,expected", [("0", 0.0), ("0.0", 0.0), ("1", 1.0), ("1.0", 1.0)])
def test_get_sentry_settings_accepts_sample_rate_boundaries(monkeypatch, raw_value, expected):
    monkeypatch.setenv("SENTRY_TRACES_SAMPLE_RATE", raw_value)
    monkeypatch.setenv("SENTRY_PROFILES_SAMPLE_RATE", raw_value)

    settings = sentry.get_sentry_settings()

    assert settings.traces_sample_rate == expected
    assert settings.profiles_sample_rate == expected


def test_hash_sentry_identifier_accepts_uuid():
    raw_uuid = uuid4()
    assert sentry.hash_sentry_identifier(raw_uuid) == sentry.hash_sentry_identifier(str(raw_uuid))
    assert sentry.hash_sentry_identifier(raw_uuid).startswith("sha256:")


def test_disabled_manual_ai_wrappers_skip_preview_scrubbing_and_keep_langfuse_independent(
    monkeypatch,
):
    from src.lib.openai_agents import langfuse_client

    def _forbid_preview_scrub(*_args, **_kwargs):
        raise AssertionError("AI preview scrubbing must not run when AI monitoring is disabled")

    def _forbid_sentry_import(_name: str):
        raise AssertionError("sentry_sdk must not be imported by disabled manual AI wrappers")

    monkeypatch.setattr(sentry, "_scrub_ai_content", _forbid_preview_scrub)
    monkeypatch.setattr(sentry.importlib, "import_module", _forbid_sentry_import)

    large_preview = {"prompt": "x" * 50000, "messages": ["y" * 50000]}
    with sentry.gen_ai_workflow_transaction(
        name="/api/chat/stream",
        workflow="assistant_chat_stream",
        conversation_id="session-disabled",
        document_id="doc-disabled",
        input_preview=large_preview,
    ) as tx:
        assert tx is None
        sentry.set_redacted_ai_span_data(tx, "ai_curation.agent.output", large_preview)
        with sentry.gen_ai_conversation_scope("session-disabled"):
            with sentry.gen_ai_invoke_agent_span(
                agent_name="Supervisor Agent",
                model="gpt-6.1-sol",
                conversation_id="session-disabled",
                input_preview=large_preview,
                output_preview=large_preview,
            ) as span:
                assert span is None
                sentry.set_redacted_ai_span_data(span, "ai_curation.agent.output", large_preview)

    # Langfuse client initialization and Agents SDK tracing remain independent of errors-only Sentry.
    fake_client = Mock()
    fake_client.auth_check.return_value = True
    instrument_calls: list[dict] = []

    class FakeInstrumentor:
        def instrument(self, **kwargs):
            instrument_calls.append(kwargs)

    from src.lib.observability import cost_tracing

    cost_calls: list[bool] = []
    monkeypatch.setattr(langfuse_client, "LANGFUSE_HOST", "http://langfuse:3000")
    monkeypatch.setattr(langfuse_client, "LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setattr(langfuse_client, "LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setattr(langfuse_client, "_langfuse_client", None)
    monkeypatch.setattr(langfuse_client, "_openai_agents_instrumented", False)
    monkeypatch.setattr(
        cost_tracing,
        "install_cost_tracing",
        lambda: cost_calls.append(True),
    )
    monkeypatch.setitem(
        sys.modules,
        "langfuse",
        SimpleNamespace(Langfuse=lambda **_kw: fake_client),
    )
    monkeypatch.setitem(
        sys.modules,
        "openinference.instrumentation.openai_agents",
        SimpleNamespace(OpenAIAgentsInstrumentor=FakeInstrumentor),
    )

    with patch.dict(os.environ, {}, clear=False):
        client = langfuse_client.initialize_langfuse()
    assert client is fake_client
    assert langfuse_client.is_openai_agents_tracing_enabled() is True
    assert instrument_calls == [{"exclusive_processor": True}]
    assert cost_calls == [True]


def test_set_sentry_transaction_identifiers_scopes_tags_to_owned_scope_and_never_leaks_on_worker_thread():
    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import json
        import os
        import threading
        from uuid import UUID

        import sentry_sdk
        from sentry_sdk.transport import Transport
        from src.lib.observability import sentry
        from src.lib.observability.runtime import report_runtime_exception

        for key in list(os.environ):
            if key.startswith("SENTRY_"):
                os.environ.pop(key, None)

        class CaptureTransport(Transport):
            def __init__(self, options=None):
                super().__init__(options)
                self.events = []
                self.transactions = []

            def capture_envelope(self, envelope):
                for item in envelope.items:
                    item_type = item.headers.get("type")
                    if item_type == "event":
                        self.events.append(json.loads(item.get_bytes().decode("utf-8")))
                    elif item_type == "transaction":
                        self.transactions.append(json.loads(item.get_bytes().decode("utf-8")))

        transport = CaptureTransport()
        orig_init = sentry_sdk.init
        sentry_sdk.init = lambda **kw: orig_init(**kw, transport=transport)
        os.environ["SENTRY_DSN"] = "http://public@example.invalid/1"
        os.environ["SENTRY_ALLOW_INSECURE_DSN"] = "true"
        try:
            assert sentry.initialize_sentry_if_configured() is True
        finally:
            sentry_sdk.init = orig_init

        # Top-level call outside an owned scope must not pollute root isolation scope.
        root_iso = sentry_sdk.get_isolation_scope()
        sentry.set_sentry_transaction_identifiers(
            session_id="root-session-must-not-leak",
            trace_id="root-trace-must-not-leak",
        )
        assert "ai_curation.chat.session_id_hash" not in root_iso._tags
        assert "ai_curation.trace.id_hash" not in root_iso._tags

        # Long-lived worker thread: unowned calls must not leak, and sequential
        # sentry_correlation_scope() blocks must isolate tags cleanly.
        worker_errors = []
        flow_uuid = UUID("11111111-2222-3333-4444-555555555555")
        doc_uuid = UUID("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")

        def worker():
            try:
                sentry.set_sentry_transaction_identifiers(
                    session_id="unowned-worker-session",
                )
                report_runtime_exception(
                    RuntimeError("worker unowned event"),
                    component="worker",
                    operation="unowned_op",
                )
                with sentry.sentry_correlation_scope(
                    session_id="worker-op-1",
                    document_id=doc_uuid,
                    flow_id=flow_uuid,
                ):
                    sentry.set_sentry_transaction_identifiers(trace_id="worker-trace-1")
                    report_runtime_exception(
                        RuntimeError("worker op 1 error"),
                        component="worker",
                        operation="op_1",
                    )
                report_runtime_exception(
                    RuntimeError("worker op 2 unrelated error"),
                    component="worker",
                    operation="op_2",
                )
            except BaseException as exc:
                worker_errors.append(exc)

        thread = threading.Thread(target=worker)
        thread.start()
        thread.join(timeout=10)
        assert not worker_errors, repr(worker_errors)
        sentry_sdk.flush(timeout=1)

        # Child threads (threading.Thread and asyncio.to_thread) spawned during an
        # HTTP request must NOT mutate the parent request's scope or shared transaction.
        import asyncio
        from fastapi import FastAPI
        from fastapi.testclient import TestClient

        req_thread_errors = []
        app = FastAPI()
        app.add_middleware(sentry.SentryCorrelationScopeMiddleware)

        @app.get("/spawn-thread")
        async def spawn_thread():
            sentry.set_sentry_transaction_identifiers(session_id="http-parent-session")

            def child_worker():
                try:
                    sentry.set_sentry_transaction_identifiers(
                        session_id="child-unscoped-session",
                        trace_id="child-unscoped-trace",
                    )
                    report_runtime_exception(
                        RuntimeError("child thread unrelated error"),
                        component="worker",
                        operation="child_unscoped",
                    )
                except BaseException as exc:
                    req_thread_errors.append(exc)

            child = threading.Thread(target=child_worker)
            child.start()
            child.join(timeout=10)
            await asyncio.to_thread(
                sentry.set_sentry_transaction_identifiers,
                document_id="to-thread-doc-must-not-leak",
            )
            report_runtime_exception(
                RuntimeError("parent request error after child threads"),
                component="api",
                operation="parent_after_threads",
            )
            return {"ok": True}

        assert TestClient(app).get("/spawn-thread").status_code == 200
        assert not req_thread_errors, repr(req_thread_errors)

        # ExecutableRunManager owns the producer correlation scope so escaping
        # producer failures retain trace/flow/document tags on producer_failed.
        from src.lib.executable_runs import ExecutableRunManager

        async def _run_failing_producer():
            manager = ExecutableRunManager()

            async def failing_stream():
                sentry.set_sentry_transaction_identifiers(
                    session_id="producer-session-1",
                    document_id=doc_uuid,
                    flow_id=flow_uuid,
                    flow_run_id="producer-flow-run-1",
                    trace_id="producer-trace-1",
                )
                yield "data: started\\n\\n"
                raise RuntimeError("producer exploded after setting trace")

            run, _ = await manager.get_or_start_stream(
                run_id="curation_flow_run:producer-session-1:turn-1",
                kind="curation_flow_run",
                owner_user_id="user-1",
                session_id="producer-session-1",
                turn_id="turn-1",
                flow_run_id="producer-flow-run-1",
                stream_factory=failing_stream,
            )
            async for _event in manager.observe(run):
                pass

        asyncio.run(_run_failing_producer())
        sentry_sdk.flush(timeout=1)

        assert len(transport.events) == 6, len(transport.events)
        unowned_tags = transport.events[0].get("tags", {})
        assert "ai_curation.chat.session_id_hash" not in unowned_tags

        op1_tags = transport.events[1].get("tags", {})
        assert op1_tags.get("ai_curation.chat.session_id_hash") == sentry.hash_sentry_identifier("worker-op-1")
        assert op1_tags.get("ai_curation.document.id_hash") == sentry.hash_sentry_identifier(str(doc_uuid))
        assert op1_tags.get("ai_curation.flow.id_hash") == sentry.hash_sentry_identifier(str(flow_uuid))
        assert op1_tags.get("ai_curation.trace.id_hash") == sentry.hash_sentry_identifier("worker-trace-1")

        op2_tags = transport.events[2].get("tags", {})
        for leaked_key in (
            "ai_curation.chat.session_id_hash",
            "ai_curation.document.id_hash",
            "ai_curation.flow.id_hash",
            "ai_curation.trace.id_hash",
        ):
            assert leaked_key not in op2_tags, f"{leaked_key} leaked into op 2 on same worker thread"

        child_tags = transport.events[3].get("tags", {})
        assert child_tags.get("ai_curation.chat.session_id_hash") != sentry.hash_sentry_identifier(
            "child-unscoped-session"
        ), f"unscoped child thread write leaked onto thread scope: {child_tags!r}"

        parent_tags = transport.events[4].get("tags", {})
        assert parent_tags.get("ai_curation.chat.session_id_hash") == sentry.hash_sentry_identifier(
            "http-parent-session"
        )
        assert "ai_curation.document.id_hash" not in parent_tags, (
            f"asyncio.to_thread write mutated parent request scope: {parent_tags!r}"
        )
        assert "ai_curation.trace.id_hash" not in parent_tags

        producer_tags = transport.events[5].get("tags", {})
        assert producer_tags.get("operation") == "producer_failed"
        assert producer_tags.get("ai_curation.chat.session_id_hash") == sentry.hash_sentry_identifier("producer-session-1")
        assert producer_tags.get("ai_curation.document.id_hash") == sentry.hash_sentry_identifier(str(doc_uuid))
        assert producer_tags.get("ai_curation.flow.id_hash") == sentry.hash_sentry_identifier(str(flow_uuid))
        assert producer_tags.get("ai_curation.flow.run_id_hash") == sentry.hash_sentry_identifier("producer-flow-run-1")
        assert producer_tags.get("ai_curation.trace.id_hash") == sentry.hash_sentry_identifier("producer-trace-1")

        sentry_sdk.get_client().close(timeout=0)

        # Also verify sampled-transaction case: neither threading.Thread nor asyncio.to_thread
        # mutates the parent request's shared transaction tags.
        sentry._reset_sentry_for_tests()
        sampled_transport = CaptureTransport()
        os.environ["SENTRY_TRACES_SAMPLE_RATE"] = "1.0"
        orig_init = sentry_sdk.init
        sentry_sdk.init = lambda **kw: orig_init(**kw, transport=sampled_transport)
        try:
            assert sentry.initialize_sentry_if_configured() is True
        finally:
            sentry_sdk.init = orig_init

        assert TestClient(app).get("/spawn-thread").status_code == 200
        sentry_sdk.flush(timeout=1)
        assert len(sampled_transport.transactions) == 1
        tx_tags = sampled_transport.transactions[0].get("tags", {})
        assert tx_tags.get("ai_curation.chat.session_id_hash") == sentry.hash_sentry_identifier(
            "http-parent-session"
        )
        assert "ai_curation.trace.id_hash" not in tx_tags, (
            f"child thread mutated parent transaction: {tx_tags!r}"
        )
        assert "ai_curation.document.id_hash" not in tx_tags, (
            f"to_thread mutated parent transaction: {tx_tags!r}"
        )
        sentry_sdk.get_client().close(timeout=0)
        """
    )

    child_env = os.environ.copy()
    child_env.pop("PYTHONOPTIMIZE", None)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
        timeout=60,
        env=child_env,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout


def test_errors_only_runtime_suppresses_transactions_spans_and_profiles_even_with_incoming_sampled_headers():
    """Verify errors-only Sentry emits zero transactions/spans/profiles while retaining correlated errors."""

    pytest.importorskip("sentry_sdk")
    script = textwrap.dedent(
        """
        import json
        import logging
        import os
        from uuid import UUID

        from fastapi import FastAPI
        from fastapi.responses import StreamingResponse
        from fastapi.testclient import TestClient
        import sentry_sdk
        from sentry_sdk.transport import Transport

        from src.lib.http_errors import raise_sanitized_http_exception
        from src.lib.observability import sentry
        from src.lib.observability.runtime import report_runtime_exception

        class EnvelopeCaptureTransport(Transport):
            def __init__(self, options=None):
                super().__init__(options)
                self.items = []

            def capture_envelope(self, envelope):
                for item in envelope.items:
                    item_type = item.headers.get("type")
                    raw = item.get_bytes().decode("utf-8", errors="replace")
                    payload = json.loads(raw) if item_type in {"event", "transaction"} else raw
                    self.items.append((item_type, payload))

        sampled_headers = {
            "sentry-trace": "12345678901234567890123456789012-1234567890123456-1",
            "baggage": (
                "sentry-trace_id=12345678901234567890123456789012,"
                "sentry-public_key=public,sentry-sample_rate=1.0,sentry-sampled=true"
            ),
        }
        fake_secret = "sk-" + "errorsonlysecret0123456789"
        doc_uuid = UUID("12345678-1234-5678-1234-567812345678")
        flow_uuid = UUID("87654321-4321-8765-4321-876543218765")

        def _init_with_env(extra_env):
            sentry._reset_sentry_for_tests()
            for key in list(os.environ):
                if key.startswith("SENTRY_"):
                    os.environ.pop(key, None)
            os.environ["SENTRY_DSN"] = "http://public@example.invalid/1"
            os.environ["SENTRY_ALLOW_INSECURE_DSN"] = "true"
            os.environ["SENTRY_ENVIRONMENT"] = "production"
            os.environ["SENTRY_RELEASE"] = "errors-only-sha"
            os.environ["SENTRY_LOG_EVENT_LEVEL"] = "ERROR"
            os.environ["SENTRY_AI_AGENTS_MONITORING_ENABLED"] = "false"
            os.environ["SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED"] = "false"
            os.environ["SENTRY_OPENAI_INTEGRATION_ENABLED"] = "false"
            os.environ["SENTRY_GEN_AI_STREAM_SPANS_ENABLED"] = "false"
            for key, value in extra_env.items():
                os.environ[key] = value
            transport = EnvelopeCaptureTransport()
            orig_init = sentry_sdk.init
            sentry_sdk.init = lambda **kw: orig_init(**kw, transport=transport)
            try:
                assert sentry.initialize_sentry_if_configured() is True
            finally:
                sentry_sdk.init = orig_init
            return transport

        def _build_app():
            app = FastAPI()
            app.add_middleware(sentry.SentryCorrelationScopeMiddleware)

            @app.get("/ok")
            def ok():
                with sentry.pdf_processing_stage_span(stage="parse", document_id="raw-doc-ok"):
                    return {"ok": True}

            @app.get("/stream-failures")
            async def stream_failures():
                async def generate():
                    sentry.set_sentry_transaction_identifiers(
                        session_id="raw-session-123",
                        document_id=doc_uuid,
                        flow_id=flow_uuid,
                        flow_run_id="raw-flow-run-101",
                    )
                    with sentry.gen_ai_workflow_transaction(
                        name="/api/chat/stream",
                        workflow="assistant_chat_stream",
                        conversation_id="raw-session-123",
                        document_id=str(doc_uuid),
                    ) as tx:
                        assert tx is None
                        sentry.set_sentry_transaction_identifiers(trace_id="raw-trace-999")
                        with sentry.gen_ai_conversation_scope("raw-session-123"):
                            with sentry.gen_ai_invoke_agent_span(
                                agent_name="Supervisor",
                                model="gpt-6.1-sol",
                                conversation_id="raw-session-123",
                            ) as span:
                                assert span is None
                        report_runtime_exception(
                            RuntimeError(f"caught stream error {fake_secret}"),
                            component="chat_stream",
                            operation="synthetic_caught",
                        )
                        logging.getLogger("src.api.synthetic_stream").error(
                            "promoted error log %s",
                            fake_secret,
                        )
                        yield "data: ok\\n\\n"
                        raise RuntimeError(f"unhandled stream error {fake_secret}")

                return StreamingResponse(generate(), media_type="text/event-stream")

            @app.get("/sanitized-500")
            def sanitized_500():
                try:
                    raise RuntimeError(f"handled 500 error {fake_secret}")
                except Exception as exc:
                    raise_sanitized_http_exception(
                        logging.getLogger("src.api.synthetic_http"),
                        status_code=500,
                        detail="safe detail",
                        log_message="safe log",
                        exc=exc,
                    )

            @app.get("/next-request-error")
            def next_request_error():
                report_runtime_exception(
                    RuntimeError("isolated next request failure"),
                    component="api",
                    operation="next_request",
                )
                return {"ok": True}

            @app.get("/rollback-ai-span")
            def rollback_ai_span():
                with sentry.gen_ai_invoke_agent_span(
                    agent_name="Supervisor",
                    model="gpt-6.1-sol",
                    conversation_id="raw-session-rollback",
                ):
                    return {"ok": True}

            return app

        # Case A: Errors-only mode (blank SENTRY_TRACES_SAMPLE_RATE and SENTRY_PROFILES_SAMPLE_RATE).
        transport = _init_with_env({})
        client = TestClient(_build_app(), raise_server_exceptions=False)
        assert client.get("/ok").status_code == 200
        assert client.get("/ok", headers=sampled_headers).status_code == 200
        client.get("/stream-failures", headers=sampled_headers)
        assert client.get("/sanitized-500", headers=sampled_headers).status_code == 500
        assert client.get("/next-request-error").status_code == 200
        sentry_sdk.flush(timeout=1)

        forbidden_types = {"transaction", "span", "profile", "profile_chunk"}
        observed_types = [item_type for item_type, _ in transport.items]
        assert not (forbidden_types & set(observed_types)), f"unexpected telemetry types: {observed_types!r}"

        error_events = [payload for item_type, payload in transport.items if item_type == "event"]
        assert len(error_events) == 5, f"expected 5 error events without duplicates, got {len(error_events)}"

        expected_corr = {
            "ai_curation.chat.session_id_hash": sentry.hash_sentry_identifier("raw-session-123"),
            "ai_curation.document.id_hash": sentry.hash_sentry_identifier(str(doc_uuid)),
            "ai_curation.flow.id_hash": sentry.hash_sentry_identifier(str(flow_uuid)),
            "ai_curation.flow.run_id_hash": sentry.hash_sentry_identifier("raw-flow-run-101"),
            "ai_curation.trace.id_hash": sentry.hash_sentry_identifier("raw-trace-999"),
        }
        for event in error_events:
            assert event.get("release") == "errors-only-sha"
            assert event.get("environment") == "production"
            serialized = json.dumps(event)
            assert fake_secret not in serialized
            for raw_id in ("raw-session-123", str(doc_uuid), str(flow_uuid), "raw-flow-run-101", "raw-trace-999"):
                assert raw_id not in serialized

        stream_events = error_events[:3]
        for event in stream_events:
            tags = event.get("tags", {})
            for key, expected_hash in expected_corr.items():
                assert tags.get(key) == expected_hash, f"missing correlation tag {key} on {tags!r}"

        next_req_tags = error_events[4].get("tags", {})
        for key in expected_corr:
            assert key not in next_req_tags, f"correlation tag {key} leaked into subsequent request"

        sentry_sdk.get_client().close(timeout=0)

        # Case B: Non-vacuous contrast check — traces_sample_rate=0 continues incoming sampled traces.
        zero_transport = _init_with_env({"SENTRY_TRACES_SAMPLE_RATE": "0"})
        zero_client = TestClient(_build_app(), raise_server_exceptions=False)
        assert zero_client.get("/ok", headers=sampled_headers).status_code == 200
        sentry_sdk.flush(timeout=1)
        zero_types = [item_type for item_type, _ in zero_transport.items]
        assert "transaction" in zero_types, (
            f"expected SENTRY_TRACES_SAMPLE_RATE=0 to continue incoming sampled trace, got {zero_types!r}"
        )
        sentry_sdk.get_client().close(timeout=0)

        # Case C: Rollback check — SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false keeps GenAI spans
        # attached to the transaction rather than streaming standalone span items.
        rollback_transport = _init_with_env({
            "SENTRY_TRACES_SAMPLE_RATE": "1.0",
            "SENTRY_AI_AGENTS_MONITORING_ENABLED": "true",
            "SENTRY_GEN_AI_STREAM_SPANS_ENABLED": "false",
        })
        rollback_client = TestClient(_build_app(), raise_server_exceptions=False)
        assert rollback_client.get("/rollback-ai-span").status_code == 200
        sentry_sdk.flush(timeout=1)
        rollback_types = [item_type for item_type, _ in rollback_transport.items]
        assert "transaction" in rollback_types, f"expected rollback transaction, got {rollback_types!r}"
        assert "span" not in rollback_types, f"unexpected standalone streamed span items: {rollback_types!r}"
        rollback_txs = [payload for item_type, payload in rollback_transport.items if item_type == "transaction"]
        assert any(
            span.get("op") == "gen_ai.invoke_agent"
            for tx in rollback_txs
            for span in tx.get("spans", [])
        ), "expected gen_ai.invoke_agent span attached to rollback transaction"
        sentry_sdk.get_client().close(timeout=0)
        """
    )

    child_env = os.environ.copy()
    child_env.pop("PYTHONOPTIMIZE", None)
    completed = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        text=True,
        capture_output=True,
        timeout=60,
        env=child_env,
    )
    assert completed.returncode == 0, completed.stderr + completed.stdout
