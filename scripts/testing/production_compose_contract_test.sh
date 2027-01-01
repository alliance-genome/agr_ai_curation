#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/../.." && pwd)"
compose_file="${repo_root}/docker-compose.production.yml"
preflight="${script_dir}/production_compose_preflight.py"
fixture_dir="${script_dir}/fixtures"
provider_boundary_contract="${fixture_dir}/agent_studio_provider_boundary_env.txt"
review_limit_contract="${fixture_dir}/validation_review_env.txt"
fanout_contract="${fixture_dir}/extraction_fanout_env.txt"
model_retry_contract="${fixture_dir}/model_retry_env.txt"
temp_dir="$(mktemp -d)"
trap 'rm -rf "${temp_dir}"' EXIT

env_file="${temp_dir}/production.env"
default_env_file="${temp_dir}/production-defaults.env"
rendered_file="${temp_dir}/rendered.json"
default_rendered_file="${temp_dir}/rendered-defaults.json"
development_env_file="${temp_dir}/development.env"
development_rendered_file="${temp_dir}/development-rendered.json"
development_override_file="${temp_dir}/development-overrides.json"
frontend_build_metadata_file="${temp_dir}/frontend-build-metadata.json"
unsafe_frontend_build_metadata_file="${temp_dir}/unsafe-frontend-build-metadata.json"

