"""Tests for single-fetch/single-flight caching, analyzer deduplication, tool_calls_rollup, and summary filters."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient

from src.analyzers.conversation import ConversationAnalyzer
from src.analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer
from src.analyzers.tool_calls import ToolCallAnalyzer
from src.api import auth, claude, traces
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


def _build_extracted_trace(trace_id: str = "trace-single-1", observations: list[dict] | None = None) -> dict:
    extractor = object.__new__(TraceExtractor)
    extractor.source = "local"
    extractor.get_observations = Mock(
        return_value=observations if observations is not None else _build_multi_agent_observations()
    )
    extractor.get_scores = Mock(return_value=[])
    return extractor.extract_complete_trace(trace_id)


def _create_app(caller_sub: str = "curator-1") -> FastAPI:
    app = FastAPI()
    app.include_router(claude.router, prefix="/api/claude/traces")
    app.dependency_overrides[auth._get_user_from_cookie_impl] = lambda: {"sub": caller_sub}
    app.state.cache_manager = CacheManager(ttl_hours=1)
    return app


async def _request_cold_analysis(router, trace_id, extracted):
    app = _create_app()
    app.include_router(traces.router, prefix="/api/traces")
    with patch.object(router, "TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            if router is traces:
                response = await client.post("/api/traces/analyze", json={"trace_id": trace_id, "source": "local"})
            else:
                response = await client.get(f"/api/claude/traces/{trace_id}/summary")
        extractor_cls.return_value.extract_complete_trace.assert_called_once_with(trace_id)
    return response, app.state.cache_manager.get(trace_id, source="local")


@pytest.mark.asyncio
async def test_cold_routes_cache_identical_views_from_one_domain_analysis():
    trace_id = "trace-view-parity"
    with patch.object(DomainEnvelopeTraceAnalyzer, "analyze", wraps=DomainEnvelopeTraceAnalyzer.analyze) as analyze:
        extracted = _build_extracted_trace(trace_id)
        entries = []
        for router in (traces, claude):
            response, entry = await _request_cold_analysis(router, trace_id, extracted)
            assert response.status_code == 200
            assert entry["analysis"]["domain_envelope"] == extracted["domain_envelope_analysis"]
            entries.append({k: v for k, v in entry.items() if k not in ("cached_at", "expires_at")})
        analyze.assert_called_once()
    assert entries[0] == entries[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("router", [traces, claude], ids=["traces", "claude"])
@pytest.mark.parametrize("missing", [True, False], ids=["missing", "null"])
async def test_cold_routes_reject_incomplete_domain_analysis(router, missing):
    trace_id = "trace-incomplete"
    extracted = _build_extracted_trace(trace_id)
    if missing:
        del extracted["domain_envelope_analysis"]
    else:
        extracted["domain_envelope_analysis"] = None

    with (
        patch.object(DomainEnvelopeTraceAnalyzer, "analyze", wraps=DomainEnvelopeTraceAnalyzer.analyze) as analyze,
        patch.object(router, "report_failure") as report_failure,
    ):
        response, entry = await _request_cold_analysis(router, trace_id, extracted)
    assert response.status_code == 500
    assert "domain_envelope_analysis" in response.json()["detail"]
    assert entry is None
    analyze.assert_not_called()
    report_failure.assert_called_once_with("analysis", source="local", trace_id=trace_id)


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


def test_domain_envelope_preserves_original_observation_indices_when_skipping_root():
    """Skipping the mirrored root observation must preserve child observations[1] paths."""
    observations = [
        {
            "id": "obs-root",
            "type": "SPAN",
            "trace_name": "domain-index-trace",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:05Z",
            "output": {"response": "Final"},
        },
        {
            "id": "obs-child",
            "parentObservationId": "obs-root",
            "type": "TOOL",
            "name": "stage_gene",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "output": {
                "envelope_id": "env-child-1",
                "domain_pack_id": "agr.test.gene",
                "objects": [
                    {
                        "object_id": "obj-child-1",
                        "object_type": "gene",
                        "payload": {"symbol": "dpp"},
                    }
                ],
            },
        },
    ]
    extracted = _build_extracted_trace("trace-index-1", observations=observations)
    domain_analysis = extracted["domain_envelope_analysis"]
    assert domain_analysis["found"] is True
    assert domain_analysis["envelopes"][0]["source_path"].startswith("observations[1]")
    assert domain_analysis["objects"][0]["source_path"].startswith("observations[1]")


@pytest.mark.asyncio
async def test_cold_summary_fetches_once_deduplicates_analyzers_and_warms_langfuse_cache():
    app = _create_app()
    extracted = _build_extracted_trace("trace-cold-1")

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch(
            "src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls",
            wraps=ToolCallAnalyzer.extract_tool_calls,
        ) as tool_calls_spy,
        patch(
            "src.analyzers.conversation.ConversationAnalyzer.extract_conversation",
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
    assert extractor_cls.return_value.extract_complete_trace.call_count == 1
    assert tool_calls_spy.call_count == 1
    assert conversation_spy.call_count == 1
    assert domain_spy.call_count == 0


@pytest.mark.asyncio
async def test_cached_local_trace_cannot_authorize_or_satisfy_remote_request():
    """Cache entries must be strictly scoped by (effective_source, trace_id)."""
    app = _create_app(caller_sub="curator-1")
    local_trace = _build_extracted_trace("trace-shared-id")
    remote_obs = _build_multi_agent_observations()
    remote_obs[0]["user_id"] = "different-owner"
    remote_trace = _build_extracted_trace("trace-shared-id", observations=remote_obs)

    def _extractor_factory(source: str = "local"):
        mock_ext = Mock()
        mock_ext.extract_complete_trace.return_value = (
            local_trace if source == "local" else remote_trace
        )
        return mock_ext

    with patch("src.api.claude.TraceExtractor", side_effect=_extractor_factory) as extractor_cls:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            # 1. Warm the local cache as curator-1
            local_resp = await client.get(
                "/api/claude/traces/trace-shared-id/summary",
                params={"source": "local"},
            )
            assert local_resp.status_code == 200

            # 2. Request the same trace_id from source="remote" (owned by different-owner):
            # MUST NOT authorize from or return the cached local trace!
            remote_resp = await client.get(
                "/api/claude/traces/trace-shared-id/summary",
                params={"source": "remote"},
            )
            assert remote_resp.status_code == 404

            # 3. Also verify langfuse_tree with source="remote" never reads local cache
            remote_tree = await client.get(
                "/api/claude/traces/trace-shared-id/langfuse_tree",
                params={"source": "remote"},
            )
            assert remote_tree.status_code == 404

    sources_requested = [call.kwargs["source"] for call in extractor_cls.call_args_list]
    assert "local" in sources_requested
    assert "remote" in sources_requested


@pytest.mark.asyncio
async def test_concurrent_cold_requests_coalesce_via_single_flight_and_clean_up_tasks():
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
            "src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls",
            wraps=ToolCallAnalyzer.extract_tool_calls,
        ) as tool_calls_spy,
    ):
        extractor_cls.return_value.extract_complete_trace.side_effect = _slow_extract

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            tasks = [
                asyncio.create_task(client.get("/api/claude/traces/trace-concurrent-1/summary"))
                for _ in range(4)
            ]
            deadline = time.monotonic() + 3.0
            while not extract_started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert extract_started.is_set()
            await asyncio.sleep(0.05)
            release_extract.set()
            responses = await asyncio.gather(*tasks)

    assert all(resp.status_code == 200 for resp in responses)
    assert extract_calls == 1
    assert tool_calls_spy.call_count == 1
    gate = app.state._trace_single_flight
    assert gate._extractions == {}
    assert gate._analyses == {}


@pytest.mark.asyncio
async def test_cancelling_leader_does_not_spawn_duplicate_analyzer_and_waiter_succeeds():
    """Cancelling the leading caller mid-analysis keeps the shielded task running for waiters."""
    app = _create_app()
    extracted = _build_extracted_trace("trace-cancel-1")
    analysis_started = threading.Event()
    release_analysis = threading.Event()
    analysis_calls = 0
    orig_analyze = claude.build_trace_cache_entry

    def _slow_analyze(trace_id: str, trace_data: dict, effective_source: str) -> dict:
        nonlocal analysis_calls
        analysis_calls += 1
        analysis_started.set()
        release_analysis.wait(timeout=5.0)
        return orig_analyze(trace_id, trace_data, effective_source)

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch("src.api.claude.build_trace_cache_entry", side_effect=_slow_analyze),
    ):
        extractor_cls.return_value.extract_complete_trace.return_value = extracted

        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            leader_task = asyncio.create_task(
                client.get("/api/claude/traces/trace-cancel-1/summary")
            )
            deadline = time.monotonic() + 3.0
            while not analysis_started.is_set() and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert analysis_started.is_set()

            waiter_task = asyncio.create_task(
                client.get("/api/claude/traces/trace-cancel-1/summary")
            )
            await asyncio.sleep(0.05)

            # Cancel the leader while the waiter is queued on the shielded single-flight task.
            leader_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await leader_task

            release_analysis.set()
            waiter_resp = await waiter_task

    assert waiter_resp.status_code == 200
    assert analysis_calls == 1
    assert extractor_cls.return_value.extract_complete_trace.call_count == 1
    gate = app.state._trace_single_flight
    assert gate._extractions == {}
    assert gate._analyses == {}


@pytest.mark.asyncio
@patch("src.observability._client")
async def test_single_flight_timeout_reports_failure_returns_503_and_cleans_up(
    reporter,
    monkeypatch,
):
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
        assert reporter.capture_event.call_count == 1
    finally:
        release_extract.set()
        await asyncio.sleep(0.05)

    gate = app.state._trace_single_flight
    assert gate._extractions == {}
    assert gate._analyses == {}


@pytest.mark.asyncio
async def test_summary_exposes_bounded_tool_calls_rollup_for_groups_and_failures(monkeypatch):
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", "1")
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", "24")
    monkeypatch.setenv("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", "2")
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
    assert rollup["tool_group_total"] == 3
    assert rollup["agent_tool_group_total"] == 3
    assert rollup["counts_by_tool_truncated"] is True
    assert rollup["counts_by_agent_and_tool_truncated"] is True
    assert rollup["failed_or_rejected_truncated"] is True
    assert len(rollup["counts_by_tool"]) == 2
    assert len(rollup["counts_by_agent_and_tool"]) == 2
    # Failing/rejected groups rank ahead of successful groups when capped!
    assert {row["tool_name"] for row in rollup["counts_by_tool"]} == {
        "agr_curation_query",
        "read_section",
    }
    assert rollup["next_call"] == {
        "tool": "get_tool_calls_summary",
        "trace_id": "trace-rollup-1",
        "page": 1,
        "page_size": claude.TRACE_REVIEW_PAGE_SIZE,
    }

    assert len(rollup["failed_or_rejected_calls"]) == 1
    first_failed = rollup["failed_or_rejected_calls"][0]
    assert first_failed["call_id"] == "call-rejected-sec"
    assert first_failed["index"] == 1
    assert first_failed["agent"] == "gene_extractor"
    assert first_failed["tool_name"] == "read_section"
    assert first_failed["status"] == "rejected"
    assert len(first_failed["error_snippet"]) <= 24
    assert first_failed["error_snippet"].endswith("...")


@pytest.mark.asyncio
async def test_unified_outcome_for_rejected_and_upstream_error_and_generation_error_isolation():
    """Verify:
    1) Rejected call matches rejected/failed, NOT completed/success, displays status='rejected'.
    2) Tool returning status='upstream_error' is counted as failed_or_rejected, matches failed/upstream_error,
       NOT success, displays status='upstream_error'.
    3) Later GENERATION with level='ERROR' never marks an earlier successful input-history tool call as failed.
    """
    observations = [
        {
            "id": "root-outcome",
            "type": "SPAN",
            "trace_name": "outcome-trace",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:10Z",
            "output": {"response": "Done"},
        },
        {
            "id": "agent-1",
            "parentObservationId": "root-outcome",
            "type": "AGENT",
            "name": "go_annotations",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:09Z",
        },
        {
            "id": "gen-1",
            "parentObservationId": "agent-1",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "output": [
                {
                    "type": "function_call",
                    "call_id": "call-rej",
                    "name": "read_section",
                    "arguments": "{}",
                    "status": "completed",
                },
                {
                    "type": "function_call",
                    "call_id": "call-upstream",
                    "name": "go_api_call",
                    "arguments": "{}",
                    "status": "completed",
                },
            ],
        },
        {
            # Later generation failed at the model layer with level="ERROR", carrying call-good
            # ONLY in its input history. Its generation-level error must NOT taint call-good!
            "id": "gen-2-model-error",
            "parentObservationId": "agent-1",
            "type": "GENERATION",
            "model": "gpt-5",
            "level": "ERROR",
            "statusMessage": "OpenAI rate limit",
            "startTime": "2026-12-01T00:00:03Z",
            "endTime": "2026-12-01T00:00:04Z",
            "input": [
                {
                    "type": "function_call",
                    "call_id": "call-good",
                    "name": "search_document",
                    "arguments": "{}",
                    "status": "completed",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-good",
                    "output": json.dumps({"status": "ok", "summary": "Found 1 hit"}),
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-rej",
                    "output": json.dumps({"status": "rejected", "rejection_reason": "out of scope"}),
                },
                {
                    "type": "function_call_output",
                    "call_id": "call-upstream",
                    "output": json.dumps({"status": "upstream_error", "message": "GO API 503"}),
                },
            ],
            "output": [],
        },
    ]

    app = _create_app()
    extracted = _build_extracted_trace("trace-outcome-1", observations=observations)

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-outcome-1/summary")
            all_calls_resp = await client.get("/api/claude/traces/trace-outcome-1/tool_calls/summary")
            rejected_resp = await client.get(
                "/api/claude/traces/trace-outcome-1/tool_calls/summary",
                params={"status": "rejected"},
            )
            failed_resp = await client.get(
                "/api/claude/traces/trace-outcome-1/tool_calls/summary",
                params={"status": "failed"},
            )
            completed_resp = await client.get(
                "/api/claude/traces/trace-outcome-1/tool_calls/summary",
                params={"status": "completed"},
            )
            success_resp = await client.get(
                "/api/claude/traces/trace-outcome-1/tool_calls/summary",
                params={"status": "success"},
            )
            upstream_resp = await client.get(
                "/api/claude/traces/trace-outcome-1/tool_calls/summary",
                params={"status": "upstream_error"},
            )

    rollup = summary_resp.json()["data"]["tool_calls_rollup"]
    assert rollup["total_calls"] == 3
    assert rollup["failed_or_rejected_total"] == 2
    assert {c["call_id"] for c in rollup["failed_or_rejected_calls"]} == {"call-rej", "call-upstream"}

    # Displayed statuses on ToolCallSummaryItem match canonical effective outcomes.
    displayed = {c["call_id"]: c["status"] for c in all_calls_resp.json()["data"]["tool_calls"]}
    assert displayed == {
        "call-good": "ok",
        "call-rej": "rejected",
        "call-upstream": "upstream_error",
    }

    assert [c["call_id"] for c in rejected_resp.json()["data"]["tool_calls"]] == ["call-rej"]
    assert {c["call_id"] for c in failed_resp.json()["data"]["tool_calls"]} == {
        "call-rej",
        "call-upstream",
    }
    assert [c["call_id"] for c in completed_resp.json()["data"]["tool_calls"]] == []
    assert [c["call_id"] for c in success_resp.json()["data"]["tool_calls"]] == ["call-good"]
    assert [c["call_id"] for c in upstream_resp.json()["data"]["tool_calls"]] == ["call-upstream"]


@pytest.mark.asyncio
async def test_multiple_function_calls_in_one_generation_without_call_id_do_not_collide():
    """Two function items in one generation lacking call_id must get distinct, resolvable selectors."""
    observations = [
        {
            "id": "root-nocallid",
            "type": "SPAN",
            "trace_name": "no-call-id-trace",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:05Z",
            "output": {"response": "Done"},
        },
        {
            "id": "gen-shared-id",
            "parentObservationId": "root-nocallid",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "output": [
                {
                    "type": "function_call",
                    "name": "tool_alpha",
                    "arguments": json.dumps({"arg": "first"}),
                    "status": "failed",
                },
                {
                    "type": "function_call",
                    "name": "tool_beta",
                    "arguments": json.dumps({"arg": "second"}),
                    "status": "failed",
                },
            ],
        },
    ]

    app = _create_app()
    extracted = _build_extracted_trace("trace-nocallid-1", observations=observations)

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-nocallid-1/summary")
            failed_calls = summary_resp.json()["data"]["tool_calls_rollup"]["failed_or_rejected_calls"]
            assert len(failed_calls) == 2
            selector_0 = failed_calls[0]["call_id"]
            selector_1 = failed_calls[1]["call_id"]
            assert selector_0 != selector_1
            assert selector_0 == "index:0"
            assert selector_1 == "index:1"

            detail_0 = await client.get(
                f"/api/claude/traces/trace-nocallid-1/tool_calls/{selector_0}",
                params={"field": "input"},
            )
            detail_1 = await client.get(
                f"/api/claude/traces/trace-nocallid-1/tool_calls/{selector_1}",
                params={"field": "input"},
            )

    assert detail_0.status_code == 200
    assert detail_1.status_code == 200
    assert detail_0.json()["tool_call"]["name"] == "tool_alpha"
    assert '"first"' in detail_0.json()["chunk"]["serialized"]
    assert detail_1.json()["tool_call"]["name"] == "tool_beta"
    assert '"second"' in detail_1.json()["chunk"]["serialized"]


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
    assert {c["call_id"] for c in by_failed.json()["data"]["tool_calls"]} == {
        "call-rejected-sec",
        "call-val-err",
    }

    paged_data = by_all_bad_paged.json()["data"]
    assert paged_data["pagination"]["total_items"] == 2
    assert paged_data["next_call"] == {
        "trace_id": "trace-filter-1",
        "page": 2,
        "page_size": 1,
        "status": "failed_or_rejected",
    }

    assert [c["call_id"] for c in by_tool.json()["data"]["tool_calls"]] == ["call-ok-text"]


@pytest.mark.asyncio
async def test_refresh_enforces_owner_on_refreshed_snapshot():
    """refresh=True must verify the caller owns the newly refreshed trace snapshot."""
    app = _create_app()
    old_trace = _build_extracted_trace("trace-reown-1")
    new_trace = _build_extracted_trace("trace-reown-1")
    new_trace["raw_trace"]["userId"] = "curator-2"

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch(
            "src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events",
            return_value=[],
        ),
    ):
        extractor_cls.return_value.extract_complete_trace.side_effect = [old_trace, new_trace]
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            first_resp = await client.get("/api/claude/traces/trace-reown-1/extraction_timeline")
            assert first_resp.status_code == 200

            refreshed_resp = await client.get(
                "/api/claude/traces/trace-reown-1/extraction_timeline",
                params={"refresh": "true"},
            )

    assert refreshed_resp.status_code == 404
    assert refreshed_resp.json()["detail"] == "Trace not found."


def test_cache_manager_requires_explicit_source_and_isolates_deletes():
    """CacheManager must require explicit source and never fall back or delete across sources."""
    cache = CacheManager(ttl_hours=1)
    cache.set("trace-src-1", {"source": "local", "v": 1}, source="local")
    cache.set("trace-src-1", {"source": "remote", "v": 2}, source="remote")

    with pytest.raises(TypeError):
        cache.get("trace-src-1")  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        cache.delete("trace-src-1")  # type: ignore[call-arg]

    cache.delete("trace-src-1", source="local")
    assert cache.get("trace-src-1", source="local") is None
    assert cache.get("trace-src-1", source="remote")["v"] == 2


@pytest.mark.asyncio
async def test_concurrent_refresh_coalesces_and_waits_for_in_flight_fill():
    """Concurrent refresh=True callers coalesce and wait for an older in-flight fill before publishing."""
    app = _create_app()
    fill_started = threading.Event()
    release_fill = threading.Event()
    refresh_started = threading.Event()
    release_refresh = threading.Event()
    call_count = 0

    old_trace = _build_extracted_trace("trace-ref-race")
    old_trace["raw_trace"]["name"] = "old-snapshot"
    fresh_trace = _build_extracted_trace("trace-ref-race")
    fresh_trace["raw_trace"]["name"] = "fresh-snapshot"

    real_analyze = claude.build_trace_cache_entry

    def _controlled_analyze(trace_id: str, trace_data: dict, effective_source: str) -> dict:
        nonlocal call_count
        call_count += 1
        result = real_analyze(trace_id, trace_data, effective_source)
        if call_count == 1:
            fill_started.set()
            assert release_fill.wait(timeout=5)
        else:
            refresh_started.set()
            assert release_refresh.wait(timeout=5)
        return result

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch("src.api.claude.build_trace_cache_entry", side_effect=_controlled_analyze),
    ):
        extractor_cls.return_value.extract_complete_trace.side_effect = [old_trace, fresh_trace]

        req_fill = SimpleNamespace(
            app=app,
            state=SimpleNamespace(trace_caller_sub="curator-1"),
        )
        req_ref_1 = SimpleNamespace(
            app=app,
            state=SimpleNamespace(trace_caller_sub="curator-1"),
        )
        req_ref_2 = SimpleNamespace(
            app=app,
            state=SimpleNamespace(trace_caller_sub="curator-1"),
        )

        fill_task = asyncio.create_task(
            claude._ensure_trace_analyzed("trace-ref-race", req_fill, source="remote", refresh=False)
        )
        await asyncio.to_thread(fill_started.wait, 5)

        ref_task_1 = asyncio.create_task(
            claude._ensure_trace_analyzed("trace-ref-race", req_ref_1, source="remote", refresh=True)
        )
        ref_task_2 = asyncio.create_task(
            claude._ensure_trace_analyzed("trace-ref-race", req_ref_2, source="remote", refresh=True)
        )
        await asyncio.sleep(0.05)

        # Older fill has not released yet, so refresh must not have started running.
        assert not refresh_started.is_set()
        release_fill.set()
        await asyncio.to_thread(refresh_started.wait, 5)
        release_refresh.set()

        fill_res, ref_res_1, ref_res_2 = await asyncio.gather(fill_task, ref_task_1, ref_task_2)

    assert fill_res["raw_trace"]["name"] == "old-snapshot"
    assert ref_res_1["raw_trace"]["name"] == "fresh-snapshot"
    assert ref_res_2["raw_trace"]["name"] == "fresh-snapshot"
    assert call_count == 2
    assert extractor_cls.return_value.extract_complete_trace.call_count == 2
    cached = app.state.cache_manager.get("trace-ref-race", source="remote")
    assert cached["raw_trace"]["name"] == "fresh-snapshot"


@pytest.mark.asyncio
async def test_authorization_propagates_active_analysis_failure_without_duplicate_extract():
    """Waiters awaiting a failing active analysis during auth must not re-extract."""
    app = _create_app()
    analysis_started = asyncio.Event()
    release_failure = asyncio.Event()

    async def _failing_analysis() -> dict:
        analysis_started.set()
        await release_failure.wait()
        raise HTTPException(status_code=503, detail="Trace provider is temporarily unavailable.")

    gate = claude._TraceSingleFlight()
    app.state._trace_single_flight = gate
    leader_task = asyncio.create_task(
        gate.analyze("trace-fail-wait", "remote", _failing_analysis)
    )
    await analysis_started.wait()

    waiter_entered = asyncio.Event()
    original_wait = gate.wait_for_active_analysis

    async def _tracked_wait(*args, **kwargs):
        waiter_entered.set()
        return await original_wait(*args, **kwargs)

    gate.wait_for_active_analysis = _tracked_wait

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            waiter_task = asyncio.create_task(
                client.get("/api/claude/traces/trace-fail-wait/summary", params={"source": "remote"})
            )
            await asyncio.wait_for(waiter_entered.wait(), timeout=5.0)
            await asyncio.sleep(0)
            release_failure.set()
            waiter_resp = await waiter_task

    with pytest.raises(HTTPException):
        await leader_task

    assert waiter_resp.status_code == 503
    assert waiter_resp.json()["detail"] == "Trace provider is temporarily unavailable."
    extractor_cls.assert_not_called()


@pytest.mark.asyncio
async def test_provider_timeout_reports_failure_once():
    """A TimeoutError raised inside TraceExtractor must be reported once, not twice."""
    app = _create_app()

    with (
        patch("src.api.claude.TraceExtractor") as extractor_cls,
        patch("src.api.claude.report_failure") as report_failure,
    ):
        extractor_cls.return_value.extract_complete_trace.side_effect = TimeoutError("Langfuse read timeout")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.get("/api/claude/traces/trace-provider-timeout/summary")

    assert resp.status_code == 503
    assert report_failure.call_count == 1
    assert report_failure.call_args.args[0] == "extraction"


@pytest.mark.asyncio
async def test_conflicting_tool_error_and_completed_status_resolves_as_error():
    """Explicit failure signals must override a success-like status='completed' everywhere."""
    observations = [
        {
            "id": "root-conflict",
            "type": "SPAN",
            "trace_name": "conflict-trace",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:05Z",
            "output": {"response": "Done"},
        },
        {
            "id": "call-err-completed",
            "parentObservationId": "root-conflict",
            "type": "TOOL",
            "name": "query_service",
            "level": "ERROR",
            "statusMessage": "Downstream error",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "input": {"query": "test"},
            "output": {"status": "completed", "detail": "partial"},
        },
        {
            "id": "call-503-completed",
            "parentObservationId": "root-conflict",
            "type": "TOOL",
            "name": "query_service",
            "startTime": "2026-12-01T00:00:02Z",
            "endTime": "2026-12-01T00:00:03Z",
            "input": {"query": "test2"},
            "output": {"status": "completed", "status_code": 503},
        },
    ]

    app = _create_app()
    extracted = _build_extracted_trace("trace-conflict-1", observations=observations)

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-conflict-1/summary")
            all_resp = await client.get("/api/claude/traces/trace-conflict-1/tool_calls/summary")
            completed_resp = await client.get(
                "/api/claude/traces/trace-conflict-1/tool_calls/summary",
                params={"status": "completed"},
            )
            success_resp = await client.get(
                "/api/claude/traces/trace-conflict-1/tool_calls/summary",
                params={"status": "success"},
            )
            failed_resp = await client.get(
                "/api/claude/traces/trace-conflict-1/tool_calls/summary",
                params={"status": "failed"},
            )

    rollup = summary_resp.json()["data"]["tool_calls_rollup"]
    assert rollup["total_calls"] == 2
    assert rollup["failed_or_rejected_total"] == 2
    assert {c["status"] for c in rollup["failed_or_rejected_calls"]} == {"error"}

    displayed = {c["call_id"]: c["status"] for c in all_resp.json()["data"]["tool_calls"]}
    assert displayed == {
        "call-err-completed": "error",
        "call-503-completed": "error",
    }
    assert completed_resp.json()["data"]["tool_calls"] == []
    assert success_resp.json()["data"]["tool_calls"] == []
    assert {c["call_id"] for c in failed_resp.json()["data"]["tool_calls"]} == {
        "call-err-completed",
        "call-503-completed",
    }


@pytest.mark.asyncio
async def test_selector_collisions_with_literal_index_and_sha256_ids():
    """Literal index:/sha256: IDs must never collide with generated index: selectors."""
    observations = [
        {
            "id": "root-sel",
            "type": "SPAN",
            "trace_name": "selector-collision-trace",
            "user_id": "curator-1",
            "is_root_observation": True,
            "startTime": "2026-12-01T00:00:00Z",
            "endTime": "2026-12-01T00:00:05Z",
            "output": {"response": "Done"},
        },
        {
            "id": "gen-shared",
            "parentObservationId": "root-sel",
            "type": "GENERATION",
            "model": "gpt-5",
            "startTime": "2026-12-01T00:00:01Z",
            "endTime": "2026-12-01T00:00:02Z",
            "output": [
                {
                    "type": "function_call",
                    "name": "tool_0",
                    "arguments": json.dumps({"slot": 0}),
                    "status": "failed",
                },
                {
                    "type": "function_call",
                    "name": "tool_1",
                    "arguments": json.dumps({"slot": 1}),
                    "status": "failed",
                },
                {
                    "type": "function_call",
                    "call_id": "index:0",
                    "name": "tool_2_literal_index",
                    "arguments": json.dumps({"slot": 2}),
                    "status": "failed",
                },
                {
                    "type": "function_call",
                    "call_id": "sha256:deadbeef",
                    "name": "tool_3_literal_sha",
                    "arguments": json.dumps({"slot": 3}),
                    "status": "failed",
                },
            ],
        },
    ]

    app = _create_app()
    extracted = _build_extracted_trace("trace-sel-1", observations=observations)

    with patch("src.api.claude.TraceExtractor") as extractor_cls:
        extractor_cls.return_value.extract_complete_trace.return_value = extracted
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            summary_resp = await client.get("/api/claude/traces/trace-sel-1/summary")
            failed_calls = summary_resp.json()["data"]["tool_calls_rollup"]["failed_or_rejected_calls"]
            selectors = [c["call_id"] for c in failed_calls]
            assert selectors == ["index:0", "index:1", "index:2", "index:3"]

            for expected_slot, selector in enumerate(selectors):
                detail = await client.get(
                    f"/api/claude/traces/trace-sel-1/tool_calls/{selector}",
                    params={"field": "input"},
                )
                assert detail.status_code == 200
                assert f'"slot": {expected_slot}' in detail.json()["chunk"]["serialized"]


def test_domain_envelope_cap_applies_after_skipping_mirrored_root():
    """Skipping the mirrored root observation must not consume one of the 500 observation slots."""
    from src.analyzers.domain_envelopes import DomainEnvelopeTraceAnalyzer

    observations = [
        {"id": "obs-root", "type": "SPAN", "output": {"raw": "root"}},
    ]
    for idx in range(1, 500):
        observations.append({"id": f"obs-{idx}", "type": "SPAN", "output": {"ok": idx}})
    observations.append(
        {
            "id": "obs-500",
            "type": "SPAN",
            "name": "tail_envelope",
            "output": {
                "envelope_id": "env-500",
                "envelope_revision": "1",
                "domain_pack_id": "agr.alliance.gene_expression",
                "objects": [{"object_id": "obj-500"}],
            },
        }
    )

    result = DomainEnvelopeTraceAnalyzer.analyze(
        trace={"id": "trace-cap-500", "rootObservationId": "obs-root"},
        observations=observations,
        skip_observation_ids=["obs-root"],
    )

    envelopes = result["envelopes"]
    assert len(envelopes) == 1
    assert envelopes[0]["envelope_id"] == "env-500"
    assert envelopes[0]["source_path"].startswith("observations[500]")

