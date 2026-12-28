import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException

from src import observability
from src.analyzers.conversation import ConversationAnalyzer
from src.analyzers.extraction_timeline import ExtractionTimelineAnalyzer
from src.api import claude, traces
from src.api.extraction_timeline_helpers import load_extraction_timeline_context
from src.models.requests import AnalyzeTraceRequest
from src.services.cache_manager import CacheManager


class ExtractionDiagnosticReportTests(unittest.IsolatedAsyncioTestCase):
    @patch("src.api.claude._ensure_trace_analyzed", new_callable=AsyncMock)
    @patch("src.api.traces._get_or_analyze_trace_export", return_value=({}, "cached", True))
    @patch("src.observability._client")
    async def test_sibling_listing_failure_reports_once_and_propagates(self, client, _cached, _analyze):
        session_id = "private-session"
        failure = RuntimeError("private-provider-body")
        options: dict[str, Any] = dict(
            source="remote", session_id=session_id, include_sibling_traces=True,
            feedback_id=None, tool_name="private-query", user={"sub": "private-user"},
        )
        for api in (traces, claude):
            for reporter_raises in (False, True):
                with (
                    self.subTest(api=api.__name__, reporter_raises=reporter_raises),
                    patch.object(api, "TraceExtractor") as extractor_cls,
                    patch.object(observability, "report_failure", wraps=observability.report_failure) as report,
                ):
                    listing = extractor_cls.return_value.list_session_traces
                    listing.side_effect = failure
                    client.reset_mock()
                    if reporter_raises:
                        report.side_effect = RuntimeError("private-reporter-error")
                    with self.assertRaises(RuntimeError) as raised:
                        if api is traces:
                            await traces.get_trace_view(
                                "private-trace", "extraction_timeline", self._make_request(), **options,
                            )
                        else:
                            await claude.get_extraction_diagnostic_report(
                                "private-trace", self._make_request(), **options,
                            )
                    self.assertIs(raised.exception, failure)
                    listing.assert_called_once_with(session_id)
                    report.assert_called_once_with("session_listing", source="remote", session_id=session_id)
                    if not reporter_raises:
                        client.capture_event.assert_called_once()
                        event = client.capture_event.call_args.args[0]
                        self.assertEqual(event["tags"]["operation"], "session_listing")
                        self.assertEqual(event["contexts"]["trace_review"], {
                            "session_id_hash": hashlib.sha256(session_id.encode()).hexdigest(),
                        })
                        self.assertNotIn("private-", str(event))

    @patch("src.observability._client")
    @patch("src.api.claude.TraceExtractor")
    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events", return_value=[])
    async def test_claude_analysis_failures_report_without_changing_results(
        self, _events, extractor_cls, reporter,
    ):
        trace_id = "private-trace-id"
        for stage in ("analyzer", "cache"):
            for capture_fails in (False, True):
                for stored_feedback in (False, True):
                    with self.subTest(stage=stage, capture_fails=capture_fails,
                                      stored_feedback=stored_feedback):
                        request = self._make_request()
                        trace_data = self._make_trace_data(trace_id)
                        trace_data["raw_trace"]["input"] = "private-trace-content"
                        extractor_cls.return_value.extract_complete_trace.return_value = trace_data
                        reporter.reset_mock()
                        reporter.capture_event.side_effect = (
                            RuntimeError("private-capture-error") if capture_fails else None
                        )
                        target = (
                            ConversationAnalyzer if stage == "analyzer"
                            else request.app.state.cache_manager
                        )
                        method = "extract_conversation" if stage == "analyzer" else "set"
                        artifacts = {"trace_data": {"trace_id": trace_id}}
                        with patch.object(target, method, side_effect=RuntimeError("private-error")):
                            if stored_feedback:
                                context = await load_extraction_timeline_context(
                                    trace_id=trace_id, feedback_id="private-feedback",
                                    include_sibling_traces=False,
                                    load_cached_data=lambda: claude._ensure_trace_analyzed(
                                        trace_id, request, source="local",
                                    ),
                                    load_sibling_trace_ids=Mock(),
                                    load_sibling_cached_data=AsyncMock(),
                                    fallback_exceptions=(HTTPException,),
                                    authorized_feedback_artifacts=artifacts,
                                )
                                self.assertEqual(context.cached_data, {
                                    "raw_trace": {"id": trace_id, "name": "Stored feedback trace artifact"},
                                    "observations": [],
                                })
                                self.assertIs(context.feedback_artifacts, artifacts)
                            else:
                                with self.assertRaises(HTTPException) as caught:
                                    await claude._ensure_trace_analyzed(trace_id, request, source="local")
                                self.assertEqual(caught.exception.status_code, 500)
                                self.assertEqual(caught.exception.detail, "Error analyzing trace: private-error")
                        reporter.capture_event.assert_called_once()
                        event = reporter.capture_event.call_args.args[0]
                        self.assertEqual(event, {
                            "level": "error",
                            "message": "TraceReview analysis failed",
                            "fingerprint": ["trace_review", "analysis"],
                            "tags": {"component": "trace_review", "operation": "analysis", "source": "local"},
                            "contexts": {"trace_review": {
                                "trace_id_hash": hashlib.sha256(trace_id.encode()).hexdigest(),
                            }},
                        })
                        self.assertNotIn("private-", str(reporter.capture_event.call_args))

    @patch("src.observability._client")
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_extraction_failure_is_not_reported_as_analysis(self, extractor_cls, reporter):
        extractor_cls.return_value.extract_complete_trace.side_effect = RuntimeError("private-error")
        with self.assertRaises(HTTPException) as caught:
            await claude._ensure_trace_analyzed("private-trace", self._make_request(), source="local")
        self.assertEqual(caught.exception.status_code, 503)
        reporter.capture_event.assert_called_once()
        self.assertEqual(reporter.capture_event.call_args.args[0]["tags"]["operation"], "extraction")
        self.assertNotIn("private-", str(reporter.capture_event.call_args))

    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events", return_value=[])
    async def test_group_context_views_use_only_canonical_opaque_ids(self, _events):
        for metadata, expected_groups in (
            ({"active_groups": ["group-alpha", "WB"]}, ["group-alpha", "WB"]),
            ({"active_groups": ["group-alpha"], "active_mods": ["MGI"]}, ["group-alpha"]),
            ({"active_groups": [], "active_mods": ["MGI"]}, []),
            ({"active_groups": None, "active_mods": ["MGI"]}, []),
            ({"active_mods": ["MGI"]}, []),
            ({}, []),
        ):
            for api in (traces, claude):
                with self.subTest(metadata=metadata, api=api.__name__):
                    request = self._make_request()
                    trace_data = self._make_trace_data()
                    trace_data["raw_trace"]["metadata"] = metadata
                    kwargs: dict[str, Any] = {"source": "auto"}
                    if api is claude:
                        kwargs["section"] = "active_groups"
                    else:
                        kwargs["refresh"] = False

                    with patch.object(api, "TraceExtractor") as extractor_cls:
                        extractor_cls.return_value.extract_complete_trace.return_value = trace_data
                        if api is traces:
                            await traces.analyze_trace(
                                AnalyzeTraceRequest(trace_id="trace-extraction-123", source="auto"),
                                request,
                            )
                        response = await api.get_trace_view(
                            "trace-extraction-123", "group_context", request, **kwargs,
                        )

                    expected_context = {
                        "active_groups": expected_groups,
                        "injection_active": bool(expected_groups),
                        "group_count": len(expected_groups),
                    }
                    if api is claude:
                        self.assertEqual(response.data["page"]["items"], expected_groups)
                    else:
                        self.assertEqual(response["data"], expected_context)
                    cached = request.app.state.cache_manager.get("trace-extraction-123", source="local")
                    self.assertEqual(cached["analysis"]["group_context"], expected_context)
                    self.assertEqual(cached["analysis"]["trace_summary"]["group_context"], expected_context)

    @patch("src.observability._client")
    @patch("src.api.claude._ensure_trace_analyzed", new_callable=AsyncMock)
    @patch("src.api.claude.TraceExtractor")
    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events", return_value=[])
    async def test_claude_sibling_views_propagate_partial_discovery(self, _events, extractor_cls, analyze, client):
        analyze.return_value = self._make_trace_data()
        meta = {"complete": False, "truncated": True, "stop_reason": "observation_limit"}
        extractor_cls.return_value.list_session_traces.return_value = {
            "meta": meta,
            "traces": [
                {"id": "trace-extraction-123", "userId": "user-1"},
                {"id": "allowed-sibling", "userId": "user-1"},
                {"id": "other-user-sibling", "userId": "user-2"},
            ],
        }
        for endpoint in (claude.get_extraction_timeline, claude.get_extraction_diagnostic_report, claude.get_evidence_revisions):
            with self.subTest(endpoint=endpoint.__name__):
                analyze.reset_mock()
                kwargs: dict[str, Any] = dict(
                    source="remote", session_id="session-1", feedback_id=None,
                    include_sibling_traces=True, refresh=False, tool_name=None,
                    event_type=None, candidate_id=None,
                    user={"sub": "user-1", "email": "curator@example.org"},
                )
                if endpoint is not claude.get_evidence_revisions:
                    kwargs.update(include_raw_args=False, include_raw_outputs=False)
                response = await endpoint("trace-extraction-123", self._make_request(), **kwargs)
                self.assertEqual(response.data["filters"]["session_discovery"], meta)
                self.assertEqual([call.args[0] for call in analyze.call_args_list], ["trace-extraction-123", "allowed-sibling"])
                client.capture_event.assert_not_called()

    @patch("src.api.claude._ensure_trace_analyzed", new_callable=AsyncMock)
    @patch.object(ExtractionTimelineAnalyzer, "load_durable_events")
    async def test_claude_extraction_views_page_reranks_in_timeline_order(self, events, analyze):
        analyze.return_value = self._make_trace_data()
        events.return_value = [
            {"event_id": "last", "sequence": 3, "event_type": "document_search.rerank",
             "metadata": {"outcome": "provider_failure", "input_tokens": None}},
            {"event_id": "other", "sequence": 2, "event_type": "tool_call.completed"},
            {"event_id": "first", "sequence": 1, "event_type": "document_search.rerank",
             "metadata": {"outcome": "completed", "kept_count": 0, "request_id": "private-id"}},
        ]
        context = dict(request=self._make_request(), source="local", user={"sub": "user-1"})
        query: dict[str, Any] = dict(
            trace_id="trace-extraction-123", session_id=None, feedback_id=None,
            include_sibling_traces=False, refresh=False, include_raw_args=False,
            include_raw_outputs=False, tool_name=None, candidate_id=None, limit=1,
        )
        section = "document_search_rerank"
        for endpoint in (claude.get_extraction_timeline, claude.get_extraction_diagnostic_report):
            with self.subTest(endpoint=endpoint.__name__):
                inventory = await endpoint(**context, **query, event_type="document_search.rerank")
                self.assertIsNone(inventory.data["page"])
                self.assertNotIn(section, inventory.data["summary"])
                collections = {item["section"]: item for item in inventory.data["collections"]}
                self.assertEqual(collections[section]["total_items"], 2)

                first = await endpoint(**context, **collections[section]["next_call"])
                self.assertNotIn(section, first.data["summary"])
                page = first.data["page"]
                self.assertEqual(page["section"], section)
                self.assertEqual(len(page["items"]), 1)
                self.assertEqual(page["items"][0]["rerank"], {"outcome": "completed", "kept_count": 0})
                self.assertEqual(page["next_call"]["event_type"], "document_search.rerank")
                last = await endpoint(**context, **page["next_call"])
                self.assertEqual(
                    last.data["page"]["items"][0]["rerank"],
                    {"outcome": "provider_failure", "input_tokens": None},
                )
                self.assertIsNone(last.data["page"]["next_call"])

                timeline = await endpoint(**context, **query, event_type=None, section="timeline")
                self.assertEqual(timeline.data["page"]["items"], page["items"])
                self.assertNotIn(section, timeline.data["summary"])
                other = await endpoint(**context, **query, event_type="tool_call.completed")
                self.assertNotIn(section, [item["section"] for item in other.data["collections"]])

    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events", return_value=[])
    async def test_both_apis_honor_transient_ttl_without_changing_stable_cache(self, _events):
        for configured, transient_seconds in ((None, 15), ("47", 47), ("0", 1)):
            for api in (traces, claude):
                for stable in (False, True):
                    with self.subTest(configured=configured, api=api.__name__, stable=stable):
                        request = self._make_request()
                        trace_data = self._make_trace_data()
                        trace_data["raw_trace"]["output"] = {"answer": "done"} if stable else None
                        with patch.dict(os.environ):
                            os.environ.pop("TRACE_REVIEW_TRANSIENT_CACHE_TTL_SECONDS", None)
                            if configured is not None:
                                os.environ["TRACE_REVIEW_TRANSIENT_CACHE_TTL_SECONDS"] = configured
                            with patch.object(api, "TraceExtractor") as extractor_cls:
                                extractor_cls.return_value.extract_complete_trace.return_value = trace_data
                                if api is traces:
                                    await traces.analyze_trace(
                                        AnalyzeTraceRequest(trace_id="trace-extraction-123", source="local"), request,
                                    )
                                else:
                                    await claude._ensure_trace_analyzed("trace-extraction-123", request, source="local")
                        cache = request.app.state.cache_manager
                        cached = cache.get("trace-extraction-123", source="local")
                        self.assertIsNotNone(cached)
                        duration = (datetime.fromisoformat(cached["expires_at"]) -
                                    datetime.fromisoformat(cached["cached_at"])).total_seconds()
                        self.assertEqual(duration, 3600 if stable else transient_seconds)
                        self.assertEqual(cache.get_status("trace-extraction-123", source="local"), "stable" if stable else "transient")

    def _make_request(self) -> Any:
        cache_manager = CacheManager(ttl_hours=1)
        return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(cache_manager=cache_manager)))

    def _make_trace_data(self, trace_id="trace-extraction-123"):
        return {
            "domain_envelope_analysis": {"found": False, "summary": {}},
            "raw_trace": {
                "id": trace_id,
                "name": "gene expression extraction",
                "timestamp": "2026-05-29T00:00:00Z",
                "input": {"message": "Extract gene expression."},
                "metadata": {},
                "output": {"answer": "done"},
            },
            "observations": [],
            "scores": [],
            "trace_id_short": trace_id[:8],
            "metadata": {
                "trace_name": "gene expression extraction",
                "duration_seconds": 2.0,
                "total_cost": 0.0,
                "total_tokens": 0,
                "observation_count": 0,
                "score_count": 0,
                "timestamp": "2026-05-29T00:00:00Z",
            },
        }

    @patch("src.api.claude._ensure_trace_analyzed", new_callable=AsyncMock)
    async def test_claude_generic_view_returns_group_context(
        self,
        ensure_trace_analyzed: AsyncMock,
    ):
        group_context = {
            "active_groups": ["WB"],
            "injection_active": True,
            "group_count": 1,
        }
        ensure_trace_analyzed.return_value = {
            "analysis": {"group_context": group_context}
        }

        response = await claude.get_trace_view(
            "trace-group-context",
            "group_context",
            self._make_request(),
            source="auto",
            section="active_groups",
        )

        self.assertEqual(response.status, "success")
        self.assertEqual(response.data["page"]["items"], ["WB"])
        self.assertEqual(response.data["collections"][0]["section"], "active_groups")

    def test_diagnostic_report_summarizes_reasoning_validation_and_timeline(self):
        timeline = {
            "schema_version": "extraction_timeline_analyzer.v1",
            "trace_id": "trace-report",
            "event_count": 3,
            "durable_event_count": 2,
            "reasoning_summary": {
                "status": "present",
                "summaries": ["Checked evidence and resolver output."],
            },
            "timeline": [
                {"event_type": "model.reasoning_summary.output", "validation": {}},
                {"event_type": "specialist_tool_call.completed", "validation": {"status": "ok"}},
                {
                    "event_type": "validation.failure",
                    "validation": {"status": "needs_patch", "errors": [{"message": "missing evidence"}]},
                },
            ],
        }

        report = ExtractionTimelineAnalyzer.diagnostic_report(timeline)

        self.assertEqual(report["summary"]["event_count"], 3)
        self.assertEqual(report["summary"]["tool_event_count"], 1)
        self.assertEqual(report["summary"]["validation_failure_count"], 1)
        self.assertEqual(report["summary"]["reasoning_summary_status"], "present")
        self.assertEqual(len(report["validation_failures"]), 1)
        self.assertEqual(report["timeline"], timeline["timeline"])

    def test_diagnostic_report_preserves_concise_structured_tool_output(self):
        timeline = {
            "schema_version": "extraction_timeline_analyzer.v1",
            "trace_id": "trace-report",
            "event_count": 1,
            "durable_event_count": 1,
            "reasoning_summary": {"status": "unavailable", "summaries": []},
            "timeline": [
                {
                    "event_type": "specialist_tool_call.completed",
                    "tool_name": "resolve_domain_field_term",
                    "output": "status: ok; summary: Resolved FBbt term.",
                    "validation": {},
                }
            ],
        }

        report = ExtractionTimelineAnalyzer.diagnostic_report(timeline)

        self.assertEqual(report["summary"]["tool_event_count"], 1)
        self.assertEqual(
            report["timeline"][0]["output"],
            "status: ok; summary: Resolved FBbt term.",
        )

    async def test_timeline_context_logs_sibling_cached_data_load_failures(self):
        async def load_cached_data():
            return self._make_trace_data("trace-extraction-123")

        async def load_sibling_cached_data(_trace_id: str):
            raise RuntimeError("langfuse sibling unavailable")

        with self.assertLogs("src.api.extraction_timeline_helpers", level="DEBUG") as captured:
            context = await load_extraction_timeline_context(
                trace_id="trace-extraction-123",
                feedback_id=None,
                include_sibling_traces=True,
                load_cached_data=load_cached_data,
                load_sibling_trace_ids=lambda: (["trace-sibling-456"], {"complete": True}),
                load_sibling_cached_data=load_sibling_cached_data,
                fallback_exceptions=(RuntimeError,),
            )

        self.assertEqual(context.sibling_trace_ids, ["trace-sibling-456"])
        self.assertEqual(context.sibling_cached_data_by_trace_id, {})
        self.assertIn("trace-extraction-123", captured.output[0])
        self.assertIn("trace-sibling-456", captured.output[0])

    @patch("src.analyzers.agent_config.AgentConfigAnalyzer.extract_agent_configs", return_value={})
    @patch("src.analyzers.document_hierarchy.DocumentHierarchyAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.trace_summary.TraceSummaryAnalyzer.analyze",
        return_value={"has_errors": False, "domain_envelope": {"found": False, "summary": {}}},
    )
    @patch("src.analyzers.agent_context.AgentContextAnalyzer.analyze", return_value={})
    @patch("src.analyzers.token_analysis.TokenAnalysisAnalyzer.analyze", return_value={})
    @patch("src.analyzers.pdf_citations.PDFCitationsAnalyzer.analyze", return_value={})
    @patch("src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls", return_value={"total_count": 0, "unique_tools": [], "tool_calls": [], "duplicates": {}})
    @patch("src.analyzers.conversation.ConversationAnalyzer.extract_conversation", return_value={"user_input": "Question", "assistant_response": "N/A"})
    @patch("src.api.traces.TraceExtractor")
    async def test_trace_review_endpoint_renders_extraction_timeline_and_refreshes_stale_cache(
        self,
        extractor_cls: Mock,
        _conversation: Mock,
        _tool_calls: Mock,
        _pdf_citations: Mock,
        _token_analysis: Mock,
        _agent_context: Mock,
        _trace_summary: Mock,
        _document_hierarchy: Mock,
        _agent_configs: Mock,
    ):
        request = self._make_request()
        request.app.state.cache_manager.set(
            "trace-extraction-123",
            {
                "analyzer_schema_version": "extraction_timeline_analyzer.v10",
                "analysis": {"summary": {"trace_id": "trace-extraction-123"}},
            },
            source="local",
        )
        extractor_cls.return_value.extract_complete_trace.return_value = self._make_trace_data()

        analyze_response = await traces.analyze_trace(
            AnalyzeTraceRequest(trace_id="trace-extraction-123", source="auto"),
            request,
        )
        extractor_cls.assert_called_once_with(source="local")
        view_response = await traces.get_trace_view(
            "trace-extraction-123",
            "extraction_timeline",
            request,
            source="auto",
            refresh=False,
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        self.assertEqual(analyze_response["status"], "success")
        self.assertEqual(view_response["view"], "extraction_timeline")
        self.assertEqual(view_response["data"]["schema_version"], "extraction_timeline_analyzer.v11")
        self.assertEqual(view_response["data"]["reasoning_summary"]["status"], "unavailable")

    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events")
    async def test_trace_review_endpoint_renders_evidence_revisions_view(
        self,
        load_durable_events: Mock,
    ):
        request = self._make_request()
        request.app.state.cache_manager.set(
            "trace-extraction-123",
            {
                "analyzer_schema_version": traces.EXTRACTION_TIMELINE_ANALYZER_SCHEMA_VERSION,
                "raw_trace": {"id": "trace-extraction-123", "name": "gene expression extraction"},
                "observations": [],
                "cached_at": "2026-06-08T00:00:00Z",
            },
            source="local",
        )
        load_durable_events.return_value = [
            {
                "schema_version": "extraction_trace_event.v1",
                "event_type": "evidence.summary",
                "event_id": "evt-evidence",
                "sequence": 1,
                "trace_id": "trace-extraction-123",
                "observation_id": "obs-root",
                "domain_pack_id": "agr.alliance.gene_expression",
                "tool_call_id": "call-record-evidence",
                "input_summary": {},
                "output_summary": {
                    "preview": {
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-1",
                                "verified_quote": "Updated exact quote.",
                                "evidence_revision_history": [
                                    {
                                        "revision": 1,
                                        "previous_source": {
                                            "verified_quote": "Earlier broad quote."
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                    "bounded": True,
                },
                "validation": {},
                "metadata": {"tool_name": "record_evidence"},
                "timestamp": "2026-06-08T00:00:01Z",
            }
        ]

        response = await traces.get_trace_view(
            "trace-extraction-123",
            "evidence_revisions",
            request,
            source="auto",
            session_id=None,
            feedback_id=None,
            include_sibling_traces=False,
            refresh=False,
            include_raw_args=False,
            include_raw_outputs=False,
            tool_name=None,
            event_type=None,
            candidate_id=None,
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        self.assertEqual(response["view"], "evidence_revisions")
        self.assertIsNotNone(response["cached_at"])
        self.assertEqual(response["data"]["schema_version"], "evidence_revisions.v1")
        self.assertEqual(response["data"]["summary"]["revision_count"], 1)

    @patch(
        "src.api.extraction_timeline_helpers.fetch_feedback_trace_artifacts",
        return_value={
            "status": "available",
            "trace_data": {
                "captured_at": "2026-05-29T00:00:00Z",
                "traces": [
                    {
                        "trace_id": "trace-extraction-123",
                        "timestamp": "2026-05-29T00:00:01Z",
                        "tool_calls": [{"name": "resolve_domain_field_term", "status": "ok"}],
                    },
                    {
                        "trace_id": "trace-sibling-456",
                        "timestamp": "2026-05-29T00:00:02Z",
                        "tool_calls": [{"name": "validate_gene_expression_candidate", "status": "ok"}],
                    },
                ],
            },
        },
    )
    @patch("src.api.traces.TraceExtractor")
    async def test_trace_review_endpoint_expands_feedback_artifact_siblings_when_langfuse_unavailable(
        self,
        extractor_cls: Mock,
        _feedback_artifacts: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.side_effect = RuntimeError("langfuse down")

        response = await traces.get_trace_view(
            "trace-extraction-123",
            "extraction_timeline",
            request,
            source="auto",
            feedback_id="feedback-123",
            session_id=None,
            include_sibling_traces=True,
            refresh=False,
            include_raw_args=False,
            include_raw_outputs=False,
            tool_name=None,
            event_type=None,
            candidate_id=None,
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        self.assertEqual(response["view"], "extraction_timeline")
        self.assertEqual(response["data"]["feedback_artifact_event_count"], 2)
        self.assertIsNone(response["data"]["query"]["session_discovery"])
        self.assertEqual(response["data"]["sibling_trace_ids"], ["trace-sibling-456"])
        self.assertEqual(
            [item["event_trace_id"] for item in response["data"]["timeline"]],
            ["trace-extraction-123", "trace-sibling-456"],
        )

    @patch("src.observability._client")
    @patch("src.api.traces.TraceExtractor")
    async def test_trace_review_endpoint_expands_sibling_langfuse_observations(
        self,
        extractor_cls: Mock,
        client: Mock,
    ):
        request = self._make_request()

        def trace_data_for(requested_trace_id: str):
            trace_data = self._make_trace_data(requested_trace_id)
            if requested_trace_id == "trace-sibling-456":
                trace_data["observations"] = [
                    {
                        "id": "gen-sibling",
                        "type": "GENERATION",
                        "startTime": "2026-05-29T00:00:02Z",
                        "model": "gpt-5.4-mini",
                        "input": [
                            {
                                "type": "function_call",
                                "call_id": "call-sibling-resolve",
                                "name": "resolve_domain_field_term",
                                "arguments": json.dumps({"candidate_id": "gex-candidate-2"}),
                                "status": "completed",
                            },
                            {
                                "type": "function_call_output",
                                "call_id": "call-sibling-resolve",
                                "output": json.dumps({"status": "ok"}),
                            },
                        ],
                        "output": {},
                    }
                ]
                trace_data["metadata"]["observation_count"] = 1
            return trace_data

        extractor = extractor_cls.return_value
        extractor.extract_complete_trace.side_effect = trace_data_for
        extractor.list_session_traces.return_value = {
            "meta": {"complete": False, "truncated": True, "stop_reason": "request_limit"},
            "traces": [
                {"id": "trace-extraction-123"},
                {"id": "trace-sibling-456"},
            ]
        }

        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.dict(os.environ, {"EXTRACTION_TRACE_EVENT_DIR": tmpdir}):
                response = await traces.get_trace_view(
                    "trace-extraction-123",
                    "extraction_timeline",
                    request,
                    source="auto",
                    session_id="session-123",
                    feedback_id=None,
                    include_sibling_traces=True,
                    refresh=False,
                    include_raw_args=False,
                    include_raw_outputs=False,
                    tool_name=None,
                    event_type=None,
                    candidate_id=None,
                    user={"sub": "user-1", "email": "curator@example.org"},
                )

        self.assertEqual(response["view"], "extraction_timeline")
        self.assertFalse(response["data"]["query"]["session_discovery"]["complete"])
        self.assertEqual(response["data"]["query"]["session_discovery"]["stop_reason"], "request_limit")
        client.capture_event.assert_not_called()
        self.assertEqual(response["data"]["sibling_trace_ids"], ["trace-sibling-456"])
        self.assertEqual(response["data"]["observation_event_count"], 1)
        self.assertEqual(response["data"]["timeline"][0]["event_trace_id"], "trace-sibling-456")
        self.assertEqual(response["data"]["timeline"][0]["event_type"], "openai_agents.function_call")
        self.assertEqual(response["data"]["timeline"][0]["tool_name"], "resolve_domain_field_term")

    @patch("src.analyzers.agent_config.AgentConfigAnalyzer.extract_agent_configs", return_value={})
    @patch("src.analyzers.document_hierarchy.DocumentHierarchyAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.trace_summary.TraceSummaryAnalyzer.analyze",
        return_value={"has_errors": False, "domain_envelope": {"found": False, "summary": {}}},
    )
    @patch("src.analyzers.agent_context.AgentContextAnalyzer.analyze", return_value={})
    @patch("src.analyzers.token_analysis.TokenAnalysisAnalyzer.analyze", return_value={})
    @patch("src.analyzers.pdf_citations.PDFCitationsAnalyzer.analyze", return_value={})
    @patch("src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls", return_value={"total_count": 0, "unique_tools": [], "tool_calls": [], "duplicates": {}})
    @patch("src.analyzers.conversation.ConversationAnalyzer.extract_conversation", return_value={"user_input": "Question", "assistant_response": "N/A"})
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_diagnostic_report_endpoint_returns_token_metadata(
        self,
        extractor_cls: Mock,
        _conversation: Mock,
        _tool_calls: Mock,
        _pdf_citations: Mock,
        _token_analysis: Mock,
        _agent_context: Mock,
        _trace_summary: Mock,
        _document_hierarchy: Mock,
        _agent_configs: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.return_value = self._make_trace_data()

        response = await claude.get_extraction_diagnostic_report(
            "trace-extraction-123",
            request,
            source="auto",
            session_id=None,
            feedback_id=None,
            include_sibling_traces=False,
            refresh=False,
            tool_name=None,
            event_type=None,
            candidate_id=None,
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        extractor_cls.assert_called_once_with(source="local")
        self.assertEqual(response.status, "success")
        self.assertEqual(response.data["trace_id"], "trace-extraction-123")
        self.assertEqual(response.data["summary"]["reasoning_summary_status"], "unavailable")
        self.assertGreaterEqual(response.token_info.estimated_tokens, 1)

    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events")
    @patch("src.analyzers.agent_config.AgentConfigAnalyzer.extract_agent_configs", return_value={})
    @patch("src.analyzers.document_hierarchy.DocumentHierarchyAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.trace_summary.TraceSummaryAnalyzer.analyze",
        return_value={"has_errors": False, "domain_envelope": {"found": False, "summary": {}}},
    )
    @patch("src.analyzers.agent_context.AgentContextAnalyzer.analyze", return_value={})
    @patch("src.analyzers.token_analysis.TokenAnalysisAnalyzer.analyze", return_value={})
    @patch("src.analyzers.pdf_citations.PDFCitationsAnalyzer.analyze", return_value={})
    @patch("src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls", return_value={"total_count": 0, "unique_tools": [], "tool_calls": [], "duplicates": {}})
    @patch("src.analyzers.conversation.ConversationAnalyzer.extract_conversation", return_value={"user_input": "Question", "assistant_response": "N/A"})
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_evidence_revisions_endpoint_returns_token_metadata(
        self,
        extractor_cls: Mock,
        _conversation: Mock,
        _tool_calls: Mock,
        _pdf_citations: Mock,
        _token_analysis: Mock,
        _agent_context: Mock,
        _trace_summary: Mock,
        _document_hierarchy: Mock,
        _agent_configs: Mock,
        load_durable_events: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.return_value = self._make_trace_data()
        load_durable_events.return_value = [
            {
                "schema_version": "extraction_trace_event.v1",
                "event_type": "evidence.summary",
                "event_id": "evt-evidence",
                "sequence": 1,
                "trace_id": "trace-extraction-123",
                "observation_id": "obs-root",
                "domain_pack_id": "agr.alliance.gene_expression",
                "tool_call_id": "call-record-evidence",
                "input_summary": {},
                "output_summary": {
                    "preview": {
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-1",
                                "verified_quote": "Updated exact quote.",
                                "field_path": "expression_pattern.where_expressed.cellular_component",
                                "evidence_revision_history": [
                                    {
                                        "revision": 1,
                                        "replaced_at": "2026-06-08T00:00:00Z",
                                        "previous_source": {
                                            "verified_quote": "Earlier broad quote.",
                                            "page": 3,
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                    "bounded": True,
                },
                "validation": {},
                "metadata": {
                    "tool_name": "record_evidence",
                    "agent": "validator:cellular_component",
                },
                "timestamp": "2026-06-08T00:00:01Z",
            }
        ]

        response = await claude.get_evidence_revisions(
            "trace-extraction-123",
            request,
            source="auto",
            session_id=None,
            feedback_id=None,
            include_sibling_traces=False,
            refresh=False,
            tool_name=None,
            event_type=None,
            candidate_id=None,
            section="evidence_records",
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        extractor_cls.assert_called_with(source="local")
        self.assertEqual(response.status, "success")
        self.assertEqual(response.data["summary"]["schema_version"], "evidence_revisions.v1")
        self.assertEqual(response.data["summary"]["revision_count"], 1)
        self.assertEqual(
            response.data["page"]["items"][0]["revisions"][0]["before_quote_preview"],
            "Earlier broad quote.",
        )
        self.assertNotIn("evidence_revision_history", json.dumps(response.data))
        self.assertGreaterEqual(response.token_info.estimated_tokens, 1)

    @patch("src.analyzers.extraction_timeline.ExtractionTimelineAnalyzer.load_durable_events")
    @patch("src.analyzers.agent_config.AgentConfigAnalyzer.extract_agent_configs", return_value={})
    @patch("src.analyzers.document_hierarchy.DocumentHierarchyAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.trace_summary.TraceSummaryAnalyzer.analyze",
        return_value={"has_errors": False, "domain_envelope": {"found": False, "summary": {}}},
    )
    @patch("src.analyzers.agent_context.AgentContextAnalyzer.analyze", return_value={})
    @patch("src.analyzers.token_analysis.TokenAnalysisAnalyzer.analyze", return_value={})
    @patch("src.analyzers.pdf_citations.PDFCitationsAnalyzer.analyze", return_value={})
    @patch("src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls", return_value={"total_count": 0, "unique_tools": [], "tool_calls": [], "duplicates": {}})
    @patch("src.analyzers.conversation.ConversationAnalyzer.extract_conversation", return_value={"user_input": "Question", "assistant_response": "N/A"})
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_generic_view_renders_evidence_revisions(
        self,
        extractor_cls: Mock,
        _conversation: Mock,
        _tool_calls: Mock,
        _pdf_citations: Mock,
        _token_analysis: Mock,
        _agent_context: Mock,
        _trace_summary: Mock,
        _document_hierarchy: Mock,
        _agent_configs: Mock,
        load_durable_events: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.return_value = self._make_trace_data()
        load_durable_events.return_value = [
            {
                "schema_version": "extraction_trace_event.v1",
                "event_type": "evidence.summary",
                "event_id": "evt-evidence",
                "sequence": 1,
                "trace_id": "trace-extraction-123",
                "observation_id": "obs-root",
                "domain_pack_id": "agr.alliance.gene_expression",
                "tool_call_id": "call-record-evidence",
                "input_summary": {},
                "output_summary": {
                    "preview": {
                        "evidence_records": [
                            {
                                "evidence_record_id": "ev-1",
                                "verified_quote": "Updated exact quote.",
                                "evidence_revision_history": [
                                    {
                                        "revision": 1,
                                        "previous_source": {
                                            "verified_quote": "Earlier broad quote."
                                        },
                                    }
                                ],
                            }
                        ]
                    },
                    "bounded": True,
                },
                "validation": {},
                "metadata": {"tool_name": "record_evidence"},
                "timestamp": "2026-06-08T00:00:01Z",
            }
        ]

        response = await claude.get_trace_view(
            "trace-extraction-123",
            "evidence_revisions",
            request,
            source="auto",
            section="evidence_records",
        )

        self.assertEqual(response.status, "success")
        self.assertEqual(response.data["summary"]["schema_version"], "evidence_revisions.v1")
        self.assertEqual(response.data["summary"]["revision_count"], 1)
        self.assertNotIn("evidence_revision_history", json.dumps(response.data))

    @patch("src.analyzers.agent_config.AgentConfigAnalyzer.extract_agent_configs", return_value={})
    @patch("src.analyzers.document_hierarchy.DocumentHierarchyAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.trace_summary.TraceSummaryAnalyzer.analyze",
        return_value={"has_errors": False, "domain_envelope": {"found": False, "summary": {}}},
    )
    @patch("src.analyzers.agent_context.AgentContextAnalyzer.analyze", return_value={})
    @patch("src.analyzers.token_analysis.TokenAnalysisAnalyzer.analyze", return_value={})
    @patch("src.analyzers.pdf_citations.PDFCitationsAnalyzer.analyze", return_value={})
    @patch(
        "src.analyzers.tool_calls.ToolCallAnalyzer.extract_tool_calls",
        return_value={
            "total_count": 1,
            "unique_tools": ["inspect_results"],
            "duplicates": {},
            "tool_calls": [
                {
                    "call_id": None,
                    "name": "inspect_results",
                    "time": None,
                    "duration": None,
                    "status": None,
                    "input": {"detail": "summary"},
                    "tool_result": {"summary": None},
                }
            ],
        },
    )
    @patch("src.analyzers.conversation.ConversationAnalyzer.extract_conversation", return_value={"user_input": "Question", "assistant_response": "N/A"})
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_tool_calls_summary_handles_missing_status(
        self,
        extractor_cls: Mock,
        _conversation: Mock,
        _tool_calls: Mock,
        _pdf_citations: Mock,
        _token_analysis: Mock,
        _agent_context: Mock,
        _trace_summary: Mock,
        _document_hierarchy: Mock,
        _agent_configs: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.return_value = self._make_trace_data()

        response = await claude.get_tool_calls_summary(
            "trace-extraction-123",
            request,
            source="auto",
        )

        self.assertEqual(response.status, "success")
        self.assertEqual(response.data.tool_calls[0].status, "N/A")
        self.assertEqual(response.data.tool_calls[0].call_id, "index:0")
        self.assertEqual(response.data.tool_calls[0].result_summary, "N/A")

    @patch(
        "src.api.extraction_timeline_helpers.fetch_feedback_trace_artifacts",
        return_value={
            "status": "available",
            "trace_data": {
                "captured_at": "2026-05-29T00:00:00Z",
                "traces": [
                    {
                        "trace_id": "trace-extraction-123",
                        "timestamp": "2026-05-29T00:00:01Z",
                        "tool_calls": [
                            {
                                "name": "resolve_domain_field_term",
                                "duration_ms": 11,
                                "status": "ok",
                            }
                        ],
                    },
                    {
                        "trace_id": "trace-sibling-456",
                        "timestamp": "2026-05-29T00:00:02Z",
                        "tool_calls": [
                            {
                                "name": "validate_gene_expression_candidate",
                                "duration_ms": 12,
                                "status": "ok",
                            }
                        ],
                    }
                ],
            },
        },
    )
    @patch("src.api.claude.TraceExtractor")
    async def test_claude_extraction_timeline_uses_feedback_artifacts_when_langfuse_unavailable(
        self,
        extractor_cls: Mock,
        _feedback_artifacts: Mock,
    ):
        request = self._make_request()
        extractor_cls.return_value.extract_complete_trace.side_effect = RuntimeError("langfuse down")

        response = await claude.get_extraction_timeline(
            "trace-extraction-123",
            request,
            source="auto",
            session_id=None,
            feedback_id="feedback-123",
            include_sibling_traces=True,
            refresh=False,
            include_raw_args=False,
            include_raw_outputs=False,
            tool_name=None,
            event_type=None,
            candidate_id=None,
            section="timeline",
            user={"sub": "user-1", "email": "curator@example.org"},
        )

        self.assertEqual(response.status, "success")
        self.assertEqual(response.data["summary"]["feedback_artifact_event_count"], 2)
        self.assertEqual(response.data["filters"]["feedback_artifact_status"], "available")
        sibling_inventory = next(item for item in response.data["collections"] if item["section"] == "sibling_trace_ids")
        self.assertEqual(sibling_inventory["total_items"], 1)
        self.assertEqual(response.data["page"]["items"][0]["tool_name"], "resolve_domain_field_term")
        self.assertEqual(response.data["page"]["items"][1]["tool_name"], "validate_gene_expression_candidate")