write_test_env() {
  {
    printf '%s\n' \
      'BACKEND_IMAGE_TAG=v0.9.0' \
      'FRONTEND_IMAGE_TAG=v0.9.0' \
      'TRACE_REVIEW_BACKEND_IMAGE_TAG=v0.9.0' \
      'DATABASE_URL=postgresql://postgres@postgres:5432/ai_curation' \
      'LANGFUSE_LOCAL_DATABASE_URL=postgresql://postgres@postgres:5432/postgres' \
      'SALT=test-salt' \
      'ENCRYPTION_KEY=test-only' \
      'NEXTAUTH_SECRET=test-nextauth-secret' \
      'LANGFUSE_INIT_PROJECT_PUBLIC_KEY=pk-lf-test-public' \
      'LANGFUSE_INIT_PROJECT_SECRET_KEY=sk-lf-test-secret' \
      'LANGFUSE_S3_EVENT_UPLOAD_BUCKET=test-langfuse-s3-bucket' \
      'LANGFUSE_S3_MEDIA_UPLOAD_BUCKET=test-langfuse-s3-bucket' \
      'REDIS_AUTH=test-redis-auth' \
      'WEAVIATE_API_KEY=test-weaviate-key' \
      'SENTRY_AI_AGENTS_MONITORING_ENABLED=true' \
      'SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=true' \
      'SENTRY_OPENAI_INTEGRATION_ENABLED=true' \
      'AUTH_PROVIDER=oidc' \
      'AGR_PREBUILT_PACKAGE_ENVS_DIR=/srv/custom-package-envs' \
      'OIDC_ISSUER_URL=https://issuer.example.org' \
      'OIDC_CLIENT_ID=curation-production' \
      'OIDC_REDIRECT_URI=https://curation.example.org/auth/callback' \
      'VALIDATION_HISTORY_PAGE_SIZE=17' \
      'WORKSPACE_REVIEW_WORKER_ENABLED=false' \
      'WORKSPACE_REVIEW_CONCURRENCY=3' \
      'VALIDATION_REVIEW_QUICK_CHECK_PROVIDER=gemini' \
      'VALIDATION_REVIEW_QUICK_CHECK_MODE=shadow' \
      'VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS=12.5' \
      'VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES=0' \
      'VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS=200000' \
      'VALIDATION_PREFETCH_ENABLED=false' \
      'VALIDATION_FAST_PATH_MODE=shadow' \
      'VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED=false' \
      'VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED=false' \
      'VALIDATION_FAST_PATH_MAX_CANDIDATES=3' \
      'VALIDATION_FAST_PATH_MIN_WINNER_MATCH=0.92' \
      'VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN=0.45' \
      'VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH=0.25' \
      'VALIDATION_FAST_PATH_MIN_WINNER_CHOICE=0.88' \
      'VALIDATION_FAST_PATH_MAX_RISK=0.04' \
      'VALIDATION_FAST_PATH_MIN_CORROBORATION=0.88' \
      'VALIDATION_FAST_PATH_MIN_REASON_CHOICE=0.65' \
      'VALIDATION_FAST_PATH_TIMEOUT_SECONDS=14.5' \
      'VALIDATION_FAST_PATH_MAX_RETRIES=2' \
      'VALIDATION_FAST_PATH_MAX_CONCURRENCY=4' \
      'VALIDATION_FAST_PATH_MAX_INPUT_CHARS=18000' \
      'AGR_VOCABULARY_SUBSET_SCAN_LIMIT=250' \
      'MAX_PARALLEL_VALIDATORS=3' \
      'AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS=11000' \
      'STABLE_PROMPTS_LAYOUT_U_ENABLED=false' \
      'LANGFUSE_TIMEOUT=9' \
      'LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES=33554432' \
      'PRODUCTION_BACKEND_PIDS_LIMIT=300' \
      'PACKAGE_RUNNER_WORKER_COUNT=4' \
      'PACKAGE_RUNNER_TIMEOUT_SECONDS=180' \
      'PACKAGE_RUNNER_RESPONSE_MAX_BYTES=131072' \
      'BATCH_CANCEL_POLL_INTERVAL_SECONDS=0.5' \
      'BATCH_MAX_PARALLEL_PAPERS=2' \
      'FLOW_SELECTED_FIELDS_DIRECT_EXPORT=true' \
      'FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES=75' \
      'FLOW_PROJECTION_MAX_CANDIDATE_MATCHES=15' \
      'AGENT_STUDIO_OPENAI_MODEL=gpt-6.3-astra' \
      'AGENT_STUDIO_REASONING_EFFORT=high' \
      'SENTRY_CONTENT_REDACTION_ENABLED=true' \
      'PAPER_RUN_MAX_WALL_SECONDS=1800' \
      'PAPER_RUN_MAX_COST_USD=9.5' \
      'BUILDER_PATCH_MAX_UPDATES=75' \
      'AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH=2' \
      'AGR_ALLELE_QUERY_TIMEOUT_MS=20000' \
      'AGR_ALLELE_REFERENCE_DEFAULT_LIMIT=35' \
      'AGR_ALLELE_REFERENCE_MAX_LIMIT=150' \
      'AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES=5' \
      'AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS=1500' \
      'ALLELE_MAX_CITED_REFERENCES=12' \
      'MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS=0.5' \
      'MAIN_LOOP_LAG_WARN_MS=200.0' \
      'BATCH_STREAM_POLL_INTERVAL_SECONDS=2.5' \
      'WORKSPACE_CV_CACHE_TTL_SECONDS=30' 'WORKSPACE_CV_QUERY_TIMEOUT_SECONDS=6' \
      'WORKSPACE_TYPEAHEAD_ENABLED=false' 'WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS=2' \
      'WORKSPACE_TYPEAHEAD_MAX_RESULTS=12' 'WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS=4' 'WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY=6' \
      'WORKSPACE_TYPEAHEAD_VERIFY_CONCURRENCY=3' 'WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS=100' \
      'WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS=400' 'WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS=1200' \
      'WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS=2200' 'WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS=90' \
      'WORKSPACE_TYPEAHEAD_DB_POOL_SIZE=3' 'WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS=200' \
      'WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS=600' 'WORKSPACE_TYPEAHEAD_TOKEN_TTL_SECONDS=450' \
      'WORKSPACE_TYPEAHEAD_DEBOUNCE_MS=200' 'WORKSPACE_TYPEAHEAD_MAX_SYNONYMS=4' \
      'WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS=200' 'WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS=96' \
      'CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS=7.5' \
      'PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS=6000' \
      'PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS=17' \
      'PDF_JOB_RECOVERY_INTERVAL_SECONDS=75' \
      'PDF_JOB_RECOVERY_BATCH_SIZE=25' \
      'PDF_JOB_RECOVERY_TIMEOUT_SECONDS=15' \
      'WEAVIATE_CHUNK_FETCH_PAGE_SIZE=40' \
      'WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS=4' \
      'WEAVIATE_IMPORT_VERIFY_INTERVAL_SECONDS=0.5' \
      'DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES=750000' \
      'DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES=250000' \
      'DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES=3500000' \
      'DOCUMENT_FILE_DOWNLOAD_CONCURRENCY=7' \
      'DOCUMENT_FILE_LISTING_CHECK_LIMIT=9' \
      'DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES=64' \
      'EMBEDDING_MODEL=text-embedding-3-large' \
      'EMBEDDING_TOKEN_PREFLIGHT_ENABLED=false' \
      'EMBEDDING_MODEL_TOKEN_LIMIT=4096' \
      'EMBEDDING_TOKEN_SAFETY_MARGIN=256' \
      'CONTENT_PREVIEW_CHARS=1000' \
      'CHAT_TITLE_MAX_LENGTH=48' \
      'BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS=6' \
      'BEDROCK_RERANK_READ_TIMEOUT_SECONDS=12' \
      'BEDROCK_RERANK_MAX_ATTEMPTS=2' \
      'GEMINI_RERANK_MIN_RELEVANCE=0.25' \
      'GEMINI_RERANK_MAX_SOURCES=75' \
      'GEMINI_RERANK_TIMEOUT_SECONDS=15' \
      'GEMINI_RERANK_MAX_RETRIES=2' \
      'GEMINI_RERANK_EMPTY_PREVIEW_COUNT=5' \
      'GEMINI_RERANK_MAX_SECTION_TITLE_CHARS=160' \
      'WEAVIATE_SEARCH_INTENT_MAX_CHARS=600' \
      'FEEDBACK_TRACE_PREVIEW_CHARS=160' \
      'DOCUMENT_MAX_FILES_PER_PAPER=11' \
      'DOCUMENT_PAPER_MAX_TEXT_BYTES=1500000' \
      'DOCUMENT_FILE_MAX_PDF_BYTES=12000000' \
      'DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES=15000000' \
      'DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES=40000000' \
      'DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO=80' \
      'DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES=524288' \
      'DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES=1500' \
      'DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS=5000' \
      'DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS=120' \
      'DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS=45' \
      'DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW=150' \
      'DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS=25' \
      'FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY=2' \
      'DOCUMENT_SOURCE_IMPORT_CONCURRENCY=2' \
      'DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION=true' \
      'DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS=45' \
      'DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS=5400' \
      'DOCUMENT_SOURCE_DEAD_WAIT_POLLS=4' \
      'DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS=43200' \
      'DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS=7200' \
      'DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS=90' \
      'DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS=5' \
      'DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT=900' \
      'DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS=600' \
      'DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS=4' \
      'DOCUMENT_TABLE_HEADER_MAX_ROWS=3' \
      'DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION=0.75' \
      'VITE_BATCH_STREAM_RECONNECT_INITIAL_MS=1500' \
      'VITE_QUERY_STALE_TIME_MS=7500' \
      'AUTH_RETURN_PATH_COOKIE_MAX_CHARS=1536' \
      'VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS=24576' \
      'VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS=8123' \
      'VITE_BATCH_STREAM_RECONNECT_MAX_MS=45000' \
      'VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS=7' \
      'VITE_CHAT_STREAM_RECOVERY_DELAY_MS=2500' \
      'VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS=8000' \
      'VITE_PDF_PROGRESS_TIMEOUT_MS=7200000' \
      'VITE_PDF_PROGRESS_POLL_INTERVAL_MS=2000' \
      'VITE_BENCHMARK_PORTAL_URL=https://benchmark.example.org' \
      'VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS=20000' \
      'VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS=180000' \
      'VITE_SUPPLEMENT_RESUME_LEASE_MS=25000' \
      'AUTH_REFRESH_COOKIE_KEYS=primary-key,previous-key' \
      'AUTH_REFRESH_COOKIE_KEY=single-override-key' \
      'AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS=1209600' \
      'AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS=900' \
      'AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS=75' \
      'AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS=90' \
      'TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT=12' \
      'TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS=120' \
      'TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT=15' \
      'TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS=42.5' \
      'ABC_TOPIC_TAG_SUBMISSION_ENABLED=true' \
      'ABC_TOPIC_TAG_SUBMISSION_BASE_URL=https://literature.example.org' \
      'ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS=35' \
      'ABC_TOPIC_TAG_SOURCE_IDS_JSON={"WB": 242}' \
      'ADMIN_EMAILS=prod-file@example.org'
  } >"${env_file}"

  while IFS='|' read -r category key default services; do
    if [[ -z "${category}" || "${category}" == \#* ]]; then
      continue
    fi
    printf '%s=%s\n' "${key}" '987654321' >>"${env_file}"
  done <"${provider_boundary_contract}"
  while IFS='|' read -r key default override; do
    if [[ -z "${key}" || "${key}" == \#* ]]; then
      continue
    fi
    printf '%s=%s\n' "${key}" "${override}" >>"${env_file}"
  done <"${review_limit_contract}"
  while IFS='|' read -r key default override; do
    if [[ -z "${key}" || "${key}" == \#* ]]; then
      continue
    fi
    printf '%s=%s\n' "${key}" "${override}" >>"${env_file}"
    unset "${key}"
  done <"${fanout_contract}"
  while IFS='|' read -r key default override; do
    if [[ -z "${key}" || "${key}" == \#* ]]; then
      continue
    fi
    printf '%s=%s\n' "${key}" "${override}" >>"${env_file}"
    unset "${key}"
  done <"${model_retry_contract}"
}

render_with_override() {
  local override_file="$1"
  local output_file="$2"
  docker compose \
    --env-file "${env_file}" \
    -f "${compose_file}" \
    -f "${override_file}" \
    config --format json >"${output_file}"
}

assert_rejected_with() {
  local config_json="$1"
  local build_metadata_json="$2"
  shift 2
  local output="${temp_dir}/preflight.out"
  if "${preflight}" --env-file "${env_file}" --config-json "${config_json}" \
    --frontend-build-metadata-json "${build_metadata_json}" >"${output}" 2>&1; then
    echo "Expected production preflight to reject ${config_json}" >&2
    return 1
  fi
  local expected
  for expected in "$@"; do
    if ! grep -Fq -- "${expected}" "${output}"; then
      echo "Expected rejection containing '${expected}'" >&2
      sed -n '1,160p' "${output}" >&2
      return 1
    fi
  done
}

write_test_env
supplement_wait_settings=(
  DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS
  DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS
  DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS
  DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS
  DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS
  DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS
)
unset "${supplement_wait_settings[@]}"
unset MAX_PARALLEL_VALIDATORS ADMIN_EMAILS DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES
# The defaults render must omit these settings from both interpolation sources.
operational_settings='^(BEDROCK_RERANK_(CONNECT_TIMEOUT_SECONDS|READ_TIMEOUT_SECONDS|MAX_ATTEMPTS)|GEMINI_RERANK_(MIN_RELEVANCE|MAX_SOURCES|TIMEOUT_SECONDS|MAX_RETRIES|EMPTY_PREVIEW_COUNT|MAX_SECTION_TITLE_CHARS)|WEAVIATE_SEARCH_INTENT_MAX_CHARS|EMBEDDING_MODEL|EMBEDDING_TOKEN_PREFLIGHT_ENABLED|EMBEDDING_MODEL_TOKEN_LIMIT|EMBEDDING_TOKEN_SAFETY_MARGIN|CONTENT_PREVIEW_CHARS|CHAT_TITLE_MAX_LENGTH|FEEDBACK_TRACE_PREVIEW_CHARS|PRODUCTION_BACKEND_PIDS_LIMIT|PACKAGE_RUNNER_(WORKER_COUNT|TIMEOUT_SECONDS|RESPONSE_MAX_BYTES)|DOCUMENT_SOURCE_IMPORT_CONCURRENCY|FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY|BATCH_CANCEL_POLL_INTERVAL_SECONDS|BATCH_MAX_PARALLEL_PAPERS|FLOW_SELECTED_FIELDS_DIRECT_EXPORT|FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES|FLOW_PROJECTION_MAX_CANDIDATE_MATCHES|AGENT_STUDIO_OPENAI_MODEL|AGENT_STUDIO_REASONING_EFFORT|SENTRY_CONTENT_REDACTION_ENABLED|PAPER_RUN_MAX_(WALL_SECONDS|COST_USD)|BUILDER_PATCH_MAX_UPDATES|AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH|AGR_ALLELE_QUERY_TIMEOUT_MS|AGR_ALLELE_REFERENCE_(DEFAULT|MAX)_LIMIT|AGR_ALLELE_MUTATION_DESCRIPTION_MAX_(NOTES|CHARS)|ALLELE_MAX_CITED_REFERENCES|MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS|MAIN_LOOP_LAG_WARN_MS|AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS|STABLE_PROMPTS_LAYOUT_U_ENABLED|LANGFUSE_TIMEOUT|LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES|WORKSPACE_CV_CACHE_TTL_SECONDS|WORKSPACE_CV_QUERY_TIMEOUT_SECONDS|WORKSPACE_TYPEAHEAD_(ENABLED|MIN_QUERY_CHARS|MAX_RESULTS|VERIFY_MAX_RESULTS|SEARCH_CONCURRENCY|VERIFY_CONCURRENCY|ACQUIRE_TIMEOUT_MS|CONNECT_TIMEOUT_MS|READ_TIMEOUT_MS|TOKEN_TIMEOUT_MS|TOKEN_REFRESH_SKEW_SECONDS|DB_POOL_SIZE|DB_POOL_TIMEOUT_MS|DB_STATEMENT_TIMEOUT_MS|TOKEN_TTL_SECONDS|DEBOUNCE_MS|MAX_SYNONYMS|MAX_QUERY_CHARS|MAX_SCOPE_CHOICE_CHARS)|CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS|WEAVIATE_CHUNK_FETCH_PAGE_SIZE|WEAVIATE_IMPORT_VERIFY_(TIMEOUT|INTERVAL)_SECONDS|TOOL_PAGE_DEFAULT_LIMIT|TOOL_PAGE_MAX_LIMIT|AUTH_RETURN_PATH_COOKIE_MAX_CHARS|VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS|VITE_QUERY_STALE_TIME_MS|VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS)='
host_overrides=(
  SENTRY_AI_AGENTS_MONITORING_ENABLED=true
  SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED=true
  SENTRY_OPENAI_INTEGRATION_ENABLED=true
  SENTRY_STRUCTURED_ERROR_MAX_ENTRIES=45
  SENTRY_STRUCTURED_ERROR_MAX_CHARS=8192
  RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS=128
  EMBEDDING_MODEL=text-embedding-ada-002
  EMBEDDING_TOKEN_PREFLIGHT_ENABLED=true
  EMBEDDING_MODEL_TOKEN_LIMIT=2048
  EMBEDDING_TOKEN_SAFETY_MARGIN=128
  CONTENT_PREVIEW_CHARS=800
  CHAT_TITLE_MAX_LENGTH=32
  BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS=2
  BEDROCK_RERANK_READ_TIMEOUT_SECONDS=7
  BEDROCK_RERANK_MAX_ATTEMPTS=0
  GEMINI_RERANK_MIN_RELEVANCE=0.3
  GEMINI_RERANK_MAX_SOURCES=60
  GEMINI_RERANK_TIMEOUT_SECONDS=8
  GEMINI_RERANK_MAX_RETRIES=0
  GEMINI_RERANK_EMPTY_PREVIEW_COUNT=2
  GEMINI_RERANK_MAX_SECTION_TITLE_CHARS=80
  WEAVIATE_SEARCH_INTENT_MAX_CHARS=400
  FEEDBACK_TRACE_PREVIEW_CHARS=100
  SENTRY_ALLOW_INSECURE_DSN=true
  DOCUMENT_SOURCE_IMPORT_CONCURRENCY=4
  FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY=3
  PRODUCTION_BACKEND_PIDS_LIMIT=320
  PACKAGE_RUNNER_WORKER_COUNT=3
  PACKAGE_RUNNER_TIMEOUT_SECONDS=90
  PACKAGE_RUNNER_RESPONSE_MAX_BYTES=65536
  BATCH_CANCEL_POLL_INTERVAL_SECONDS=0.25
  BATCH_MAX_PARALLEL_PAPERS=3
  FLOW_SELECTED_FIELDS_DIRECT_EXPORT=false
  FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES=50
  FLOW_PROJECTION_MAX_CANDIDATE_MATCHES=6
  AGENT_STUDIO_OPENAI_MODEL=gpt-6.1-sol
  AGENT_STUDIO_REASONING_EFFORT=low
  SENTRY_CONTENT_REDACTION_ENABLED=false
  PAPER_RUN_MAX_WALL_SECONDS=2400
  PAPER_RUN_MAX_COST_USD=20.0
  BUILDER_PATCH_MAX_UPDATES=60
  AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH=4
  AGR_ALLELE_QUERY_TIMEOUT_MS=25000
  AGR_ALLELE_REFERENCE_DEFAULT_LIMIT=25
  AGR_ALLELE_REFERENCE_MAX_LIMIT=120
  AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES=4
  AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS=800
  ALLELE_MAX_CITED_REFERENCES=8
  MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS=0.25
  MAIN_LOOP_LAG_WARN_MS=150.0
  AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS=12000
  STABLE_PROMPTS_LAYOUT_U_ENABLED=true
  LANGFUSE_TIMEOUT=13
  LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES=0
  WORKSPACE_CV_CACHE_TTL_SECONDS=60
  WORKSPACE_CV_QUERY_TIMEOUT_SECONDS=5
  WORKSPACE_TYPEAHEAD_ENABLED=true
  WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS=4
  WORKSPACE_TYPEAHEAD_MAX_RESULTS=10
  WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS=3
  WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY=4
  WORKSPACE_TYPEAHEAD_VERIFY_CONCURRENCY=2
  WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS=75
  WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS=250
  WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS=800
  WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS=1800
  WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS=120
  WORKSPACE_TYPEAHEAD_DB_POOL_SIZE=2
  WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS=125
  WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS=400
  WORKSPACE_TYPEAHEAD_TOKEN_TTL_SECONDS=300
  WORKSPACE_TYPEAHEAD_DEBOUNCE_MS=150
  WORKSPACE_TYPEAHEAD_MAX_SYNONYMS=3
  WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS=120
  WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS=64
  CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS=8.5
  WEAVIATE_CHUNK_FETCH_PAGE_SIZE=60
  WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS=3
  WEAVIATE_IMPORT_VERIFY_INTERVAL_SECONDS=0.25
  VITE_QUERY_STALE_TIME_MS=12000
  AUTH_RETURN_PATH_COOKIE_MAX_CHARS=1024
  VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS=8192
  VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS=9500
  TOOL_PAGE_DEFAULT_LIMIT=7
  TOOL_PAGE_MAX_LIMIT=25
)
unset "${host_overrides[@]%%=*}" VALIDATION_PREFETCH_ENABLED VALIDATION_FAST_PATH_MODE VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED VALIDATION_FAST_PATH_MAX_CANDIDATES VALIDATION_FAST_PATH_MIN_WINNER_MATCH VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH VALIDATION_FAST_PATH_MIN_WINNER_CHOICE VALIDATION_FAST_PATH_MAX_RISK VALIDATION_FAST_PATH_MIN_CORROBORATION VALIDATION_FAST_PATH_MIN_REASON_CHOICE VALIDATION_FAST_PATH_TIMEOUT_SECONDS VALIDATION_FAST_PATH_MAX_RETRIES VALIDATION_FAST_PATH_MAX_CONCURRENCY VALIDATION_FAST_PATH_MAX_INPUT_CHARS AGR_VOCABULARY_SUBSET_SCAN_LIMIT ABC_TOPIC_TAG_SUBMISSION_ENABLED ABC_TOPIC_TAG_SUBMISSION_BASE_URL ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS ABC_TOPIC_TAG_SOURCE_IDS_JSON AUTH_REFRESH_COOKIE_KEYS AUTH_REFRESH_COOKIE_KEY AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS COMPOSE_PROFILES MINIO_ROOT_USER MINIO_ROOT_PASSWORD RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS LANGFUSE_S3_EVENT_UPLOAD_BUCKET LANGFUSE_S3_EVENT_UPLOAD_REGION LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE LANGFUSE_S3_EVENT_UPLOAD_PREFIX LANGFUSE_S3_MEDIA_UPLOAD_BUCKET LANGFUSE_S3_MEDIA_UPLOAD_REGION LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE LANGFUSE_S3_MEDIA_UPLOAD_PREFIX LANGFUSE_S3_BATCH_EXPORT_ENABLED LANGFUSE_S3_BATCH_EXPORT_BUCKET LANGFUSE_S3_BATCH_EXPORT_PREFIX LANGFUSE_S3_BATCH_EXPORT_REGION LANGFUSE_S3_BATCH_EXPORT_ENDPOINT LANGFUSE_S3_BATCH_EXPORT_EXTERNAL_ENDPOINT LANGFUSE_S3_BATCH_EXPORT_ACCESS_KEY_ID LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE
grep -Ev -e '^SENTRY_(AI_AGENTS_MONITORING|OPENAI(_AGENTS)?_INTEGRATION)_ENABLED=' -e "${operational_settings}" -e '^(VALIDATION_PREFETCH_ENABLED=|VALIDATION_FAST_PATH_|AGR_VOCABULARY_SUBSET_SCAN_LIMIT=|ABC_TOPIC_TAG_SUBMISSION_|ABC_TOPIC_TAG_SOURCE_IDS_JSON=|ADMIN_EMAILS=|AGR_PREBUILT_PACKAGE_ENVS_DIR=|AUTH_REFRESH_COOKIE_|AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS=|AGENT_STUDIO_(ENDPOINT|TRACE_TOOL)_TIMEOUT_SECONDS=|TRACE_REVIEW_(TOOL_ROLLUP_|SINGLE_FLIGHT_WAIT_)|MAX_PARALLEL_VALIDATORS=|OPENAI_RESPONSES_INPUT_ITEM_ID_RETRIES=|OPENAI_MODEL_RETRY_|WORKSPACE_REVIEW_WORKER_ENABLED=|WORKSPACE_REVIEW_CONCURRENCY=|VALIDATION_REVIEW_|EXTRACTION_FANOUT_|VALIDATION_HISTORY_PAGE_SIZE=|VITE_(BATCH_STREAM_RECONNECT_|CHAT_STREAM_RECOVERY_|PDF_PROGRESS_|SUPPLEMENT_RESUME_|BENCHMARK_PORTAL_URL=)|BATCH_STREAM_POLL_INTERVAL_SECONDS=|PDF_JOB_RECOVERY_|PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS=|PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS=|DOCUMENT_TABLE_HEADER_|DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES=|DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES=|DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES=|DOCUMENT_FILE_DOWNLOAD_CONCURRENCY=|DOCUMENT_FILE_LISTING_CHECK_LIMIT=|DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES=|DOCUMENT_MAX_FILES_PER_PAPER=|DOCUMENT_PAPER_MAX_TEXT_BYTES=|DOCUMENT_FILE_MAX_PDF_BYTES=|DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES=|DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES=|DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO=|DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES=|DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES=|DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS=|DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS=|DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS=|DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW=|DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS=|DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION=|DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS=|DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS=|DOCUMENT_SOURCE_DEAD_WAIT_POLLS=|DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS=|DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS=|DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS=|DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS=|DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT=|DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS=|DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS=)' "${env_file}" >"${default_env_file}"
printf '%s\n' '{"schema_version":1,"vite_dev_mode":false,"git_sha":"abcdef1"}' \
  >"${frontend_build_metadata_file}"
printf '%s\n' '{"schema_version":1,"vite_dev_mode":true,"git_sha":"abcdef1"}' \
  >"${unsafe_frontend_build_metadata_file}"

publish_workflow="${repo_root}/.github/workflows/publish-images.yml"
# Build-only Vite inputs must not participate in the dependency-install cache.
awk '
  /^RUN npm ci$/ { installed = 1 }
  /^ARG VITE_/ { if (!installed) exit 1; arguments++ }
  /^ENV VITE_DEV_MODE=/ { if (!installed || !arguments) exit 1 }
  END { if (!installed || !arguments) exit 1 }
' "${repo_root}/frontend/Dockerfile"
grep -Fq 'Verify frontend compiled mode artifact' "${publish_workflow}"
grep -Fq '/usr/share/nginx/html/build-metadata.json' "${publish_workflow}"
grep -Fq '.vite_dev_mode == false' "${publish_workflow}"

docker compose --env-file "${default_env_file}" -f "${compose_file}" \
  config --format json >"${default_rendered_file}"
python3 - "${default_rendered_file}" <<'PY'
import json
import sys

config = json.load(open(sys.argv[1], encoding="utf-8"))
# The abstract lookup was removed; no service may still receive its settings.
retired_keys = {
    "SUPERVISOR_SPECIALIST_DEADLINE_SECONDS",
    "VALIDATION_REVIEW_EXTRA_PER_RUN",
    "VALIDATION_REVIEW_EXTRA_PER_BATCH",
    "VALIDATION_REVIEW_DECISION_ENTRIES",
    "VALIDATION_REVIEW_EVIDENCE_REFS",
}
for service_name, service in config["services"].items():
    env_keys = set(service.get("environment") or {})
    assert not [key for key in env_keys if key.startswith("ABSTRACT_EXTRACTION_")], service_name
    assert retired_keys.isdisjoint(env_keys), (service_name, retired_keys & env_keys)
assert str(config["services"]["backend"]["environment"]["DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"]) == "1000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"]) == "1000000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"]) == "1000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"]) == "5000000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"]) == "5000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_DOWNLOAD_CONCURRENCY"]) == "4"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_LISTING_CHECK_LIMIT"]) == "20"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES"]) == "512"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_MAX_FILES_PER_PAPER"]) == "20"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_MAX_FILES_PER_PAPER"]) == "20"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_PAPER_MAX_TEXT_BYTES"]) == "2000000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_PAPER_MAX_TEXT_BYTES"]) == "2000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_MAX_PDF_BYTES"]) == "20000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES"]) == "20000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES"]) == "50000000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO"]) == "100"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES"]) == "1048576"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES"]) == "2000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS"]) == "10000"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS"]) == "200"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS"]) == "60"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW"]) == "200"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW"]) == "200"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS"]) == "10"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION"]) == "false"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"]) == "30"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"]) == "3600"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_DEAD_WAIT_POLLS"]) == "3"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS"]) == "86400"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"]) == "10800"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"]) == "60"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"]) == "3"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"]) == "400"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"]) == "900"
assert str(config["services"]["backend"]["environment"]["DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS"]) == "10"
backend_env = config["services"]["backend"]["environment"]
assert backend_env["ADMIN_EMAILS"] == ""
assert str(backend_env["VALIDATION_HISTORY_PAGE_SIZE"]) == "5"
assert str(backend_env["WORKSPACE_REVIEW_WORKER_ENABLED"]).lower() == "true"
assert str(backend_env["WORKSPACE_REVIEW_CONCURRENCY"]) == "1"
for service in ("backend", "benchmark_worker"):
    service_env = config["services"][service]["environment"]
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_PROVIDER"]) == "openai"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MODE"]) == "strict_skip"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS"]) == "30"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES"]) == "2"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS"]) == "350000"
for service in ("backend", "benchmark_worker"):
    assert str(config["services"][service]["environment"]["MAX_PARALLEL_VALIDATORS"]) == "8"
    assert str(config["services"][service]["environment"]["AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH"]) == "3"
    assert str(config["services"][service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"]) == "prebuilt"
    assert str(config["services"][service]["environment"]["AGR_PREBUILT_PACKAGE_ENVS_DIR"]) == "/opt/package-envs"
assert str(backend_env["PDF_JOB_RECOVERY_INTERVAL_SECONDS"]) == "60"
assert str(backend_env["PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS"]) == "5400"
assert str(backend_env["PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS"]) == "30"
assert str(backend_env["BATCH_STREAM_POLL_INTERVAL_SECONDS"]) == "1.0"
assert str(backend_env["PDF_JOB_RECOVERY_BATCH_SIZE"]) == "100"
assert str(backend_env["PDF_JOB_RECOVERY_TIMEOUT_SECONDS"]) == "30"
for service in ("backend", "benchmark_worker"):
    service_env = config["services"][service]["environment"]
    assert str(service_env["DOCUMENT_TABLE_HEADER_MAX_ROWS"]) == "5"
    assert str(service_env["DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION"]) == "0.5"
frontend_env = config["services"]["frontend"]["environment"]
assert frontend_env["FRONTEND_RUNTIME_CONFIG_KEYS"] == (
    "VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS VITE_CHAT_STREAM_RECOVERY_DELAY_MS VITE_BATCH_STREAM_RECONNECT_INITIAL_MS VITE_BATCH_STREAM_RECONNECT_MAX_MS VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS VITE_PDF_PROGRESS_TIMEOUT_MS VITE_PDF_PROGRESS_POLL_INTERVAL_MS VITE_BENCHMARK_PORTAL_URL VITE_QUERY_STALE_TIME_MS VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS VITE_SUPPLEMENT_RESUME_LEASE_MS VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS"
)
assert str(frontend_env["VITE_BATCH_STREAM_RECONNECT_INITIAL_MS"]) == "1000"
assert str(frontend_env["VITE_BATCH_STREAM_RECONNECT_MAX_MS"]) == "30000"
assert str(frontend_env["VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS"]) == "3"
assert str(frontend_env["VITE_CHAT_STREAM_RECOVERY_DELAY_MS"]) == "1000"
assert str(frontend_env["VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS"]) == "5000"
assert str(frontend_env["VITE_PDF_PROGRESS_TIMEOUT_MS"]) == "9000000"
assert str(frontend_env["VITE_PDF_PROGRESS_POLL_INTERVAL_MS"]) == "1000"
assert frontend_env["VITE_BENCHMARK_PORTAL_URL"] == ""
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS"]) == "15000"
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS"]) == "300000"
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_LEASE_MS"]) == "15000"
PY

# Exercise the environment created by a fresh `make setup` and the effective
# development Compose interpolation, without starting containers.
# Omit these settings so this render exercises their Compose defaults.
grep -Ev -e "${operational_settings}" -e '^(VITE_BATCH_STREAM_RECONNECT_|VITE_SUPPLEMENT_RESUME_|OPENAI_MODEL_RETRY_|EXTRACTION_FANOUT_|MAX_PARALLEL_VALIDATORS=|DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES=|DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES=|DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES=|DOCUMENT_FILE_LISTING_CHECK_LIMIT=|DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES=|DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS=|DOCUMENT_MAX_FILES_PER_PAPER=|DOCUMENT_PAPER_MAX_TEXT_BYTES=|DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW=)' "${repo_root}/.env.example" >"${development_env_file}"
cat >>"${development_env_file}" <<'ENV'
SENTRY_DEV_DSN=http://dev-public-key@dev-ingest.example.internal/3
SENTRY_ENVIRONMENT=dev
SENTRY_RELEASE=dev-candidate-sha
SENTRY_LOG_EVENT_LEVEL=ERROR
SENTRY_TRACES_SAMPLE_RATE=1.0
SENTRY_PROFILES_SAMPLE_RATE=
SENTRY_ALLOW_INSECURE_DSN=true
SENTRY_SYNTHETIC_TEST_ENDPOINTS_ENABLED=false
SENTRY_GEN_AI_STREAM_SPANS_ENABLED=false
SENTRY_SEND_DEFAULT_PII=false
SENTRY_OPENAI_INCLUDE_PROMPTS=false
SENTRY_AI_CONTENT_CAPTURE_TIER=2
SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS=2000
SENTRY_TRANSACTION_RETAINED_SPANS_MAX=50
ADMIN_EMAILS=dev@example.org
ENV
# Deliberately inject production-shaped shell variables. The shared dev stack
# must still resolve the dev-only DSN and its service-env capture settings.
env \
  -u ADMIN_EMAILS \
  -u LANGFUSE_HOST_PORT \
  -u NEXTAUTH_URL \
  AGR_DEV_ENV_FILE="${development_env_file}" \
  SENTRY_DSN='https://prod-public-key@prod-ingest.example.internal/4' \
  SENTRY_ENVIRONMENT=production \
  SENTRY_RELEASE=production-candidate-sha \
  SENTRY_LOG_EVENT_LEVEL=CRITICAL \
  SENTRY_TRACES_SAMPLE_RATE=0.1 \
  SENTRY_AI_AGENTS_MONITORING_ENABLED=true \
  docker compose \
  --env-file "${development_env_file}" \
  -f "${repo_root}/docker-compose.yml" \
  config --format json >"${development_rendered_file}"
# The host capacity must win over the service env file's value of 3.
env "${host_overrides[@]}" LANGFUSE_HOST_PORT=3031 NEXTAUTH_URL=malformed-test-value \
  AGR_PACKAGE_ENV_BOOTSTRAP_MODE=prebuilt MAX_PARALLEL_VALIDATORS=2 AGR_DEV_ENV_FILE="${env_file}" docker compose --env-file "${env_file}" \
  -f "${repo_root}/docker-compose.yml" config --format json >"${development_override_file}"
# AGR_DEV_ENV_FILE must preserve ADMIN_EMAILS even when --env-file omits it and
# ADMIN_EMAILS is unset in the shell.
empty_env_file="${temp_dir}/empty.env"
development_envfile_only_file="${temp_dir}/development-envfile-only.json"
: >"${empty_env_file}"
env -u ADMIN_EMAILS \
  AGR_DEV_ENV_FILE="${development_env_file}" \
  docker compose \
  --env-file "${empty_env_file}" \
  -f "${repo_root}/docker-compose.yml" \
  config --format json >"${development_envfile_only_file}"
python3 - "${development_rendered_file}" "${development_override_file}" "${development_envfile_only_file}" <<'PY'
import json
import sys

config = json.load(open(sys.argv[1], encoding="utf-8"))
services = config["services"]
backend_env = services["backend"]["environment"]
override_services = json.load(open(sys.argv[2], encoding="utf-8"))["services"]
for rendered_services, host_port in ((services, "3000"), (override_services, "3031")):
    assert any(
        port["target"] == 3000 and port["published"] == host_port
        for port in rendered_services["langfuse"]["ports"]
    )
    for name in ("langfuse", "langfuse-worker"):
        assert rendered_services[name]["environment"]["NEXTAUTH_URL"] == f"http://localhost:{host_port}", name
envfile_only_services = json.load(open(sys.argv[3], encoding="utf-8"))["services"]
envfile_only_backend_env = envfile_only_services["backend"]["environment"]
assert envfile_only_services["trace_review_backend"]["environment"]["SENTRY_ALLOW_INSECURE_DSN"] == "false"
assert override_services["trace_review_backend"]["environment"]["SENTRY_ALLOW_INSECURE_DSN"] == "true"
for service in ("backend", "benchmark_worker"):
    for setting, default, overridden in (
        ("DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES", "1000000", "250000"),
        ("DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES", "5000000", "3500000"),
        ("DOCUMENT_MAX_FILES_PER_PAPER", "20", "11"),
        ("DOCUMENT_PAPER_MAX_TEXT_BYTES", "2000000", "1500000"),
        ("DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW", "200", "150"),
    ):
        assert str(services[service]["environment"][setting]) == default
        assert str(override_services[service]["environment"][setting]) == overridden
    assert str(services[service]["environment"]["MAX_PARALLEL_VALIDATORS"]) == "8"
    assert str(override_services[service]["environment"]["MAX_PARALLEL_VALIDATORS"]) == "2"
    assert str(services[service]["environment"]["AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH"]) == "3"
    assert str(override_services[service]["environment"]["AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH"]) == "4"
    assert str(services[service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"]) == "dynamic"
    assert str(services[service]["environment"]["AGR_PREBUILT_PACKAGE_ENVS_DIR"]) == "/opt/package-envs"
    assert str(override_services[service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"]) == "prebuilt"
    assert str(override_services[service]["environment"]["AGR_PREBUILT_PACKAGE_ENVS_DIR"]) == "/srv/custom-package-envs"
assert str(backend_env["DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"]) == "1000000"
assert str(backend_env["DOCUMENT_FILE_LISTING_CHECK_LIMIT"]) == "20"
assert str(backend_env["DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES"]) == "512"
assert str(backend_env["DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS"]) == "10"
assert str(backend_env["DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION"]) == "false"
assert str(backend_env["DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"]) == "30"
assert str(backend_env["DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"]) == "3600"
assert str(backend_env["DOCUMENT_SOURCE_DEAD_WAIT_POLLS"]) == "3"
assert str(backend_env["DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS"]) == "86400"
assert str(backend_env["DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"]) == "10800"
assert str(backend_env["DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"]) == "60"
assert str(backend_env["DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"]) == "3"
assert str(backend_env["DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"]) == "400"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"]) == "900"
assert str(backend_env["DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS"]) == "10"
override_backend_env = override_services["backend"]["environment"]
assert str(override_backend_env["DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"]) == "750000"
assert str(override_backend_env["DOCUMENT_FILE_LISTING_CHECK_LIMIT"]) == "9"
assert str(override_backend_env["DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES"]) == "64"
assert str(override_backend_env["DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS"]) == "25"
assert str(override_backend_env["DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION"]) == "true"
assert str(override_backend_env["DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"]) == "45"
assert str(override_backend_env["DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"]) == "5400"
assert str(override_backend_env["DOCUMENT_SOURCE_DEAD_WAIT_POLLS"]) == "4"
assert str(override_backend_env["DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS"]) == "43200"
assert str(override_backend_env["DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"]) == "7200"
assert str(override_backend_env["DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"]) == "90"
assert str(override_backend_env["DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"]) == "5"
assert str(override_backend_env["DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"]) == "900"
assert str(override_backend_env["DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"]) == "600"
assert str(override_backend_env["DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS"]) == "4"
frontend_env = services["frontend"]["environment"]
for key, default, override in (
    ("VITE_QUERY_STALE_TIME_MS", "30000", "12000"),
    ("VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS", "2048", "1024"),
    ("VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS", "16384", "8192"),
    ("VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS", "15000", "9500"),
    ("VITE_BATCH_STREAM_RECONNECT_INITIAL_MS", "1000", "1500"),
    ("VITE_BATCH_STREAM_RECONNECT_MAX_MS", "30000", "45000"),
    ("VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS", "15000", "20000"),
    ("VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS", "300000", "180000"),
    ("VITE_SUPPLEMENT_RESUME_LEASE_MS", "15000", "25000"),
):
    for service, expected in ((services["frontend"], default), (override_services["frontend"], override)):
        assert key in service["environment"]["FRONTEND_RUNTIME_CONFIG_KEYS"].split()
        assert str(service["environment"][key]) == expected
trace_review = services["trace_review_backend"]
trace_review_env = trace_review["environment"]
weaviate = services["weaviate"]
weaviate_env = weaviate["environment"]

assert trace_review["image"].endswith(":latest")
assert str(trace_review_env["DEV_MODE"]).lower() == "true"
assert str(trace_review_env["SECURE_COOKIES"]).lower() == "false"
assert backend_env["SENTRY_DSN"] == "http://dev-public-key@dev-ingest.example.internal/3"
assert backend_env["SENTRY_DEV_DSN"] == ""
assert backend_env["SENTRY_ENVIRONMENT"] == "dev"
assert backend_env["SENTRY_RELEASE"] == "dev-candidate-sha"
assert backend_env["SENTRY_LOG_EVENT_LEVEL"] == "ERROR"
assert str(backend_env["SENTRY_TRACES_SAMPLE_RATE"]) == "1.0"
assert backend_env["SENTRY_PROFILES_SAMPLE_RATE"] == ""
assert str(backend_env["SENTRY_ALLOW_INSECURE_DSN"]).lower() == "true"
assert backend_env["ADMIN_EMAILS"] == "dev@example.org"
assert envfile_only_backend_env["ADMIN_EMAILS"] == "dev@example.org"
assert str(backend_env["SENTRY_SYNTHETIC_TEST_ENDPOINTS_ENABLED"]).lower() == "false"
assert str(backend_env["SENTRY_GEN_AI_STREAM_SPANS_ENABLED"]).lower() == "false"
assert str(backend_env["SENTRY_SEND_DEFAULT_PII"]).lower() == "false"
assert str(backend_env["SENTRY_OPENAI_INCLUDE_PROMPTS"]).lower() == "false"
assert str(backend_env["SENTRY_AI_CONTENT_CAPTURE_TIER"]) == "2"
assert str(backend_env["SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS"]) == "2000"
assert str(backend_env["SENTRY_TRANSACTION_RETAINED_SPANS_MAX"]) == "50"
assert str(backend_env["SENTRY_STRUCTURED_ERROR_MAX_ENTRIES"]) == "200"
assert str(backend_env["SENTRY_STRUCTURED_ERROR_MAX_CHARS"]) == "60000"
assert str(backend_env["RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS"]) == "500"
assert str(backend_env["HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS"]).lower() == "false"
assert str(backend_env["HEALTH_CHECK_REQUIRE_LITERATURE_DB"]).lower() == "false"
assert backend_env["ELASTICSEARCH_HOST"] == ""
assert backend_env["ELASTICSEARCH_SCHEME"] == "https"
assert str(backend_env["PDF_MAX_FILE_SIZE_BYTES"]) == "524288000"
assert str(frontend_env["PDF_MAX_FILE_SIZE_BYTES"]) == "524288000"
assert "backup-filesystem" in str(weaviate_env["ENABLE_MODULES"]).split(",")
assert weaviate_env["BACKUP_FILESYSTEM_PATH"] == "/var/lib/weaviate-backups"
assert any(
    mount.get("target") == "/var/lib/weaviate-backups"
    for mount in weaviate["volumes"]
)
PY

# Both backends must receive the original value so startup can diagnose invalid input.
for value in '' malformed; do
  overrides=()
  for name in "${supplement_wait_settings[@]}"; do
    overrides+=("${name}=${value}")
  done
  for file in "${compose_file}" "${repo_root}/docker-compose.yml"; do
    env "${overrides[@]}" AGR_DEV_ENV_FILE="${env_file}" docker compose --env-file "${env_file}" \
      -f "${file}" config --format json backend >"${temp_dir}/supplement-wait.json"
    python3 - "${temp_dir}/supplement-wait.json" "${value}" "${supplement_wait_settings[@]}" <<'PYTHON'
import json
import sys

path, expected, *names = sys.argv[1:]
with open(path, encoding="utf-8") as rendered:
    backend_env = json.load(rendered)["services"]["backend"]["environment"]
for name in names:
    assert backend_env[name] == expected, (name, expected, backend_env[name])
PYTHON
  done
done

# Explicitly empty numeric limits must reach the getters for validation.
empty_limits_env="${temp_dir}/empty-limits.env"
empty_limits_prod="${temp_dir}/empty-limits-prod.json"
empty_limits_dev="${temp_dir}/empty-limits-dev.json"
sed -E 's/^(DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES|DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT|EXTRACTION_FANOUT_[A-Z_]+|OPENAI_MODEL_RETRY_[A-Z_]+|PAPER_RUN_MAX_(WALL_SECONDS|COST_USD)|BUILDER_PATCH_MAX_UPDATES)=[0-9.]+$/\1=/' \
  "${env_file}" >"${empty_limits_env}"
docker compose --env-file "${empty_limits_env}" -f "${compose_file}" config --format json >"${empty_limits_prod}"
AGR_DEV_ENV_FILE="${empty_limits_env}" docker compose --env-file "${empty_limits_env}" \
  -f "${repo_root}/docker-compose.yml" config --format json >"${empty_limits_dev}"
python3 - "${fanout_contract}" "${model_retry_contract}" "${empty_limits_prod}" "${empty_limits_dev}" <<'PY'
import json
from pathlib import Path
import sys

settings = [line.split("|") for line in Path(sys.argv[1]).read_text().splitlines()
            if line and not line.startswith("#")]
retry_floats = [line.split("|")[0] for line in Path(sys.argv[2]).read_text().splitlines()
                if line.startswith("OPENAI_MODEL_RETRY_")]
for path in sys.argv[3:]:
    services = json.loads(Path(path).read_text())["services"]
    assert services["backend"]["environment"]["DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"] == "", path
    assert services["backend"]["environment"]["DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"] == "", path
    assert services["backend"]["environment"]["PAPER_RUN_MAX_WALL_SECONDS"] == "", path
    assert services["backend"]["environment"]["PAPER_RUN_MAX_COST_USD"] == "", path
    for service in ("backend", "benchmark_worker"):
        assert services[service]["environment"]["BUILDER_PATCH_MAX_UPDATES"] == "", (path, service)
        for key in retry_floats:
            assert services[service]["environment"][key] == "", (path, service, key)
    for key, default, _ in settings:
        if default.isdigit():
            for service in ("backend", "benchmark_worker"):
                assert services[service]["environment"][key] == "", (path, service, key)
PY

docker compose --env-file "${env_file}" -f "${compose_file}" config --format json >"${rendered_file}"
prod_host_override_file="${temp_dir}/rendered-host-overrides.json"
env "${host_overrides[@]}" ADMIN_EMAILS=prod-override@example.org WEAVIATE_API_KEY_USER=custom-weaviate-user docker compose --env-file "${env_file}" -f "${compose_file}" \
  config --format json >"${prod_host_override_file}"
# Exercise the same validator with deterministic image metadata while the
# installer tests cover its real image-inspection invocation.
"${preflight}" --env-file "${env_file}" --config-json "${rendered_file}" \
  --frontend-build-metadata-json "${frontend_build_metadata_file}"
python3 - "${rendered_file}" "${provider_boundary_contract}" "${prod_host_override_file}" <<'PY'
import json
from pathlib import Path
import sys

config = json.load(open(sys.argv[1], encoding="utf-8"))
override_services = json.load(open(sys.argv[3], encoding="utf-8"))["services"]
prod_admin_override_env = override_services["backend"]["environment"]
assert config["services"]["trace_review_backend"]["environment"]["SENTRY_ALLOW_INSECURE_DSN"] == "false"
assert override_services["trace_review_backend"]["environment"]["SENTRY_ALLOW_INSECURE_DSN"] == "true"
backend_env = config["services"]["backend"]["environment"]
assert backend_env["ADMIN_EMAILS"] == "prod-file@example.org"
assert prod_admin_override_env["ADMIN_EMAILS"] == "prod-override@example.org"
assert str(backend_env["VALIDATION_HISTORY_PAGE_SIZE"]) == "17"
assert str(backend_env["WORKSPACE_REVIEW_WORKER_ENABLED"]).lower() == "false"
assert str(backend_env["WORKSPACE_REVIEW_CONCURRENCY"]) == "3"
for service in ("backend", "benchmark_worker"):
    service_env = config["services"][service]["environment"]
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_PROVIDER"]) == "gemini"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MODE"]) == "shadow"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_TIMEOUT_SECONDS"]) == "12.5"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MAX_RETRIES"]) == "0"
    assert str(service_env["VALIDATION_REVIEW_QUICK_CHECK_MAX_REQUEST_CHARS"]) == "200000"
for service in ("backend", "benchmark_worker"):
    assert str(config["services"][service]["environment"]["MAX_PARALLEL_VALIDATORS"]) == "3"
    assert str(config["services"][service]["environment"]["AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH"]) == "2"
    assert str(override_services[service]["environment"]["AGR_ALLELE_FUZZY_MIN_TOKEN_LENGTH"]) == "4"
    assert str(config["services"][service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"]) == "prebuilt"
    assert str(config["services"][service]["environment"]["AGR_PREBUILT_PACKAGE_ENVS_DIR"]) == "/srv/custom-package-envs"
assert str(backend_env["DOCUMENT_MAIN_MAX_CONVERTED_TEXT_BYTES"]) == "750000"
assert str(backend_env["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"]) == "250000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_FILE_MAX_CONVERTED_TEXT_BYTES"]) == "250000"
assert str(backend_env["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"]) == "3500000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_SPREADSHEET_MAX_DOWNLOAD_BYTES"]) == "3500000"
assert str(backend_env["DOCUMENT_FILE_DOWNLOAD_CONCURRENCY"]) == "7"
assert str(backend_env["DOCUMENT_FILE_LISTING_CHECK_LIMIT"]) == "9"
assert str(backend_env["DOCUMENT_FILE_LISTING_CURSOR_CACHE_MAX_ENTRIES"]) == "64"
assert str(backend_env["DOCUMENT_MAX_FILES_PER_PAPER"]) == "11"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_MAX_FILES_PER_PAPER"]) == "11"
assert str(backend_env["DOCUMENT_PAPER_MAX_TEXT_BYTES"]) == "1500000"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_PAPER_MAX_TEXT_BYTES"]) == "1500000"
assert str(backend_env["DOCUMENT_FILE_MAX_PDF_BYTES"]) == "12000000"
assert str(backend_env["DOCUMENT_SUPPLEMENT_UPLOAD_MAX_BYTES"]) == "15000000"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ZIP_MAX_UNCOMPRESSED_BYTES"]) == "40000000"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ZIP_MAX_RATIO"]) == "80"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ZIP_RATIO_MIN_UNCOMPRESSED_BYTES"]) == "524288"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ZIP_MAX_ENTRIES"]) == "1500"
assert str(backend_env["DOCUMENT_SUPPLEMENT_MAX_TABLE_ROWS"]) == "5000"
assert str(backend_env["DOCUMENT_SUPPLEMENT_MAX_TABLE_COLUMNS"]) == "120"
assert str(backend_env["DOCUMENT_SOURCE_UPLOAD_TIMEOUT_SECONDS"]) == "45"
assert str(backend_env["DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW"]) == "150"
assert str(config["services"]["benchmark_worker"]["environment"]["DOCUMENT_FILE_FEW_CHARACTERS_NOTE_BELOW"]) == "150"
assert str(backend_env["DOCUMENT_FILE_PIECE_COUNT_LOCK_WAIT_SECONDS"]) == "25"
assert str(backend_env["DOCUMENT_SOURCE_REQUEST_SUPPLEMENT_CONVERSION"]) == "true"
assert str(backend_env["DOCUMENT_SOURCE_POLL_INTERVAL_SECONDS"]) == "45"
assert str(backend_env["DOCUMENT_SOURCE_IMPORT_TIMEOUT_SECONDS"]) == "5400"
assert str(backend_env["DOCUMENT_SOURCE_DEAD_WAIT_POLLS"]) == "4"
assert str(backend_env["DOCUMENT_SUPPLEMENT_WAIT_MAX_LIFETIME_SECONDS"]) == "43200"
assert str(backend_env["DOCUMENT_SUPPLEMENT_WAIT_TIMEOUT_SECONDS"]) == "7200"
assert str(backend_env["DOCUMENT_SUPPLEMENT_LISTING_POLL_SECONDS"]) == "90"
assert str(backend_env["DOCUMENT_SOURCE_LISTING_MAX_FAILED_READS"]) == "5"
assert str(backend_env["DOCUMENT_SOURCE_MAX_POLLS_PER_WAIT"]) == "900"
assert str(backend_env["DOCUMENT_SUPPLEMENT_ADD_RESERVE_SECONDS"]) == "600"
assert str(backend_env["DOCUMENT_SUPPLEMENT_MAX_CONCURRENT_WAITS"]) == "4"
assert str(backend_env["PDF_JOB_RECOVERY_INTERVAL_SECONDS"]) == "75"
assert str(backend_env["PDF_EXTRACTION_QUEUE_TIMEOUT_SECONDS"]) == "6000"
assert str(backend_env["PDF_EXTRACTION_STATUS_REQUEST_TIMEOUT_SECONDS"]) == "17"
assert str(backend_env["BATCH_STREAM_POLL_INTERVAL_SECONDS"]) == "2.5"
assert str(backend_env["PDF_JOB_RECOVERY_BATCH_SIZE"]) == "25"
assert str(backend_env["PDF_JOB_RECOVERY_TIMEOUT_SECONDS"]) == "15"
for service in ("backend", "benchmark_worker"):
    service_env = config["services"][service]["environment"]
    assert str(service_env["DOCUMENT_TABLE_HEADER_MAX_ROWS"]) == "3"
    assert str(service_env["DOCUMENT_TABLE_HEADER_MIN_FILLED_FRACTION"]) == "0.75"
