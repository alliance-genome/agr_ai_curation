"""Tests for agent_studio.runtime_validation diagnostics and startup gating."""

import logging
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def reset_startup_report():
    from src.lib.agent_studio.runtime_validation import (
        reset_startup_agent_validation_report,
    )

    reset_startup_agent_validation_report()
    yield
    reset_startup_agent_validation_report()


def _agent(**kwargs):
    defaults = {
        "agent_key": "agent_key",
        "name": "Agent",
        "category": None,
        "visibility": "private",
        "user_id": 1,
        "project_id": None,
        "template_source": None,
        "model_id": "gpt-5.4-mini",
        "model_reasoning": None,
        "tool_ids": [],
        "output_schema_key": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_build_agent_runtime_report_detects_unknown_model_and_tool(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(agent_key="ca_bad", model_id="unknown-model", tool_ids=["missing_tool"])
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)
    assert report["status"] == "unhealthy"
    assert any("Unknown model_id 'unknown-model'" in msg for msg in report["errors"])
    assert any("Unknown tool_ids: missing_tool" in msg for msg in report["warnings"])
    assert report["summary"]["disabled_agent_count"] == 1
    assert report["agents"][0]["disabled"] is True


def test_build_agent_runtime_report_unknown_tool_only_warns_and_disables(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(agent_key="demo_agent", visibility="system", user_id=None, tool_ids=["missing_tool"])
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: ({"demo_agent"}, None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)

    assert report["status"] == "degraded"
    assert report["errors"] == []
    assert any("Unknown tool_ids: missing_tool" in msg for msg in report["warnings"])
    assert any("Disabled: references tools from uninstalled package(s)." in msg for msg in report["warnings"])
    assert report["agents"][0]["disabled"] is True


def test_build_agent_runtime_report_detects_missing_system_agents(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(agent_key="demo_agent", visibility="system", user_id=None, tool_ids=["demo_search_tool"]),
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: ({"demo_agent", "demo_enricher"}, None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)
    assert report["status"] == "unhealthy"
    assert report["summary"]["missing_system_agent_count"] == 1
    assert any(
        "Missing active system agents in unified agents table: demo_enricher" in msg
        for msg in report["errors"]
    )


def test_build_agent_runtime_report_warns_when_expected_system_keys_unavailable(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(agent_key="demo_agent", visibility="system", user_id=None, tool_ids=["demo_search_tool"]),
    ])
    monkeypatch.setattr(
        module,
        "_load_expected_system_agent_keys",
        lambda: (set(), "Failed to load expected system agents from layered sources: boom"),
    )
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)
    assert report["status"] == "degraded"
    assert report["errors"] == []
    assert report["summary"]["missing_system_agent_count"] == 0
    assert any("Failed to load expected system agents from layered sources: boom" in msg for msg in report["warnings"])


def test_build_agent_runtime_report_allows_unseeded_package_runtime(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: ({"supervisor"}, None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": set(),
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)

    assert report["status"] == "degraded"
    assert report["errors"] == []
    assert report["summary"]["missing_system_agent_count"] == 1
    assert any(
        "allowing package runtime bootstrap" in msg
        for msg in report["warnings"]
    )


def test_allow_unseeded_package_runtime_requires_empty_database():
    import src.lib.agent_studio.runtime_validation as module

    assert module._allow_unseeded_package_runtime(
        actual_system_agent_keys=set(),
        agent_count=0,
    ) is True
    assert module._allow_unseeded_package_runtime(
        actual_system_agent_keys={"supervisor"},
        agent_count=1,
    ) is False
    assert module._allow_unseeded_package_runtime(
        actual_system_agent_keys=set(),
        agent_count=1,
    ) is False


def test_build_agent_runtime_report_warns_missing_template_tools_non_strict(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="demo_agent",
            visibility="system",
            user_id=None,
            tool_ids=["demo_search_tool"],
        ),
        _agent(
            agent_key="ca_custom_demo",
            visibility="private",
            user_id=7,
            template_source="demo_agent",
            tool_ids=[],
        ),
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: ({"demo_agent"}, None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)
    assert report["status"] == "degraded"
    assert report["errors"] == []
    assert report["summary"]["critical_missing_tool_backfill_candidates"] == 1
    assert any("Likely missing critical tools from template 'demo_agent'" in msg for msg in report["warnings"])


def test_build_agent_runtime_report_escalates_template_drift_in_strict_mode(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="demo_agent",
            visibility="system",
            user_id=None,
            tool_ids=["demo_search_tool"],
        ),
        _agent(
            agent_key="ca_custom_demo",
            visibility="private",
            user_id=7,
            template_source="demo_agent",
            tool_ids=[],
        ),
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: ({"demo_agent"}, None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"demo_search_tool": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document"},
            "package_required_tool_ids": {"demo_search_tool"},
        },
    )

    report = module.build_agent_runtime_report(strict_mode=True)
    assert report["status"] == "unhealthy"
    assert any("Likely missing critical tools from template 'demo_agent'" in msg for msg in report["errors"])


def test_build_agent_runtime_report_rejects_extractor_output_schema_without_finalize(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="doug_shape",
            visibility="system",
            user_id=None,
            category="Extraction",
            output_schema_key="GeneExpressionEnvelope",
            tool_ids=["stage_gene_expression_observation"],
        )
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "_resolve_output_schema", lambda schema_key: object())
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"stage_gene_expression_observation": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(),
            "package_required_tool_ids": set(),
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)

    assert report["status"] == "unhealthy"
    assert any(
        "doug_shape: builder/extractor agent declares output_schema 'GeneExpressionEnvelope'"
        in msg
        for msg in report["errors"]
    )
    assert any(
        "doug_shape: extractor agent is missing a builder finalize tool" in msg
        for msg in report["errors"]
    )


def test_build_agent_runtime_report_warns_for_custom_extractor_finalize_drift_non_strict(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="ca_custom_shape",
            visibility="private",
            user_id=7,
            category="Extraction",
            output_schema_key="GeneExpressionEnvelope",
            tool_ids=["stage_gene_expression_observation"],
        )
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "_resolve_output_schema", lambda schema_key: object())
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"stage_gene_expression_observation": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(),
            "package_required_tool_ids": set(),
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)

    assert report["status"] == "degraded"
    assert report["errors"] == []
    assert any(
        "ca_custom_shape: builder/extractor agent declares output_schema "
        "'GeneExpressionEnvelope'" in msg
        for msg in report["warnings"]
    )
    assert any(
        "ca_custom_shape: extractor agent is missing a builder finalize tool" in msg
        for msg in report["warnings"]
    )


