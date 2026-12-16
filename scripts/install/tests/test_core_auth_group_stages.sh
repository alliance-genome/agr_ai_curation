#!/usr/bin/env bash
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
core_config_script="${repo_root}/scripts/install/02_core_config.sh"
auth_setup_script="${repo_root}/scripts/install/03_auth_setup.sh"
group_setup_script="${repo_root}/scripts/install/04_group_setup.sh"
orchestrator_script="${repo_root}/scripts/install/install.sh"
provider_boundary_contract="${repo_root}/scripts/testing/fixtures/agent_studio_provider_boundary_env.txt"
# shellcheck source=scripts/install/lib/common.sh
source "${repo_root}/scripts/install/lib/common.sh"

export NO_COLOR=1

assert_contains() {
  local needle="$1"
  local file_path="$2"
  if ! grep -q "$needle" "$file_path"; then
    echo "Expected to find '$needle' in $file_path" >&2
    cat "$file_path" >&2
    exit 1
  fi
}

assert_not_contains() {
  local needle="$1"
  local file_path="$2"
  if grep -q "$needle" "$file_path"; then
    echo "Did not expect to find '$needle' in $file_path" >&2
    cat "$file_path" >&2
    exit 1
  fi
}

assert_regex() {
  local regex="$1"
  local file_path="$2"
  if ! grep -Eq "$regex" "$file_path"; then
    echo "Expected regex '$regex' in $file_path" >&2
    cat "$file_path" >&2
    exit 1
  fi
}

assert_glob_exists() {
  local glob_pattern="$1"
  if ! compgen -G "$glob_pattern" >/dev/null; then
    echo "Expected at least one file matching: $glob_pattern" >&2
    exit 1
  fi
}

assert_not_exists() {
  local path="$1"
  if [[ -e "$path" ]]; then
    echo "Did not expect path to exist: $path" >&2
    exit 1
  fi
}