frontend_env = config["services"]["frontend"]["environment"]
weaviate_env = config["services"]["weaviate"]["environment"]
weaviate = config["services"]["weaviate"]
assert backend_env["SENTRY_LOG_EVENT_LEVEL"] == ""
assert str(backend_env["SENTRY_CONTENT_REDACTION_ENABLED"]) == "true"
assert str(config["services"]["benchmark_worker"]["environment"]["SENTRY_CONTENT_REDACTION_ENABLED"]) == "true"
assert str(override_services["backend"]["environment"]["SENTRY_CONTENT_REDACTION_ENABLED"]) == "false"
assert str(override_services["benchmark_worker"]["environment"]["SENTRY_CONTENT_REDACTION_ENABLED"]) == "false"
assert str(backend_env["SENTRY_AI_CONTENT_PREVIEW_MAX_CHARS"]) == "2000"
assert str(backend_env["SENTRY_TRANSACTION_RETAINED_SPANS_MAX"]) == "50"
for service in ("backend", "benchmark_worker"):
    assert str(config["services"][service]["environment"]["SENTRY_STRUCTURED_ERROR_MAX_ENTRIES"]) == "200"
    assert str(config["services"][service]["environment"]["SENTRY_STRUCTURED_ERROR_MAX_CHARS"]) == "60000"
    assert str(config["services"][service]["environment"]["RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS"]) == "500"
    assert str(override_services[service]["environment"]["SENTRY_STRUCTURED_ERROR_MAX_ENTRIES"]) == "45"
    assert str(override_services[service]["environment"]["SENTRY_STRUCTURED_ERROR_MAX_CHARS"]) == "8192"
    assert str(override_services[service]["environment"]["RUNTIME_OBSERVABILITY_CONTEXT_VALUE_MAX_CHARS"]) == "128"
