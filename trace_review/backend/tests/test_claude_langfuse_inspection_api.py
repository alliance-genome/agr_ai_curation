import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from src.api import auth, claude
from src.services.cache_manager import CacheManager


def _authorization_request(trace_id: str = "trace-1") -> SimpleNamespace:
    return SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(cache_manager=CacheManager(ttl_hours=1))
        ),
        path_params={"trace_id": trace_id},
        query_params={"source": "local"},
        state=SimpleNamespace(),
        scope={},
    )


def _handler_request() -> SimpleNamespace:
    return SimpleNamespace(state=SimpleNamespace())


def _trace_data():
    repeated = {"question": "Which payload got large?"}
    return {
        "domain_envelope_analysis": {"found": False, "summary": {}},
        "raw_trace": {
            "id": "856df16f1752cb53ee43dcb2f5ecfd16",
            "name": "AI Curation chat",
            "timestamp": "2026-06-06T03:00:00Z",
            "sessionId": "session-1",
            "userId": "user-1",
            "metadata": {"document_id": "doc-1", "run_id": "run-1"},
            "input": repeated,
            "output": {"answer": "Done"},
        },
        "observations": [
            {
                "id": "agent-1",
                "type": "SPAN",
                "name": "Supervisor agent",
                "startTime": "2026-06-06T03:00:01Z",
                "metadata": {
                    "agent_name": "supervisor",
                    "agent_config": {"agent_name": "Supervisor", "tools": ["fetch_entities"]},
                },
                "input": repeated,
                "output": {"next": "tool-1"},
            },
            {
                "id": "gen-1",
                "type": "GENERATION",
                "name": "OpenAI response",
                "parentObservationId": "agent-1",
                "startTime": "2026-06-06T03:00:02Z",
                "providedModelName": "gpt-5-mini",
                "input": "prompt text",
                "output": "model answer",
                "usage": {"input": 10, "output": 5, "total": 15},
                "calculatedTotalCost": 0.03,
            },
            {
                "id": "event-1",
                "type": "EVENT",
                "name": "extraction_trace_event",
                "startTime": "2026-06-06T03:00:03Z",
                "metadata": {
                    "event_payload": {
                        "event_type": "runtime.provider_context_preflight",
                        "input_summary": {
                            "preview": {
                                "surface": "validator",
                                "operation": "domain_validator_batch",
                                "provider": "openai",
                                "model": "gpt-5.5",
                                "payload_summary": {
                                    "json_chars": 1200,
                                    "estimated_tokens": "<redacted>",
                                    "threshold": None,
                                    "largest_paths": [
                                        {"path": "requests", "json_chars": 900}
                                    ],
                                },
                            }
                        },
                    }
                },
            },
        ],
        "scores": [],
        "metadata": {},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["from_timestamp", "to_timestamp"])
@pytest.mark.parametrize("value", ["private-invalid-date", ""])
async def test_search_invalid_timestamp_is_quiet(bound, value):
    with patch("src.api.trace_search.TraceExtractor") as extractor, patch("src.observability._client") as reporter:
        extractor.return_value.list_traces.side_effect = RuntimeError("private-provider-response")
        async with _claude_http_client("private-user") as client:
            response = await client.get(
                "/api/claude/traces/search", params={"session_id": "private-session", bound: value},
            )

    assert response.status_code == 400
    assert response.json() == {"detail": f"Invalid {bound}; expected ISO 8601 timestamp"}
    extractor.assert_not_called()
    reporter.capture_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("bound", ["from_timestamp", "to_timestamp"])
async def test_search_oversized_timestamp_is_quiet(bound):
    limit = claude.TRACE_SEARCH_FILTER_MAX_CHARS
    oversized = "private-date".ljust(limit + 1, "x")
    with patch("src.api.trace_search.TraceExtractor") as extractor, patch("src.observability._client") as reporter:
        async with _claude_http_client("private-user") as client:
            response = await client.get("/api/claude/traces/search", params={bound: oversized})

    assert response.status_code == 400
    assert response.json() == {"detail": f"TraceReview search filters exceed the {limit}-character limit: {bound}"}
    extractor.assert_not_called()
    reporter.capture_event.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("reporter_state", ["available", "disabled", "raises"])