def test_build_agent_runtime_report_rejects_custom_extractor_finalize_drift_strict(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="ca_custom_shape",
            visibility="private",
            user_id=7,
            category="Extraction",
            output_schema_key="GeneExpressionEnvelope",
            tool_ids=["stage_gene_expression_observation"],
        )
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "_resolve_output_schema", lambda schema_key: object())
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {"stage_gene_expression_observation": {"required_context": []}},
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(),
            "package_required_tool_ids": set(),
        },
    )

    report = module.build_agent_runtime_report(strict_mode=True)

    assert report["status"] == "unhealthy"
    assert any(
        "ca_custom_shape: builder/extractor agent declares output_schema "
        "'GeneExpressionEnvelope'" in msg
        for msg in report["errors"]
    )


def test_build_agent_runtime_report_rejects_output_schema_with_finalize_tool(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="hybrid_validator",
            visibility="system",
            user_id=None,
            category="Validation",
            output_schema_key="GeneResultEnvelope",
            tool_ids=["search_genes", "finalize_gene_extraction"],
        )
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "_resolve_output_schema", lambda schema_key: object())
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {
                "search_genes": {"required_context": []},
                "finalize_gene_extraction": {"required_context": []},
            },
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(),
            "package_required_tool_ids": set(),
        },
    )

    report = module.build_agent_runtime_report(strict_mode=False)

    assert report["status"] == "unhealthy"
    assert any(
        "hybrid_validator: declares both output_schema 'GeneResultEnvelope' "
        "and builder finalize tool(s): finalize_gene_extraction" in msg
        for msg in report["errors"]
    )


def test_validate_and_cache_agent_runtime_contracts_raises_for_finalize_invariant(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(
            agent_key="extractor_without_finalizer",
            visibility="system",
            user_id=None,
            category="Extraction",
            output_schema_key=None,
            tool_ids=["search_document", "read_section"],
        )
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {
                "search_document": {"required_context": ["document_id"]},
                "read_section": {"required_context": ["document_id"]},
            },
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": {"search_document", "read_section"},
            "package_required_tool_ids": set(),
        },
    )

    with pytest.raises(RuntimeError, match="extractor_without_finalizer"):
        module.validate_and_cache_agent_runtime_contracts(strict_mode=False)


def test_validate_and_cache_agent_runtime_contracts_caches_report(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(
        module,
        "build_agent_runtime_report_with_findings",
        lambda strict_mode=None: (
            {
                "status": "healthy",
                "strict_mode": False,
                "validated_at": "2026-02-25T00:00:00+00:00",
                "errors": [],
                "warnings": [],
                "agents": [],
                "summary": {},
            },
            (),
        ),
    )

    report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)
    cached = module.get_startup_agent_validation_report()
    assert report["status"] == "healthy"
    assert cached is not None
    assert cached["status"] == "healthy"
    assert set(cached.keys()) == {
        "status",
        "strict_mode",
        "validated_at",
        "errors",
        "warnings",
        "agents",
        "summary",
    }


def test_validate_and_cache_agent_runtime_contracts_raises_on_error(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(
        module,
        "build_agent_runtime_report_with_findings",
        lambda strict_mode=None: (
            {
                "status": "unhealthy",
                "strict_mode": True,
                "validated_at": "2026-02-25T00:00:00+00:00",
                "errors": ["ca_bad: Unknown model_id 'legacy-model'"],
                "warnings": [],
                "agents": [],
                "summary": {},
            },
            (
                module.AgentRuntimeValidationFinding(
                    code="unavailable_model",
                    severity="error",
                    message="Unknown model_id 'legacy-model'",
                    agent_key="ca_bad",
                    visibility="private",
                ),
            ),
        ),
    )

    with pytest.raises(RuntimeError, match="ca_bad: Unknown model_id 'legacy-model'"):
        module.validate_and_cache_agent_runtime_contracts(strict_mode=True)


def test_validate_and_cache_agent_runtime_contracts_disables_missing_tool_agents(monkeypatch, caplog):
    import src.lib.agent_studio.runtime_validation as module

    events = []
    db_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [db_row]

    class _Session:
        def query(self, _model):
            return _Query()

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    class _OrderTrackingHandler(logging.Handler):
        def emit(self, record):
            if "Agent 'demo_agent' disabled:" in record.getMessage():
                events.append("logged_disabled")

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            )
        ],
        expected_system_keys={"demo_agent"},
    )
    reported = []
    monkeypatch.setattr(module, "SessionLocal", _Session)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    handler = _OrderTrackingHandler()
    module.logger.addHandler(handler)
    try:
        with caplog.at_level(logging.WARNING, logger=module.logger.name):
            report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)
    finally:
        module.logger.removeHandler(handler)

    assert report["status"] == "degraded"
    assert db_row.is_active is False
    assert db_row.supervisor_enabled is False
    assert events == ["commit", "close", "logged_disabled"]
    assert reported == []

    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert set(cached.keys()) == EXPECTED_REPORT_KEYS
    assert set(cached["agents"][0].keys()) == EXPECTED_AGENT_ROW_KEYS
    assert cached["agents"][0]["disabled"] is True
    assert cached["summary"]["disabled_agent_count"] == 1
    assert cached["summary"]["deactivation_failed_agent_count"] == 0
    assert any(
        record.getMessage()
        == "Agent runtime validation warning (agent_key=demo_agent class=agent_disabled_missing_tools visibility=system)"
        for record in caplog.records
    )


