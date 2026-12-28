"""Returned-result success, capture eligibility, correlation and chain ownership."""

import json
from unittest.mock import Mock

import pytest

from src.lib.observability import tool_results, runtime


@pytest.mark.parametrize(
    "payload,studio,success,code",
    [
        ({"success": False, "code": "unavailable_agent"}, True, False, None),
        ({"status": "error", "error": "invalid_regex"}, True, False, None),
        (
            {
                "status": "error",
                "lookup_status": "blocked",
                "failure_classification": "validation_failed",
            },
            False,
            False,
            None,
        ),
        (
            {
                "status": "success",
                "lookup_status": "not_found",
                "failure_classification": "not_found",
                "data": [],
            },
            False,
            True,
            None,
        ),
        (
            {
                "status": "error",
                "lookup_status": "transient",
                "failure_classification": "transient",
            },
            False,
            False,
            "lookup_dependency_failure",
        ),
        (
            {
                "success": False,
                "code": "flow_authoring_compile_failed",
                "failure_kind": "operational",
            },
            True,
            False,
            "flow_authoring_compile_failed",
        ),
        (
            {
                "success": False,
                "code": "authoring_validation_engine_failure",
                "failure_kind": "operational",
            },
            True,
            False,
            None,
        ),
        ({"status": "needs_source_read", "error_code": "unissued_document_selection", "saved": False}, False, False, None),
        ({"status": "needs_source_read", "error_code": "unreadable_document_selection", "saved": False}, False, False, None),
        ({"status": "needs_source_read"}, False, True, None),
        # A section request the model corrects from the exact names it gets back is a normal
        # answer, like read_chunk's range answer: successful in chat and in Agent Studio.
        ({"summary": "No section named 'Methods'.", "section": None, "error_code": "section_not_found"},
         False, True, None),
        ({"summary": "No section named 'Methods'.", "section": None, "error_code": "section_not_found"},
         True, True, None),
        ({"summary": "In more than one file.", "section": None, "error_code": "section_ambiguous"},
         True, True, None),
        ({"summary": "No readable file named 'x'.", "section": None, "error_code": "unknown_file"},
         True, True, None),
        ({"status": "invalid_arguments", "error_code": "invalid_tool_arguments", "saved": False}, False, False, None),
        ({"status": "invalid_arguments"}, False, True, None),
        # Unhashable values are compared, never hashed.
        ({"status": {"nested": "needs_source_read"}, "error_code": ["invalid_tool_arguments"], "saved": False},
         False, True, None),
        ({"status": "error", "data": {"success": False}}, False, True, None),
        ({"lookup_status": "success", "partial_source_failure": "true"}, False, True, None),
        ({"lookup_status": "success", "data": {"partial_source_failure": True}}, False, True, None),
        ({"status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
          "lookup_failure_code": "private unknown error"}, False, False, None),
        ({"status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
          "lookup_failure_code": ["lookup_provider_mapping_failed"]}, False, False, None),
        ({"status": "error", "lookup_status": "blocked", "failure_classification": "validation_failed",
          "lookup_failure_code": "lookup_provider_mapping_failed"}, False, False, None),
        ({"status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
          "data": {"lookup_failure_code": "lookup_client_initialization_failed"}}, False, False, None),
        ({"lookup_status": "transient", "failure_classification": "transient",
          "partial_source_failure": True}, False, False, "lookup_dependency_failure"),
        ("ERROR timeout secret arbitrary text", False, True, None),
    ],
)
def test_contract_matrix(payload, studio, success, code):
    result = tool_results.classify_tool_result(payload, studio=studio)
    assert (result.success, result.operational_code) == (success, code)
    if isinstance(payload, dict):
        assert (
            tool_results.classify_tool_result(json.dumps(payload), studio=studio)
            == result
        )


