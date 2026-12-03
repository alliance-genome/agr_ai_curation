"""Tests for single-fetch/single-flight caching, analyzer deduplication, tool_calls_rollup, and summary filters."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from src.analyzers.conversation import ConversationAnalyzer
from src.analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer
from src.analyzers.tool_calls import ToolCallAnalyzer
from src.api import auth, claude
from src.services.cache_manager import CacheManager
from src.services.trace_extractor import TraceExtractor


def _build_multi_agent_observations() -> list[dict]:
    """Observations spanning extractor and validator agents with structured tool outcomes."""
    return [
        {
            "id": "root-1",
            "type": "SPAN",
            "name": "curation_run",
            "trace_name": "gene-extraction",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:10Z",
            "input": {"query": "Extract genes"},
            "output": {"response": "Done"},
            "metadata": {},
        },
        {
            "id": "agent-extractor",
            "parentObservationId": "root-1",
            "type": "AGENT",
            "name": "gene_extractor",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:05Z",
            "metadata": {"cost_context": {"agent_name": "gene_extractor"}},
        },
        {
            "id": "gen-ext-1",
            "parentObservationId": "agent-extractor",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-ok-text",
                    "name": "search_document",
                    "arguments": json.dumps({"query": "error rejected failed mutation"}),
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "call_id": "call-rejected-sec",
                    "name": "read_section",
                    "arguments": json.dumps({"section_name": "Methods"}),
                    "status": "completed",
                },
            ],
            "metadata": {},
        },
        {
            "id": "gen-ext-2",
            "parentObservationId": "agent-extractor",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:03Z",
            "endTime": "2026-12-01T00:00:04Z",
            "input": [
                {
                    "type": "function_call_output",
                    "call_id": "call-ok-text",
                    # Scientific text containing words like "error" and "rejected" must NOT be
                    # misclassified as a failed tool call without structured error fields.
                    "output": json.dumps({
                        "status": "ok",
                        "summary": "Found 2 chunks mentioning error bars and rejected null hypothesis",
                    }),
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-rejected-sec",
                    "output": json.dumps({
                        "status": "rejected",
                        "error_code": "section_not_found",
                        "message": "Section 'Methods' not found; use 'Materials and Methods'",
                    }),
                },
            ],
            "output": [],
            "metadata": {},
        },
        {
            "id": "agent-validator",
            "parentObservationId": "root-1",
            "type": "AGENT",
            "name": "gene_validation",
            "startTime": "2026-12-01T00:00:05Z",
            "endTime": "2026-12-01T00:00:09Z",
            "metadata": {
                "attributes.metadata": json.dumps(
                    {"cost_context": {"agent_name": "gene_validation"}}
                )
            },
        },
        {
            "id": "gen-val-1",
            "parentObservationId": "agent-validator",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:06Z",
            "endTime": "2026-12-01T00:00:07Z",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-val-err",
                    "name": "agr_curation_query",
                    "arguments": json.dumps({"symbol": "dpp"}),
                    "status": "completed",
                },
            ],
            "metadata": {},
        },
        {
            "id": "tool-val-1",
            "parentObservationId": "agent-validator",
            "type": "TOOL",
            "name": "agr_curation_query",
            "startTime": "2026-12-01T00:00:07Z",
            "endTime": "2026-12-01T00:00:08Z",
            "level": "ERROR",
            "statusMessage": "Upstream curation API timeout",
            "output": {"status": "error", "error": "Upstream curation API timeout"},
            "metadata": {
                "tool_call_id": "call-val-err",
                "worker_pool_wait_ms": 12.5,
            },
        },
    ]


def _build_extracted_trace(trace_id: str = "trace-single-1") -> dict:
    extractor = object.__new__(TraceExtractor)
    extractor.source = "local"
    extractor.get_observations = Mock(return_value=_build_multi_agent_observations())
    extractor.get_scores = Mock(return_value=[])
    return extractor.extract_complete_trace(trace_id)


def _create_app() -> FastAPI:
    app = FastAPI()
    app.include_router(claude.router, prefix="/api/claude/traces")
    app.dependency_overrides[auth._get_user_from_cookie_impl] = lambda: {"sub": "curator-1"}
    app.state.cache_manager = CacheManager(ttl_hours=1)
    return app


def test_trace_extractor_computes_cost_summary_once():
    extractor = object.__new__(TraceExtractor)
    extractor.source = "local"
    extractor.get_observations = Mock(return_value=_build_multi_agent_observations())
    extractor.get_scores = Mock(return_value=[])

    with patch(
        "src.services.trace_extractor.build_cost_summary",
        wraps=__import__(
            "src.services.langfuse_run_reconstruction", fromlist=["build_cost_summary"]
        ).build_cost_summary,
    ) as cost_spy:
        data = extractor.extract_complete_trace("trace-cost-1")

    assert cost_spy.call_count == 1
    assert "domain_envelope_analysis" in data


@pytest.mark.asyncio
async def test_cold_summary_fetches_once_deduplicates_analyzers_and_warms_langfuse_cache():
    app = _create_app()
    extracted = _build_extracted_trace("trace-cold-1")

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch(
            "src.api.claude.ToolCallAnalyzer.extract_tool_calls",
            wraps=ToolCallAnalyzer.extract_tool_calls,
        ) as tool_calls_spy,
        patch(
            "src.api.claude.ConversationAnalyzer.extract_conversation",
            wraps=ConversationAnalyzer.extract_conversation,
        ) as conversation_spy,
        patch(
            "src.analyzers.domain_envelopes.DomainEnvelopeTraceAnalyzer.analyze",
            wraps=DomainEnvelopeTraceAnalyzer.analyze,
        ) as domain_spy,
    ):
        extractor_cls.return_value.extract_complete_trace.return_value = extracted

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-cold-1/summary")
            tree_resp = await client.get("/api/claude/traces/trace-cold-1/langfuse_tree")

    assert summary_resp.status_code == 200
    assert tree_resp.status_code == 200
    # Cold request reused request.state.authorized_trace_extraction -> 1 Langfuse fetch total,
    # and the subsequent langfuse_tree request reused cache_manager -> 0 additional fetches.
    assert extractor_cls.return_value.extract_complete_trace.call_count == 1
    assert tool_calls_spy.call_count == 1
    assert conversation_spy.call_count == 1
    # domain_envelope_analysis was already computed in extract_complete_trace -> 0 extra runs.
    assert domain_spy.call_count == 0


@pytest.mark.asyncio
async def test_concurrent_cold_requests_coalesce_via_single_flight_and_clean_up_locks():
    app = _create_app()
    extracted = _build_extracted_trace("trace-concurrent-1")
    extract_started = threading.Event()
    release_extract = threading.Event()
    extract_calls = 0
    extract_lock = threading.Lock()

    def _slow_extract(trace_id: str) -> dict:
        nonlocal extract_calls
        with extract_lock:
            extract_calls += 1
        extract_started.set()
        release_extract.wait(timeout=5.0)
        return extracted

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch(
            "src.api.claude.ToolCallAnalyzer.extract_tool_calls",
            wraps=ToolCallAnalyzer.extract_tool_calls,
        ) as tool_calls_spy,
    ):
        extractor_cls.return_value.extract_complete_trace.side_effect = _slow_extract

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tasks = [
                asyncio.create_task(client.get("/api/claude/traces/trace-concurrent-1/summary"))
                for _ in range(4)
            ]
            # Wait until the worker thread starts extraction, proving the event loop stays responsive.
            deadline = time.monotonic() + 3.0
            while not extract_started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert extract_started.is_set()
            # Give sibling tasks a moment to queue on single-flight, then release extraction.
            await asyncio.sleep(0.05)
            release_extract.set()
            responses = await asyncio.gather(*tasks)

    assert all(resp.status_code == 200 for resp in responses)
    assert extract_calls == 1
    assert tool_calls_spy.call_count == 1
    gate = app.state._trace_single_flight
    assert gate._extractions == {}
    assert gate._analysis_locks == {}


@pytest.mark.asyncio
async def test_single_flight_timeout_returns_503_and_cleans_up(monkeypatch):
    monkeypatch.setenv("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", "0.1")
    app = _create_app()
    release_extract = threading.Event()

    def _blocking_extract(trace_id: str) -> dict:
        release_extract.wait(timeout=2.0)
        return _build_extracted_trace(trace_id)

    try:
        with patch("src.api.claude.TraceExtractor") as extractor_cls:
            extractor_cls.return_value.extract_complete_trace.side_effect = _blocking_extract
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                resp = await client.get("/api/claude/traces/trace-slow-1/summary")
        assert resp.status_code == 503
    finally:
        release_extract.set()
        await asyncio.sleep(0.05)

    gate = app.state._trace_single_flight
    assert gate._extractions == {}
    assert gate._analysis_locks == {}


@pytest.mark.asyncio
async def test_summary_exposes_tool_calls_rollup_and_respects_caps(monkeypatch):
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", "1")
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", "24")
    app = _create_app()
    extracted = _build_extracted_trace("trace-rollup-1")

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-rollup-1/summary")

    assert summary_resp.status_code == 200
    rollup = summary_resp.json()["data"]["tool_calls_rollup"]
    assert rollup["total_calls"] == 3
    assert rollup["failed_or_rejected_total"] == 2
    assert rollup["failed_or_rejected_truncated"] is True
    assert len(rollup["failed_or_rejected_calls"]) == 1
    first_failed = rollup["failed_or_rejected_calls"][0]
    assert first_failed["call_id"] == "call-rejected-sec"
    assert first_failed["index"] == 1
    assert first_failed["agent"] == "gene_extractor"
    assert first_failed["tool_name"] == "read_section"
    assert first_failed["status"] == "rejected"
    assert len(first_failed["error_snippet"]) <= 24
    assert first_failed["error_snippet"].endswith("...")

    # Successful call mentioning "error" and "rejected" in prose must have failed_or_rejected == 0.
    by_tool = {row["tool_name"]: row for row in rollup["counts_by_tool"]}
    assert by_tool["search_document"] == {"tool_name": "search_document", "total": 1, "failed_or_rejected": 0}
    assert by_tool["read_section"] == {"tool_name": "read_section", "total": 1, "failed_or_rejected": 1}
    assert by_tool["agr_curation_query"] == {"tool_name": "agr_curation_query", "total": 1, "failed_or_rejected": 1}

    by_agent_tool = {(row["agent"], row["tool_name"]): row for row in rollup["counts_by_agent_and_tool"]}
    assert by_agent_tool[("gene_extractor", "search_document")]["failed_or_rejected"] == 0
    assert by_agent_tool[("gene_extractor", "read_section")]["failed_or_rejected"] == 1
    assert by_agent_tool[("gene_validation", "agr_curation_query")]["failed_or_rejected"] == 1


@pytest.mark.asyncio
async def test_tool_calls_summary_filters_and_preserves_index_agent_and_wait_ms():
    app = _create_app()
    extracted = _build_extracted_trace("trace-filter-1")

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            by_agent = await client.get(
                "/api/claude/traces/trace-filter-1/tool_calls/summary",
                params={"agent": "gene_validation"},
            )
            by_rejected = await client.get(
                "/api/claude/traces/trace-filter-1/tool_calls/summary",
                params={"status": "rejected"},
            )
            by_failed = await client.get(
                "/api/claude/traces/trace-filter-1/tool_calls/summary",
                params={"status": "failed"},
            )
            by_all_bad_paged = await client.get(
                "/api/claude/traces/trace-filter-1/tool_calls/summary",
                params={"status": "failed_or_rejected", "page": 1, "page_size": 1},
            )
            by_tool = await client.get(
                "/api/claude/traces/trace-filter-1/tool_calls/summary",
                params={"tool_name": "search_document"},
            )

    assert by_agent.status_code == 200
    agent_data = by_agent.json()["data"]
    assert agent_data["total_count"] == 3
    assert agent_data["pagination"]["total_items"] == 1
    assert agent_data["filters_applied"] == {"agent": "gene_validation"}
    (val_call,) = agent_data["tool_calls"]
    assert val_call["index"] == 2
    assert val_call["call_id"] == "call-val-err"
    assert val_call["agent"] == "gene_validation"
    assert val_call["worker_pool_wait_ms"] == 12.5

    assert [c["call_id"] for c in by_rejected.json()["data"]["tool_calls"]] == ["call-rejected-sec"]
    assert [c["call_id"] for c in by_failed.json()["data"]["tool_calls"]] == ["call-val-err"]

    paged_data = by_all_bad_paged.json()["data"]
    assert paged_data["pagination"]["total_items"] == 2
    assert paged_data["next_call"] == {
        "trace_id": "trace-filter-1",
        "page": 2,
        "page_size": 1,
        "status": "failed_or_rejected",
    }

    assert [c["call_id"] for c in by_tool.json()["data"]["tool_calls"]] == ["call-ok-text"]
