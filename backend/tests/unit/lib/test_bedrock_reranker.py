"""Unit tests for the Amazon Bedrock reranker helper."""

import json
import logging
import os
import urllib.error
from typing import Any

import pytest
from botocore.config import Config
from botocore.exceptions import NoCredentialsError, ProfileNotFound
from src.lib import bedrock_reranker


@pytest.fixture(autouse=True)
def isolate_bedrock_cache():
    yield
    bedrock_reranker._bedrock_client.cache_clear()
    bedrock_reranker._bedrock_session.cache_clear()


def test_rerank_chunks_returns_input_when_provider_disabled(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "none")

    chunks = [{"id": "chunk-1", "score": 0.2}]

    assert bedrock_reranker.rerank_chunks("query", chunks) == chunks


def test_rerank_chunks_reports_and_rejects_blank_provider(monkeypatch):
    reported = []
    monkeypatch.setenv("RERANK_PROVIDER", "  ")
    monkeypatch.setattr(
        bedrock_reranker,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", [{"id": "chunk-1", "score": 0.2}])

    assert exc_info.value.provider == ""
    assert exc_info.value.category == "configuration"
    assert len(reported) == 1
    reported_exc, reported_kwargs = reported[0]
    assert reported_exc.provider == ""
    assert reported_exc.category == "configuration"
    assert reported_kwargs["context"] == {
        "provider": "<blank>",
        "failure_category": "configuration",
    }


@pytest.mark.parametrize(
    ("configured_provider", "reported_provider"),
    [("  ", "<blank>"), ("unsupported", "unsupported")],
)
def test_rerank_chunks_rejects_invalid_provider_for_empty_candidates(
    monkeypatch, configured_provider, reported_provider
):
    reported = []
    monkeypatch.setenv("RERANK_PROVIDER", configured_provider)
    monkeypatch.setattr(
        bedrock_reranker,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", [])

    assert exc_info.value.category == "configuration"
    assert reported[0][1]["context"] == {
        "provider": reported_provider,
        "failure_category": "configuration",
    }


def test_rerank_chunks_returns_empty_for_supported_provider(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")

    assert bedrock_reranker.rerank_chunks("query", []) == []


def test_rerank_dispatch_maps_supported_providers_to_implementations():
    assert bedrock_reranker._RERANK_DISPATCH == {
        "gemini_decisions": bedrock_reranker._rerank_chunks_with_gemini_decisions,
        "bedrock_cohere": bedrock_reranker._rerank_chunks_with_bedrock,
        "local_transformers": (
            bedrock_reranker._rerank_chunks_with_local_transformers
        ),
    }


def test_rerank_chunks_rejects_unsupported_provider(monkeypatch):
    chunks = [{"id": "chunk-1", "score": 0.8}]
    monkeypatch.setenv("RERANK_PROVIDER", "unsupported")

    with pytest.raises(
        RuntimeError, match="Unsupported RERANK_PROVIDER=unsupported"
    ):
        bedrock_reranker.rerank_chunks("query", chunks)


def test_rerank_chunks_uses_profile_and_reorders_results(monkeypatch):
    captured = {}

    class _Client:
        def rerank(self, **kwargs):
            captured["kwargs"] = kwargs
            return {
                "results": [
                    {"index": 1, "relevanceScore": 0.91},
                    {"index": 0, "relevanceScore": 0.37},
                ]
            }

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            captured["profile_name"] = profile_name
            captured["region_name"] = region_name

        def client(self, service_name, region_name=None, config=None):
            captured["service_name"] = service_name
            captured["client_region_name"] = region_name
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_PROFILE", "developer")
    monkeypatch.setenv("RERANK_AWS_PROFILE", "ai-curation-rerank-local")
    monkeypatch.setenv("AWS_REGION", "us-east-1")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    ranked = bedrock_reranker.rerank_chunks(
        "gene expression in retina",
        [
            {
                "id": "chunk-1",
                "score": 0.12,
                "metadata": {"section_title": "Methods"},
                "_rerank_text": "Methods section text",
            },
            {
                "id": "chunk-2",
                "score": 0.55,
                "metadata": {"section_title": "Results"},
                "_rerank_text": "Results section text",
            },
        ],
        top_n=2,
    )

    assert [chunk["id"] for chunk in ranked] == ["chunk-2", "chunk-1"]
    assert ranked[0]["score"] == 0.91
    assert ranked[0]["metadata"]["retrieval_score"] == 0.55
    assert ranked[0]["metadata"]["rerank_score"] == 0.91
    assert "_rerank_text" not in ranked[0]
    assert captured["profile_name"] == "ai-curation-rerank-local"
    assert captured["service_name"] == "bedrock-agent-runtime"
    assert (
        captured["kwargs"]["rerankingConfiguration"]["bedrockRerankingConfiguration"][
            "modelConfiguration"
        ]["modelArn"]
        == bedrock_reranker.DEFAULT_BEDROCK_RERANK_MODEL_ARN
    )
    assert (
        captured["kwargs"]["sources"][0]["inlineDocumentSource"]["textDocument"]["text"]
        == "Methods section text"
    )


def test_rerank_aws_env_overrides_are_scoped_to_bedrock_session(monkeypatch):
    sessions = []
    clients = []

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            sessions.append(botocore_session)
            assert profile_name == "ai-curation-rerank-local"
            assert os.environ["AWS_PROFILE"] == "developer"
            assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == "/external/aws/credentials"
            assert os.environ["AWS_CONFIG_FILE"] == "/external/aws/config"

        def client(self, name, region_name, config=None):
            clients.append(name)
            return object()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_PROFILE", "developer")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/external/aws/credentials")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/external/aws/config")
    monkeypatch.setenv("RERANK_AWS_PROFILE", "ai-curation-rerank-local")
    monkeypatch.setenv(
        "RERANK_AWS_SHARED_CREDENTIALS_FILE",
        "/runtime/secrets/aws-rerank/credentials",
    )
    monkeypatch.setenv(
        "RERANK_AWS_CONFIG_FILE",
        "/runtime/secrets/aws-rerank/config",
    )
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is True
    client = bedrock_reranker._bedrock_agent_runtime_client()
    assert bedrock_reranker._bedrock_agent_runtime_client() is client
    assert len(sessions) == 1
    assert clients == ["bedrock-agent-runtime"]
    assert sessions[0].get_config_variable("credentials_file") == "/runtime/secrets/aws-rerank/credentials"
    assert sessions[0].get_config_variable("config_file") == "/runtime/secrets/aws-rerank/config"
    assert os.environ["AWS_PROFILE"] == "developer"
    assert os.environ["AWS_SHARED_CREDENTIALS_FILE"] == "/external/aws/credentials"
    assert os.environ["AWS_CONFIG_FILE"] == "/external/aws/config"


def test_bedrock_client_transport_config_and_cache(monkeypatch):
    class Session:
        def client(self, service_name, *, region_name, config):
            assert service_name == "bedrock-agent-runtime"
            assert isinstance(config, Config)
            return config

    session = Session()
    monkeypatch.setattr(bedrock_reranker, "_configured_bedrock_session", lambda region: session)
    for key in (
        "BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS",
        "BEDROCK_RERANK_READ_TIMEOUT_SECONDS",
        "BEDROCK_RERANK_MAX_ATTEMPTS",
    ):
        monkeypatch.delenv(key, raising=False)

    resolve = bedrock_reranker._bedrock_agent_runtime_client
    config = resolve()
    assert config.tcp_keepalive is True
    assert config.connect_timeout == 5
    assert config.read_timeout == 10
    assert config.retries == {"max_attempts": 3, "mode": "standard"}
    assert resolve() is config

    monkeypatch.setenv("BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS", "2")
    assert resolve().connect_timeout == 2
    monkeypatch.setenv("BEDROCK_RERANK_READ_TIMEOUT_SECONDS", "7")
    assert resolve().read_timeout == 7
    monkeypatch.setenv("BEDROCK_RERANK_MAX_ATTEMPTS", "0")
    overridden = resolve()
    assert overridden.retries == {"max_attempts": 0, "mode": "standard"}
    assert overridden.tcp_keepalive is True
    assert resolve() is overridden


@pytest.mark.parametrize(("key", "value"), [
    ("BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS", "0"),
    ("BEDROCK_RERANK_READ_TIMEOUT_SECONDS", ""),
    ("BEDROCK_RERANK_READ_TIMEOUT_SECONDS", "secret-invalid-value"),
    ("BEDROCK_RERANK_MAX_ATTEMPTS", "-1"),
])
def test_invalid_bedrock_transport_setting_is_a_configuration_error(monkeypatch, key, value):
    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        bedrock_reranker._bedrock_agent_runtime_client()
    healthy, reason = bedrock_reranker.validate_bedrock_reranker_configuration(check_credentials=False)
    assert not healthy
    assert key in reason
    assert "secret-invalid-value" not in reason


def test_bedrock_status_ignores_blank_aws_profile_env(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_PROFILE", "")
    monkeypatch.setenv("AWS_DEFAULT_PROFILE", " ")
    monkeypatch.delenv("RERANK_AWS_PROFILE", raising=False)
    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is True
    assert os.environ["AWS_PROFILE"] == ""
    assert os.environ["AWS_DEFAULT_PROFILE"] == " "


def test_bedrock_status_reports_missing_boto3_dependency(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker, "boto3", None)

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is False
    assert "boto3/botocore are required" in status["reason"]


def test_bedrock_status_reports_missing_profile(monkeypatch):
    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            raise ProfileNotFound(profile=profile_name)

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_PROFILE", "missing-profile")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is False
    assert "missing-profile" in status["reason"]


def test_bedrock_status_reports_missing_credentials(monkeypatch):
    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def get_credentials(self):
            return None

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=True)

    assert status["is_healthy"] is False
    assert "AWS credentials were not found" in status["reason"]


def test_bedrock_status_reports_blank_region(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_REGION", " ")

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is False
    assert status["reason"] == "AWS_REGION must not be blank for Bedrock reranking"


def test_bedrock_status_rejects_blank_provider(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "  ")

    status = bedrock_reranker.get_bedrock_reranker_status(check_credentials=False)

    assert status["is_healthy"] is False
    assert status["reason"] == "Unsupported RERANK_PROVIDER="


def test_effective_rerank_provider_preserves_configured_bedrock_provider(monkeypatch):
    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")

    assert bedrock_reranker.get_effective_rerank_provider() == "bedrock_cohere"


def test_text_for_rerank_uses_full_text_not_content_preview():
    chunk = {
        "content_preview": "Preview stops before the evidence.",
        "text": "Preview stops before the evidence. Later sentence contains the curatable evidence.",
    }

    assert (
        bedrock_reranker._text_for_rerank(chunk)
        == "Preview stops before the evidence. Later sentence contains the curatable evidence."
    )


def test_text_for_rerank_prefers_full_text_over_internal_rerank_text():
    chunk = {
        "_rerank_text": "Preview-like internal text.",
        "text": "Full chunk text with evidence that appears later.",
    }

    assert bedrock_reranker._text_for_rerank(chunk) == (
        "Full chunk text with evidence that appears later."
    )


def test_text_for_rerank_does_not_fall_back_to_content_preview():
    chunk = {"content_preview": "Preview-only text is not enough for reranking."}

    assert bedrock_reranker._text_for_rerank(chunk) == ""


def test_rerank_chunks_raises_when_bedrock_profile_is_missing(monkeypatch):
    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            raise ProfileNotFound(profile=profile_name)

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv("AWS_PROFILE", "missing-profile")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    chunks = [{"id": "chunk-1", "score": 0.8}]

    with pytest.raises(
        RuntimeError,
        match="Bedrock reranker configuration is not ready",
    ):
        bedrock_reranker.rerank_chunks("query", chunks, top_n=1)


def test_rerank_chunks_raises_when_bedrock_credentials_are_missing(
    monkeypatch,
):
    class _Client:
        def rerank(self, **kwargs):
            raise NoCredentialsError()

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    chunks = [{"id": "chunk-1", "score": 0.8}]

    with pytest.raises(
        RuntimeError,
        match="AWS credential/profile resolution failed for Bedrock reranking",
    ):
        bedrock_reranker.rerank_chunks("query", chunks, top_n=1)


def test_rerank_chunks_reports_and_raises_when_bedrock_errors(monkeypatch):
    reported = []

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            raise RuntimeError("bedrock unavailable")

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)
    monkeypatch.setattr(
        bedrock_reranker,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    chunks = [
        {"id": "chunk-1", "score": 0.8},
        {"id": "chunk-2", "score": 0.3},
    ]

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category == "provider_failure"
    assert exc_info.value.provider == "bedrock_cohere"
    assert len(reported) == 1
    reported_exc, reported_kwargs = reported[0]
    assert isinstance(reported_exc, bedrock_reranker.RerankProviderError)
    assert reported_exc.provider == "bedrock_cohere"
    assert reported_exc.category == "provider_failure"
    assert reported_exc.__traceback__ is None
    assert reported_kwargs == {
        "component": "rerank_provider",
        "operation": "rerank_chunks",
        "context": {
            "provider": "bedrock_cohere",
            "failure_category": "provider_failure",
        },
        "level": "error",
    }


def test_rerank_chunks_raises_when_bedrock_returns_no_results(
    monkeypatch,
):
    class _Client:
        def rerank(self, **kwargs):
            return {"results": []}

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    chunks = [
        {"id": "chunk-1", "score": 0.8},
        {"id": "chunk-2", "score": 0.3},
    ]

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category == "empty_response"


def test_rerank_chunks_raises_when_bedrock_returns_incomplete_results(monkeypatch):
    class _Client:
        def rerank(self, **kwargs):
            return {"results": [{"index": 0, "relevanceScore": 0.8}]}

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks(
            "query",
            [{"id": "chunk-1"}, {"id": "chunk-2"}],
            top_n=2,
        )

    assert exc_info.value.category == "incomplete_response"


def test_rerank_chunks_drains_bedrock_paginated_results(monkeypatch):
    calls = []
    from unittest.mock import Mock
    from src.lib.cost_ledger import runtime_writes
    attempts = [Mock(), Mock()]
    reservations = Mock(side_effect=attempts)
    monkeypatch.setattr(runtime_writes, "reserve_runtime_request", reservations)

    class _Client:
        def rerank(self, **kwargs):
            calls.append(kwargs)
            if "nextToken" not in kwargs:
                return {
                    "results": [{"index": 1, "relevanceScore": 0.9}],
                    "nextToken": "page-2",
                }
            return {"results": [{"index": 0, "relevanceScore": 0.4}]}

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    reranked = bedrock_reranker.rerank_chunks(
        "query",
        [{"id": "chunk-1"}, {"id": "chunk-2"}],
        top_n=2,
    )

    assert [chunk["id"] for chunk in reranked] == ["chunk-2", "chunk-1"]
    assert len(calls) == 2
    assert "nextToken" not in calls[0]
    assert calls[1]["nextToken"] == "page-2"
    evidence = [call.args[0] for call in reservations.call_args_list]
    assert len({item["measurement_id"] for item in evidence}) == 2
    assert [item["pagination_request"] for item in evidence] == [False, True]
    assert all(item["operation_type"] == "rerank" and item["candidate_count"] == 2 for item in evidence)
    for attempt in attempts:
        attempt.finish.assert_called_once()
        assert attempt.finish.call_args.kwargs["usage"].status == "missing"
        assert attempt.finish.call_args.kwargs["charge"] is None
        assert attempt.finish.call_args.kwargs["outcome"] == "completed"


def test_rerank_chunks_accepts_complete_bedrock_page_with_trailing_token(monkeypatch):
    calls = []

    class _Client:
        def rerank(self, **kwargs):
            calls.append(kwargs)
            return {
                "results": [{"index": 0, "relevanceScore": 0.9}],
                "nextToken": "unused-page",
            }

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    reranked = bedrock_reranker.rerank_chunks(
        "query", [{"id": "chunk-1"}], top_n=1
    )

    assert [chunk["id"] for chunk in reranked] == ["chunk-1"]
    assert len(calls) == 1


@pytest.mark.parametrize(
    "score_value",
    [True, "0.8", float("nan"), float("inf"), float("-inf")],
    ids=[
        "boolean",
        "numeric-string",
        "nan",
        "positive-infinity",
        "negative-infinity",
    ],
)
def test_rerank_chunks_raises_when_bedrock_returns_invalid_score(
    monkeypatch, score_value
):
    class _Client:
        def rerank(self, **kwargs):
            return {"results": [{"index": 0, "relevanceScore": score_value}]}

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", [{"id": "chunk-1"}], top_n=1)

    assert exc_info.value.category == "malformed_response"


def test_rerank_chunks_logs_request_and_completion_details(monkeypatch, caplog):
    class _Client:
        def rerank(self, **kwargs):
            return {
                "results": [
                    {"index": 1, "relevanceScore": 0.91},
                    {"index": 0, "relevanceScore": 0.37},
                ]
            }

    class _Session:
        def __init__(self, profile_name=None, region_name=None, botocore_session=None):
            pass

        def client(self, service_name, region_name=None, config=None):
            return _Client()

    monkeypatch.setenv("RERANK_PROVIDER", "bedrock_cohere")
    monkeypatch.setenv(
        "BEDROCK_RERANK_MODEL_ARN",
        "arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0",
    )
    monkeypatch.setattr(bedrock_reranker.boto3, "Session", _Session)

    with caplog.at_level(logging.INFO):
        bedrock_reranker.rerank_chunks(
            "gene expression in retina",
            [
                {"id": "chunk-1", "score": 0.12, "_rerank_text": "Methods section text"},
                {"id": "chunk-2", "score": 0.55, "_rerank_text": "Results section text"},
            ],
            top_n=2,
        )

    assert "rerank request provider=bedrock_cohere" in caplog.text
    assert "rerank complete provider=bedrock_cohere" in caplog.text
    assert "Bedrock rerank request: provider=bedrock_cohere" in caplog.text
    assert (
        "model_arn=arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0"
        in caplog.text
    )
    assert "candidates=2" in caplog.text
    assert "requested_results=2" in caplog.text
    assert "Bedrock rerank complete:" in caplog.text
    assert "reordered_positions=2" in caplog.text
    assert "top_rerank_score=0.91" in caplog.text


def test_rerank_chunks_calls_local_transformers_and_preserves_top_n(monkeypatch):
    observed = {}

    class _FakeResponse:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    class _URLLib:
        @staticmethod
        def urlopen(req: Any, timeout: int):
            observed["url"] = req.full_url
            observed["method"] = req.get_method()
            observed["payload"] = json.loads(req.data.decode("utf-8"))
            return _FakeResponse(
                json.dumps(
                    {
                        "query": "gene expression in retina",
                        "scores": [
                            {"document": "Methods section text", "score": 0.37},
                            {"document": "Results section text", "score": 0.91},
                            {"document": "Third section text", "score": 0.12},
                        ],
                    }
                )
            )

    chunks = [
        {
            "id": "chunk-1",
            "score": 0.12,
            "metadata": {"section_title": "Methods"},
            "_rerank_text": "Methods section text",
        },
        {
            "id": "chunk-2",
            "score": 0.55,
            "metadata": {"section_title": "Results"},
            "_rerank_text": "Results section text",
        },
        {
            "id": "chunk-3",
            "score": 0.03,
            "metadata": {"section_title": "Intro"},
            "_rerank_text": "Third section text",
        },
    ]

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setenv("RERANKER_URL", "http://reranker-transformers:9000")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _URLLib.urlopen)

    ranked = bedrock_reranker.rerank_chunks(
        "gene expression in retina",
        chunks,
        top_n=2,
    )

    assert [chunk["id"] for chunk in ranked] == ["chunk-2", "chunk-1", "chunk-3"]
    assert ranked[0]["metadata"]["rerank_score"] == 0.91
    assert ranked[0]["metadata"]["retrieval_score"] == 0.55
    assert "_rerank_text" not in ranked[0]
    assert observed["url"] == "http://reranker-transformers:9000/rerank"
    assert observed["method"] == "POST"
    assert observed["payload"]["query"] == "gene expression in retina"
    assert observed["payload"]["documents"][1] == "Results section text"


def test_rerank_chunks_raises_on_local_transformers_empty_result(
    monkeypatch,
):
    class _FakeResponse:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def _urlopen(request: Any, timeout: int):
        return _FakeResponse(json.dumps({"query": "query", "scores": []}))

    chunks = [{"id": "chunk-1", "score": 0.8}, {"id": "chunk-2", "score": 0.3}]

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _urlopen)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category == "empty_response"


def test_rerank_chunks_raises_on_local_transformers_incomplete_result(monkeypatch):
    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return json.dumps({"scores": [{"score": 0.8}]}).encode("utf-8")

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(
        bedrock_reranker.request,
        "urlopen",
        lambda request, timeout: _FakeResponse(),
    )

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks(
            "query",
            [{"id": "chunk-1"}, {"id": "chunk-2"}],
            top_n=2,
        )

    assert exc_info.value.category == "incomplete_response"


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: urllib.error.URLError("service unavailable"),
        lambda: TimeoutError("timed out"),
    ],
)
def test_rerank_chunks_raises_on_local_transformers_errors(
    monkeypatch,
    error_factory,
):
    def _urlopen(request: Any, timeout: int):
        raise error_factory()

    chunks = [{"id": "chunk-1", "score": 0.8}, {"id": "chunk-2", "score": 0.3}]

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _urlopen)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category in {"provider_unavailable", "timeout"}


