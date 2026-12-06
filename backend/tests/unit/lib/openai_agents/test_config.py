"""Tests for strict model/provider config behavior."""

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx2
import pytest
from agents import ModelSettings
from openai import InternalServerError

from src.lib.openai_agents.config import (
    AgentConfig,
    PromptCacheIdentity,
    build_default_model_retry,
    build_model_settings,
    get_agent_config,
    get_agent_studio_chat_recall_page_size,
    get_agent_studio_capability_catalog_max_records,
    get_agent_studio_flow_custom_instructions_max_chars,
    get_agent_studio_flow_description_max_chars,
    get_agent_studio_flow_inspection_page_limit,
    get_agent_studio_flow_max_steps,
    get_agent_studio_flow_name_max_chars,
    get_agent_studio_flow_output_filename_template_max_chars,
    get_agent_studio_flow_step_goal_max_chars,
    get_agent_studio_openai_max_output_tokens,
    get_agent_studio_openai_max_turns,
    get_agent_studio_service_log_default_lines,
    get_agent_studio_service_log_default_lookback_minutes,
    get_agent_studio_service_log_max_lines,
    get_agent_studio_service_log_max_lookback_minutes,
    get_agent_studio_service_log_page_max_chars,
    get_agent_studio_service_log_timeout_seconds,
    get_agent_studio_suggestion_max_output_tokens,
    get_agent_studio_suggestion_max_turns,
    get_agent_studio_tool_search_max_candidates,
    get_agent_studio_trace_review_aggregate_page_size,
    get_agent_studio_trace_review_page_size,
    get_agent_studio_trace_review_summary_max_chars,
    get_agent_studio_trace_search_default_limit,
    get_agent_studio_trace_search_filter_max_chars,
    get_agent_studio_trace_search_max_limit,
    get_api_key,
    get_base_url,
    get_background_task_observability_value_max_chars,
    get_domain_runtime_inspection_default_limit,
    get_domain_runtime_inspection_max_limit,
    get_flow_supervisor_parallel_tool_calls_enabled,
    get_flow_definition_max_nodes,
    get_groq_tool_call_max_retries,
    get_groq_tool_call_retry_delay_seconds,
    get_inspect_results_list_page_size,
    get_inspect_results_validation_page_size,
    get_openai_responses_websocket_ping_timeout_seconds,
    get_openai_compatible_http_max_retries,
    get_pdf_document_error_message_max_chars,
    get_pdf_extraction_receipt_token_max_chars,
    get_pdf_max_file_size_bytes,
    get_pdf_no_job_orphan_batch_size,
    get_pdf_no_job_orphan_repair_apply,
    get_pdf_no_job_orphan_repair_retry_count,
    get_pdf_no_job_orphan_repair_timeout_seconds,
    get_pdf_no_job_orphan_threshold_seconds,
    get_pdf_upload_max_page_count,
    get_builder_patch_max_updates,
    get_model_for_agent,
    get_paper_run_max_cost_usd,
    get_paper_run_max_wall_seconds,
    get_sentry_log_event_level,
    get_weaviate_search_hybrid_alpha,
    get_weaviate_search_initial_limit,
    get_weaviate_search_mmr_enabled,
    get_weaviate_search_mmr_lambda,
    is_retryable_groq_tool_call_error,
    resolve_model_provider,
    runtime_model_uses_provider,
    supports_reasoning,
    supports_temperature,
)

_PROMPT_CACHE = PromptCacheIdentity(agent_key="test_agent", static_prompt="Static test prompt.")


def test_sentry_log_event_level_is_bounded_and_environment_configurable(
    monkeypatch,
    caplog,
):
    monkeypatch.delenv("SENTRY_LOG_EVENT_LEVEL", raising=False)
    assert get_sentry_log_event_level() is None

    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "error")
    assert get_sentry_log_event_level() == 40

    monkeypatch.setenv("SENTRY_LOG_EVENT_LEVEL", "info")
    with caplog.at_level("WARNING"):
        assert get_sentry_log_event_level() is None
    assert "Log-event promotion remains disabled" in caplog.text


@pytest.mark.parametrize(
    ("env_name", "getter", "default"),
    [
        ("AGENT_STUDIO_OPENAI_MAX_TURNS", get_agent_studio_openai_max_turns, 256),
        (
            "AGENT_STUDIO_OPENAI_MAX_OUTPUT_TOKENS",
            get_agent_studio_openai_max_output_tokens,
            16_384,
        ),
        ("AGENT_STUDIO_SUGGESTION_MAX_TURNS", get_agent_studio_suggestion_max_turns, 64),
        (
            "AGENT_STUDIO_SUGGESTION_MAX_OUTPUT_TOKENS",
            get_agent_studio_suggestion_max_output_tokens,
            4_096,
        ),
        (
            "AGENT_STUDIO_TOOL_SEARCH_MAX_CANDIDATES",
            get_agent_studio_tool_search_max_candidates,
            128,
        ),
        (
            "AGENT_STUDIO_CAPABILITY_CATALOG_MAX_RECORDS",
            get_agent_studio_capability_catalog_max_records,
            1_000,
        ),
    ],
)
def test_agent_studio_openai_limits_are_env_backed_and_positive(
    monkeypatch,
    env_name,
    getter,
    default,
):
    monkeypatch.delenv(env_name, raising=False)
    assert getter() == default
    monkeypatch.setenv(env_name, "7")
    assert getter() == 7
    monkeypatch.setenv(env_name, "0")
    assert getter() == 1


def test_paper_run_safety_limits_and_builder_patch_cap_are_env_configured(monkeypatch):
    from src.lib.openai_agents import config

    assert not hasattr(config, "get_supervisor_specialist_deadline_seconds")

    monkeypatch.delenv("PAPER_RUN_MAX_WALL_SECONDS", raising=False)
    monkeypatch.delenv("PAPER_RUN_MAX_COST_USD", raising=False)
    monkeypatch.delenv("BUILDER_PATCH_MAX_UPDATES", raising=False)
    assert get_paper_run_max_wall_seconds() == 3600.0
    assert get_paper_run_max_cost_usd() == 15.0
    assert get_builder_patch_max_updates() == 50

    monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", "12.5")
    monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", "4.25")
    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "75")
    assert get_paper_run_max_wall_seconds() == 12.5
    assert get_paper_run_max_cost_usd() == 4.25
    assert get_builder_patch_max_updates() == 75

    for disabled in ("", "   ", "0", "0.0"):
        monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", disabled)
        monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", disabled)
        assert get_paper_run_max_wall_seconds() is None
        assert get_paper_run_max_cost_usd() is None

    for invalid in ("-1", "nan", "inf", "abc"):
        monkeypatch.setenv("PAPER_RUN_MAX_WALL_SECONDS", invalid)
        with pytest.raises(ValueError):
            get_paper_run_max_wall_seconds()
        monkeypatch.setenv("PAPER_RUN_MAX_COST_USD", invalid)
        with pytest.raises(ValueError):
            get_paper_run_max_cost_usd()

    for invalid_patch in ("0", "-5", "abc", "1.5"):
        monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", invalid_patch)
        with pytest.raises(ValueError):
            get_builder_patch_max_updates()

    workspace_root = Path("/workspace")
    if not (workspace_root / ".env.example").exists():
        workspace_root = Path(__file__).resolve().parents[5]
    env_example = (workspace_root / ".env.example").read_text(encoding="utf-8")
    assert "SUPERVISOR_SPECIALIST_DEADLINE_SECONDS" not in env_example
    assert "PAPER_RUN_MAX_WALL_SECONDS=3600" in env_example
    assert "PAPER_RUN_MAX_COST_USD=15.0" in env_example
    assert "BUILDER_PATCH_MAX_UPDATES=50" in env_example


def test_weaviate_search_defaults_match_benchmark_winner(monkeypatch):
    for key in (
        "WEAVIATE_SEARCH_INITIAL_LIMIT",
        "WEAVIATE_SEARCH_HYBRID_ALPHA",
        "WEAVIATE_SEARCH_MMR_ENABLED",
        "WEAVIATE_SEARCH_MMR_LAMBDA",
    ):
        monkeypatch.delenv(key, raising=False)

    assert get_weaviate_search_initial_limit() == 50
    assert get_weaviate_search_hybrid_alpha() == 0.4
    assert get_weaviate_search_mmr_enabled() is False
    assert get_weaviate_search_mmr_lambda() == 0.5


def test_weaviate_search_defaults_are_bounded_and_configurable(monkeypatch):
    monkeypatch.setenv("WEAVIATE_SEARCH_INITIAL_LIMIT", "101")
    monkeypatch.setenv("WEAVIATE_SEARCH_HYBRID_ALPHA", "0.6")
    monkeypatch.setenv("WEAVIATE_SEARCH_MMR_ENABLED", "true")
    monkeypatch.setenv("WEAVIATE_SEARCH_MMR_LAMBDA", "nan")

    assert get_weaviate_search_initial_limit() == 100
    assert get_weaviate_search_hybrid_alpha() == 0.6
    assert get_weaviate_search_mmr_enabled() is True
    assert get_weaviate_search_mmr_lambda() == 0.5


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 30.0), ("45", 45.0), ("7.5", 7.5), ("0", 30.0), ("-1", 30.0),
     ("nan", 30.0), ("inf", 30.0), ("soon", 30.0)],
)
def test_weaviate_query_timeout_defaults_to_client_default(monkeypatch, raw, expected):
    """ALL-1246: WEAVIATE_QUERY_TIMEOUT_SECONDS keeps weaviate-client's 30s default."""
    from src.lib.openai_agents.config import get_weaviate_query_timeout_seconds

    if raw is None:
        monkeypatch.delenv("WEAVIATE_QUERY_TIMEOUT_SECONDS", raising=False)
    else:
        monkeypatch.setenv("WEAVIATE_QUERY_TIMEOUT_SECONDS", raw)
    assert get_weaviate_query_timeout_seconds() == expected

    workspace_root = Path("/workspace")
    if not (workspace_root / ".env.example").exists():
        workspace_root = Path(__file__).resolve().parents[5]
    env_example = (workspace_root / ".env.example").read_text(encoding="utf-8")
    assert "\nWEAVIATE_QUERY_TIMEOUT_SECONDS=30\n" in env_example
    for compose_name, expected_value in (
        ("docker-compose.production.yml", '"${WEAVIATE_QUERY_TIMEOUT_SECONDS:-30}"'),
        ("docker-compose.test.yml", "WEAVIATE_QUERY_TIMEOUT_SECONDS=${WEAVIATE_QUERY_TIMEOUT_SECONDS:-30}"),
    ):
        compose_text = (workspace_root / compose_name).read_text(encoding="utf-8")
        assert expected_value in compose_text, compose_name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(None, 250), ("40", 40), ("1", 1), ("0", 1), ("-5", 1), ("many", 250)],
)
def test_weaviate_chunk_fetch_page_size_is_configurable(monkeypatch, raw, expected):
    """ALL-1550: objects per store round trip when a read pages every matching chunk."""
    from src.lib.openai_agents.config import get_weaviate_chunk_fetch_page_size

    if raw is None:
        monkeypatch.delenv("WEAVIATE_CHUNK_FETCH_PAGE_SIZE", raising=False)
    else:
        monkeypatch.setenv("WEAVIATE_CHUNK_FETCH_PAGE_SIZE", raw)
    assert get_weaviate_chunk_fetch_page_size() == expected


@pytest.mark.parametrize(
    ("environment_name", "getter", "default"),
    [
        (
            "BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS",
            get_background_task_observability_value_max_chars,
            200,
        ),
        (
            "AGENT_STUDIO_TRACE_REVIEW_PAGE_SIZE",
            get_agent_studio_trace_review_page_size,
            10,
        ),
        (
            "AGENT_STUDIO_TRACE_REVIEW_AGGREGATE_PAGE_SIZE",
            get_agent_studio_trace_review_aggregate_page_size,
            5,
        ),
        (
            "AGENT_STUDIO_SERVICE_LOG_DEFAULT_LINES",
            get_agent_studio_service_log_default_lines,
            20,
        ),
        (
            "AGENT_STUDIO_SERVICE_LOG_PAGE_MAX_CHARS",
            get_agent_studio_service_log_page_max_chars,
            8_000,
        ),
        (
            "AGENT_STUDIO_SERVICE_LOG_DEFAULT_LOOKBACK_MINUTES",
            get_agent_studio_service_log_default_lookback_minutes,
            1_440,
        ),
        (
            "AGENT_STUDIO_TRACE_REVIEW_SUMMARY_MAX_CHARS",
            get_agent_studio_trace_review_summary_max_chars,
            200,
        ),
    ],
)
def test_character_and_page_limits_use_env_with_invalid_fallback(
    monkeypatch,
    environment_name,
    getter,
    default,
):
    monkeypatch.delenv(environment_name, raising=False)
    assert getter() == default

    monkeypatch.setenv(environment_name, "17")
    assert getter() == 17

    monkeypatch.setenv(environment_name, "invalid")
    assert getter() == default

    monkeypatch.setenv(environment_name, "0")
    assert getter() == 1


def test_trace_search_limits_are_configurable_and_max_covers_default(monkeypatch):
    monkeypatch.delenv("AGENT_STUDIO_TRACE_SEARCH_DEFAULT_LIMIT", raising=False)
    monkeypatch.delenv("AGENT_STUDIO_TRACE_SEARCH_MAX_LIMIT", raising=False)
    assert get_agent_studio_trace_search_default_limit() == 25
    assert get_agent_studio_trace_search_max_limit() == 100

    monkeypatch.setenv("AGENT_STUDIO_TRACE_SEARCH_DEFAULT_LIMIT", "40")
    monkeypatch.setenv("AGENT_STUDIO_TRACE_SEARCH_MAX_LIMIT", "10")
    assert get_agent_studio_trace_search_default_limit() == 40
    assert get_agent_studio_trace_search_max_limit() == 40

    monkeypatch.delenv("AGENT_STUDIO_TRACE_SEARCH_FILTER_MAX_CHARS", raising=False)
    assert get_agent_studio_trace_search_filter_max_chars() == 256
    monkeypatch.setenv("AGENT_STUDIO_TRACE_SEARCH_FILTER_MAX_CHARS", "512")
    assert get_agent_studio_trace_search_filter_max_chars() == 512