assert str(backend_env["PDF_MAX_FILE_SIZE_BYTES"]) == "524288000"
assert str(frontend_env["PDF_MAX_FILE_SIZE_BYTES"]) == "524288000"
assert frontend_env["FRONTEND_RUNTIME_CONFIG_KEYS"] == (
    "VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS VITE_CHAT_STREAM_RECOVERY_DELAY_MS VITE_BATCH_STREAM_RECONNECT_INITIAL_MS VITE_BATCH_STREAM_RECONNECT_MAX_MS VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS VITE_PDF_PROGRESS_TIMEOUT_MS VITE_PDF_PROGRESS_POLL_INTERVAL_MS VITE_BENCHMARK_PORTAL_URL VITE_QUERY_STALE_TIME_MS VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS VITE_SUPPLEMENT_RESUME_LEASE_MS VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS"
)
assert str(frontend_env["VITE_BATCH_STREAM_RECONNECT_INITIAL_MS"]) == "1500"
assert str(frontend_env["VITE_BATCH_STREAM_RECONNECT_MAX_MS"]) == "45000"
assert str(frontend_env["VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS"]) == "7"
assert str(frontend_env["VITE_CHAT_STREAM_RECOVERY_DELAY_MS"]) == "2500"
assert str(frontend_env["VITE_PDF_PROGRESS_CONNECT_TIMEOUT_MS"]) == "8000"
assert str(frontend_env["VITE_PDF_PROGRESS_TIMEOUT_MS"]) == "7200000"
assert str(frontend_env["VITE_PDF_PROGRESS_POLL_INTERVAL_MS"]) == "2000"
assert frontend_env["VITE_BENCHMARK_PORTAL_URL"] == "https://benchmark.example.org"
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_RETRY_INITIAL_MS"]) == "20000"
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_RETRY_MAX_MS"]) == "180000"
assert str(frontend_env["VITE_SUPPLEMENT_RESUME_LEASE_MS"]) == "25000"
assert weaviate_env["AUTHENTICATION_APIKEY_USERS"] == "curation-backend"
assert weaviate_env["AUTHORIZATION_ADMINLIST_USERS"] == "curation-backend"
override_weaviate_env = override_services["weaviate"]["environment"]
assert override_weaviate_env["AUTHENTICATION_APIKEY_USERS"] == "custom-weaviate-user"
assert override_weaviate_env["AUTHORIZATION_ADMINLIST_USERS"] == "custom-weaviate-user"
assert "backup-filesystem" in str(weaviate_env["ENABLE_MODULES"]).split(",")
assert weaviate_env["BACKUP_FILESYSTEM_PATH"] == "/var/lib/weaviate-backups"
backup_mounts = [
    mount
    for mount in weaviate["volumes"]
    if mount.get("target") == "/var/lib/weaviate-backups"
]
assert len(backup_mounts) == 1
assert backup_mounts[0]["type"] == "bind"