@pytest.mark.parametrize(
    "fields,success,code",
    [
        ({"status": "ok", "data": {"candidate_id": "c1"}, "count": 1, "lookup_status": "success"}, True, None),
        ({"status": "error", "data": {"validation_issues": [{"reason": "invalid"}]}, "count": 1,
          "message": "rejected", "lookup_status": "blocked", "failure_classification": "validation_failed"},
         False, None),
        ({"status": "error", "message": "provider down", "lookup_status": "transient",
          "failure_classification": "transient"}, False, "lookup_dependency_failure"),
    ],
)
def test_agr_results_classify_from_the_object_and_model_text_drops_unset_fields(monkeypatch, fields, success, code):
    from pathlib import Path
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[5] / "packages/alliance/python/src"))
    from agr_ai_curation_alliance.tools.agr_curation import AgrQueryResult

    result = AgrQueryResult(**fields)
    outcome = tool_results.classify_tool_result(result)
    assert (outcome.success, outcome.operational_code) == (success, code)
    # The SDK sends str(result) to the model; classification never reads it.
    assert json.loads(str(result)) == fields
    assert "None" not in str(result) and "null" not in str(result)


@pytest.mark.asyncio
async def test_studio_automatic_explicit_and_linked_terminal_capture_once(monkeypatch):
    from src.api import agent_studio
    from src.lib.agent_studio.models import ChatContext

    capture = Mock(return_value=True)
    monkeypatch.setattr(tool_results, "report_runtime_exception", capture)

    async def execute(*args, **kwargs):
        return {
            "success": False,
            "code": "flow_authoring_compile_failed",
            "failure_kind": "operational",
        }

    monkeypatch.setattr(agent_studio, "_execute_tool_call", execute)
    state = tool_results.ToolFailureState()
    args = dict(
        context=ChatContext.model_validate({"trace_id": "older-inspected-trace"}),
        user_email="private@example.org",
        user_auth_sub="private-sub",
        failure_state=state,
        runtime_trace_id="current-studio-trace",
        runtime_session_id="current-studio-session",
    )
    first = await agent_studio._handle_tool_call(
        "propose_flow_draft_update", {}, tool_call_id="call-1", **args
    )
    assert first["success"] is False and first["sentry_capture_queued"] is True
    repeated = await agent_studio._handle_tool_call(
        "report_tool_failure", {"failure_id": first["failure_id"]}, **args
    )
    assert repeated["already_reported"] is True
    assert repeated["notification_submitted"] is False
    capture.assert_called_once()
    serialized = str(capture.call_args)
    assert (
        "current-studio-trace" not in serialized
        and "private@example.org" not in serialized
    )
    assert capture.call_args.kwargs["tags"][
        "ai_curation.trace.id_hash"
    ] == tool_results.hash_sentry_identifier("current-studio-trace")
    # Suppress only an explicit cause link to the same captured failure object.
    terminal = RuntimeError("terminal")
    terminal.__cause__ = state.failures[first["failure_id"]][0]
    sdk = Mock()
    monkeypatch.setattr(runtime.importlib, "import_module", lambda _: sdk)
    assert (
        runtime.report_runtime_exception(
            terminal, component="test", operation="terminal"
        )
        is False
    )
    sdk.capture_exception.assert_not_called()
    await agent_studio._handle_tool_call(
        "propose_flow_draft_update", {}, tool_call_id="call-2", **args
    )
    assert capture.call_count == 2


@pytest.mark.parametrize("reporter_raises", [True, False])
@pytest.mark.parametrize("code", ["lookup_client_initialization_failed", "lookup_provider_mapping_failed"])
def test_blocked_configuration_failure_reports_once_per_invocation(monkeypatch, reporter_raises, code):
    report = Mock(return_value=True, side_effect=RuntimeError("private reporter") if reporter_raises else None)
    monkeypatch.setattr(tool_results, "report_runtime_exception", report)
    state = tool_results.ToolFailureState()
    payload = {
        "status": "error", "lookup_status": "blocked", "failure_classification": "blocked",
        "lookup_failure_code": code, "message": "private provider error",
    }
    assert tool_results.classify_tool_result(json.dumps(payload)) == tool_results.ToolOutcome(False, code)
    for invocation in ("one", "one", "two"):
        _, queued = state.capture(
            code=code, tool_name="fixture_lookup", invocation_id=invocation,
            trace_id="private trace", session_id="private session",
        )
        assert queued is not reporter_raises
    assert report.call_count == 2
    for call in report.call_args_list:
        (exc,) = call.args
        assert exc.__cause__ is exc.__context__ is None
        assert str(exc) == call.kwargs["operation"] == code
        assert call.kwargs["include_request"] is False
        assert "private" not in repr(call)


