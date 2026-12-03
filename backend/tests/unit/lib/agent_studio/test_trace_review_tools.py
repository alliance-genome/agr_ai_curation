"""Unit tests for trace review helper tools."""

from __future__ import annotations

import inspect

import httpx
import pytest

import src.lib.agent_studio.tools as tools


class _FakeResponse:
    def __init__(self, status_code: int, payload: dict | None = None):
        self.status_code = status_code
        self._payload = payload or {}

    def json(self):
        return self._payload


class _FakeAsyncClient:
    def __init__(self, response=None, exc=None, capture=None, timeout=None):
        self._response = response
        self._exc = exc
        self._capture = capture if capture is not None else {}
        self._capture["timeout"] = timeout

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, params=None, headers=None):
        self._capture["url"] = url
        self._capture["params"] = params
        self._capture["headers"] = headers
        if self._exc:
            raise self._exc
        return self._response


def _patch_async_client(monkeypatch, response=None, exc=None, capture=None):
    monkeypatch.setattr(
        tools.httpx,
        "AsyncClient",
        lambda timeout=None: _FakeAsyncClient(response=response, exc=exc, capture=capture, timeout=timeout),
    )


def test_env_helpers(monkeypatch):
    monkeypatch.delenv("TRACE_REVIEW_SOURCE", raising=False)
    monkeypatch.delenv("TRACE_REVIEW_URL", raising=False)
    assert tools.get_trace_source() == "local"
    assert tools.get_trace_review_url() == "http://trace_review_backend:8001"

    monkeypatch.setenv("TRACE_REVIEW_SOURCE", "prod")
    monkeypatch.setenv("TRACE_REVIEW_URL", "http://trace-review:9000")
    assert tools.get_trace_source() == "prod"
    assert tools.get_trace_review_url() == "http://trace-review:9000"
    assert tools._get_claude_api_url() == "http://trace-review:9000/api/claude/traces"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_factory",
    [
        lambda: tools.search_traces(session_id="session-1"),
        lambda: tools.get_trace_summary("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_calls_summary("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_calls_page("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_call_detail(
            "856df16f1752cb53ee43dcb2f5ecfd16", "call-1", "input"
        ),
        lambda: tools.get_trace_conversation(
            "856df16f1752cb53ee43dcb2f5ecfd16", "user_query"
        ),
        lambda: tools.get_trace_view(
            "856df16f1752cb53ee43dcb2f5ecfd16", "trace_summary"
        ),
    ],
)
async def test_trace_review_requests_forward_internal_bearer(
    monkeypatch,
    request_factory,
):
    capture = {}
    monkeypatch.setenv("TRACE_REVIEW_INTERNAL_API_TOKEN", "shared-service-token")
    tools.set_trusted_trace_caller(
        caller_sub="curator-sub-1",
        caller_email="curator@example.org",
    )
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {}, "token_info": {}}),
        capture=capture,
    )

    await request_factory()

    assert capture["headers"] == {
        "Authorization": "Bearer shared-service-token",
        "X-Trusted-Caller-Sub": "curator-sub-1",
        "X-Trusted-Caller-Email": "curator@example.org",
    }


def test_validate_helpers():
    tools.validate_trace_id("01784cd8-7512-4830-b5f5-a427502ab923")
    tools.validate_trace_id("856df16f1752cb53ee43dcb2f5ecfd16")
    with pytest.raises(ValueError):
        tools.validate_trace_id("not-a-trace-id")

    tools.validate_view("summary")
    tools.validate_view("domain_envelope")
    tools.validate_view("tool_calls")
    tools.validate_view("extraction_timeline")
    tools.validate_view("evidence_revisions")
    with pytest.raises(ValueError):
        tools.validate_view("not-a-view")


@pytest.mark.asyncio
async def test_get_trace_summary_success(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"trace_id": "t1"}, "token_info": {"estimated_tokens": 50}}),
        capture=capture,
    )
    result = await tools.get_trace_summary("856df16f1752cb53ee43dcb2f5ecfd16")

    assert result["status"] == "success"
    assert result["data"]["trace_id"] == "t1"
    assert result["token_info"]["estimated_tokens"] == 50
    assert capture["url"].endswith("/api/claude/traces/856df16f1752cb53ee43dcb2f5ecfd16/summary")
    assert "source" in capture["params"]


