#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "${ROOT_DIR}"

REPORT_PATH="${AGENT_PR_GATE_REPORT:-file_outputs/ci/agent_pr_gate_report.json}"
mkdir -p "$(dirname "${REPORT_PATH}")"

BASE_REF="${GITHUB_BASE_REF:-main}"
TOOLS_VENV_HELPER="${ROOT_DIR}/scripts/utilities/ensure_python_tools_venv.sh"
DEFAULT_TOOLS_PYTHON="${ROOT_DIR}/.venv/bin/python"
if [[ -n "${AGENT_GATE_PYTHON_BIN:-}" ]]; then
  PYTHON_BIN="${AGENT_GATE_PYTHON_BIN}"
else
  if [[ ! -x "${DEFAULT_TOOLS_PYTHON}" && -x "${TOOLS_VENV_HELPER}" ]]; then
    bash "${TOOLS_VENV_HELPER}" --repo-root "${ROOT_DIR}" >/dev/null 2>&1 || true
  fi

  if [[ -x "${DEFAULT_TOOLS_PYTHON}" ]]; then
    PYTHON_BIN="${DEFAULT_TOOLS_PYTHON}"
  else
    PYTHON_BIN="python3"
  fi
fi
git fetch --no-tags --depth=200 origin "${BASE_REF}:refs/remotes/origin/${BASE_REF}" >/dev/null 2>&1 || true
if git rev-parse --verify "origin/${BASE_REF}" >/dev/null 2>&1; then
  DIFF_RANGE="origin/${BASE_REF}...HEAD"
elif git rev-parse --verify "${BASE_REF}" >/dev/null 2>&1; then
  MERGE_BASE="$(git merge-base "${BASE_REF}" HEAD)"
  DIFF_RANGE="${MERGE_BASE}...HEAD"
else
  ROOT_COMMIT="$(git rev-list --max-parents=0 HEAD | tail -n 1)"
  DIFF_RANGE="${ROOT_COMMIT}...HEAD"
fi

PASS_COUNT=0
FAIL_COUNT=0
CHECKS_TSV="$(mktemp)"
PR_BODY_FILE="$(mktemp)"
# Per-run check output files: a nested gate (the standalone-suites regression
# runs one in a sandbox) or a second gate on the same host must not share them.
GATE_OUT="$(mktemp)"
GATE_ERR="$(mktemp)"
printf '%s' "${AGENT_GATE_IGNORE_JUSTIFICATION:-}" > "${PR_BODY_FILE}"
trap 'rm -f "${CHECKS_TSV}" "${PR_BODY_FILE}" "${GATE_OUT}" "${GATE_ERR}"' EXIT

record_check() {
  local name="$1"
  local result="$2"
  local detail="$3"
  local status="${4:-}"

  if [[ -z "${status}" ]]; then
    if [[ "${result}" == "pass" ]]; then
      status="passed"
    else
      status="failed"
    fi
  fi

  if [[ "${result}" == "pass" ]]; then
    PASS_COUNT=$((PASS_COUNT + 1))
  else
    FAIL_COUNT=$((FAIL_COUNT + 1))
  fi

  printf "%s\t%s\t%s\t%s\n" \
    "${name}" \
    "${result}" \
    "${detail//$'\n'/ }" \
    "${status}" >> "${CHECKS_TSV}"
}

record_skip() {
  local name="$1"
  local detail="$2"
  record_check "${name}" "pass" "${detail}" "skipped"
}

run_check() {
  local name="$1"
  local cmd="$2"
  if bash -lc "${cmd}" >"${GATE_OUT}" 2>"${GATE_ERR}"; then
    record_check "${name}" "pass" "$(cat "${GATE_OUT}")"
  else
    local error_output
    error_output="$(cat "${GATE_ERR}")"
    if [[ -z "${error_output}" ]]; then
      error_output="$(cat "${GATE_OUT}")"
    fi
    record_check "${name}" "fail" "${error_output}"
  fi
}

changed_paths_in_scope() {
  git diff --name-only --diff-filter=ACMR "${DIFF_RANGE}" -- "$@" || true
}

summarize_changed_paths() {
  local changed_paths="$1"
  local -a paths=()
  local count=0

  mapfile -t paths <<<"${changed_paths}"
  count="${#paths[@]}"
  if (( count == 0 )); then
    printf 'none'
    return
  fi

  if (( count <= 5 )); then
    printf '%s' "${paths[*]}"
    return
  fi

  printf '%s ... (+%d more)' "${paths[*]:0:5}" "$((count - 5))"
}

