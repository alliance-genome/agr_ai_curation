from pathlib import Path

import pytest

from src.lib.config import models_loader
from src.lib.openai_agents import config


REPOSITORY_ROOT = Path(__file__).resolve().parents[5]


def test_approved_benchmark_models_load_from_canonical_registry(tmp_path):
    models = models_loader.load_models(
        models_path=REPOSITORY_ROOT / "config" / "models.yaml",
        packages_dir=tmp_path / "missing-packages",
        force_reload=True,
    )

    assert [(model_id, models[model_id].provider) for model_id in models] == [
        ("gpt-6.2-astra", "openai"),
        ("gpt-6.2-sol", "openai"),
        ("gpt-6.1-terra", "openai"),
        ("deepseek/deepseek-v4-pro-0813", "openrouter"),
        ("google/gemini-3.7-flash", "openrouter"),
        ("qwen/qwen3.8-27b", "openrouter"),
    ]
    # The v0.9.22 registry default is GPT-6.2 Sol: Astra stays
    # available by explicit selection, new extraction agents default to Sol.
    assert [model_id for model_id, model in models.items() if model.default] == [
        "gpt-6.2-sol"
    ]


def test_benchmark_operational_defaults(monkeypatch):
    for key in (
        "BENCHMARK_ENABLED",
        "BENCHMARK_WORKER_ENABLED",
        "BENCHMARK_EXECUTION_ENABLED",
        "BENCHMARK_WORKER_CONCURRENCY",
        "BENCHMARK_WORKER_LEASE_SECONDS",
        "BENCHMARK_WORKER_HEARTBEAT_SECONDS",
        "BENCHMARK_CELL_TIMEOUT_SECONDS",
        "BENCHMARK_ROOT",
        "BENCHMARK_SOURCE_TIMEOUT_SECONDS",
        "BENCHMARK_MAX_INPUT_BYTES",
        "BENCHMARK_DOCUMENT_CONVERSION_STALE_SECONDS",
        "BENCHMARK_DELEGATED_SOURCE_AUTH_MAX_BYTES",
        "BENCHMARK_MAX_MATERIALIZED_SUBMISSION_BYTES",
        "BENCHMARK_SNAPSHOT_STORE_BACKEND",
        "BENCHMARK_SNAPSHOT_STORE_PATH",
        "BENCHMARK_SNAPSHOT_S3_BUCKET",
        "BENCHMARK_SNAPSHOT_S3_PREFIX",
        "BENCHMARK_MAX_CASES",
        "BENCHMARK_MAX_CONFIGURATIONS",
        "BENCHMARK_MAX_REPETITIONS",
        "BENCHMARK_MAX_CELLS",
        "BENCHMARK_MAX_ENVELOPE_BYTES",
        "BENCHMARK_DEFAULT_PAGE_SIZE",
        "BENCHMARK_MAX_PAGE_SIZE",
        "BENCHMARK_SNAPSHOT_HANDOFF_ENABLED",
        "BENCHMARK_SNAPSHOT_HANDOFF_DESTINATIONS_JSON",
        "BENCHMARK_HANDOFF_TIMEOUT_SECONDS",
        "BENCHMARK_MAX_SNAPSHOT_BYTES",
    ):
        monkeypatch.delenv(key, raising=False)

    assert config.get_benchmark_enabled() is False
    assert config.get_benchmark_snapshot_handoff_enabled() is False
    assert config.get_benchmark_snapshot_handoff_destinations_json() == "{}"
    assert config.get_benchmark_handoff_timeout_seconds() == 30
    assert config.get_benchmark_max_snapshot_bytes() == 10_485_760
    assert config.get_benchmark_worker_enabled() is False
    assert config.get_benchmark_execution_enabled() is False
    assert config.get_benchmark_worker_concurrency() == 1
    assert config.get_benchmark_worker_lease_seconds() == 300
    assert config.get_benchmark_worker_heartbeat_seconds() == 30
    assert config.get_benchmark_cell_timeout_seconds() == 3600
    assert config.get_benchmark_root() == ""
    assert config.get_benchmark_source_timeout_seconds() == 30
    assert config.get_benchmark_max_input_bytes() == 52_428_800
    assert config.get_benchmark_document_conversion_stale_seconds() == 7200
    assert config.get_benchmark_delegated_source_auth_max_bytes() == 8_192
    assert config.get_benchmark_max_materialized_submission_bytes() == 262_144_000
    assert config.get_benchmark_snapshot_store_backend() == "filesystem"
    assert config.get_benchmark_snapshot_store_path().endswith("benchmark-snapshots")
    assert config.get_benchmark_snapshot_s3_bucket() == ""
    assert config.get_benchmark_snapshot_s3_prefix() == "benchmark-snapshots"
    assert config.get_benchmark_max_cases() == 50
    assert config.get_benchmark_max_configurations() == 10
    assert config.get_benchmark_max_repetitions() == 5
    assert config.get_benchmark_max_cells() == 250
    assert config.get_benchmark_max_envelope_bytes() == 10_485_760
    assert config.get_benchmark_default_page_size() == 50
    assert config.get_benchmark_max_page_size() == 200