@pytest.mark.asyncio
async def test_get_trace_summary_404_and_timeout(monkeypatch):
    _patch_async_client(monkeypatch, response=_FakeResponse(404, {}))
    not_found = await tools.get_trace_summary("856df16f1752cb53ee43dcb2f5ecfd16")
    assert not_found["status"] == "error"
    assert "not found" in not_found["error"]

    _patch_async_client(monkeypatch, exc=httpx.TimeoutException("timeout"))
    timeout = await tools.get_trace_summary("856df16f1752cb53ee43dcb2f5ecfd16")
    assert timeout["status"] == "error"
    assert "timeout" in timeout["error"].lower()


@pytest.mark.asyncio
async def test_get_tool_calls_summary_success_and_404(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"total_count": 2}, "token_info": {"estimated_tokens": 100}}),
        capture=capture,
    )
    success = await tools.get_tool_calls_summary("856df16f1752cb53ee43dcb2f5ecfd16")
    assert success["status"] == "success"
    assert success["data"]["total_count"] == 2
    assert capture["params"]["page"] == 1
    assert capture["params"]["page_size"] == tools.get_agent_studio_trace_review_page_size()
    assert capture["params"]["item_offset"] == 0

    _patch_async_client(monkeypatch, response=_FakeResponse(404, {}))
    missing = await tools.get_tool_calls_summary("856df16f1752cb53ee43dcb2f5ecfd16")
    assert missing["status"] == "error"
    assert "not found" in missing["error"]


@pytest.mark.asyncio
async def test_get_tool_calls_page_clamps_page_size_and_filters(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"tool_calls": [], "pagination": {"page": 1}, "token_info": {}, "filter_applied": "search_document"}),
        capture=capture,
    )
    result = await tools.get_tool_calls_page(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        page=2,
        page_size=999,
        item_offset=3,
        tool_name="search_document",
    )
    assert result["status"] == "success"
    assert capture["params"]["page"] == 2
    assert capture["params"]["page_size"] == tools.get_agent_studio_trace_review_page_size()
    assert capture["params"]["item_offset"] == 3
    assert capture["params"]["tool_name"] == "search_document"


@pytest.mark.asyncio
async def test_get_tool_calls_page_400(monkeypatch):
    _patch_async_client(monkeypatch, response=_FakeResponse(400, {"detail": "bad page"}))
    result = await tools.get_tool_calls_page("856df16f1752cb53ee43dcb2f5ecfd16", page=-1)
    assert result["status"] == "error"
    assert "Invalid request" in result["error"]


@pytest.mark.asyncio
async def test_get_tool_call_detail_404(monkeypatch):
    capture = {}
    _patch_async_client(monkeypatch, response=_FakeResponse(404, {}), capture=capture)
    result = await tools.get_tool_call_detail(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        "call_123",
        "tool_result",
        start=21,
        max_chars=777,
    )
    assert result["status"] == "error"
    assert "not found" in result["error"]
    assert capture["params"]["field"] == "tool_result"
    assert capture["params"]["start"] == 21
    assert capture["params"]["max_chars"] == 777


@pytest.mark.asyncio
async def test_get_trace_conversation_success(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"field": "user_query", "chunk": {"serialized": "q"}}, "token_info": {"estimated_tokens": 10}}),
        capture=capture,
    )
    result = await tools.get_trace_conversation(
        "856df16f1752cb53ee43dcb2f5ecfd16", "user_query"
    )
    assert result["status"] == "success"
    assert result["data"]["chunk"]["serialized"] == "q"
    assert capture["params"]["field"] == "user_query"


def test_get_trace_conversation_requires_explicit_field():
    field_parameter = inspect.signature(tools.get_trace_conversation).parameters["field"]
    assert field_parameter.default is inspect.Parameter.empty