summarize_output_tail() {
  local output="$1"

  printf '%s\n' "${output}" | awk '
    NF { lines[++count] = $0 }
    END {
      start = (count > 5) ? count - 4 : 1
      for (i = start; i <= count; i++) {
        if (lines[i] != "") {
          print lines[i]
        }
      }
    }
  '
}

run_path_scoped_check() {
  local name="$1"
  local cmd="$2"
  local scope_label="$3"
  shift 3

  local changed_paths
  changed_paths="$(changed_paths_in_scope "$@")"
  if [[ -z "${changed_paths}" ]]; then
    record_skip "${name}" "scope=${scope_label}; skipped because no relevant changed paths were detected"
    return
  fi

  local changed_summary
  changed_summary="$(summarize_changed_paths "${changed_paths}")"
  if bash -lc "${cmd}" >"${GATE_OUT}" 2>"${GATE_ERR}"; then
    local output
    local output_summary
    output="$(cat "${GATE_OUT}")"
    output_summary="$(summarize_output_tail "${output}")"
    if [[ -n "${output_summary}" ]]; then
      record_check "${name}" "pass" \
        "scope=${scope_label}; ran because changed paths: ${changed_summary}; suite summary: ${output_summary}"
    else
      record_check "${name}" "pass" "scope=${scope_label}; ran because changed paths: ${changed_summary}"
    fi
  else
    local error_output
    local error_summary
    error_output="$(cat "${GATE_ERR}")"
    if [[ -z "${error_output}" ]]; then
      error_output="$(cat "${GATE_OUT}")"
    fi
    error_summary="$(summarize_output_tail "${error_output}")"
    record_check "${name}" "fail" \
      "scope=${scope_label}; ran because changed paths: ${changed_summary}; suite summary: ${error_summary}"
  fi
}

# Keep these as fast-fail preflight checks in the gate so path-config mistakes
# surface before the heavier Docker-backed CI jobs start.
run_check "unit-ignore-path-validation" \
  "bash backend/tests/unit/run_ci_unit_tests.sh --validate-only"

run_check "contract-core-path-validation" \
  "bash backend/tests/contract/run_ci_contract_core_tests.sh --validate-only"

run_check "domain-envelope-unit-path-validation" \
  "bash backend/tests/unit/run_ci_unit_tests.sh --suite domain-envelope-release --validate-only"

run_check "alliance-domain-contract-path-validation" \
  "bash backend/tests/contract/run_ci_contract_core_tests.sh --path-file tests/contract/.alliance-domain-pack-test-paths --suite-label alliance-domain-pack --validate-only"

run_check "alliance-live-db-contract-path-validation" \
  "bash backend/tests/contract/run_ci_contract_core_tests.sh --path-file tests/contract/.alliance-live-db-test-paths --suite-label alliance-live-db --require-truthy-env ALLIANCE_LIVE_DB_CONTRACT_TESTS --validate-only"

run_check "domain-envelope-e2e-path-validation" \
  "bash scripts/testing/domain_envelope_e2e_gate.sh --validate-only"

mapfile -t CHANGED_BACKEND_PY_FILES < <(
  git diff --name-only --diff-filter=ACMR "${DIFF_RANGE}" -- backend/src backend/tests | awk '/\.py$/'
)