assert_provider_boundary_contract() {
  local env_file="$1"

  while IFS='|' read -r category key default services; do
    if [[ -z "${category}" || "${category}" == \#* ]]; then
      continue
    fi
    if ! grep -Fqx "${key}=${default}" "${env_file}"; then
      echo "Generated provider-boundary env drift (${category}): expected ${key}=${default}" >&2
      exit 1
    fi
  done <"${provider_boundary_contract}"
}

run_core_config() {
  local home_dir="$1"
  local input_text="$2"

  printf '\n%s' "$input_text" | HOME="$home_dir" bash "$core_config_script"
}

run_core_config_with_profile_choice() {
  local home_dir="$1"
  local profile_choice="$2"
  local input_text="$3"

  printf '%s\n%s' "$profile_choice" "$input_text" | HOME="$home_dir" bash "$core_config_script"
}

run_core_config_with_profile_override() {
  local home_dir="$1"
  local package_profile="$2"
  local input_text="$3"

  printf '%s' "$input_text" | HOME="$home_dir" INSTALL_PACKAGE_PROFILE="$package_profile" bash "$core_config_script"
}

run_core_config_with_profile_choice_expect_fail() {
  local home_dir="$1"
  local profile_choice="$2"
  local input_text="$3"
  local output_path="$4"
  local rc=0

  set +e
  printf '%s\n%s' "$profile_choice" "$input_text" \
    | HOME="$home_dir" bash "$core_config_script" >"$output_path" 2>&1
  rc=$?
  set -e

  if [[ "$rc" -eq 0 ]]; then
    echo "Expected core config to refuse customized runtime overrides" >&2
    cat "$output_path" >&2
    exit 1
  fi
}

run_auth_setup() {
  local home_dir="$1"
  local input_text="$2"

  HOME="$home_dir" bash "$auth_setup_script" <<<"$input_text"
}

run_group_setup() {
  local home_dir="$1"
  local groups_output_path="$2"
  local input_text="$3"

  HOME="$home_dir" INSTALL_GROUPS_OUTPUT_PATH="$groups_output_path" bash "$group_setup_script" <<<"$input_text"
}

run_group_setup_expect_fail() {
  local home_dir="$1"
  local groups_output_path="$2"
  local input_text="$3"
  local output_path="$4"
  local rc=0

  set +e
  HOME="$home_dir" INSTALL_GROUPS_OUTPUT_PATH="$groups_output_path" bash "$group_setup_script" <<<"$input_text" >"$output_path" 2>&1
  rc=$?
  set -e

  if [[ "$rc" -eq 0 ]]; then
    echo "Expected group setup to fail but it succeeded" >&2
    cat "$output_path" >&2
    exit 1
  fi
}

make_stub_tools() {
  local stub_dir="$1"

  # This stub intentionally stays minimal because these tests only exercise the main stack paths.
  cat >"${stub_dir}/docker" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

state_dir="${INSTALL_TEST_STATE_DIR:?}"

if [[ " $* " == *" compose "* && " $* " == *" up "* && " $* " == *" -d "* ]]; then
  touch "${state_dir}/main_up"
  exit 0
fi

if [[ " $* " == *" compose "* && " $* " == *" config "* && " $* " == *" --services "* ]]; then
  printf '%s\n' backend frontend
  exit 0
fi

if [[ " $* " == *" compose "* && " $* " == *" config "* && " $* " == *" --format json "* ]]; then
  if [[ " $* " != *" --env-file ${HOME}/.agr_ai_curation/.env "* ]]; then
    echo "production config did not use the generated environment file: $*" >&2
    exit 2
  fi
  compose_path=""
  args=("$@")
  for ((i = 0; i < ${#args[@]}; i++)); do
    if [[ "${args[$i]}" == "-f" && $((i + 1)) -lt ${#args[@]} ]]; then
      compose_path="${args[$((i + 1))]}"
      break
    fi
  done
  python3 - "$compose_path" <<'PY'
import json, re, sys
from pathlib import Path

def _service_env_defaults(compose_file: str, target_service: str) -> dict[str, str]:
    if not compose_file or not Path(compose_file).is_file():
        return {}
    keys: dict[str, str] = {}
    in_services = False
    in_target = False
    in_env = False
    env_indent = None
    for raw in Path(compose_file).read_text(encoding="utf-8").splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        stripped = raw.strip()
        if indent == 0:
            in_services = stripped == "services:"
            in_target = False
            in_env = False
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":"):
            in_target = stripped[:-1] == target_service
            in_env = False
            env_indent = None
            continue
        if not in_target:
            continue
        if indent == 4 and stripped.endswith(":"):
            in_env = stripped == "environment:"
            env_indent = None
            continue
        if in_env:
            if env_indent is None:
                env_indent = indent
            if indent < env_indent:
                in_env = False
                continue
            m = re.match(r"^(?:-\s+)?([A-Z][A-Z0-9_]+)\s*[:=]", stripped)
            if m:
                keys[m.group(1)] = ""
    return keys

compose_file = sys.argv[1]
backend_env = _service_env_defaults(compose_file, "backend")
backend_env.update({
    "AGR_PACKAGE_ENV_BOOTSTRAP_MODE": "prebuilt",
    "AUTH_PROVIDER": "oidc",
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
    "WEAVIATE_EXPECTED_VERSION": "1.31.18",
})
trace_env = _service_env_defaults(compose_file, "trace_review_backend")
trace_env.update({"DEV_MODE": "false", "SECURE_COOKIES": "true"})

payload = {
    "services": {
        "backend": {"image": "example/backend:sha-abcdef1", "environment": backend_env},
        "frontend": {"image": "example/frontend:sha-abcdef1"},
        "trace_review_backend": {"image": "example/trace-review:sha-abcdef1", "environment": trace_env},
        "weaviate": {
            "image": "example/weaviate:1.31.18@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "environment": {
                "AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED": "false",
                "AUTHENTICATION_APIKEY_ENABLED": "true",
                "AUTHENTICATION_APIKEY_ALLOWED_KEYS": "test-key",
                "AUTHENTICATION_APIKEY_USERS": "curation-backend",
                "AUTHORIZATION_ADMINLIST_USERS": "curation-backend",
            },
        },
        "postgres": {"image": "example/postgres:16.16@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "redis": {"image": "example/redis:7.4.12-alpine@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "clickhouse": {"image": "example/clickhouse@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "minio": {
            "image": "example/minio@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "environment": {"RUSTFS_ACCESS_KEY": "minio", "RUSTFS_SECRET_KEY": "test-minio-secret"},
        },
        "loki": {"image": "example/loki@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "promtail": {"image": "example/promtail@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"},
        "langfuse": {
            "image": "example/langfuse@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "environment": {
                "LANGFUSE_S3_EVENT_UPLOAD_BUCKET": "langfuse",
                "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT": "http://minio:9000",
                "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID": "minio",
                "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": "test-minio-secret",
                "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE": "true",
                "LANGFUSE_S3_MEDIA_UPLOAD_BUCKET": "langfuse",
                "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "http://minio:9000",
                "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID": "minio",
                "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": "test-minio-secret",
                "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE": "true",
            },
        },
        "langfuse-worker": {
            "image": "example/langfuse-worker@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "environment": {
                "LANGFUSE_S3_EVENT_UPLOAD_BUCKET": "langfuse",
                "LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT": "http://minio:9000",
                "LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID": "minio",
                "LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY": "test-minio-secret",
                "LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE": "true",
                "LANGFUSE_S3_MEDIA_UPLOAD_BUCKET": "langfuse",
                "LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT": "http://minio:9000",
                "LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID": "minio",
                "LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY": "test-minio-secret",
                "LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE": "true",
            },
        },
    }
}
print(json.dumps(payload))
PY
  exit 0
fi

if [[ "${1:-}" == "pull" ]]; then
  exit 0
fi

if [[ "${1:-}" == "run" && " $* " == *" /usr/share/nginx/html/build-metadata.json "* ]]; then
  printf '%s\n' '{"schema_version":1,"vite_dev_mode":false,"git_sha":"abcdef1"}'
  exit 0
fi

if [[ " $* " == *" compose "* && " $* " == *" ps "* && " $* " == *" -q "* ]]; then
  service="${*: -1}"
  printf 'cid-%s\n' "$service"
  exit 0
fi

if [[ "${1:-}" == "inspect" && "${2:-}" == "-f" ]]; then
  printf '%s\n' "healthy"
  exit 0
fi

echo "unexpected docker args: $*" >&2
exit 2
EOF

  cat >"${stub_dir}/curl" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail

url="${@: -1}"
case "$url" in
  http://localhost:3002|http://localhost:8000/health)
    exit 0
    ;;
esac

echo "unexpected curl url: $url" >&2
exit 22
EOF

  chmod +x "${stub_dir}/docker" "${stub_dir}/curl"
}

test_core_config_generates_env_and_backups() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local env_file="${temp_home}/.agr_ai_curation/.env"
  local package_profile_state="${temp_home}/.agr_ai_curation/.install_package_profile.env"
  local runtime_config_dir="${temp_home}/.agr_ai_curation/runtime/config"
  local runtime_packages_dir="${temp_home}/.agr_ai_curation/runtime/packages"
  local runtime_state_dir="${temp_home}/.agr_ai_curation/runtime/state"
  local pdf_storage_dir="${temp_home}/.agr_ai_curation/data/pdf_storage"
  local file_outputs_dir="${temp_home}/.agr_ai_curation/data/file_outputs"
  local weaviate_data_dir="${temp_home}/.agr_ai_curation/data/weaviate"
  local weaviate_backup_dir="${temp_home}/.agr_ai_curation/data/weaviate_backups"
  local expected_image_tag
  expected_image_tag="$(resolve_checkout_image_tag "$repo_root")"

  run_core_config "$temp_home" $'sk-openai-first\n\n\n\n\n\n'

  [[ -f "$env_file" ]] || {
    echo "Expected env file not found: $env_file" >&2
    exit 1
  }

  assert_contains '^OPENAI_API_KEY=sk-openai-first$' "$env_file"
  assert_contains '^OPENROUTER_API_KEY=$' "$env_file"
  assert_contains '^GROQ_API_KEY=$' "$env_file"
  assert_contains '^GEMINI_API_KEY=$' "$env_file"
  assert_not_contains '^ANTHROPIC_API_KEY=' "$env_file"
  assert_not_contains '^PROMPT_EXPLORER_MODEL_ID=' "$env_file"
  assert_contains '^RERANK_PROVIDER=bedrock_cohere$' "$env_file"
  assert_contains '^BEDROCK_RERANK_MODEL_ARN=arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0$' "$env_file"
  assert_contains '^RERANKER_URL=http://reranker-transformers:8080$' "$env_file"
  assert_regex '^NEXTAUTH_SECRET=[0-9a-f]{64}$' "$env_file"
  assert_regex '^SALT=[0-9a-f]{64}$' "$env_file"
  assert_regex '^ENCRYPTION_KEY=[0-9a-f]{64}$' "$env_file"
  assert_regex '^LANGFUSE_LOCAL_NEXTAUTH_SECRET=[0-9a-f]{64}$' "$env_file"
  assert_regex '^LANGFUSE_LOCAL_SALT=[0-9a-f]{64}$' "$env_file"
  assert_regex '^LANGFUSE_LOCAL_ENCRYPTION_KEY=[0-9a-f]{64}$' "$env_file"
  assert_regex '^LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-[0-9a-f]{32}$' "$env_file"
  assert_regex '^LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-[0-9a-f]{32}$' "$env_file"
  assert_regex '^LANGFUSE_LOCAL_PUBLIC_KEY=pk-lf-[0-9a-f]{32}$' "$env_file"
  assert_regex '^LANGFUSE_LOCAL_SECRET_KEY=sk-lf-[0-9a-f]{32}$' "$env_file"
  assert_regex '^TRACE_REVIEW_INTERNAL_API_TOKEN=[0-9a-f]{64}$' "$env_file"
  assert_contains '^LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}$' "$env_file"
  assert_contains '^LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}$' "$env_file"
  assert_contains '^LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=${MINIO_ROOT_PASSWORD}$' "$env_file"
  assert_contains '^LLM_PROVIDER_STRICT_MODE=false$' "$env_file"
  assert_contains '^LANGFUSE_LOCAL_DATABASE_URL=postgresql://postgres:${POSTGRES_PASSWORD}@postgres:5432/postgres$' "$env_file"
  assert_contains "^BACKEND_IMAGE_TAG=${expected_image_tag}$" "$env_file"
  assert_contains "^FRONTEND_IMAGE_TAG=${expected_image_tag}$" "$env_file"
  assert_contains "^TRACE_REVIEW_BACKEND_IMAGE_TAG=${expected_image_tag}$" "$env_file"
  assert_contains "^AGR_RUNTIME_CONFIG_HOST_DIR=${runtime_config_dir}$" "$env_file"
  assert_not_contains '^AGR_REPO_CONFIG_HOST_DIR=' "$env_file"
  assert_contains "^AGR_RUNTIME_PACKAGES_HOST_DIR=${runtime_packages_dir}$" "$env_file"
  assert_contains "^AGR_RUNTIME_STATE_HOST_DIR=${runtime_state_dir}$" "$env_file"
  assert_contains "^PDF_STORAGE_HOST_DIR=${pdf_storage_dir}$" "$env_file"
  assert_contains "^FILE_OUTPUT_STORAGE_HOST_DIR=${file_outputs_dir}$" "$env_file"
  assert_contains "^WEAVIATE_DATA_HOST_DIR=${weaviate_data_dir}$" "$env_file"
  assert_contains "^WEAVIATE_BACKUP_HOST_DIR=${weaviate_backup_dir}$" "$env_file"
  assert_provider_boundary_contract "$env_file"

  [[ -d "$runtime_config_dir" ]] || {
    echo "Expected runtime config dir at ${runtime_config_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$runtime_config_dir")" == "755" ]] || {
    echo "Expected runtime config dir to be readable by published containers" >&2
    exit 1
  }
  [[ -d "$runtime_packages_dir" ]] || {
    echo "Expected runtime packages dir at ${runtime_packages_dir}" >&2
    exit 1
  }
  [[ -d "$runtime_state_dir" ]] || {
    echo "Expected runtime state dir at ${runtime_state_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$runtime_state_dir")" == "777" ]] || {
    echo "Expected runtime state dir to be writable by published containers" >&2
    exit 1
  }
  [[ -d "$pdf_storage_dir" ]] || {
    echo "Expected PDF storage dir at ${pdf_storage_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$pdf_storage_dir")" == "777" ]] || {
    echo "Expected PDF storage dir to be writable by published containers" >&2
    exit 1
  }
  [[ -d "$file_outputs_dir" ]] || {
    echo "Expected file outputs dir at ${file_outputs_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$file_outputs_dir")" == "777" ]] || {
    echo "Expected file outputs dir to be writable by published containers" >&2
    exit 1
  }
  [[ -d "$weaviate_data_dir" ]] || {
    echo "Expected Weaviate data dir at ${weaviate_data_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$weaviate_data_dir")" == "777" ]] || {
    echo "Expected Weaviate data dir to be writable by published containers" >&2
    exit 1
  }
  [[ -d "$weaviate_backup_dir" ]] || {
    echo "Expected Weaviate backup dir at ${weaviate_backup_dir}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$weaviate_backup_dir")" == "777" ]] || {
    echo "Expected Weaviate backup dir to be writable by published containers" >&2
    exit 1
  }
  [[ -f "${runtime_config_dir}/connections.yaml" ]] || {
    echo "Expected seeded runtime config file at ${runtime_config_dir}/connections.yaml" >&2
    exit 1
  }
  [[ -f "${runtime_config_dir}/providers.yaml" ]] || {
    echo "Expected seeded runtime config file at ${runtime_config_dir}/providers.yaml" >&2
    exit 1
  }
  [[ -f "${runtime_config_dir}/overrides.yaml" ]] || {
    echo "Expected seeded package selection file at ${runtime_config_dir}/overrides.yaml" >&2
    exit 1
  }
  cmp \
    "${repo_root}/packages/core/config/runtime_overrides.yaml" \
    "${runtime_config_dir}/overrides.yaml"
  assert_not_contains 'agr.alliance' "${runtime_config_dir}/overrides.yaml"
  [[ "$(stat -c '%a' "${runtime_config_dir}/providers.yaml")" == "644" ]] || {
    echo "Expected seeded runtime config file to be readable by published containers" >&2
    exit 1
  }
  [[ -f "${runtime_packages_dir}/core/package.yaml" ]] || {
    echo "Expected seeded core package manifest at ${runtime_packages_dir}/core/package.yaml" >&2
    exit 1
  }
  cmp "${repo_root}/packages/core/package.yaml" "${runtime_packages_dir}/core/package.yaml"
  assert_not_exists "${runtime_packages_dir}/alliance"
  assert_contains '^INSTALL_PACKAGE_PROFILE=core-only$' "$package_profile_state"
  assert_contains '^INSTALL_PACKAGE_IDS=agr.core$' "$package_profile_state"

  local init_public_key
  local public_key
  init_public_key="$(grep '^LANGFUSE_INIT_PROJECT_PUBLIC_KEY=' "$env_file" | cut -d= -f2-)"
  public_key="$(grep '^LANGFUSE_PUBLIC_KEY=' "$env_file" | cut -d= -f2-)"
  if [[ "$init_public_key" != "$public_key" ]]; then
    echo "LANGFUSE_PUBLIC_KEY should match init public key" >&2
    exit 1
  fi

  run_core_config "$temp_home" $'sk-openai-second\n\n\n\n\n\n'

  assert_contains '^OPENAI_API_KEY=sk-openai-second$' "$env_file"
  assert_glob_exists "${env_file}.bak.*"
}