def test_validate_and_cache_records_deactivation_commit_failure_and_reports_sanitized_sentry(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module
    from src.lib.observability import sentry as sentry_module

    events = []
    private_sql_secret = "UPDATE agents SET instructions = 'PRIVATE_PROMPT_SECRET' WHERE owner = 'curator_pat@example.org'"
    inner_sql_secret = "INNER_SQL_BIND_PARAM_SECRET"
    db_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [db_row]

    class _FailingCommitSession:
        def query(self, _model):
            return _Query()

        def commit(self):
            events.append("commit")
            try:
                raise ValueError(inner_sql_secret)
            except ValueError as cause:
                raise RuntimeError(private_sql_secret) from cause

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            )
        ],
        expected_system_keys={"demo_agent"},
    )
    reported = []
    monkeypatch.setattr(module, "SessionLocal", _FailingCommitSession)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert events == ["commit", "rollback", "close"]
    assert report["status"] == "degraded"
    assert report["errors"] == []

    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert cached == report
    assert set(cached.keys()) == EXPECTED_REPORT_KEYS
    assert set(cached["agents"][0].keys()) == EXPECTED_AGENT_ROW_KEYS
    assert cached["agents"][0]["disabled"] is False
    assert cached["agents"][0]["disable_reason"] is None
    assert cached["summary"]["disabled_agent_count"] == 0
    assert cached["summary"]["deactivation_failed_agent_count"] == 1
    assert not any("Disabled:" in msg for msg in cached["warnings"])
    assert not any("Disabled:" in msg for msg in cached["agents"][0]["warnings"])
    assert any(
        "demo_agent: Startup could not confirm deactivation (RuntimeError):" in msg
        for msg in cached["warnings"]
    )
    assert any(
        "Startup could not confirm deactivation (RuntimeError):" in msg
        for msg in cached["agents"][0]["warnings"]
    )

    assert len(reported) == 1
    captured_exc, captured_kwargs = reported[0]
    assert isinstance(captured_exc, RuntimeError)
    assert str(captured_exc) == "Failed to deactivate agent rows with missing runtime tool dependencies"
    assert captured_exc.__cause__ is None
    assert captured_exc.__context__ is None
    assert captured_exc.__traceback__ is not None
    assert captured_kwargs == {
        "component": "agent_studio",
        "operation": "startup_agent_deactivation_failed",
        "context": {"type": "RuntimeError", "candidate_count": 1},
        "fingerprint": ["agent_studio", "startup_agent_deactivation_failed", "RuntimeError"],
        "include_request": False,
    }

    monkeypatch.setenv("SENTRY_CONTENT_REDACTION_ENABLED", "true")
    redacted_context = sentry_module._redact_runtime_exception_context(
        {
            "component": captured_kwargs["component"],
            "operation": captured_kwargs["operation"],
            **captured_kwargs["context"],
        }
    )
    assert redacted_context == {
        "component": "agent_studio",
        "operation": "startup_agent_deactivation_failed",
        "type": "RuntimeError",
        "candidate_count": 1,
    }

    assert not any("Agent 'demo_agent' disabled:" in record.getMessage() for record in caplog.records)
    assert not any("class=agent_disabled_missing_tools" in record.getMessage() for record in caplog.records)
    deactivation_finding_records = [
        record
        for record in caplog.records
        if record.getMessage()
        == "Agent runtime validation warning (agent_key=demo_agent class=agent_deactivation_failed visibility=system)"
    ]
    assert len(deactivation_finding_records) == 1
    assert getattr(deactivation_finding_records[0], "sentry_skip_event", False) is True
    assert (
        sentry_module._with_safe_log_record_metadata(
            {"level": "warning"},
            {"log_record": deactivation_finding_records[0]},
        )
        is None
    )

    error_records = [record for record in caplog.records if record.levelno == logging.ERROR]
    assert len(error_records) == 1
    assert (
        error_records[0].getMessage()
        == "Failed to deactivate agent rows with missing runtime tool dependencies (exception_type=RuntimeError)"
    )
    assert error_records[0].exc_info is None
    assert getattr(error_records[0], "sentry_skip_event", False) is True

    assert private_sql_secret not in caplog.text
    assert "PRIVATE_PROMPT_SECRET" not in caplog.text
    assert "curator_pat@example.org" not in caplog.text
    assert inner_sql_secret not in caplog.text
    assert private_sql_secret not in repr(cached)
    assert inner_sql_secret not in repr(cached)


def test_validate_and_cache_preserves_best_effort_startup_when_sentry_reporter_fails(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module

    private_sql_secret = "PRIVATE_SQL_PARAM_SECRET_999"
    reporter_secret = "SENTRY_REPORTER_SECRET_TOKEN_XYZ"
    db_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [db_row]

    class _FailingCommitSession:
        def query(self, _model):
            return _Query()

        def commit(self):
            raise RuntimeError(private_sql_secret)

        def rollback(self):
            pass

        def close(self):
            pass

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            )
        ],
        expected_system_keys={"demo_agent"},
    )
    monkeypatch.setattr(module, "SessionLocal", _FailingCommitSession)

    def _failing_reporter(_exc, **_kwargs):
        raise ConnectionError(reporter_secret)

    monkeypatch.setattr(module, "report_runtime_exception", _failing_reporter)

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert report["status"] == "degraded"
    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert cached["agents"][0]["disabled"] is False
    assert cached["agents"][0]["disable_reason"] is None
    assert cached["summary"]["disabled_agent_count"] == 0
    assert cached["summary"]["deactivation_failed_agent_count"] == 1

    report_failure_logs = [
        record
        for record in caplog.records
        if "Failed to report startup agent deactivation failure" in record.getMessage()
    ]
    assert len(report_failure_logs) == 1
    assert "exception_type=ConnectionError" in report_failure_logs[0].getMessage()
    assert report_failure_logs[0].exc_info is None
    assert getattr(report_failure_logs[0], "sentry_skip_event", False) is True

    assert private_sql_secret not in caplog.text
    assert reporter_secret not in caplog.text
    assert private_sql_secret not in repr(cached)
    assert reporter_secret not in repr(cached)


def test_validate_and_cache_handles_rollback_and_close_failures_without_breaking_startup(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module

    db_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [db_row]

    class _BrokenSession:
        def query(self, _model):
            return _Query()

        def commit(self):
            raise RuntimeError("PRIVATE_COMMIT_SQL")

        def rollback(self):
            raise OSError("PRIVATE_ROLLBACK_SQL")

        def close(self):
            raise OSError("PRIVATE_CLOSE_SQL")

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            )
        ],
        expected_system_keys={"demo_agent"},
    )
    reported = []
    monkeypatch.setattr(module, "SessionLocal", _BrokenSession)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert report["status"] == "degraded"
    assert report["agents"][0]["disabled"] is False
    assert report["summary"]["disabled_agent_count"] == 0
    assert report["summary"]["deactivation_failed_agent_count"] == 1
    assert len(reported) == 1
    assert "PRIVATE_COMMIT_SQL" not in caplog.text
    assert "PRIVATE_ROLLBACK_SQL" not in caplog.text
    assert "PRIVATE_CLOSE_SQL" not in caplog.text