if "${PYTHON_BIN}" -m ruff --version >/dev/null 2>&1; then
  if (( ${#CHANGED_BACKEND_PY_FILES[@]} > 0 )); then
    RUFF_FILE_ARGS="$(printf '%q ' "${CHANGED_BACKEND_PY_FILES[@]}")"
    run_check "ruff-lint" \
      "${PYTHON_BIN} -m ruff check ${RUFF_FILE_ARGS}"
  else
    record_skip "ruff-lint" "no changed backend Python files; lint not required"
  fi

  if [[ "${AGENT_GATE_ENABLE_RUFF_FORMAT_CHECK:-0}" == "1" ]]; then
    if (( ${#CHANGED_BACKEND_PY_FILES[@]} > 0 )); then
      RUFF_FILE_ARGS="$(printf '%q ' "${CHANGED_BACKEND_PY_FILES[@]}")"
      run_check "ruff-format-check" \
        "${PYTHON_BIN} -m ruff format --check ${RUFF_FILE_ARGS}"
    else
      record_skip "ruff-format-check" "no changed backend Python files; format check not required"
    fi
  else
    record_skip "ruff-format-check" \
      "ruff format check disabled by default (set AGENT_GATE_ENABLE_RUFF_FORMAT_CHECK=1 to enable)"
  fi
else
  if [[ "${AGENT_GATE_SKIP_RUFF_IF_MISSING:-0}" == "1" ]]; then
    record_skip "ruff-lint" "ruff missing; skipped by AGENT_GATE_SKIP_RUFF_IF_MISSING=1"
  else
    record_check "ruff-lint" "fail" "ruff is not installed (install with: python3 -m pip install ruff)"
  fi

  if [[ "${AGENT_GATE_ENABLE_RUFF_FORMAT_CHECK:-0}" == "1" ]]; then
    if [[ "${AGENT_GATE_SKIP_RUFF_IF_MISSING:-0}" == "1" ]]; then
      record_skip "ruff-format-check" "ruff missing; skipped by AGENT_GATE_SKIP_RUFF_IF_MISSING=1"
    else
      record_check "ruff-format-check" "fail" "ruff is not installed (install with: python3 -m pip install ruff)"
    fi
  else
    record_skip "ruff-format-check" \
      "ruff format check disabled by default (set AGENT_GATE_ENABLE_RUFF_FORMAT_CHECK=1 to enable)"
  fi
fi

run_check "yaml-schema-parse-check" \
  "${PYTHON_BIN} - <<'PY'
from pathlib import Path
import sys
import yaml

roots = [Path('config')]
errors = []
for root in roots:
    for path in root.rglob('*.yaml'):
        try:
            yaml.safe_load(path.read_text(encoding='utf-8'))
        except Exception as exc:
            errors.append(f'{path}: {exc}')

if errors:
    print('\\n'.join(errors))
    sys.exit(1)
print('yaml-parse-check: ok')
PY"

run_check "openai-agents-sdk-upgrade-smoke-evidence" \
  "bash scripts/testing/check_openai_agents_upgrade_gate.sh --diff-range \"${DIFF_RANGE}\" --pr-body-file \"${PR_BODY_FILE}\""

run_path_scoped_check \
  "openai-agents-upgrade-gate-shell-regression-suite" \
  "bash scripts/tests/test_check_openai_agents_upgrade_gate.sh" \
  "scripts/testing/check_openai_agents_upgrade_gate.sh, scripts/tests/test_check_openai_agents_upgrade_gate.sh" \
  scripts/testing/check_openai_agents_upgrade_gate.sh scripts/tests/test_check_openai_agents_upgrade_gate.sh

run_path_scoped_check \
  "abc-literature-ready-upload-smoke-docker-shell-regression-suite" \
  "bash scripts/tests/test_abc_literature_ready_upload_smoke_docker.sh" \
  "scripts/testing/abc_literature_ready_upload_smoke_docker.sh, scripts/tests/test_abc_literature_ready_upload_smoke_docker.sh" \
  scripts/testing/abc_literature_ready_upload_smoke_docker.sh scripts/tests/test_abc_literature_ready_upload_smoke_docker.sh

run_path_scoped_check \
  "llm-provider-smoke-local-shell-regression-suite" \
  "bash scripts/tests/test_llm_provider_smoke_local.sh" \
  "scripts/testing/llm_provider_smoke_local.sh, scripts/tests/test_llm_provider_smoke_local.sh" \
  scripts/testing/llm_provider_smoke_local.sh scripts/tests/test_llm_provider_smoke_local.sh

run_path_scoped_check \
  "collect-agent-evidence-shell-regression-suite" \
  "bash scripts/tests/test_collect_agent_evidence.sh" \
  "scripts/utilities/collect_agent_evidence.sh, scripts/tests/test_collect_agent_evidence.sh" \
  scripts/utilities/collect_agent_evidence.sh scripts/tests/test_collect_agent_evidence.sh

run_path_scoped_check \
  "agent-lsp-diagnostics-shell-regression-suite" \
  "bash scripts/tests/test_agent_lsp_diagnostics.sh" \
  "scripts/utilities/agent_lsp.py, scripts/tests/test_agent_lsp_diagnostics.sh, scripts/tests/test_agent_lsp_typescript_prep.sh" \
  scripts/utilities/agent_lsp.py scripts/tests/test_agent_lsp_diagnostics.sh scripts/tests/test_agent_lsp_typescript_prep.sh

run_path_scoped_check \
  "agent-lsp-typescript-prep-shell-regression-suite" \
  "bash scripts/tests/test_agent_lsp_typescript_prep.sh" \
  "scripts/utilities/agent_lsp.py, scripts/tests/test_agent_lsp_diagnostics.sh, scripts/tests/test_agent_lsp_typescript_prep.sh" \
  scripts/utilities/agent_lsp.py scripts/tests/test_agent_lsp_diagnostics.sh scripts/tests/test_agent_lsp_typescript_prep.sh

# The gate's own regression test runs the gate in a sandbox copy of the repository
# (installer and publish scenarios included), so it runs only when the gate changes.
run_path_scoped_check \
  "agent-pr-gate-standalone-suites-regression" \
  "bash scripts/tests/test_agent_pr_gate_standalone_suites.sh" \
  "scripts/testing/agent_pr_gate.sh, scripts/tests/test_agent_pr_gate_standalone_suites.sh" \
  scripts/testing/agent_pr_gate.sh scripts/tests/test_agent_pr_gate_standalone_suites.sh

run_path_scoped_check \
  "installer-shell-regression-suite" \
  "bash scripts/install/tests/run.sh" \
  "scripts/install/**, docker-compose.production.yml, packages/core/**, packages/alliance/**" \
  scripts/install docker-compose.production.yml packages/core packages/alliance

run_path_scoped_check \
  "publish-artifact-shell-regression-suite" \
  "bash scripts/tests/test_prepare_publish_artifacts.sh" \
  ".github/workflows/publish-images.yml, scripts/release/**, scripts/tests/test_prepare_publish_artifacts.sh, scripts/tests/test_publish_images_workflow.py, scripts/install/lib/templates/env.standalone, packages/core/**, packages/alliance/**" \
  .github/workflows/publish-images.yml scripts/release scripts/tests/test_prepare_publish_artifacts.sh scripts/tests/test_publish_images_workflow.py scripts/install/lib/templates/env.standalone packages/core packages/alliance

CHANGED_BACKEND_FILES="$(git diff --name-only "${DIFF_RANGE}" -- backend || true)"
if [[ -n "${CHANGED_BACKEND_FILES}" ]]; then
  if bash scripts/testing/agent_pr_gate_backend_smoke.sh >"${GATE_OUT}" 2>"${GATE_ERR}"; then
    record_check "backend-unit-smoke" "pass" "$(cat "${GATE_OUT}")"
  else
    smoke_status=$?
    if [[ "${smoke_status}" == 3 ]]; then
      record_skip "backend-unit-smoke" "$(cat "${GATE_OUT}")"
    else
      record_check "backend-unit-smoke" "fail" "$(cat "${GATE_ERR}" "${GATE_OUT}")"
    fi
  fi
else
  record_skip "backend-unit-smoke" "backend unchanged; smoke test not required"
fi

# Frontend validation intentionally lives in .github/workflows/test.yml.
# The gate keeps orchestration responsibility by waiting on the Frontend Tests
# and Frontend Build checks instead of rerunning npm ci/test/build inline here.

IGNORE_JUSTIFICATION="${AGENT_GATE_IGNORE_JUSTIFICATION:-}"
CHANGED_IGNORE_LINES="$(git diff --name-only "${DIFF_RANGE}" -- backend/tests/unit/.ci-ignore-paths backend/tests/contract/.core-test-paths || true)"
if [[ -n "${CHANGED_IGNORE_LINES}" ]]; then
  if [[ "${IGNORE_JUSTIFICATION}" == *"Ignore-Justification:"* ]]; then
    record_check "ignore-list-justification" "pass" "ignore-list changed with justification marker"
  else
    record_check "ignore-list-justification" "fail" "ignore-list changed without 'Ignore-Justification:' marker in PR body"
  fi
else
  record_check "ignore-list-justification" "pass" "ignore-list unchanged"
fi

OVERALL="pass"
if (( FAIL_COUNT > 0 )); then
  OVERALL="fail"
fi

"${PYTHON_BIN}" - "${CHECKS_TSV}" "${REPORT_PATH}" "${OVERALL}" "${BASE_REF}" "${DIFF_RANGE}" "${PASS_COUNT}" "${FAIL_COUNT}" <<'PY'
import csv
import json
import sys

checks_tsv, report_path, overall, base_ref, diff_range, pass_count, fail_count = sys.argv[1:]

checks = []
with open(checks_tsv, "r", encoding="utf-8") as handle:
    reader = csv.reader(handle, delimiter="\t")
    for row in reader:
        if len(row) < 3:
            continue
        status = row[3] if len(row) > 3 and row[3] else ("passed" if row[1] == "pass" else "failed")
        execution = "skipped" if status == "skipped" else "ran"
        checks.append(
            {
                "name": row[0],
                "result": row[1],
                "status": status,
                "execution": execution,
                "detail": row[2],
            }
        )

payload = {
    "overall": overall,
    "base_ref": base_ref,
    "diff_range": diff_range,
    "pass_count": int(pass_count),
    "fail_count": int(fail_count),
    "checks": checks,
}

with open(report_path, "w", encoding="utf-8") as out:
    json.dump(payload, out, indent=2)
    out.write("\n")
PY

echo "Agent PR gate: ${OVERALL} (pass=${PASS_COUNT}, fail=${FAIL_COUNT})"
echo "Report: ${REPORT_PATH}"

if [[ "${OVERALL}" != "pass" ]]; then
  exit 1
fi