test_core_config_honors_local_transformers_override() {
  local temp_home
  local output_path
  local compose_handoff_output
  temp_home="$(mktemp -d)"
  output_path="$(mktemp)"
  compose_handoff_output="$(mktemp)"
  trap 'rm -rf "$temp_home" "$output_path" "$compose_handoff_output"' RETURN

  printf '\nsk-openai-local\n\n\n\n' | \
    HOME="$temp_home" \
    RERANK_PROVIDER="local_transformers" \
    RERANKER_URL="http://custom-reranker:9090" \
    bash "$core_config_script" >"$output_path" 2>&1

  local env_file="${temp_home}/.agr_ai_curation/.env"
  assert_contains '^RERANK_PROVIDER=local_transformers$' "$env_file"
  assert_contains '^RERANKER_URL=http://custom-reranker:9090$' "$env_file"
  assert_contains '^COMPOSE_PROFILES=local-s3$' "$env_file"
  assert_contains '^BEDROCK_RERANK_MODEL_ARN=arn:aws:bedrock:us-east-1::foundation-model/cohere.rerank-v3-5:0$' "$env_file"
  assert_contains 'memory-intensive local model' "$output_path"

  # Bundled local_transformers URL enables both local-s3 and local-reranker profiles.
  local bundled_home
  bundled_home="$(mktemp -d)"
  printf '\nsk-openai-local\n\n\n\n' | \
    HOME="$bundled_home" \
    RERANK_PROVIDER="local_transformers" \
    RERANKER_URL="http://reranker-transformers:8080" \
    bash "$core_config_script" >/dev/null 2>&1
  assert_contains '^COMPOSE_PROFILES=local-s3,local-reranker$' "${bundled_home}/.agr_ai_curation/.env"
  rm -rf "$bundled_home"

  python3 - "$repo_root" "$env_file" >"$compose_handoff_output" <<'PY'
from pathlib import Path
import re
import sys

import yaml


repo_root = Path(sys.argv[1])
env_path = Path(sys.argv[2])

env_values = {}
for raw_line in env_path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#") or "=" not in line:
        continue
    key, value = line.split("=", 1)
    env_values[key] = value

compose = yaml.safe_load((repo_root / "docker-compose.production.yml").read_text(encoding="utf-8"))
backend_env = compose["services"]["backend"]["environment"]
reranker_expr = backend_env["RERANKER_URL"]
match = re.fullmatch(r"\$\{([^:}]+):-([^}]*)\}", reranker_expr)
if match is None:
    raise AssertionError(f"Unexpected compose interpolation: {reranker_expr}")

env_key, fallback_value = match.groups()
resolved_value = env_values.get(env_key, fallback_value)
print(f"compose_expr={reranker_expr}")
print(f"env_value={env_values['RERANKER_URL']}")
print(f"resolved_backend_value={resolved_value}")
PY

  assert_contains '^compose_expr=\${RERANKER_URL:-http://reranker-transformers:8080}$' "$compose_handoff_output"
  assert_contains '^env_value=http://custom-reranker:9090$' "$compose_handoff_output"
  assert_contains '^resolved_backend_value=http://custom-reranker:9090$' "$compose_handoff_output"
}