def test_validate_and_cache_counts_only_committed_deactivation_rows(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module

    committed_row = SimpleNamespace(
        agent_key="agent_committed",
        is_active=True,
        supervisor_enabled=True,
    )
    events = []

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [committed_row]

    class _PartialMatchSession:
        def query(self, _model):
            return _Query()

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="agent_committed",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool_a"],
            ),
            _agent(
                agent_key="agent_missing",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool_b"],
            ),
        ],
        expected_system_keys={"agent_committed", "agent_missing"},
    )
    reported = []
    monkeypatch.setattr(module, "SessionLocal", _PartialMatchSession)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert events == ["commit", "close"]
    assert reported == []
    assert committed_row.is_active is False
    assert committed_row.supervisor_enabled is False

    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert cached == report
    assert cached["summary"]["disabled_agent_count"] == 1
    assert cached["summary"]["deactivation_failed_agent_count"] == 0

    agents_by_key = {agent["agent_key"]: agent for agent in cached["agents"]}
    assert agents_by_key["agent_committed"]["disabled"] is True
    assert any("Disabled:" in msg for msg in agents_by_key["agent_committed"]["warnings"])
    assert agents_by_key["agent_missing"]["disabled"] is False
    assert agents_by_key["agent_missing"]["disable_reason"] is None
    assert not any("Disabled:" in msg for msg in agents_by_key["agent_missing"]["warnings"])
    assert any(
        "Startup could not confirm deactivation (row not found):" in msg
        for msg in agents_by_key["agent_missing"]["warnings"]
    )
    assert any(
        "agent_committed: Disabled:" in msg
        for msg in cached["warnings"]
    )
    assert not any(
        "agent_missing: Disabled:" in msg
        for msg in cached["warnings"]
    )
    assert any(
        "agent_missing: Startup could not confirm deactivation (row not found):" in msg
        for msg in cached["warnings"]
    )

    assert any("Agent 'agent_committed' disabled:" in r.getMessage() for r in caplog.records)
    assert not any("Agent 'agent_missing' disabled:" in r.getMessage() for r in caplog.records)
    assert any(
        r.getMessage()
        == "Agent runtime validation warning (agent_key=agent_committed class=agent_disabled_missing_tools visibility=system)"
        for r in caplog.records
    )
    assert any(
        r.getMessage()
        == "Agent runtime validation warning (agent_key=agent_missing class=agent_deactivation_unconfirmed visibility=system)"
        for r in caplog.records
    )


def test_validate_and_cache_reports_close_failure_after_committed_deactivation(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module

    close_secret = "PRIVATE_SESSION_CLOSE_CONN_SECRET"
    db_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )
    events = []

    class _Query:
        def filter(self, *_args, **_kwargs):
            return self

        def all(self):
            return [db_row]

    class _FailingCloseSession:
        def query(self, _model):
            return _Query()

        def commit(self):
            events.append("commit")

        def rollback(self):
            events.append("rollback")

        def close(self):
            events.append("close")
            raise OSError(close_secret)

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            )
        ],
        expected_system_keys={"demo_agent"},
    )
    reported = []
    monkeypatch.setattr(module, "SessionLocal", _FailingCloseSession)
    monkeypatch.setattr(
        module,
        "report_runtime_exception",
        lambda exc, **kwargs: reported.append((exc, kwargs)) or True,
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert events == ["commit", "close"]
    assert db_row.is_active is False
    assert db_row.supervisor_enabled is False
    assert report["status"] == "degraded"

    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert cached["agents"][0]["disabled"] is True
    assert cached["summary"]["disabled_agent_count"] == 1
    assert cached["summary"]["deactivation_failed_agent_count"] == 0
    assert any("Agent 'demo_agent' disabled:" in r.getMessage() for r in caplog.records)

    assert len(reported) == 1
    captured_exc, captured_kwargs = reported[0]
    assert isinstance(captured_exc, RuntimeError)
    assert str(captured_exc) == "Failed to close agent deactivation database session"
    assert captured_exc.__cause__ is None
    assert captured_exc.__context__ is None
    assert captured_kwargs == {
        "component": "agent_studio",
        "operation": "startup_agent_deactivation_close_failed",
        "level": "warning",
        "context": {"type": "OSError"},
        "fingerprint": ["agent_studio", "startup_agent_deactivation_close_failed", "OSError"],
        "include_request": False,
    }

    close_logs = [
        record
        for record in caplog.records
        if "Failed to close agent deactivation database session" in record.getMessage()
    ]
    assert len(close_logs) == 1
    assert "exception_type=OSError" in close_logs[0].getMessage()
    assert close_logs[0].exc_info is None
    assert getattr(close_logs[0], "sentry_skip_event", False) is True
    assert close_secret not in caplog.text
    assert close_secret not in repr(cached)


def test_validate_and_cache_preserves_exact_agent_key_whitespace_during_deactivation(
    monkeypatch,
    caplog,
):
    import src.lib.agent_studio.runtime_validation as module

    healthy_row = SimpleNamespace(
        agent_key="demo_agent",
        is_active=True,
        supervisor_enabled=True,
    )
    padded_row = SimpleNamespace(
        agent_key="demo_agent ",
        is_active=True,
        supervisor_enabled=True,
    )
    queried_keys = []

    class _Query:
        def filter(self, criterion):
            values = list(criterion.right.value)
            queried_keys.extend(values)
            self._matching = [
                row for row in (healthy_row, padded_row) if row.agent_key in values
            ]
            return self

        def all(self):
            return list(self._matching)

    class _Session:
        def query(self, _model):
            return _Query()

        def commit(self):
            pass

        def rollback(self):
            pass

        def close(self):
            pass

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [
            _agent(
                agent_key="demo_agent",
                visibility="system",
                user_id=None,
                tool_ids=["demo_search_tool"],
            ),
            _agent(
                agent_key="demo_agent ",
                visibility="system",
                user_id=None,
                tool_ids=["missing_tool"],
            ),
        ],
        expected_system_keys={"demo_agent", "demo_agent "},
    )
    monkeypatch.setattr(module, "SessionLocal", _Session)

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert queried_keys == ["demo_agent "]
    assert healthy_row.is_active is True
    assert healthy_row.supervisor_enabled is True
    assert padded_row.is_active is False
    assert padded_row.supervisor_enabled is False

    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert cached == report
    assert cached["summary"]["disabled_agent_count"] == 1
    assert cached["summary"]["deactivation_failed_agent_count"] == 0
    agents_by_key = {agent["agent_key"]: agent for agent in cached["agents"]}
    assert agents_by_key["demo_agent"]["disabled"] is False
    assert agents_by_key["demo_agent "]["disabled"] is True
    assert any(
        record.getMessage()
        == "Agent runtime validation warning (agent_key=demo_agent  class=agent_disabled_missing_tools visibility=system)"
        for record in caplog.records
    )
    assert not any(
        "class=agent_deactivation_unconfirmed" in record.getMessage()
        for record in caplog.records
    )