def test_service_log_maxima_are_configurable_and_not_below_defaults(monkeypatch):
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_DEFAULT_LINES", "20")
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_MAX_LINES", "10")
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_DEFAULT_LOOKBACK_MINUTES", "1440")
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_MAX_LOOKBACK_MINUTES", "60")
    assert get_agent_studio_service_log_max_lines() == 20
    assert get_agent_studio_service_log_max_lookback_minutes() == 1440

    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_MAX_LINES", "75")
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_MAX_LOOKBACK_MINUTES", "2880")
    assert get_agent_studio_service_log_max_lines() == 75
    assert get_agent_studio_service_log_max_lookback_minutes() == 2880


def test_service_log_timeout_is_configurable_and_positive(monkeypatch):
    monkeypatch.delenv("AGENT_STUDIO_SERVICE_LOG_TIMEOUT_SECONDS", raising=False)
    assert get_agent_studio_service_log_timeout_seconds() == 15.0
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_TIMEOUT_SECONDS", "2.5")
    assert get_agent_studio_service_log_timeout_seconds() == 2.5
    monkeypatch.setenv("AGENT_STUDIO_SERVICE_LOG_TIMEOUT_SECONDS", "0")
    assert get_agent_studio_service_log_timeout_seconds() == 0.1


@pytest.mark.parametrize(
    ("environment_name", "getter", "default", "override", "maximum"),
    [
        (
            "AGENT_STUDIO_FLOW_MAX_STEPS",
            get_agent_studio_flow_max_steps,
            30,
            4,
            30,
        ),
        (
            "AGENT_STUDIO_FLOW_NAME_MAX_CHARS",
            get_agent_studio_flow_name_max_chars,
            255,
            80,
            255,
        ),
        (
            "AGENT_STUDIO_FLOW_DESCRIPTION_MAX_CHARS",
            get_agent_studio_flow_description_max_chars,
            2_000,
            900,
            2_000,
        ),
        (
            "AGENT_STUDIO_FLOW_STEP_GOAL_MAX_CHARS",
            get_agent_studio_flow_step_goal_max_chars,
            500,
            120,
            500,
        ),
        (
            "AGENT_STUDIO_FLOW_CUSTOM_INSTRUCTIONS_MAX_CHARS",
            get_agent_studio_flow_custom_instructions_max_chars,
            2_000,
            700,
            2_000,
        ),
        (
            "AGENT_STUDIO_FLOW_OUTPUT_FILENAME_TEMPLATE_MAX_CHARS",
            get_agent_studio_flow_output_filename_template_max_chars,
            255,
            90,
            255,
        ),
        (
            "AGENT_STUDIO_FLOW_INSPECTION_PAGE_LIMIT",
            get_agent_studio_flow_inspection_page_limit,
            20,
            7,
            None,
        ),
    ],
)
def test_agent_studio_flow_admission_limits(
    monkeypatch,
    environment_name,
    getter,
    default,
    override,
    maximum,
):
    monkeypatch.delenv(environment_name, raising=False)
    assert getter() == default

    monkeypatch.setenv(environment_name, str(override))
    assert getter() == override

    monkeypatch.setenv(environment_name, "0")
    assert getter() == 1

    if maximum is not None:
        monkeypatch.setenv(environment_name, str(maximum + 1))
        assert getter() == maximum


def test_agent_studio_flow_step_limit_respects_canonical_node_capacity(monkeypatch):
    monkeypatch.delenv("FLOW_DEFINITION_MAX_NODES", raising=False)
    monkeypatch.delenv("AGENT_STUDIO_FLOW_MAX_STEPS", raising=False)
    assert get_flow_definition_max_nodes() == 31
    assert get_agent_studio_flow_max_steps() == 30

    monkeypatch.setenv("FLOW_DEFINITION_MAX_NODES", "10")
    monkeypatch.setenv("AGENT_STUDIO_FLOW_MAX_STEPS", "30")

    assert get_flow_definition_max_nodes() == 10
    assert get_agent_studio_flow_max_steps() == 9

    monkeypatch.setenv("FLOW_DEFINITION_MAX_NODES", "1")
    assert get_flow_definition_max_nodes() == 2
    assert get_agent_studio_flow_max_steps() == 1


def test_agent_studio_chat_recall_limits_are_environment_configurable(monkeypatch):
    monkeypatch.delenv("AGENT_STUDIO_CHAT_RECALL_PAGE_SIZE", raising=False)
    assert get_agent_studio_chat_recall_page_size() == 10

    monkeypatch.setenv("AGENT_STUDIO_CHAT_RECALL_PAGE_SIZE", "4")
    assert get_agent_studio_chat_recall_page_size() == 4

    monkeypatch.setenv("AGENT_STUDIO_CHAT_RECALL_PAGE_SIZE", "0")
    assert get_agent_studio_chat_recall_page_size() == 1


def test_agent_studio_flow_limit_clamps_are_reported(monkeypatch, caplog):
    monkeypatch.delenv("FLOW_DEFINITION_MAX_NODES", raising=False)
    monkeypatch.setenv("AGENT_STUDIO_FLOW_NAME_MAX_CHARS", "256")
    monkeypatch.setenv("AGENT_STUDIO_FLOW_MAX_STEPS", "31")

    assert get_agent_studio_flow_name_max_chars() == 255
    assert get_agent_studio_flow_max_steps() == 30
    assert "exceeds canonical maximum 255" in caplog.text
    assert "exceeds the canonical authored-step capacity 30" in caplog.text


def test_flow_supervisor_parallel_tool_calls_default_disabled(monkeypatch):
    monkeypatch.delenv("FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED", raising=False)

    assert get_flow_supervisor_parallel_tool_calls_enabled() is False


def test_flow_supervisor_parallel_tool_calls_honors_override(monkeypatch):
    monkeypatch.setenv("FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED", "true")

    assert get_flow_supervisor_parallel_tool_calls_enabled() is True


class TestGetAgentConfig:
    """Tests for the get_agent_config function."""

    def test_get_agent_config_returns_config(self):
        config = get_agent_config("gene")
        assert isinstance(config, AgentConfig)
        assert hasattr(config, "model")

    def test_get_agent_config_uses_registry_defaults(self):
        config = get_agent_config("gene")
        assert config.model is not None

    def test_get_agent_config_respects_env_override(self):
        with patch.dict(os.environ, {"AGENT_GENE_MODEL": "gpt-4o-test"}):
            config = get_agent_config("gene")
            assert config.model == "gpt-4o-test"

    def test_get_agent_config_unknown_agent_uses_fallback(self):
        config = get_agent_config("nonexistent_agent")
        assert config.model is not None

    def test_get_agent_config_env_var_pattern(self):
        with patch.dict(
            os.environ,
            {"AGENT_CUSTOM_MODEL": "custom-model", "AGENT_CUSTOM_REASONING": "high"},
        ):
            config = get_agent_config("custom")
            assert config.model == "custom-model"
            assert config.reasoning == "high"

    def test_get_agent_config_temperature_override(self):
        with patch.dict(os.environ, {"AGENT_TEST_TEMPERATURE": "0.7"}):
            config = get_agent_config("test")
            assert config.temperature == 0.7

    def test_get_agent_config_tool_choice_override(self):
        with patch.dict(os.environ, {"AGENT_TEST_TOOL_CHOICE": "required"}):
            config = get_agent_config("test")
            assert config.tool_choice == "required"


def test_get_agent_config_prefers_registry_model_over_global_fallback(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.catalog_service.AGENT_REGISTRY",
        {"gene_extractor": {"config_defaults": {"model": "gpt-5.4-mini"}}},
        raising=False,
    )
    monkeypatch.setattr("src.lib.openai_agents.config.get_default_model", lambda: "gpt-5.5")

    # DEFAULT_AGENT_REASONING is required (fail-fast); the registry entry sets no
    # reasoning, so provide it here while asserting the registry model still wins.
    with patch.dict(os.environ, {"DEFAULT_AGENT_REASONING": "low"}, clear=True):
        config = get_agent_config("gene_extractor")

    assert config.model == "gpt-5.4-mini"


def test_get_agent_config_env_override_beats_registry_model(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.catalog_service.AGENT_REGISTRY",
        {"gene_extractor": {"config_defaults": {"model": "gpt-5.4-mini"}}},
        raising=False,
    )
    monkeypatch.setattr("src.lib.openai_agents.config.get_default_model", lambda: "gpt-5.5")

    with patch.dict(
        os.environ,
        {"AGENT_GENE_EXTRACTOR_MODEL": "gpt-5.5", "DEFAULT_AGENT_REASONING": "low"},
        clear=True,
    ):
        config = get_agent_config("gene_extractor")

    assert config.model == "gpt-5.5"


def test_get_agent_config_does_not_evaluate_unused_global_defaults(monkeypatch):
    monkeypatch.setattr(
        "src.lib.agent_studio.catalog_service.AGENT_REGISTRY",
        {
            "supervisor": {
                "config_defaults": {
                    "model": "gpt-5.5",
                    "temperature": None,
                    "reasoning": "medium",
                    "tool_choice": "auto",
                }
            }
        },
        raising=False,
    )

    def fail_default(*_args, **_kwargs):
        raise AssertionError("unused global default was evaluated")

    monkeypatch.setattr("src.lib.openai_agents.config.get_default_model", fail_default)
    monkeypatch.setattr(
        "src.lib.openai_agents.config.get_default_temperature", fail_default
    )
    monkeypatch.setattr("src.lib.openai_agents.config.get_default_reasoning", fail_default)

    with patch.dict(os.environ, {}, clear=True):
        config = get_agent_config("supervisor")

    assert config.model == "gpt-5.5"
    assert config.temperature is None
    assert config.reasoning == "medium"
    assert config.tool_choice == "auto"


def test_resolve_model_provider_uses_model_catalog_and_provider_registry(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="groq"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: SimpleNamespace(provider_id=provider_id)
        if provider_id == "groq"
        else None,
    )

    assert resolve_model_provider("stub-groq-model") == "groq"


def test_resolve_model_provider_requires_known_model(monkeypatch):
    monkeypatch.setattr("src.lib.config.models_loader.get_model", lambda _model_id: None)
    with pytest.raises(ValueError, match="Unknown model_id"):
        resolve_model_provider("unknown-model")


def test_resolve_model_provider_rejects_unknown_override(monkeypatch):
    monkeypatch.setattr("src.lib.config.providers_loader.get_provider", lambda _provider_id: None)
    with pytest.raises(ValueError, match="Unknown provider_id"):
        resolve_model_provider("gpt-5.4-mini", provider_override="not-real")


def test_support_flags_require_model_catalog(monkeypatch):
    monkeypatch.setattr("src.lib.config.models_loader.get_model", lambda _model_id: None)
    with pytest.raises(ValueError, match="Unknown model_id"):
        supports_reasoning("custom-model")
    with pytest.raises(ValueError, match="Unknown model_id"):
        supports_temperature("custom-model")


def test_support_flags_read_model_catalog(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(supports_reasoning=False, supports_temperature=True),
    )
    assert supports_reasoning("custom-model") is False
    assert supports_temperature("custom-model") is True


def test_is_retryable_groq_tool_call_error_matches_known_signatures():
    assert is_retryable_groq_tool_call_error(
        RuntimeError("GroqException - Failed to parse tool call arguments as JSON")
    ) is True
    assert is_retryable_groq_tool_call_error(
        RuntimeError("tool_use_failed: Tool call arguments are not valid JSON")
    ) is True
    assert is_retryable_groq_tool_call_error(RuntimeError("something else entirely")) is False


def test_groq_tool_call_retry_settings_parse_env(monkeypatch):
    monkeypatch.setenv("GROQ_TOOL_CALL_MAX_RETRIES", "3")
    monkeypatch.setenv("GROQ_TOOL_CALL_RETRY_DELAY_SECONDS", "1.5")

    assert get_groq_tool_call_max_retries() == 3
    assert get_groq_tool_call_retry_delay_seconds() == pytest.approx(1.5)


def test_groq_tool_call_retry_settings_clamp_invalid_values(monkeypatch):
    monkeypatch.setenv("GROQ_TOOL_CALL_MAX_RETRIES", "-8")
    monkeypatch.setenv("GROQ_TOOL_CALL_RETRY_DELAY_SECONDS", "-3.0")

    assert get_groq_tool_call_max_retries() == 0
    assert get_groq_tool_call_retry_delay_seconds() == pytest.approx(0.0)


def test_build_model_settings_uses_provider_parallel_tool_policy(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="gemini",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="gemini", driver="openai_compatible", supports_parallel_tool_calls=False)
            if provider_id == "gemini"
            else None
        ),
    )

    settings = build_model_settings(
        model="gemini-3-pro-preview",
        prompt_cache=_PROMPT_CACHE,
        parallel_tool_calls=True,
    )
    assert settings is not None
    assert settings.parallel_tool_calls is False


def test_normalize_reasoning_effort_drops_invalid_values():
    from src.lib.openai_agents.config import normalize_reasoning_effort

    for valid in ("minimal", "low", "medium", "high", "xhigh"):
        assert normalize_reasoning_effort(valid) == valid
    assert normalize_reasoning_effort("HIGH") == "high"
    assert normalize_reasoning_effort("  low  ") == "low"
    for invalid in ("disabled", "none", "off", "", "bogus", None):
        assert normalize_reasoning_effort(invalid) is None