test_core_config_seeds_alliance_profile_when_selected() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local runtime_packages_dir="${temp_home}/.agr_ai_curation/runtime/packages"
  local runtime_config_dir="${temp_home}/.agr_ai_curation/runtime/config"
  local package_profile_state="${temp_home}/.agr_ai_curation/.install_package_profile.env"

  run_core_config_with_profile_choice "$temp_home" "2" $'sk-openai-alliance\n\n\n\n\n\n'

  [[ -f "${runtime_packages_dir}/core/package.yaml" ]] || {
    echo "Expected core package manifest for core + alliance profile" >&2
    exit 1
  }
  [[ -f "${runtime_packages_dir}/alliance/package.yaml" ]] || {
    echo "Expected alliance package manifest for core + alliance profile" >&2
    exit 1
  }
  cmp "${repo_root}/packages/alliance/package.yaml" "${runtime_packages_dir}/alliance/package.yaml"
  cmp \
    "${repo_root}/packages/alliance/config/runtime_overrides.yaml" \
    "${runtime_config_dir}/overrides.yaml"
  assert_contains 'export_kind: agent_studio_prompt' "${runtime_config_dir}/overrides.yaml"
  assert_contains 'package_id: agr.alliance' "${runtime_config_dir}/overrides.yaml"
  assert_contains '^INSTALL_PACKAGE_PROFILE=core-plus-alliance$' "$package_profile_state"
  assert_contains '^INSTALL_PACKAGE_IDS=agr.core,agr.alliance$' "$package_profile_state"
}