async def test_search_provider_failure_is_redacted(reporter_state, caplog):
    reporter = None if reporter_state == "disabled" else Mock()
    if reporter_state == "raises":
        reporter.capture_event.side_effect = RuntimeError("private-reporter-error")
    with patch("src.api.trace_search.TraceExtractor") as extractor, patch("src.observability._client", reporter):
        extractor.return_value.list_traces.side_effect = RuntimeError("private-provider-response")
        async with _claude_http_client("private-user") as client:
            response = await client.get(
                "/api/claude/traces/search", params={"source": "local", "session_id": "private-session"},
            )

    assert response.status_code == 502
    assert response.json() == {"detail": "Unable to search Langfuse traces."}
    assert "private-" not in caplog.text
    if reporter is not None:
        reporter.capture_event.assert_called_once()
        event = reporter.capture_event.call_args.args[0]
        assert event["tags"]["operation"] == "search"
        assert event["tags"]["source"] == "local"
        assert "private-" not in str(event)


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
async def test_claude_search_traces_requires_scope_and_returns_references(extractor_cls: Mock):
    with pytest.raises(HTTPException) as exc_info:
        await claude.search_traces(
            source="local",
            session_id=None,
            name=None,
            document_id=None,
            run_id=None,
            extraction_id=None,
            from_timestamp=None,
            to_timestamp=None,
            offset=0,
            limit=25,
            item_start=0,
            user={"sub": "user-1"},
        )
    assert exc_info.value.status_code == 400
    assert "user_id" not in exc_info.value.detail

    extractor = extractor_cls.return_value
    extractor.list_traces.return_value = {
        "traces": [
            {
                "id": "856df16f1752cb53ee43dcb2f5ecfd16",
                "name": "AI Curation chat",
                "timestamp": "2026-06-06T03:00:00Z",
                "sessionId": "session-1",
                "userId": "user-1",
                "totalCost": 0.03,
            }
        ],
        "query": {"session_id": "session-1"},
        "meta": {"page": 1, "limit": 25, "totalItems": 1},
        "total_items": 1,
        "source_exhausted": True,
    }

    response = await claude.search_traces(
        source="local",
        session_id="session-1",
        name=None,
        document_id=None,
        run_id=None,
        extraction_id=None,
        from_timestamp=None,
        to_timestamp=None,
        offset=0,
        limit=25,
        item_start=0,
        user={"sub": "user-1"},
    )

    assert response.status == "success"
    assert response.data["trace_count"] == 1
    assert response.data["traces"][0]["trace_id_short"] == "856df16f"
    extractor.list_traces.assert_called_once()
    assert extractor.list_traces.call_args.kwargs["user_id"] == "user-1"
    assert "user_id" not in response.data["traces"][0]
    assert "user_id" not in json.dumps(response.data)


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
async def test_search_traces_partial_window_pagination_terminates(extractor_cls: Mock):
    records = _large_search_references(2)

    def partial_listing(**kwargs):
        offset = kwargs["offset"]
        limit = kwargs["limit"]
        return {
            "traces": records[offset:offset + limit],
            "query": {"session_id": "session-1", "offset": offset, "limit": limit},
            "meta": {
                "observationsRejected": 0,
                "tracesRejected": 0,
                "scanTruncated": True,
                "hydrationTruncated": True,
                "requestsMade": 3,
                "requestLimit": 3,
            },
            "total_items": None,
            "local_result_count": len(records),
            "source_exhausted": False,
            "scan_truncated": True,
        }

    extractor_cls.return_value.list_traces.side_effect = partial_listing
    arguments = {
        "source": "local",
        "session_id": "session-1",
        "name": None,
        "document_id": None,
        "run_id": None,
        "extraction_id": None,
        "from_timestamp": None,
        "to_timestamp": None,
        "offset": 0,
        "limit": 1,
        "item_start": 0,
        "user": {"sub": "user-1"},
    }

    first = await claude.search_traces(**arguments)
    assert first.data["pagination"]["next_offset"] == 1
    second = await claude.search_traces(
        source="local",
        name=None,
        document_id=None,
        run_id=None,
        extraction_id=None,
        from_timestamp=None,
        to_timestamp=None,
        item_start=0,
        user={"sub": "user-1"},
        **first.data["pagination"]["next_call"],
    )

    assert second.status == "partial"
    assert second.data["pagination"]["complete"] is True
    assert second.data["pagination"]["next_offset"] is None
    assert second.data["pagination"]["next_call"] is None
    assert second.data["provider_scan"]["status"] == "partial"


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_exact_trace_authorization_allows_owner_and_hides_other_user(extractor_cls: Mock):
    extractor_cls.return_value.extract_complete_trace.return_value = {
        "domain_envelope_analysis": {"found": False, "summary": {}},
        "raw_trace": {"id": "trace-1", "userId": "curator-1"},
    }
    owner_request = _authorization_request()
    await claude._authorize_claude_trace_request(
        owner_request,
        user={"sub": "curator-1"},
    )

    other_request = _authorization_request()
    with pytest.raises(HTTPException) as cross_user:
        await claude._authorize_claude_trace_request(
            other_request,
            user={"sub": "curator-2"},
        )

    extractor_cls.return_value.extract_complete_trace.side_effect = claude.TraceNotFoundError(
        "missing"
    )
    with pytest.raises(HTTPException) as missing:
        await claude._authorize_claude_trace_request(
            other_request,
            user={"sub": "curator-2"},
        )

    assert cross_user.value.status_code == missing.value.status_code == 404
    assert cross_user.value.detail == missing.value.detail == "Trace not found."


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_exact_trace_authorization_uses_cached_owner_without_provider_lookup(
    extractor_cls: Mock,
):
    owner_request = _authorization_request()
    owner_request.app.state.cache_manager.set(
        "trace-1",
        {"raw_trace": {"id": "trace-1", "userId": "curator-1"}},
        source="local",
    )

    await claude._authorize_claude_trace_request(
        owner_request,
        user={"sub": "curator-1"},
    )

    other_request = _authorization_request()
    other_request.app.state.cache_manager.set(
        "trace-1",
        {"raw_trace": {"id": "trace-1", "userId": "curator-1"}},
        source="local",
    )
    with pytest.raises(HTTPException) as cross_user:
        await claude._authorize_claude_trace_request(
            other_request,
            user={"sub": "curator-2"},
        )

    assert cross_user.value.status_code == 404
    assert cross_user.value.detail == "Trace not found."
    extractor_cls.assert_not_called()


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_langfuse_http_route_reuses_authorized_cache_miss_extraction(
    extractor_cls: Mock,
):
    trace_data = _trace_data()
    trace_id = trace_data["raw_trace"]["id"]
    extractor_cls.return_value.extract_complete_trace.return_value = trace_data

    async with _claude_http_client("user-1") as client:
        response = await client.get(
            f"/api/claude/traces/{trace_id}/langfuse_tree",
            params={"source": "local"},
        )

    assert response.status_code == 200
    extractor_cls.return_value.extract_complete_trace.assert_called_once_with(trace_id)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("authorized_trace_id", "authorized_source"),
    [("other-trace", "local"), ("trace-1", "remote")],
)
@patch("src.api.claude.TraceExtractor")
async def test_langfuse_extraction_does_not_reuse_mismatched_request_state(
    extractor_cls: Mock,
    authorized_trace_id: str,
    authorized_source: str,
):
    request = _handler_request()
    request.state.authorized_trace_extraction = {
        "trace_id": authorized_trace_id,
        "source": authorized_source,
        "trace_data": {"marker": "stale"},
    }
    fresh_trace_data = {"marker": "fresh"}
    extractor_cls.return_value.extract_complete_trace.return_value = fresh_trace_data

    result = await claude._extract_langfuse_trace_async(request, "trace-1", "local")

    assert result is fresh_trace_data
    extractor_cls.return_value.extract_complete_trace.assert_called_once_with("trace-1")


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_exact_trace_authorization_surfaces_sanitized_provider_failure(
    extractor_cls: Mock,
    caplog,
):
    secret_detail = "provider failed with secret-token-value"
    extractor_cls.return_value.extract_complete_trace.side_effect = RuntimeError(
        secret_detail
    )
    request = _authorization_request()

    caplog.set_level(logging.ERROR, logger=claude.LOGGER.name)
    with pytest.raises(HTTPException) as exc_info:
        await claude._authorize_claude_trace_request(
            request,
            user={"sub": "curator-1"},
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Trace provider is temporarily unavailable."
    assert "RuntimeError" in caplog.text
    assert secret_detail not in caplog.text


@asynccontextmanager
async def _claude_http_client(user_sub: str) -> AsyncIterator[AsyncClient]:
    app = FastAPI()
    app.state.cache_manager = CacheManager(ttl_hours=1)
    app.include_router(claude.router, prefix="/api/claude/traces")

    async def _authenticated_user():
        return {"sub": user_sub, "email": f"{user_sub}@example.org"}

    app.dependency_overrides[auth._get_user_from_cookie_impl] = _authenticated_user
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
    ) as client:
        yield client