@pytest.mark.parametrize("reporter_raises", [True, False])
def test_partial_lookup_success_reports_once_per_invocation(monkeypatch, reporter_raises):
    report = Mock(return_value=True, side_effect=RuntimeError("private reporter") if reporter_raises else None)
    monkeypatch.setattr(tool_results, "report_runtime_exception", report)
    state = tool_results.ToolFailureState()
    payload = {
        "status": "ok", "lookup_status": "success", "failure_classification": None,
        "partial_source_failure": True, "count": 1,
        "data": {"items": [
            {"results": [{"name": "private record"}]},
            {"input": "private query", "error": "SELECT private_sql"},
            {"error": "private provider response"},
        ]},
    }
    outcome = tool_results.classify_tool_result(json.dumps(payload))
    assert outcome.success and outcome.operational_code == "lookup_partial_source_failure"
    for invocation in ("one", "one", "two"):
        _, queued = state.capture(
            code=outcome.operational_code, tool_name="fixture_lookup", invocation_id=invocation,
            trace_id="private trace", session_id="private session",
        )
        assert queued is not reporter_raises
    assert report.call_count == 2
    for call in report.call_args_list:
        (exc,) = call.args
        assert exc.__cause__ is exc.__context__ is None
        assert str(exc) == call.kwargs["operation"] == "lookup_partial_source_failure"
        assert call.kwargs["include_request"] is False
        assert "private" not in repr(call)
        assert "SELECT" not in repr(call)


def test_reporter_failure_does_not_mark_chain_captured(monkeypatch):
    monkeypatch.setattr(
        tool_results,
        "report_runtime_exception",
        Mock(side_effect=RuntimeError("offline")),
    )
    state = tool_results.ToolFailureState()
    identity, captured = state.capture(
        code="flow_authoring_compile_failed",
        tool_name="propose_flow_draft_update",
        invocation_id="one",
        trace_id=None,
        session_id=None,
    )
    assert not captured
    assert not getattr(
        state.failures[identity][0], "_ai_curation_sentry_captured", False
    )


@pytest.mark.asyncio
async def test_engine_capture_receipt_is_reused_by_explicit_report(monkeypatch):
    from src.api import agent_studio
    from src.lib.agent_studio import flow_tools

    capture = Mock(return_value=True)
    monkeypatch.setattr(runtime, "report_runtime_exception", capture)
    monkeypatch.setattr(
        tool_results,
        "report_runtime_exception",
        Mock(side_effect=AssertionError("duplicate")),
    )
    monkeypatch.setattr(
        flow_tools,
        "_validate_exact_flow_for_current_user",
        Mock(side_effect=RuntimeError("private")),
    )

    async def execute(*args, **kwargs):
        return flow_tools._validate_flow_handler()(flow_definition={})

    monkeypatch.setattr(agent_studio, "_execute_tool_call", execute)
    state = tool_results.ToolFailureState()
    args = dict(
        context=None,
        user_email="private@example.org",
        user_auth_sub="user",
        failure_state=state,
    )
    result = await agent_studio._handle_tool_call("validate_flow", {}, **args)
    assert result["success"] is False
    explicit = await agent_studio._handle_tool_call(
        "report_tool_failure", {"failure_id": result["failure_id"]}, **args
    )
    assert explicit["already_reported"] is True
    capture.assert_called_once()