@pytest.mark.asyncio
async def test_get_trace_view_invalid_and_400(monkeypatch):
    invalid = await tools.get_trace_view("856df16f1752cb53ee43dcb2f5ecfd16", "bogus_view")
    assert invalid["status"] == "error"
    assert "Invalid view" in invalid["error"]

    _patch_async_client(monkeypatch, response=_FakeResponse(400, {"detail": "invalid view detail"}))
    bad = await tools.get_trace_view("856df16f1752cb53ee43dcb2f5ecfd16", "token_analysis")
    assert bad["status"] == "error"
    assert "invalid view detail" in bad["error"]


@pytest.mark.asyncio
async def test_get_trace_view_requests_canonical_group_context_path(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(
            200,
            {
                "data": {"active_groups": ["group-alpha"]},
                "token_info": {"estimated_tokens": 10},
            },
        ),
        capture=capture,
    )

    result = await tools.get_trace_view(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        "group_context",
        item_start=321,
    )

    assert result["status"] == "success"
    assert capture["url"].endswith(
        "/856df16f1752cb53ee43dcb2f5ecfd16/views/group_context"
    )
    assert capture["params"]["item_start"] == 321


@pytest.mark.asyncio
async def test_search_traces_requires_filter_and_calls_claude_search(monkeypatch):
    missing = await tools.search_traces()
    assert missing["status"] == "error"
    assert "filter" in missing["error"]

    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"trace_count": 1}, "token_info": {"estimated_tokens": 25}}),
        capture=capture,
    )

    result = await tools.search_traces(
        session_id="session-1",
        offset=7,
        limit=999,
        item_start=9,
    )

    assert result["status"] == "success"
    assert result["data"]["trace_count"] == 1
    assert capture["url"].endswith("/api/claude/traces/search")
    assert capture["params"]["source"] == tools.get_trace_source()
    assert capture["params"]["session_id"] == "session-1"
    assert capture["params"]["limit"] == 100
    assert capture["params"]["offset"] == 7
    assert capture["params"]["item_start"] == 9


@pytest.mark.asyncio
async def test_get_extraction_diagnostic_report_forwards_filters(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"report": "ok"}, "token_info": {"estimated_tokens": 80}}),
        capture=capture,
    )

    result = await tools.get_extraction_diagnostic_report(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        session_id="session-1",
        include_sibling_traces=True,
        include_raw_outputs=True,
        tool_name="resolve_domain_field_term",
    )

    assert result["status"] == "success"
    assert capture["url"].endswith("/api/claude/traces/856df16f1752cb53ee43dcb2f5ecfd16/diagnostic_report")
    assert capture["params"]["session_id"] == "session-1"
    assert capture["params"]["include_sibling_traces"] is True
    assert capture["params"]["include_raw_outputs"] is True
    assert capture["params"]["tool_name"] == "resolve_domain_field_term"


@pytest.mark.asyncio
async def test_get_evidence_revisions_forwards_filters(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"schema_version": "evidence_revisions.v1"}, "token_info": {"estimated_tokens": 80}}),
        capture=capture,
    )

    result = await tools.get_evidence_revisions(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        session_id="session-1",
        include_sibling_traces=True,
        tool_name="record_evidence",
        item_start=321,
    )

    assert result["status"] == "success"
    assert capture["url"].endswith("/api/claude/traces/856df16f1752cb53ee43dcb2f5ecfd16/evidence_revisions")
    assert capture["params"]["session_id"] == "session-1"
    assert capture["params"]["include_sibling_traces"] is True
    assert capture["params"]["tool_name"] == "record_evidence"
    assert capture["params"]["item_start"] == 321
    assert "include_raw_args" not in capture["params"]
    assert "include_raw_outputs" not in capture["params"]


@pytest.mark.asyncio
async def test_get_trace_reconstruction_clamps_pagination(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"events": []}, "token_info": {"estimated_tokens": 100}}),
        capture=capture,
    )

    result = await tools.get_trace_reconstruction(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        limit=999,
        offset=-5,
        item_start=654,
    )

    assert result["status"] == "success"
    assert capture["url"].endswith("/langfuse_reconstruction")
    assert "include_payloads" not in capture["params"]
    assert capture["params"]["limit"] == tools.get_agent_studio_trace_review_aggregate_page_size()
    assert capture["params"]["offset"] == 0
    assert capture["params"]["item_start"] == 654