test_core_config_preserves_custom_runtime_overrides_on_profile_change() {
  local temp_home
  local output_path
  local runtime_config_dir
  local runtime_packages_dir
  local overrides_path
  local expected_path
  temp_home="$(mktemp -d)"
  output_path="$(mktemp)"
  expected_path="$(mktemp)"
  trap 'rm -rf "$temp_home" "$output_path" "$expected_path"' RETURN

  runtime_config_dir="${temp_home}/.agr_ai_curation/runtime/config"
  runtime_packages_dir="${temp_home}/.agr_ai_curation/runtime/packages"
  overrides_path="${runtime_config_dir}/overrides.yaml"
  run_core_config "$temp_home" $'sk-openai-initial\n\n\n\n\n\n'
  cat >"$overrides_path" <<'EOF'
overrides_api_version: 1.0.0
disabled_packages: [org.operator.disabled]
EOF
  cp "$overrides_path" "$expected_path"

  run_core_config_with_profile_choice_expect_fail \
    "$temp_home" \
    "2" \
    $'sk-openai-updated\n\n\n\n\n\n' \
    "$output_path"

  cmp "$expected_path" "$overrides_path"
  assert_contains 'Refusing to overwrite customized runtime overrides' "$output_path"
  assert_not_exists "${runtime_packages_dir}/alliance"
}