def test_real_agr_error_log_and_returned_result_have_one_owner():
    import subprocess
    import sys
    import textwrap

    script = textwrap.dedent("""
        import sys
        from pathlib import Path
        sys.path.insert(0, str(Path.cwd().parent / "packages/alliance/python/src"))
        sys.path.insert(0, str(Path.cwd() / "src"))
        import logging
        import sentry_sdk
        from sentry_sdk.integrations.logging import LoggingIntegration
        from src.lib.observability import sentry, tool_results
        from agr_ai_curation_alliance.tools import agr_curation as agr
        events = []
        sentry_sdk.init(dsn="http://public@example.invalid/1", transport=events.append,
            before_send=sentry.before_send, include_local_variables=False,
            integrations=[LoggingIntegration(level=logging.INFO, event_level=logging.WARNING)],
            default_integrations=False)
        def broken():
            raise RuntimeError("private database details")
        agr.get_curation_resolver = broken
        query = agr._unwrap_function_tool_callable(agr.agr_curation_query, "agr_curation_query")
        output = query(method="get_gene_by_id", gene_id="private-identifier")
        outcome = tool_results.classify_tool_result(output)
        assert not outcome.success and outcome.operational_code
        state = tool_results.ToolFailureState()
        identity, queued = state.capture(code=outcome.operational_code,
            tool_name="agr_curation_query", invocation_id="call-one", trace_id="private-trace", session_id="private-session")
        sentry_sdk.flush(timeout=1)
        assert queued and len(events) == 1, events
        assert events[0]["tags"]["operation"] == "lookup_dependency_failure"
        assert events[0]["tags"]["ai_curation.trace.id_hash"] == sentry.hash_sentry_identifier("private-trace")
        assert events[0]["contexts"]["runtime_exception"]["failure_id"] == sentry.hash_sentry_identifier(identity)
        assert "private database details" not in repr(events)
        assert "private-identifier" not in repr(events)

        from types import SimpleNamespace
        from src.lib.domain_packs.validation_prefetch import (
            PrefetchCall, PrefetchStore, _execute_single_prefetch_call,
        )
        class DB:
            def search_entities(self, search_pattern, **kwargs):
                if search_pattern == "hit":
                    return [{"entity_curie": "EX:1", "entity": "hit"}]
                raise TimeoutError("SELECT private_sql FROM private_provider")
            def get_gene(self, curie):
                return SimpleNamespace(primaryExternalId=curie)

        agr.get_curation_resolver = lambda: SimpleNamespace(get_db_client=DB)
        agr.PROVIDER_TO_TAXON = {"EX": "EX:taxon"}
        agr.is_valid_curie = lambda curie: True
        args = {"method": "search_genes_bulk", "gene_symbols": ["hit", "private-query", "private-peer"]}
        output = query(**args)
        outcome = tool_results.classify_tool_result(output)
        assert outcome.success and output.count == 1
        state.capture(code=outcome.operational_code, tool_name="agr_curation_query",
                      invocation_id="call-two", trace_id=None, session_id=None)
        store = PrefetchStore()
        runner = SimpleNamespace(execute_tool=lambda *a, **kw: SimpleNamespace(ok=True, result=output.model_dump()))
        _execute_single_prefetch_call(
            PrefetchCall("fixture", args, is_bulk=True), store=store, runner=runner,
            timeout_seconds=1, tool_policy_checker=lambda _: None,
        )
        assert store.snapshot_stats()["skipped_transient"] == 1
        sentry_sdk.flush(timeout=1)
        assert [event["tags"]["operation"] for event in events[1:]] == [
            "lookup_partial_source_failure", "prefetch_lookup_partial_failure",
        ]
        assert all("request" not in event for event in events[1:])
        assert "private" not in repr(events[1:]) and "SELECT" not in repr(events[1:])

        # The shared detail helper also serves single searches, which have
        # no bulk reporting owner when per-ID retrieval recovers.
        class SetupFailureDB(DB):
            def create_session(self):
                raise TimeoutError("SELECT private_sql FROM private_provider")

        agr.get_curation_resolver = lambda: SimpleNamespace(get_db_client=SetupFailureDB)
        single = query(method="search_genes", gene_symbol="hit")
        assert single.lookup_status == "success" and single.count == 1
        assert single.coverage["source_failed"] is True
        assert tool_results.classify_tool_result(single).operational_code is None
        sentry_sdk.flush(timeout=1)
        assert len(events) == 4 and events[-1]["level"] == "warning", events[3:]
        assert "private" not in repr(events[3:]) and "SELECT" not in repr(events[3:])

        bulk = query(**args)
        assert bulk.partial_source_failure is True
        sentry_sdk.flush(timeout=1)
        assert len(events) == 4, events[4:]

        # Exercise both real failure boundaries with log promotion at WARNING.
        from src.lib.database.curation_resolver import CurationConnectionResolver
        from agr_ai_curation_alliance.provider_mappings import load_provider_mapping_state
        def unavailable(*args):
            raise RuntimeError("private configuration detail")
        _, agr.PROVIDER_TO_TAXON, agr._GROUP_MAPPING_LOAD_ERROR = load_provider_mapping_state(unavailable)
        mapping = query(**args)
        sys.modules["agr_curation_api.db_methods"] = SimpleNamespace(
            DatabaseConfig=SimpleNamespace, DatabaseMethods=unavailable,
        )
        resolver = CurationConnectionResolver(SimpleNamespace(
            get_connection_url=lambda: "postgresql://private-host.invalid/db",
        ))
        agr.get_curation_resolver = lambda: resolver
        client = query(**args)
        resolver.get_connection_url = lambda: None
        optional = query(**args)
        assert tool_results.classify_tool_result(optional) == tool_results.ToolOutcome(False)
        for output in (mapping, client):
            assert "private" not in str(output)
            outcome = tool_results.classify_tool_result(output)
            assert not outcome.success and outcome.operational_code
            state.capture(code=outcome.operational_code, tool_name="agr_curation_query",
                          invocation_id=outcome.operational_code, trace_id=None, session_id=None)
            _execute_single_prefetch_call(
                PrefetchCall("fixture", args, is_bulk=True), store=store, runner=runner,
                timeout_seconds=1, tool_policy_checker=lambda _: None,
            )
        sentry_sdk.flush(timeout=1)
        assert [event["tags"]["operation"] for event in events[4:]] == [
            "lookup_provider_mapping_failed", "prefetch_lookup_provider_mapping_failed",
            "lookup_client_initialization_failed", "prefetch_lookup_client_initialization_failed",
        ]
        assert all("request" not in event for event in events[4:])
        assert "private" not in repr(events[4:])

        assert resolver.get_health_status()["status"] == "not_configured"
        resolver.get_connection_url = lambda: "postgresql://private-host.invalid/db"
        assert resolver.get_health_status()["status"] == "error"
        resolver._db_client = SimpleNamespace(get_data_providers=unavailable, close=lambda: None)
        assert resolver.get_health_status()["status"] == "disconnected"
        sentry_sdk.flush(timeout=1)
        assert [event["tags"]["runtime_component"] for event in events[8:]] == [
            "curation_db_health", "curation_db_health",
        ]
        assert all(event["tags"]["operation"] == "lookup_client_initialization_failed" for event in events[8:])
        assert all("request" not in event for event in events[8:])
        assert "private" not in repr(events[8:])

        # Prefetch owns the report when the worker returns a failed single lookup.
        class OfflineDB:
            def get_gene(self, curie):
                raise TimeoutError("SELECT private_sql FROM private_provider")

        def execute_single(tool_id, *, kwargs, **options):
            return SimpleNamespace(ok=True, result=query(**kwargs).model_dump_json())

        agr.get_curation_resolver = lambda: SimpleNamespace(get_db_client=OfflineDB)
        args = {"method": "get_gene_by_id", "gene_id": "private-identifier"}
        start = len(events)
        _execute_single_prefetch_call(
            PrefetchCall("fixture", args), store=store, runner=SimpleNamespace(execute_tool=execute_single),
            timeout_seconds=1, tool_policy_checker=lambda _: None,
        )
        sentry_sdk.flush(timeout=1)
        event, = events[start:]
        assert event["tags"]["operation"] == "prefetch_lookup_dependency_failure"
        assert event["contexts"]["runtime_exception"]["type"] == "lookup_dependency_failure"
        assert "request" not in event
        assert "private" not in repr(event) and "SELECT" not in repr(event)
    """)
    result = subprocess.run(
        [sys.executable, "-c", script], text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr + result.stdout