def _identity_lookup_report(monkeypatch, row, *, strict):
    import src.lib.agent_studio.runtime_validation as module
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))
    monkeypatch.setattr(tool_roles, "identity_lookup_tool_names", lambda: frozenset({"lookup_demo", "group_lookup_demo"}))
    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [row])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "_resolve_output_schema", lambda schema_key: object())
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": {
                tool_id: {"required_context": []}
                for tool_id in ("stage_demo", "finalize_demo", "lookup_demo", "group_lookup_demo")
            },
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(),
            "package_required_tool_ids": set(),
        },
    )
    return module.build_agent_runtime_report(strict_mode=strict)


def test_packaged_extraction_agent_with_identity_lookup_fails_the_runtime_report(monkeypatch):
    report = _identity_lookup_report(monkeypatch, _agent(
        agent_key="demo_extractor",
        visibility="system",
        user_id=None,
        category="Extraction",
        tool_ids=["stage_demo", "finalize_demo", "lookup_demo"],
        group_tool_policy={"rules": [{"tool_id": "group_lookup_demo", "allowed_group_ids": ["TEAM_C"]}]},
    ), strict=False)

    assert report["status"] == "unhealthy"
    [message] = [msg for msg in report["errors"] if "database lookup tools" in msg]
    # Group-scoped lookups count as well as base tools.
    assert "group_lookup_demo, lookup_demo" in message


def test_validation_agent_keeps_its_identity_lookup_tools(monkeypatch):
    report = _identity_lookup_report(monkeypatch, _agent(
        agent_key="demo_validator",
        visibility="system",
        user_id=None,
        category="Validation",
        output_schema_key="DemoValidationResult",
        tool_ids=["lookup_demo"],
    ), strict=True)

    assert not [msg for msg in report["errors"] + report["warnings"] if "database lookup tools" in msg]


def test_custom_extraction_agent_with_identity_lookup_warns_unless_strict(monkeypatch):
    row = _agent(
        agent_key="ca_demo_extractor",
        category="Custom",
        tool_ids=["stage_demo", "finalize_demo", "lookup_demo"],
    )

    relaxed = _identity_lookup_report(monkeypatch, row, strict=False)
    strict = _identity_lookup_report(monkeypatch, row, strict=True)

    assert any("database lookup tools" in msg for msg in relaxed["warnings"])
    assert any("database lookup tools" in msg for msg in strict["errors"])


def test_schema_extraction_agent_without_a_finalizer_is_classified_by_its_head_revision(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "is_validator_output_schema", lambda key: key == "DemoValidationResult")
    extractor = _agent(
        agent_key="ca_schema_extractor", category="Custom", execution_revision_id="rev-extractor",
        output_schema_key="DemoEnvelope", tool_ids=["stage_demo", "lookup_demo"],
    )
    validator = _agent(
        agent_key="ca_schema_validator", category="Custom", execution_revision_id="rev-validator",
        output_schema_key="DemoValidationResult", tool_ids=["lookup_demo"],
    )
    monkeypatch.setattr(module, "_fetch_head_output_contracts", lambda _agents: {
        "rev-extractor": ("structured_extraction", "DemoEnvelope"),
        "rev-validator": ("structured_extraction", "DemoValidationResult"),
    })

    report = _identity_lookup_report(monkeypatch, extractor, strict=True)
    assert any("ca_schema_extractor" in msg and "database lookup tools" in msg for msg in report["errors"])

    report = _identity_lookup_report(monkeypatch, validator, strict=True)
    assert not [msg for msg in report["errors"] + report["warnings"] if "database lookup tools" in msg]


def _report_for_reasoning(monkeypatch, reasoning):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: [
        _agent(agent_key="ca_reasoning", model_id="gpt-6.1-sol", model_reasoning=reasoning)
    ])
    monkeypatch.setattr(module, "_load_expected_system_agent_keys", lambda: (set(), None))
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(
        model_id="gpt-6.1-sol", supports_reasoning=True,
        reasoning_options=["low", "medium", "high"],
    )])
    monkeypatch.setattr(module, "_load_runtime_policy", lambda: {
        "tool_bindings": {},
        "canonicalize_tool_id": lambda tool_id: tool_id,
        "document_tool_ids": set(),
        "package_required_tool_ids": set(),
    })
    return module.build_agent_runtime_report(strict_mode=False)


@pytest.mark.parametrize("reasoning", ["minimal", "xhigh"])
def test_startup_rejects_a_reasoning_level_the_catalog_model_does_not_offer(monkeypatch, reasoning):
    report = _report_for_reasoning(monkeypatch, reasoning)

    assert report["status"] == "unhealthy"
    assert report["errors"] == [
        f"ca_reasoning: model_reasoning '{reasoning}' is not supported by model 'gpt-6.1-sol'"
    ]


@pytest.mark.parametrize("reasoning", ["medium", "HIGH", None])
def test_startup_accepts_a_reasoning_level_the_catalog_model_offers(monkeypatch, reasoning):
    report = _report_for_reasoning(monkeypatch, reasoning)

    assert report["errors"] == []


def test_startup_only_warns_for_a_reasoning_value_that_is_never_sent(monkeypatch):
    report = _report_for_reasoning(monkeypatch, "disabled")

    assert report["errors"] == []
    assert any("Invalid model_reasoning 'disabled'" in msg for msg in report["warnings"])


@pytest.mark.parametrize("strict", [False, True])
def test_old_private_validator_does_not_block_everyones_startup(monkeypatch, strict):
    from src.lib.agent_studio import runtime_validation as module
    from src.lib.packages import tool_roles
    monkeypatch.setattr(tool_roles, "is_validator_output_schema", lambda key: key == "DemoValidationResult")
    monkeypatch.setattr(tool_roles, "validator_forbidden_tool_names", lambda: frozenset({"stage_demo"}))
    monkeypatch.setattr(module, "_fetch_head_output_contracts", lambda _agents: {
        "rev-validator": ("structured_extraction", "DemoValidationResult"),
    })
    row = _agent(agent_key="ca_validator", category="Custom", execution_revision_id="rev-validator",
                 output_schema_key="DemoValidationResult", tool_ids=["stage_demo"])
    report = _identity_lookup_report(monkeypatch, row, strict=strict)
    assert any("cannot read papers" in msg for msg in report["errors" if strict else "warnings"])
    assert not any("cannot read papers" in msg for msg in report["warnings" if strict else "errors"])