for raw_line in Path(sys.argv[2]).read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
        continue
    category, key, _default, service_names = line.split("|", 3)
    for service_name in service_names.split(","):
        actual = config["services"][service_name]["environment"].get(key)
        assert str(actual) == "987654321", (
            f"{category}: sentinel for {key} did not reach {service_name}: {actual!r}"
        )
PY

# Distinct shell and env-file values expose missing development environment mappings:
# a service env_file alone would forward the file value and ignore the shell.
python3 - "${default_rendered_file}" "${development_rendered_file}" "${rendered_file}" \
  "${prod_host_override_file}" "${development_override_file}" <<'PY'
import json
from pathlib import Path
import sys

defaults = sys.argv[1:3]
env_file_only = sys.argv[3]
host_overrides = sys.argv[4:]
settings = (
    ("SENTRY_AI_AGENTS_MONITORING_ENABLED", ("backend", "benchmark_worker"), "false", "true", "true"),
    ("SENTRY_OPENAI_AGENTS_INTEGRATION_ENABLED", ("backend", "benchmark_worker"), "false", "true", "true"),
    ("SENTRY_OPENAI_INTEGRATION_ENABLED", ("backend", "benchmark_worker"), "false", "true", "true"),
    ("EMBEDDING_MODEL", ("backend", "benchmark_worker"), "text-embedding-3-small", "text-embedding-3-large", "text-embedding-ada-002"),
    ("EMBEDDING_TOKEN_PREFLIGHT_ENABLED", ("backend", "benchmark_worker"), "true", "false", "true"),
    ("EMBEDDING_MODEL_TOKEN_LIMIT", ("backend", "benchmark_worker"), "8191", "4096", "2048"),
    ("EMBEDDING_TOKEN_SAFETY_MARGIN", ("backend", "benchmark_worker"), "500", "256", "128"),
    ("CONTENT_PREVIEW_CHARS", ("backend", "benchmark_worker"), "1600", "1000", "800"),
    ("CHAT_TITLE_MAX_LENGTH", ("backend",), "80", "48", "32"),
    ("BEDROCK_RERANK_CONNECT_TIMEOUT_SECONDS", ("backend",), "5", "6", "2"),
    ("BEDROCK_RERANK_READ_TIMEOUT_SECONDS", ("backend",), "10", "12", "7"),
    ("BEDROCK_RERANK_MAX_ATTEMPTS", ("backend",), "3", "2", "0"),
    ("GEMINI_RERANK_MIN_RELEVANCE", ("backend",), "0.15", "0.25", "0.3"),
    ("GEMINI_RERANK_MAX_SOURCES", ("backend",), "100", "75", "60"),
    ("GEMINI_RERANK_TIMEOUT_SECONDS", ("backend",), "10", "15", "8"),
    ("GEMINI_RERANK_MAX_RETRIES", ("backend",), "1", "2", "0"),
    ("GEMINI_RERANK_EMPTY_PREVIEW_COUNT", ("backend",), "3", "5", "2"),
    ("GEMINI_RERANK_MAX_SECTION_TITLE_CHARS", ("backend",), "120", "160", "80"),
    ("WEAVIATE_SEARCH_INTENT_MAX_CHARS", ("backend",), "500", "600", "400"),
    ("FEEDBACK_TRACE_PREVIEW_CHARS", ("backend",), "500", "160", "100"),
    ("FIGURE_LOCATOR_RESOLUTION_MAX_CONCURRENCY", ("backend", "benchmark_worker"), "4", "2", "3"),
    ("DOCUMENT_SOURCE_IMPORT_CONCURRENCY", ("backend",), "3", "2", "4"),
    ("PACKAGE_RUNNER_WORKER_COUNT", ("backend", "benchmark_worker"), "2", "4", "3"),
    ("PACKAGE_RUNNER_TIMEOUT_SECONDS", ("backend", "benchmark_worker"), "120", "180", "90"),
    ("PACKAGE_RUNNER_RESPONSE_MAX_BYTES", ("backend", "benchmark_worker"), "8388608", "131072", "65536"),
    ("BATCH_CANCEL_POLL_INTERVAL_SECONDS", ("backend",), "1", "0.5", "0.25"),
    ("BATCH_MAX_PARALLEL_PAPERS", ("backend",), "1", "2", "3"),
    ("FLOW_SELECTED_FIELDS_DIRECT_EXPORT", ("backend", "benchmark_worker"), "false", "true", "false"),
    ("FLOW_STEP_SAVED_ARTIFACT_MAX_CANDIDATES", ("backend", "benchmark_worker"), "100", "75", "50"),
    ("FLOW_PROJECTION_MAX_CANDIDATE_MATCHES", ("backend", "benchmark_worker"), "10", "15", "6"),
    ("AGENT_STUDIO_OPENAI_MODEL", ("backend", "benchmark_worker"), "gpt-6-astra", "gpt-6.3-astra", "gpt-6.1-sol"),
    ("AGENT_STUDIO_REASONING_EFFORT", ("backend", "benchmark_worker"), "medium", "high", "low"),
    ("PAPER_RUN_MAX_WALL_SECONDS", ("backend",), "3600", "1800", "2400"),
    ("PAPER_RUN_MAX_COST_USD", ("backend",), "15.0", "9.5", "20.0"),
    ("BUILDER_PATCH_MAX_UPDATES", ("backend", "benchmark_worker"), "50", "75", "60"),
    ("AGR_ALLELE_QUERY_TIMEOUT_MS", ("backend", "benchmark_worker"), "15000", "20000", "25000"),
    ("AGR_ALLELE_REFERENCE_DEFAULT_LIMIT", ("backend", "benchmark_worker"), "50", "35", "25"),
    ("AGR_ALLELE_REFERENCE_MAX_LIMIT", ("backend", "benchmark_worker"), "200", "150", "120"),
    ("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_NOTES", ("backend", "benchmark_worker"), "3", "5", "4"),
    ("AGR_ALLELE_MUTATION_DESCRIPTION_MAX_CHARS", ("backend", "benchmark_worker"), "1000", "1500", "800"),
    ("ALLELE_MAX_CITED_REFERENCES", ("backend", "benchmark_worker"), "10", "12", "8"),
    ("MAIN_LOOP_LAG_CHECK_INTERVAL_SECONDS", ("backend",), "1.0", "0.5", "0.25"),
    ("MAIN_LOOP_LAG_WARN_MS", ("backend",), "100.0", "200.0", "150.0"),
    ("AGENT_CONTEXT_CAPACITY_HEADROOM_TOKENS", ("backend", "benchmark_worker"), "20000", "11000", "12000"),
    ("STABLE_PROMPTS_LAYOUT_U_ENABLED", ("backend", "benchmark_worker"), "true", "false", "true"),
    ("LANGFUSE_TIMEOUT", ("backend", "benchmark_worker"), "5", "9", "13"),
    ("LANGFUSE_OTEL_MAX_BATCH_SIZE_BYTES", ("backend", "benchmark_worker"), "67108864", "33554432", "0"),
    ("WEAVIATE_CHUNK_FETCH_PAGE_SIZE", ("backend", "benchmark_worker"), "250", "40", "60"),
    ("VITE_QUERY_STALE_TIME_MS", ("frontend",), "30000", "7500", "12000"),
    ("AUTH_RETURN_PATH_COOKIE_MAX_CHARS", ("backend",), "2048", "1536", "1024"),
    ("VITE_AUTH_RETURN_PATH_COOKIE_MAX_CHARS", ("frontend",), "2048", "1536", "1024"),
    ("VITE_AUTH_RETURN_PATH_SESSION_MAX_CHARS", ("frontend",), "16384", "24576", "8192"),
    ("VITE_PAPER_FILES_PENDING_POLL_INTERVAL_MS", ("frontend",), "15000", "8123", "9500"),
    ("WEAVIATE_IMPORT_VERIFY_TIMEOUT_SECONDS", ("backend", "benchmark_worker"), "2", "4", "3"),
    ("WEAVIATE_IMPORT_VERIFY_INTERVAL_SECONDS", ("backend", "benchmark_worker"), "0.1", "0.5", "0.25"),
    ("WORKSPACE_CV_CACHE_TTL_SECONDS", ("backend",), "300", "30", "60"),
    ("WORKSPACE_CV_QUERY_TIMEOUT_SECONDS", ("backend",), "10", "6", "5"),
    ("WORKSPACE_TYPEAHEAD_ENABLED", ("backend",), "true", "false", "true"),
    ("WORKSPACE_TYPEAHEAD_MIN_QUERY_CHARS", ("backend",), "3", "2", "4"),
    ("WORKSPACE_TYPEAHEAD_MAX_RESULTS", ("backend",), "15", "12", "10"),
    ("WORKSPACE_TYPEAHEAD_VERIFY_MAX_RESULTS", ("backend",), "2", "4", "3"),
    ("WORKSPACE_TYPEAHEAD_SEARCH_CONCURRENCY", ("backend",), "8", "6", "4"),
    ("WORKSPACE_TYPEAHEAD_VERIFY_CONCURRENCY", ("backend",), "4", "3", "2"),
    ("WORKSPACE_TYPEAHEAD_ACQUIRE_TIMEOUT_MS", ("backend",), "150", "100", "75"),
    ("WORKSPACE_TYPEAHEAD_CONNECT_TIMEOUT_MS", ("backend",), "500", "400", "250"),
    ("WORKSPACE_TYPEAHEAD_READ_TIMEOUT_MS", ("backend",), "1500", "1200", "800"),
    ("WORKSPACE_TYPEAHEAD_TOKEN_TIMEOUT_MS", ("backend",), "3000", "2200", "1800"),
    ("WORKSPACE_TYPEAHEAD_TOKEN_REFRESH_SKEW_SECONDS", ("backend",), "60", "90", "120"),
    ("WORKSPACE_TYPEAHEAD_DB_POOL_SIZE", ("backend",), "4", "3", "2"),
    ("WORKSPACE_TYPEAHEAD_DB_POOL_TIMEOUT_MS", ("backend",), "250", "200", "125"),
    ("WORKSPACE_TYPEAHEAD_DB_STATEMENT_TIMEOUT_MS", ("backend",), "750", "600", "400"),
    ("WORKSPACE_TYPEAHEAD_TOKEN_TTL_SECONDS", ("backend",), "600", "450", "300"),
    ("WORKSPACE_TYPEAHEAD_DEBOUNCE_MS", ("backend",), "300", "200", "150"),
    ("WORKSPACE_TYPEAHEAD_MAX_SYNONYMS", ("backend",), "5", "4", "3"),
    ("WORKSPACE_TYPEAHEAD_MAX_QUERY_CHARS", ("backend",), "256", "200", "120"),
    ("WORKSPACE_TYPEAHEAD_MAX_SCOPE_CHOICE_CHARS", ("backend",), "128", "96", "64"),
    ("CONNECTIONS_HEALTH_SNAPSHOT_TTL_SECONDS", ("backend",), "45", "7.5", "8.5"),
    ("TOOL_PAGE_DEFAULT_LIMIT", ("backend",), "20", "987654321", "7"),
    ("TOOL_PAGE_MAX_LIMIT", ("backend",), "50", "987654321", "25"),
)
for path in (*defaults, env_file_only, *host_overrides):
    services = json.loads(Path(path).read_text())["services"]
    assert services["weaviate"]["environment"]["AUTOSCHEMA_ENABLED"] == "false", path
    if path == defaults[0]:
        assert services["backend"]["pids_limit"] == 256
    elif path == env_file_only:
        assert services["backend"]["pids_limit"] == 300
    elif path == host_overrides[0]:
        assert services["backend"]["pids_limit"] == 320
    for key, consumers, default, file_value, host_value in settings:
        if path in defaults:
            expected = default
        elif path == env_file_only:
            expected = file_value
        else:
            expected = host_value
        for service in consumers:
            actual = services[service]["environment"].get(key)
            assert actual == expected, f"{path}: {service}.{key}: {actual!r} != {expected!r}"