test_auth_setup_dev_and_oidc() {
  local temp_home_dev
  local temp_home_oidc=""
  temp_home_dev="$(mktemp -d)"
  trap 'rm -rf "$temp_home_dev" "$temp_home_oidc"' RETURN

  run_core_config "$temp_home_dev" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home_dev" $'1\n'

  local env_dev="${temp_home_dev}/.agr_ai_curation/.env"
  local state_dev="${temp_home_dev}/.agr_ai_curation/.install_auth.env"

  assert_contains '^DEV_MODE=true$' "$env_dev"
  assert_contains '^AUTH_PROVIDER=dev$' "$env_dev"
  assert_contains '^OIDC_GROUP_CLAIM=groups$' "$env_dev"
  assert_contains '^INSTALL_AUTH_TYPE=dev$' "$state_dev"
  assert_contains '^INSTALL_GROUP_CLAIM=groups$' "$state_dev"

  temp_home_oidc="$(mktemp -d)"

  run_core_config "$temp_home_oidc" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home_oidc" $'2\nhttps://issuer.example.org/realms/alliance\nalliance-web\nsecret-value\nhttps://app.example.org/auth/callback\nrealm_access.roles\n'

  local env_oidc="${temp_home_oidc}/.agr_ai_curation/.env"
  local state_oidc="${temp_home_oidc}/.agr_ai_curation/.install_auth.env"

  assert_contains '^DEV_MODE=false$' "$env_oidc"
  assert_contains '^AUTH_PROVIDER=oidc$' "$env_oidc"
  assert_contains '^OIDC_ISSUER_URL=https://issuer.example.org/realms/alliance$' "$env_oidc"
  assert_contains '^OIDC_CLIENT_ID=alliance-web$' "$env_oidc"
  assert_contains '^OIDC_CLIENT_SECRET=secret-value$' "$env_oidc"
  assert_contains '^OIDC_REDIRECT_URI=https://app.example.org/auth/callback$' "$env_oidc"
  assert_contains '^OIDC_GROUP_CLAIM=realm_access.roles$' "$env_oidc"
  assert_contains '^INSTALL_AUTH_TYPE=oidc$' "$state_oidc"
  assert_contains '^INSTALL_GROUP_CLAIM=realm_access.roles$' "$state_oidc"
}