def test_benchmark_invocation_limits_use_reviewed_defaults_and_overrides(monkeypatch):
    from src.lib.openai_agents.config import (
        get_benchmark_max_failure_detail_chars,
        get_benchmark_max_invocations_per_cell,
    )

    monkeypatch.delenv("BENCHMARK_MAX_INVOCATIONS_PER_CELL", raising=False)
    monkeypatch.delenv("BENCHMARK_MAX_FAILURE_DETAIL_CHARS", raising=False)
    assert get_benchmark_max_invocations_per_cell() == 100
    assert get_benchmark_max_failure_detail_chars() == 8192

    monkeypatch.setenv("BENCHMARK_MAX_INVOCATIONS_PER_CELL", "7")
    monkeypatch.setenv("BENCHMARK_MAX_FAILURE_DETAIL_CHARS", "321")
    assert get_benchmark_max_invocations_per_cell() == 7
    assert get_benchmark_max_failure_detail_chars() == 321


def test_build_model_settings_drops_invalid_reasoning_without_crashing(monkeypatch):
    # Regression (0.7.2): a flow/agent carrying reasoning='disabled' must NOT crash
    # Reasoning(effort=...) construction (the flow terminal-formatter projection path).
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="openai",
            supports_reasoning=True,
            supports_temperature=False,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="openai", driver="openai_native", supports_parallel_tool_calls=True)
            if provider_id == "openai"
            else None
        ),
    )

    settings = build_model_settings(
        model="gpt-5.4-mini",
        prompt_cache=_PROMPT_CACHE,
        reasoning_effort="disabled",  # type: ignore[arg-type]  # deliberately invalid
    )
    assert settings is not None
    assert settings.reasoning is None


def test_build_model_settings_applies_groq_safety_defaults(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="groq",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="groq", driver="openai_compatible", supports_parallel_tool_calls=True)
            if provider_id == "groq"
            else None
        ),
    )
    monkeypatch.delenv("GROQ_PARALLEL_TOOL_CALLS_ENABLED", raising=False)
    monkeypatch.delenv("GROQ_TOOL_TEMPERATURE_MAX", raising=False)

    settings = build_model_settings(
        model="stub-groq-model",
        prompt_cache=_PROMPT_CACHE,
        temperature=0.9,
        parallel_tool_calls=True,
    )
    assert settings is not None
    assert settings.parallel_tool_calls is False
    assert settings.temperature == pytest.approx(0.0)


def test_build_model_settings_allows_groq_parallel_when_enabled(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="groq",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="groq", driver="openai_compatible", supports_parallel_tool_calls=True)
            if provider_id == "groq"
            else None
        ),
    )
    monkeypatch.setenv("GROQ_PARALLEL_TOOL_CALLS_ENABLED", "true")

    settings = build_model_settings(
        model="stub-groq-model",
        prompt_cache=_PROMPT_CACHE,
        temperature=0.2,
        parallel_tool_calls=True,
    )
    assert settings is not None
    assert settings.parallel_tool_calls is True
    assert settings.temperature == pytest.approx(0.0)


def test_build_model_settings_keeps_openai_behavior_unchanged(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="openai",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="openai", driver="openai_native", supports_parallel_tool_calls=True)
            if provider_id == "openai"
            else None
        ),
    )
    monkeypatch.setenv("GROQ_PARALLEL_TOOL_CALLS_ENABLED", "false")
    monkeypatch.setenv("GROQ_TOOL_TEMPERATURE_MAX", "0.1")

    settings = build_model_settings(
        model="gpt-4o",
        prompt_cache=_PROMPT_CACHE,
        temperature=0.8,
        parallel_tool_calls=True,
    )
    assert settings is not None
    assert settings.parallel_tool_calls is True
    assert settings.temperature == pytest.approx(0.8)


def _patch_openai_model(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="openai",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(provider_id="openai", driver="openai_native", supports_parallel_tool_calls=True)
            if provider_id == "openai"
            else None
        ),
    )


def test_build_model_settings_enables_model_retry_by_default(monkeypatch):
    monkeypatch.delenv("OPENAI_MODEL_MAX_RETRIES", raising=False)
    _patch_openai_model(monkeypatch)

    settings = build_model_settings(model="gpt-5.5", prompt_cache=_PROMPT_CACHE)

    assert settings.retry is not None
    assert settings.retry.max_retries == 3
    assert settings.retry.backoff is not None
    assert settings.retry.backoff.jitter is True
    assert settings.retry.policy is not None


def test_build_model_settings_retry_disabled_when_max_retries_zero(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "0")
    _patch_openai_model(monkeypatch)

    settings = build_model_settings(model="gpt-5.5", prompt_cache=_PROMPT_CACHE)

    assert settings.retry is None


def test_build_model_settings_disables_runner_retry_for_openrouter(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "9")
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(
            provider="openrouter",
            supports_reasoning=False,
            supports_temperature=True,
        ),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="openrouter",
                driver="openai_compatible",
                supports_parallel_tool_calls=True,
                telemetry_adapter="openrouter",
            )
            if provider_id == "openrouter"
            else None
        ),
    )

    settings = build_model_settings(model="deepseek/deepseek-v4-pro-0813", prompt_cache=_PROMPT_CACHE)

    assert settings.retry is None


def _responses_websocket_error(
    *,
    event_type="error",
    error_type="service_unavailable_error",
    code="server_is_overloaded",
):
    from agents.models.openai_responses import ResponsesWebSocketError

    return ResponsesWebSocketError(
        {
            "type": event_type,
            "sequence_number": 2,
            "error": {
                "type": error_type,
                "code": code,
                "message": "redacted fixture message",
            },
        }
    )


def _zero_model_retry_delay(monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL_RETRY_INITIAL_DELAY", "0")
    monkeypatch.setenv("OPENAI_MODEL_RETRY_MAX_DELAY", "0")


@pytest.mark.asyncio
async def test_responses_websocket_overload_retries_then_succeeds(monkeypatch, caplog):
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "2")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0
    rewinds = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                yield {"type": "response.created"}
                yield {"type": "response.in_progress"}
                raise _responses_websocket_error()
            yield {"type": "response.completed"}

        return stream()

    async def rewind():
        nonlocal rewinds
        rewinds += 1

    with caplog.at_level("INFO", logger="src.lib.openai_agents.config"):
        events = [
            event
            async for event in stream_response_with_retry(
                get_stream=get_stream,
                rewind=rewind,
                retry_settings=build_default_model_retry(),
                get_retry_advice=lambda _request: None,
                previous_response_id="response_1",
                conversation_id=None,
            )
        ]

    assert events == [
        {"type": "response.created"},
        {"type": "response.in_progress"},
        {"type": "response.completed"},
    ]
    assert attempts == 2
    assert rewinds == 1
    assert "retry 1/2; retry_budget_exhausted=False" in caplog.text
    assert "redacted fixture message" not in caplog.text


@pytest.mark.asyncio
async def test_responses_websocket_overload_exhausts_configured_retries(
    monkeypatch,
    caplog,
):
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "2")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0
    rewinds = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            raise _responses_websocket_error()
            yield  # pragma: no cover - keeps this an async generator

        return stream()

    async def rewind():
        nonlocal rewinds
        rewinds += 1

    with caplog.at_level("INFO", logger="src.lib.openai_agents.config"):
        with pytest.raises(ResponsesWebSocketError) as exc_info:
            async for _event in stream_response_with_retry(
                get_stream=get_stream,
                rewind=rewind,
                retry_settings=build_default_model_retry(),
                get_retry_advice=lambda _request: None,
                previous_response_id="response_1",
                conversation_id=None,
            ):
                pass

    assert attempts == 3
    assert rewinds == 2
    assert exc_info.value.error_type == "service_unavailable_error"
    assert exc_info.value.code == "server_is_overloaded"
    assert "retry 2/2; retry_budget_exhausted=True" in caplog.text
    assert "redacted fixture message" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        _responses_websocket_error(
            error_type="authentication_error",
            code="invalid_api_key",
        ),
        _responses_websocket_error(event_type="response.error"),
    ],
)
async def test_non_retryable_responses_websocket_frames_fail_immediately(
    monkeypatch,
    error,
):
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "2")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0
    rewinds = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            raise error
            yield  # pragma: no cover - keeps this an async generator

        return stream()

    async def rewind():
        nonlocal rewinds
        rewinds += 1

    with pytest.raises(ResponsesWebSocketError):
        async for _event in stream_response_with_retry(
            get_stream=get_stream,
            rewind=rewind,
            retry_settings=build_default_model_retry(),
            get_retry_advice=lambda _request: None,
            previous_response_id="response_1",
            conversation_id=None,
        ):
            pass

    assert attempts == 1
    assert rewinds == 0


@pytest.mark.asyncio
async def test_responses_websocket_overload_is_not_retried_after_usable_event(monkeypatch):
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "2")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0
    rewinds = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            yield {"type": "response.output_text.delta", "delta": "usable"}
            raise _responses_websocket_error()

        return stream()

    async def rewind():
        nonlocal rewinds
        rewinds += 1

    events = stream_response_with_retry(
        get_stream=get_stream,
        rewind=rewind,
        retry_settings=build_default_model_retry(),
        get_retry_advice=lambda _request: None,
        previous_response_id="response_1",
        conversation_id=None,
    )
    assert await anext(events) == {
        "type": "response.output_text.delta",
        "delta": "usable",
    }
    with pytest.raises(ResponsesWebSocketError):
        await anext(events)

    assert attempts == 1
    assert rewinds == 0


# The frame OpenAI sent on 2026-11-07 (dev traces 4c49, 1578 and 66af9e98) for the
# SDK's exact replay of a function call OpenAI had returned with a uuid4-hex call_id.
_INPUT_ITEM_IDS_REFUSED = {
    "type": "error",
    "error": {
        "message": "This request does not support user-supplied input item IDs.",
        "type": "invalid_request_error",
        "param": "input",
        "code": "unsupported_parameter",
    },
    "status": 400,
}


def _input_item_ids_refused(**changes):
    from copy import deepcopy
    from agents.models.openai_responses import ResponsesWebSocketError

    payload = deepcopy(_INPUT_ITEM_IDS_REFUSED)
    payload["error"].update(changes)
    return ResponsesWebSocketError(payload)


# The frame OpenAI sent on 2026-11-16 and 17 (Sentry AI-CURATION-BACKEND-PROD-38) for a
# fan-out writer's second request, whose input[2] is the first turn's reasoning item.
_REASONING_INPUT_REFUSED = {
    "type": "error",
    "error": {
        "message": "This request does not support reasoning input in 'input[2]' with 'store=true'.",
        "type": "invalid_request_error",
        "param": "input[2]",
        "code": "unsupported_parameter",
    },
    "status": 400,
}


def _reasoning_input_refused(**changes):
    from copy import deepcopy
    from agents.models.openai_responses import ResponsesWebSocketError

    payload = deepcopy(_REASONING_INPUT_REFUSED)
    payload["error"].update(changes)
    return ResponsesWebSocketError(payload)


# The frame OpenAI sent from about 2026-11-20 01:00 UTC for a namespaced (hosted tool
# search) request that was not the first request on its websocket connection.
_TOOL_NAMESPACE_REFUSED = {
    "type": "error",
    "error": {
        "message": "This request does not support namespace in 'tools[15]' with 'store=true'.",
        "type": "invalid_request_error",
        "param": "tools[15]",
        "code": "unsupported_parameter",
    },
    "status": 400,
}


def _tool_namespace_refused(**changes):
    from copy import deepcopy
    from agents.models.openai_responses import ResponsesWebSocketError

    payload = deepcopy(_TOOL_NAMESPACE_REFUSED)
    payload["error"].update(changes)
    return ResponsesWebSocketError(payload)


async def _stream_with_refusals(monkeypatch, failures, *, previous_response_id=None,
                                retries=None, before_error=(), refusal=_input_item_ids_refused):
    """Run the real SDK retry loop over a request the provider refuses `failures` times.

    Uses the websocket model's own retry advice and a stateless request, as the
    runtime sends them. Returns the events, each sent request, the rewinds and the
    raised error (None when the stream finished).
    """
    from copy import deepcopy
    from agents.models.openai_responses import OpenAIResponsesWSModel
    from agents.run_internal.model_retry import stream_response_with_retry
    from openai import AsyncOpenAI

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    if retries is not None:
        monkeypatch.setenv("OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES", str(retries))
    _zero_model_retry_delay(monkeypatch)
    client = AsyncOpenAI(api_key="test")
    model = OpenAIResponsesWSModel(model="gpt-test", openai_client=client)
    call_id = "call_51f898bd67f1441fa60aca2b44e7cb0e"
    request = {"input": [
        {"type": "function_call", "id": "fc_fixture", "name": "read_review_packet",
         "call_id": call_id, "arguments": "{}"},
        {"type": "function_call_output", "call_id": call_id, "output": "{}"},
    ]}
    sent, rewinds, events = [], [], []

    def get_stream():
        async def stream():
            sent.append(deepcopy(request))
            if len(sent) <= failures:
                for event in before_error:
                    yield event
                raise refusal()
            yield {"type": "response.completed"}

        return stream()

    async def rewind():
        rewinds.append(True)

    error = None
    try:
        async for event in stream_response_with_retry(
            get_stream=get_stream, rewind=rewind, retry_settings=build_default_model_retry(),
            get_retry_advice=model.get_retry_advice, previous_response_id=previous_response_id,
            conversation_id=None,
        ):
            events.append(event)
    except Exception as raised:  # Each test asserts the exact error it expects.
        error = raised
    finally:
        await client.close()
    return events, sent, rewinds, error


def test_input_item_id_resends_default_to_one_and_follow_the_env(monkeypatch):
    from src.lib.openai_agents.config import get_responses_input_item_id_retries

    monkeypatch.delenv("OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES", raising=False)
    assert get_responses_input_item_id_retries() == 1
    monkeypatch.setenv("OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES", "2")
    assert get_responses_input_item_id_retries() == 2
    monkeypatch.setenv("OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES", "0")
    assert get_responses_input_item_id_retries() == 0


