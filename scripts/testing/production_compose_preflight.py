#!/usr/bin/env python3
"""Render and validate the sole supported production Compose contract."""

from __future__ import annotations

import argparse
import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


REPO_ROOT = Path(__file__).resolve().parents[2]
PRODUCTION_COMPOSE = REPO_ROOT / "docker-compose.production.yml"
STATEFUL_SERVICES = {
    "clickhouse",
    "langfuse",
    "langfuse-worker",
    "loki",
    "minio",
    "postgres",
    "promtail",
    "redis",
    "weaviate",
}
INTERNAL_DATA_SERVICES = {
    "clickhouse",
    "loki",
    "minio",
    "postgres",
    "redis",
    "weaviate",
}
APP_SERVICES = {"backend", "frontend", "trace_review_backend"}
PINNED_APP_IMAGE_PATTERN = re.compile(
    r".+:(?:v\d+\.\d+\.\d+|sha-[0-9a-fA-F]{7,40})$"
)
FRONTEND_BUILD_METADATA_PATH = "/usr/share/nginx/html/build-metadata.json"
# The search index image names its engine version and its digest, so the pinned
# version is readable and the bytes are fixed.
WEAVIATE_IMAGE_PATTERN = re.compile(r".+/weaviate:(?P<version>\d+\.\d+\.\d+)@sha256:[0-9a-f]{64}$")
# PostgreSQL and Redis production images must name an exact version tag and digest
# so digest-only or floating major/minor tags cannot pass preflight.
POSTGRES_IMAGE_PATTERN = re.compile(
    r"(?:.+/)?postgres:(?P<version>\d+\.\d+(?:-[A-Za-z0-9._-]+)?)@sha256:[0-9a-f]{64}$"
)
REDIS_IMAGE_PATTERN = re.compile(
    r"(?:.+/)?redis:(?P<version>\d+\.\d+\.\d+(?:-[A-Za-z0-9._-]+)?)@sha256:[0-9a-f]{64}$"
)
# Services that connect to the search index and check its engine version at startup.
WEAVIATE_VERSION_CHECKED_SERVICES = ("backend", "benchmark_worker")
LANGFUSE_SERVICES = ("langfuse", "langfuse-worker")
LANGFUSE_S3_SCOPES = (
    (
        "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT",
        "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID",
        "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY",
        "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE",
        True,
    ),
    (
        "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT",
        "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID",
        "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY",
        "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE",
        True,
    ),
    (
        "LANGFUSE_S3_BATCH_EXPORT_ENDPOINT",
        "LANGFUSE_S3_BATCH_EXPORT_ACCESS_KEY_ID",
        "LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY",
        "LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE",
        False,
    ),
)
PLACEHOLDER_SUBSTRINGS = (
    "change_me",
    "your_minio_password",
    "your-langfuse-s3-bucket",
)