def _configure_basic_runtime_report_deps(
    monkeypatch,
    agents,
    *,
    expected_system_keys=None,
    expected_system_error=None,
    tool_bindings=None,
    document_tool_ids=None,
    package_required_tool_ids=None,
    models=None,
    head_output_contracts=None,
):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "_fetch_active_agents", lambda: list(agents))
    monkeypatch.setattr(
        module,
        "_fetch_head_output_contracts",
        lambda _agents: dict(head_output_contracts or {}),
    )
    monkeypatch.setattr(
        module,
        "_load_expected_system_agent_keys",
        lambda: (set(expected_system_keys or ()), expected_system_error),
    )
    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(
        module,
        "list_models",
        lambda: list(
            models
            if models is not None
            else [
                SimpleNamespace(
                    model_id="gpt-5.4-mini",
                    supports_reasoning=True,
                    reasoning_options=["low", "medium", "high"],
                )
            ]
        ),
    )
    monkeypatch.setattr(
        module,
        "_load_runtime_policy",
        lambda: {
            "tool_bindings": dict(
                tool_bindings
                if tool_bindings is not None
                else {
                    "demo_search_tool": {"required_context": []},
                    "demo_helper_tool": {"required_context": []},
                    "stage_demo": {"required_context": []},
                    "finalize_demo": {"required_context": []},
                    "lookup_demo": {"required_context": []},
                }
            ),
            "canonicalize_tool_id": lambda tool_id: tool_id,
            "document_tool_ids": set(document_tool_ids or set()),
            "package_required_tool_ids": set(package_required_tool_ids or set()),
        },
    )
    return module


EXPECTED_REPORT_KEYS = {
    "status",
    "strict_mode",
    "validated_at",
    "errors",
    "warnings",
    "agents",
    "summary",
}
EXPECTED_AGENT_ROW_KEYS = {
    "agent_key",
    "name",
    "visibility",
    "template_source",
    "model_id",
    "tool_ids",
    "errors",
    "warnings",
    "disabled",
    "disable_reason",
    "missing_tool_backfill_candidate",
    "critical_missing_tool_backfill_candidate",
    "suggested_tool_ids",
}


def test_build_agent_runtime_report_emits_structural_classes_for_report_level_checks(monkeypatch):
    import src.lib.agent_studio.runtime_validation as module

    monkeypatch.setattr(module, "load_models", lambda: (_ for _ in ()).throw(RuntimeError("bad models")))
    models_report, models_findings = module.build_agent_runtime_report_with_findings(strict_mode=False)
    assert set(models_report.keys()) == EXPECTED_REPORT_KEYS
    assert [(f.severity, f.code, f.agent_key, f.visibility) for f in models_findings] == [
        ("error", "models_load_failed", None, None),
    ]

    monkeypatch.setattr(module, "load_models", lambda: None)
    monkeypatch.setattr(module, "list_models", lambda: [SimpleNamespace(model_id="gpt-5.4-mini")])
    monkeypatch.setattr(module, "_load_runtime_policy", lambda: (_ for _ in ()).throw(RuntimeError("bad policy")))
    policy_report, policy_findings = module.build_agent_runtime_report_with_findings(strict_mode=False)
    assert set(policy_report.keys()) == EXPECTED_REPORT_KEYS
    assert [(f.severity, f.code, f.agent_key, f.visibility) for f in policy_findings] == [
        ("error", "runtime_policy_load_failed", None, None),
    ]

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [],
        expected_system_error="Failed to load expected system agents: unavailable",
    )
    load_warn_report, load_warn_findings = module.build_agent_runtime_report_with_findings(strict_mode=False)
    assert set(load_warn_report.keys()) == EXPECTED_REPORT_KEYS
    assert [(f.severity, f.code, f.agent_key, f.visibility) for f in load_warn_findings] == [
        ("warning", "expected_system_agents_load_failed", None, None),
    ]

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [],
        expected_system_keys={"demo_system"},
    )
    bootstrap_report, bootstrap_findings = module.build_agent_runtime_report_with_findings(strict_mode=False)
    assert set(bootstrap_report.keys()) == EXPECTED_REPORT_KEYS
    assert [(f.severity, f.code, f.agent_key, f.visibility) for f in bootstrap_findings] == [
        ("warning", "unseeded_system_agents_bootstrap", None, None),
    ]

    _configure_basic_runtime_report_deps(
        monkeypatch,
        [_agent(agent_key="ca_only_custom", visibility="private", user_id=7)],
        expected_system_keys={"demo_system"},
    )
    missing_sys_report, missing_sys_findings = module.build_agent_runtime_report_with_findings(strict_mode=False)
    assert set(missing_sys_report.keys()) == EXPECTED_REPORT_KEYS
    assert [(f.severity, f.code, f.agent_key, f.visibility) for f in missing_sys_findings] == [
        ("error", "missing_system_agents", None, None),
    ]