@pytest.mark.asyncio
async def test_a_request_refused_for_its_input_item_ids_is_resent_once_unchanged(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="src.lib.openai_agents.config"):
        events, sent, rewinds, error = await _stream_with_refusals(monkeypatch, failures=1)
    assert error is None
    assert events == [{"type": "response.completed"}]
    assert len(sent) == 2 and len(rewinds) == 1
    assert sent[1] == sent[0], "the resend keeps the replayed item and its ID exactly"
    assert sent[1]["input"][0]["id"] == "fc_fixture"
    assert "retry attempt 1, resend window 1" in caplog.text and "responses_input_item_ids_refused:" in caplog.text
    marked, = [record for record in caplog.records if getattr(record, "retry_marker", None)]
    assert marked.retry_marker == "responses_input_item_ids_refused"
    assert "user-supplied input item IDs" not in caplog.text, "no frame content in logs"


@pytest.mark.asyncio
async def test_a_second_input_item_id_refusal_is_raised_as_before(monkeypatch):
    from agents.models.openai_responses import ResponsesWebSocketError

    events, sent, _, error = await _stream_with_refusals(monkeypatch, failures=5)
    assert isinstance(error, ResponsesWebSocketError) and error.code == "unsupported_parameter"
    assert len(sent) == 2, "one resend, although OPENAI_MODEL_MAX_RETRIES allows three"
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retries,expected_requests", [(0, 1), (2, 3)])
async def test_input_item_id_resends_follow_their_setting(monkeypatch, retries, expected_requests):
    _, sent, _, error = await _stream_with_refusals(monkeypatch, failures=5, retries=retries)
    assert error is not None and len(sent) == expected_requests


@pytest.mark.asyncio
async def test_an_input_item_id_refusal_after_a_response_event_is_not_resent(monkeypatch):
    """The runner refuses any resend once the model emitted output, such as a tool call."""
    tool_call = {"type": "response.output_item.added",
                 "item": {"type": "function_call", "call_id": "call_fixture", "name": "lookup_record"}}
    events, sent, rewinds, error = await _stream_with_refusals(monkeypatch, failures=1,
                                                               before_error=[tool_call])
    assert error is not None and len(sent) == 1 and rewinds == []
    assert events == [tool_call]


@pytest.mark.asyncio
async def test_a_stateful_request_refused_for_its_input_item_ids_is_not_replayed(monkeypatch):
    _, sent, _, error = await _stream_with_refusals(monkeypatch, failures=1,
                                                    previous_response_id="resp_fixture")
    assert error is not None and len(sent) == 1, "no replay approval for previous_response_id requests"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"param": "tools"},
    {"code": "invalid_value"},
    {"type": "server_error"},
    {"param": None},
], ids=["other-param", "other-code", "other-type", "no-param"])
async def test_other_invalid_request_frames_are_still_not_retried(monkeypatch, changes):
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            raise _input_item_ids_refused(**changes)
            yield  # pragma: no cover - keeps this an async generator

        return stream()

    async def rewind():
        pytest.fail("a different refusal is never resent")

    with pytest.raises(ResponsesWebSocketError):
        async for _event in stream_response_with_retry(
            get_stream=get_stream, rewind=rewind, retry_settings=build_default_model_retry(),
            get_retry_advice=lambda _request: None, previous_response_id=None, conversation_id=None,
        ):
            pass
    assert attempts == 1


@pytest.mark.asyncio
async def test_a_request_refused_for_its_reasoning_input_is_resent_once_unchanged(monkeypatch, caplog):
    with caplog.at_level("WARNING", logger="src.lib.openai_agents.config"):
        events, sent, rewinds, error = await _stream_with_refusals(
            monkeypatch, failures=1, refusal=_reasoning_input_refused)
    assert error is None
    assert events == [{"type": "response.completed"}]
    assert len(sent) == 2 and len(rewinds) == 1
    assert sent[1] == sent[0], "the resend keeps every replayed item exactly"
    assert "retry attempt 1, resend window 1" in caplog.text
    marked, = [record for record in caplog.records if getattr(record, "retry_marker", None)]
    assert marked.retry_marker == "responses_reasoning_input_refused"
    assert "responses_reasoning_input_refused:" in caplog.text
    assert "responses_input_item_ids_refused" not in caplog.text, "each form keeps its own marker"
    assert "store=true" not in caplog.text and "input[2]" not in caplog.text, "no frame content in logs"


@pytest.mark.asyncio
async def test_a_second_reasoning_input_refusal_is_raised(monkeypatch):
    from agents.models.openai_responses import ResponsesWebSocketError

    events, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=5, refusal=_reasoning_input_refused)
    assert isinstance(error, ResponsesWebSocketError) and error.code == "unsupported_parameter"
    assert len(sent) == 2, "one resend, although OPENAI_MODEL_MAX_RETRIES allows three"
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retries,expected_requests", [(0, 1), (2, 3)])
async def test_reasoning_input_resends_follow_the_shared_setting(monkeypatch, retries, expected_requests):
    _, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=5, retries=retries, refusal=_reasoning_input_refused)
    assert error is not None and len(sent) == expected_requests


@pytest.mark.asyncio
async def test_a_reasoning_input_refusal_after_a_response_event_is_not_resent(monkeypatch):
    tool_call = {"type": "response.output_item.added",
                 "item": {"type": "function_call", "call_id": "call_fixture", "name": "lookup_record"}}
    events, sent, rewinds, error = await _stream_with_refusals(
        monkeypatch, failures=1, before_error=[tool_call], refusal=_reasoning_input_refused)
    assert error is not None and len(sent) == 1 and rewinds == []
    assert events == [tool_call]


@pytest.mark.asyncio
async def test_a_stateful_request_refused_for_its_reasoning_input_is_not_replayed(monkeypatch):
    _, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=1, previous_response_id="resp_fixture", refusal=_reasoning_input_refused)
    assert error is not None and len(sent) == 1, "no replay approval for previous_response_id requests"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes", [
    {"param": "input[]"},
    {"param": "input[x]"},
    {"param": "input[-1]"},
    {"param": "input[2].content"},
    {"param": "inputs[2]"},
    {"param": " input[2]"},
    {"code": "invalid_value"},
    {"type": "server_error"},
], ids=["no-index", "word-index", "negative-index", "nested-field", "other-name", "padded",
        "other-code", "other-type"])
async def test_other_indexed_param_frames_are_not_retried(monkeypatch, changes):
    _, sent, rewinds, error = await _stream_with_refusals(
        monkeypatch, failures=5, refusal=lambda: _reasoning_input_refused(**changes))
    assert error is not None and len(sent) == 1 and rewinds == []


@pytest.mark.asyncio
async def test_an_http_400_with_the_same_body_is_not_retried(monkeypatch):
    """Only the Responses websocket frame is resent; an HTTP 400 still fails at once."""
    import httpx2
    from openai import BadRequestError
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    _zero_model_retry_delay(monkeypatch)
    attempts = 0
    response = httpx2.Response(400, request=httpx2.Request("POST", "https://api.openai.com/v1/responses"))

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            raise BadRequestError("refused", response=response, body={"error": _INPUT_ITEM_IDS_REFUSED["error"]})
            yield  # pragma: no cover - keeps this an async generator

        return stream()

    async def rewind():
        pytest.fail("an HTTP 400 is never resent")

    with pytest.raises(BadRequestError):
        async for _event in stream_response_with_retry(
            get_stream=get_stream, rewind=rewind, retry_settings=build_default_model_retry(),
            get_retry_advice=lambda _request: None, previous_response_id=None, conversation_id=None,
        ):
            pass
    assert attempts == 1


class _RecordedWebSocket:
    """A websocket connection the real SDK model sends a request on; it replays fixed frames."""

    def __init__(self, frames):
        self.frames = [json.dumps(frame) for frame in frames]
        self.sent = []
        self.closed = False
        self.state = SimpleNamespace(name="OPEN")

    async def send(self, frame):
        self.sent.append(json.loads(frame))

    async def recv(self):
        return self.frames.pop(0)

    async def close(self):
        self.closed = True
        self.state = SimpleNamespace(name="CLOSED")