@patch("src.api.claude.fetch_feedback_trace_artifacts")
@patch("src.api.claude.TraceExtractor")
@pytest.mark.asyncio
async def test_feedback_backed_trace_http_authorization_allows_owner_when_live_trace_missing(
    extractor_cls: Mock,
    fetch_artifacts: Mock,
):
    extractor_cls.return_value.extract_complete_trace.side_effect = RuntimeError(
        "Langfuse unavailable"
    )
    fetch_artifacts.return_value = {
        "status": "available",
        "trace_ids": ["trace-owner"],
        "trace_data": {
            "traces": [
                {"trace_id": "trace-owner", "tool_calls": []},
            ]
        },
    }

    async with _claude_http_client("curator-1") as client:
        response = await client.get(
            "/api/claude/traces/trace-owner/extraction_timeline",
            params={"source": "local", "feedback_id": "feedback-1"},
        )

    assert response.status_code == 200
    assert response.json()["status"] == "success"
    fetch_artifacts.assert_called_once_with(
        "feedback-1",
        caller_sub="curator-1",
        caller_email="curator-1@example.org",
    )


@pytest.mark.parametrize(
    "artifacts",
    [
        {"status": "not_found", "trace_data": None},
        {
            "status": "available",
            "trace_ids": ["different-trace"],
            "trace_data": {"traces": [{"trace_id": "different-trace"}]},
        },
    ],
)
@patch("src.api.claude.fetch_feedback_trace_artifacts")
@patch("src.api.claude.TraceExtractor")
@pytest.mark.asyncio
async def test_feedback_backed_trace_http_authorization_hides_absent_or_cross_owner_artifact(
    extractor_cls: Mock,
    fetch_artifacts: Mock,
    artifacts: dict,
):
    extractor_cls.return_value.extract_complete_trace.side_effect = (
        claude.TraceNotFoundError("missing")
    )
    fetch_artifacts.return_value = artifacts

    async with _claude_http_client("curator-2") as client:
        response = await client.get(
            "/api/claude/traces/trace-owner/extraction_timeline",
            params={"source": "local", "feedback_id": "feedback-1"},
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Trace not found."}


@patch("src.api.claude.fetch_feedback_trace_artifacts")
@patch("src.api.claude.TraceExtractor")
@pytest.mark.asyncio
async def test_feedback_backed_trace_http_authorization_surfaces_artifact_provider_failure(
    extractor_cls: Mock,
    fetch_artifacts: Mock,
):
    extractor_cls.return_value.extract_complete_trace.side_effect = (
        claude.TraceNotFoundError("missing")
    )
    fetch_artifacts.return_value = {
        "status": "unavailable",
        "trace_data": None,
    }

    async with _claude_http_client("curator-1") as client:
        response = await client.get(
            "/api/claude/traces/trace-owner/extraction_timeline",
            params={"source": "local", "feedback_id": "feedback-1"},
        )

    assert response.status_code == 503
    assert response.json() == {
        "detail": "Trace provider is temporarily unavailable."
    }


@patch("src.api.claude.fetch_feedback_trace_artifacts")
@patch("src.api.claude.TraceExtractor")
@pytest.mark.asyncio
async def test_feedback_id_cannot_bypass_non_feedback_exact_route_authorization(
    extractor_cls: Mock,
    fetch_artifacts: Mock,
):
    extractor_cls.return_value.extract_complete_trace.side_effect = (
        claude.TraceNotFoundError("missing")
    )

    async with _claude_http_client("curator-1") as client:
        response = await client.get(
            "/api/claude/traces/trace-owner/summary",
            params={"source": "local", "feedback_id": "feedback-1"},
        )

    assert response.status_code == 404
    assert response.json() == {"detail": "Trace not found."}
    fetch_artifacts.assert_not_called()


def test_every_exact_claude_route_inherits_central_trace_authorization():
    exact_routes = [
        route
        for route in claude.router.routes
        if "{trace_id}" in getattr(route, "path", "")
    ]
    assert exact_routes
    for route in exact_routes:
        dependencies = [dependency.call for dependency in route.dependant.dependencies]
        assert claude._authorize_claude_trace_request in dependencies


def _large_search_references(count: int, *, oversized: bool = False) -> list[dict]:
    references = []
    for index in range(count):
        width = 15_000 if oversized and index == 0 else 300
        references.append({
            "id": f"{index:032x}",
            "name": f"trace-{index}-" + "n" * width,
            "timestamp": f"2026-06-06T03:{index:02d}:00Z",
            "sessionId": "session-" + "s" * width,
            "userId": "user-" + "u" * width,
            "environment": "env-" + "e" * width,
            "tags": ["tag-" + "t" * width],
            "htmlPath": "/trace/" + "h" * width,
        })
    return references


def _search_listing(records: list[dict], kwargs: dict) -> dict:
    offset = kwargs["offset"]
    limit = kwargs["limit"]
    query = {
        key: value.isoformat() if hasattr(value, "isoformat") else value
        for key, value in kwargs.items()
        if key not in {"offset", "limit"}
    }
    query.update({"offset": offset, "limit": limit})
    return {
        "traces": records[offset:offset + limit],
        "query": query,
        "meta": {"totalItems": len(records)},
        "total_items": len(records),
        "source_exhausted": offset + limit >= len(records),
    }


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
@pytest.mark.parametrize("record_count", [25, 100])
async def test_search_traces_fits_full_envelopes_and_replays_every_filter(
    extractor_cls: Mock,
    record_count: int,
):
    records = _large_search_references(record_count)
    extractor_cls.return_value.list_traces.side_effect = (
        lambda **kwargs: _search_listing(records, kwargs)
    )
    arguments = {
        "source": "local",
        "session_id": "session-" + "s" * 248,
        "name": "trace-" + "n" * 250,
        "document_id": "document-" + "d" * 247,
        "run_id": "run-" + "r" * 252,
        "extraction_id": "extraction-" + "e" * 245,
        "from_timestamp": "2026-06-01T00:00:00Z",
        "to_timestamp": "2026-06-30T00:00:00Z",
        "offset": 0,
        "limit": record_count,
        "item_start": 0,
        "user": {"sub": "user-1"},
    }
    reconstructed = []
    while True:
        response = await claude.search_traces(**arguments)
        provider_result = {
            "status": "success",
            "data": response.data,
            "token_info": response.token_info.model_dump(),
            "error": None,
        }
        assert provider_result["data"] == response.data
        assert response.token_info.serialized_chars == len(json.dumps(response.data, default=str))
        reconstructed.extend(response.data["traces"])
        next_call = response.data["pagination"]["next_call"]
        if next_call is None:
            break
        for key in (
            "session_id", "name", "document_id", "run_id",
            "extraction_id", "from_timestamp", "to_timestamp",
        ):
            expected = (
                arguments[key].replace("Z", "+00:00")
                if key.endswith("timestamp")
                else arguments[key]
            )
            assert next_call[key] == expected
        arguments = {"source": "local", "user": {"sub": "user-1"}, **next_call}

    assert [record["trace_id"] for record in reconstructed] == [
        record["id"] for record in records
    ]
    assert response.data["pagination"]["complete"] is True
    assert response.data["total_items"] == record_count


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
async def test_search_traces_rejects_filter_that_cannot_fit_provider_wrapper(extractor_cls: Mock):
    with pytest.raises(claude.HTTPException) as exc_info:
        await claude.search_traces(
            source="local",
            session_id="s" * (claude.TRACE_SEARCH_FILTER_MAX_CHARS + 1),
            name=None,
            document_id=None,
            run_id=None,
            extraction_id=None,
            from_timestamp=None,
            to_timestamp=None,
            offset=0,
            limit=1,
            item_start=0,
            user={"sub": "user-1"},
        )

    assert exc_info.value.status_code == 400
    assert "session_id" in str(exc_info.value.detail)
    extractor_cls.assert_not_called()


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
async def test_search_traces_rejects_encoded_filters_without_chunk_headroom(extractor_cls: Mock):
    encoded_filter = "😀" * claude.TRACE_SEARCH_FILTER_MAX_CHARS
    extractor_cls.return_value.list_traces.side_effect = lambda **kwargs: _search_listing([], kwargs)
    response = await claude.search_traces(source="local", session_id=encoded_filter,
        name=encoded_filter, document_id=encoded_filter, run_id=encoded_filter,
        extraction_id=encoded_filter, from_timestamp=None, to_timestamp=None,
        offset=0, limit=1, item_start=0, user={"sub": "user-1"})
    assert response.data["query"]["session_id"] == encoded_filter
    assert response.data["traces"] == []
    extractor_cls.return_value.list_traces.assert_called_once()


@pytest.mark.asyncio
@patch("src.api.trace_search.TraceExtractor")
async def test_search_traces_oversized_reference_reconstructs_with_forward_progress(extractor_cls: Mock):
    records = _large_search_references(1, oversized=True)
    extractor_cls.return_value.list_traces.side_effect = (
        lambda **kwargs: _search_listing(records, kwargs)
    )
    arguments = {
        "source": "local",
        "session_id": "session-filter",
        "name": None,
        "document_id": None,
        "run_id": None,
        "extraction_id": None,
        "from_timestamp": None,
        "to_timestamp": None,
        "offset": 0,
        "limit": 1,
        "item_start": 0,
        "user": {"sub": "user-1"},
    }
    response = await claude.search_traces(**arguments)
    assert response.data["traces"] == [claude._listed_trace_reference(records[0])]
    assert response.data["pagination"]["complete"] is True
    assert response.data["pagination"]["next_call"] is None


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_claude_langfuse_reconstruction_is_event_paginated(extractor_cls: Mock):
    extractor_cls.return_value.extract_complete_trace.return_value = _trace_data()

    response = await claude.get_langfuse_reconstruction(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
        limit=2,
        offset=1,
        section="events",
    )

    assert response.status == "success"
    assert response.data["summary"]["event_count"] == 5
    assert len(response.data["page"]["items"]) == 2
    assert response.data["page"]["items"][0]["event_id"] == "agent-1"
    assert response.data["page"]["complete"] is False
    assert response.data["page"]["next_call"]["offset"] == 3


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_claude_langfuse_payload_inventory_and_exact_chunk(extractor_cls: Mock):
    extractor_cls.return_value.extract_complete_trace.return_value = _trace_data()

    inventory = await claude.get_langfuse_payloads(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
        sort="chronological",
        limit=10,
        offset=0,
        section="payloads",
    )

    payload_ids = {payload["payload_id"] for payload in inventory.data["page"]["items"]}
    assert "trace:856df16f1752cb53ee43dcb2f5ecfd16:input" in payload_ids
    assert "observation:agent-1:metadata.agent_config" in payload_ids

    exact = await claude.get_langfuse_payload(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
        payload_id="observation:agent-1:metadata.agent_config",
        scope=None,
        observation_id=None,
        field=None,
        start=0,
        max_chars=8,
    )

    assert exact.status == "success"
    assert exact.data["payload"]["serialized"] == '{"agent_'
    assert exact.data["payload"]["truncated"] is True
    assert exact.data["payload"]["next_start"] == 8


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_claude_langfuse_costs_and_duplicates(extractor_cls: Mock):
    extractor_cls.return_value.extract_complete_trace.return_value = _trace_data()

    costs = await claude.get_langfuse_costs(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
        section="observations",
    )
    duplicates = await claude.get_langfuse_duplicates(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
        section="duplicate_groups",
    )

    assert costs.data["summary"]["totals"]["total_tokens"] == 15
    assert duplicates.data["summary"]["duplicate_group_count"] == 1
    assert duplicates.data["page"]["complete"] is True


@pytest.mark.asyncio
@patch("src.api.claude.TraceExtractor")
async def test_claude_model_live_context_uses_preflight_and_generation_inputs(extractor_cls: Mock):
    extractor_cls.return_value.extract_complete_trace.return_value = _trace_data()

    response = await claude.get_model_live_context(
        "856df16f1752cb53ee43dcb2f5ecfd16",
        request=_handler_request(),
        source="local",
    )

    assert response.status == "success"
    model_live = response.data["summary"]
    assert model_live["observed_call_record_count"] == 2
    assert model_live["classification"]["preflight_event_count"] == 1
    assert model_live["classification"]["inferred_generation_count"] == 1
    assert model_live["classification"]["historical_precision"] == (
        "mixed_explicit_and_inferred"
    )
    assert model_live["classification"]["possible_double_count"] is True
    assert model_live["totals_by_classification"]["provider_context_preflight"] == {
        "call_count": 1,
        "total_input_json_chars": 1200,
        "total_estimated_input_tokens": 300,
    }
    assert model_live["totals_by_classification"]["inferred_generation_input"] == {
        "call_count": 1,
        "total_input_json_chars": 11,
        "total_estimated_input_tokens": 3,
    }
    assert response.data["page"] is None
    assert model_live["observability_payloads"]["exact_payload_requires_explicit_lookup"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("handler", ["direct", "refresh"])
@pytest.mark.parametrize("failure_kind", ["scores", "observations", "setup", "missing"])
@patch("src.observability._client")
async def test_cached_owner_extraction_preserves_provider_failure_status(
    reporter, broken, handler, failure_kind,
):
    from src.services.trace_extractor import TraceExtractor

    request = _authorization_request()
    cache = request.app.state.cache_manager
    cache.set(
        "trace-1",
        {
            "raw_trace": {"userId": "curator-1"},
            "analyzer_schema_version": claude.EXTRACTION_TIMELINE_ANALYZER_SCHEMA_VERSION,
        },
        source="local",
    )
    extractor = object.__new__(TraceExtractor)
    extractor.source = "local"
    extractor.client = Mock()
    extractor.get_observations = Mock(return_value=[{"id": "root", "type": "SPAN"}])
    if failure_kind == "missing":
        extractor.get_observations.return_value = []
    elif failure_kind == "observations":
        extractor.get_observations.side_effect = RuntimeError("private-response")
    else:
        extractor.client.api.scores_v3.get_many_v3.side_effect = RuntimeError("private-response")
    if broken:
        reporter.capture_event.side_effect = RuntimeError("reporter down")

    with patch("src.api.claude.TraceExtractor", return_value=extractor) as extractor_cls:
        if failure_kind == "setup":
            extractor_cls.side_effect = ValueError("private-configuration")
        await claude._authorize_claude_trace_request(
            request, user={"sub": "curator-1"},
        )
        extractor_cls.assert_not_called()
        with pytest.raises(HTTPException) as raised:
            if handler == "direct":
                await claude._extract_langfuse_trace_async(request, "trace-1", "local")
            else:
                await claude._ensure_trace_analyzed(
                    "trace-1", request, "local", refresh=True,
                )

    missing = failure_kind == "missing"
    assert raised.value.status_code == (404 if missing else 503)
    assert raised.value.detail == (
        "Trace not found." if missing else "Trace provider is temporarily unavailable."
    )
    assert reporter.capture_event.call_count == (0 if missing else 1)
    assert "private-" not in str(reporter.capture_event.call_args)
    if handler == "refresh":
        assert cache.get("trace-1", source="local") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
@pytest.mark.parametrize("failure_kind", ["scores", "observations", "missing"])
@patch("src.observability._client")
async def test_authorization_reports_provider_failure_once(reporter, broken, failure_kind):
    from src.services.trace_extractor import TraceExtractor

    extractor = object.__new__(TraceExtractor)
    extractor.source = "remote"
    extractor.client = Mock()
    extractor.get_observations = Mock(return_value=[{"id": "root", "type": "SPAN"}])
    if failure_kind == "missing":
        extractor.get_observations.return_value = []
    elif failure_kind == "observations":
        extractor.get_observations.side_effect = RuntimeError("private-response")
    else:
        extractor.client.api.scores_v3.get_many_v3.side_effect = RuntimeError("private-response")
    if broken:
        reporter.capture_event.side_effect = RuntimeError("reporter down")
    with patch("src.api.claude.TraceExtractor", return_value=extractor):
        with pytest.raises(HTTPException) as raised:
            await claude._authorize_claude_trace_request(
                _authorization_request(), user={"sub": "curator-1"},
            )
    assert raised.value.status_code == (404 if failure_kind == "missing" else 503)
    assert reporter.capture_event.call_count == (0 if failure_kind == "missing" else 1)
    assert "private-" not in str(reporter.capture_event.call_args)