def test_benchmark_operational_overrides_are_bounded(monkeypatch):
    monkeypatch.setenv("BENCHMARK_ENABLED", "true")
    monkeypatch.setenv("BENCHMARK_SNAPSHOT_HANDOFF_ENABLED", "true")
    monkeypatch.setenv(
        "BENCHMARK_SNAPSHOT_HANDOFF_DESTINATIONS_JSON", ' {"portal": {}} '
    )
    monkeypatch.setenv("BENCHMARK_HANDOFF_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_MAX_SNAPSHOT_BYTES", "0")
    monkeypatch.setenv("BENCHMARK_WORKER_ENABLED", "true")
    monkeypatch.setenv("BENCHMARK_EXECUTION_ENABLED", "true")
    monkeypatch.setenv("BENCHMARK_WORKER_CONCURRENCY", "0")
    monkeypatch.setenv("BENCHMARK_WORKER_LEASE_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_WORKER_HEARTBEAT_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_CELL_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_ROOT", "  /tmp/custom-benchmarks  ")
    monkeypatch.setenv("BENCHMARK_SOURCE_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_MAX_INPUT_BYTES", "0")
    monkeypatch.setenv("BENCHMARK_DOCUMENT_CONVERSION_STALE_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_DELEGATED_SOURCE_AUTH_MAX_BYTES", "0")
    monkeypatch.setenv("BENCHMARK_MAX_MATERIALIZED_SUBMISSION_BYTES", "0")
    monkeypatch.setenv("BENCHMARK_SNAPSHOT_STORE_BACKEND", "  S3 ")
    monkeypatch.setenv("BENCHMARK_SNAPSHOT_STORE_PATH", " /tmp/snapshots ")
    monkeypatch.setenv("BENCHMARK_SNAPSHOT_S3_BUCKET", " private-bucket ")
    monkeypatch.setenv("BENCHMARK_SNAPSHOT_S3_PREFIX", "/private/prefix/")
    monkeypatch.setenv("BENCHMARK_MAX_CASES", "0")
    monkeypatch.setenv("BENCHMARK_MAX_CONFIGURATIONS", "3")
    monkeypatch.setenv("BENCHMARK_MAX_REPETITIONS", "4")
    monkeypatch.setenv("BENCHMARK_MAX_CELLS", "200")
    monkeypatch.setenv("BENCHMARK_MAX_ENVELOPE_BYTES", "0")
    monkeypatch.setenv("BENCHMARK_DEFAULT_PAGE_SIZE", "500")
    monkeypatch.setenv("BENCHMARK_MAX_PAGE_SIZE", "75")

    assert config.get_benchmark_enabled() is True
    assert config.get_benchmark_snapshot_handoff_enabled() is True
    assert config.get_benchmark_snapshot_handoff_destinations_json() == '{"portal": {}}'
    assert config.get_benchmark_handoff_timeout_seconds() == 0.1
    assert config.get_benchmark_max_snapshot_bytes() == 1
    assert config.get_benchmark_worker_enabled() is True
    assert config.get_benchmark_execution_enabled() is True
    assert config.get_benchmark_worker_concurrency() == 1
    assert config.get_benchmark_worker_lease_seconds() == 1
    assert config.get_benchmark_worker_heartbeat_seconds() == 1
    assert config.get_benchmark_cell_timeout_seconds() == 0.1
    assert config.get_benchmark_root() == "/tmp/custom-benchmarks"
    assert config.get_benchmark_source_timeout_seconds() == 0.1
    assert config.get_benchmark_max_input_bytes() == 1
    assert config.get_benchmark_document_conversion_stale_seconds() == 1
    assert config.get_benchmark_delegated_source_auth_max_bytes() == 1
    assert config.get_benchmark_max_materialized_submission_bytes() == 1
    assert config.get_benchmark_snapshot_store_backend() == "s3"
    assert config.get_benchmark_snapshot_store_path() == "/tmp/snapshots"
    assert config.get_benchmark_snapshot_s3_bucket() == "private-bucket"
    assert config.get_benchmark_snapshot_s3_prefix() == "private/prefix"
    assert config.get_benchmark_max_cases() == 1
    assert config.get_benchmark_max_configurations() == 3
    assert config.get_benchmark_max_repetitions() == 4
    assert config.get_benchmark_max_cells() == 200
    assert config.get_benchmark_max_envelope_bytes() == 1
    assert config.get_benchmark_default_page_size() == 75
    assert config.get_benchmark_max_page_size() == 75