def test_build_agent_runtime_report_emits_structural_classes_for_all_agent_checks(monkeypatch):
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))
    monkeypatch.setattr(tool_roles, "identity_lookup_tool_names", lambda: frozenset({"lookup_demo"}))
    monkeypatch.setattr(tool_roles, "is_validator_output_schema", lambda key: key == "DemoValidationResult")
    monkeypatch.setattr(tool_roles, "validator_forbidden_tool_names", lambda: frozenset({"stage_demo"}))

    agents = [
        _agent(
            agent_key="sys_critical_template",
            visibility="system",
            user_id=None,
            tool_ids=["demo_search_tool"],
        ),
        _agent(
            agent_key="sys_noncritical_template",
            visibility="system",
            user_id=None,
            tool_ids=["demo_helper_tool"],
        ),
        _agent(
            agent_key="sys_issues",
            visibility="system",
            user_id=99,
            category="Extraction",
            model_id="missing-model",
            model_reasoning="nonsense",
            output_schema_key="UnknownSchema",
            tool_ids="not-a-list",
        ),
        _agent(
            agent_key="sys_unknown_tool",
            visibility="system",
            user_id=None,
            tool_ids=["uninstalled_tool"],
        ),
        _agent(
            agent_key="sys_reasoning_and_hybrid",
            visibility="system",
            user_id=None,
            category="Validation",
            model_id="gpt-5.4-mini",
            model_reasoning="xhigh",
            output_schema_key="DemoValidationResult",
            tool_ids=["finalize_demo", "stage_demo"],
        ),
        _agent(
            agent_key="ca_missing_critical",
            visibility="private",
            user_id=7,
            template_source="sys_critical_template",
            tool_ids=[],
        ),
        _agent(
            agent_key="ca_missing_noncritical",
            visibility="project",
            user_id=7,
            project_id="proj-1",
            template_source="sys_noncritical_template",
            tool_ids=[],
        ),
        _agent(
            agent_key="ca_missing_template_src",
            visibility="private",
            user_id=7,
            template_source="retired_template",
            tool_ids=["demo_helper_tool"],
        ),
        _agent(
            agent_key="ca_extractor_drift",
            visibility="project",
            user_id=7,
            project_id="proj-2",
            category="Extraction",
            output_schema_key="DemoEnvelope",
            tool_ids=["stage_demo", "lookup_demo"],
            execution_revision_id="rev-extractor",
        ),
        _agent(
            agent_key="ca_project_missing_ids",
            visibility="project",
            user_id=None,
            project_id=None,
            tool_ids=[],
        ),
    ]

    module = _configure_basic_runtime_report_deps(
        monkeypatch,
        agents,
        expected_system_keys={
            "sys_critical_template",
            "sys_noncritical_template",
            "sys_issues",
            "sys_unknown_tool",
            "sys_reasoning_and_hybrid",
        },
        package_required_tool_ids={"demo_search_tool"},
        head_output_contracts={"rev-extractor": ("structured_extraction", "DemoEnvelope")},
    )
    monkeypatch.setattr(
        module,
        "_resolve_output_schema",
        lambda schema_key: object() if schema_key in {"DemoEnvelope", "DemoValidationResult"} else None,
    )

    report, findings = module.build_agent_runtime_report_with_findings(strict_mode=False)

    assert set(report.keys()) == EXPECTED_REPORT_KEYS
    for agent_row in report["agents"]:
        assert set(agent_row.keys()) == EXPECTED_AGENT_ROW_KEYS

    finding_tuples = {
        (f.agent_key, f.visibility, f.severity, f.code)
        for f in findings
    }
    expected_tuples = {
        ("sys_issues", "system", "error", "invalid_tool_ids_shape"),
        ("sys_issues", "system", "warning", "invalid_model_reasoning"),
        ("sys_issues", "system", "error", "unavailable_model"),
        ("sys_issues", "system", "error", "unknown_output_schema"),
        ("sys_issues", "system", "error", "builder_output_schema_forbidden"),
        ("sys_issues", "system", "error", "extractor_finalize_tool_missing"),
        ("sys_issues", "system", "warning", "system_visibility_unexpected_user_id"),
        ("sys_unknown_tool", "system", "warning", "unknown_tool_ids"),
        ("sys_unknown_tool", "system", "warning", "agent_disabled_missing_tools"),
        ("sys_reasoning_and_hybrid", "system", "error", "unsupported_reasoning_effort"),
        ("sys_reasoning_and_hybrid", "system", "error", "output_schema_with_finalize_tool"),
        ("sys_reasoning_and_hybrid", "system", "error", "validator_forbidden_tool"),
        ("ca_missing_critical", "private", "warning", "missing_critical_template_tools"),
        ("ca_missing_noncritical", "project", "warning", "missing_template_tools"),
        ("ca_missing_template_src", "private", "warning", "missing_template_source"),
        ("ca_extractor_drift", "project", "warning", "builder_output_schema_forbidden"),
        ("ca_extractor_drift", "project", "warning", "extractor_finalize_tool_missing"),
        ("ca_extractor_drift", "project", "warning", "extraction_identity_lookup_forbidden"),
        ("ca_project_missing_ids", "project", "error", "project_visibility_missing_project_id"),
        ("ca_project_missing_ids", "project", "error", "user_visibility_missing_user_id"),
    }
    assert finding_tuples == expected_tuples
    assert sum(1 for f in findings if f.severity == "error") == len(report["errors"])
    assert sum(1 for f in findings if f.severity == "warning") == len(report["warnings"])

    public_report = module.build_agent_runtime_report(strict_mode=False)
    assert set(public_report.keys()) == EXPECTED_REPORT_KEYS
    for agent_row in public_report["agents"]:
        assert set(agent_row.keys()) == EXPECTED_AGENT_ROW_KEYS


def test_structural_classes_do_not_depend_on_message_text(monkeypatch):
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))
    monkeypatch.setattr(tool_roles, "identity_lookup_tool_names", lambda: frozenset({"lookup_demo"}))
    monkeypatch.setattr(tool_roles, "is_validator_output_schema", lambda key: key == "DemoValidationResult")
    monkeypatch.setattr(tool_roles, "validator_forbidden_tool_names", lambda: frozenset({"stage_demo"}))

    agents = [
        _agent(
            agent_key="ca_lookup",
            visibility="private",
            user_id=7,
            category="Extraction",
            tool_ids=["stage_demo", "finalize_demo", "lookup_demo"],
        ),
        _agent(
            agent_key="ca_validator",
            visibility="private",
            user_id=7,
            category="Validation",
            execution_revision_id="rev-validator",
            output_schema_key="DemoValidationResult",
            tool_ids=["stage_demo"],
        ),
    ]
    module = _configure_basic_runtime_report_deps(
        monkeypatch,
        agents,
        head_output_contracts={"rev-validator": ("structured_extraction", "DemoValidationResult")},
    )
    monkeypatch.setattr(module, "_resolve_output_schema", lambda _key: object())
    monkeypatch.setattr(module, "extraction_identity_lookup_message", lambda *_args: "opaque message A")
    monkeypatch.setattr(module, "validator_tool_message", lambda *_args: "opaque message B")

    _report, findings = module.build_agent_runtime_report_with_findings(strict_mode=False)

    assert [(f.agent_key, f.code, f.severity) for f in findings] == [
        ("ca_lookup", "extraction_identity_lookup_forbidden", "warning"),
        ("ca_validator", "validator_forbidden_tool", "warning"),
    ]