@pytest.mark.asyncio
async def test_get_trace_payloads_and_payload_build_expected_requests(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"payloads": []}, "token_info": {"estimated_tokens": 100}}),
        capture=capture,
    )

    payloads = await tools.get_trace_payloads(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        sort="chronological",
        limit=999,
        offset=3,
    )
    assert payloads["status"] == "success"
    assert capture["url"].endswith("/langfuse_payloads")
    assert capture["params"]["sort"] == "chronological"
    assert capture["params"]["limit"] == tools.get_agent_studio_trace_review_aggregate_page_size()
    assert capture["params"]["offset"] == 3

    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"payload": {"serialized": "{}"}}, "token_info": {"estimated_tokens": 25}}),
        capture=capture,
    )
    payload = await tools.get_trace_payload(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        payload_id="observation:obs-1:output",
        start=10,
        max_chars=999999,
    )
    assert payload["status"] == "success"
    assert capture["url"].endswith("/langfuse_payload")
    assert capture["params"]["payload_id"] == "observation:obs-1:output"
    assert capture["params"]["start"] == 10
    assert capture["params"]["max_chars"] == 999999


@pytest.mark.asyncio
async def test_get_trace_costs_and_duplicates(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"costs": {}}, "token_info": {"estimated_tokens": 50}}),
        capture=capture,
    )
    costs = await tools.get_trace_costs("856df16f1752cb53ee43dcb2f5ecfd16")
    assert costs["status"] == "success"
    assert capture["url"].endswith("/langfuse_costs")

    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"duplicates": {}}, "token_info": {"estimated_tokens": 50}}),
        capture=capture,
    )
    duplicates = await tools.get_trace_duplicates("856df16f1752cb53ee43dcb2f5ecfd16")
    assert duplicates["status"] == "success"
    assert capture["url"].endswith("/langfuse_duplicates")


@pytest.mark.asyncio
async def test_get_service_logs_success_and_error_branches(monkeypatch):
    capture = {}
    monkeypatch.setenv("TRACE_REVIEW_INTERNAL_API_TOKEN", "service-token")
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"container": "backend", "lines": 5, "logs": "line1\nline2"}),
        capture=capture,
    )
    success = await tools.get_service_logs(
        container="backend",
        lines=50,
        level="fatal",
        since=15,
        line_cursor_offset=3,
    )
    assert success["status"] == "success"
    assert success["data"] == {
        "container": "backend",
        "lines_requested": 50,
        "lines": 5,
        "logs": "line1\nline2",
    }
    assert capture["params"]["lines"] == 50
    assert capture["params"]["char_cursor"] == 0
    assert capture["params"]["line_cursor_offset"] == 3
    assert capture["params"]["max_chars"] == tools.get_agent_studio_service_log_page_max_chars()
    assert capture["params"]["level"] == "FATAL"
    assert capture["params"]["since"] == 15

    _patch_async_client(monkeypatch, response=_FakeResponse(400, {"detail": "bad container"}))
    bad_container = await tools.get_service_logs(container="unknown", lines=200)
    assert bad_container["status"] == "error"
    assert "bad container" in bad_container["error"]

    _patch_async_client(monkeypatch, exc=httpx.TimeoutException("timeout"))
    timeout = await tools.get_service_logs(container="backend", lines=200)
    assert timeout["status"] == "error"
    assert "Timeout retrieving logs" in timeout["error"]

    request = httpx.Request("GET", "http://localhost:8000/api/logs/backend")
    _patch_async_client(monkeypatch, exc=httpx.ConnectError("connect failed", request=request))
    connect = await tools.get_service_logs(container="backend", lines=200)
    assert connect["status"] == "error"
    assert "Cannot connect" in connect["error"]