def test_lifecycle_api_and_event_limits(monkeypatch):
    monkeypatch.delenv("BENCHMARK_API_ENABLED", raising=False)
    assert config.get_benchmark_api_enabled() is False
    monkeypatch.setenv("BENCHMARK_API_ENABLED", "true")
    assert config.get_benchmark_api_enabled() is True
    limits = (
        ("BENCHMARK_ADMISSION_MAX_BYTES", config.get_benchmark_admission_max_bytes, 1048576, 1),
        ("BENCHMARK_CURATOR_AUTH_MAX_BYTES", config.get_benchmark_curator_auth_max_bytes, 8192, 1),
        ("BENCHMARK_EVENT_RETENTION_COUNT", config.get_benchmark_event_retention_count, 10000, 1),
        ("BENCHMARK_EVENT_HEARTBEAT_SECONDS", config.get_benchmark_event_heartbeat_seconds, 15, 0.1),
        ("BENCHMARK_EVENT_REPLAY_BATCH_SIZE", config.get_benchmark_event_replay_batch_size, 250, 1),
        (
            "BENCHMARK_MAX_EVENT_CONNECTIONS_PER_PRINCIPAL",
            config.get_benchmark_max_event_connections_per_principal,
            5,
            1,
        ),
    )
    for variable, getter, default, minimum in limits:
        monkeypatch.delenv(variable, raising=False)
        assert getter() == default
        monkeypatch.setenv(variable, "0")
        assert getter() == minimum
        monkeypatch.setenv(variable, "invalid")
        assert getter() == default
        monkeypatch.setenv(variable, "22")
        assert getter() == 22