def test_rerank_chunks_logs_provider_neutral_local_transformers_lines(
    monkeypatch,
    caplog,
):
    class _FakeResponse:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def _urlopen(req: Any, timeout: int):
        return _FakeResponse(
            json.dumps(
                {
                    "query": "query",
                    "scores": [
                        {"document": "Chunk B", "score": 0.91},
                        {"document": "Chunk A", "score": 0.37},
                    ],
                }
            )
        )

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _urlopen)
    raw_query = "private curator retrieval wording"

    with caplog.at_level(logging.INFO):
        bedrock_reranker.rerank_chunks(
            raw_query,
            [
                {"id": "chunk-1", "score": 0.12, "_rerank_text": "Chunk A"},
                {"id": "chunk-2", "score": 0.55, "_rerank_text": "Chunk B"},
            ],
            top_n=2,
        )

    assert "rerank request provider=local_transformers" in caplog.text
    assert "rerank complete provider=local_transformers" in caplog.text
    assert "query_fingerprint=" in caplog.text
    assert raw_query not in caplog.text


def test_rerank_chunks_raises_on_local_transformers_missing_scores(
    monkeypatch,
):
    class _FakeResponse:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def _urlopen(req: Any, timeout: int):
        return _FakeResponse(json.dumps({"query": "query"}))

    chunks = [{"id": "chunk-1", "score": 0.8}, {"id": "chunk-2", "score": 0.3}]

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _urlopen)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category == "malformed_response"