@pytest.mark.asyncio
async def test_get_service_logs_requires_internal_token(monkeypatch):
    monkeypatch.delenv("TRACE_REVIEW_INTERNAL_API_TOKEN", raising=False)

    result = await tools.get_service_logs(container="backend", lines=50)

    assert result == {
        "status": "error",
        "data": None,
        "error": "TRACE_REVIEW_INTERNAL_API_TOKEN is not configured",
        "help": "Configure the internal service token before using service logs",
    }


@pytest.mark.asyncio
async def test_get_service_logs_rejects_non_integer_since(monkeypatch):
    monkeypatch.setenv("TRACE_REVIEW_INTERNAL_API_TOKEN", "service-token")
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"container": "backend", "lines": 5, "logs": "line1\nline2"}),
    )

    invalid_since = await tools.get_service_logs(container="backend", since="15")  # type: ignore[arg-type]

    assert invalid_since["status"] == "error"
    assert invalid_since["error"] == "Time filter must be an integer number of minutes"


@pytest.mark.asyncio
@pytest.mark.parametrize('status,expected', [(200, 0), (400, 0), (403, 0), (404, 0), (500, 1), (503, 1)])
async def test_trace_boundary_reports_server_errors_only(monkeypatch, status, expected):
    captures = []
    monkeypatch.setattr(tools, 'report_runtime_exception', lambda *a, **k: captures.append((a, k)))
    _patch_async_client(monkeypatch, response=_FakeResponse(status, {'data': {}}))
    await tools._get_claude_endpoint('/traces/private-id/payload', params={'private_text': 'DO_NOT_CAPTURE'})
    assert len(captures) == expected
    assert 'private-id' not in str(captures)
    assert 'DO_NOT_CAPTURE' not in str(captures)


@pytest.mark.asyncio
@pytest.mark.parametrize('exc', [httpx.TimeoutException('PRIVATE'), httpx.ConnectError('PRIVATE'), ValueError('PRIVATE')])
async def test_trace_boundary_reports_transport_and_decode_failure_once(monkeypatch, exc):
    captures = []
    monkeypatch.setattr(tools, 'report_runtime_exception', lambda *a, **k: captures.append((a, k)))
    _patch_async_client(monkeypatch, exc=exc)
    result = await tools._get_claude_endpoint('/traces/private-id/payload')
    assert result['status'] == 'error'
    assert len(captures) == 1
    assert 'PRIVATE' not in str(captures)


@pytest.mark.asyncio
async def test_get_claude_endpoint_evaluates_timeout_env_at_call_time(monkeypatch):
    capture = {}
    monkeypatch.setenv("AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS", "77")
    _patch_async_client(monkeypatch, exc=httpx.TimeoutException("slow"), capture=capture)
    monkeypatch.setattr(tools, "report_runtime_exception", lambda *a, **k: None)

    result = await tools._get_claude_endpoint("/traces/t1/summary")

    assert capture["timeout"] == httpx.Timeout(77.0)
    assert result["status"] == "error"
    assert "77s exceeded" in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_call",
    [
        lambda: tools.get_trace_summary("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_calls_summary("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_calls_page("856df16f1752cb53ee43dcb2f5ecfd16"),
        lambda: tools.get_tool_call_detail("856df16f1752cb53ee43dcb2f5ecfd16", "call-1", "input"),
        lambda: tools.get_trace_conversation("856df16f1752cb53ee43dcb2f5ecfd16", "user_query"),
        lambda: tools.get_trace_view("856df16f1752cb53ee43dcb2f5ecfd16", "trace_summary"),
    ],
)
async def test_all_six_legacy_trace_tools_use_env_timeout_and_report_runtime_exceptions(
    monkeypatch,
    tool_call,
):
    monkeypatch.setenv("AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS", "64")

    # 1. Timeout uses configured timeout and reports once (no partial data)
    captures = []
    req_capture = {}
    monkeypatch.setattr(tools, "report_runtime_exception", lambda *a, **k: captures.append((a, k)))
    _patch_async_client(monkeypatch, exc=httpx.TimeoutException("timeout"), capture=req_capture)
    timeout_result = await tool_call()
    assert timeout_result["status"] == "error"
    assert req_capture["timeout"] == httpx.Timeout(64.0)
    assert "64s exceeded" in timeout_result["error"]
    assert len(captures) == 1

    # 2. HTTP 503 reports once
    captures.clear()
    _patch_async_client(monkeypatch, response=_FakeResponse(503, {}))
    server_err_result = await tool_call()
    assert server_err_result["status"] == "error"
    assert len(captures) == 1

    # 3. Unexpected request error reports once
    captures.clear()
    _patch_async_client(monkeypatch, exc=RuntimeError("boom"))
    unexpected_result = await tool_call()
    assert unexpected_result["status"] == "error"
    assert len(captures) == 1