PY

# Exercise every review limit in both consumers and both supported deployments.
python3 - "${review_limit_contract}" "${default_rendered_file}" "${development_rendered_file}" \
  "${rendered_file}" "${development_override_file}" <<'PY'
import json
from pathlib import Path
import sys

settings = [line.split("|") for line in Path(sys.argv[1]).read_text().splitlines()
            if line and not line.startswith("#")]
assert len(settings) == 14
# Empty defaults are deliberately uncapped; explicit positive overrides must
# reach both consumers in the actual rendered development/production config.
for index, path in enumerate(sys.argv[2:]):
    services = json.loads(Path(path).read_text())["services"]
    for key, default, override in settings:
        expected = default if index < 2 else override
        for service in ("backend", "benchmark_worker"):
            actual = services[service]["environment"].get(key)
            assert str(actual) == expected, f"{path}: {service}.{key}: {actual!r} != {expected}"
PY

# Exercise every fan-out extraction setting in both consumers and both deployments.
python3 - "${fanout_contract}" "${default_rendered_file}" "${development_rendered_file}" \
  "${rendered_file}" "${development_override_file}" <<'PY'
import json
from pathlib import Path
import sys

settings = [line.split("|") for line in Path(sys.argv[1]).read_text().splitlines()
            if line and not line.startswith("#")]