@pytest.mark.asyncio
async def test_the_resend_goes_over_a_fresh_websocket_connection(monkeypatch):
    """The real websocket model drops the refused connection; the resend opens a new one."""
    from agents.models.openai_responses import OpenAIResponsesWSModel
    from agents.run_internal.model_retry import stream_response_with_retry
    from openai import AsyncOpenAI

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    _zero_model_retry_delay(monkeypatch)
    completed = {"type": "response.completed", "sequence_number": 1,
                 "response": {"id": "resp_resent", "object": "response", "created_at": 0, "model": "gpt-test",
                              "status": "completed", "output": []}}
    connections = [_RecordedWebSocket([_INPUT_ITEM_IDS_REFUSED]),
                   _RecordedWebSocket([{"type": "response.created", "sequence_number": 0,
                                        "response": {**completed["response"], "status": "in_progress"}},
                                       completed])]
    opened = []

    async def open_connection(self, ws_url, headers, *, connect_timeout):
        opened.append(connections[len(opened)])
        return opened[-1]

    monkeypatch.setattr(OpenAIResponsesWSModel, "_open_websocket_connection", open_connection)
    client = AsyncOpenAI(api_key="test")
    model = OpenAIResponsesWSModel(model="gpt-test", openai_client=client)
    request = {"model": "gpt-test", "input": [
        {"type": "function_call", "id": "fc_fixture", "name": "read_review_packet",
         "call_id": "call_51f898bd67f1441fa60aca2b44e7cb0e", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call_51f898bd67f1441fa60aca2b44e7cb0e", "output": "{}"},
    ]}

    async def rewind():
        pass

    try:
        events = [event async for event in stream_response_with_retry(
            get_stream=lambda: model._iter_websocket_response_events(dict(request)), rewind=rewind,
            retry_settings=build_default_model_retry(), get_retry_advice=model.get_retry_advice,
            previous_response_id=None, conversation_id=None)]
    finally:
        await client.close()
    assert [event.type for event in events] == ["response.created", "response.completed"]
    assert len(opened) == 2 and opened[0] is not opened[1], "a new connection, not the refused one"
    assert opened[0].closed and not opened[1].closed
    assert len(opened[0].sent) == len(opened[1].sent) == 1
    assert opened[1].sent[0] == opened[0].sent[0], "the same request, item IDs included"
    assert opened[1].sent[0]["input"][0]["id"] == "fc_fixture"


_RESENT_RESPONSE = {"id": "resp_resent", "object": "response", "created_at": 0, "model": "gpt-test",
                    "status": "completed", "output": [],
                    "usage": {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2,
                              "input_tokens_details": {"cached_tokens": 0},
                              "output_tokens_details": {"reasoning_tokens": 0}}}
_REPLAYED_INPUT = [
    {"type": "function_call", "id": "fc_fixture", "name": "read_review_packet",
     "call_id": "call_51f898bd67f1441fa60aca2b44e7cb0e", "arguments": "{}"},
    {"type": "function_call_output", "call_id": "call_51f898bd67f1441fa60aca2b44e7cb0e", "output": "{}"},
]


def _ws_model_over(monkeypatch, connections):
    """The real websocket model, opening the given recorded connections in order."""
    from agents.models.openai_responses import OpenAIResponsesWSModel
    from openai import AsyncOpenAI

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    _zero_model_retry_delay(monkeypatch)
    opened = []

    async def open_connection(self, ws_url, headers, *, connect_timeout):
        opened.append(connections[len(opened)])
        return opened[-1]

    monkeypatch.setattr(OpenAIResponsesWSModel, "_open_websocket_connection", open_connection)
    client = AsyncOpenAI(api_key="test")
    return OpenAIResponsesWSModel(model="gpt-test", openai_client=client), client, opened


@pytest.mark.asyncio
async def test_the_non_streaming_path_resends_once_over_a_fresh_connection(monkeypatch):
    from agents.models.interface import ModelTracing
    from agents.run_internal.model_retry import get_response_with_retry

    model, client, opened = _ws_model_over(monkeypatch, [
        _RecordedWebSocket([_INPUT_ITEM_IDS_REFUSED]),
        _RecordedWebSocket([{"type": "response.completed", "sequence_number": 0, "response": _RESENT_RESPONSE}]),
    ])

    async def get_response():
        return await model.get_response(system_instructions=None, input=list(_REPLAYED_INPUT),
            model_settings=ModelSettings(), tools=[], output_schema=None, handoffs=[],
            tracing=ModelTracing.DISABLED, previous_response_id=None, conversation_id=None, prompt=None)

    async def rewind():
        pass

    try:
        response = await get_response_with_retry(get_response=get_response, rewind=rewind,
            retry_settings=build_default_model_retry(), get_retry_advice=model.get_retry_advice,
            previous_response_id=None, conversation_id=None)
    finally:
        await client.close()
    assert response.response_id == "resp_resent"
    assert len(opened) == 2 and opened[0].closed, "the refused connection is dropped, a new one opened"
    assert [len(connection.sent) for connection in opened] == [1, 1]
    assert opened[1].sent[0] == opened[0].sent[0], "the same request frame, item IDs included"
    assert opened[1].sent[0]["input"][0]["id"] == "fc_fixture"


@pytest.mark.asyncio
async def test_the_non_streaming_path_resends_a_reasoning_input_refusal_over_a_fresh_connection(monkeypatch):
    """Fan-out writers run non-streaming; their refused second request is resent once."""
    from agents.models.interface import ModelTracing
    from agents.run_internal.model_retry import get_response_with_retry

    model, client, opened = _ws_model_over(monkeypatch, [
        _RecordedWebSocket([_REASONING_INPUT_REFUSED]),
        _RecordedWebSocket([{"type": "response.completed", "sequence_number": 0, "response": _RESENT_RESPONSE}]),
    ])

    async def get_response():
        return await model.get_response(system_instructions=None, input=list(_REPLAYED_INPUT),
            model_settings=ModelSettings(), tools=[], output_schema=None, handoffs=[],
            tracing=ModelTracing.DISABLED, previous_response_id=None, conversation_id=None, prompt=None)

    async def rewind():
        pass

    try:
        response = await get_response_with_retry(get_response=get_response, rewind=rewind,
            retry_settings=build_default_model_retry(), get_retry_advice=model.get_retry_advice,
            previous_response_id=None, conversation_id=None)
    finally:
        await client.close()
    assert response.response_id == "resp_resent"
    assert len(opened) == 2 and opened[0].closed, "the refused connection is dropped, a new one opened"
    assert opened[1].sent[0] == opened[0].sent[0], "the same request frame"


@pytest.mark.asyncio
async def test_an_item_id_refusal_after_response_created_is_not_resent(monkeypatch):
    """Once the server started a response, a resend could repeat work: the SDK refuses it."""
    from agents.models.openai_responses import ResponsesWebSocketError
    from agents.run_internal.model_retry import stream_response_with_retry

    created = {"type": "response.created", "sequence_number": 0,
               "response": {**_RESENT_RESPONSE, "status": "in_progress", "usage": None}}
    model, client, opened = _ws_model_over(monkeypatch, [
        _RecordedWebSocket([created, _INPUT_ITEM_IDS_REFUSED]),
        _RecordedWebSocket([{"type": "response.completed", "sequence_number": 0, "response": _RESENT_RESPONSE}]),
    ])
    events = []

    async def rewind():
        pytest.fail("a started response is never resent")

    try:
        with pytest.raises(ResponsesWebSocketError) as refused:
            async for event in stream_response_with_retry(
                get_stream=lambda: model._iter_websocket_response_events(
                    {"model": "gpt-test", "input": list(_REPLAYED_INPUT)}),
                rewind=rewind, retry_settings=build_default_model_retry(),
                get_retry_advice=model.get_retry_advice, previous_response_id=None, conversation_id=None):
                events.append(event)
    finally:
        await client.close()
    assert refused.value.code == "unsupported_parameter"
    assert [event.type for event in events] == ["response.created"]
    assert len(opened) == 1, "no second connection, no resend"


@pytest.mark.asyncio
async def test_the_runner_resends_only_the_model_request_and_runs_no_tool_twice(monkeypatch):
    """Through the real SDK runner: one tool run, one streamed tool call, the refused request resent."""
    from copy import deepcopy
    from agents import Agent, Model, ModelSettings, RunConfig, Runner, function_tool
    from openai.types.responses import (
        Response, ResponseCompletedEvent, ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText,
    )

    monkeypatch.setenv("OPENAI_MODEL_MAX_RETRIES", "3")
    _zero_model_retry_delay(monkeypatch)
    tool_runs = []

    @function_tool
    def read_review_packet() -> str:
        """Read the review packet."""
        tool_runs.append("ran")
        return "{}"

    class RefusingOnceModel(Model):
        """Asks for one tool, then OpenAI refuses the follow-up once, as in dev trace 66af9e98."""

        def __init__(self):
            self.inputs = []

        async def get_response(self, *args, **kwargs):
            raise AssertionError("chat runs stream")

        async def stream_response(self, system_instructions, input, *args, **kwargs):
            self.inputs.append(deepcopy(input))
            request = len(self.inputs)
            if request == 2:
                raise _input_item_ids_refused()
            if request == 1:
                output = [ResponseFunctionToolCall(id="fc_fixture", call_id="call_51f898bd67f1441fa60aca2b44e7cb0e",
                                                   name="read_review_packet", arguments="{}", type="function_call")]
            else:
                output = [ResponseOutputMessage(id="msg_fixture", type="message", role="assistant",
                    status="completed", content=[ResponseOutputText(type="output_text", text="Reviewed.",
                                                                    annotations=[])])]
            response = Response.model_construct(id=f"resp_{request}", created_at=0, model="gpt-test",
                object="response", status="completed", usage=None, output=output)
            yield ResponseCompletedEvent(type="response.completed", sequence_number=0, response=response)

    model = RefusingOnceModel()
    agent = Agent(name="Reviewer", model=model, tools=[read_review_packet],
                  model_settings=ModelSettings(retry=build_default_model_retry()))
    result = Runner.run_streamed(agent, "Review the saved records.", run_config=RunConfig(tracing_disabled=True))
    events = [event async for event in result.stream_events()]
    assert tool_runs == ["ran"], "the tool that already ran is not run again"
    assert len(model.inputs) == 3 and model.inputs[2] == model.inputs[1], "only the refused request is resent"
    items = [event.name for event in events if event.type == "run_item_stream_event"]
    assert items.count("tool_called") == 1 and items.count("tool_output") == 1, items
    completed = [event for event in events if event.type == "raw_response_event"
                 and event.data.type == "response.completed"]
    assert [event.data.response.id for event in completed] == ["resp_1", "resp_3"], "nothing streamed twice"
    assert result.final_output == "Reviewed."

def test_openai_responses_websocket_ping_timeout_invalid_env_uses_default(monkeypatch):
    monkeypatch.setenv("OPENAI_RESPONSES_WEBSOCKET_PING_TIMEOUT_SECONDS", "not-a-float")

    assert get_openai_responses_websocket_ping_timeout_seconds() is None


def test_pdf_max_file_size_default_is_500mb(monkeypatch):
    monkeypatch.delenv("PDF_MAX_FILE_SIZE_BYTES", raising=False)

    assert get_pdf_max_file_size_bytes() == 500 * 1024 * 1024


def test_pdf_document_error_message_max_chars_is_configurable(monkeypatch):
    monkeypatch.delenv("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", raising=False)
    assert get_pdf_document_error_message_max_chars() == 1000

    monkeypatch.setenv("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", "17")
    assert get_pdf_document_error_message_max_chars() == 17

    monkeypatch.setenv("PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS", "0")
    assert get_pdf_document_error_message_max_chars() == 1


def test_pdf_extraction_receipt_token_max_chars_is_configurable(monkeypatch):
    monkeypatch.delenv("PDF_EXTRACTION_RECEIPT_TOKEN_MAX_CHARS", raising=False)
    assert get_pdf_extraction_receipt_token_max_chars() == 128

    monkeypatch.setenv("PDF_EXTRACTION_RECEIPT_TOKEN_MAX_CHARS", "32")
    assert get_pdf_extraction_receipt_token_max_chars() == 32

    monkeypatch.setenv("PDF_EXTRACTION_RECEIPT_TOKEN_MAX_CHARS", "0")
    assert get_pdf_extraction_receipt_token_max_chars() == 1


def test_pdf_no_job_orphan_repair_limits_and_mode_are_configurable(monkeypatch):
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_THRESHOLD_SECONDS", "600")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_BATCH_SIZE", "7")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_TIMEOUT_SECONDS", "9")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_RETRY_COUNT", "4")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_APPLY", "true")

    assert get_pdf_no_job_orphan_threshold_seconds() == 600
    assert get_pdf_no_job_orphan_batch_size() == 7
    assert get_pdf_no_job_orphan_repair_timeout_seconds() == 9
    assert get_pdf_no_job_orphan_repair_retry_count() == 4
    assert get_pdf_no_job_orphan_repair_apply() is True


def test_pdf_no_job_orphan_repair_limits_preserve_safety_floors(monkeypatch):
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_THRESHOLD_SECONDS", "1")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_BATCH_SIZE", "0")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_RETRY_COUNT", "-1")
    monkeypatch.setenv("PDF_NO_JOB_ORPHAN_REPAIR_APPLY", "false")

    assert get_pdf_no_job_orphan_threshold_seconds() == 300
    assert get_pdf_no_job_orphan_batch_size() == 1
    assert get_pdf_no_job_orphan_repair_timeout_seconds() == 1
    assert get_pdf_no_job_orphan_repair_retry_count() == 0
    assert get_pdf_no_job_orphan_repair_apply() is False


def test_pdf_max_file_size_env_override_can_raise_former_ceiling(monkeypatch):
    monkeypatch.setenv("PDF_MAX_FILE_SIZE_BYTES", str(600 * 1024 * 1024))

    assert get_pdf_max_file_size_bytes() == 600 * 1024 * 1024


def test_pdf_max_file_size_accepts_persisted_integer_boundary(monkeypatch):
    monkeypatch.setenv("PDF_MAX_FILE_SIZE_BYTES", "2147483647")

    assert get_pdf_max_file_size_bytes() == 2_147_483_647


def test_pdf_max_file_size_accepts_leading_zero_representation(monkeypatch):
    monkeypatch.setenv("PDF_MAX_FILE_SIZE_BYTES", "0000000005")

    assert get_pdf_max_file_size_bytes() == 5


@pytest.mark.parametrize(
    "configured_value",
    ["", "0", "-1", "500MB", "2147483648", "١٢٣"],
)
def test_pdf_max_file_size_rejects_invalid_or_unpersistable_values(
    monkeypatch,
    configured_value,
):
    monkeypatch.setenv("PDF_MAX_FILE_SIZE_BYTES", configured_value)

    with pytest.raises(ValueError, match="PDF_MAX_FILE_SIZE_BYTES"):
        get_pdf_max_file_size_bytes()


def test_pdf_upload_max_page_count_defaults_to_300(monkeypatch):
    monkeypatch.delenv("PDF_UPLOAD_MAX_PAGE_COUNT", raising=False)

    assert get_pdf_upload_max_page_count() == 300


def test_pdf_upload_max_page_count_env_override(monkeypatch):
    monkeypatch.setenv("PDF_UPLOAD_MAX_PAGE_COUNT", "120")

    assert get_pdf_upload_max_page_count() == 120


@pytest.mark.parametrize("configured_value", ["0", "-5"])
def test_pdf_upload_max_page_count_defends_positive_invariant(
    monkeypatch,
    configured_value,
):
    monkeypatch.setenv("PDF_UPLOAD_MAX_PAGE_COUNT", configured_value)

    assert get_pdf_upload_max_page_count() == 1


def test_inspect_results_display_limits_are_env_configured(monkeypatch):
    monkeypatch.setenv("INSPECT_RESULTS_LIST_PAGE_SIZE", "7")
    monkeypatch.setenv("INSPECT_RESULTS_VALIDATION_PAGE_SIZE", "9")

    assert get_inspect_results_list_page_size() == 7
    assert get_inspect_results_validation_page_size() == 9


def test_inspect_results_display_limits_clamp_to_positive(monkeypatch):
    monkeypatch.setenv("INSPECT_RESULTS_LIST_PAGE_SIZE", "0")
    monkeypatch.setenv("INSPECT_RESULTS_VALIDATION_PAGE_SIZE", "-3")

    assert get_inspect_results_list_page_size() == 1
    assert get_inspect_results_validation_page_size() == 1


def test_domain_runtime_inspection_page_limits_are_env_configured(monkeypatch):
    monkeypatch.setenv("DOMAIN_RUNTIME_INSPECTION_DEFAULT_LIMIT", "5")
    monkeypatch.setenv("DOMAIN_RUNTIME_INSPECTION_MAX_LIMIT", "7")

    assert get_domain_runtime_inspection_default_limit() == 5
    assert get_domain_runtime_inspection_max_limit() == 7


def test_domain_runtime_inspection_page_limits_clamp_to_positive(monkeypatch):
    monkeypatch.setenv("DOMAIN_RUNTIME_INSPECTION_DEFAULT_LIMIT", "0")
    monkeypatch.setenv("DOMAIN_RUNTIME_INSPECTION_MAX_LIMIT", "-1")

    assert get_domain_runtime_inspection_default_limit() == 1
    assert get_domain_runtime_inspection_max_limit() == 1


def test_get_api_key_uses_provider_env_mapping(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_default_runner_provider",
        lambda: SimpleNamespace(provider_id="openai"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="openai",
                api_key_env="OPENAI_API_KEY",
                base_url_env="OPENAI_BASE_URL",
                default_base_url="",
            )
            if provider_id == "openai"
            else None
        ),
    )

    with patch.dict(os.environ, {"OPENAI_API_KEY": "test-key"}):
        assert get_api_key() == "test-key"


def test_get_base_url_prefers_env_then_default(monkeypatch):
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="groq",
                api_key_env="GROQ_API_KEY",
                base_url_env="GROQ_BASE_URL",
                default_base_url="https://fallback.groq.local/v1",
            )
            if provider_id == "groq"
            else None
        ),
    )

    with patch.dict(os.environ, {"GROQ_BASE_URL": "https://env.groq.local/v1"}):
        assert get_base_url("groq") == "https://env.groq.local/v1"

    with patch.dict(os.environ, {}, clear=True):
        assert get_base_url("groq") == "https://fallback.groq.local/v1"


@pytest.mark.parametrize("api_key", [None, "   "])
def test_get_model_for_agent_requires_native_provider_key(monkeypatch, api_key):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="openai"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="openai",
                driver="openai_native",
                api_key_env="OPENAI_API_KEY",
                base_url_env="OPENAI_BASE_URL",
                default_base_url=None,
                api_mode="responses",
                supports_parallel_tool_calls=True,
            )
            if provider_id == "openai"
            else None
        ),
    )
    if api_key is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", api_key)

    with pytest.raises(ValueError, match="OPENAI_API_KEY environment variable not set"):
        get_model_for_agent("gpt-test")