@pytest.mark.asyncio
async def test_get_tool_calls_summary_forwards_optional_filters(monkeypatch):
    capture = {}
    _patch_async_client(
        monkeypatch,
        response=_FakeResponse(200, {"data": {"tool_calls": []}, "token_info": {"estimated_tokens": 20}}),
        capture=capture,
    )

    result = await tools.get_tool_calls_summary(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        page=2,
        page_size=5,
        tool_name="agr_curation_query",
        agent="gene_validation",
        status="failed",
    )

    assert result["status"] == "success"
    assert capture["params"]["tool_name"] == "agr_curation_query"
    assert capture["params"]["agent"] == "gene_validation"
    assert capture["params"]["status"] == "failed"


def test_trace_review_rollup_and_single_flight_config_getters(monkeypatch):
    from src.lib.openai_agents import config as agent_config

    monkeypatch.delenv("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", raising=False)
    monkeypatch.delenv("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", raising=False)
    monkeypatch.delenv("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", raising=False)
    monkeypatch.delenv("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", raising=False)
    assert agent_config.get_trace_review_tool_rollup_failed_limit() == 25
    assert agent_config.get_trace_review_tool_rollup_error_snippet_max_chars() == 200
    assert agent_config.get_trace_review_tool_rollup_group_limit() == 50
    assert agent_config.get_trace_review_single_flight_wait_timeout_seconds() == 60.0

    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", "12")
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", "120")
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", "15")
    monkeypatch.setenv("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", "42.5")
    assert agent_config.get_trace_review_tool_rollup_failed_limit() == 12
    assert agent_config.get_trace_review_tool_rollup_error_snippet_max_chars() == 120
    assert agent_config.get_trace_review_tool_rollup_group_limit() == 15
    assert agent_config.get_trace_review_single_flight_wait_timeout_seconds() == 42.5


@pytest.mark.asyncio
async def test_migrated_trace_tools_return_structured_error_on_malformed_arguments():
    valid_id = "856df16f1752cb53ee43dcb2f5ecfd16"

    bad_trace_id = await tools.get_trace_summary(123)  # type: ignore[arg-type]
    assert bad_trace_id["status"] == "error"
    assert "Invalid trace_id" in bad_trace_id["error"]

    bad_page = await tools.get_tool_calls_summary(valid_id, page=None)  # type: ignore[arg-type]
    assert bad_page["status"] == "error"
    assert "page" in bad_page["error"]

    bad_filter = await tools.get_tool_calls_summary(valid_id, tool_name=123)  # type: ignore[arg-type]
    assert bad_filter["status"] == "error"
    assert "tool_name" in bad_filter["error"]

    bad_page_arg = await tools.get_tool_calls_page(valid_id, page=True)  # type: ignore[arg-type]
    assert bad_page_arg["status"] == "error"
    assert "page" in bad_page_arg["error"]

    bad_detail = await tools.get_tool_call_detail(valid_id, 999, "input")  # type: ignore[arg-type]
    assert bad_detail["status"] == "error"
    assert "call_id" in bad_detail["error"]

    bad_conv = await tools.get_trace_conversation(valid_id, "user_query", start=None)  # type: ignore[arg-type]
    assert bad_conv["status"] == "error"
    assert "start" in bad_conv["error"]

    bad_view = await tools.get_trace_view(valid_id, "trace_summary", offset=None)  # type: ignore[arg-type]
    assert bad_view["status"] == "error"
    assert "offset" in bad_view["error"]