def test_validate_and_cache_logs_each_warning_and_error_without_sensitive_fields(monkeypatch, caplog):
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))
    monkeypatch.setenv("SENSITIVE_TEST_TOKEN", "ENV_SECRET_DO_NOT_LOG")

    prompt_sentinel = "CONFIDENTIAL_PROMPT_INSTRUCTIONS_DO_NOT_LOG"
    curator_sentinel = "Curator Pat Example"

    agents = [
        _agent(
            agent_key="sys_template",
            name=f"{curator_sentinel} System Template",
            instructions=prompt_sentinel,
            visibility="system",
            user_id=42,
            tool_ids=["demo_search_tool"],
        ),
        _agent(
            agent_key="ca_custom_one",
            name=f"{curator_sentinel} Custom One",
            instructions=prompt_sentinel,
            visibility="private",
            user_id=7,
            template_source="sys_template",
            tool_ids=[],
        ),
        _agent(
            agent_key="ca_custom_two",
            name=f"{curator_sentinel} Custom Two",
            instructions=prompt_sentinel,
            visibility="project",
            user_id=8,
            project_id="proj-1",
            category="Extraction",
            tool_ids=["demo_search_tool"],
        ),
    ]

    module = _configure_basic_runtime_report_deps(
        monkeypatch,
        agents,
        expected_system_keys={"sys_template"},
        package_required_tool_ids={"demo_search_tool"},
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        report = module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    assert report["status"] == "degraded"
    assert len(report["warnings"]) == 3
    assert set(report.keys()) == EXPECTED_REPORT_KEYS
    cached = module.get_startup_agent_validation_report()
    assert cached is not None
    assert set(cached.keys()) == EXPECTED_REPORT_KEYS
    for agent_row in cached["agents"]:
        assert set(agent_row.keys()) == EXPECTED_AGENT_ROW_KEYS

    warning_records = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("Agent runtime validation ")
    ]
    assert [record.getMessage() for record in warning_records] == [
        "Agent runtime validation warning (agent_key=sys_template class=system_visibility_unexpected_user_id visibility=system)",
        "Agent runtime validation warning (agent_key=ca_custom_one class=missing_critical_template_tools visibility=private)",
        "Agent runtime validation warning (agent_key=ca_custom_two class=extractor_finalize_tool_missing visibility=project)",
    ]
    assert prompt_sentinel not in caplog.text
    assert curator_sentinel not in caplog.text
    assert "ENV_SECRET_DO_NOT_LOG" not in caplog.text


def test_validate_and_cache_logs_errors_at_warning_before_raising(monkeypatch, caplog):
    from src.lib.packages import tool_roles

    monkeypatch.setattr(tool_roles, "builder_finalization_tool_names", lambda: frozenset({"finalize_demo"}))

    env_model_sentinel = "ENV_SECRET_MODEL_VALUE"
    agents = [
        _agent(
            agent_key="sys_broken_extractor",
            name="Curator Sensitive Name",
            instructions="SECRET_PROMPT_TEXT",
            visibility="system",
            user_id=None,
            category="Extraction",
            model_id=env_model_sentinel,
            tool_ids=["demo_search_tool"],
        ),
        _agent(
            agent_key="ca_template_drift",
            name="Curator Sensitive Custom",
            instructions="SECRET_PROMPT_TEXT",
            visibility="private",
            user_id=7,
            template_source="missing_template",
            tool_ids=["demo_search_tool"],
        ),
    ]

    module = _configure_basic_runtime_report_deps(
        monkeypatch,
        agents,
        expected_system_keys={"sys_broken_extractor"},
    )

    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        with pytest.raises(RuntimeError, match=env_model_sentinel):
            module.validate_and_cache_agent_runtime_contracts(strict_mode=False)

    warning_records = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and record.getMessage().startswith("Agent runtime validation ")
    ]
    assert [record.getMessage() for record in warning_records] == [
        "Agent runtime validation error (agent_key=sys_broken_extractor class=unavailable_model visibility=system)",
        "Agent runtime validation error (agent_key=sys_broken_extractor class=extractor_finalize_tool_missing visibility=system)",
        "Agent runtime validation warning (agent_key=ca_template_drift class=missing_template_source visibility=private)",
    ]
    assert env_model_sentinel not in caplog.text
    assert "SECRET_PROMPT_TEXT" not in caplog.text
    assert "Curator Sensitive" not in caplog.text

    caplog.clear()
    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        with pytest.raises(RuntimeError, match="Agent runtime validation failed") as sanitized_exc:
            module.validate_and_cache_agent_runtime_contracts(
                strict_mode=False,
                sanitize_error_message=True,
            )

    assert env_model_sentinel not in str(sanitized_exc.value)
    assert "agent_key=sys_broken_extractor class=unavailable_model visibility=system" in str(sanitized_exc.value)
    assert env_model_sentinel not in caplog.text


def test_log_agent_runtime_validation_findings_formats_global_scope_and_escapes_newlines(caplog):
    import src.lib.agent_studio.runtime_validation as module

    findings = (
        module.AgentRuntimeValidationFinding(
            code="expected_system_agents_load_failed",
            severity="warning",
            message="Failed to load expected system agents: SECRET_ENV_VALUE",
        ),
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="template missing",
            agent_key="\nline1\nline2\rline3\u2028line4\u2029line5\x85line6\r\n",
            visibility="private",
        ),
    )
    with caplog.at_level(logging.WARNING, logger=module.logger.name):
        count = module.log_agent_runtime_validation_findings(findings)

    assert count == 2
    assert [r.getMessage() for r in caplog.records] == [
        "Agent runtime validation warning (agent_key=<global> class=expected_system_agents_load_failed visibility=<none>)",
        r"Agent runtime validation warning (agent_key=\nline1\nline2\rline3\u2028line4\u2029line5\x85line6\r\n class=missing_template_source visibility=private)",
    ]
    assert all(len(r.getMessage().splitlines()) == 1 for r in caplog.records)
    assert "SECRET_ENV_VALUE" not in caplog.text


def test_runtime_validation_finding_rejects_malformed_contract():
    import src.lib.agent_studio.runtime_validation as module

    with pytest.raises(TypeError, match="code must be str"):
        module.AgentRuntimeValidationFinding(
            code=123,  # type: ignore[arg-type]
            severity="warning",
            message="invalid",
        )

    with pytest.raises(TypeError, match="severity must be str"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity=None,  # type: ignore[arg-type]
            message="invalid",
        )

    with pytest.raises(TypeError, match="message must be str"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message=None,  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="agent_key must be str or None"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="invalid",
            agent_key=123,  # type: ignore[arg-type]
        )

    with pytest.raises(TypeError, match="visibility must be str or None"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="invalid",
            visibility=123,  # type: ignore[arg-type]
        )

    with pytest.raises(ValueError, match="Invalid runtime validation finding severity"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="notice",  # type: ignore[arg-type]
            message="invalid",
        )

    with pytest.raises(ValueError, match="code must be a non-empty string"):
        module.AgentRuntimeValidationFinding(
            code="   ",
            severity="warning",
            message="invalid",
        )

    with pytest.raises(ValueError, match="message must be a non-empty string"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="   ",
        )

    with pytest.raises(ValueError, match="agent_key must be None or a non-empty string"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="invalid",
            agent_key="   ",
        )

    with pytest.raises(ValueError, match="visibility must be None or a non-empty string"):
        module.AgentRuntimeValidationFinding(
            code="missing_template_source",
            severity="warning",
            message="invalid",
            visibility="   ",
        )

    with pytest.raises(TypeError, match="Expected AgentRuntimeValidationFinding"):
        module.log_agent_runtime_validation_findings([{"code": "x", "severity": "warning"}])  # type: ignore[list-item]