def test_get_model_for_agent_supports_openai_compatible_provider(monkeypatch):
    captured = {}

    model_object = SimpleNamespace()

    class FakeOpenAIProvider:
        def __init__(self, **kwargs):
            captured["provider_kwargs"] = kwargs

        def get_model(self, model):
            captured["model"] = model
            return model_object

    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="org_custom"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="org_custom",
                driver="openai_compatible",
                api_key_env="ORG_CUSTOM_API_KEY",
                base_url_env="ORG_CUSTOM_BASE_URL",
                default_base_url="https://org-custom.example/v1",
                api_mode="chat_completions",
                supports_parallel_tool_calls=True,
            )
            if provider_id == "org_custom"
            else None
        ),
    )
    monkeypatch.setattr(
        "agents.OpenAIProvider",
        FakeOpenAIProvider,
    )

    with patch.dict(
        os.environ,
        {
            "ORG_CUSTOM_API_KEY": "org-key",
            "ORG_CUSTOM_BASE_URL": "https://runtime-org.example/v1",
        },
    ):
        model = get_model_for_agent("model-x")

    assert model is model_object
    assert captured["model"] == "model-x"
    assert captured["provider_kwargs"]["use_responses"] is False
    assert captured["provider_kwargs"]["use_responses_websocket"] is False
    assert captured["provider_kwargs"]["strict_feature_validation"] is True
    compatible_client = captured["provider_kwargs"]["openai_client"]
    assert str(compatible_client.base_url) == "https://runtime-org.example/v1/"
    assert compatible_client.api_key == "org-key"
    assert compatible_client.max_retries == 2
    assert getattr(model, "_agr_provider_id") == "org_custom"


@pytest.mark.asyncio
async def test_get_model_for_agent_explicit_client_ignores_registered_native_default(
    monkeypatch,
):
    from agents.models import openai_provider
    from openai import AsyncOpenAI

    native_client = AsyncOpenAI(
        api_key="native-key",
        base_url="https://api.openai.com/v1",
    )
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="groq"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="groq",
                driver="openai_compatible",
                api_key_env="GROQ_API_KEY",
                base_url_env="GROQ_BASE_URL",
                default_base_url="https://api.groq.com/openai/v1",
                api_mode="chat_completions",
                supports_parallel_tool_calls=True,
            )
            if provider_id == "groq"
            else None
        ),
    )
    monkeypatch.setenv("GROQ_API_KEY", "groq-key")
    monkeypatch.setenv("GROQ_BASE_URL", "https://api.groq.com/openai/v1")

    monkeypatch.setattr(
        openai_provider._openai_shared,
        "_default_openai_client",
        native_client,
    )
    model = get_model_for_agent("stub-groq-model")

    compatible_client = getattr(model, "_client")
    try:
        assert str(compatible_client.base_url) == "https://api.groq.com/openai/v1/"
        assert compatible_client.api_key == "groq-key"
        assert compatible_client._client is openai_provider.shared_http_client()
        assert runtime_model_uses_provider(model, "groq") is True
        assert runtime_model_uses_provider(model, "openai") is False
    finally:
        await native_client.close()


def test_get_model_for_agent_preserves_namespaced_model_id(monkeypatch):
    captured = {}

    class FakeOpenAIProvider:
        def __init__(self, **kwargs):
            captured["provider_kwargs"] = kwargs

        def get_model(self, model):
            captured["model"] = model
            return SimpleNamespace()

    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="groq"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="groq",
                driver="openai_compatible",
                api_key_env="GROQ_API_KEY",
                base_url_env="GROQ_BASE_URL",
                default_base_url="https://api.groq.com/openai/v1",
                api_mode="chat_completions",
                supports_parallel_tool_calls=True,
            )
            if provider_id == "groq"
            else None
        ),
    )
    monkeypatch.setattr(
        "agents.OpenAIProvider",
        FakeOpenAIProvider,
    )

    with patch.dict(
        os.environ,
        {
            "GROQ_API_KEY": "groq-key",
            "GROQ_BASE_URL": "https://api.groq.com/openai/v1",
        },
    ):
        get_model_for_agent("stub-groq-model")

    assert captured["model"] == "stub-groq-model"
    compatible_client = captured["provider_kwargs"]["openai_client"]
    assert str(compatible_client.base_url) == "https://api.groq.com/openai/v1/"
    assert compatible_client.api_key == "groq-key"


@pytest.mark.asyncio
async def test_get_model_for_agent_builds_single_attempt_openrouter_adapter(monkeypatch):
    monkeypatch.setenv("LLM_DISABLED_PROVIDERS", "")
    attempts = 0

    async def failing_route(_request):
        nonlocal attempts
        attempts += 1
        return httpx2.Response(500, json={"error": {"message": "redacted"}})

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(failing_route))
    monkeypatch.setattr(
        "agents.models.openai_provider.shared_http_client",
        lambda: http_client,
    )
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="openrouter"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="openrouter",
                driver="openai_compatible",
                api_key_env="OPENROUTER_API_KEY",
                base_url_env=None,
                default_base_url="https://openrouter.ai/api/v1",
                api_mode="chat_completions",
                supports_parallel_tool_calls=True,
                request_extra_body={
                    "provider": {
                        "allow_fallbacks": False,
                        "require_parameters": True,
                    }
                },
                request_headers={"X-OpenRouter-Metadata": "enabled"},
                forbidden_request_fields=("models", "fallbacks"),
                omit_usage_request=True,
                omit_parallel_tool_calls_when_enabled=True,
                telemetry_adapter="openrouter",
            )
            if provider_id == "openrouter"
            else None
        ),
    )
    monkeypatch.setenv("OPENROUTER_API_KEY", "fake-openrouter-key")

    monkeypatch.setenv("OPENAI_COMPATIBLE_HTTP_MAX_RETRIES", "7")
    model = get_model_for_agent("deepseek/deepseek-v4-pro-0813")

    assert type(model).__name__ == "ProviderConfiguredChatCompletionsModel"
    assert getattr(model, "model") == "deepseek/deepseek-v4-pro-0813"
    assert getattr(model, "_agr_provider_id") == "openrouter"
    assert model._apply_provider_policy(
        ModelSettings(parallel_tool_calls=True)
    ).parallel_tool_calls is None
    client = getattr(model, "_client")
    assert client.max_retries == 0

    with pytest.raises(InternalServerError):
        await client.chat.completions.create(
            model="deepseek/deepseek-v4-pro-0813",
            messages=[{"role": "user", "content": "redacted"}],
        )

    assert attempts == 1
    await client.close()


def test_openai_compatible_http_max_retries_is_environment_configurable(monkeypatch):
    monkeypatch.setenv("OPENAI_COMPATIBLE_HTTP_MAX_RETRIES", "4")
    assert get_openai_compatible_http_max_retries() == 4

    monkeypatch.setenv("OPENAI_COMPATIBLE_HTTP_MAX_RETRIES", "-1")
    assert get_openai_compatible_http_max_retries() == 0


@pytest.mark.parametrize(
    ("api_mode", "expected_type_name"),
    [
        ("chat_completions", "OpenAIChatCompletionsModel"),
        ("responses", "OpenAIResponsesModel"),
    ],
)
def test_get_model_for_agent_selects_direct_agents_sdk_adapter(
    monkeypatch,
    api_mode,
    expected_type_name,
):
    monkeypatch.setattr(
        "src.lib.config.models_loader.get_model",
        lambda _model_id: SimpleNamespace(provider="compatible"),
    )
    monkeypatch.setattr(
        "src.lib.config.providers_loader.get_provider",
        lambda provider_id: (
            SimpleNamespace(
                provider_id="compatible",
                driver="openai_compatible",
                api_key_env="COMPATIBLE_API_KEY",
                base_url_env=None,
                default_base_url="https://compatible.example/v1",
                api_mode=api_mode,
                supports_parallel_tool_calls=True,
            )
            if provider_id == "compatible"
            else None
        ),
    )
    monkeypatch.setenv("COMPATIBLE_API_KEY", "test-compatible-key")

    model = get_model_for_agent("compatible-model")

    assert type(model).__name__ == expected_type_name
    assert getattr(model, "model") == "compatible-model"


def test_provider_import_deadline_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_document_source_import_timeout_seconds

    # One hour: ABC's cold start plus its own 30 minutes per file, with margin
    # (KANBAN-1976 / ALL-1460, P7w).
    monkeypatch.delenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", raising=False)
    assert get_document_source_import_timeout_seconds() == 3600.0
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "900")
    assert get_document_source_import_timeout_seconds() == 900.0


def test_provider_dead_wait_polls_default_floor_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_document_source_dead_wait_polls

    monkeypatch.delenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", raising=False)
    assert get_document_source_dead_wait_polls() == 3
    monkeypatch.setenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", "5")
    assert get_document_source_dead_wait_polls() == 5
    # At 1 a living iteration (a poll plus two provider requests) can pass the threshold.
    monkeypatch.setenv("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", "1")
    with pytest.raises(ValueError, match="DOCUMENT_SOURCE_DEAD_WAIT_POLLS"):
        get_document_source_dead_wait_polls()


def test_provider_poll_interval_has_a_five_second_minimum(monkeypatch):
    from src.lib.openai_agents.config import get_document_source_poll_interval_seconds

    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "2")
    with pytest.raises(ValueError, match="DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"):
        get_document_source_poll_interval_seconds()