assert len(settings) == 7
for index, path in enumerate(sys.argv[2:]):
    services = json.loads(Path(path).read_text())["services"]
    for key, default, override in settings:
        expected = default if index < 2 else override
        for service in ("backend", "benchmark_worker"):
            actual = services[service]["environment"].get(key)
            assert str(actual) == expected, f"{path}: {service}.{key}: {actual!r} != {expected}"
PY

# Exercise every model-call retry setting in both consumers and both deployments.
python3 - "${model_retry_contract}" "${default_rendered_file}" "${development_rendered_file}" \
  "${rendered_file}" "${development_override_file}" <<'PY'
import json
from pathlib import Path
import sys

settings = [line.split("|") for line in Path(sys.argv[1]).read_text().splitlines()
            if line and not line.startswith("#")]
assert len(settings) == 4
for index, path in enumerate(sys.argv[2:]):
    services = json.loads(Path(path).read_text())["services"]
    for key, default, override in settings:
        expected = default if index < 2 else override
        for service in ("backend", "benchmark_worker"):
            actual = services[service]["environment"].get(key)
            assert str(actual) == expected, f"{path}: {service}.{key}: {actual!r} != {expected}"
PY

# Exercise validation prefetch, Decisions fast-path, and vocabulary subset scan settings
# in both backend and benchmark_worker across both production and development Compose files.
python3 - "${default_rendered_file}" "${development_rendered_file}" \
  "${rendered_file}" "${development_override_file}" <<'PY'
import json
from pathlib import Path
import sys

settings = [
    ("VALIDATION_PREFETCH_ENABLED", "true", "false"),
    ("VALIDATION_FAST_PATH_MODE", "enforce", "shadow"),
    ("VALIDATION_FAST_PATH_ON_DEMAND_PREFETCH_ENABLED", "true", "false"),
    ("VALIDATION_FAST_PATH_DUAL_ORDER_ENABLED", "true", "false"),
    ("VALIDATION_FAST_PATH_MAX_CANDIDATES", "25", "3"),
    ("VALIDATION_FAST_PATH_MIN_WINNER_MATCH", "0.90", "0.92"),
    ("VALIDATION_FAST_PATH_MIN_RUNNER_UP_MARGIN", "0.40", "0.45"),
    ("VALIDATION_FAST_PATH_MAX_RUNNER_UP_MATCH", "0.30", "0.25"),
    ("VALIDATION_FAST_PATH_MIN_WINNER_CHOICE", "0.85", "0.88"),
    ("VALIDATION_FAST_PATH_MAX_RISK", "0.10", "0.04"),
    ("VALIDATION_FAST_PATH_MIN_CORROBORATION", "0.85", "0.88"),
    ("VALIDATION_FAST_PATH_MIN_REASON_CHOICE", "0.60", "0.65"),
    ("VALIDATION_FAST_PATH_TIMEOUT_SECONDS", "10.0", "14.5"),
    ("VALIDATION_FAST_PATH_MAX_RETRIES", "1", "2"),
    ("VALIDATION_FAST_PATH_MAX_CONCURRENCY", "8", "4"),
    ("VALIDATION_FAST_PATH_MAX_INPUT_CHARS", "80000", "18000"),
    ("AGR_VOCABULARY_SUBSET_SCAN_LIMIT", "500", "250"),
]
for index, path in enumerate(sys.argv[1:]):
    services = json.loads(Path(path).read_text())["services"]
    for key, default, override in settings:
        expected = default if index < 2 else override
        for service in ("backend", "benchmark_worker"):
            actual = services[service]["environment"].get(key)
            assert str(actual) == expected, f"{path}: {service}.{key}: {actual!r} != {expected!r}"
PY

# Exercise every auth refresh cookie setting in backend, trace_review_backend, and standalone TraceReview compose.
standalone_tr_default="${temp_dir}/standalone-tr-default.json"
standalone_tr_override="${temp_dir}/standalone-tr-override.json"
docker compose --env-file "${default_env_file}" -f "${repo_root}/trace_review/docker-compose.yml" \
  config --format json >"${standalone_tr_default}"
SENTRY_ALLOW_INSECURE_DSN=true docker compose --env-file "${env_file}" -f "${repo_root}/trace_review/docker-compose.yml" \
  config --format json >"${standalone_tr_override}"
python3 - "${default_rendered_file}" "${development_rendered_file}" "${standalone_tr_default}" \
  "${rendered_file}" "${development_override_file}" "${standalone_tr_override}" <<'PY'
import json
from pathlib import Path
import sys

settings = [
    ("AUTH_REFRESH_COOKIE_KEYS", "", "primary-key,previous-key"),
    ("AUTH_REFRESH_COOKIE_KEY", "", "single-override-key"),
    ("AUTH_REFRESH_COOKIE_MAX_AGE_SECONDS", "2592000", "1209600"),
    ("AUTH_PROACTIVE_REFRESH_WINDOW_SECONDS", "1800", "900"),
]
backend_timeout_settings = [
    ("AGENT_STUDIO_ENDPOINT_TIMEOUT_SECONDS", "30", "75"),
    ("AGENT_STUDIO_TRACE_TOOL_TIMEOUT_SECONDS", "45", "90"),
    ("ABC_TOPIC_TAG_SUBMISSION_ENABLED", "false", "true"),
    ("ABC_TOPIC_TAG_SUBMISSION_BASE_URL", "", "https://literature.example.org"),
    ("ABC_TOPIC_TAG_SUBMISSION_TIMEOUT_SECONDS", "20", "35"),
    ("ABC_TOPIC_TAG_SOURCE_IDS_JSON", "", '{"WB": 242}'),
]
trace_review_operational_settings = [
    ("TRACE_REVIEW_TOOL_ROLLUP_FAILED_LIMIT", "25", "12"),
    ("TRACE_REVIEW_TOOL_ROLLUP_ERROR_SNIPPET_MAX_CHARS", "200", "120"),
    ("TRACE_REVIEW_TOOL_ROLLUP_GROUP_LIMIT", "50", "15"),
    ("TRACE_REVIEW_SINGLE_FLIGHT_WAIT_TIMEOUT_SECONDS", "60", "42.5"),
]
for index, path in enumerate(sys.argv[1:]):
    services = json.loads(Path(path).read_text())["services"]
    is_standalone = index in (2, 5)
    is_default = index < 3
    if is_standalone:
        assert services["backend"]["environment"]["SENTRY_ALLOW_INSECURE_DSN"] == ("false" if index == 2 else "true")
    target_services = ("backend",) if is_standalone else ("backend", "trace_review_backend")
    for key, default, override in settings:
        expected = default if is_default else override
        for service in target_services:
            actual = services[service]["environment"].get(key)
            assert str(actual) == expected, f"{path}: {service}.{key}: {actual!r} != {expected!r}"
    if not is_standalone:
        for key, default, override in backend_timeout_settings:
            expected = default if is_default else override
            actual = services["backend"]["environment"].get(key)
            assert str(actual) == expected, f"{path}: backend.{key}: {actual!r} != {expected!r}"
    tr_service = "backend" if is_standalone else "trace_review_backend"
    for key, default, override in trace_review_operational_settings:
        expected = default if is_default else override
        actual = services[tr_service]["environment"].get(key)
        assert str(actual) == expected, f"{path}: {tr_service}.{key}: {actual!r} != {expected!r}"
PY

python3 - "${repo_root}" <<'PY'
from pathlib import Path
import re
import sys

repo_root = Path(sys.argv[1])
doc_paths = [repo_root / "README.md"]
for docs_root in (repo_root / "config", repo_root / "docs", repo_root / "packages"):
    doc_paths.extend(docs_root.rglob("*.md"))
for doc_path in doc_paths:
    text = doc_path.read_text(encoding="utf-8")
    for command_block in re.findall(r"```(?:bash|sh)\s*(.*?)```", text, re.DOTALL):
        if "docker-compose.production.yml" not in command_block:
            continue
        if re.search(r"\b(?:up|start|restart)\b", command_block):
            raise AssertionError(
                f"{doc_path} documents an unvalidated production Compose operation"
            )
PY

unsafe_environment="${temp_dir}/unsafe-environment.json"
render_with_override \
  "${fixture_dir}/production-compose-unsafe-environment.yml" \
  "${unsafe_environment}"
assert_rejected_with "${unsafe_environment}" "${frontend_build_metadata_file}" \
  'backend.AUTH_PROVIDER' \
  'backend.AGR_PACKAGE_ENV_BOOTSTRAP_MODE' \
  'benchmark_worker.AGR_PACKAGE_ENV_BOOTSTRAP_MODE' \
  'backend.DEBUG' \
  'backend.DEV_MODE' \
  'backend.SECURE_COOKIES' \
  'backend.HEALTH_CHECK_STRICT_MODE' \
  'backend.HEALTH_CHECK_REQUIRE_EXTERNAL_VALIDATION_DEPS' \
  'backend.HEALTH_CHECK_REQUIRE_LITERATURE_DB' \
  'trace_review_backend.DEV_MODE' \
  'trace_review_backend.SECURE_COOKIES' \
  'weaviate.AUTHENTICATION_ANONYMOUS_ACCESS_ENABLED' \
  'weaviate.AUTHENTICATION_APIKEY_ENABLED' \
  'weaviate.AUTHENTICATION_APIKEY_ALLOWED_KEYS' \
  'weaviate.AUTHENTICATION_APIKEY_USERS' \
  'weaviate.AUTHORIZATION_ADMINLIST_USERS'

unsafe_images="${temp_dir}/unsafe-images-and-ports.json"
render_with_override \
  "${fixture_dir}/production-compose-unsafe-images-and-ports.yml" \
  "${unsafe_images}"
assert_rejected_with "${unsafe_images}" "${frontend_build_metadata_file}" \
  'backend.image must use a vX.Y.Z or sha-<shortsha> tag' \
  'frontend.image must use a vX.Y.Z or sha-<shortsha> tag' \
  'trace_review_backend.image must use a vX.Y.Z or sha-<shortsha> tag' \
  'postgres.image must not use the mutable latest tag' \
  'postgres.image must be pinned by digest' \
  'weaviate must not publish data ports in production'