def test_benchmark_oidc_defaults_and_overrides(monkeypatch):
    keys = (
        "BENCHMARK_OIDC_ISSUER_URL",
        "BENCHMARK_OIDC_AUDIENCE",
        "BENCHMARK_OIDC_ALLOWED_CLIENT_IDS",
        "BENCHMARK_OIDC_COGNITO_M2M_ENABLED",
        "BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS",
        "BENCHMARK_OIDC_READ_SCOPES",
        "BENCHMARK_OPERATOR_READ_GROUPS",
        "BENCHMARK_OIDC_JWKS_TIMEOUT_SECONDS",
        "BENCHMARK_OIDC_JWKS_CACHE_TTL_SECONDS",
        "BENCHMARK_OIDC_CLOCK_SKEW_SECONDS",
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)

    assert config.get_benchmark_oidc_issuer_url() == ""
    assert config.get_benchmark_oidc_audience() == ""
    assert config.get_benchmark_oidc_allowed_client_ids() == ()
    assert config.get_benchmark_oidc_cognito_m2m_enabled() is False
    assert config.get_benchmark_oidc_cognito_m2m_client_ids() == ()
    assert config.get_benchmark_oidc_capability_scopes("benchmark:read") == ()
    assert config.get_benchmark_operator_capability_groups("benchmark:read") == ()
    assert config.get_benchmark_oidc_jwks_timeout_seconds() == 5
    assert config.get_benchmark_oidc_jwks_cache_ttl_seconds() == 300
    assert config.get_benchmark_oidc_clock_skew_seconds() == 60

    monkeypatch.setenv("BENCHMARK_OIDC_ISSUER_URL", " https://issuer.example.org/ ")
    monkeypatch.setenv("BENCHMARK_OIDC_AUDIENCE", " benchmark-api ")
    monkeypatch.setenv(
        "BENCHMARK_OIDC_ALLOWED_CLIENT_IDS", " portal-client, operator-client "
    )
    monkeypatch.setenv("BENCHMARK_OIDC_COGNITO_M2M_ENABLED", "true")
    monkeypatch.setenv("BENCHMARK_OIDC_COGNITO_M2M_CLIENT_IDS", " machine-client, second-client, ")
    monkeypatch.setenv("BENCHMARK_OIDC_READ_SCOPES", " portal.read, alternate.read ")
    monkeypatch.setenv(
        "BENCHMARK_OPERATOR_READ_GROUPS", " benchmark-readers, benchmark-admins "
    )
    monkeypatch.setenv("BENCHMARK_OIDC_JWKS_TIMEOUT_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_OIDC_JWKS_CACHE_TTL_SECONDS", "0")
    monkeypatch.setenv("BENCHMARK_OIDC_CLOCK_SKEW_SECONDS", "-1")

    assert config.get_benchmark_oidc_issuer_url() == "https://issuer.example.org/"
    assert config.get_benchmark_oidc_audience() == "benchmark-api"
    assert config.get_benchmark_oidc_allowed_client_ids() == (
        "portal-client",
        "operator-client",
    )
    assert config.get_benchmark_oidc_cognito_m2m_enabled() is True
    assert config.get_benchmark_oidc_cognito_m2m_client_ids() == ("machine-client", "second-client")
    assert config.get_benchmark_oidc_capability_scopes("benchmark:read") == (
        "portal.read",
        "alternate.read",
    )
    assert config.get_benchmark_operator_capability_groups("benchmark:read") == (
        "benchmark-readers",
        "benchmark-admins",
    )
    assert config.get_benchmark_oidc_jwks_timeout_seconds() == 0.1
    assert config.get_benchmark_oidc_jwks_cache_ttl_seconds() == 1
    assert config.get_benchmark_oidc_clock_skew_seconds() == 0


def test_every_benchmark_capability_has_independent_scope_and_group_config(monkeypatch):
    mappings = {
        "benchmark:assist": "ASSIST",
        "benchmark:read": "READ",
        "benchmark:run": "RUN",
        "benchmark:cancel": "CANCEL",
        "benchmark:delete": "DELETE",
        "benchmark:source:read": "SOURCE_READ",
    }
    for capability, suffix in mappings.items():
        monkeypatch.setenv(f"BENCHMARK_OIDC_{suffix}_SCOPES", f"scope.{suffix.lower()}")
        monkeypatch.setenv(f"BENCHMARK_OPERATOR_{suffix}_GROUPS", f"group-{suffix.lower()}")
        assert config.get_benchmark_oidc_capability_scopes(capability) == (
            f"scope.{suffix.lower()}",
        )
        assert config.get_benchmark_operator_capability_groups(capability) == (
            f"group-{suffix.lower()}",
        )

    with pytest.raises(ValueError, match="Unknown benchmark capability"):
        config.get_benchmark_oidc_capability_scopes("benchmark:unknown")


def test_document_conversion_stale_window_is_documented():
    workspace_root = Path("/workspace")
    if not (workspace_root / ".env.example").exists():
        workspace_root = REPOSITORY_ROOT
    env_example = (workspace_root / ".env.example").read_text(encoding="utf-8")
    assert "\nBENCHMARK_DOCUMENT_CONVERSION_STALE_SECONDS=7200\n" in env_example