@pytest.mark.parametrize(
    ("env", "named"),
    [
        # An .env still pinning the old 2 s poll: refused, whatever the deadline.
        ({"DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "2"}, "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"),
        # ceil(3600 / 5) + 5 = 725 polls in one wait: more than 400.
        ({"DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "5"}, "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"),
        # ALL-1678: ceil(3600 / 9) + 5 = 405 polls (reads and the two conversion requests);
        # the old reads-only ratio let it through.
        ({"DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "9"}, "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"),
        ({"DOCUMENT_SOURCE_DEAD_WAIT_POLLS": "1"}, "DOCUMENT_SOURCE_DEAD_WAIT_POLLS"),
    ],
)
def test_startup_refuses_document_source_wait_settings_that_would_hammer_the_provider(
    monkeypatch, env, named
):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    for key in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_DEAD_WAIT_POLLS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(DocumentSourceWaitSettingsError, match=named):
        validate_document_source_wait_settings()


@pytest.mark.parametrize("key", [
    "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
    "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_startup_refuses_a_wait_setting_that_is_not_a_finite_number(monkeypatch, key, value):
    """nan passed the old checks and failed every import after its first poll;
    inf made every wait sleep to its deadline."""
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    for name in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_DEAD_WAIT_POLLS",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, value)

    with pytest.raises(DocumentSourceWaitSettingsError, match=key):
        validate_document_source_wait_settings()


def test_startup_logs_the_effective_wait_settings_only(monkeypatch, caplog):
    """An override that pins the deadline below the new default is not unsafe,
    so it is not refused; the start-up log line makes it visible."""
    import logging

    from src.lib.openai_agents.config import validate_document_source_wait_settings

    for name in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_DEAD_WAIT_POLLS",
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS",
        "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS",
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
        "DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS",
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "600")

    with caplog.at_level(logging.INFO, logger="src.lib.openai_agents.config"):
        validate_document_source_wait_settings()

    lines = [record.getMessage() for record in caplog.records if "wait settings" in record.getMessage()]
    assert lines == [
        "Document-source wait settings: DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS=30, "
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS=600, DOCUMENT_SOURCE_DEAD_WAIT_POLLS=3, "
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS=10800, DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS=900, "
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS=60, DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS=3, "
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT=400"
    ]


def test_startup_accepts_the_default_wait_settings_and_the_limit_itself(monkeypatch):
    from src.lib.openai_agents.config import (
        get_document_source_max_polls_per_wait,
        validate_document_source_wait_settings,
    )

    for key in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_DEAD_WAIT_POLLS",
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS",
        "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS",
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
        "DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS",
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT",
    ):
        monkeypatch.delenv(key, raising=False)
    validate_document_source_wait_settings()  # 3600 / 30 = 120 polls

    assert get_document_source_max_polls_per_wait() == 400
    # ALL-1678: the ceiling counts requests: the smallest settings that fit 400.
    # ceil(3600 / 9.12) + 5 = 400; ceil(10,800 / 26.94) - 1 = 400.
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "9.12")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "26.94")
    validate_document_source_wait_settings()


def test_provider_poll_interval_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_document_source_poll_interval_seconds

    # 30 s keeps a long wait well under the ~1,000 requests after which an ABC
    # worker is recycled (KANBAN-1976 / ALL-1460, P7w).
    monkeypatch.delenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", raising=False)
    assert get_document_source_poll_interval_seconds() == 30.0
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "5")
    assert get_document_source_poll_interval_seconds() == 5.0


def test_document_main_converted_text_cap_default_override_and_validation(monkeypatch):
    from src.lib.openai_agents.config import (
        get_document_main_max_converted_text_bytes,
        validate_document_main_converted_text_limit,
    )

    monkeypatch.delenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", raising=False)
    monkeypatch.delenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", raising=False)
    assert get_document_main_max_converted_text_bytes() == 1_000_000
    validate_document_main_converted_text_limit()

    monkeypatch.setenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", "750000")
    assert get_document_main_max_converted_text_bytes() == 750_000
    validate_document_main_converted_text_limit()

    # Exact equality with DOCUMENT_PAPER_MAX_TEXT_BYTES is allowed.
    monkeypatch.setenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", "2000000")
    assert get_document_main_max_converted_text_bytes() == 2_000_000
    validate_document_main_converted_text_limit()

    # Invalid positive-integer values fail loudly.
    for invalid in ("", "0", "-1", "not-an-int", "1000.5"):
        monkeypatch.setenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", invalid)
        with pytest.raises(ValueError, match="DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"):
            get_document_main_max_converted_text_bytes()
        with pytest.raises(RuntimeError, match="DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"):
            validate_document_main_converted_text_limit()

    # Exceeding DOCUMENT_PAPER_MAX_TEXT_BYTES fails loudly at getter and startup.
    monkeypatch.setenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", "2000001")
    with pytest.raises(ValueError, match="DOCUMENT_PAPER_MAX_TEXT_BYTES"):
        get_document_main_max_converted_text_bytes()
    with pytest.raises(RuntimeError, match="DOCUMENT_PAPER_MAX_TEXT_BYTES"):
        validate_document_main_converted_text_limit()

    # Lowering DOCUMENT_PAPER_MAX_TEXT_BYTES below the main limit also fails loudly.
    monkeypatch.delenv("DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES", raising=False)
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "500000")
    with pytest.raises(ValueError, match="DOCUMENT_PAPER_MAX_TEXT_BYTES"):
        get_document_main_max_converted_text_bytes()
    with pytest.raises(RuntimeError, match="DOCUMENT_PAPER_MAX_TEXT_BYTES"):
        validate_document_main_converted_text_limit()


def test_document_file_converted_text_cap_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_document_file_max_converted_text_bytes

    monkeypatch.delenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", raising=False)
    assert get_document_file_max_converted_text_bytes() == 1_000_000
    monkeypatch.setenv("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "250000")
    assert get_document_file_max_converted_text_bytes() == 250_000


def test_paper_file_and_text_limits_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import (
        get_document_max_files_per_paper,
        get_document_paper_max_text_bytes,
    )

    monkeypatch.delenv("DOCUMENT_MAX_FILES_PER_PAPER", raising=False)
    monkeypatch.delenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", raising=False)
    assert get_document_max_files_per_paper() == 20
    assert get_document_paper_max_text_bytes() == 2_000_000
    monkeypatch.setenv("DOCUMENT_MAX_FILES_PER_PAPER", "11")
    monkeypatch.setenv("DOCUMENT_PAPER_MAX_TEXT_BYTES", "1500000")
    assert get_document_max_files_per_paper() == 11
    assert get_document_paper_max_text_bytes() == 1_500_000


def test_supplement_pdf_byte_cap_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_document_file_max_pdf_bytes

    monkeypatch.delenv("DOCUMENT_FILE_MAX_PDF_BYTES", raising=False)
    assert get_document_file_max_pdf_bytes() == 20_000_000
    monkeypatch.setenv("DOCUMENT_FILE_MAX_PDF_BYTES", "12000000")
    assert get_document_file_max_pdf_bytes() == 12_000_000


def test_document_file_piece_count_lock_wait_seconds_default_override_and_bounds(monkeypatch):
    from src.lib.openai_agents.config import get_document_file_piece_count_lock_wait_seconds

    monkeypatch.delenv("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", raising=False)
    assert get_document_file_piece_count_lock_wait_seconds() == 10.0
    monkeypatch.setenv("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", "25.5")
    assert get_document_file_piece_count_lock_wait_seconds() == 25.5
    monkeypatch.setenv("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", "0.01")
    assert get_document_file_piece_count_lock_wait_seconds() == 0.1
    for invalid in ("nan", "inf", "-inf", "not-a-float"):
        monkeypatch.setenv("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", invalid)
        assert get_document_file_piece_count_lock_wait_seconds() == 10.0


def test_inspect_results_object_pages_are_env_configured(monkeypatch):
    from src.lib.openai_agents.config import (
        get_inspect_results_object_max_page_size,
        get_inspect_results_object_page_size,
    )

    assert get_inspect_results_object_page_size() == 20
    assert get_inspect_results_object_max_page_size() == 100
    monkeypatch.setenv("INSPECT_RESULTS_OBJECT_PAGE_SIZE", "7")
    monkeypatch.setenv("INSPECT_RESULTS_OBJECT_MAX_PAGE_SIZE", "0")
    assert get_inspect_results_object_page_size() == 7
    assert get_inspect_results_object_max_page_size() == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('unsafe,retries,failures,expected_attempts', [
    (False, 2, 1, 2), (False, 2, 5, 3), (True, 2, 1, 1), (False, 0, 1, 1),
])
async def test_overload_policy_obeys_real_sdk_provider_advice(
    monkeypatch, unsafe, retries, failures, expected_attempts,
):
    from agents.models.openai_responses import get_openai_retry_advice
    from agents.run_internal.model_retry import stream_response_with_retry

    monkeypatch.setenv('OPENAI_MODEL_MAX_RETRIES', str(retries))
    _zero_model_retry_delay(monkeypatch)
    attempts = 0

    def get_stream():
        async def stream():
            nonlocal attempts
            attempts += 1
            if attempts <= failures:
                error = _responses_websocket_error()
                if unsafe:
                    error.unsafe_to_replay = True
                raise error
            yield {'type': 'response.completed'}
        return stream()

    async def rewind():
        pass

    async def consume():
        return [event async for event in stream_response_with_retry(
            get_stream=get_stream, rewind=rewind,
            retry_settings=build_default_model_retry(),
            get_retry_advice=get_openai_retry_advice,
            previous_response_id='previous-response', conversation_id=None,
        )]

    if unsafe or failures > retries:
        with pytest.raises(Exception) as error:
            await consume()
        assert error.value.code == 'server_is_overloaded'
    else:
        assert await consume() == [{'type': 'response.completed'}]
    assert attempts == expected_attempts


@pytest.mark.parametrize("raw", [None, "", "  ", "{}"])
def test_capacity_overrides_unset_or_empty_uses_catalog(monkeypatch, raw):
    from src.lib.openai_agents.config import get_agent_model_capacity_overrides
    if raw is None:
        monkeypatch.delenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", raising=False)
    else:
        monkeypatch.setenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", raw)
    assert get_agent_model_capacity_overrides() == {}


@pytest.mark.parametrize("raw", ["not-json", "[]", '{"gpt-test":{"max_input_tokens":0}}'])
def test_capacity_overrides_malformed_nonempty_is_rejected(monkeypatch, raw):
    from src.lib.openai_agents.config import get_agent_model_capacity_overrides
    monkeypatch.setenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", raw)
    with pytest.raises(ValueError):
        get_agent_model_capacity_overrides()


@pytest.mark.parametrize("param,recognised", [
    ("tools[0]", True), ("tools[14]", True), ("tools[15]", True),
    ("tools", False), ("tools[x]", False), ("tools[]", False), ("tools[-1]", False),
    ("tools[015]", False), ("tools[15].namespace", False), (" tools[15]", False),
    ("input", False), ("input[2]", False),
])
def test_tool_namespace_refusals_are_recognised_by_their_typed_param_only(param, recognised):
    from src.lib.openai_agents.config import (
        is_reasoning_input_refusal, is_tool_namespace_refusal, unsupported_parameter_frame_param,
    )

    error = _tool_namespace_refused(param=param)
    assert is_tool_namespace_refusal(error) is recognised
    if param.startswith("tools"):
        assert is_reasoning_input_refusal(error) is False
    # The message is never read: a different message with the same typed fields still matches.
    assert is_tool_namespace_refusal(_tool_namespace_refused(param=param, message="other")) is recognised
    assert unsupported_parameter_frame_param(error) == param


@pytest.mark.parametrize("changes", [
    {"code": "invalid_value"}, {"type": "server_error"},
], ids=["other-code", "other-type"])
def test_other_tool_frames_are_not_tool_namespace_refusals(changes):
    from src.lib.openai_agents.config import is_tool_namespace_refusal

    assert is_tool_namespace_refusal(_tool_namespace_refused(**changes)) is False


@pytest.mark.asyncio
async def test_a_request_refused_for_a_tool_namespace_is_resent_once_unchanged(monkeypatch, caplog):
    import logging

    caplog.set_level(logging.INFO)
    events, sent, rewinds, error = await _stream_with_refusals(
        monkeypatch, failures=1, refusal=_tool_namespace_refused)
    assert error is None
    assert events == [{"type": "response.completed"}]
    assert len(sent) == 2 and len(rewinds) == 1
    assert sent[1] == sent[0], "the resend is the same request"
    marked, = [record for record in caplog.records if getattr(record, "retry_marker", None)]
    assert marked.retry_marker == "responses_tool_namespace_refused"
    assert marked.refused_param == "tools[15]"
    assert "responses_tool_namespace_refused: resending" in caplog.text
    assert "tool namespace param tools[15]" in caplog.text
    assert "responses_input_item_ids_refused" not in caplog.text
    assert "responses_reasoning_input_refused" not in caplog.text
    assert "store=true" not in caplog.text, "the frame message is not logged"


@pytest.mark.asyncio
async def test_a_second_tool_namespace_refusal_is_raised(monkeypatch):
    from agents.models.openai_responses import ResponsesWebSocketError

    events, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=5, refusal=_tool_namespace_refused)
    assert isinstance(error, ResponsesWebSocketError) and error.code == "unsupported_parameter"
    assert error.payload["error"]["param"] == "tools[15]"
    assert len(sent) == 2, "one resend, although OPENAI_MODEL_MAX_RETRIES allows three"
    assert events == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retries,expected_requests", [(0, 1), (2, 3)])
async def test_tool_namespace_resends_follow_the_shared_setting(monkeypatch, retries, expected_requests):
    _, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=5, retries=retries, refusal=_tool_namespace_refused)
    assert error is not None and len(sent) == expected_requests


@pytest.mark.asyncio
async def test_a_tool_namespace_refusal_after_a_response_event_is_not_resent(monkeypatch):
    tool_call = {"type": "response.output_item.added",
                 "item": {"type": "function_call", "call_id": "call_fixture", "name": "lookup_record"}}
    events, sent, rewinds, error = await _stream_with_refusals(
        monkeypatch, failures=1, before_error=[tool_call], refusal=_tool_namespace_refused)
    assert error is not None and len(sent) == 1 and rewinds == []
    assert events == [tool_call]


@pytest.mark.asyncio
async def test_a_stateful_request_refused_for_a_tool_namespace_is_not_replayed(monkeypatch):
    _, sent, _, error = await _stream_with_refusals(
        monkeypatch, failures=1, previous_response_id="resp_fixture", refusal=_tool_namespace_refused)
    assert error is not None and len(sent) == 1, "no replay approval for previous_response_id requests"


@pytest.mark.asyncio
@pytest.mark.parametrize("refusal,marker", [
    (_input_item_ids_refused, "responses_input_item_ids_refused"),
    (_reasoning_input_refused, "responses_reasoning_input_refused"),
])
async def test_the_existing_refusal_resends_keep_their_own_markers(monkeypatch, caplog, refusal, marker):
    import logging

    caplog.set_level(logging.INFO)
    _, sent, _, error = await _stream_with_refusals(monkeypatch, failures=1, refusal=refusal)
    assert error is None and len(sent) == 2
    marked, = [record for record in caplog.records if getattr(record, "retry_marker", None)]
    assert marked.retry_marker == marker
    assert "responses_tool_namespace_refused" not in caplog.text


_NAMESPACED_FRAME_TOOLS = [
    {"type": "tool_search", "execution": "server"},
    {"type": "namespace", "name": "evidence_maintenance", "description": "Evidence upkeep.",
     "tools": [{"type": "function", "name": "get_recorded_evidence", "defer_loading": True,
                "parameters": {"type": "object", "properties": {}}, "strict": True}]},
]


@pytest.mark.asyncio
async def test_concurrent_grouped_chat_specialists_each_get_a_fresh_connection(monkeypatch):
    import asyncio

    from agents import Agent, OpenAIProvider, RunConfig, function_tool
    from agents.models.openai_responses import OpenAIResponsesWSModel
    from openai import AsyncOpenAI

    from src.lib.config.tool_loading_loader import ToolLoadingPolicy
    from src.lib.openai_agents import runner, tool_surface
    from src.lib.openai_agents.agents import supervisor_agent
    from tests.sdk_tool_context_support import tool_context

    class NamespaceRefusingSocket(_RecordedWebSocket):
        async def send(self, frame):
            await super().send(frame)
            grouped = any(tool["type"] == "namespace" for tool in self.sent[-1].get("tools", []))
            if grouped and len(self.sent) > 1:
                event = _TOOL_NAMESPACE_REFUSED
            else:
                message = {
                    "type": "message", "id": "msg_test", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": "complete", "annotations": []}],
                }
                event = {
                    "type": "response.completed", "sequence_number": 0,
                    "response": {**_RESENT_RESPONSE, "output": [message]},
                }
            self.frames.append(json.dumps(event))
            await asyncio.sleep(0)  # Let sibling calls run while the request is in flight.

    sockets = []

    async def connect(self, ws_url, headers, *, connect_timeout):
        socket = NamespaceRefusingSocket([])
        sockets.append(socket)
        return socket

    def resources():
        def count_tokens(request):
            assert request.url.path.endswith("/responses/input_tokens")
            return httpx2.Response(200, json={"input_tokens": 10, "object": "response.input_tokens"})

        http = httpx2.AsyncClient(transport=httpx2.MockTransport(count_tokens))
        client = AsyncOpenAI(api_key="test", http_client=http)
        provider = OpenAIProvider(openai_client=client, use_responses_websocket=True)
        return runner.OwnedOpenAIResources(client=client, provider=provider)

    monkeypatch.setattr(OpenAIResponsesWSModel, "_open_websocket_connection", connect)
    monkeypatch.setattr(runner, "_build_owned_openai_resources", resources)
    monkeypatch.setattr(tool_surface, "resolve_tool_loading_policy",
                        lambda *_: ToolLoadingPolicy(mode="deferred"))
    monkeypatch.setattr(tool_surface, "declarative_namespace_resolver",
                        lambda: {"lookup": ("references", "Reference lookups.")}.get)
    _zero_model_retry_delay(monkeypatch)

    @function_tool
    def lookup() -> str:
        """Look up a reference."""
        return "found"

    ledger = supervisor_agent.SupervisorCallLedger(max_total_calls=3, max_calls_per_tool=1)
    parent = resources()
    parent_config = RunConfig(model_provider=parent.provider, tracing_disabled=True)

    async def invoke(name, tools):
        agent = Agent(
            name=name, instructions="Answer the query.", model="gpt-6.2-sol", tools=tools,
            model_settings=ModelSettings(retry=build_default_model_retry()),
        )
        tool = supervisor_agent._create_streaming_tool(
            agent, name, name, name, ledger=ledger, propagate_errors=True,
        )
        arguments = json.dumps({"query": "test query"})
        ctx = tool_context(name, arguments, run_config=parent_config)
        return await tool.on_invoke_tool(ctx, arguments)

    try:
        assert await invoke("eager", []) == "complete"
        assert await asyncio.gather(invoke("first", [lookup]), invoke("second", [lookup])) == [
            "complete", "complete",
        ]
        assert len(sockets) == 3
        assert [len(socket.sent) for socket in sockets] == [1, 1, 1]
        assert [socket.closed for socket in sockets] == [False, True, True]
        for socket in sockets[1:]:
            frame, = socket.sent
            assert any(tool["type"] == "namespace" for tool in frame["tools"])
            assert "store" not in frame
    finally:
        await runner.close_owned_openai_resources(parent)


@pytest.mark.asyncio
async def test_a_tool_namespace_refusal_on_a_warm_connection_is_resent_on_a_new_connection(monkeypatch):
    """The refusal happens on a reused connection; the resend must not reuse it."""
    from agents.run_internal.model_retry import stream_response_with_retry

    def completed(response_id):
        return {"type": "response.completed", "sequence_number": 1,
                "response": {**_RESENT_RESPONSE, "id": response_id}}

    warm = _RecordedWebSocket([completed("resp_warm"), _TOOL_NAMESPACE_REFUSED])
    fresh = _RecordedWebSocket([completed("resp_resent")])
    model, client, opened = _ws_model_over(monkeypatch, [warm, fresh])

    async def rewind():
        pass

    try:
        # An earlier request (the supervisor's) warms the connection.
        warmup = [event async for event in model._iter_websocket_response_events(
            {"model": "gpt-test", "input": "hello"})]
        assert [event.type for event in warmup] == ["response.completed"] and len(opened) == 1
        events = [event async for event in stream_response_with_retry(
            get_stream=lambda: model._iter_websocket_response_events(
                {"model": "gpt-test", "input": list(_REPLAYED_INPUT), "tools": _NAMESPACED_FRAME_TOOLS}),
            rewind=rewind, retry_settings=build_default_model_retry(),
            get_retry_advice=model.get_retry_advice, previous_response_id=None, conversation_id=None)]
    finally:
        await client.close()
    assert [event.type for event in events] == ["response.completed"]
    assert len(opened) == 2 and opened[1] is fresh, "the resend opened a new connection"
    assert warm.closed, "the refused warm connection was dropped"
    assert len(warm.sent) == 2 and len(fresh.sent) == 1
    assert fresh.sent[0] == warm.sent[1], "the same request frame, namespaces and store unchanged"
    assert "store" not in fresh.sent[0] and fresh.sent[0]["tools"][1]["type"] == "namespace"


@pytest.mark.asyncio
async def test_the_non_streaming_path_resends_a_tool_namespace_refusal_over_a_fresh_connection(monkeypatch):
    from agents.models.interface import ModelTracing
    from agents.run_internal.model_retry import get_response_with_retry

    model, client, opened = _ws_model_over(monkeypatch, [
        _RecordedWebSocket([_TOOL_NAMESPACE_REFUSED]),
        _RecordedWebSocket([{"type": "response.completed", "sequence_number": 0, "response": _RESENT_RESPONSE}]),
    ])

    async def get_response():
        return await model.get_response(system_instructions=None, input=list(_REPLAYED_INPUT),
            model_settings=ModelSettings(), tools=[], output_schema=None, handoffs=[],
            tracing=ModelTracing.DISABLED, previous_response_id=None, conversation_id=None, prompt=None)

    async def rewind():
        pass

    try:
        response = await get_response_with_retry(get_response=get_response, rewind=rewind,
            retry_settings=build_default_model_retry(), get_retry_advice=model.get_retry_advice,
            previous_response_id=None, conversation_id=None)
    finally:
        await client.close()
    assert response.response_id == "resp_resent"
    assert len(opened) == 2 and opened[0].closed
    assert opened[1].sent[0] == opened[0].sent[0]



# --- KANBAN-1976 / ALL-1460, P7b: the supplement wait


def _clear_wait_settings(monkeypatch):
    for name in (
        "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
        "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS",
        "DOCUMENT_SOURCE_DEAD_WAIT_POLLS",
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS",
        "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS",
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
        "DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS",
        "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT",
        "DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS",
    ):
        monkeypatch.delenv(name, raising=False)


def test_supplement_wait_concurrency_default_override_and_minimum(monkeypatch):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        get_document_supplement_max_concurrent_waits,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    assert get_document_supplement_max_concurrent_waits() == 10
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "3")
    assert get_document_supplement_max_concurrent_waits() == 3
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "0")
    with pytest.raises(DocumentSourceWaitSettingsError, match="DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS"):
        validate_document_source_wait_settings()