test_group_setup_defaults_to_runtime_config_path() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local default_groups_path="${temp_home}/.agr_ai_curation/runtime/config/groups.yaml"

  run_core_config "$temp_home" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home" $'1\n'
  HOME="$temp_home" bash "$group_setup_script" <<< $'2\nFB\n'

  [[ -f "$default_groups_path" ]] || {
    echo "Expected default runtime groups file at ${default_groups_path}" >&2
    exit 1
  }
  [[ "$(stat -c '%a' "$default_groups_path")" == "644" ]] || {
    echo "Expected default runtime groups file to be readable by published containers" >&2
    exit 1
  }
  assert_contains '^  FB:$' "$default_groups_path"
}

test_group_setup_modes_and_backup() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local groups_output_path="${temp_home}/generated-groups.yaml"

  run_core_config "$temp_home" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home" $'1\n'
  run_group_setup "$temp_home" "$groups_output_path" $'1\n'

  assert_contains '^  type: "dev"$' "$groups_output_path"
  assert_contains '^  group_claim: "groups"$' "$groups_output_path"
  assert_contains '^  FB:$' "$groups_output_path"
  assert_contains '^  HGNC:$' "$groups_output_path"

  run_group_setup "$temp_home" "$groups_output_path" $'2\nFB\n'

  assert_glob_exists "${groups_output_path}.bak.*"
  assert_contains '^  FB:$' "$groups_output_path"
  assert_not_contains '^  WB:$' "$groups_output_path"
  [[ "$(stat -c '%a' "$groups_output_path")" == "644" ]] || {
    echo "Expected generated group config to be readable by published containers" >&2
    exit 1
  }

  run_auth_setup "$temp_home" $'2\nhttps://issuer.example.org\nclient-id\nclient-secret\nhttps://app.example.org/auth/callback\nrealm_access.roles\n'
  run_group_setup "$temp_home" "$groups_output_path" $'3\nMYORG\nMy Organization\nCustom deployment group\nHomo sapiens\nNCBITaxon:9606\nmyorg-curators,myorg-admins\n'

  assert_contains '^  type: "oidc"$' "$groups_output_path"
  assert_contains '^  group_claim: "realm_access.roles"$' "$groups_output_path"
  assert_contains '^  MYORG:$' "$groups_output_path"
  assert_contains '      - "myorg-curators"' "$groups_output_path"
  assert_contains '      - "myorg-admins"' "$groups_output_path"
}

test_group_setup_mode_one_handles_slash_group_claim() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local groups_output_path="${temp_home}/groups-with-slash-claim.yaml"

  run_core_config "$temp_home" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home" $'2\nhttps://issuer.example.org\nclient-id\nclient-secret\nhttps://app.example.org/auth/callback\nrealm_access/roles\n'
  run_group_setup "$temp_home" "$groups_output_path" $'1\n'

  assert_contains '^  group_claim: "realm_access/roles"$' "$groups_output_path"
}

test_group_setup_rejects_invalid_custom_group_id() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local groups_output_path="${temp_home}/groups-invalid-custom-id.yaml"
  local output_path="${temp_home}/group-setup-invalid.log"

  run_core_config "$temp_home" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home" $'1\n'
  run_group_setup_expect_fail "$temp_home" "$groups_output_path" $'3\nMY:ORG\nName\nDescription\nHomo sapiens\nNCBITaxon:9606\ngroup-one\n' "$output_path"

  assert_contains 'Group ID must match \[A-Za-z0-9_]\+' "$output_path"
}

test_group_setup_escapes_yaml_double_quotes() {
  local temp_home
  temp_home="$(mktemp -d)"
  trap 'rm -rf "$temp_home"' RETURN

  local groups_output_path="${temp_home}/groups-escaped-values.yaml"

  run_core_config "$temp_home" $'sk-openai\n\n\n\n\n\n'
  run_auth_setup "$temp_home" $'2\nhttps://issuer.example.org\nclient-id\nclient-secret\nhttps://app.example.org/auth/callback\nrealm_access.roles\n'
  run_group_setup "$temp_home" "$groups_output_path" $'3\nMYORG\nMy "Org"\nDesc with "quotes"\nHomo "sapiens"\nNCBITaxon:9606\ngroup "one",group-two\n'

  assert_contains '    name: "My \\"Org\\""' "$groups_output_path"
  assert_contains '    description: "Desc with \\"quotes\\""' "$groups_output_path"
  assert_contains '    species: "Homo \\"sapiens\\""' "$groups_output_path"
  assert_contains '      - "group \\"one\\""' "$groups_output_path"
}

