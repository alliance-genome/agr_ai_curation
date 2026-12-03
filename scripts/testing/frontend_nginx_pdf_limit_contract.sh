#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/../.." && pwd)"
image_tag=""
build_image=true
if (( $# == 2 )) && [[ "$1" == "--image" && -n "$2" && "$2" != -* ]]; then
  image_tag="$2"
  build_image=false
elif (( $# != 0 )); then
  echo "Usage: $0 [--image PREBUILT_IMAGE]" >&2
  exit 2
fi

if [[ "${build_image}" == true ]]; then
  image_tag="agr-ai-curation-frontend-nginx-contract:${GITHUB_RUN_ID:-local-$$}"
  cleanup() {
    docker image rm -f "${image_tag}" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT
  docker build --target nginx-runtime-base --tag "${image_tag}" "${repo_root}/frontend"
else
  # CI owns the cached image; refuse a missing image instead of rebuilding it.
  docker image inspect "${image_tag}" >/dev/null
fi

assert_rendered_limit() {
  local expected_bytes="$1"
  shift
  local rendered
  rendered="$(docker run --rm "$@" "${image_tag}" nginx -T 2>&1)"
  grep -Fq "client_max_body_size ${expected_bytes};" <<<"${rendered}"
}

assert_rejected_value() {
  local value="$1"
  local expected_message="$2"
  local output
  if output="$(
    docker run --rm \
      --env "PDF_MAX_FILE_SIZE_BYTES=${value}" \
      "${image_tag}" nginx -t 2>&1
  )"; then
    echo "Expected PDF_MAX_FILE_SIZE_BYTES=${value} to be rejected" >&2
    return 1
  fi
  grep -Fq "${expected_message}" <<<"${output}"
}

assert_nginx_variables_survive_rendering() {
  local rendered
  rendered="$(docker run --rm --env host=must-not-render "${image_tag}" nginx -T 2>&1)"
  # These assertions intentionally match literal Nginx variables after envsubst.
  # shellcheck disable=SC2016
  grep -Fq 'proxy_set_header Host $host;' <<<"${rendered}"
  # shellcheck disable=SC2016
  grep -Fq 'try_files $uri $uri/ /index.html;' <<<"${rendered}"
}

assert_runtime_config_override() {
  local expected_value='quoted "value" C:\path\'
  local runtime_config round_trip_value
  runtime_config="$(docker run --rm \
    --env VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS=7 \
    --env VITE_CHAT_STREAM_RECOVERY_DELAY_MS=2500 \
    --env VITE_DEV_MODE=true \
    --env FRONTEND_RUNTIME_CONFIG_KEYS='VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS VITE_CHAT_STREAM_RECOVERY_DELAY_MS VITE_REUSABLE_BOUNDARY_CHECK' \
    --env "VITE_REUSABLE_BOUNDARY_CHECK=${expected_value}" \
    --entrypoint /bin/sh \
    "${image_tag}" \
    -c '/docker-entrypoint.d/10-generate-runtime-config.sh && cat /usr/share/nginx/html/runtime-config.js')"
  grep -Fq '"VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS": "7"' <<<"${runtime_config}"
  grep -Fq '"VITE_CHAT_STREAM_RECOVERY_DELAY_MS": "2500"' <<<"${runtime_config}"
  ! grep -Fq 'VITE_DEV_MODE' <<<"${runtime_config}"
  grep -Fq 'window.__APP_RUNTIME_CONFIG__ = Object.freeze({' <<<"${runtime_config}"
  node --check <<<"${runtime_config}"
  round_trip_value="$(node -e '
    global.window = {};
    eval(require("fs").readFileSync(0, "utf8"));
    process.stdout.write(window.__APP_RUNTIME_CONFIG__.VITE_REUSABLE_BOUNDARY_CHECK);
  ' <<<"${runtime_config}")"
  [[ "${round_trip_value}" == "${expected_value}" ]]
}

assert_baked_runtime_config_allowlist() {
  local runtime_config
  runtime_config="$(docker run --rm \
    --env VITE_DEV_MODE=true \
    --entrypoint /bin/sh \
    "${image_tag}" \
    -c '/docker-entrypoint.d/10-generate-runtime-config.sh && cat /usr/share/nginx/html/runtime-config.js')"
  grep -Fq '"VITE_CHAT_STREAM_RECOVERY_MAX_ATTEMPTS": "3"' <<<"${runtime_config}"
  grep -Fq '"VITE_CHAT_STREAM_RECOVERY_DELAY_MS": "1000"' <<<"${runtime_config}"
  ! grep -Fq 'VITE_DEV_MODE' <<<"${runtime_config}"
}

assert_runtime_config_rejected() {
  local allowlist="$1"
  local expected_message="$2"
  local output
  if output="$(docker run --rm \
    --env "FRONTEND_RUNTIME_CONFIG_KEYS=${allowlist}" \
    --entrypoint /bin/sh \
    "${image_tag}" \
    -c '/docker-entrypoint.d/10-generate-runtime-config.sh' 2>&1)"; then
    echo "Expected frontend runtime configuration to be rejected" >&2
    return 1
  fi
  grep -Fq "${expected_message}" <<<"${output}"
}

# Exercise nginx inheritance, internal redirects and proxying with actual HTTP
# responses. Docker DNS resolves both upstreams inside this isolated network.
assert_response_headers() (
  local network="frontend-nginx-contract-$$"
  docker network create "${network}" >/dev/null
  trap 'docker network rm "${network}" >/dev/null' EXIT
  docker run --rm -i --network "${network}" --network-alias backend --network-alias admin-cost \
    --volume "${repo_root}/frontend/nginx.cost.conf:/etc/nginx/conf.d/cost.conf:ro" \
    --entrypoint /bin/sh "${image_tag}" -es <<'CONTRACT'
mkdir -p /usr/share/nginx/html/pdfjs/web /usr/share/nginx/html/cost
touch /usr/share/nginx/html/pdfjs/web/viewer.html /usr/share/nginx/html/pdfjs/web/viewer.mjs /usr/share/nginx/html/cost/cost.html
cat >/etc/nginx/conf.d/backend.conf <<'NGINX'
server {
    listen 8000;
    location / { return 200 'ok'; }
    location = /api/admin/cost/access {
        if ($http_cookie = "") { return 401; }
        return 204;
    }
}
NGINX
/docker-entrypoint.sh nginx
headers() { curl -sSI -H "Cookie: ${2:-}" "http://localhost$1" | tr -d '\r'; }
require_header() {
  if ! grep -Fxq "$1" <<EOF
$response
EOF
  then
    echo "Missing expected header: $1" >&2
    echo "$response" >&2
    exit 1
  fi
}

main="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' data:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
viewer="default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self' data:; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
cost="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'self'"
for path in / /runtime-config.js /pdfjs/web/viewer.html /pdfjs/web/viewer.mjs /api/chat/test; do
  response="$(headers "$path")"
  require_header 'HTTP/1.1 200 OK'
  case "$path" in
    /pdfjs/*) require_header "Content-Security-Policy: $viewer" ;;
    *) require_header "Content-Security-Policy: $main" ;;
  esac
  case "$path" in
    /runtime-config.js) require_header 'Cache-Control: no-store' ;;
    *.mjs) require_header 'Cache-Control: no-cache'; require_header 'Content-Type: application/javascript' ;;
  esac
  require_header 'X-Frame-Options: SAMEORIGIN'
  require_header 'X-XSS-Protection: 1; mode=block'
  require_header 'X-Content-Type-Options: nosniff'
  require_header 'Referrer-Policy: no-referrer-when-downgrade'
done
for path in /docs /docs/oauth2-redirect; do
  response="$(headers "$path")"
  require_header 'HTTP/1.1 200 OK'
  case "$path" in
    /docs) pattern="script-src https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js 'sha256-" ;;
    *) pattern="script-src 'sha256-" ;;
  esac
  echo "$response" | grep '^Content-Security-Policy:' | grep -Fq "$pattern"
done
for path in :8080/cost/ /cost/; do
  response="$(headers "$path" signed-in)"
  require_header 'HTTP/1.1 200 OK'
  require_header "Content-Security-Policy: $cost"
  require_header 'Cache-Control: no-store'
  response="$(headers "$path")"
  require_header 'HTTP/1.1 401 Unauthorized'
  require_header "Content-Security-Policy: $cost"
  require_header 'Cache-Control: no-store'
done
CONTRACT
)

assert_rendered_limit 524288000
assert_rendered_limit 629145600 --env PDF_MAX_FILE_SIZE_BYTES=629145600
assert_rendered_limit 2147483647 --env PDF_MAX_FILE_SIZE_BYTES=2147483647
assert_rendered_limit 0000000005 --env PDF_MAX_FILE_SIZE_BYTES=0000000005
assert_rejected_value malformed "must be a positive integer byte count"
assert_rejected_value 0 "must be greater than zero"
assert_rejected_value 2147483648 "must not exceed the persisted file-size capacity of 2147483647 bytes"
assert_rejected_value 999999999999999999999999999999999999 "must not exceed the persisted file-size capacity of 2147483647 bytes"
assert_nginx_variables_survive_rendering
assert_runtime_config_override
assert_baked_runtime_config_allowlist
assert_runtime_config_rejected '' 'frontend runtime config allowlist is required'
assert_runtime_config_rejected 'VITE_MISSING' 'Missing frontend runtime configuration value: VITE_MISSING'
assert_response_headers

echo "Frontend Nginx runtime contract tests passed"