def test_supplement_wait_settings_defaults_and_overrides(monkeypatch):
    from src.lib.openai_agents.config import (
        get_document_supplement_add_reserve_seconds,
        get_document_supplement_listing_poll_seconds,
        get_document_supplement_wait_timeout_seconds,
    )

    _clear_wait_settings(monkeypatch)
    assert get_document_supplement_wait_timeout_seconds() == 10800.0
    assert get_document_supplement_add_reserve_seconds() == 900.0
    assert get_document_supplement_listing_poll_seconds() == 60.0
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "7200")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS", "600")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "90")
    assert get_document_supplement_wait_timeout_seconds() == 7200.0
    assert get_document_supplement_add_reserve_seconds() == 600.0
    assert get_document_supplement_listing_poll_seconds() == 90.0


def test_the_main_poll_no_longer_has_to_cover_the_supplement_wait(monkeypatch):
    """The supplement wait reads the listing on its own interval (Chris, 23 Nov 2026,
    card 31), so a 25 s main poll is safe again (3,600 / 25 = 144)."""
    from src.lib.openai_agents.config import validate_document_source_wait_settings

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "25")
    validate_document_source_wait_settings()


@pytest.mark.parametrize(
    ("env", "named"),
    [
        # ceil(10,800 / 25) - 1 = 431 listing reads in one supplement wait: more than 400.
        ({"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "25"}, "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"),
        ({"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "26.9"}, "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"),
        ({"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "4"}, "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"),
        ({"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "nan"}, "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"),
        ({"DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS": "0"}, "DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"),
        ({"DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS": "nan"}, "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"),
        ({"DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS": "inf"}, "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"),
        ({"DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS": "-1"}, "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"),
        ({"DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS": "0"}, "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"),
    ],
)
def test_startup_refuses_unsafe_supplement_wait_settings(monkeypatch, env, named):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)

    with pytest.raises(DocumentSourceWaitSettingsError, match=named):
        validate_document_source_wait_settings()


@pytest.mark.parametrize("raw", ["", "   ", "invalid"])
@pytest.mark.parametrize(
    "name",
    [
        "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS",
        "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
        "DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS",
        "DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS",
        "DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS",
    ],
)
def test_startup_rejects_unparseable_supplement_wait_setting(monkeypatch, name, raw):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv(name, raw)
    with pytest.raises(DocumentSourceWaitSettingsError, match=name):
        validate_document_source_wait_settings()


def test_startup_accepts_the_default_supplement_wait(monkeypatch):
    from src.lib.openai_agents.config import validate_document_source_wait_settings

    _clear_wait_settings(monkeypatch)
    validate_document_source_wait_settings()  # ceil(10,800 / 60) - 1 = 179 polls



def test_listing_failed_reads_default_override_and_minimum(monkeypatch):
    """KANBAN-2191 / ALL-1725: one setting for both waits (owner, 23 Nov 2026)."""
    from src.lib.openai_agents.config import get_document_source_listing_max_failed_reads

    monkeypatch.delenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", raising=False)
    assert get_document_source_listing_max_failed_reads() == 3
    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "5")
    assert get_document_source_listing_max_failed_reads() == 5
    monkeypatch.setenv("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "0")
    with pytest.raises(ValueError, match="DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"):
        get_document_source_listing_max_failed_reads()



@pytest.mark.parametrize(("timeout", "refused"), [("5", False), ("565", False), ("570", True), ("700", True)])
def test_startup_refuses_a_request_timeout_that_leaves_no_room_for_the_end_request(monkeypatch, timeout, refused):
    """KANBAN-2191 / ALL-1725: the main wait's end request needs a request timeout shorter
    than the deadline minus one poll (here 600 - 30 = 570 s)."""
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.delenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "600")
    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", timeout)
    if refused:
        with pytest.raises(DocumentSourceWaitSettingsError) as error:
            validate_document_source_wait_settings()
        assert "DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS" in str(error.value)
        assert "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS" in str(error.value)
    else:
        validate_document_source_wait_settings()



# --- ALL-1678: the ceiling on provider requests per wait is a plain setting


def test_the_request_ceiling_default_override_and_minimum(monkeypatch):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        get_document_source_max_polls_per_wait,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    assert get_document_source_max_polls_per_wait() == 400
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "1000")
    assert get_document_source_max_polls_per_wait() == 1000
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "0")
    with pytest.raises(DocumentSourceWaitSettingsError, match="DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"):
        validate_document_source_wait_settings()


def test_another_provider_can_raise_the_ceiling_for_a_faster_poll(monkeypatch):
    """The drift point: core no longer holds the number; a deployment sets it."""
    from src.lib.openai_agents.config import validate_document_source_wait_settings

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "5")  # 725 polls per main wait
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "10")  # 1079 per supplement wait
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "2200")
    validate_document_source_wait_settings()


@pytest.mark.parametrize(("deadline", "poll", "expected"), [
    (3600, 30, 125), (3600, 9.12, 400), (600, 30, 25), (100, 7, 20),
])
def test_the_main_waits_worst_case_requests(deadline, poll, expected):
    from src.lib.openai_agents.config import main_wait_max_polls

    assert main_wait_max_polls(deadline_seconds=deadline, poll_seconds=poll) == expected


@pytest.mark.parametrize(("wait", "poll", "expected"), [(10800, 60, 179), (600, 60, 9), (610, 60, 10), (10800, 26.94, 400)])
def test_the_supplement_waits_worst_case_requests(wait, poll, expected):
    from src.lib.openai_agents.config import supplement_wait_max_polls

    assert supplement_wait_max_polls(wait_seconds=wait, listing_poll_seconds=poll) == expected



@pytest.mark.parametrize(("env", "smallest"), [
    ({"DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "9"}, "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS to at least 9.12"),
    ({"DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "26.9"}, "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS to at least 26.94"),
])
def test_the_refusal_names_the_smallest_interval_that_fits(monkeypatch, env, smallest):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(DocumentSourceWaitSettingsError) as error:
        validate_document_source_wait_settings()
    assert smallest in str(error.value)
    assert "our own polling cap" in str(error.value)  # never presented as the provider's protection


@pytest.mark.parametrize("raw", ["10.0", "abc", "0", "-5", ""])
def test_request_ceiling_rejects_malformed_and_nonpositive_values(monkeypatch, raw):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        get_document_source_max_polls_per_wait,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", raw)
    with pytest.raises(ValueError, match="DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"):
        get_document_source_max_polls_per_wait()
    with pytest.raises(DocumentSourceWaitSettingsError, match="DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"):
        validate_document_source_wait_settings()


@pytest.mark.parametrize("cap", ["1", "5", "6"])
def test_startup_refuses_small_request_ceilings_without_illegal_interval_advice(monkeypatch, cap):
    """Every valid main wait requires poll < deadline - request_timeout, so ceil(deadline / poll) >= 2
    and main_wait_max_polls >= 7; caps <= 6 must not recommend an illegal poll interval."""
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", cap)
    with pytest.raises(DocumentSourceWaitSettingsError) as error:
        validate_document_source_wait_settings()
    message = str(error.value)
    assert "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT" in message
    assert "at least 7" in message
    assert "our own polling cap" in message
    assert "set DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS to at least" not in message


def test_startup_omits_poll_interval_advice_when_it_would_leave_no_room_for_end_request(monkeypatch):
    """Even at cap=7, the smallest poll that fits main_wait_max_polls (50 s for a 100 s deadline)
    cannot be recommended when request_timeout=60 s would immediately fail startup."""
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "100")
    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "7")
    with pytest.raises(DocumentSourceWaitSettingsError) as error:
        validate_document_source_wait_settings()
    message = str(error.value)
    assert "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT" in message
    assert "DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS" in message
    assert "set DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS to at least" not in message


def test_startup_poll_interval_advice_at_cap_seven_is_accepted_when_room_exists(monkeypatch):
    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    monkeypatch.setenv("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "100")
    monkeypatch.setenv("DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS", "10")
    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "30")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "100")
    monkeypatch.setenv("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "15")
    monkeypatch.setenv("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "7")
    with pytest.raises(DocumentSourceWaitSettingsError) as error:
        validate_document_source_wait_settings()
    assert "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS to at least 50" in str(error.value)

    monkeypatch.setenv("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "50")
    validate_document_source_wait_settings()


@pytest.mark.parametrize(
    ("env", "setting", "expected_display"),
    [
        # 30001 / (8 - 5) = 10000.333... -> 10000.34; {:g} rounded down to 10000.3, which startup rejects.
        (
            {
                "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS": "30001",
                "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "30",
                "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS": "100",
                "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "15",
                "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT": "8",
            },
            "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS",
            "10000.34",
        ),
        # 86401 / (7 + 1) = 10800.125 -> 10800.13; {:g} rounded down to 10800.1, which startup rejects.
        (
            {
                "DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS": "100",
                "DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS": "50",
                "DOCUMENT_SOURCE_REQUEST_TIMEOUT_SECONDS": "10",
                "DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS": "86401",
                "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS": "60",
                "DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT": "7",
            },
            "DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS",
            "10800.13",
        ),
    ],
)
def test_startup_displayed_interval_preserves_hundredths_and_is_accepted_verbatim(
    monkeypatch, env, setting, expected_display,
):
    import re

    from src.lib.openai_agents.config import (
        DocumentSourceWaitSettingsError,
        validate_document_source_wait_settings,
    )

    _clear_wait_settings(monkeypatch)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    with pytest.raises(DocumentSourceWaitSettingsError) as error:
        validate_document_source_wait_settings()
    match = re.search(rf"{setting} to at least ([0-9.]+)", str(error.value))
    assert match is not None, str(error.value)
    displayed = match.group(1)
    assert displayed == expected_display

    monkeypatch.setenv(setting, displayed)
    validate_document_source_wait_settings()