assert_rejected_with "${rendered_file}" "${unsafe_frontend_build_metadata_file}" \
  'frontend image must be compiled with vite_dev_mode=false'

# Explicit blank AGR_PACKAGE_ENV_BOOTSTRAP_MODE= must render blank (no silent default)
# and be rejected by production preflight on both backend and benchmark_worker.
blank_mode_env="${temp_dir}/blank-mode.env"
blank_mode_rendered="${temp_dir}/blank-mode.json"
cp "${default_env_file}" "${blank_mode_env}"
printf 'AGR_PACKAGE_ENV_BOOTSTRAP_MODE=\n' >>"${blank_mode_env}"
docker compose --env-file "${blank_mode_env}" -f "${compose_file}" \
  config --format json >"${blank_mode_rendered}"
python3 - "${blank_mode_rendered}" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
for service in ("backend", "benchmark_worker"):
    assert services[service]["environment"]["AGR_PACKAGE_ENV_BOOTSTRAP_MODE"] == "", service
PY
assert_rejected_with "${blank_mode_rendered}" "${frontend_build_metadata_file}" \
  'backend.AGR_PACKAGE_ENV_BOOTSTRAP_MODE' \
  'benchmark_worker.AGR_PACKAGE_ENV_BOOTSTRAP_MODE'

# Verify AWS S3 default mode omits the local minio service and supports IMDSv2 IAM role auth.
python3 - "${default_rendered_file}" <<'PY'
import json
import sys

config = json.load(open(sys.argv[1], encoding="utf-8"))
services = config["services"]
assert "minio" not in services, "default production Compose must not start a local minio service"
for service_name in ("langfuse", "langfuse-worker"):
    env = services[service_name]["environment"]
    assert env["LANGFUSE_S3_EVENT_UPLOAD_BUCKET"] == "test-langfuse-s3-bucket", service_name
    assert env["LANGFUSE_S3_EVENT_UPLOAD_REGION"] == "us-east-1", service_name
    assert env["LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT"] == "", service_name
    assert env["LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID"] == "", service_name
    assert env["LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY"] is None, service_name
    assert env["LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE"] == "false", service_name
    assert env["LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT"] == "", service_name
    assert env["LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE"] == "false", service_name
    assert env["LANGFUSE_S3_BATCH_EXPORT_ENDPOINT"] == "", service_name
    assert env["LANGFUSE_S3_BATCH_EXPORT_EXTERNAL_ENDPOINT"] == "", service_name
    assert env["LANGFUSE_S3_BATCH_EXPORT_FORCE_PATH_STYLE"] == "false", service_name
PY

# Verify opt-in local-s3 Compose profile renders the pinned RustFS service and passes preflight.
local_s3_env="${temp_dir}/local-s3.env"
local_s3_rendered="${temp_dir}/local-s3.json"
cp "${default_env_file}" "${local_s3_env}"
cat >>"${local_s3_env}" <<'ENV'
COMPOSE_PROFILES=local-s3
MINIO_ROOT_USER=minio
MINIO_ROOT_PASSWORD=test-local-s3-secret
LANGFUSE_S3_EVENT_UPLOAD_BUCKET=langfuse
LANGFUSE_S3_EVENT_UPLOAD_REGION=auto
LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT=http://minio:9000
LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID=minio
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=test-local-s3-secret
LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE=true
LANGFUSE_S3_MEDIA_UPLOAD_BUCKET=langfuse
LANGFUSE_S3_MEDIA_UPLOAD_REGION=auto
LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT=http://minio:9000
LANGFUSE_S3_MEDIA_UPLOAD_ACCESS_KEY_ID=minio
LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=test-local-s3-secret
LANGFUSE_S3_MEDIA_UPLOAD_FORCE_PATH_STYLE=true
ENV
docker compose --env-file "${local_s3_env}" -f "${compose_file}" \
  config --format json >"${local_s3_rendered}"
python3 - "${local_s3_rendered}" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
assert "minio" in services, "local-s3 profile must enable the minio service"
assert "reranker-transformers" not in services
assert "@sha256:" in services["minio"]["image"]
assert not services["minio"].get("ports")
assert services["minio"]["environment"]["RUSTFS_SECRET_KEY"] == "test-local-s3-secret"
assert services["minio"]["environment"]["RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS"] == "60"
assert any(
    volume.get("source") == "langfuse_rustfs_data" and volume.get("target") == "/data"
    for volume in services["minio"].get("volumes", [])
)
PY
"${preflight}" --env-file "${local_s3_env}" --config-json "${local_s3_rendered}" \
  --frontend-build-metadata-json "${frontend_build_metadata_file}"

# Verify RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS override reaches both dev and prod local-s3 renders.
local_s3_timeout_rendered="${temp_dir}/local-s3-timeout.json"
dev_timeout_rendered="${temp_dir}/dev-timeout.json"
RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS=95 docker compose --env-file "${local_s3_env}" -f "${compose_file}" \
  config --format json >"${local_s3_timeout_rendered}"
RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS=95 AGR_DEV_ENV_FILE="${development_env_file}" docker compose \
  --env-file "${development_env_file}" -f "${repo_root}/docker-compose.yml" \
  config --format json >"${dev_timeout_rendered}"
python3 - "${local_s3_timeout_rendered}" "${dev_timeout_rendered}" <<'PY'
import json
import sys

for path in sys.argv[1:]:
    services = json.load(open(path, encoding="utf-8"))["services"]
    assert services["minio"]["environment"]["RUSTFS_BOOTSTRAP_TIMEOUT_SECONDS"] == "95", path
PY

# Verify AWS S3 + local-reranker profile starts reranker-transformers without minio.
aws_reranker_env="${temp_dir}/aws-reranker.env"
aws_reranker_rendered="${temp_dir}/aws-reranker.json"
cp "${default_env_file}" "${aws_reranker_env}"
printf 'COMPOSE_PROFILES=local-reranker\n' >>"${aws_reranker_env}"
docker compose --env-file "${aws_reranker_env}" -f "${compose_file}" \
  config --format json >"${aws_reranker_rendered}"
python3 - "${aws_reranker_rendered}" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
assert "minio" not in services, "local-reranker alone must not enable minio"
assert "reranker-transformers" in services, "local-reranker must enable reranker-transformers"
PY
"${preflight}" --env-file "${aws_reranker_env}" --config-json "${aws_reranker_rendered}" \
  --frontend-build-metadata-json "${frontend_build_metadata_file}"

# Verify combined local-s3,local-reranker profile enables both services cleanly.
combined_profiles_env="${temp_dir}/local-s3-and-reranker.env"
combined_profiles_rendered="${temp_dir}/local-s3-and-reranker.json"
sed 's/^COMPOSE_PROFILES=local-s3$/COMPOSE_PROFILES=local-s3,local-reranker/' \
  "${local_s3_env}" >"${combined_profiles_env}"
docker compose --env-file "${combined_profiles_env}" -f "${compose_file}" \
  config --format json >"${combined_profiles_rendered}"
python3 - "${combined_profiles_rendered}" <<'PY'
import json
import sys

services = json.load(open(sys.argv[1], encoding="utf-8"))["services"]
assert "minio" in services, "combined profiles must enable minio"
assert "reranker-transformers" in services, "combined profiles must enable reranker-transformers"
PY
"${preflight}" --env-file "${combined_profiles_env}" --config-json "${combined_profiles_rendered}" \
  --frontend-build-metadata-json "${frontend_build_metadata_file}"

# Reject stale http://minio:9000 endpoint when local-s3 profile is not enabled.
stale_minio_env="${temp_dir}/stale-minio.env"
stale_minio_rendered="${temp_dir}/stale-minio.json"
cp "${default_env_file}" "${stale_minio_env}"
cat >>"${stale_minio_env}" <<'ENV'
LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT=http://minio:9000
LANGFUSE_S3_EVENT_UPLOAD_ACCESS_KEY_ID=minio
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=test-local-s3-secret
ENV
docker compose --env-file "${stale_minio_env}" -f "${compose_file}" \
  config --format json >"${stale_minio_rendered}"
assert_rejected_with "${stale_minio_rendered}" "${frontend_build_metadata_file}" \
  'langfuse.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT points to local minio service' \
  'langfuse-worker.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT points to local minio service'

# Reject local-s3 profile when MINIO_ROOT_PASSWORD is missing or endpoints/path-style are unset.
missing_minio_pw_env="${temp_dir}/missing-minio-pw.env"
missing_minio_pw_rendered="${temp_dir}/missing-minio-pw.json"
cp "${default_env_file}" "${missing_minio_pw_env}"
printf 'COMPOSE_PROFILES=local-s3\n' >>"${missing_minio_pw_env}"
docker compose --env-file "${missing_minio_pw_env}" -f "${compose_file}" \
  config --format json >"${missing_minio_pw_rendered}"
assert_rejected_with "${missing_minio_pw_rendered}" "${frontend_build_metadata_file}" \
  'minio.RUSTFS_SECRET_KEY (MINIO_ROOT_PASSWORD)' \
  'langfuse.LANGFUSE_S3_EVENT_UPLOAD_ENDPOINT must target http://minio:9000' \
  'langfuse.LANGFUSE_S3_MEDIA_UPLOAD_ENDPOINT must target http://minio:9000 or an explicit https:// URL'

# Reject local-s3 profile when FORCE_PATH_STYLE is false.
path_style_false_env="${temp_dir}/path-style-false.env"
path_style_false_rendered="${temp_dir}/path-style-false.json"
sed 's/^LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE=true$/LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE=false/' \
  "${local_s3_env}" >"${path_style_false_env}"
docker compose --env-file "${path_style_false_env}" -f "${compose_file}" \
  config --format json >"${path_style_false_rendered}"
assert_rejected_with "${path_style_false_rendered}" "${frontend_build_metadata_file}" \
  'langfuse.LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE must render as true' \
  'langfuse-worker.LANGFUSE_S3_EVENT_UPLOAD_FORCE_PATH_STYLE must render as true'

# Reject missing LANGFUSE_S3_EVENT_UPLOAD_BUCKET and LANGFUSE_S3_MEDIA_UPLOAD_BUCKET.
missing_bucket_env="${temp_dir}/missing-bucket.env"
missing_bucket_rendered="${temp_dir}/missing-bucket.json"
grep -Ev '^LANGFUSE_S3_(EVENT|MEDIA)_UPLOAD_BUCKET=' "${default_env_file}" >"${missing_bucket_env}"
docker compose --env-file "${missing_bucket_env}" -f "${compose_file}" \
  config --format json >"${missing_bucket_rendered}"
assert_rejected_with "${missing_bucket_rendered}" "${frontend_build_metadata_file}" \
  'langfuse.LANGFUSE_S3_EVENT_UPLOAD_BUCKET' \
  'langfuse-worker.LANGFUSE_S3_EVENT_UPLOAD_BUCKET' \
  'langfuse.LANGFUSE_S3_MEDIA_UPLOAD_BUCKET' \
  'langfuse-worker.LANGFUSE_S3_MEDIA_UPLOAD_BUCKET'

# Reject env-file config.py keys that docker-compose.production.yml fails to forward.
unforwarded_env="${temp_dir}/unforwarded-config-key.env"
cp "${env_file}" "${unforwarded_env}"
printf 'FLOW_CHAT_MAX_ROWS=50\n' >>"${unforwarded_env}"
unforwarded_out="${temp_dir}/unforwarded-preflight.out"
if "${preflight}" --env-file "${unforwarded_env}" --config-json "${rendered_file}" \
  --frontend-build-metadata-json "${frontend_build_metadata_file}" >"${unforwarded_out}" 2>&1; then
  echo "Expected production preflight to reject unforwarded config.py env key FLOW_CHAT_MAX_ROWS" >&2
  exit 1
fi
grep -Fq 'env-file key FLOW_CHAT_MAX_ROWS is read by backend config' "${unforwarded_out}" || {
  echo "Expected unforwarded FLOW_CHAT_MAX_ROWS diagnostic in preflight output:" >&2
  cat "${unforwarded_out}" >&2
  exit 1
}

echo "Production Compose render-backed contract tests passed"
