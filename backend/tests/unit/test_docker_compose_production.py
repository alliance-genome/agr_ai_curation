"""Contract tests for the standalone production compose file."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import re
from unittest.mock import Mock, patch

import pytest
import yaml

from src.lib.openai_agents.config import (
    get_abc_topic_tag_submission_base_url,
    get_abc_topic_tag_submission_enabled,
    get_abc_topic_tag_submission_timeout_seconds,
    get_agent_context_capacity_headroom_tokens,
    get_agent_studio_openai_model,
    get_agent_studio_reasoning_effort,
    get_batch_cancel_poll_interval_seconds,
    get_batch_max_parallel_papers,
    get_batch_zip_metadata_chunk_size,
    get_builder_patch_max_updates,
    get_chat_title_max_length,
    get_connections_health_snapshot_ttl_seconds,
    get_workspace_cv_cache_ttl_seconds,
    get_workspace_cv_query_timeout_seconds,
    get_workspace_typeahead_acquire_timeout_ms,
    get_workspace_typeahead_connect_timeout_ms,
    get_workspace_typeahead_db_pool_size,
    get_workspace_typeahead_db_pool_timeout_ms,
    get_workspace_typeahead_db_statement_timeout_ms,
    get_workspace_typeahead_debounce_ms,
    get_workspace_typeahead_max_query_chars,
    get_workspace_typeahead_max_results,
    get_workspace_typeahead_verify_max_results,
    get_workspace_typeahead_max_scope_choice_chars,
    get_workspace_typeahead_max_synonyms,
    get_workspace_typeahead_min_query_chars,
    get_workspace_typeahead_read_timeout_ms,
    get_workspace_typeahead_search_concurrency,
    get_workspace_typeahead_signing_secret,
    get_workspace_typeahead_token_refresh_skew_seconds,
    get_workspace_typeahead_token_timeout_ms,
    get_workspace_typeahead_token_ttl_seconds,
    get_workspace_typeahead_verify_concurrency,
    is_workspace_typeahead_enabled,
    get_document_table_header_max_rows,
    get_document_table_header_min_filled_fraction,
    get_feedback_trace_preview_chars,
    get_flow_selected_fields_direct_export,
    get_langfuse_otel_max_batch_size_bytes,
    get_langfuse_timeout,
    get_main_loop_lag_check_interval_seconds,
    get_main_loop_lag_warn_ms,
    get_max_parallel_validators,
    get_package_runner_response_max_bytes,
    get_package_runner_timeout_seconds,
    get_package_runner_worker_count,
    get_paper_run_max_cost_usd,
    get_paper_run_max_wall_seconds,
    get_pdf_max_file_size_bytes,
    get_pdf_upload_max_page_count,
    get_sentry_content_redaction_enabled,
    get_stable_prompts_layout_u_enabled,
    get_tool_page_default_limit,
    get_tool_page_max_limit,
    get_agr_vocabulary_subset_scan_limit,
    get_validation_fast_path_dual_order_enabled,
    get_validation_fast_path_max_candidates,
    get_validation_fast_path_max_concurrency,
    get_validation_fast_path_max_input_chars,
    get_validation_fast_path_max_retries,
    get_validation_fast_path_max_risk,
    get_validation_fast_path_max_runner_up_match,
    get_validation_fast_path_min_corroboration,
    get_validation_fast_path_min_reason_choice,
    get_validation_fast_path_min_runner_up_margin,
    get_validation_fast_path_min_winner_choice,
    get_validation_fast_path_min_winner_match,
    get_validation_fast_path_mode,
    get_validation_fast_path_on_demand_prefetch_enabled,
    get_validation_fast_path_timeout_seconds,
    get_validation_prefetch_coalesce_ms,
    get_validation_prefetch_drain_wait_seconds,
    get_validation_prefetch_enabled,
    get_validation_prefetch_max_concurrency,
    get_validation_prefetch_search_limit,
    get_validation_prefetch_timeout_seconds,
    get_weaviate_chunk_fetch_page_size,
    get_weaviate_import_verify_interval_seconds,
    get_weaviate_import_verify_timeout_seconds,
)


WORKSPACE_ROOT = Path("/workspace")
if not (WORKSPACE_ROOT / "docker-compose.production.yml").exists():
    WORKSPACE_ROOT = Path(__file__).resolve().parents[3]

COMPOSE_PATH = WORKSPACE_ROOT / "docker-compose.production.yml"
DEV_COMPOSE_PATH = WORKSPACE_ROOT / "docker-compose.yml"
TEST_COMPOSE_PATH = WORKSPACE_ROOT / "docker-compose.test.yml"
ENV_TEMPLATE_PATH = WORKSPACE_ROOT / "scripts/install/lib/templates/env.standalone"
ENV_EXAMPLE_PATH = WORKSPACE_ROOT / ".env.example"
PROVIDER_BOUNDARY_ENV_PATH = (
    WORKSPACE_ROOT
    / "scripts/testing/fixtures/agent_studio_provider_boundary_env.txt"
)
FRONTEND_DOCKERFILE_PATH = WORKSPACE_ROOT / "frontend" / "Dockerfile"
if not FRONTEND_DOCKERFILE_PATH.exists():
    FRONTEND_DOCKERFILE_PATH = Path("/app/frontend/Dockerfile")
START_VERIFY_PATH = WORKSPACE_ROOT / "scripts/install/06_start_verify.sh"
MAKEFILE_PATH = WORKSPACE_ROOT / "Makefile"
PREFLIGHT_PATH = WORKSPACE_ROOT / "scripts/testing/production_compose_preflight.py"
if not PREFLIGHT_PATH.exists():
    PREFLIGHT_PATH = Path("/app/scripts/testing/production_compose_preflight.py")
# One search index engine for every compose file: the version production runs.
WEAVIATE_VERSION = "1.31.18"
WEAVIATE_IMAGE = (
    f"semitechnologies/weaviate:{WEAVIATE_VERSION}@sha256:"
    "9b903ac1b4d030a4939535a12a36f07fe3968ff1d9a8622d527e07e644fa4e41"
)
MINIO_IMAGE = (
    "docker.io/rustfs/rustfs:1.0.7@sha256:"
    "69bd3c4d8d79b74723bfd68c9fbd9085155d4d4b44a5a136d87502f3075cc68c"
)
LANGFUSE_VERSION = "4.84.0"
LANGFUSE_IMAGE = (
    f"docker.io/langfuse/langfuse:{LANGFUSE_VERSION}@sha256:"
    "98dda704ccb87c5704a29eeac4a9de313fcfe9f3d1f01e1df9b8adba31f92d3b"
)
LANGFUSE_WORKER_IMAGE = (
    f"docker.io/langfuse/langfuse-worker:{LANGFUSE_VERSION}@sha256:"
    "34c122feaa110afc8b1174d8c9933ec707d670b67e0e58334aaff43d5ce012f6"
)
POSTGRES_IMAGE = (
    "docker.io/postgres:16.16@sha256:"
    "ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a"
)
POSTGRES_TEST_IMAGE = (
    "docker.io/postgres:16.16-alpine@sha256:"
    "f2f98726820d0342055351c6e9d36e705f5bfffb3dd53ff556325114b08afb6d"
)
REDIS_IMAGE = (
    "docker.io/redis:7.4.12-alpine@sha256:"
    "7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe"
)

spec = importlib.util.spec_from_file_location("production_compose_preflight", PREFLIGHT_PATH)
assert spec and spec.loader
production_preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(production_preflight)


def _load_compose() -> dict:
    return yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))


def test_production_backend_pid_limit():
    assert _load_compose()["services"]["backend"]["pids_limit"] == "${PRODUCTION_BACKEND_PIDS_LIMIT:-256}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)["PRODUCTION_BACKEND_PIDS_LIMIT"] == "256"


@pytest.mark.parametrize("configured,expected", [(None, 500), ("73", 73)])
def test_production_forwards_batch_zip_metadata_chunk_size(monkeypatch, configured, expected):
    key = "BATCH_ZIP_METADATA_CHUNK_SIZE"
    environment = _load_compose()["services"]["backend"]["environment"]
    # Assert the actual Compose substitution contract, including its source key.
    assert environment[key] == "${BATCH_ZIP_METADATA_CHUNK_SIZE:-500}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "500"
    if configured is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, configured)
    assert get_batch_zip_metadata_chunk_size() == expected


@pytest.mark.parametrize(
    "key,default,override,getter,consumers",
    [
        ("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", 20000, 12000,
         get_agent_context_capacity_headroom_tokens, ("backend", "benchmark_worker")),
        ("PACKAGE_RUNNER_WORKER_COUNT", 2, 3, get_package_runner_worker_count, ("backend", "benchmark_worker")),
        ("PACKAGE_RUNNER_TIMEOUT_SECONDS", 120, 90, get_package_runner_timeout_seconds, ("backend", "benchmark_worker")),
        ("PACKAGE_RUNNER_RESPONSE_MAX_BYTES", 8388608, 65536, get_package_runner_response_max_bytes, ("backend", "benchmark_worker")),
        ("LANGFUSE_TIMEOUT", 5, 13, get_langfuse_timeout, ("backend", "benchmark_worker")),
        ("LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES", 67108864, 33554432,
         get_langfuse_otel_max_batch_size_bytes, ("backend", "benchmark_worker")),
        ("WEAVIATE_CHUNK_FETCH_PAGE_SIZE", 250, 60,
         get_weaviate_chunk_fetch_page_size, ("backend", "benchmark_worker")),
        ("WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS", 2, 3,
         get_weaviate_import_verify_timeout_seconds, ("backend", "benchmark_worker")),
        ("WEAVIATE_IMPORT_VERIFY_INTERVAL_SECONDS", 0.1, 0.25,
         get_weaviate_import_verify_interval_seconds, ("backend", "benchmark_worker")),
        ("BATCH_CANCEL_POLL_INTERVAL_SECONDS", 1, 0.25, get_batch_cancel_poll_interval_seconds, ("backend",)),
        ("BATCH_MAX_PARALLEL_PAPERS", 1, 3, get_batch_max_parallel_papers, ("backend",)),
        ("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", 1.0, 0.5, get_main_loop_lag_check_interval_seconds, ("backend",)),
        ("MAIN_LOOP_LAG_WARN_MS", 100.0, 250.0, get_main_loop_lag_warn_ms, ("backend",)),
        ("WORKSPACE_CV_CACHE_TTL_SECONDS", 300, 60, get_workspace_cv_cache_ttl_seconds, ("backend",)),
        ("WORKSPACE_CV_QUERY_TIMEOUT_SECONDS", 10, 5, get_workspace_cv_query_timeout_seconds, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS", 3, 2, get_workspace_typeahead_min_query_chars, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_MAX_RESULTS", 15, 10, get_workspace_typeahead_max_results, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS", 2, 4, get_workspace_typeahead_verify_max_results, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY", 8, 4, get_workspace_typeahead_search_concurrency, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_VERIFY_CONCURRENCY", 4, 2, get_workspace_typeahead_verify_concurrency, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS", 150, 75, get_workspace_typeahead_acquire_timeout_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS", 500, 250, get_workspace_typeahead_connect_timeout_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS", 1500, 800, get_workspace_typeahead_read_timeout_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS", 3000, 1800, get_workspace_typeahead_token_timeout_ms, ("backend",)),
        (
            "WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS",
            60,
            120,
            get_workspace_typeahead_token_refresh_skew_seconds,
            ("backend",),
        ),
        ("WORKSPACE_TYPEAHEAD_DB_POOL_SIZE", 4, 2, get_workspace_typeahead_db_pool_size, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS", 250, 125, get_workspace_typeahead_db_pool_timeout_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS", 750, 400, get_workspace_typeahead_db_statement_timeout_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_TOKEN_TTL_SECONDS", 600, 300, get_workspace_typeahead_token_ttl_seconds, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_DEBOUNCE_MS", 300, 150, get_workspace_typeahead_debounce_ms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", 5, 3, get_workspace_typeahead_max_synonyms, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS", 256, 120, get_workspace_typeahead_max_query_chars, ("backend",)),
        ("WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS", 128, 64, get_workspace_typeahead_max_scope_choice_chars, ("backend",)),
        ("CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS", 45, 8.5,
         get_connections_health_snapshot_ttl_seconds, ("backend",)),
        ("TOOL_PAGE_DEFAULT_LIMIT", 20, 7, get_tool_page_default_limit, ("backend",)),
        ("CHAT_TITLE_MAX_LENGTH", 80, 32, get_chat_title_max_length, ("backend",)),
        ("FEEDBACK_TRACE_PREVIEW_CHARS", 500, 100, get_feedback_trace_preview_chars, ("backend",)),
        ("TOOL_PAGE_MAX_LIMIT", 50, 25, get_tool_page_max_limit, ("backend",)),
        ("VALIDATION_PREFETCH_MAX_CONCURRENCY", 2, 4, get_validation_prefetch_max_concurrency, ("backend", "benchmark_worker")),
        ("VALIDATION_PREFETCH_COALESCE_MS", 200, 100, get_validation_prefetch_coalesce_ms, ("backend", "benchmark_worker")),
        ("VALIDATION_PREFETCH_TIMEOUT_SECONDS", 15.0, 7.5, get_validation_prefetch_timeout_seconds, ("backend", "benchmark_worker")),
        ("VALIDATION_PREFETCH_DRAIN_WAIT_SECONDS", 2.0, 0.5, get_validation_prefetch_drain_wait_seconds, ("backend", "benchmark_worker")),
        ("VALIDATION_PREFETCH_SEARCH_LIMIT", 20, 12, get_validation_prefetch_search_limit, ("backend", "benchmark_worker")),
    ],
)
def test_compose_forwards_operational_settings_to_consumers(
    monkeypatch, key, default, override, getter, consumers
):
    for compose in (_load_dev_compose(), _load_compose()):
        for service in consumers:
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == f"${{{key}:-{default}}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == str(default)
    monkeypatch.delenv(key, raising=False)
    assert getter() == default
    monkeypatch.setenv(key, str(override))
    assert getter() == override


def test_compose_forwards_validation_prefetch_enabled_default(monkeypatch):
    key = "VALIDATION_PREFETCH_ENABLED"
    for compose in (_load_dev_compose(), _load_compose()):
        for service in ("backend", "benchmark_worker"):
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == f"${{{key}:-true}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "true"
    monkeypatch.delenv(key, raising=False)
    assert get_validation_prefetch_enabled() is True
    monkeypatch.setenv(key, "false")
    assert get_validation_prefetch_enabled() is False


@pytest.mark.parametrize(
    "key,default_str,override_str,getter,expected_default,expected_override",
    [
        ("VALIDATION_FAST_PATH_MODE", "enforce", "shadow", get_validation_fast_path_mode, "enforce", "shadow"),
        ("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true", "false", get_validation_fast_path_on_demand_prefetch_enabled, True, False),
        ("VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED", "true", "false", get_validation_fast_path_dual_order_enabled, True, False),
        ("VALIDATION_FAST_PATH_MAX_CANDIDATES", "25", "3", get_validation_fast_path_max_candidates, 25, 3),
        ("VALIDATION_FAST_PATH_MIN_WINNER_MATCH", "0.90", "0.98", get_validation_fast_path_min_winner_match, 0.90, 0.98),
        ("VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN", "0.40", "0.60", get_validation_fast_path_min_runner_up_margin, 0.40, 0.60),
        ("VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH", "0.30", "0.20", get_validation_fast_path_max_runner_up_match, 0.30, 0.20),
        ("VALIDATION_FAST_PATH_MIN_WINNER_CHOICE", "0.85", "0.95", get_validation_fast_path_min_winner_choice, 0.85, 0.95),
        ("VALIDATION_FAST_PATH_MAX_RISK", "0.10", "0.02", get_validation_fast_path_max_risk, 0.10, 0.02),
        ("VALIDATION_FAST_PATH_MIN_CORROBORATION", "0.85", "0.95", get_validation_fast_path_min_corroboration, 0.85, 0.95),
        ("VALIDATION_FAST_PATH_MIN_REASON_CHOICE", "0.60", "0.85", get_validation_fast_path_min_reason_choice, 0.60, 0.85),
        ("VALIDATION_FAST_PATH_TIMEOUT_SECONDS", "10.0", "4.5", get_validation_fast_path_timeout_seconds, 10.0, 4.5),
        ("VALIDATION_FAST_PATH_MAX_RETRIES", "1", "0", get_validation_fast_path_max_retries, 1, 0),
        ("VALIDATION_FAST_PATH_MAX_CONCURRENCY", "8", "4", get_validation_fast_path_max_concurrency, 8, 4),
        ("VALIDATION_FAST_PATH_MAX_INPUT_CHARS", "80000", "12000", get_validation_fast_path_max_input_chars, 80000, 12000),
        ("AGR_VOCABULARY_SUBSET_SCAN_LIMIT", "500", "250", get_agr_vocabulary_subset_scan_limit, 500, 250),
    ],
)
def test_compose_forwards_validation_fast_path_settings_to_consumers(
    monkeypatch, key, default_str, override_str, getter, expected_default, expected_override
):
    for compose in (_load_dev_compose(), _load_compose()):
        for service in ("backend", "benchmark_worker"):
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == f"${{{key}:-{default_str}}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default_str
    monkeypatch.delenv(key, raising=False)
    assert getter() == expected_default
    monkeypatch.setenv(key, override_str)
    assert getter() == expected_override


@pytest.mark.parametrize(
    "key,default",
    [
        ("AGR_BULK_SYMBOL_SOFT_CAP", "40"),
        ("AGR_ALLELE_DISPLAY_LIMIT", "20"),
        ("AGR_ALLELE_QUERY_TIMEOUT_MS", "15000"),
        ("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", "3"),
        ("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", "50"),
        ("AGR_ALLELE_REFERENCE_MAX_LIMIT", "200"),
        ("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES", "3"),
        ("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS", "1000"),
        ("ALLELE_MAX_CITED_REFERENCES", "10"),
        ("AGR_ONTOLOGY_SEARCH_MIN_LIMIT", "25"),
        ("AGR_VOCABULARY_SUBSET_SCAN_LIMIT", "500"),
    ],
)
def test_compose_forwards_alliance_lookup_cap_settings_to_consumers(key, default):
    for compose in (_load_dev_compose(), _load_compose()):
        for service in ("backend", "benchmark_worker"):
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == f"${{{key}:-{default}}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default


def test_allele_fuzzy_min_token_length_getter_default_and_override(monkeypatch):
    from src.lib.openai_agents.config import get_allele_fuzzy_min_token_length

    monkeypatch.delenv("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", raising=False)
    assert get_allele_fuzzy_min_token_length() == 3
    monkeypatch.setenv("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", "2")
    assert get_allele_fuzzy_min_token_length() == 2
    monkeypatch.setenv("AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH", "0")
    assert get_allele_fuzzy_min_token_length() == 1


@pytest.mark.parametrize(
    "key,compose_default,env_default,override,getter,expected_default,expected_override",
    [
        (
            "ABC_TOPIC_TAG_SUBMISSION_ENABLED",
            "false",
            "false",
            "true",
            get_abc_topic_tag_submission_enabled,
            False,
            True,
        ),
        (
            "ABC_TOPIC_TAG_SUBMISSION_BASE_URL",
            "",
            "",
            "https://literature.example.org",
            get_abc_topic_tag_submission_base_url,
            "",
            "https://literature.example.org",
        ),
        (
            "ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS",
            "20",
            "20",
            "35.5",
            get_abc_topic_tag_submission_timeout_seconds,
            20.0,
            35.5,
        ),
    ],
)
def test_compose_forwards_topic_tag_submission_settings_to_backend(
    monkeypatch,
    key,
    compose_default,
    env_default,
    override,
    getter,
    expected_default,
    expected_override,
):
    for compose in (_load_dev_compose(), _load_compose()):
        environment = compose["services"]["backend"]["environment"]
        if isinstance(environment, list):
            environment = _list_environment(environment)
        assert environment[key] == f"${{{key}:-{compose_default}}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == env_default
    monkeypatch.delenv("ABC_LITERATURE_API_BASE_URL", raising=False)
    monkeypatch.delenv(key, raising=False)
    assert getter() == expected_default
    monkeypatch.setenv(key, override)
    assert getter() == expected_override


def test_compose_forwards_topic_tag_source_ids_to_backend():
    key = "ABC_TOPIC_TAG_SOURCE_IDS_JSON"
    for compose in (_load_dev_compose(), _load_compose()):
        environment = compose["services"]["backend"]["environment"]
        if isinstance(environment, list):
            environment = _list_environment(environment)
        assert environment[key] == f"${{{key}:-}}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == ""


@pytest.mark.parametrize(
    "key,default,configured,expected,getter",
    [
        ("DOCUMENT_TABLE_HEADER_MAX_ROWS", "5", None, 5, get_document_table_header_max_rows),
        ("DOCUMENT_TABLE_HEADER_MAX_ROWS", "5", "3", 3, get_document_table_header_max_rows),
        ("DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION", "0.5", None, 0.5, get_document_table_header_min_filled_fraction),
        ("DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION", "0.5", "0.75", 0.75, get_document_table_header_min_filled_fraction),
    ],
)
def test_compose_forwards_table_header_rule_to_every_chunking_service(
    monkeypatch, key, default, configured, expected, getter
):
    """The backend and the benchmark worker both cut text into pieces."""
    production = _load_compose()["services"]
    development = _load_dev_compose()["services"]
    reference = "${" + key + ":-" + default + "}"
    for service in ("backend", "benchmark_worker"):
        assert production[service]["environment"][key] == reference
    assert _list_environment(development["backend"]["environment"])[key] == reference
    assert development["benchmark_worker"]["environment"][key] == reference
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default
    if configured is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, configured)
    assert getter() == expected


@pytest.mark.parametrize("key,default,override", [
    row.split("|") for row in (WORKSPACE_ROOT / "scripts/testing/fixtures/model_retry_env.txt").read_text().splitlines()
    if row.startswith("OPENAI_MODEL_RETRY_")
])
def test_model_retry_backoff_deployment_contract(monkeypatch, key, default, override):
    from src.lib.openai_agents.config import get_model_retry_backoff

    reference = f"${{{key}-{default}}}"
    for compose in (_load_compose(), _load_dev_compose()):
        for service in ("backend", "benchmark_worker"):
            env = compose["services"][service]["environment"]
            assert (_list_environment(env) if isinstance(env, list) else env)[key] == reference
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default
    field = key.removeprefix("OPENAI_MODEL_RETRY_").lower()
    monkeypatch.delenv(key, raising=False)
    assert getattr(get_model_retry_backoff(), field) == float(default)
    monkeypatch.setenv(key, override)
    assert getattr(get_model_retry_backoff(), field) == float(override)


def test_compose_forwards_admin_emails_to_backend():
    production = _load_compose()["services"]["backend"]["environment"]
    development_entries = _load_dev_compose()["services"]["backend"]["environment"]
    assert production["ADMIN_EMAILS"] == "${ADMIN_EMAILS:-}"
    # Development Compose relies on AGR_DEV_ENV_FILE (.env) for ADMIN_EMAILS;
    # omitting it from backend.environment ensures Compose v2 never overwrites
    # env_file values with null/empty when unset in the shell or --env-file.
    assert "ADMIN_EMAILS" not in development_entries
    assert not any(entry.startswith("ADMIN_EMAILS=") for entry in development_entries)


def _load_dev_compose() -> dict:
    return yaml.safe_load(DEV_COMPOSE_PATH.read_text(encoding="utf-8"))


def test_standalone_template_documents_langfuse_timeout():
    assignments = _load_env_assignments(ENV_TEMPLATE_PATH)
    assert assignments["LANGFUSE_TIMEOUT"] == "5"
    assert assignments["LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES"] == "67108864"


def test_return_path_limits_share_cookie_setting_across_deployments():
    cookie = "AUTH_RETURN_PATH_COOKIE_MAX_CHARS"
    browser_cookie = "VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS"
    session = "VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS"
    for template in (ENV_TEMPLATE_PATH, ENV_EXAMPLE_PATH):
        assignments = _load_env_assignments(template)
        assert assignments[cookie] == "2048"
        assert assignments[session] == "16384"
        assert browser_cookie not in assignments
    for compose in (_load_compose(), _load_dev_compose()):
        backend = compose["services"]["backend"]["environment"]
        frontend = compose["services"]["frontend"]["environment"]
        if isinstance(backend, list):
            backend = _list_environment(backend)
        if isinstance(frontend, list):
            frontend = _list_environment(frontend)
        assert backend[cookie] == frontend[browser_cookie] == "${AUTH_RETURN_PATH_COOKIE_MAX_CHARS:-2048}"
        assert frontend[session] == "${VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS:-16384}"
        assert {browser_cookie, session} <= set(frontend["FRONTEND_RUNTIME_CONFIG_KEYS"].rstrip("}").split())
    example = _load_env_assignments(ENV_EXAMPLE_PATH)
    assert {browser_cookie, session} <= set(example["FRONTEND_RUNTIME_CONFIG_KEYS"].split())


def test_query_freshness_default_in_installation_templates():
    for template in (ENV_TEMPLATE_PATH, ENV_EXAMPLE_PATH):
        assignments = _load_env_assignments(template)
        assert assignments["VITE_QUERY_STALE_TIME_MS"] == "30000"
        assert assignments["VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS"] == "15000"


@pytest.mark.parametrize("compose_path,backend_name,worker_name", [
    (DEV_COMPOSE_PATH, "backend", "benchmark_worker"),
    (COMPOSE_PATH, "backend", "benchmark_worker"),
    (TEST_COMPOSE_PATH, "backend-integration-tests", "benchmark-worker-test"),
])
def test_benchmark_api_settings_reach_api_process(compose_path, backend_name, worker_name):
    services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))["services"]
    environment = services[backend_name]["environment"]
    if isinstance(environment, list):
        environment = _list_environment(environment)
    assert environment["BENCHMARK_API_ENABLED"] == (
        "false" if compose_path == COMPOSE_PATH else "${BENCHMARK_API_ENABLED:-false}"
    )
    assert environment["BENCHMARK_EXECUTION_ENABLED"] == (
        "false" if compose_path == COMPOSE_PATH else "${BENCHMARK_EXECUTION_ENABLED:-false}"
    )
    for name, default in (
        ("BENCHMARK_CATALOG_MAX_RESPONSE_BYTES", 1048576),
        ("BENCHMARK_EVENT_HEARTBEAT_SECONDS", 15),
        ("BENCHMARK_EVENT_REPLAY_BATCH_SIZE", 250),
        ("BENCHMARK_MAX_EVENT_CONNECTIONS_PER_PRINCIPAL", 5),
    ):
        assert environment[name] == "${" + name + ":-" + str(default) + "}"
    assert environment["BENCHMARK_ENVIRONMENT_ID"] == "${BENCHMARK_ENVIRONMENT_ID:-unconfigured}"
    assert "BENCHMARK_API_ENABLED" not in services[worker_name]["environment"]


def _load_test_compose() -> dict:
    return yaml.safe_load(TEST_COMPOSE_PATH.read_text(encoding="utf-8"))


def test_benchmark_worker_is_isolated_and_production_dispatch_is_disabled():
    production = _load_compose()["services"]["benchmark_worker"]
    development = _load_dev_compose()["services"]["benchmark_worker"]
    test_service = _load_test_compose()["services"]["benchmark-worker-test"]

    assert production["command"] == "python -m src.lib.benchmarks.worker"
    assert production["environment"]["BENCHMARK_WORKER_ENABLED"] == "false"
    assert production["environment"]["BENCHMARK_EXECUTION_ENABLED"] == "false"
    assert production["restart"] == "on-failure"
    assert development["environment"]["BENCHMARK_WORKER_ENABLED"].endswith(
        ":-false}"
    )
    assert development["environment"]["BENCHMARK_EXECUTION_ENABLED"].endswith(
        ":-false}"
    )
    assert "DATABASE_URL" not in development["environment"]
    assert development["restart"] == "on-failure"
    assert test_service["command"] == "python -m src.lib.benchmarks.worker"
    assert test_service["environment"]["POSTGRES_HOST"] == "postgres-test"
    assert test_service["environment"]["POSTGRES_PASSWORD"].endswith(
        ":-CHANGE_ME_TEST_DB_PASSWORD}"
    )


def _list_environment(entries: list[str]) -> dict[str, str | None]:
    parsed: dict[str, str | None] = {}
    for entry in entries:
        if "=" in entry:
            key, value = entry.split("=", 1)
            parsed[key] = value
        else:
            parsed[entry] = None
    return parsed


def _bind_targets(service: dict) -> dict[str, str]:
    bindings: dict[str, str] = {}
    for volume in service.get("volumes", []):
        if isinstance(volume, dict) and volume.get("type") == "bind":
            bindings[str(volume["target"])] = str(volume["source"])
    return bindings


def _load_env_assignments(path: Path) -> dict[str, str]:
    assignments: dict[str, str] = {}
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        key, separator, value = line.partition("=")
        if not separator:
            continue
        assert key not in assignments, f"duplicate environment key in {path}: {key}"
        assignments[key] = value
    return assignments


def _load_provider_boundary_env_contract() -> list[tuple[str, str, str, tuple[str, ...]]]:
    records = []
    for raw_line in PROVIDER_BOUNDARY_ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        category, key, default, services = line.split("|", 3)
        records.append((category, key, default, tuple(services.split(","))))
    return records


def test_provider_boundary_operational_limits_have_deployment_parity():
    compose = _load_compose()
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    standalone_env = _load_env_assignments(ENV_TEMPLATE_PATH)
    contract = _load_provider_boundary_env_contract()

    assert contract
    assert len({key for _, key, _, _ in contract}) == len(contract)

    for category, key, default, services in contract:
        assert env_example.get(key) == default, f"{category}: .env.example drift for {key}"
        assert standalone_env.get(key) == default, f"{category}: standalone drift for {key}"
        for service_name in services:
            actual = compose["services"][service_name]["environment"].get(key)
            assert actual == f"${{{key}:-{default}}}", (
                f"{category}: production {service_name} does not deliver {key} "
                f"with default {default}"
            )


def test_benchmark_cognito_m2m_profile_has_compose_and_env_parity():
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    test_env = _list_environment(
        _load_test_compose()["services"]["backend-integration-tests"]["environment"]
    )
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    expected = {
        "BENCHMARK_OIDC_COGNITO_M2M_ENABLED": "${BENCHMARK_OIDC_COGNITO_M2M_ENABLED:-false}",
        "BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS": "${BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS:-}",
    }

    for key, value in expected.items():
        assert dev_env[key] == value
        assert production_env[key] == value
        assert test_env[key] == value
    assert env_example["BENCHMARK_OIDC_COGNITO_M2M_ENABLED"] == "false"
    assert env_example["BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS"] == ""


def test_flow_export_keys_reach_the_production_backend_and_are_documented():
    production_env = _load_compose()["services"]["backend"]["environment"]
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    for key in ("FLOW_EXPORT_SIGNING_KEY", "FLOW_EXPORT_ISSUER", "FLOW_EXPORT_BEARER_CLIENT_IDS"):
        assert production_env[key] == f"${{{key}:-}}"
        assert env_example[key] == ""
    for key in ("FLOW_IMPORT_EXPORT_ISSUER", "FLOW_IMPORT_EXPORT_PUBLIC_KEY"):
        assert env_example[key] == ""


def test_backend_test_services_mount_repo_config_as_explicit_runtime_override():
    services = _load_test_compose()["services"]

    for service_name in (
        "backend-tests",
        "backend-unit-tests",
        "backend-integration-tests",
        "backend-persistence-tests",
        "backend-contract-tests",
    ):
        assert "./config:/runtime/config:ro" in services[service_name]["volumes"]


def test_production_compose_uses_published_app_images_without_local_builds():
    compose = _load_compose()
    services = compose["services"]

    backend = services["backend"]
    frontend = services["frontend"]
    trace_review_backend = services["trace_review_backend"]

    assert "build" not in backend
    assert "build" not in frontend
    assert "build" not in trace_review_backend

    assert backend["image"].startswith(
        "${BACKEND_IMAGE:-public.ecr.aws/v4p5b7m9/agr-ai-curation-backend}:"
    )
    assert "${BACKEND_IMAGE_TAG:?" in backend["image"]
    assert frontend["image"].startswith(
        "${FRONTEND_IMAGE:-public.ecr.aws/v4p5b7m9/agr-ai-curation-frontend}:"
    )
    assert "${FRONTEND_IMAGE_TAG:?" in frontend["image"]
    assert trace_review_backend["image"].startswith(
        "${TRACE_REVIEW_BACKEND_IMAGE:-public.ecr.aws/v4p5b7m9/agr-ai-curation-trace-review-backend}:"
    )
    assert "${TRACE_REVIEW_BACKEND_IMAGE_TAG:?" in trace_review_backend["image"]
    assert services["weaviate"]["image"] == WEAVIATE_IMAGE
    assert services["minio"]["image"] == MINIO_IMAGE
    assert services["langfuse"]["image"] == LANGFUSE_IMAGE
    assert services["langfuse-worker"]["image"] == LANGFUSE_WORKER_IMAGE


def test_langfuse_services_pin_matching_digests_in_both_compose_files():
    prod_services = _load_compose()["services"]
    dev_services = _load_dev_compose()["services"]

    assert prod_services["langfuse"]["image"] == LANGFUSE_IMAGE
    assert dev_services["langfuse"]["image"] == LANGFUSE_IMAGE
    assert prod_services["langfuse-worker"]["image"] == LANGFUSE_WORKER_IMAGE
    assert dev_services["langfuse-worker"]["image"] == LANGFUSE_WORKER_IMAGE


def test_dev_compose_trace_review_defaults_to_local_langfuse_bootstrap_keys():
    compose = _load_dev_compose()
    env_entries = compose["services"]["trace_review_backend"]["environment"]
    env = dict(entry.split("=", 1) for entry in env_entries)

    assert env["LANGFUSE_HOST"] == "${TRACE_REVIEW_LANGFUSE_HOST:-http://langfuse:3000}"
    assert env["LANGFUSE_LOCAL_HOST"] == (
        "${TRACE_REVIEW_LANGFUSE_LOCAL_HOST:-http://langfuse:3000}"
    )
    assert env["LANGFUSE_PUBLIC_KEY"] == (
        "${TRACE_REVIEW_LANGFUSE_PUBLIC_KEY:-"
        "${LANGFUSE_LOCAL_PUBLIC_KEY:-"
        "${LANGFUSE_PUBLIC_KEY:-"
        "${LANGFUSE_INIT_PROJECT_PUBLIC_KEY:-pk-lf-local-public-key-default}}}}"
    )
    assert env["LANGFUSE_SECRET_KEY"] == (
        "${TRACE_REVIEW_LANGFUSE_SECRET_KEY:-"
        "${LANGFUSE_LOCAL_SECRET_KEY:-"
        "${LANGFUSE_SECRET_KEY:-"
        "${LANGFUSE_INIT_PROJECT_SECRET_KEY:-sk-lf-local-secret-key-default}}}}"
    )
    assert env["LANGFUSE_LOCAL_PUBLIC_KEY"] == (
        "${TRACE_REVIEW_LANGFUSE_LOCAL_PUBLIC_KEY:-"
        "${LANGFUSE_LOCAL_PUBLIC_KEY:-"
        "${LANGFUSE_INIT_PROJECT_PUBLIC_KEY:-pk-lf-local-public-key-default}}}"
    )
    assert env["LANGFUSE_LOCAL_SECRET_KEY"] == (
        "${TRACE_REVIEW_LANGFUSE_LOCAL_SECRET_KEY:-"
        "${LANGFUSE_LOCAL_SECRET_KEY:-"
        "${LANGFUSE_INIT_PROJECT_SECRET_KEY:-sk-lf-local-secret-key-default}}}"
    )
    assert env["TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT"] == "${TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT:-100}"
    assert env["TRACE_REVIEW_LANGFUSE_OBSERVATION_PAGE_LIMIT"] == (
        "${TRACE_REVIEW_LANGFUSE_OBSERVATION_PAGE_LIMIT:-1000}"
    )
    assert env["TRACE_REVIEW_LANGFUSE_REQUEST_TIMEOUT_SECONDS"] == (
        "${TRACE_REVIEW_LANGFUSE_REQUEST_TIMEOUT_SECONDS:-30}"
    )


def test_dev_reader_settings_are_development_compose_only():
    dev_backend = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_backend = _load_compose()["services"]["backend"]["environment"]
    key = "DOCUMENT_SOURCE_DEV_READER_REFRESH_SKEW_SECONDS"

    assert dev_backend[key] == "${DOCUMENT_SOURCE_DEV_READER_REFRESH_SKEW_SECONDS:-600}"
    assert key not in production_backend
    assert production_backend["DEV_MODE"] == "false"


def test_no_user_password_document_source_settings_remain():
    # Services reach ABC only through a machine reader; user sign-in settings are gone.
    dev_backend = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_backend = _load_compose()["services"]["backend"]["environment"]
    for environment in (dev_backend, production_backend):
        assert not [
            key for key in environment
            if key.startswith("DOCUMENT_SOURCE_DEV_CURATOR_")
            or key in {"ABC_LITERATURE_COGNITO_USERNAME", "ABC_LITERATURE_COGNITO_PASSWORD"}
        ]


def test_development_sentry_dsn_uses_an_isolated_compose_input():
    dev_backend = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_backend = _load_compose()["services"]["backend"]["environment"]
    production_only_explicit_keys = {
        key for key in production_backend if key.startswith("SENTRY_")
    } - {"SENTRY_DSN"}

    assert dev_backend["SENTRY_DSN"] == "${SENTRY_DEV_DSN:-}"
    assert dev_backend["SENTRY_DEV_DSN"] == ""
    assert _load_dev_compose()["services"]["backend"]["env_file"] == [
        {"path": "${AGR_DEV_ENV_FILE:-.env}", "required": False}
    ]
    assert "export AGR_DEV_ENV_FILE := $(ENV_FILE)" in MAKEFILE_PATH.read_text(
        encoding="utf-8"
    )
    assert production_only_explicit_keys.isdisjoint(dev_backend)
    assert production_backend["SENTRY_DSN"] == "${SENTRY_DSN:-}"


def test_trace_review_forwards_the_sentry_http_opt_in():
    dev = _list_environment(_load_dev_compose()["services"]["trace_review_backend"]["environment"])
    prod = _load_compose()["services"]["trace_review_backend"]["environment"]
    for env in (dev, prod):
        assert env["SENTRY_ALLOW_INSECURE_DSN"] == "${SENTRY_ALLOW_INSECURE_DSN:-false}"


def test_env_example_documents_the_development_sentry_dsn_input():
    assignments = _load_env_assignments(ENV_EXAMPLE_PATH)

    assert assignments["SENTRY_DEV_DSN"] == ""
    assert assignments["SENTRY_DSN"] == ""


def test_compose_model_defaults_match_supported_runtime_roles():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    live_test_env = _list_environment(
        _load_test_compose()["services"]["backend-integration-tests"][
            "environment"
        ]
    )

    expected_backend_defaults = {
        "DEFAULT_AGENT_MODEL": "${DEFAULT_AGENT_MODEL:-gpt-6.1-sol}",
        "DEFAULT_AGENT_REASONING": "${DEFAULT_AGENT_REASONING:-low}",
        "HIERARCHY_LLM_MODEL": "${HIERARCHY_LLM_MODEL:-gpt-6.1-sol}",
        "HIERARCHY_LLM_REASONING": "${HIERARCHY_LLM_REASONING:-low}",
        "FIGURE_LOCATOR_LLM_MODEL": "${FIGURE_LOCATOR_LLM_MODEL:-gpt-6.1-sol}",
        "FIGURE_LOCATOR_LLM_REASONING": "${FIGURE_LOCATOR_LLM_REASONING:-low}",
        "FIGURE_LOCATOR_RESOLUTION_MAX_TURNS": "${FIGURE_LOCATOR_RESOLUTION_MAX_TURNS:-10}",
        "FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS": "${FIGURE_LOCATOR_RESOLUTION_BATCH_MAX_CHARS:-60000}",
        "FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY": "${FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY:-4}",
    }
    assert {key: dev_env[key] for key in expected_backend_defaults} == (
        expected_backend_defaults
    )
    assert {key: production_env[key] for key in expected_backend_defaults} == (
        expected_backend_defaults
    )
    assert live_test_env["LIVE_LLM_OPENAI_MODEL"] == (
        "${LIVE_LLM_OPENAI_MODEL:-gpt-6.1-sol}"
    )


def test_removed_abstract_lookup_settings_are_declared_nowhere():
    """The abstract lookup and its three settings were removed; none may return."""
    declaration_files = [
        *sorted(WORKSPACE_ROOT.glob("docker-compose*.yml")),
        ENV_EXAMPLE_PATH,
        ENV_TEMPLATE_PATH,
    ]

    assert COMPOSE_PATH in declaration_files and DEV_COMPOSE_PATH in declaration_files
    for path in declaration_files:
        assert "ABSTRACT_EXTRACTION_" not in path.read_text(encoding="utf-8"), path


@pytest.mark.parametrize(
    ("name", "default", "override", "expected_default", "expected_override", "getter"),
    [
        ("PAPER_RUN_MAX_WALL_SECONDS", "3600", "1800", 3600.0, 1800.0, get_paper_run_max_wall_seconds),
        ("PAPER_RUN_MAX_COST_USD", "15.0", "7.5", 15.0, 7.5, get_paper_run_max_cost_usd),
    ],
)
def test_compose_forwards_paper_run_safety_limits_preserving_empty_string(
    monkeypatch, name, default, override, expected_default, expected_override, getter
):
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[name]

    assert documented_default == default
    # Omit ':' so unset defaults apply while explicit empty string disables the limit.
    expected = f"${{{name}-{default}}}"
    assert dev_env[name] == expected
    assert production_env[name] == expected

    monkeypatch.delenv(name, raising=False)
    assert getter() == expected_default
    monkeypatch.setenv(name, override)
    assert getter() == expected_override
    monkeypatch.setenv(name, "")
    assert getter() is None
    monkeypatch.setenv(name, "0")
    assert getter() is None


def test_compose_forwards_builder_patch_max_updates_preserving_empty_string(monkeypatch):
    production = _load_compose()["services"]
    development = _load_dev_compose()["services"]
    expected_ref = "${BUILDER_PATCH_MAX_UPDATES-50}"
    for service in ("backend", "benchmark_worker"):
        assert production[service]["environment"]["BUILDER_PATCH_MAX_UPDATES"] == expected_ref
        dev_env = development[service]["environment"]
        if isinstance(dev_env, list):
            dev_env = _list_environment(dev_env)
        assert dev_env["BUILDER_PATCH_MAX_UPDATES"] == expected_ref
    assert _load_env_assignments(ENV_EXAMPLE_PATH)["BUILDER_PATCH_MAX_UPDATES"] == "50"
    monkeypatch.delenv("BUILDER_PATCH_MAX_UPDATES", raising=False)
    assert get_builder_patch_max_updates() == 50
    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "75")
    assert get_builder_patch_max_updates() == 75
    monkeypatch.setenv("BUILDER_PATCH_MAX_UPDATES", "")
    with pytest.raises(ValueError, match="BUILDER_PATCH_MAX_UPDATES"):
        get_builder_patch_max_updates()


def test_retired_specialist_deadline_and_whole_review_ceilings_are_declared_nowhere():
    retired = (
        "SUPERVISOR_SPECIALIST_DEADLINE_SECONDS",
        "VALIDATION_REVIEW_EXTRA_PER_RUN",
        "VALIDATION_REVIEW_EXTRA_PER_BATCH",
        "VALIDATION_REVIEW_DECISION_ENTRIES",
        "VALIDATION_REVIEW_EVIDENCE_REFS",
    )
    declaration_files = [
        *sorted(WORKSPACE_ROOT.glob("docker-compose*.yml")),
        ENV_EXAMPLE_PATH,
        ENV_TEMPLATE_PATH,
    ]
    for path in declaration_files:
        text = path.read_text(encoding="utf-8")
        for key in retired:
            assert key not in text, (path, key)


def test_compose_forwards_main_paper_converted_text_cap_preserving_empty_string():
    name = "DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[name]

    assert documented_default == "1000000"
    # Omit ':' so an unset variable defaults to 1000000 while an explicit empty string
    # reaches the backend as "" and fails strict startup parsing.
    expected = f"${{{name}-{documented_default}}}"
    assert dev_env[name] == expected
    assert production_env[name] == expected


def test_compose_forwards_document_file_converted_text_cap():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[
        "DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"
    ]

    assert documented_default == "1000000"
    expected = f"${{DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES:-{documented_default}}}"
    assert dev_env["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"] == expected
    assert production_env["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"] == expected
    # Benchmark preparation downloads through the same adapter.
    assert _load_dev_compose()["services"]["benchmark_worker"]["environment"][
        "DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"
    ] == expected
    assert _load_compose()["services"]["benchmark_worker"]["environment"][
        "DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"
    ] == expected


def test_compose_forwards_document_spreadsheet_max_download_bytes():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[
        "DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"
    ]

    assert documented_default == "5000000"
    expected = f"${{DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES:-{documented_default}}}"
    assert dev_env["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"] == expected
    assert production_env["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"] == expected
    assert _load_dev_compose()["services"]["benchmark_worker"]["environment"][
        "DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"
    ] == expected
    assert _load_compose()["services"]["benchmark_worker"]["environment"][
        "DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"
    ] == expected


@pytest.mark.parametrize(
    ("name", "default"),
    [
        # The main paper's import deadline and ABC's poll interval
        # (KANBAN-1976 / ALL-1460, P7w).
        ("DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS", "3600"),
        ("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", "3"),
        ("DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION", "false"),
        ("DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS", "30"),
        ("DOCUMENT_SOURCE_DEAD_WAIT_POLLS", "3"),
    ],
)
def test_compose_forwards_provider_import_wait_settings(name, default):
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[name]

    assert documented_default == default
    expected = f"${{{name}:-{default}}}"
    assert dev_env[name] == expected
    assert production_env[name] == expected


@pytest.mark.parametrize(
    ("name", "default"),
    [
        # The supplement wait (KANBAN-1976 / ALL-1460, P7b).
        ("DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS", "86400"),
        ("DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS", "10800"),
        ("DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS", "60"),
        ("DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS", "3"),
        ("DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS", "900"),
        ("DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS", "10"),
        ("DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT", "400"),
    ],
)
def test_compose_forwards_strict_wait_settings_preserving_empty_string(name, default):
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[name]

    assert documented_default == default
    # Omit ':' so an unset variable defaults while an explicit empty string
    # reaches the backend as "" and fails strict startup parsing.
    expected = f"${{{name}-{documented_default}}}"
    assert dev_env[name] == expected
    assert production_env[name] == expected


@pytest.mark.parametrize(
    ("name", "default"),
    [
        ("DOCUMENT_FILE_DOWNLOAD_CONCURRENCY", "4"),
        ("DOCUMENT_FILE_LISTING_CHECK_LIMIT", "20"),
        ("DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES", "512"),
        ("DOCUMENT_MAX_FILES_PER_PAPER", "20"),
        ("DOCUMENT_PAPER_MAX_TEXT_BYTES", "2000000"),
        ("DOCUMENT_FILE_MAX_PDF_BYTES", "20000000"),
        ("DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES", "20000000"),
        ("DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES", "50000000"),
        ("DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO", "100"),
        ("DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES", "1048576"),
        ("DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES", "2000"),
        ("DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS", "10000"),
        ("DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS", "200"),
        ("DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS", "60"),
        ("DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW", "200"),
        ("DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS", "10"),
    ],
)
def test_compose_forwards_document_file_listing_settings(name, default):
    dev_env = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    production_env = _load_compose()["services"]["backend"]["environment"]
    documented_default = _load_env_assignments(ENV_EXAMPLE_PATH)[name]

    assert documented_default == default
    expected = f"${{{name}:-{default}}}"
    assert dev_env[name] == expected
    assert production_env[name] == expected


@pytest.mark.parametrize("name", [
    "EMBEDDING_MODEL", "EMBEDDING_TOKEN_PREFLIGHT_ENABLED", "EMBEDDING_MODEL_TOKEN_LIMIT",
    "EMBEDDING_TOKEN_SAFETY_MARGIN", "CONTENT_PREVIEW_CHARS",
    "DOCUMENT_MAX_FILES_PER_PAPER", "DOCUMENT_PAPER_MAX_TEXT_BYTES",
    "DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW", "DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES",
    "DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES",
])
def test_benchmark_worker_uses_same_file_check_settings_as_backend(name):
    dev = _load_dev_compose()["services"]
    prod = _load_compose()["services"]
    assert dev["benchmark_worker"]["environment"][name] == _list_environment(dev["backend"]["environment"])[name]
    assert prod["benchmark_worker"]["environment"][name] == prod["backend"]["environment"][name]


def test_compose_propagates_optional_openrouter_key_name_only():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    test_env = _list_environment(
        _load_test_compose()["services"]["backend-unit-tests"]["environment"]
    )

    expected = "${OPENROUTER_API_KEY:-}"
    assert dev_env["OPENROUTER_API_KEY"] == expected
    assert production_env["OPENROUTER_API_KEY"] == expected
    assert test_env["OPENROUTER_API_KEY"] == expected


def test_compose_and_install_surface_compatible_http_retry_limit():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    standalone_env = _load_env_assignments(ENV_TEMPLATE_PATH)

    expected = "${OPENAI_COMPATIBLE_HTTP_MAX_RETRIES:-2}"
    assert dev_env["OPENAI_COMPATIBLE_HTTP_MAX_RETRIES"] == expected
    assert production_env["OPENAI_COMPATIBLE_HTTP_MAX_RETRIES"] == expected
    assert standalone_env["OPENAI_COMPATIBLE_HTTP_MAX_RETRIES"] == "2"


def test_agent_studio_has_no_retired_provider_configuration():
    dev_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_env = _load_compose()["services"]["backend"]["environment"]
    env_example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")

    retired_keys = {
        "ANTHROPIC_API_KEY",
        "PROMPT_EXPLORER_MODEL_ID",
        "AGENT_STUDIO_OPUS_CONTEXT_EDITING_TRIGGER_TOKENS",
        "AGENT_STUDIO_OPUS_CONTEXT_EDITING_KEEP_TOOL_USES",
    }
    assert retired_keys.isdisjoint(dev_env)
    assert retired_keys.isdisjoint(production_env)
    for key in retired_keys:
        assert f"{key}=" not in env_example


def test_pdf_size_limit_is_shared_by_backend_and_frontend_compose_services(
    monkeypatch,
):
    dev_services = _load_dev_compose()["services"]
    production_services = _load_compose()["services"]
    expected = "${PDF_MAX_FILE_SIZE_BYTES:-524288000}"

    assert _list_environment(dev_services["frontend"]["environment"])[
        "PDF_MAX_FILE_SIZE_BYTES"
    ] == expected
    assert _list_environment(dev_services["backend"]["environment"])[
        "PDF_MAX_FILE_SIZE_BYTES"
    ] == expected
    assert production_services["frontend"]["environment"][
        "PDF_MAX_FILE_SIZE_BYTES"
    ] == expected
    assert production_services["backend"]["environment"][
        "PDF_MAX_FILE_SIZE_BYTES"
    ] == expected
    assert "PDF_MAX_FILE_SIZE_BYTES=524288000" in ENV_TEMPLATE_PATH.read_text(
        encoding="utf-8"
    )
    dockerfile = FRONTEND_DOCKERFILE_PATH.read_text(encoding="utf-8")
    image_default = re.search(
        r"^ENV PDF_MAX_FILE_SIZE_BYTES=(\d+)$",
        dockerfile,
        re.MULTILINE,
    )
    assert image_default is not None
    monkeypatch.delenv("PDF_MAX_FILE_SIZE_BYTES", raising=False)
    assert int(image_default.group(1)) == get_pdf_max_file_size_bytes()


def test_pdf_page_count_limit_is_shared_by_backend_env_templates(monkeypatch):
    dev_backend_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_backend_env = _load_compose()["services"]["backend"]["environment"]
    expected = "${PDF_UPLOAD_MAX_PAGE_COUNT:-300}"

    assert dev_backend_env["PDF_UPLOAD_MAX_PAGE_COUNT"] == expected
    assert production_backend_env["PDF_UPLOAD_MAX_PAGE_COUNT"] == expected
    assert "PDF_UPLOAD_MAX_PAGE_COUNT=300" in ENV_TEMPLATE_PATH.read_text(
        encoding="utf-8"
    )
    assert "PDF_UPLOAD_MAX_PAGE_COUNT=300" in ENV_EXAMPLE_PATH.read_text(
        encoding="utf-8"
    )
    monkeypatch.delenv("PDF_UPLOAD_MAX_PAGE_COUNT", raising=False)
    assert get_pdf_upload_max_page_count() == 300


def test_pdf_extraction_timeout_is_shared_by_backend_env_templates():
    dev_backend_env = _list_environment(
        _load_dev_compose()["services"]["backend"]["environment"]
    )
    production_backend_env = _load_compose()["services"]["backend"]["environment"]
    expected = "${PDF_EXTRACTION_TIMEOUT:-3600}"

    assert dev_backend_env["PDF_EXTRACTION_TIMEOUT"] == expected
    assert production_backend_env["PDF_EXTRACTION_TIMEOUT"] == expected
    assert "PDF_EXTRACTION_TIMEOUT=3600" in ENV_TEMPLATE_PATH.read_text(
        encoding="utf-8"
    )
    assert "PDF_EXTRACTION_TIMEOUT=3600" in ENV_EXAMPLE_PATH.read_text(
        encoding="utf-8"
    )


def test_native_compaction_controls_reach_standalone_backend():
    for name, default in (
        ("AGENT_CONTEXT_COMPACTION_ENABLED", "true"),
        ("AGENT_CONTEXT_COMPACTION_TOKEN_THRESHOLD", "250000"),
        ("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", "20000"),
    ):
        for service in ("backend", "benchmark_worker"):
            environment = _load_compose()["services"][service]["environment"]
            assert environment[name] == "${" + name + ":-" + default + "}"
        assert f"{name}={default}" in ENV_EXAMPLE_PATH.read_text(encoding="utf-8")
        assert f"{name}={default}" in ENV_TEMPLATE_PATH.read_text(encoding="utf-8")


def test_stable_prompts_layout_u_control_reaches_backend_and_benchmark_worker(monkeypatch):
    key = "STABLE_PROMPTS_LAYOUT_U_ENABLED"
    expected = "${STABLE_PROMPTS_LAYOUT_U_ENABLED:-true}"
    for compose in (_load_dev_compose(), _load_compose()):
        for service in ("backend", "benchmark_worker"):
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "true"
    assert f"{key}=true" in ENV_TEMPLATE_PATH.read_text(encoding="utf-8")
    monkeypatch.delenv(key, raising=False)
    assert get_stable_prompts_layout_u_enabled() is True
    monkeypatch.setenv(key, "false")
    assert get_stable_prompts_layout_u_enabled() is False


def test_flow_selected_fields_direct_export_reaches_backend_and_benchmark_worker(monkeypatch):
    key = "FLOW_SELECTED_FIELDS_DIRECT_EXPORT"
    expected = "${FLOW_SELECTED_FIELDS_DIRECT_EXPORT:-false}"
    for compose in (_load_dev_compose(), _load_compose()):
        for service in ("backend", "benchmark_worker"):
            environment = compose["services"][service]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "false"
    monkeypatch.delenv(key, raising=False)
    assert get_flow_selected_fields_direct_export() is False
    monkeypatch.setenv(key, "true")
    assert get_flow_selected_fields_direct_export() is True


def test_agent_studio_and_sentry_redaction_controls_reach_backend_and_benchmark_worker(monkeypatch):
    cases = (
        (
            "AGENT_STUDIO_OPENAI_MODEL",
            "gpt-6-astra",
            "gpt-6.3-astra",
            get_agent_studio_openai_model,
            "gpt-6-astra",
            "gpt-6.3-astra",
            (_load_dev_compose(), _load_compose()),
        ),
        (
            "AGENT_STUDIO_REASONING_EFFORT",
            "medium",
            "high",
            get_agent_studio_reasoning_effort,
            "medium",
            "high",
            (_load_dev_compose(), _load_compose()),
        ),
        (
            "SENTRY_CONTENT_REDACTION_ENABLED",
            "false",
            "true",
            get_sentry_content_redaction_enabled,
            False,
            True,
            (_load_compose(),),
        ),
    )
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    for key, default_str, override_str, getter, expected_default, expected_override, composes in cases:
        expected = f"${{{key}:-{default_str}}}"
        for compose in composes:
            for service in ("backend", "benchmark_worker"):
                environment = compose["services"][service]["environment"]
                if isinstance(environment, list):
                    environment = _list_environment(environment)
                assert environment[key] == expected
        assert env_example[key] == default_str
        monkeypatch.delenv(key, raising=False)
        assert getter() == expected_default
        monkeypatch.setenv(key, override_str)
        assert getter() == expected_override


def test_workspace_typeahead_kill_switch_reaches_backend(monkeypatch):
    key = "WORKSPACE_TYPEAHEAD_ENABLED"
    expected = "${WORKSPACE_TYPEAHEAD_ENABLED:-true}"
    for compose in (_load_dev_compose(), _load_compose()):
        environment = compose["services"]["backend"]["environment"]
        if isinstance(environment, list):
            environment = _list_environment(environment)
        assert environment[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "true"
    monkeypatch.delenv(key, raising=False)
    assert is_workspace_typeahead_enabled() is True
    monkeypatch.setenv(key, "false")
    assert is_workspace_typeahead_enabled() is False

    # Optional empty-default typeahead settings also forward cleanly to backend.
    for opt_key in (
        "WORKSPACE_TYPEAHEAD_SIGNING_SECRET",
        "AGR_TYPEAHEAD_API_URL",
        "AGR_TYPEAHEAD_AUTH_MODE",
        "AGR_TYPEAHEAD_API_TOKEN",
        "AGR_TYPEAHEAD_COGNITO_TOKEN_URL",
        "AGR_TYPEAHEAD_COGNITO_CLIENT_ID",
        "AGR_TYPEAHEAD_COGNITO_CLIENT_SECRET",
        "AGR_TYPEAHEAD_COGNITO_SCOPE",
    ):
        for compose in (_load_dev_compose(), _load_compose()):
            environment = compose["services"]["backend"]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[opt_key] == f"${{{opt_key}:-}}"
        assert opt_key in _load_env_assignments(ENV_EXAMPLE_PATH)
    monkeypatch.delenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", raising=False)
    assert get_workspace_typeahead_signing_secret() == ""
    monkeypatch.setenv("WORKSPACE_TYPEAHEAD_SIGNING_SECRET", "  shared-key  ")
    assert get_workspace_typeahead_signing_secret() == "shared-key"


def test_prompt_suggestions_sns_env_reaches_backend():
    expected = {
        "FEEDBACK_USE_SNS": ("${FEEDBACK_USE_SNS:-false}", "false"),
        "SNS_TOPIC_ARN": ("${SNS_TOPIC_ARN:-}", ""),
        "SNS_REGION": ("${SNS_REGION:-us-east-1}", "us-east-1"),
        "PROMPT_SUGGESTIONS_USE_SNS": ("${PROMPT_SUGGESTIONS_USE_SNS:-false}", "false"),
        "PROMPT_SUGGESTIONS_SNS_TOPIC_ARN": ("${PROMPT_SUGGESTIONS_SNS_TOPIC_ARN:-}", ""),
    }
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    for key, (compose_val, example_val) in expected.items():
        for compose in (_load_dev_compose(), _load_compose()):
            environment = compose["services"]["backend"]["environment"]
            if isinstance(environment, list):
                environment = _list_environment(environment)
            assert environment[key] == compose_val
        assert env_example[key] == example_val


def test_document_intake_vite_limits_reach_standard_frontend_builds():
    frontend_build_args = _load_dev_compose()["services"]["frontend"]["build"]["args"]
    expected = {
        "VITE_PDF_UPLOAD_MAX_SELECTED_FILES": (
            "${VITE_PDF_UPLOAD_MAX_SELECTED_FILES:-10}"
        ),
        "VITE_PDF_JOB_WINDOW_DAYS": "${VITE_PDF_JOB_WINDOW_DAYS:-7}",
        "VITE_PDF_JOB_LIMIT": "${VITE_PDF_JOB_LIMIT:-50}",
        "VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS": (
            "${VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS:-5000}"
        ),
    }
    assert {key: frontend_build_args[key] for key in expected} == expected

    dockerfile = FRONTEND_DOCKERFILE_PATH.read_text(encoding="utf-8")
    for name, default in (
        ("VITE_PDF_UPLOAD_MAX_SELECTED_FILES", "10"),
        ("VITE_PDF_JOB_WINDOW_DAYS", "7"),
        ("VITE_PDF_JOB_LIMIT", "50"),
        ("VITE_PDF_JOB_FALLBACK_POLL_INTERVAL_MS", "5000"),
    ):
        assert f"ARG {name}={default}" in dockerfile
        assert f"ENV {name}=${name}" in dockerfile


def test_dev_compose_uses_package_mount_for_agent_studio_prompt_source():
    compose = _load_dev_compose()
    backend_volumes = compose["services"]["backend"]["volumes"]

    assert "./packages:/runtime/packages:ro" in backend_volumes
    assert not any("alliance_config" in volume for volume in backend_volumes)


def test_production_compose_uses_runtime_packages_for_agent_studio_prompt_source():
    compose = _load_compose()
    backend_bindings = _bind_targets(compose["services"]["backend"])

    assert backend_bindings["/runtime/packages"] == (
        "${AGR_RUNTIME_PACKAGES_HOST_DIR:-./packages}"
    )
    assert "/app/alliance_config" not in backend_bindings


def test_production_compose_requires_pinned_app_image_tags():
    compose = _load_compose()
    services = compose["services"]
    env_template = ENV_TEMPLATE_PATH.read_text(encoding="utf-8")

    assert (
        services["backend"]["image"]
        == "${BACKEND_IMAGE:-public.ecr.aws/v4p5b7m9/agr-ai-curation-backend}:${BACKEND_IMAGE_TAG:?set a release or sha tag in the production env}"
    )
    assert (
        services["frontend"]["image"]
        == "${FRONTEND_IMAGE:-public.ecr.aws/v4p5b7m9/agr-ai-curation-frontend}:${FRONTEND_IMAGE_TAG:?set a release or sha tag in the production env}"
    )
    assert "BACKEND_IMAGE_TAG=CHANGE_ME_PINNED_RELEASE_TAG" in env_template
    assert "FRONTEND_IMAGE_TAG=CHANGE_ME_PINNED_RELEASE_TAG" in env_template

    for name, service in services.items():
        image = service["image"]
        assert not image.endswith(":latest"), name
        if name in production_preflight.STATEFUL_SERVICES:
            assert "@sha256:" in image, name


def _safe_rendered_config(*, include_local_s3: bool = False) -> dict:
    digest = "example.invalid/image@sha256:" + "a" * 64
    services: dict[str, dict] = {
        name: {"image": digest}
        for name in production_preflight.STATEFUL_SERVICES
        if include_local_s3 or name != "minio"
    }
    services.update(
        {
            "frontend": {
                "image": "example.invalid/frontend:v0.9.0",
            },
            "backend": {
                "image": "example.invalid/backend:v0.9.0",
                "environment": {
                    "AUTH_PROVIDER": "oidc",
                    "AGR_PACKAGE_ENV_BOOTSTRAP_MODE": "prebuilt",
                    "OIDC_ISSUER_URL": "https://issuer.example.org",
                    "OIDC_CLIENT_ID": "curation-production",
                    "OIDC_REDIRECT_URI": "https://curation.example.org/auth/callback",
                    "DEBUG": "false",
                    "DEV_MODE": "false",
                    "HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS": "true",
                    "HEALTH_CHECK_REQUIRE_LITERATURE_DB": "true",
                    "HEALTH_CHECK_STRICT_MODE": "true",
                    "SECURE_COOKIES": "true",
                    "SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS": "2000",
                    "SENTRY_TRANSACTION_RETAINED_SPANS_MAX": "50",
                },
            },
            "trace_review_backend": {
                "image": "example.invalid/trace-review:v0.9.0",
                "environment": {"DEV_MODE": "false", "SECURE_COOKIES": "true"},
            },
            "benchmark_worker": {
                "image": "example.invalid/backend:v0.9.0",
                "environment": {
                    "WEAVIATE_EXPECTED_VERSION": "1.31.18",
                    "AGR_PACKAGE_ENV_BOOTSTRAP_MODE": "prebuilt",
                },
            },
        }
    )
    services["weaviate"]["image"] = "example.invalid/weaviate:1.31.18@sha256:" + "a" * 64
    services["postgres"]["image"] = "example.invalid/postgres:16.16@sha256:" + "a" * 64
    services["redis"]["image"] = "example.invalid/redis:7.4.12-alpine@sha256:" + "a" * 64
    services["backend"]["environment"]["WEAVIATE_EXPECTED_VERSION"] = "1.31.18"
    services["weaviate"]["environment"] = {
        "AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED": "false",
        "AUTHENTICATION_APIKEY_ENABLED": "true",
        "AUTHENTICATION_APIKEY_ALLOWED_KEYS": "test-production-key",
        "AUTHENTICATION_APIKEY_USERS": "curation-backend",
        "AUTHORIZATION_ADMINLIST_USERS": "curation-backend",
    }
    if include_local_s3:
        services["minio"]["environment"] = {
            "RUSTFS_ACCESS_KEY": "minio",
            "RUSTFS_SECRET_KEY": "test-local-s3-secret",
        }
        langfuse_s3_env = {
            "LANGFUSE_S3_EVENT_UPLOAD_BUCKET": "langfuse",
            "LANGFUSE_S3_EVENT_UPLOAD_REGION": "auto",
            "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT": "http://minio:9000",
            "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID": "minio",
            "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": "test-local-s3-secret",
            "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE": "true",
            "LANGFUSE_S3_MEDIA_UPLOAD_BUCKET": "langfuse",
            "LANGFUSE_S3_MEDIA_UPLOAD_REGION": "auto",
            "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "http://minio:9000",
            "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID": "minio",
            "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": "test-local-s3-secret",
            "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE": "true",
        }
    else:
        langfuse_s3_env = {
            "LANGFUSE_S3_EVENT_UPLOAD_BUCKET": "example-langfuse-bucket",
            "LANGFUSE_S3_EVENT_UPLOAD_REGION": "us-east-1",
            "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT": "",
            "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID": "",
            "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": None,
            "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE": "false",
            "LANGFUSE_S3_MEDIA_UPLOAD_BUCKET": "example-langfuse-bucket",
            "LANGFUSE_S3_MEDIA_UPLOAD_REGION": "us-east-1",
            "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "",
            "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID": "",
            "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": None,
            "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE": "false",
        }
    services["langfuse"]["environment"] = dict(langfuse_s3_env)
    services["langfuse-worker"]["environment"] = dict(langfuse_s3_env)
    return {"services": services}


def test_effective_production_contract_accepts_secure_rendered_config():
    assert production_preflight.validate_config(_safe_rendered_config()) == []


def test_production_frontend_never_publishes_dev_mode_at_runtime():
    frontend = _load_compose()["services"]["frontend"]
    runtime_environment = frontend.get("environment", {})

    assert not any(
        key == "VITE_DEV_MODE" or key.startswith("VITE_DEV_USER_")
        for key in runtime_environment
    )
    assert "VITE_DEV_MODE" not in runtime_environment["FRONTEND_RUNTIME_CONFIG_KEYS"]
    assert "VITE_DEV_USER_" not in runtime_environment["FRONTEND_RUNTIME_CONFIG_KEYS"]
    assert not frontend.get("env_file")


def test_frontend_build_metadata_requires_production_mode_and_source_revision():
    assert production_preflight.validate_frontend_build_metadata(
        {"schema_version": 1, "vite_dev_mode": False, "git_sha": "abcdef1"}
    ) == []

    assert production_preflight.validate_frontend_build_metadata(
        {"schema_version": 1, "vite_dev_mode": True, "git_sha": "unknown"}
    ) == [
        "frontend image must be compiled with vite_dev_mode=false",
        "frontend build metadata git_sha must identify the compiled source",
    ]


def test_preflight_reads_build_metadata_from_selected_frontend_image():
    pull = Mock(returncode=0, stdout="", stderr="")
    inspect = Mock(
        returncode=0,
        stdout='{"schema_version":1,"vite_dev_mode":false,"git_sha":"abcdef1"}',
        stderr="",
    )

    with patch.object(
        production_preflight.subprocess,
        "run",
        side_effect=[pull, inspect],
    ) as run:
        metadata = production_preflight.inspect_frontend_build_metadata(
            "example.invalid/frontend:v0.9.0"
        )

    assert metadata["vite_dev_mode"] is False
    assert run.call_args_list[0].args[0] == [
        "docker",
        "pull",
        "example.invalid/frontend:v0.9.0",
    ]
    assert run.call_args_list[1].args[0] == [
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--entrypoint",
        "cat",
        "example.invalid/frontend:v0.9.0",
        "/usr/share/nginx/html/build-metadata.json",
    ]


def test_effective_production_contract_defaults_match_sentry_runtime_configuration():
    compose = _load_compose()
    backend_env = compose["services"]["backend"]["environment"]

    assert backend_env["SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS"] == (
        "${SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS:-2000}"
    )
    assert backend_env["SENTRY_TRANSACTION_RETAINED_SPANS_MAX"] == (
        "${SENTRY_TRANSACTION_RETAINED_SPANS_MAX:-50}"
    )
    assert production_preflight.validate_config(
        _safe_rendered_config(), enforce_operational_defaults=True
    ) == []


def test_runtime_preflight_allows_explicit_sentry_operational_overrides():
    config = _safe_rendered_config()
    backend_env = config["services"]["backend"]["environment"]
    backend_env["SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS"] = "4096"
    backend_env["SENTRY_TRANSACTION_RETAINED_SPANS_MAX"] = "75"

    assert production_preflight.validate_config(config) == []
    assert production_preflight.validate_config(
        config, enforce_operational_defaults=True
    ) == [
        "backend.SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS must render as 2000",
        "backend.SENTRY_TRANSACTION_RETAINED_SPANS_MAX must render as 50",
    ]


@pytest.mark.parametrize(
    ("service", "key", "unsafe_value", "expected_error"),
    [
        ("backend", "DEV_MODE", "true", "backend.DEV_MODE"),
        ("backend", "AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "dynamic", "backend.AGR_PACKAGE_ENV_BOOTSTRAP_MODE"),
        ("backend", "AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "", "backend.AGR_PACKAGE_ENV_BOOTSTRAP_MODE"),
        ("benchmark_worker", "AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "dynamic", "benchmark_worker.AGR_PACKAGE_ENV_BOOTSTRAP_MODE"),
        ("benchmark_worker", "AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "", "benchmark_worker.AGR_PACKAGE_ENV_BOOTSTRAP_MODE"),
        ("backend", "DEBUG", "true", "backend.DEBUG"),
        ("backend", "AUTH_PROVIDER", "dev", "backend.AUTH_PROVIDER"),
        ("backend", "SECURE_COOKIES", "false", "backend.SECURE_COOKIES"),
        ("backend", "HEALTH_CHECK_STRICT_MODE", "false", "backend.HEALTH_CHECK_STRICT_MODE"),
        (
            "backend",
            "HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS",
            "false",
            "backend.HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS",
        ),
        (
            "backend",
            "HEALTH_CHECK_REQUIRE_LITERATURE_DB",
            "false",
            "backend.HEALTH_CHECK_REQUIRE_LITERATURE_DB",
        ),
        ("trace_review_backend", "DEV_MODE", "true", "trace_review_backend.DEV_MODE"),
        (
            "trace_review_backend",
            "SECURE_COOKIES",
            "false",
            "trace_review_backend.SECURE_COOKIES",
        ),
        (
            "weaviate",
            "AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED",
            "true",
            "weaviate.AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED",
        ),
        (
            "weaviate",
            "AUTHENTICATION_APIKEY_USERS",
            "",
            "weaviate.AUTHENTICATION_APIKEY_USERS",
        ),
        (
            "weaviate",
            "AUTHENTICATION_APIKEY_USERS",
            "change_me",
            "weaviate.AUTHENTICATION_APIKEY_USERS",
        ),
        (
            "backend",
            "SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS",
            "20000",
            "SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS",
        ),
        (
            "backend",
            "SENTRY_TRANSACTION_RETAINED_SPANS_MAX",
            "",
            "SENTRY_TRANSACTION_RETAINED_SPANS_MAX",
        ),
    ],
)
def test_effective_production_contract_rejects_unsafe_environment_values(
    service: str, key: str, unsafe_value: str, expected_error: str
):
    config = _safe_rendered_config()
    config["services"][service]["environment"][key] = unsafe_value
    assert any(
        expected_error in error
        for error in production_preflight.validate_config(
            config, enforce_operational_defaults=True
        )
    )


def test_production_weaviate_apikey_users_matches_user_setting_and_preflight():
    weaviate_env = _load_compose()["services"]["weaviate"]["environment"]

    assert weaviate_env["AUTHENTICATION_APIKEY_ENABLED"] == "true"
    assert weaviate_env["AUTHENTICATION_APIKEY_USERS"] == "${WEAVIATE_API_KEY_USER:-curation-backend}"
    assert weaviate_env["AUTHORIZATION_ADMINLIST_USERS"] == "${WEAVIATE_API_KEY_USER:-curation-backend}"
    assert _load_env_assignments(ENV_TEMPLATE_PATH)["WEAVIATE_API_KEY_USER"] == "curation-backend"

    override_config = _safe_rendered_config()
    override_config["services"]["weaviate"]["environment"]["AUTHENTICATION_APIKEY_USERS"] = (
        "custom-weaviate-user"
    )
    override_config["services"]["weaviate"]["environment"]["AUTHORIZATION_ADMINLIST_USERS"] = (
        "custom-weaviate-user"
    )
    assert production_preflight.validate_config(override_config) == []

    missing_users_config = _safe_rendered_config()
    missing_users_config["services"]["weaviate"]["environment"].pop("AUTHENTICATION_APIKEY_USERS")
    assert (
        "weaviate.AUTHENTICATION_APIKEY_USERS must be configured with a non-placeholder value"
        in production_preflight.validate_config(missing_users_config)
    )


@pytest.mark.parametrize(
    "image",
    [
        "semitechnologies/weaviate:latest",
        "semitechnologies/weaviate:1.31.18",
        "semitechnologies/weaviate@sha256:" + "a" * 64,
    ],
)
def test_effective_production_contract_rejects_weaviate_image_without_version_and_digest(image):
    config = _safe_rendered_config()
    config["services"]["weaviate"]["image"] = image

    errors = production_preflight.validate_config(config)

    assert any("weaviate.image must name an engine version and a digest" in e for e in errors)


def test_effective_production_contract_rejects_expected_version_other_than_the_image():
    config = _safe_rendered_config()
    config["services"]["backend"]["environment"]["WEAVIATE_EXPECTED_VERSION"] = "1.40.7"
    config["services"]["benchmark_worker"] = {
        "image": "example.invalid/backend:v0.9.0",
        "environment": {},
    }

    errors = production_preflight.validate_config(config)

    assert "backend.WEAVIATE_EXPECTED_VERSION must equal the weaviate image version 1.31.18" in errors
    assert (
        "benchmark_worker.WEAVIATE_EXPECTED_VERSION must equal the weaviate image version 1.31.18"
        in errors
    )


def _weaviate_clients(services: dict) -> dict:
    """Services that connect to the search index: Weaviate host settings or a dependency on it."""
    clients = {}
    for name, service in services.items():
        env = service.get("environment") or {}
        if isinstance(env, list):
            env = _list_environment(env)
        depends = service.get("depends_on") or {}
        connects = any(key.startswith("WEAVIATE_") and "HOST" in key for key in env) or any(
            dep.startswith("weaviate") for dep in depends
        )
        if connects or name in {"benchmark_worker", "benchmark-worker-test"}:
            clients[name] = env
    return clients


@pytest.mark.parametrize(
    "compose_path,weaviate_service",
    [(COMPOSE_PATH, "weaviate"), (DEV_COMPOSE_PATH, "weaviate"), (TEST_COMPOSE_PATH, "weaviate-test")],
)
def test_every_compose_file_pins_the_weaviate_engine_and_disables_auto_schema(compose_path, weaviate_service):
    services = yaml.safe_load(compose_path.read_text(encoding="utf-8"))["services"]

    assert services[weaviate_service]["image"] == WEAVIATE_IMAGE
    assert services[weaviate_service]["environment"]["AUTOSCHEMA_ENABLED"] == "false"
    clients = _weaviate_clients(services)
    assert clients, "expected at least one service that connects to the search index"
    for name, env in clients.items():
        # The value is literal (no ${...}) so it cannot drift from the image tag.
        assert str(env.get("WEAVIATE_EXPECTED_VERSION", "")).split("#")[0].strip() == WEAVIATE_VERSION, name


def test_no_compose_file_names_a_floating_weaviate_image():
    for path in sorted(WORKSPACE_ROOT.glob("docker-compose*.yml")):
        services = yaml.safe_load(path.read_text(encoding="utf-8")).get("services") or {}
        for name, service in services.items():
            image = str(service.get("image", ""))
            if "semitechnologies/weaviate:" in image or "semitechnologies/weaviate@" in image:
                assert image == WEAVIATE_IMAGE, f"{path.name}:{name}"


def test_effective_production_contract_rejects_mutable_stateful_image_and_data_port():
    config = _safe_rendered_config()
    config["services"]["postgres"]["image"] = "postgres:latest"
    config["services"]["weaviate"]["ports"] = [{"target": 8080, "published": "8080"}]

    errors = production_preflight.validate_config(config)

    assert any("postgres.image must not use" in error for error in errors)
    assert any("postgres.image must be pinned by digest" in error for error in errors)
    assert any("weaviate must not publish data ports" in error for error in errors)


@pytest.mark.parametrize("unsafe_tag", ["main", "develop", "release-0.9.0", "latest"])
def test_effective_production_contract_rejects_mutable_or_undocumented_app_tags(
    unsafe_tag: str,
):
    config = _safe_rendered_config()
    for service in production_preflight.APP_SERVICES:
        config["services"][service]["image"] = f"example.invalid/{service}:{unsafe_tag}"

    errors = production_preflight.validate_config(config)

    for service in production_preflight.APP_SERVICES:
        assert any(error.startswith(f"{service}.image must") for error in errors)


@pytest.mark.parametrize("safe_tag", ["v0.9.0", "sha-abcdef1", "sha-0123456789abcdef"])
def test_effective_production_contract_accepts_documented_app_tags(safe_tag: str):
    config = _safe_rendered_config()
    for service in production_preflight.APP_SERVICES:
        config["services"][service]["image"] = f"example.invalid/{service}:{safe_tag}"

    assert production_preflight.validate_config(config) == []


def test_preflight_renders_the_exact_supported_compose_path(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("BACKEND_IMAGE_TAG=v0.9.0\n", encoding="utf-8")
    completed = Mock(returncode=0, stdout='{"services": {}}', stderr="")

    with patch.object(production_preflight.subprocess, "run", return_value=completed) as run:
        production_preflight.render_config(env_file)

    assert run.call_args.args[0] == [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(production_preflight.PRODUCTION_COMPOSE),
        "config",
        "--format",
        "json",
    ]


def test_production_compose_mounts_modular_runtime_contract_and_keeps_diagnostics_first_class():
    compose = _load_compose()
    services = compose["services"]

    backend_bindings = _bind_targets(services["backend"])
    weaviate_bindings = _bind_targets(services["weaviate"])

    assert backend_bindings == {
        "/runtime/config": "${AGR_RUNTIME_CONFIG_HOST_DIR:-./config}",
        "/runtime/packages": "${AGR_RUNTIME_PACKAGES_HOST_DIR:-./packages}",
        "/runtime/state": "${AGR_RUNTIME_STATE_HOST_DIR:-./runtime_state}",
        "/runtime/state/pdf_storage": "${PDF_STORAGE_HOST_DIR:-./pdf_storage}",
        "/runtime/state/file_outputs": "${FILE_OUTPUT_STORAGE_HOST_DIR:-./file_outputs}",
    }
    assert weaviate_bindings == {
        "/var/lib/weaviate": "${WEAVIATE_DATA_HOST_DIR:-./weaviate_data}",
        "/var/lib/weaviate-backups": "${WEAVIATE_BACKUP_HOST_DIR:-./weaviate_native_backups}",
    }

    backend_sources = set(backend_bindings.values())
    assert not any(source.startswith("./backend") for source in backend_sources)
    assert not any(source.startswith("./frontend") for source in backend_sources)
    assert not any(source.startswith("./trace_review") for source in backend_sources)
    assert not any(source.startswith("./scripts") for source in backend_sources)

    backend_env = services["backend"]["environment"]
    langfuse_worker_env = services["langfuse-worker"]["environment"]
    langfuse_env = services["langfuse"]["environment"]

    assert backend_env["AGR_RUNTIME_ROOT"] == "/runtime"
    assert backend_env["RUN_DB_BOOTSTRAP_ON_START"] == "${RUN_DB_BOOTSTRAP_ON_START:-true}"
    assert backend_env["RUN_DB_MIGRATIONS_ON_START"] == "${RUN_DB_MIGRATIONS_ON_START:-true}"
    assert backend_env["LLM_PROVIDER_STRICT_MODE"] == "${LLM_PROVIDER_STRICT_MODE:-false}"
    assert backend_env["TRACE_REVIEW_URL"] == "${TRACE_REVIEW_URL:-http://trace_review_backend:8001}"
    assert backend_env["TRACE_REVIEW_INTERNAL_API_TOKEN"] == "${TRACE_REVIEW_INTERNAL_API_TOKEN:-}"
    assert backend_env["PDF_STORAGE_PATH"] == "/runtime/state/pdf_storage"
    assert backend_env["FILE_OUTPUT_STORAGE_PATH"] == "/runtime/state/file_outputs"
    assert backend_env["DATABASE_URL"] == "${DATABASE_URL:?set in standalone env}"
    assert backend_env["CURATION_DB_CREDENTIALS_SOURCE"] == "${CURATION_DB_CREDENTIALS_SOURCE:-env}"
    assert backend_env["MAINTENANCE_MESSAGE_FILE"] == (
        "${MAINTENANCE_MESSAGE_FILE:-/runtime/config/maintenance_message.txt}"
    )
    assert backend_env["RERANK_PROVIDER"] == "${RERANK_PROVIDER-none}"
    assert backend_env["BEDROCK_RERANK_MODEL_ARN"] == (
        "${BEDROCK_RERANK_MODEL_ARN:-arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0}"
    )
    assert backend_env["BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS"] == "${BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS-5}"
    assert backend_env["BEDROCK_RERANK_READ_TIMEOUT_SECONDS"] == "${BEDROCK_RERANK_READ_TIMEOUT_SECONDS-10}"
    assert backend_env["BEDROCK_RERANK_MAX_ATTEMPTS"] == "${BEDROCK_RERANK_MAX_ATTEMPTS-3}"
    assert backend_env["GEMINI_RERANK_MIN_RELEVANCE"] == "${GEMINI_RERANK_MIN_RELEVANCE-0.15}"
    assert backend_env["GEMINI_RERANK_MAX_SOURCES"] == "${GEMINI_RERANK_MAX_SOURCES-100}"
    assert backend_env["GEMINI_RERANK_TIMEOUT_SECONDS"] == "${GEMINI_RERANK_TIMEOUT_SECONDS-10}"
    assert backend_env["GEMINI_RERANK_MAX_RETRIES"] == "${GEMINI_RERANK_MAX_RETRIES-1}"
    assert backend_env["GEMINI_RERANK_EMPTY_PREVIEW_COUNT"] == "${GEMINI_RERANK_EMPTY_PREVIEW_COUNT-3}"
    assert backend_env["GEMINI_RERANK_MAX_SECTION_TITLE_CHARS"] == "${GEMINI_RERANK_MAX_SECTION_TITLE_CHARS-120}"
    assert backend_env["WEAVIATE_SEARCH_INTENT_MAX_CHARS"] == "${WEAVIATE_SEARCH_INTENT_MAX_CHARS-500}"
    assert backend_env["RERANKER_URL"] == (
        "${RERANKER_URL:-http://reranker-transformers:8080}"
    )

    assert langfuse_worker_env["DATABASE_URL"] == (
        "${LANGFUSE_LOCAL_DATABASE_URL:?set in standalone env}"
    )
    assert langfuse_worker_env["CLICKHOUSE_PASSWORD"] is None
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_BUCKET"] == (
        "${LANGFUSE_S3_EVENT_UPLOAD_BUCKET:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_REGION"] == (
        "${LANGFUSE_S3_EVENT_UPLOAD_REGION:-us-east-1}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"] == (
        "${LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"] is None
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT"] == (
        "${LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE"] == (
        "${LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE:-false}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY"] is None
    assert langfuse_worker_env["LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"] == (
        "${LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE"] == (
        "${LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE:-false}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY"] is None
    assert langfuse_worker_env["LANGFUSE_S3_BATCH_EXPORT_ENDPOINT"] == (
        "${LANGFUSE_S3_BATCH_EXPORT_ENDPOINT:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_BATCH_EXPORT_EXTERNAL_ENDPOINT"] == (
        "${LANGFUSE_S3_BATCH_EXPORT_EXTERNAL_ENDPOINT:-}"
    )
    assert langfuse_worker_env["LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE"] == (
        "${LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE:-false}"
    )
    assert langfuse_worker_env["REDIS_AUTH"] is None

    assert langfuse_env["LANGFUSE_INIT_USER_PASSWORD"] is None

    trace_review_backend = services["trace_review_backend"]
    assert trace_review_backend["ports"] == ["${TRACE_REVIEW_BACKEND_HOST_PORT:-8001}:8001"]
    assert trace_review_backend["environment"]["BACKEND_HOST"] == (
        "${TRACE_REVIEW_BACKEND_HOST:-0.0.0.0}"
    )
    assert trace_review_backend["environment"]["BACKEND_PORT"] == (
        "${TRACE_REVIEW_BACKEND_PORT:-8001}"
    )
    assert trace_review_backend["environment"]["TRACE_REVIEW_INTERNAL_API_TOKEN"] == (
        "${TRACE_REVIEW_INTERNAL_API_TOKEN:-}"
    )
    assert trace_review_backend["environment"]["TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT"] == "${TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT:-100}"
    assert trace_review_backend["environment"][
        "TRACE_REVIEW_LANGFUSE_OBSERVATION_PAGE_LIMIT"
    ] == "${TRACE_REVIEW_LANGFUSE_OBSERVATION_PAGE_LIMIT:-1000}"
    assert trace_review_backend["environment"][
        "TRACE_REVIEW_LANGFUSE_REQUEST_TIMEOUT_SECONDS"
    ] == "${TRACE_REVIEW_LANGFUSE_REQUEST_TIMEOUT_SECONDS:-30}"


def test_standalone_template_and_installer_reference_the_production_compose_path():
    env_template = ENV_TEMPLATE_PATH.read_text(encoding="utf-8")
    start_verify_script = START_VERIFY_PATH.read_text(encoding="utf-8")

    assert "TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT=100" in env_template
    assert "TRACE_REVIEW_LANGFUSE_OBSERVATION_PAGE_LIMIT=1000" in env_template
    assert "TRACE_REVIEW_LANGFUSE_REQUEST_TIMEOUT_SECONDS=30" in env_template

    for key in (
        "AGR_RUNTIME_CONFIG_HOST_DIR=",
        "AGR_RUNTIME_PACKAGES_HOST_DIR=",
        "AGR_RUNTIME_STATE_HOST_DIR=",
        "PDF_STORAGE_HOST_DIR=",
        "FILE_OUTPUT_STORAGE_HOST_DIR=",
        "WEAVIATE_DATA_HOST_DIR=",
        "BACKEND_IMAGE=",
        "BACKEND_IMAGE_TAG=",
        "FRONTEND_IMAGE=",
        "FRONTEND_IMAGE_TAG=",
        "TRACE_REVIEW_BACKEND_IMAGE=",
        "TRACE_REVIEW_BACKEND_IMAGE_TAG=",
        "TRACE_REVIEW_INTERNAL_API_TOKEN=",
    ):
        assert key in env_template
    assert "AGR_REPO_CONFIG_HOST_DIR=" not in env_template

    assert "main_compose_file" in start_verify_script
    assert "docker-compose.production.yml" in start_verify_script
    assert "production_compose_preflight.py" in start_verify_script


def test_make_prod_is_the_single_source_checkout_production_launch_path():
    makefile = MAKEFILE_PATH.read_text(encoding="utf-8")

    assert "production_compose_preflight.py --env-file" in makefile
    assert 'docker compose --env-file "$(ENV_FILE)" -f docker-compose.production.yml up -d' in makefile
    assert "docker-compose.prod.yml" not in makefile
    assert "prod-build:" not in makefile


def test_generated_production_launches_cannot_bypass_preflight():
    start_verify_script = START_VERIFY_PATH.read_text(encoding="utf-8")

    assert (
        'Restart command: ${repo_root}/scripts/install/install.sh --from-stage 6'
        in start_verify_script
    )
    assert "Restart command: docker compose" not in start_verify_script
    assert "docker compose --env-file ${env_output_path} -f ${main_compose_file} restart" not in (
        start_verify_script
    )


def test_worker_sentry_configuration_matches_backend_in_each_environment():
    prod = _load_compose()["services"]
    prod_sentry = {
        key: value for key, value in prod["backend"]["environment"].items()
        if key.startswith("SENTRY_")
    }
    for key in (
        "SENTRY_AI_AGENTS_MONITORING_ENABLED",
        "SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED",
        "SENTRY_OPENAI_INTEGRATION_ENABLED",
    ):
        assert prod_sentry[key] == "${" + key + ":-false}"
    assert {
        key: value for key, value in prod["benchmark_worker"]["environment"].items()
        if key.startswith("SENTRY_")
    } == prod_sentry

    dev = _load_dev_compose()["services"]
    backend_env = _list_environment(dev["backend"]["environment"])
    worker_env = dev["benchmark_worker"]["environment"]
    assert worker_env["SENTRY_DSN"] == backend_env["SENTRY_DSN"] == "${SENTRY_DEV_DSN:-}"
    assert worker_env["SENTRY_DEV_DSN"] == backend_env["SENTRY_DEV_DSN"] == ""
    # Release, environment and the remaining Sentry settings come from this shared env file.
    assert dev["benchmark_worker"]["env_file"] == dev["backend"]["env_file"]


@pytest.mark.parametrize("compose_path", [DEV_COMPOSE_PATH, COMPOSE_PATH])
def test_tracereview_shares_provider_configuration_and_has_its_own_callback(compose_path):
    services = yaml.safe_load(compose_path.read_text())["services"]
    environments = []
    for service in ("backend", "trace_review_backend"):
        environment = services[service]["environment"]
        environments.append(_list_environment(environment) if isinstance(environment, list) else environment)
    backend, review = environments
    for name in (
        "AUTH_PROVIDER", "OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "OIDC_CLIENT_SECRET",
        "OIDC_SCOPES", "OIDC_GROUP_CLAIM", "OIDC_LOGOUT_URL", "OIDC_LOGOUT_REDIRECT_PARAM",
        "AUTH_PROVIDER_TIMEOUT_SECONDS", "AUTH_JWKS_TIMEOUT_SECONDS", "AUTH_JWKS_CACHE_TTL_SECONDS",
        "AUTH_OAUTH_COOKIE_MAX_AGE_SECONDS", "AUTH_SESSION_COOKIE_MAX_AGE_SECONDS",
        "AUTH_REFRESH_COOKIE_KEYS", "AUTH_REFRESH_COOKIE_KEY",
        "AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS", "AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS",
    ):
        assert review[name] == backend[name], name
    assert review["OIDC_REDIRECT_URI"] == "${TRACE_REVIEW_OIDC_REDIRECT_URI:-http://localhost:3001/api/auth/callback}"
    assert review["COGNITO_REDIRECT_URI"] == "${TRACE_REVIEW_COGNITO_REDIRECT_URI:-http://localhost:3001/api/auth/callback}"
    if compose_path == COMPOSE_PATH:
        assert review["DEV_MODE"] == "false"


def test_standalone_tracereview_forwards_auth_settings_from_environment():
    compose_path = WORKSPACE_ROOT / "trace_review/docker-compose.yml"
    if not compose_path.exists():
        compose_path = Path("/app/trace_review/docker-compose.yml")
    environment = _list_environment(yaml.safe_load(compose_path.read_text())["services"]["backend"]["environment"])
    assert environment["AUTH_PROVIDER"] == "${AUTH_PROVIDER}"
    assert environment["OIDC_ISSUER_URL"] == "${OIDC_ISSUER_URL:-}"
    assert environment["OIDC_CLIENT_ID"] == "${OIDC_CLIENT_ID:-}"
    assert environment["OIDC_REDIRECT_URI"] == "${OIDC_REDIRECT_URI:-http://localhost:${TRACE_REVIEW_FRONTEND_HOST_PORT:-3001}/api/auth/callback}"
    assert environment["COGNITO_REDIRECT_URI"] == "${COGNITO_REDIRECT_URI:-http://localhost:${TRACE_REVIEW_FRONTEND_HOST_PORT:-3001}/api/auth/callback}"
    assert environment["AUTH_REFRESH_COOKIE_KEYS"] == "${AUTH_REFRESH_COOKIE_KEYS:-}"
    assert environment["AUTH_REFRESH_COOKIE_KEY"] == "${AUTH_REFRESH_COOKIE_KEY:-}"
    assert environment["AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS"] == "${AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS:-2592000}"
    assert environment["AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS"] == "${AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS:-1800}"


@pytest.mark.parametrize("name,default", [
    ("AUTH_REFRESH_COOKIE_KEYS", ""),
    ("AUTH_REFRESH_COOKIE_KEY", ""),
    ("AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS", "2592000"),
    ("AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS", "1800"),
])
def test_auth_refresh_settings_have_deployment_parity(name, default):
    expected = "${" + name + ":-" + default + "}"
    prod = _load_compose()["services"]
    dev = _load_dev_compose()["services"]
    standalone_path = WORKSPACE_ROOT / "trace_review/docker-compose.yml"
    if not standalone_path.exists():
        standalone_path = Path("/app/trace_review/docker-compose.yml")
    standalone = _list_environment(yaml.safe_load(standalone_path.read_text())["services"]["backend"]["environment"])
    for service in ("backend", "trace_review_backend"):
        assert prod[service]["environment"][name] == expected, f"prod.{service}.{name}"
        assert _list_environment(dev[service]["environment"])[name] == expected, f"dev.{service}.{name}"
    assert standalone[name] == expected, f"standalone.{name}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[name] == default


def test_optional_capacity_override_accepts_effective_compose_empty_default(monkeypatch):
    from src.lib.openai_agents.config import get_agent_model_capacity_overrides
    compose = yaml.safe_load(COMPOSE_PATH.read_text())
    for service in ("backend", "benchmark_worker"):
        env = compose["services"][service]["environment"]
        value = env["AGENT_MODEL_CAPACITY_OVERRIDES_JSON"] if isinstance(env, dict) else next(
            item.split("=", 1)[1] for item in env if item.startswith("AGENT_MODEL_CAPACITY_OVERRIDES_JSON="))
        assert value == "${AGENT_MODEL_CAPACITY_OVERRIDES_JSON:-}"
        monkeypatch.setenv("AGENT_MODEL_CAPACITY_OVERRIDES_JSON", "")
        assert get_agent_model_capacity_overrides() == {}


def test_application_pool_capacity_reaches_backend_and_worker():
    services = _load_compose()["services"]
    for service in ("backend", "benchmark_worker"):
        environment = services[service]["environment"]
        assert environment["APP_DB_POOL_SIZE"] == "${APP_DB_POOL_SIZE-5}"
        assert environment["APP_DB_MAX_OVERFLOW"] == "${APP_DB_MAX_OVERFLOW-10}"


@pytest.mark.parametrize("name,default", [
    ("PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS", 5400),
    ("PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS", 30),
])
def test_pdfx_wait_settings_reach_backend(name, default):
    dev = _list_environment(_load_dev_compose()["services"]["backend"]["environment"])
    prod = _load_compose()["services"]["backend"]["environment"]
    assert dev[name] == prod[name] == "${" + name + ":-" + str(default) + "}"
    for template in (ENV_TEMPLATE_PATH, ENV_EXAMPLE_PATH):
        assert f"{name}={default}" in template.read_text()


def test_validation_history_pagination_has_deployment_parity():
    key = "VALIDATION_HISTORY_PAGE_SIZE"
    expected = "${VALIDATION_HISTORY_PAGE_SIZE:-5}"
    assert _load_compose()["services"]["backend"]["environment"][key] == expected
    assert _list_environment(_load_dev_compose()["services"]["backend"]["environment"])[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "5"


REVIEW_LIMIT_CONTRACT = [
    line.split("|") for line in (
        WORKSPACE_ROOT / "scripts/testing/fixtures/validation_review_env.txt"
    ).read_text().splitlines() if line and not line.startswith("#")
]


@pytest.mark.parametrize("key,default,override", REVIEW_LIMIT_CONTRACT)
def test_validation_review_limits_have_deployment_parity(key, default, override, monkeypatch):
    from src.lib.validation_review.policy import ReviewLimits

    monkeypatch.delenv(key, raising=False)
    field = key.removeprefix("VALIDATION_REVIEW_").lower()
    def configured_value():
        if field == "initial_corrective_continuations":
            from src.lib.openai_agents.config import get_validation_review_initial_corrective_continuations
            return get_validation_review_initial_corrective_continuations()
        return ReviewLimits.configured().snapshot()[field]

    value = configured_value()
    assert value == (int(default) if default else None)
    expected = "${" + key + ":-" + default + "}"
    for path, names in (
        (DEV_COMPOSE_PATH, ("backend", "benchmark_worker")),
        (COMPOSE_PATH, ("backend", "benchmark_worker")),
        (TEST_COMPOSE_PATH, ("backend-unit-tests", "backend-persistence-tests", "benchmark-worker-test")),
    ):
        services = yaml.safe_load(path.read_text())["services"]
        for name in names:
            env = services[name]["environment"]
            if isinstance(env, list):
                env = _list_environment(env)
            assert env[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default
    monkeypatch.setenv(key, override)
    assert str(configured_value()) == override


def test_validation_review_deployment_contract_covers_every_getter():
    from src.lib.validation_review.policy import ReviewLimits

    assert {key for key, _, _ in REVIEW_LIMIT_CONTRACT} == {
        "VALIDATION_REVIEW_" + field.upper() for field in ReviewLimits.configured().snapshot()
    } | {"VALIDATION_REVIEW_INITIAL_CORRECTIVE_CONTINUATIONS"}


def test_workspace_review_concurrency_deployment_parity(monkeypatch):
    from src.lib.openai_agents.config import (
        get_workspace_review_concurrency,
        get_workspace_review_worker_enabled,
    )
    key = "WORKSPACE_REVIEW_CONCURRENCY"
    enabled_key = "WORKSPACE_REVIEW_WORKER_ENABLED"
    monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv(enabled_key, raising=False)
    assert get_workspace_review_concurrency() == 1
    assert get_workspace_review_worker_enabled() is True
    for path in (DEV_COMPOSE_PATH, COMPOSE_PATH):
        env = yaml.safe_load(path.read_text())["services"]["backend"]["environment"]
        if isinstance(env, list):
            env = _list_environment(env)
        assert env[key] == "${WORKSPACE_REVIEW_CONCURRENCY:-1}"
        assert env[enabled_key] == "${WORKSPACE_REVIEW_WORKER_ENABLED:-true}"
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    assert env_example[key] == "1"
    assert env_example[enabled_key] == "true"
    monkeypatch.setenv(key, "3")
    monkeypatch.setenv(enabled_key, "false")
    assert get_workspace_review_concurrency() == 3
    assert get_workspace_review_worker_enabled() is False


QUICK_CHECK_CONTRACT = [
    ("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "get_validation_review_quick_check_provider", "openai", "gemini",
     "gemini"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MODE", "get_validation_review_quick_check_mode", "strict_skip", "shadow", "shadow"),
    ("VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS", "get_validation_review_quick_check_timeout_seconds",
     "30", "12.5", 12.5),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES", "get_validation_review_quick_check_max_retries", "2", "0", 0),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "get_validation_review_quick_check_max_request_chars",
     "350000", "200000", 200000),
]


@pytest.mark.parametrize("key,getter,default,override,parsed", QUICK_CHECK_CONTRACT)
def test_review_quick_check_settings_reach_every_review_runtime(key, getter, default, override, parsed, monkeypatch):
    from src.lib.openai_agents import config

    monkeypatch.delenv(key, raising=False)
    assert str(getattr(config, getter)()) in {default, default + ".0"}
    for path in (DEV_COMPOSE_PATH, COMPOSE_PATH):
        services = yaml.safe_load(path.read_text())["services"]
        for name in ("backend", "benchmark_worker"):
            env = services[name]["environment"]
            if isinstance(env, list):
                env = _list_environment(env)
            assert env[key] == "${" + key + ":-" + default + "}"
    # Test stacks never inherit a host shadow setting, so no test can reach the provider.
    test_services = yaml.safe_load(TEST_COMPOSE_PATH.read_text())["services"]
    assert all(key not in str(service.get("environment") or {}) for service in test_services.values())
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default
    monkeypatch.setenv(key, override)
    assert getattr(config, getter)() == parsed


@pytest.mark.parametrize("key,value", [
    ("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", "anthropic"),
    ("VALIDATION_REVIEW_QUICK_CHECK_PROVIDER", ""),
    ("VALIDATION_REVIEW_QUICK_CHECK_MODE", "on"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MODE", ""),
    ("VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS", "0"),
    ("VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS", "inf"),
    ("VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS", "soon"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES", "-1"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES", "1.5"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "9999"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "0"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "-1"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", "1.5"),
    ("VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS", ""),
])
def test_review_quick_check_settings_reject_invalid_values(key, value, monkeypatch):
    from src.lib.openai_agents import config

    getter = next(name for setting, name, *_ in QUICK_CHECK_CONTRACT if setting == key)
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        getattr(config, getter)()


@pytest.mark.parametrize("configured,expected", [(None, 8), ("3", 3)])
def test_validator_worker_capacity_reaches_all_consumers(monkeypatch, configured, expected):
    key = "MAX_PARALLEL_VALIDATORS"
    for compose in (_load_compose(), _load_dev_compose()):
        for service in ("backend", "benchmark_worker"):
            env = compose["services"][service]["environment"]
            if isinstance(env, list):
                env = _list_environment(env)
            assert env[key] == "${MAX_PARALLEL_VALIDATORS:-8}"
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == "8"
    if configured is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, configured)
    assert get_max_parallel_validators() == expected


FANOUT_CONTRACT = [
    line.split("|") for line in (
        WORKSPACE_ROOT / "scripts/testing/fixtures/extraction_fanout_env.txt"
    ).read_text().splitlines() if line and not line.startswith("#")
]
FANOUT_POSITIVE_SETTINGS = (
    "EXTRACTION_FANOUT_ITEMS_PER_WRITER",
    "EXTRACTION_FANOUT_MAX_WRITERS",
)
FANOUT_INTEGER_SETTINGS = (
    *FANOUT_POSITIVE_SETTINGS,
    "EXTRACTION_FANOUT_MIN_ITEMS",
    "EXTRACTION_FANOUT_MAX_PLAN_REMINDERS",
    "EXTRACTION_FANOUT_MAX_FINALIZE_CORRECTIONS",
    "EXTRACTION_FANOUT_WRITER_RERUNS",
)


@pytest.mark.parametrize("key", FANOUT_INTEGER_SETTINGS)
def test_extraction_fanout_integer_setting_rejects_invalid_values(key, monkeypatch):
    from src.lib.openai_agents import config

    invalid_values = ["", "abc", "-1"]
    if key in FANOUT_POSITIVE_SETTINGS:
        invalid_values.append("0")
    for value in invalid_values:
        monkeypatch.setenv(key, value)
        with pytest.raises(ValueError, match=key):
            getattr(config, "get_" + key.lower())()


def _fanout_value(raw):
    return {"true": True, "false": False}[raw] if raw in {"true", "false"} else int(raw)


@pytest.mark.parametrize("key,default,override", FANOUT_CONTRACT)
def test_extraction_fanout_settings_reach_every_extraction_consumer(key, default, override, monkeypatch):
    from src.lib.openai_agents import config

    getter = getattr(config, "get_" + key.lower())
    monkeypatch.delenv(key, raising=False)
    assert getter() == _fanout_value(default)
    default_operator = "-" if key in FANOUT_INTEGER_SETTINGS else ":-"
    expected = "${" + key + default_operator + default + "}"
    for path in (DEV_COMPOSE_PATH, COMPOSE_PATH):
        services = yaml.safe_load(path.read_text())["services"]
        for name in ("backend", "benchmark_worker"):
            env = services[name]["environment"]
            if isinstance(env, list):
                env = _list_environment(env)
            assert env[key] == expected
    assert _load_env_assignments(ENV_EXAMPLE_PATH)[key] == default
    monkeypatch.setenv(key, override)
    assert getter() == _fanout_value(override)


def test_extraction_fanout_contract_covers_every_getter():
    from src.lib.openai_agents import config

    getters = {name for name in dir(config) if name.startswith("get_extraction_fanout_")}
    assert getters == {"get_" + key.lower() for key, _, _ in FANOUT_CONTRACT}


def test_package_env_bootstrap_settings_have_deployment_parity(monkeypatch):
    from src.lib.openai_agents import config

    prod_services = _load_compose()["services"]
    dev_services = _load_dev_compose()["services"]
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    standalone_env = _load_env_assignments(ENV_TEMPLATE_PATH)

    for service in ("backend", "benchmark_worker"):
        assert prod_services[service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"] == (
            "${AGR_PACKAGE_ENV_BOOTSTRAP_MODE-prebuilt}"
        )
        assert prod_services[service]["environment"]["AGR_PREBUILT_PACKAGE_ENVS_DIR"] == (
            "${AGR_PREBUILT_PACKAGE_ENVS_DIR:-/opt/package-envs}"
        )
        dev_env = dev_services[service]["environment"]
        if isinstance(dev_env, list):
            dev_env = _list_environment(dev_env)
        assert dev_env["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"] == (
            "${AGR_PACKAGE_ENV_BOOTSTRAP_MODE-dynamic}"
        )
        assert dev_env["AGR_PREBUILT_PACKAGE_ENVS_DIR"] == (
            "${AGR_PREBUILT_PACKAGE_ENVS_DIR:-/opt/package-envs}"
        )

    assert env_example["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"] == "dynamic"
    assert env_example["AGR_PREBUILT_PACKAGE_ENVS_DIR"] == "/opt/package-envs"
    assert standalone_env["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"] == "prebuilt"
    assert standalone_env["AGR_PREBUILT_PACKAGE_ENVS_DIR"] == "/opt/package-envs"

    monkeypatch.delenv("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", raising=False)
    monkeypatch.delenv("AGR_PREBUILT_PACKAGE_ENVS_DIR", raising=False)
    assert config.get_package_env_bootstrap_mode() == "dynamic"
    assert config.get_prebuilt_package_envs_dir() == Path("/opt/package-envs")

    monkeypatch.setenv("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "prebuilt")
    monkeypatch.setenv("AGR_PREBUILT_PACKAGE_ENVS_DIR", "/srv/package-envs")
    assert config.get_package_env_bootstrap_mode() == "prebuilt"
    assert config.get_prebuilt_package_envs_dir() == Path("/srv/package-envs")

    for invalid in ("", "auto", "fallback"):
        monkeypatch.setenv("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", invalid)
        with pytest.raises(ValueError, match="AGR_PACKAGE_ENV_BOOTSTRAP_MODE"):
            config.get_package_env_bootstrap_mode()


def test_trace_review_timeout_and_rollup_settings_have_deployment_parity(monkeypatch):
    from src.lib.openai_agents import config

    prod_services = _load_compose()["services"]
    dev_services = _load_dev_compose()["services"]
    standalone_tr_compose_path = WORKSPACE_ROOT / "trace_review" / "docker-compose.yml"
    if not standalone_tr_compose_path.exists():
        standalone_tr_compose_path = Path("/app/trace_review/docker-compose.yml")
    standalone_tr_compose = yaml.safe_load(
        standalone_tr_compose_path.read_text(encoding="utf-8")
    )["services"]["backend"]["environment"]
    standalone_tr_env = (
        _list_environment(standalone_tr_compose)
        if isinstance(standalone_tr_compose, list)
        else standalone_tr_compose
    )
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    standalone_env = _load_env_assignments(ENV_TEMPLATE_PATH)

    dev_backend_env = dev_services["backend"]["environment"]
    if isinstance(dev_backend_env, list):
        dev_backend_env = _list_environment(dev_backend_env)
    dev_tr_env = dev_services["trace_review_backend"]["environment"]
    if isinstance(dev_tr_env, list):
        dev_tr_env = _list_environment(dev_tr_env)

    backend_timeout_contract = (
        ("AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS", "30", config.get_agent_studio_endpoint_timeout_seconds, "75", 75.0),
        ("AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS", "45", config.get_agent_studio_trace_tool_timeout_seconds, "90", 90.0),
    )
    for key, default, getter, override, expected_override in backend_timeout_contract:
        expected_expr = f"${{{key}:-{default}}}"
        assert prod_services["backend"]["environment"][key] == expected_expr
        assert dev_backend_env[key] == expected_expr
        assert env_example[key] == default
        assert standalone_env[key] == default
        monkeypatch.delenv(key, raising=False)
        assert getter() == float(default)
        monkeypatch.setenv(key, override)
        assert getter() == expected_override

    trace_review_limit_contract = (
        ("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", "25", config.get_trace_review_tool_rollup_failed_limit, "12", 12),
        ("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", "200", config.get_trace_review_tool_rollup_error_snippet_max_chars, "120", 120),
        ("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", "50", config.get_trace_review_tool_rollup_group_limit, "15", 15),
        ("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", "60", config.get_trace_review_single_flight_wait_timeout_seconds, "42.5", 42.5),
    )
    for key, default, getter, override, expected_override in trace_review_limit_contract:
        expected_expr = f"${{{key}:-{default}}}"
        assert prod_services["trace_review_backend"]["environment"][key] == expected_expr
        assert dev_tr_env[key] == expected_expr
        assert standalone_tr_env[key] == expected_expr
        assert env_example[key] == default
        assert standalone_env[key] == default
        monkeypatch.delenv(key, raising=False)
        assert getter() == (float(default) if isinstance(expected_override, float) else int(default))
        monkeypatch.setenv(key, override)
        assert getter() == expected_override


def test_local_s3_service_is_opt_in_in_production_and_pinned_in_both_compose_files():
    prod_compose = _load_compose()
    dev_compose = _load_dev_compose()

    prod_minio = prod_compose["services"]["minio"]
    dev_minio = dev_compose["services"]["minio"]

    assert prod_minio["profiles"] == ["local-s3"]
    assert prod_minio["image"] == MINIO_IMAGE
    assert dev_minio["image"] == MINIO_IMAGE
    assert "profiles" not in dev_minio
    assert "langfuse_rustfs_data:/data" in prod_minio["volumes"]
    assert "langfuse_rustfs_data:/data" in dev_minio["volumes"]
    assert "langfuse_rustfs_data" in prod_compose["volumes"]
    assert "langfuse_rustfs_data" in dev_compose["volumes"]
    assert "langfuse_minio_data" not in prod_compose["volumes"]
    assert "langfuse_minio_data" not in dev_compose["volumes"]

    assert prod_minio["environment"]["RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS"] == (
        "${RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS:-60}"
    )
    assert dev_minio["environment"]["RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS"] == (
        "${RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS:-60}"
    )
    assert _load_env_assignments(ENV_EXAMPLE_PATH)["RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS"] == "60"

    for service_name in ("langfuse", "langfuse-worker"):
        depends_on = prod_compose["services"][service_name]["depends_on"]
        assert depends_on["minio"] == {
            "condition": "service_healthy",
            "required": False,
        }

    dev_worker_env = dev_compose["services"]["langfuse-worker"]["environment"]
    dev_web_env = dev_compose["services"]["langfuse"]["environment"]
    for prefix in (
        "LANGFUSE_S3_EVENT_UPLOAD",
        "LANGFUSE_S3_MEDIA_UPLOAD",
        "LANGFUSE_S3_BATCH_EXPORT",
    ):
        assert dev_worker_env[f"{prefix}_ACCESS_KEY_ID"] == (
            f"${{{prefix}_ACCESS_KEY_ID:-${{MINIO_ROOT_USER:-minio}}}}"
        )
        assert dev_worker_env[f"{prefix}_SECRET_ACCESS_KEY"] == (
            f"${{{prefix}_SECRET_ACCESS_KEY:-${{MINIO_ROOT_PASSWORD:-CHANGE_ME_MINIO_SECRET}}}}"
        )
    assert dev_worker_env["LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"] == (
        "${LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT:-http://minio:9000}"
    )
    assert dev_web_env["LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"] == (
        "${LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT:-http://localhost:${MINIO_API_HOST_PORT:-9090}}"
    )
    assert "LANGFUSE_S3_MEDIA_UPLOAD_INTERNAL_ENDPOINT" not in dev_web_env


def test_effective_production_contract_accepts_aws_s3_iam_role_and_local_s3_modes():
    aws_config = _safe_rendered_config(include_local_s3=False)
    assert "minio" not in aws_config["services"]
    assert production_preflight.validate_config(aws_config) == []

    local_s3_config = _safe_rendered_config(include_local_s3=True)
    assert "minio" in local_s3_config["services"]
    assert production_preflight.validate_config(local_s3_config) == []


def test_effective_production_contract_rejects_local_minio_endpoint_without_profile():
    config = _safe_rendered_config(include_local_s3=False)
    for service_name in ("langfuse", "langfuse-worker"):
        config["services"][service_name]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT"] = (
            "http://minio:9000"
        )
        config["services"][service_name]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"] = "minio"
        config["services"][service_name]["environment"][
            "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"
        ] = "real-secret"

    errors = production_preflight.validate_config(config)

    assert any(
        "langfuse.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT points to local minio service" in error
        for error in errors
    )
    assert any(
        "langfuse-worker.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT points to local minio service" in error
        for error in errors
    )


@pytest.mark.parametrize("secret_value", ["", None, "CHANGE_ME_MINIO_ROOT_PASSWORD", "your_minio_password_here"])
def test_effective_production_contract_rejects_missing_or_placeholder_local_s3_secret(secret_value):
    config = _safe_rendered_config(include_local_s3=True)
    config["services"]["minio"]["environment"]["RUSTFS_SECRET_KEY"] = secret_value

    errors = production_preflight.validate_config(config)

    assert any("minio.RUSTFS_SECRET_KEY (MINIO_ROOT_PASSWORD)" in error for error in errors)


@pytest.mark.parametrize("access_value", ["", None, "CHANGE_ME_ACCESS_KEY"])
def test_effective_production_contract_rejects_missing_or_placeholder_local_s3_access_key(access_value):
    config = _safe_rendered_config(include_local_s3=True)
    config["services"]["minio"]["environment"]["RUSTFS_ACCESS_KEY"] = access_value

    errors = production_preflight.validate_config(config)

    assert any("minio.RUSTFS_ACCESS_KEY" in error for error in errors)


@pytest.mark.parametrize(
    ("bucket_key", "bucket_value"),
    [
        ("LANGFUSE_S3_EVENT_UPLOAD_BUCKET", ""),
        ("LANGFUSE_S3_EVENT_UPLOAD_BUCKET", None),
        ("LANGFUSE_S3_EVENT_UPLOAD_BUCKET", "CHANGE_ME_BUCKET"),
        ("LANGFUSE_S3_EVENT_UPLOAD_BUCKET", "your-langfuse-s3-bucket"),
        ("LANGFUSE_S3_MEDIA_UPLOAD_BUCKET", ""),
        ("LANGFUSE_S3_MEDIA_UPLOAD_BUCKET", None),
        ("LANGFUSE_S3_MEDIA_UPLOAD_BUCKET", "your-langfuse-s3-bucket"),
    ],
)
def test_effective_production_contract_rejects_missing_or_placeholder_upload_buckets(
    bucket_key, bucket_value
):
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["langfuse"]["environment"][bucket_key] = bucket_value

    errors = production_preflight.validate_config(config)

    assert any(f"langfuse.{bucket_key}" in error for error in errors)


@pytest.mark.parametrize(
    ("enabled", "bucket_value"),
    [
        ("true", ""),
        ("true", None),
        ("true", "your-langfuse-s3-bucket"),
        ("false", "CHANGE_ME_EXPORT_BUCKET"),
    ],
)
def test_effective_production_contract_validates_batch_export_bucket(enabled, bucket_value):
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_BATCH_EXPORT_ENABLED"] = enabled
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_BATCH_EXPORT_BUCKET"] = bucket_value

    errors = production_preflight.validate_config(config)

    assert any("langfuse.LANGFUSE_S3_BATCH_EXPORT_BUCKET" in error for error in errors)


def test_effective_production_contract_rejects_half_configured_or_placeholder_s3_credentials():
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"] = "AKIAEXAMPLE"
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"] = None

    errors = production_preflight.validate_config(config)

    assert any(
        "langfuse.LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID and LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"
        in error
        for error in errors
    )

    placeholder_config = _safe_rendered_config(include_local_s3=False)
    placeholder_config["services"]["langfuse"]["environment"][
        "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"
    ] = "CHANGE_ME_KEY"
    placeholder_config["services"]["langfuse"]["environment"][
        "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"
    ] = "real-secret"

    placeholder_errors = production_preflight.validate_config(placeholder_config)

    assert any(
        "langfuse.LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID must not use a placeholder value" in error
        for error in placeholder_errors
    )


@pytest.mark.parametrize(
    ("endpoint_key", "expected_fragment"),
    [
        (
            "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT",
            "langfuse.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT must target http://minio:9000",
        ),
        (
            "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT",
            "langfuse.LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT must target http://minio:9000 or an explicit https:// URL",
        ),
    ],
)
def test_effective_production_contract_rejects_local_s3_with_blank_endpoint(
    endpoint_key, expected_fragment
):
    config = _safe_rendered_config(include_local_s3=True)
    config["services"]["langfuse"]["environment"][endpoint_key] = ""

    errors = production_preflight.validate_config(config)

    assert any(expected_fragment in error for error in errors)


def test_effective_production_contract_accepts_https_media_proxy_and_rejects_bad_minio_port():
    proxy_config = _safe_rendered_config(include_local_s3=True)
    for service_name in ("langfuse", "langfuse-worker"):
        proxy_config["services"][service_name]["environment"][
            "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"
        ] = "https://s3-media.example.org"
    assert production_preflight.validate_config(proxy_config) == []

    bad_port_config = _safe_rendered_config(include_local_s3=True)
    bad_port_config["services"]["langfuse"]["environment"][
        "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT"
    ] = "http://minio:9001"
    bad_port_errors = production_preflight.validate_config(bad_port_config)
    assert any(
        "langfuse.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT must be http://minio:9000" in error
        for error in bad_port_errors
    )

    non_https_config = _safe_rendered_config(include_local_s3=True)
    non_https_config["services"]["langfuse"]["environment"][
        "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"
    ] = "http://external-media.example.org:9000"
    non_https_errors = production_preflight.validate_config(non_https_config)
    assert any(
        "langfuse.LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT must target http://minio:9000 or an explicit https:// URL"
        in error
        for error in non_https_errors
    )


@pytest.mark.parametrize(
    ("key", "bad_value"),
    [
        ("LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE", "yes"),
        ("LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE", "1"),
        ("LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE", "TRUE"),
        ("LANGFUSE_S3_BATCH_EXPORT_ENABLED", "yes"),
    ],
)
def test_effective_production_contract_requires_strict_langfuse_booleans(key, bad_value):
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["langfuse"]["environment"][key] = bad_value

    errors = production_preflight.validate_config(config)

    assert any(f"langfuse.{key} must be 'true' or 'false'" in error for error in errors)


@pytest.mark.parametrize(
    "path_style_key",
    [
        "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE",
        "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE",
    ],
)
def test_effective_production_contract_rejects_local_s3_without_force_path_style(path_style_key):
    config = _safe_rendered_config(include_local_s3=True)
    config["services"]["langfuse"]["environment"][path_style_key] = "false"

    errors = production_preflight.validate_config(config)

    assert any(
        f"langfuse.{path_style_key} must render as true when targeting the local minio service"
        in error
        for error in errors
    )


def test_effective_production_contract_rejects_local_minio_endpoint_without_credentials():
    config = _safe_rendered_config(include_local_s3=True)
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"] = ""
    config["services"]["langfuse"]["environment"]["LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"] = None

    errors = production_preflight.validate_config(config)

    assert any(
        "must both be set when targeting the local minio service" in error
        for error in errors
    )


def test_postgres_and_redis_images_are_pinned_by_exact_version_and_digest():
    prod_compose = _load_compose()
    dev_compose = _load_dev_compose()
    test_compose = _load_test_compose()

    assert prod_compose["services"]["postgres"]["image"] == POSTGRES_IMAGE
    assert dev_compose["services"]["postgres"]["image"] == POSTGRES_IMAGE
    assert test_compose["services"]["postgres-test"]["image"] == POSTGRES_TEST_IMAGE

    assert prod_compose["services"]["redis"]["image"] == REDIS_IMAGE
    assert dev_compose["services"]["redis"]["image"] == REDIS_IMAGE
    assert test_compose["services"]["redis-test"]["image"] == REDIS_IMAGE


@pytest.mark.parametrize(
    ("service", "bad_image", "expected_error"),
    [
        (
            "postgres",
            "docker.io/postgres@sha256:be01cf82fc7dbba824acf0a82e150b4b360f3ff93c6631d7844af431e841a95c",
            "postgres.image must name an exact version tag and digest",
        ),
        (
            "postgres",
            "docker.io/postgres:16@sha256:ce81150802644ddfac1db4da9e63be6f2a3818aa6ee98a7a28838aeea65dc37a",
            "postgres.image must name an exact version tag and digest",
        ),
        (
            "redis",
            "docker.io/redis@sha256:6ab0b6e7381779332f97b8ca76193e45b0756f38d4c0dcda72dbb3c32061ab99",
            "redis.image must name an exact version tag and digest",
        ),
        (
            "redis",
            "docker.io/redis:7-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe",
            "redis.image must name an exact version tag and digest",
        ),
        (
            "redis",
            "docker.io/redis:7.4-alpine@sha256:7f7d30b7fdd09467bac58198a1f166dd69789d348d4fe859cccb20e0cf287fbe",
            "redis.image must name an exact version tag and digest",
        ),
    ],
)
def test_effective_production_contract_rejects_untagged_or_floating_postgres_and_redis(
    service, bad_image, expected_error
):
    config = _safe_rendered_config(include_local_s3=False)
    config["services"][service]["image"] = bad_image

    errors = production_preflight.validate_config(config)

    assert any(expected_error in error for error in errors)


# Frozen baseline of pre-existing backend/src/lib/openai_agents/config.py env keys
# not yet forwarded in docker-compose.production.yml. This ratchet guarantees that
# no NEW config.py env var can be introduced without wiring production Compose, and
# shrinks monotonically as legacy keys are forwarded.
_LEGACY_UNFORWARDED_PRODUCTION_CONFIG_ENV_KEYS = frozenset({
    "AGENT_HISTORY_ENABLED",
    "AGENT_HISTORY_SEARCH_MAX_RESULTS",
    "AGENT_STUDIO_CAPABILITY_CATALOG_MAX_RECORDS",
    "AGENT_STUDIO_FLOW_PROPOSAL_MAX_OPERATIONS",
    "AGENT_STUDIO_FLOW_RUN_FAILURE_REASON_MAX_CHARS",
    "AGENT_STUDIO_FLOW_RUN_LOOKUP_MAX_RECORDS",
    "AGENT_STUDIO_OPENAI_MAX_OUTPUT_TOKENS",
    "AGENT_STUDIO_RECENT_FLOW_RUN_WINDOW_DAYS",
    "AGENT_STUDIO_SUGGESTION_MAX_OUTPUT_TOKENS",
    "AGENT_STUDIO_TOOL_SEARCH_MAX_CANDIDATES",
    "AGENT_STUDIO_WORKSHOP_PROPOSAL_MAX_OPERATIONS",
    "AGR_ALLELE_ANNOTATION_LIMIT",
    "AGR_ALLELE_DISCOVERY_LIMIT",
    "AGR_ALLELE_DISCOVERY_MAX",
    "ASYNC_CANDIDATE_THRESHOLD",
    "BACKGROUND_TASK_OBSERVABILITY_VALUE_MAX_CHARS",
    "BATCHING_NUDGE_THRESHOLD",
    "BATCH_EVENT_QUEUE_MAXSIZE",
    "BATCH_METADATA_CHUNK_SIZE",
    "BATCH_PAGE_DEFAULT",
    "BATCH_PAGE_MAX",
    "BATCH_RECOVERY_MAX_CONCURRENCY",
    "BATCH_TERMINAL_WINDOW_SECONDS",
    "BATCH_WORKER_HEARTBEAT_SECONDS",
    "BATCH_WORKER_LEASE_SECONDS",
    "BENCHMARK_ASSISTANT_MAX_TOOL_CALLS",
    "BENCHMARK_ASSISTANT_TOOL_RESULT_MAX_BYTES",
    "BENCHMARK_ASSISTANT_TOOL_TIMEOUT_SECONDS",
    "BENCHMARK_CLI_EVENT_RECONNECT_ATTEMPTS",
    "BENCHMARK_CLI_MAX_RESPONSE_BYTES",
    "BENCHMARK_CLI_POLL_INTERVAL_SECONDS",
    "BENCHMARK_CLI_POLL_TIMEOUT_SECONDS",
    "BENCHMARK_CLI_REQUEST_TIMEOUT_SECONDS",
    "BENCHMARK_CURATOR_AUTH_MAX_ATTEMPTS",
    "BENCHMARK_CURATOR_AUTH_TIMEOUT_SECONDS",
    "BENCHMARK_DEFAULT_PAGE_SIZE",
    "BENCHMARK_DOCUMENT_CONVERSION_STALE_SECONDS",
    "BENCHMARK_ENABLED",
    "BENCHMARK_HANDOFF_MAX_IDENTITY_BYTES",
    "BENCHMARK_MAX_CASES",
    "BENCHMARK_MAX_CELLS",
    "BENCHMARK_MAX_CONFIGURATIONS",
    "BENCHMARK_MAX_ENVELOPE_BYTES",
    "BENCHMARK_MAX_FAILURE_DETAIL_CHARS",
    "BENCHMARK_MAX_INPUT_BYTES",
    "BENCHMARK_MAX_INVOCATIONS_PER_CELL",
    "BENCHMARK_MAX_PAGE_SIZE",
    "BENCHMARK_MAX_REPETITIONS",
    "BENCHMARK_MAX_RESULT_ARTIFACT_BYTES",
    "BENCHMARK_MAX_STAGES_PER_CELL",
    "BENCHMARK_MAX_TOOL_CALL_LINKS_PER_CELL",
    "BENCHMARK_ROOT",
    "BENCHMARK_SOURCE_DISCOVERY_MAX_CHOICES",
    "BENCHMARK_SOURCE_SELECTION_MAX_BYTES",
    "BENCHMARK_SOURCE_TIMEOUT_SECONDS",
    "BUILDER_LIST_MAX_LIMIT",
    "CHAT_CURATION_CONFIRMATION_TTL_SECONDS",
    "CHAT_MESSAGE_PAGE_SIZE_MAX",
    "CHAT_RECENT_MESSAGE_SCAN_SIZE_MAX",
    "CHAT_SESSION_PAGE_SIZE_MAX",
    "CHAT_SSE_KEEPALIVE_INTERVAL_SECONDS",
    "COST_LEDGER_BENCHMARK_SOURCE_NAMESPACE",
    "COST_MIGRATION_AUDIT_PAGE_SIZE",
    "COST_MIGRATION_LOCK_TIMEOUT_MS",
    "DEFAULT_AGENT_TEMPERATURE",
    "DOCUMENT_CONTEXT_CACHE_TTL_SECONDS",
    "DOCUMENT_CONTEXT_STAGE_TIMEOUT_SECONDS",
    "DOCUMENT_SOURCE_DEV_READER_REFRESH_SKEW_SECONDS",
    "EVIDENCE_LIST_MAX_LIMIT",
    "EVIDENCE_PAGE_ONLY_DEGRADED_RATIO_THRESHOLD",
    "EXECUTABLE_RUN_EVENT_REPLAY_LIMIT",
    "EXECUTABLE_RUN_RETENTION_SECONDS",
    "FEEDBACK_TRACE_SNAPSHOT_ITEMS",
    "FEEDBACK_TRACE_SNAPSHOT_TRACES",
    "FIGURE_LOCATOR_RESOLUTION_CONTRACT_RETRIES",
    "FILE_OUTPUT_MAX_SIZE_BYTES",
    "FLOW_CHAT_MAX_ROWS",
    "FLOW_LIST_PAGE_SIZE_DEFAULT",
    "FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS",
    "FLOW_OUTPUT_BRANCH_DESCRIPTOR_PREFIX_CHARS",
    "FLOW_OUTPUT_BRANCH_IDENTITY_HASH_CHARS",
    "FLOW_OUTPUT_BRANCH_NODE_SUFFIX_CHARS",
    "FLOW_OUTPUT_BRANCH_STORAGE_DESCRIPTOR_CHARS",
    "FLOW_OUTPUT_CHAT_MAX_CHARS",
    "FLOW_OUTPUT_CHAT_MAX_SECTIONS",
    "FLOW_OUTPUT_CHAT_NOTES_MAX_CHARS",
    "FLOW_OUTPUT_PROJECTION_PREVIEW_LIMIT",
    "FLOW_OUTPUT_PROJECTION_PREVIEW_MAX_DEPTH",
    "FLOW_OUTPUT_SPLIT_LIST_MAX_COLUMNS",
    "FLOW_PROJECTION_MAX_FIELD_EXAMPLES",
    "FLOW_PROJECTION_MAX_LIST_ITEMS",
    "FLOW_PROJECTION_MAX_OBJECT_ITEMS",
    "FLOW_PROJECTION_MAX_ROWS",
    "FLOW_PROJECTION_MAX_ROW_CHARS",
    "FLOW_PROJECTION_MAX_TEXT_CHARS",
    "FLOW_STEP_EVIDENCE_PREVIEW_LIMIT",
    "FLOW_STEP_OUTPUT_PREVIEW_CHARS",
    "FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED",
    "FLOW_TRANSFER_BUNDLE_MAX_BYTES",
    "FLOW_TRANSFER_EXPORT_PAGE_SIZE",
    "FLOW_TRANSFER_IMPORT_LIST_MAX_FLOWS",
    "FLOW_TRANSFER_MAX_AGENTS",
    "FLOW_TRANSFER_MAX_OUTPUT_STRUCTURE_REVISIONS",
    "FLOW_TRANSFER_MAX_REVISIONS_PER_AGENT",
    "FLOW_TRANSFER_SIGNATURE_LEEWAY_SECONDS",
    "FLOW_TRANSFER_SIGNATURE_LIFETIME_SECONDS",
    "FORMATTER_PREVIEW_MAX_DEPTH",
    "GENERIC_PROFILE_LIST_PAGE_SIZE",
    "GENERIC_PROFILE_MAX_CONTRACT_BYTES",
    "GENERIC_PROFILE_MAX_DEPTH",
    "GENERIC_PROFILE_MAX_FIELDS",
    "GENERIC_PROFILE_MAX_ISSUES",
    "GENERIC_PROFILE_MAX_RECORD_BYTES",
    "GENERIC_PROFILE_MAX_RECORD_VALUES",
    "GROQ_PARALLEL_TOOL_CALLS_ENABLED",
    "GROQ_TOOL_CALL_MAX_RETRIES",
    "GROQ_TOOL_CALL_RETRY_DELAY_SECONDS",
    "GROQ_TOOL_TEMPERATURE_MAX",
    "HIERARCHY_RESOLUTION_CONTRACT_RETRIES",
    "HIERARCHY_RESOLUTION_MAX_TURNS",
    "HIERARCHY_RESOLUTION_PREVIEW_MAX_CHARS",
    "INSPECT_RESULTS_EVIDENCE_PAGE_SIZE",
    "INSPECT_RESULTS_EVIDENCE_TEXT_LIMIT",
    "INSPECT_RESULTS_LIST_PAGE_SIZE",
    "INSPECT_RESULTS_OBJECT_MAX_PAGE_SIZE",
    "INSPECT_RESULTS_OBJECT_PAGE_SIZE",
    "INSPECT_RESULTS_VALIDATION_PAGE_SIZE",
    "LAYER2_FORCE_TOOL_FINALIZATION_ENABLED",
    "LIST_RECORDED_EVIDENCE_LIMIT",
    "LOKI_QUERY_LIMIT",
    "LOKI_QUERY_TIMEOUT_SECONDS",
    "OUTPUT_TOOL_CATALOG_PAGE_SIZE",
    "PDF_DOCUMENT_ERROR_MESSAGE_MAX_CHARS",
    "PDF_EXTRACTION_RECEIPT_TOKEN_MAX_CHARS",
    "PDF_JOB_ERROR_MESSAGE_MAX_CHARS",
    "PDF_NO_JOB_ORPHAN_BATCH_SIZE",
    "PDF_NO_JOB_ORPHAN_REPAIR_APPLY",
    "PDF_NO_JOB_ORPHAN_REPAIR_RETRY_COUNT",
    "PDF_NO_JOB_ORPHAN_REPAIR_TIMEOUT_SECONDS",
    "PDF_NO_JOB_ORPHAN_THRESHOLD_SECONDS",
    "PDF_STITCHED_CONTEXT_MAX_CHARS",
    "PDF_STITCHED_CONTEXT_MIN_CHARS",
    "RECORD_EVIDENCE_PREVIEW_CHARS",
    "RUNTIME_OBSERVABILITY_TAG_VALUE_MAX_CHARS",
    "STRUCTURED_FINALIZATION_HARD_MAX_ATTEMPTS",
    "STRUCTURED_FINALIZATION_MAX_ATTEMPTS",
    "SUBMISSION_ATTEMPT_CLEANUP_INTERVAL_SECONDS",
    "SUBMISSION_ATTEMPT_RETENTION_DAYS",
    "SUPERVISOR_FIELD_TEXT_LIMIT",
    "SUPERVISOR_INSPECT_CHAT_TRACES_DEFAULT_LIMIT",
    "SUPERVISOR_MANIFEST_PAGE_SIZE",
    "SUPERVISOR_MAX_LIST_LIMIT",
    "SUPERVISOR_RECALL_CHAT_HISTORY_DEFAULT_LIMIT",
    "SUPERVISOR_TEXT_PREVIEW_LIMIT",
    "TITLE_BACKFILL_MESSAGE_LIMIT",
    "TOOL_SURFACE_NAMESPACE_MAX_FUNCTIONS",
    "TRACE_REVIEW_EXPORT_TIMEOUT_SECONDS",
    "TRANSCRIPT_EXCERPT_EDGE_TURNS",
    "TRANSCRIPT_PAGE_SIZE",
    "USER_ACTIVITY_WRITE_INTERVAL_SECONDS",
    "USER_TENANT_CACHE_MAX_ENTRIES",
    "USER_TENANT_CACHE_TTL_SECONDS",
    "VALIDATION_DETAIL_LIST_LIMIT",
    "VALIDATION_DETAIL_MAPPING_LIMIT",
    "VALIDATION_DETAIL_STRING_LIMIT",
    "VALIDATOR_BATCH_MAX_SIZE",
    "WEAVIATE_SEARCH_HYBRID_ALPHA",
    "WEAVIATE_SEARCH_INITIAL_LIMIT",
    "WEAVIATE_SEARCH_MMR_ENABLED",
    "WEAVIATE_SEARCH_MMR_LAMBDA",
    "WEAVIATE_SEARCH_TRANSIENT_RETRY_COUNT",
})


def test_no_new_unforwarded_backend_config_env_keys_in_production_compose():
    config_keys = production_preflight.load_backend_config_env_keys(WORKSPACE_ROOT)
    assert config_keys, "failed to extract env keys from backend/src/lib/openai_agents/config.py"
    # Verify transitive AST helper discovery catches all established getter styles.
    for representative_key in (
        "FLOW_SELECTED_FIELDS_DIRECT_EXPORT",
        "WEAVIATE_SEARCH_INITIAL_LIMIT",
        "WEAVIATE_SEARCH_HYBRID_ALPHA",
        "WEAVIATE_SEARCH_MMR_LAMBDA",
        "WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS",
        "HIERARCHY_RESOLUTION_MAX_TURNS",
        "VALIDATION_REVIEW_PACKET_BYTES",
        "VALIDATION_REVIEW_SOURCE_GROUP_RECORDS",
        "VALIDATION_REVIEW_DEADLINE_SECONDS",
    ):
        assert representative_key in config_keys, f"AST extractor missed {representative_key}"

    prod_compose = _load_compose()
    service_envs: dict[str, set[str]] = {}
    for svc_name, service in prod_compose["services"].items():
        environment = service.get("environment", {})
        if isinstance(environment, list):
            environment = _list_environment(environment)
        service_envs[svc_name] = set(environment.keys())

    missing: set[str] = set()
    for key in config_keys:
        owner = production_preflight.NON_BACKEND_CONFIG_SERVICE_OWNERS.get(key, "backend")
        if key not in service_envs.get(owner, set()):
            missing.add(key)

    newly_unforwarded = sorted(missing - _LEGACY_UNFORWARDED_PRODUCTION_CONFIG_ENV_KEYS)
    assert not newly_unforwarded, (
        "New backend config.py env vars must be forwarded to their target service in "
        f"docker-compose.production.yml: {newly_unforwarded}"
    )

    stale_allowlist_entries = sorted(_LEGACY_UNFORWARDED_PRODUCTION_CONFIG_ENV_KEYS - missing)
    assert not stale_allowlist_entries, (
        "Remove newly forwarded/retired env vars from _LEGACY_UNFORWARDED_PRODUCTION_CONFIG_ENV_KEYS: "
        f"{stale_allowlist_entries}"
    )


def test_production_preflight_rejects_unforwarded_env_file_config_key(tmp_path):
    env_file = tmp_path / "production.env"
    env_file.write_text(
        "\n".join(
            [
                "BACKEND_IMAGE_TAG=v0.15.1",
                "FLOW_SELECTED_FIELDS_DIRECT_EXPORT=true",
                "FLOW_CHAT_MAX_ROWS=50",
                "WEAVIATE_SEARCH_HYBRID_ALPHA=0.5",
                "LEGACY_UNUSED_SETTING=1",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["backend"]["environment"]["FLOW_SELECTED_FIELDS_DIRECT_EXPORT"] = "true"

    errors = production_preflight.validate_env_file_forwarding(
        env_file,
        config,
        compose_file=COMPOSE_PATH,
        repo_root=WORKSPACE_ROOT,
    )

    assert len(errors) == 2
    assert any("FLOW_CHAT_MAX_ROWS" in err for err in errors)
    assert any("WEAVIATE_SEARCH_HYBRID_ALPHA" in err for err in errors)
    assert all("FLOW_SELECTED_FIELDS_DIRECT_EXPORT" not in err for err in errors)
    assert all("LEGACY_UNUSED_SETTING" not in err for err in errors)


def test_production_preflight_rejects_backend_key_forwarded_only_to_worker(tmp_path):
    env_file = tmp_path / "production.env"
    env_file.write_text("AGENT_STUDIO_OPENAI_MODEL=gpt-6.3-astra\n", encoding="utf-8")
    config = _safe_rendered_config(include_local_s3=False)
    config["services"]["backend"]["environment"].pop("AGENT_STUDIO_OPENAI_MODEL", None)
    config["services"]["benchmark_worker"] = {
        "image": config["services"]["backend"]["image"],
        "environment": {
            "AGENT_STUDIO_OPENAI_MODEL": "gpt-6.3-astra",
        },
    }

    errors = production_preflight.validate_env_file_forwarding(
        env_file,
        config,
        compose_file=COMPOSE_PATH,
        repo_root=WORKSPACE_ROOT,
    )

    assert len(errors) == 1
    assert "AGENT_STUDIO_OPENAI_MODEL" in errors[0]
    assert "backend" in errors[0]


def test_production_preflight_fails_closed_when_backend_config_source_missing(tmp_path):
    env_file = tmp_path / "production.env"
    env_file.write_text("FLOW_CHAT_MAX_ROWS=50\n", encoding="utf-8")
    config = _safe_rendered_config(include_local_s3=False)

    errors = production_preflight.validate_env_file_forwarding(
        env_file,
        config,
        compose_file=COMPOSE_PATH,
        repo_root=tmp_path,
    )

    assert len(errors) == 1
    assert "config.py" in errors[0]


def test_production_preflight_accepts_shipped_standalone_env_template():
    errors = production_preflight.validate_env_file_forwarding(
        ENV_TEMPLATE_PATH,
        _load_compose(),
        compose_file=COMPOSE_PATH,
        repo_root=WORKSPACE_ROOT,
    )

    assert errors == []


@pytest.mark.parametrize(
    ("key", "backend_val", "worker_val"),
    [
        ("FLOW_SELECTED_FIELDS_DIRECT_EXPORT", "true", "false"),
        ("BENCHMARK_ENVIRONMENT_ID", "prod-a", None),
        ("BENCHMARK_WORKER_CONCURRENCY", None, "3"),
        ("VALIDATION_REVIEW_PACKET_BYTES", "65536", "32768"),
    ],
)
def test_production_preflight_rejects_benchmark_worker_execution_setting_drift(
    key, backend_val, worker_val
):
    config = _safe_rendered_config(include_local_s3=False)
    if backend_val is not None:
        config["services"]["backend"]["environment"][key] = backend_val
    worker_env = {
        "AGR_PACKAGE_ENV_BOOTSTRAP_MODE": "prebuilt",
        "WEAVIATE_EXPECTED_VERSION": WEAVIATE_VERSION,
    }
    if worker_val is not None:
        worker_env[key] = worker_val
    config["services"]["benchmark_worker"] = {
        "image": config["services"]["backend"]["image"],
        "environment": worker_env,
    }

    errors = production_preflight.validate_config(config)

    assert any(
        f"backend.{key}" in error and f"benchmark_worker.{key}" in error
        for error in errors
    )


def test_production_compose_forwards_diagnostic_limits_on_backend_and_benchmark_worker(
    monkeypatch,
):
    from src.lib.openai_agents.config import (
        get_runtime_observability_context_value_max_chars,
        get_sentry_structured_error_max_chars,
        get_sentry_structured_error_max_entries,
    )

    compose = _load_compose()
    env_example = _load_env_assignments(ENV_EXAMPLE_PATH)
    cases = (
        ("SENTRY_STRUCTURED_ERROR_MAX_ENTRIES", 200, 25, get_sentry_structured_error_max_entries),
        ("SENTRY_STRUCTURED_ERROR_MAX_CHARS", 60000, 4096, get_sentry_structured_error_max_chars),
        (
            "RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS",
            500,
            120,
            get_runtime_observability_context_value_max_chars,
        ),
    )
    for key, default_val, override_val, getter in cases:
        assert env_example[key] == str(default_val)
        for service in ("backend", "benchmark_worker"):
            assert compose["services"][service]["environment"][key] == f"${{{key}:-{default_val}}}"
        monkeypatch.delenv(key, raising=False)
        assert getter() == default_val
        monkeypatch.setenv(key, str(override_val))
        assert getter() == override_val