test_orchestrator_skip_flags() {
  local temp_home
  local stub_dir
  local state_dir
  local output_path
  temp_home="$(mktemp -d)"
  stub_dir="$(mktemp -d)"
  state_dir="$(mktemp -d)"
  output_path="$(mktemp)"
  trap 'rm -rf "$temp_home" "$stub_dir" "$state_dir" "$output_path"' RETURN

  local groups_output_path="${temp_home}/orchestrator-groups.yaml"
  make_stub_tools "$stub_dir"

  HOME="$temp_home" \
  PATH="${stub_dir}:${PATH}" \
  INSTALL_GROUPS_OUTPUT_PATH="$groups_output_path" \
  INSTALL_DOCKER_CMD="docker" \
  INSTALL_CURL_CMD="curl" \
  INSTALL_START_VERIFY_TIMEOUT_SECONDS="1" \
  INSTALL_START_VERIFY_POLL_INTERVAL_SECONDS="1" \
  INSTALL_TEST_STATE_DIR="$state_dir" \
  bash "$orchestrator_script" \
    --image-tag release-20260313 \
    --skip-preflight \
    --skip-group-setup \
    --skip-pdfx-setup >"$output_path" <<< $'\nsk-orchestrator\n\n\n\n\n\n1\n'

  local env_file="${temp_home}/.agr_ai_curation/.env"
  [[ -f "$env_file" ]] || {
    echo "Orchestrator did not create env file" >&2
    exit 1
  }

  if [[ -f "$groups_output_path" ]]; then
    echo "Orchestrator should skip group setup when --skip-group-setup is provided" >&2
    exit 1
  fi

  [[ -f "${state_dir}/main_up" ]] || {
    echo "Expected Stage 6 to start the main stack" >&2
    cat "$output_path" >&2
    exit 1
  }

  assert_contains '^BACKEND_IMAGE_TAG=release-20260313$' "$env_file"
  assert_contains '^FRONTEND_IMAGE_TAG=release-20260313$' "$env_file"
  assert_contains '^TRACE_REVIEW_BACKEND_IMAGE_TAG=release-20260313$' "$env_file"
  [[ -f "${temp_home}/.agr_ai_curation/runtime/packages/core/package.yaml" ]] || {
    echo "Expected orchestrator to seed the bundled core package" >&2
    exit 1
  }
  assert_not_exists "${temp_home}/.agr_ai_curation/runtime/packages/alliance"
  assert_contains 'Completed Stage 6 - Start and verify services' "$output_path"
}

test_orchestrator_can_add_alliance_later_with_package_profile_flag() {
  local temp_home
  local output_path
  temp_home="$(mktemp -d)"
  output_path="$(mktemp)"
  trap 'rm -rf "$temp_home" "$output_path"' RETURN

  local runtime_packages_dir="${temp_home}/.agr_ai_curation/runtime/packages"
  local package_profile_state="${temp_home}/.agr_ai_curation/.install_package_profile.env"

  run_core_config "$temp_home" $'sk-openai-initial\n\n\n\n\n\n'
  assert_not_exists "${runtime_packages_dir}/alliance"

  HOME="$temp_home" \
  bash "$orchestrator_script" \
    --from-stage 2 \
    --package-profile core-plus-alliance \
    --skip-auth-setup \
    --skip-group-setup \
    --skip-pdfx-setup \
    --skip-start-verify >"$output_path" <<< $'sk-openai-updated\n\n\n\n\n\n'

  [[ -f "${runtime_packages_dir}/alliance/package.yaml" ]] || {
    echo "Expected rerun installer path to add the alliance package" >&2
    cat "$output_path" >&2
    exit 1
  }
  assert_contains '^OPENAI_API_KEY=sk-openai-updated$' "${temp_home}/.agr_ai_curation/.env"
  assert_contains '^INSTALL_PACKAGE_PROFILE=core-plus-alliance$' "$package_profile_state"
  assert_contains '^INSTALL_PACKAGE_IDS=agr.core,agr.alliance$' "$package_profile_state"
  assert_contains 'Package profile override: core + alliance' "$output_path"
  assert_contains 'Completed Stage 2 - Core config' "$output_path"
}

test_core_config_generates_env_and_backups
test_core_config_honors_local_transformers_override
test_core_config_seeds_alliance_profile_when_selected
test_core_config_preserves_custom_runtime_overrides_on_profile_change
test_auth_setup_dev_and_oidc
test_group_setup_defaults_to_runtime_config_path
test_group_setup_modes_and_backup
test_group_setup_mode_one_handles_slash_group_claim
test_group_setup_rejects_invalid_custom_group_id
test_group_setup_escapes_yaml_double_quotes
test_orchestrator_skip_flags
test_orchestrator_can_add_alliance_later_with_package_profile_flag

echo "core/auth/group installer stage checks passed"