# Complete execution-settings contract compared by
# backend/src/lib/benchmarks/dependencies.py::execution_settings() between the
# API server (backend) and worker (benchmark_worker). Drift between these two
# services causes benchmark_worker to reject every prepared experiment.
BENCHMARK_SHARED_EXECUTION_ENV_KEYS = (
    "BENCHMARK_ENVIRONMENT_ID",
    "BENCHMARK_WORKER_CONCURRENCY",
    "BENCHMARK_CELL_TIMEOUT_SECONDS",
    "BENCHMARK_MAX_INVOCATIONS_PER_CELL",
    "EXTRACTION_FANOUT_MIN_ITEMS",
    "EXTRACTION_FANOUT_ITEMS_PER_WRITER",
    "EXTRACTION_FANOUT_MAX_WRITERS",
    "EXTRACTION_FANOUT_MAX_PLAN_REMINDERS",
    "EXTRACTION_FANOUT_MAX_FINALIZE_CORRECTIONS",
    "EXTRACTION_FANOUT_WRITER_RERUNS",
    "EXTRACTION_FANOUT_WRITER_STORE_RESPONSES",
    "AGENT_MAX_TURNS",
    "MAX_PARALLEL_VALIDATORS",
    "VALIDATOR_BATCH_MAX_SIZE",
    "VALIDATOR_MAX_TOOL_CALLS",
    "STRUCTURED_FINALIZATION_MAX_ATTEMPTS",
    "STRUCTURED_FINALIZATION_HARD_MAX_ATTEMPTS",
    "STRUCTURED_FINALIZATION_RETRY_MAX_TURNS",
    "FLOW_SUPERVISOR_PARALLEL_TOOL_CALLS_ENABLED",
    "FLOW_SELECTED_FIELDS_DIRECT_EXPORT",
    "FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES",
    "FLOW_PROJECTION_MAX_CANDIDATE_MATCHES",
    "AGR_ALLELE_QUERY_TIMEOUT_MS",
    "AGR_ALLELE_REFERENCE_DEFAULT_LIMIT",
    "AGR_ALLELE_REFERENCE_MAX_LIMIT",
    "AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES",
    "AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS",
    "AGR_HARD_MAX",
    "ALLELE_MAX_CITED_REFERENCES",
    "FLOW_STEP_OUTPUT_PREVIEW_CHARS",
    "FLOW_STEP_EVIDENCE_PREVIEW_LIMIT",
    "FLOW_MEMORY_MAX_VISIBLE_OUTPUT_CHARS",
    "VALIDATION_REVIEW_SOURCE_GROUP_RECORDS",
    "VALIDATION_REVIEW_MODEL",
    "VALIDATION_REVIEW_REASONING",
    "VALIDATION_REVIEW_ATTEMPTS_PER_TARGET",
    "VALIDATION_REVIEW_EXTRACTION_ATTEMPTS_PER_ENTRY",
    "VALIDATION_REVIEW_WARNING_PERCENT",
    "VALIDATION_REVIEW_CRITICAL_PERCENT",
    "VALIDATION_REVIEW_INSTRUCTION_CHARS",
    "VALIDATION_REVIEW_PACKET_BYTES",
    "VALIDATION_REVIEW_LEASE_SECONDS",
    "VALIDATION_REVIEW_REVIEWER_TURNS",
    "VALIDATION_REVIEW_REVIEWER_TOOLS",
    "VALIDATION_REVIEW_DEADLINE_SECONDS",
    "VALIDATION_REVIEW_FOLLOWUP_MAX_TURNS",
    "VALIDATION_REVIEW_MAX_FOLLOWUP_ROUNDS",
    "VALIDATION_REVIEW_MAX_REPEATED_TOOL_CALLS",
)
# Keys read in backend/src/lib/openai_agents/config.py whose sole runtime owner
# in Compose is a non-backend service. Every other config.py key must reach
# the backend service itself (not merely benchmark_worker or another service).
NON_BACKEND_CONFIG_SERVICE_OWNERS: dict[str, str] = {
    "BENCHMARK_EVENT_RETENTION_COUNT": "benchmark_worker",
    "BENCHMARK_WORKER_ENABLED": "benchmark_worker",
    "BENCHMARK_WORKER_HEARTBEAT_SECONDS": "benchmark_worker",
    "BENCHMARK_WORKER_LEASE_SECONDS": "benchmark_worker",
    "TRACE_REVIEW_LANGFUSE_SCORE_PAGE_LIMIT": "trace_review_backend",
    "TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS": "trace_review_backend",
    "TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS": "trace_review_backend",
    "TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT": "trace_review_backend",
    "TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT": "trace_review_backend",
}
_ENV_KEY_NAME_PATTERN = re.compile(r"^[A-Z][A-Z0-9_]+$")
_ENV_ASSIGNMENT_PATTERN = re.compile(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=")


def parse_env_file_keys(env_file: Path) -> set[str]:
    """Return active variable names assigned in a dotenv file without reading values."""
    keys: set[str] = set()
    for raw_line in env_file.read_text(encoding="utf-8").splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = _ENV_ASSIGNMENT_PATTERN.match(stripped)
        if match:
            keys.add(match.group(1))
    return keys


def _resolve_backend_config_path(repo_root: Path = REPO_ROOT) -> Path | None:
    candidates = [repo_root / "backend" / "src" / "lib" / "openai_agents" / "config.py"]
    if repo_root == REPO_ROOT:
        candidates.append(Path("/app/backend/src/lib/openai_agents/config.py"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_direct_env_call(call: ast.Call, imported_env_helpers: set[str]) -> bool:
    if isinstance(call.func, ast.Attribute):
        if (
            call.func.attr == "getenv"
            and isinstance(call.func.value, ast.Name)
            and call.func.value.id == "os"
        ):
            return True
        if (
            call.func.attr == "get"
            and isinstance(call.func.value, ast.Attribute)
            and call.func.value.attr == "environ"
        ):
            return True
    if isinstance(call.func, ast.Name) and call.func.id in imported_env_helpers:
        return True
    return False


def _collect_string_constants(node_root: ast.AST, base: dict[str, str]) -> dict[str, str]:
    consts = dict(base)
    for node in ast.walk(node_root):
        if (
            isinstance(node, ast.Assign)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    consts[target.id] = node.value.value
        elif (
            isinstance(node, ast.AnnAssign)
            and isinstance(node.target, ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            consts[node.target.id] = node.value.value
    return consts


def load_backend_config_env_keys(repo_root: Path = REPO_ROOT) -> set[str]:
    """Extract environment variable names read in backend config.py via AST."""
    config_path = _resolve_backend_config_path(repo_root)
    if config_path is None:
        return set()
    tree = ast.parse(config_path.read_text(encoding="utf-8"), filename=str(config_path))

    imported_env_helpers: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.endswith(".config.env"):
            for alias in node.names:
                local_name = alias.asname or alias.name
                if "env" in alias.name.lower() or "env" in local_name.lower():
                    imported_env_helpers.add(local_name)

    module_consts: dict[str, str] = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    module_consts[target.id] = stmt.value.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and isinstance(stmt.value, ast.Constant)
            and isinstance(stmt.value.value, str)
        ):
            module_consts[stmt.target.id] = stmt.value.value

    func_defs = {stmt.name: stmt for stmt in tree.body if isinstance(stmt, ast.FunctionDef)}
    env_helpers: dict[str, set[int]] = {}
    changed = True
    while changed:
        changed = False
        for fname, fdef in func_defs.items():
            arg_names = [arg.arg for arg in fdef.args.args]
            if not arg_names:
                continue
            for node in ast.walk(fdef):
                candidate_exprs: list[ast.AST] = []
                if isinstance(node, ast.Call):
                    if _is_direct_env_call(node, imported_env_helpers) and node.args:
                        candidate_exprs.append(node.args[0])
                    elif isinstance(node.func, ast.Name) and node.func.id in env_helpers:
                        hdef = func_defs[node.func.id]
                        hargs = [arg.arg for arg in hdef.args.args]
                        for idx in env_helpers[node.func.id]:
                            if idx < len(node.args):
                                candidate_exprs.append(node.args[idx])
                        for kw in node.keywords:
                            if kw.arg in hargs and hargs.index(kw.arg) in env_helpers[node.func.id]:
                                candidate_exprs.append(kw.value)
                elif isinstance(node, ast.Subscript):
                    if isinstance(node.value, ast.Attribute) and node.value.attr == "environ":
                        candidate_exprs.append(node.slice)
                for expr in candidate_exprs:
                    if isinstance(expr, ast.Name) and expr.id in arg_names:
                        pos = arg_names.index(expr.id)
                        if pos not in env_helpers.setdefault(fname, set()):
                            env_helpers[fname].add(pos)
                            changed = True

    keys: set[str] = set()

    def _extract_scope(scope_node: ast.AST, base_consts: dict[str, str]) -> None:
        local_consts = _collect_string_constants(scope_node, base_consts)
        for node in ast.walk(scope_node):
            candidate_exprs: list[ast.AST] = []
            if isinstance(node, ast.Call):
                if _is_direct_env_call(node, imported_env_helpers) and node.args:
                    candidate_exprs.append(node.args[0])
                elif isinstance(node.func, ast.Name) and node.func.id in env_helpers:
                    hdef = func_defs[node.func.id]
                    hargs = [arg.arg for arg in hdef.args.args]
                    for idx in env_helpers[node.func.id]:
                        if idx < len(node.args):
                            candidate_exprs.append(node.args[idx])
                    for kw in node.keywords:
                        if kw.arg in hargs and hargs.index(kw.arg) in env_helpers[node.func.id]:
                            candidate_exprs.append(kw.value)
            elif isinstance(node, ast.Subscript):
                if isinstance(node.value, ast.Attribute) and node.value.attr == "environ":
                    candidate_exprs.append(node.slice)
            for expr in candidate_exprs:
                value: str | None = None
                if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                    value = expr.value
                elif isinstance(expr, ast.Name) and expr.id in local_consts:
                    value = local_consts[expr.id]
                if value and _ENV_KEY_NAME_PATTERN.fullmatch(value) and not value.endswith("_"):
                    keys.add(value)

    _extract_scope(tree, module_consts)
    for fdef in func_defs.values():
        _extract_scope(fdef, module_consts)

    # Capture dynamically prefixed VALIDATION_REVIEW_<KEY> settings in get_validation_review_limits.
    review_limits_fn = func_defs.get("get_validation_review_limits")
    if review_limits_fn is not None:
        for node in ast.walk(review_limits_fn):
            if isinstance(node, ast.Dict):
                for key_node in node.keys:
                    if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str):
                        keys.add("VALIDATION_REVIEW_" + key_node.value.upper())
            elif isinstance(node, ast.Tuple):
                for elt in node.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        keys.add("VALIDATION_REVIEW_" + elt.value.upper())

    return keys


def validate_env_file_forwarding(
    env_file: Path,
    config: dict[str, Any],
    *,
    compose_file: Path = PRODUCTION_COMPOSE,
    repo_root: Path = REPO_ROOT,
) -> list[str]:
    """Fail if an env-file setting read by backend config.py is silently dropped by Compose."""
    config_keys = load_backend_config_env_keys(repo_root)
    if not config_keys:
        return [
            "cannot validate env-file forwarding: backend/src/lib/openai_agents/config.py "
            "was not found or yielded no environment keys"
        ]
    env_keys = parse_env_file_keys(env_file)
    services = config.get("services")
    if not isinstance(services, dict):
        return []
    errors: list[str] = []
    for key in sorted(env_keys & config_keys):
        expected_service = NON_BACKEND_CONFIG_SERVICE_OWNERS.get(key, "backend")
        service_cfg = services.get(expected_service)
        if not isinstance(service_cfg, dict):
            errors.append(
                f"env-file key {key} is read by backend config "
                f"(backend/src/lib/openai_agents/config.py) for service {expected_service}, "
                f"which is missing from rendered {compose_file.name}"
            )
            continue
        if key not in _environment(service_cfg):
            errors.append(
                f"env-file key {key} is read by backend config "
                f"(backend/src/lib/openai_agents/config.py) but is not forwarded to "
                f"{expected_service} in {compose_file.name}; its value in {env_file.name} "
                "would be silently ignored"
            )
    return errors


def validate_benchmark_worker_parity(config: dict[str, Any]) -> list[str]:
    """Ensure backend and benchmark_worker render identical shared execution settings."""
    services = config.get("services")
    if not isinstance(services, dict):
        return []
    if "backend" not in services or "benchmark_worker" not in services:
        return []
    backend_env = _environment(services["backend"])
    worker_env = _environment(services["benchmark_worker"])
    errors: list[str] = []
    for key in BENCHMARK_SHARED_EXECUTION_ENV_KEYS:
        if key not in backend_env and key not in worker_env:
            continue
        backend_val = _env_str(backend_env, key) if key in backend_env else None
        worker_val = _env_str(worker_env, key) if key in worker_env else None
        if backend_val != worker_val:
            errors.append(
                f"backend.{key} ({backend_val!r}) does not match benchmark_worker.{key} ({worker_val!r})"
            )
    return errors


def _env_str(env: dict[str, Any], key: str) -> str:
    value = env.get(key)
    if value is None:
        return ""
    return str(value).strip()


def _is_placeholder(value: str) -> bool:
    lowered = value.lower()
    return any(token in lowered for token in PLACEHOLDER_SUBSTRINGS)


def _strict_langfuse_bool(
    errors: list[str], env: dict[str, Any], service: str, key: str
) -> bool | None:
    raw = _env_str(env, key)
    if not raw:
        return None
    if raw == "true":
        return True
    if raw == "false":
        return False
    errors.append(f"{service}.{key} must be 'true' or 'false' (got {raw!r})")
    return None


def _targets_minio_host(endpoint: str) -> bool:
    if not endpoint:
        return False
    parsed = urlparse(endpoint)
    hostname = (parsed.hostname or "").strip().lower()
    return hostname == "minio"


def _is_exact_local_minio_endpoint(endpoint: str) -> bool:
    if not endpoint:
        return False
    parsed = urlparse(endpoint)
    try:
        port = parsed.port
    except ValueError:
        return False
    return (
        parsed.scheme == "http"
        and (parsed.hostname or "").strip().lower() == "minio"
        and port == 9000
        and parsed.path in ("", "/")
        and not parsed.query
        and not parsed.fragment
    )


def _is_explicit_https_endpoint(endpoint: str) -> bool:
    if not endpoint:
        return False
    parsed = urlparse(endpoint)
    hostname = (parsed.hostname or "").strip().lower()
    return parsed.scheme == "https" and bool(hostname) and hostname != "minio"


def _as_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    return None


def _environment(service: dict[str, Any]) -> dict[str, Any]:
    environment = service.get("environment", {})
    if isinstance(environment, dict):
        return environment
    result: dict[str, Any] = {}
    for entry in environment:
        key, _, value = str(entry).partition("=")
        result[key] = value
    return result


def _require_bool(
    errors: list[str], env: dict[str, Any], service: str, key: str, expected: bool
) -> None:
    actual = _as_bool(env.get(key))
    if actual is not expected:
        errors.append(f"{service}.{key} must render as {str(expected).lower()}")


def validate_config(
    config: dict[str, Any], *, enforce_operational_defaults: bool = False
) -> list[str]:
    """Return every unsafe effective value found in rendered Compose JSON."""
    errors: list[str] = []
    services = config.get("services")
    if not isinstance(services, dict):
        return ["rendered Compose config has no services mapping"]

    missing = {"backend", "frontend", "trace_review_backend", "weaviate"} - services.keys()
    if missing:
        errors.append(f"required production services are missing: {', '.join(sorted(missing))}")
        return errors

    backend_env = _environment(services["backend"])
    trace_env = _environment(services["trace_review_backend"])
    weaviate_env = _environment(services["weaviate"])

    _require_bool(errors, backend_env, "backend", "DEV_MODE", False)
    _require_bool(errors, backend_env, "backend", "DEBUG", False)
    _require_bool(errors, backend_env, "backend", "SECURE_COOKIES", True)
    _require_bool(errors, backend_env, "backend", "HEALTH_CHECK_STRICT_MODE", True)
    _require_bool(
        errors,
        backend_env,
        "backend",
        "HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS",
        True,
    )
    _require_bool(
        errors,
        backend_env,
        "backend",
        "HEALTH_CHECK_REQUIRE_LITERATURE_DB",
        True,
    )
    for service_name in ("backend", "benchmark_worker"):
        if service_name not in services:
            continue
        service_env = _environment(services[service_name])
        bootstrap_mode = str(
            service_env.get("AGR_PACKAGE_ENV_BOOTSTRAP_MODE", "")
        ).strip().lower()
        if bootstrap_mode != "prebuilt":
            errors.append(
                f"{service_name}.AGR_PACKAGE_ENV_BOOTSTRAP_MODE must render as prebuilt"
            )
    auth_provider = str(backend_env.get("AUTH_PROVIDER", "")).strip().lower()
    required_auth_keys: tuple[str, ...] = ()
    if auth_provider == "oidc":
        required_auth_keys = ("OIDC_ISSUER_URL", "OIDC_CLIENT_ID", "OIDC_REDIRECT_URI")
    elif auth_provider == "cognito":
        required_auth_keys = (
            "COGNITO_USER_POOL_ID",
            "COGNITO_CLIENT_ID",
            "COGNITO_REDIRECT_URI",
        )
    else:
        errors.append("backend.AUTH_PROVIDER must be oidc or cognito in production")
    for key in required_auth_keys:
        if not str(backend_env.get(key, "")).strip():
            errors.append(f"backend.{key} is required for {auth_provider} production auth")

    _require_bool(errors, trace_env, "trace_review_backend", "DEV_MODE", False)
    _require_bool(errors, trace_env, "trace_review_backend", "SECURE_COOKIES", True)
    _require_bool(
        errors,
        weaviate_env,
        "weaviate",
        "AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED",
        False,
    )
    _require_bool(
        errors, weaviate_env, "weaviate", "AUTHENTICATION_APIKEY_ENABLED", True
    )

    for key in (
        "AUTHENTICATION_APIKEY_ALLOWED_KEYS",
        "AUTHENTICATION_APIKEY_USERS",
        "AUTHORIZATION_ADMINLIST_USERS",
    ):
        value = str(weaviate_env.get(key, "")).strip()
        if not value or "change_me" in value.lower():
            errors.append(f"weaviate.{key} must be configured with a non-placeholder value")

    if enforce_operational_defaults:
        if str(backend_env.get("SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS")) != "2000":
            errors.append("backend.SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS must render as 2000")
        if str(backend_env.get("SENTRY_TRANSACTION_RETAINED_SPANS_MAX")) != "50":
            errors.append("backend.SENTRY_TRANSACTION_RETAINED_SPANS_MAX must render as 50")

    for service_name, service in services.items():
        image = str(service.get("image", ""))
        if not image:
            errors.append(f"{service_name}.image must be set")
        elif image.endswith(":latest") or ":latest@" in image:
            errors.append(f"{service_name}.image must not use the mutable latest tag")
        elif "change_me" in image.lower():
            errors.append(f"{service_name}.image must use a real pinned release tag")
        elif service_name in APP_SERVICES and not PINNED_APP_IMAGE_PATTERN.fullmatch(image):
            errors.append(
                f"{service_name}.image must use a vX.Y.Z or sha-<shortsha> tag"
            )
        if service_name in STATEFUL_SERVICES and "@sha256:" not in image:
            errors.append(f"{service_name}.image must be pinned by digest")

    weaviate_match = WEAVIATE_IMAGE_PATTERN.fullmatch(str(services["weaviate"].get("image", "")))
    if weaviate_match is None:
        errors.append(
            "weaviate.image must name an engine version and a digest "
            "(semitechnologies/weaviate:<x.y.z>@sha256:<digest>)"
        )
    else:
        pinned_version = weaviate_match.group("version")
        for service_name in WEAVIATE_VERSION_CHECKED_SERVICES:
            if service_name not in services:
                continue
            expected = str(_environment(services[service_name]).get("WEAVIATE_EXPECTED_VERSION", ""))
            if expected != pinned_version:
                errors.append(
                    f"{service_name}.WEAVIATE_EXPECTED_VERSION must equal the weaviate image "
                    f"version {pinned_version}"
                )

    if "postgres" in services:
        postgres_image = str(services["postgres"].get("image", ""))
        if POSTGRES_IMAGE_PATTERN.fullmatch(postgres_image) is None:
            errors.append(
                "postgres.image must name an exact version tag and digest "
                "(postgres:<major.minor>@sha256:<digest>)"
            )

    if "redis" in services:
        redis_image = str(services["redis"].get("image", ""))
        if REDIS_IMAGE_PATTERN.fullmatch(redis_image) is None:
            errors.append(
                "redis.image must name an exact version tag and digest "
                "(redis:<major.minor.patch>[-variant]@sha256:<digest>)"
            )

    for service_name in INTERNAL_DATA_SERVICES:
        if services.get(service_name, {}).get("ports"):
            errors.append(f"{service_name} must not publish data ports in production")

    local_s3_enabled = "minio" in services
    if local_s3_enabled:
        minio_env = _environment(services["minio"])
        minio_access = _env_str(minio_env, "RUSTFS_ACCESS_KEY")
        if not minio_access or _is_placeholder(minio_access):
            errors.append(
                "minio.RUSTFS_ACCESS_KEY must be configured with a non-placeholder value "
                "when local-s3 is enabled"
            )
        minio_secret = _env_str(minio_env, "RUSTFS_SECRET_KEY")
        if not minio_secret or _is_placeholder(minio_secret):
            errors.append(
                "minio.RUSTFS_SECRET_KEY (MINIO_ROOT_PASSWORD) must be configured "
                "with a non-placeholder value when local-s3 is enabled"
            )

    for service_name in LANGFUSE_SERVICES:
        if service_name not in services:
            continue
        lf_env = _environment(services[service_name])
        for bucket_key in (
            "LANGFUSE_S3_EVENT_UPLOAD_BUCKET",
            "LANGFUSE_S3_MEDIA_UPLOAD_BUCKET",
        ):
            bucket_val = _env_str(lf_env, bucket_key)
            if not bucket_val or _is_placeholder(bucket_val):
                errors.append(
                    f"{service_name}.{bucket_key} must be configured "
                    "with a non-placeholder bucket name"
                )
        batch_export_enabled = (
            _strict_langfuse_bool(
                errors, lf_env, service_name, "LANGFUSE_S3_BATCH_EXPORT_ENABLED"
            )
            is True
        )
        batch_export_bucket = _env_str(lf_env, "LANGFUSE_S3_BATCH_EXPORT_BUCKET")
        if batch_export_enabled and (not batch_export_bucket or _is_placeholder(batch_export_bucket)):
            errors.append(
                f"{service_name}.LANGFUSE_S3_BATCH_EXPORT_BUCKET must be configured "
                "with a non-placeholder bucket name when batch exports are enabled"
            )
        elif batch_export_bucket and _is_placeholder(batch_export_bucket):
            errors.append(
                f"{service_name}.LANGFUSE_S3_BATCH_EXPORT_BUCKET must not use a placeholder value"
            )
        for (
            endpoint_key,
            access_key,
            secret_key,
            force_path_style_key,
            required_for_local_s3,
        ) in LANGFUSE_S3_SCOPES:
            endpoint = _env_str(lf_env, endpoint_key)
            access_val = _env_str(lf_env, access_key)
            secret_val = _env_str(lf_env, secret_key)
            force_path_style = _strict_langfuse_bool(
                errors, lf_env, service_name, force_path_style_key
            )
            targets_minio = _targets_minio_host(endpoint)
            if targets_minio:
                if not local_s3_enabled:
                    errors.append(
                        f"{service_name}.{endpoint_key} points to local minio service, "
                        "but the local-s3 Compose profile is not enabled"
                    )
                else:
                    if not _is_exact_local_minio_endpoint(endpoint):
                        errors.append(
                            f"{service_name}.{endpoint_key} must be http://minio:9000 "
                            "when targeting the local minio service"
                        )
                    if not access_val or not secret_val:
                        errors.append(
                            f"{service_name}.{access_key} and {secret_key} must both be set "
                            "when targeting the local minio service"
                        )
                    if force_path_style is not True:
                        errors.append(
                            f"{service_name}.{force_path_style_key} must render as true "
                            "when targeting the local minio service"
                        )
            elif local_s3_enabled:
                if endpoint_key == "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT":
                    if not _is_explicit_https_endpoint(endpoint):
                        errors.append(
                            f"{service_name}.{endpoint_key} must target http://minio:9000 "
                            "or an explicit https:// URL when the local-s3 Compose profile is enabled"
                        )
                elif required_for_local_s3 or (
                    endpoint_key == "LANGFUSE_S3_BATCH_EXPORT_ENDPOINT" and batch_export_enabled
                ):
                    errors.append(
                        f"{service_name}.{endpoint_key} must target http://minio:9000 "
                        "when the local-s3 Compose profile is enabled"
                    )
            if bool(access_val) != bool(secret_val):
                errors.append(
                    f"{service_name}.{access_key} and {secret_key} must both be set "
                    "for static credentials or both be blank for IAM role auth"
                )
            else:
                if access_val and _is_placeholder(access_val):
                    errors.append(
                        f"{service_name}.{access_key} must not use a placeholder value"
                    )
                if secret_val and _is_placeholder(secret_val):
                    errors.append(
                        f"{service_name}.{secret_key} must not use a placeholder value"
                    )

    errors.extend(validate_benchmark_worker_parity(config))

    return errors


def validate_frontend_build_metadata(metadata: Any) -> list[str]:
    """Validate immutable metadata emitted alongside the compiled frontend."""
    if not isinstance(metadata, dict):
        return ["frontend build metadata must be a JSON object"]
    errors: list[str] = []
    if metadata.get("schema_version") != 1:
        errors.append("frontend build metadata schema_version must be 1")
    if metadata.get("vite_dev_mode") is not False:
        errors.append("frontend image must be compiled with vite_dev_mode=false")
    git_sha = metadata.get("git_sha")
    if not isinstance(git_sha, str) or not git_sha.strip() or git_sha == "unknown":
        errors.append("frontend build metadata git_sha must identify the compiled source")
    return errors


def inspect_frontend_build_metadata(image: str) -> dict[str, Any]:
    """Pull the selected image and read its immutable served build metadata."""
    pull = subprocess.run(
        ["docker", "pull", image],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if pull.returncode:
        detail = pull.stderr.strip() or pull.stdout.strip()
        raise RuntimeError(f"could not pull frontend image {image}: {detail}")
    result = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network=none",
            "--entrypoint",
            "cat",
            image,
            FRONTEND_BUILD_METADATA_PATH,
        ],
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"could not read frontend build metadata from {image}: {detail}")
    try:
        metadata = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"frontend build metadata is not valid JSON: {exc}") from exc
    if not isinstance(metadata, dict):
        raise RuntimeError("frontend build metadata must be a JSON object")
    return metadata


def render_config(env_file: Path, compose_file: Path = PRODUCTION_COMPOSE) -> dict[str, Any]:
    command = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(compose_file),
        "config",
        "--format",
        "json",
    ]
    result = subprocess.run(
        command,
        cwd=REPO_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip()
        raise RuntimeError(f"docker compose config failed: {detail}")
    return json.loads(result.stdout)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--compose-file", type=Path, default=PRODUCTION_COMPOSE)
    parser.add_argument(
        "--config-json",
        type=Path,
        help="Validate already-rendered JSON (test/diagnostic use only).",
    )
    parser.add_argument(
        "--frontend-build-metadata-json",
        type=Path,
        help="Read frontend build metadata from a file instead of the selected image (tests only).",
    )
    args = parser.parse_args()
    if args.frontend_build_metadata_json and not args.config_json:
        parser.error("--frontend-build-metadata-json requires --config-json")

    try:
        config = (
            json.loads(args.config_json.read_text(encoding="utf-8"))
            if args.config_json
            else render_config(
                args.env_file.expanduser().resolve(),
                args.compose_file.expanduser().resolve(),
            )
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"PRODUCTION PREFLIGHT FAILED: {exc}", file=sys.stderr)
        return 1

    # Keep operator-tunable Sentry limits overrideable at launch. The contract
    # suite opts into default enforcement separately so documented defaults
    # cannot drift without turning those operational knobs into fixed policy.
    errors = validate_config(config)
    resolved_env_file = args.env_file.expanduser().resolve()
    resolved_compose_file = args.compose_file.expanduser().resolve()
    if resolved_env_file.is_file():
        errors.extend(
            validate_env_file_forwarding(
                resolved_env_file,
                config,
                compose_file=resolved_compose_file,
            )
        )
    if errors:
        print("PRODUCTION PREFLIGHT FAILED:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    try:
        frontend_image = str(config["services"]["frontend"]["image"])
        frontend_metadata = (
            json.loads(args.frontend_build_metadata_json.read_text(encoding="utf-8"))
            if args.frontend_build_metadata_json
            else inspect_frontend_build_metadata(frontend_image)
        )
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"PRODUCTION PREFLIGHT FAILED: {exc}", file=sys.stderr)
        return 1

    errors = validate_frontend_build_metadata(frontend_metadata)
    if errors:
        print("PRODUCTION PREFLIGHT FAILED:", file=sys.stderr)
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        return 1

    print(
        "PRODUCTION PREFLIGHT PASSED: rendered Compose and frontend build metadata are fail-closed"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