def test_rerank_chunks_raises_on_local_transformers_invalid_index(
    monkeypatch,
):
    class _FakeResponse:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return self._body

    def _urlopen(req: Any, timeout: int):
        return _FakeResponse(
            json.dumps(
                {
                    "query": "query",
                    "scores": [
                        {"document": "Chunk A", "score": 0.91, "index": "0"},
                        {"document": "Chunk B", "score": 0.37, "index": 1},
                    ],
                }
            )
        )

    chunks = [{"id": "chunk-1", "score": 0.8}, {"id": "chunk-2", "score": 0.3}]

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(bedrock_reranker.request, "urlopen", _urlopen)

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", chunks, top_n=2)

    assert exc_info.value.category == "malformed_response"


@pytest.mark.parametrize(
    "score_value",
    [True, "0.8", float("nan"), float("inf"), float("-inf")],
    ids=[
        "boolean",
        "numeric-string",
        "nan",
        "positive-infinity",
        "negative-infinity",
    ],
)
def test_rerank_chunks_raises_on_local_transformers_invalid_score(
    monkeypatch, score_value
):
    class _FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

        def read(self):
            return json.dumps({"scores": [{"score": score_value}]}).encode("utf-8")

    monkeypatch.setenv("RERANK_PROVIDER", "local_transformers")
    monkeypatch.setattr(
        bedrock_reranker.request,
        "urlopen",
        lambda request, timeout: _FakeResponse(),
    )

    with pytest.raises(bedrock_reranker.RerankProviderError) as exc_info:
        bedrock_reranker.rerank_chunks("query", [{"id": "chunk-1"}], top_n=1)

    assert exc_info.value.category == "malformed_response"
