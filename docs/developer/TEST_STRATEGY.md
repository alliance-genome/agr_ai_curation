# Test Strategy

This repository is Docker-first for backend validation. Run isolated backend
suites through `docker-compose.test.yml` so tests use the same service wiring
and dependencies as CI.

## Default Commands

Use the narrowest suite that covers the change:

```bash
# Backend unit suite
bash scripts/testing/docker-test-compose.sh run --rm backend-unit-tests

# Backend contract suite
bash scripts/testing/docker-test-compose.sh run --rm backend-contract-tests

# Full backend suite
bash scripts/testing/docker-test-compose.sh run --rm backend-tests

# Specific backend test file
bash scripts/testing/docker-test-compose.sh run --rm backend-unit-tests \
  bash -lc "python -m pytest tests/unit/path/to/test.py -v --tb=short"
```

The generic Compose helper uses rootless Docker by default. Set
`AI_CURATION_TEST_DOCKER_MODE=rootful` or pass `--rootful` when the local
environment intentionally uses the system daemon. Run only one command against
the same Compose project at a time, and inspect active containers before any
manual cleanup.

The helper adds `--build` to `run` and `up`, so installed local packages such
as `auth_runtime` reflect the selected checkout, including uncommitted package
changes. Docker layer caching remains enabled. Test services use Compose-generated
image names, scoped to the project; the helper defaults to a stable project name
hashed from the checkout's absolute path. Separate worktrees therefore do not
share mutable test image tags. Explicit `-p` or `COMPOSE_PROJECT_NAME` overrides
remain supported; choose unique names for concurrent workspaces. Direct Compose
invocations must supply `--build` and a unique project name themselves.

Use the same helper, checkout, Docker mode, and any explicit project override
for cleanup: `bash scripts/testing/docker-test-compose.sh down -v --remove-orphans`.
The local agent PR gate resolves and refreshes that same checkout-scoped unit
image before its backend smoke test. Build it once with the helper first. CI
sets `AGENT_GATE_UNIT_TEST_IMAGE` to its freshly prebuilt image to reuse the
GHA cache; an explicit image is consumed as supplied, without rebuilding.
`AGENT_GATE_SKIP_TEST_SMOKE_IF_MISSING=1` still permits a missing-image skip.

Helper regression checks: `bash scripts/tests/test_docker_test_compose.sh`.
The Docker-backed installed-package freshness and workspace-isolation check is
`python3 scripts/tests/test_docker_test_compose_freshness.py`; it uses the system
Docker daemon (or `DOCKER_HOST`), builds disposable network-free fixtures, and
removes their Compose resources and images afterward.

Older projects created before checkout-specific naming must be cleaned up using
their original explicit project name. `ps`, `config`, and `down` never build.

## What CI runs

The `Unit Tests` workflow runs every backend test that can run in CI:

- **Backend Unit Tests:** `tests/unit/` with no services, minus the paths in
  `backend/tests/unit/.ci-ignore-paths`. Each entry there names its reason and
  the job that runs those tests instead.
- **Backend Contract Core Tests:** all of `tests/contract/`.
- **Backend Integration Tests:** `tests/integration/` outside `persistence/`.
- **Backend Persistence Tests:** `tests/integration/persistence/`.

CI hashes each collected pytest node ID (including parameter IDs) into one of
four unit shards or eight persistence shards. Each persistence shard has its
own PostgreSQL, Redis and Weaviate services. Contract and integration each run
once with their own services. Vitest partitions the frontend suite by file
across three runners using its native `--shard` option.

The required checks **Backend Unit Tests**, **Backend Persistence Tests** and
**Frontend Tests** each require their entire matrix to succeed. Unit shards
upload raw coverage, JUnit XML and timing summaries. The unit aggregator
combines all shard databases, produces XML and HTML reports, and enforces the
50% threshold on combined coverage.

The same workflow also runs the tooling tests:

- **TraceReview Backend Tests** and **TraceReview Frontend Tests** (vitest);
- **Midscene Harness Offline Tests** (`npm run check` in `agent_tests/midscene`:
  type check, offline unit tests and scenario YAML validation; the live smoke run
  stays manual);
- **Docker Test Compose Regression**, which also runs the stub-based tests of the
  local test, preflight and agent helper scripts in `scripts/tests/`;
- **Benchmark Replacement Canary** (see below);
- the **Installer**, **Publish Artifact** and **OpenAI Agents Upgrade Gate** shell
  regression suites.

The agent PR gate waits for the suite checks, including the three aggregators.
(`main` has no branch protection, so the gate blocks a merge only because whoever merges reads the checks first.) The gate also
runs its own script tests when their target files change; the slowest of them,
`scripts/tests/test_agent_pr_gate_standalone_suites.sh`, copies the repository
into a sandbox and runs the gate there, so it runs only when the gate changes.

Tests that need something CI cannot give skip themselves and name what they
need:

- the live PDFX smoke (`PDFX_LIVE_ENABLE`);
- live curation DB contracts (`ALLIANCE_LIVE_DB_CONTRACT_TESTS`);
- the external curation database queries (`CURATION_DB_URL`);
- the release-history migration convergence check
  (`MIGRATION_CONVERGENCE_TEST_DATABASE_URL` plus production exports).

`backend/tests/live_integration/` stays out of CI by design. Its tests call live
providers (LLM, PDFX, ABC Literature) with real credentials and cost money; run
them by hand, by marker, when a change touches those integrations.

A new exclusion goes in an ignore file with its reason, or in the test as a skip
that names what it needs. There is no header-phrase skip any more: the nine
"legacy fail-first" contract files and two integration files it hid were deleted
because none of them could run.


## Synthetic Benchmark Replacement Canary

The **Benchmark Replacement Canary** job in the `Unit Tests` workflow runs
the synthetic lifecycle and cold-worker tests on matching pull requests and
pushes. To run the same tests locally, use
`bash scripts/testing/benchmark-replacement-canary.sh`. It creates a disposable,
externally isolated Compose project and cleans it up on exit. See
[the canary boundary and evidence guide](guides/BENCHMARK_REPLACEMENT_CANARY.md).
This does not change the live release validation sequence.

## Superseded PR checks

Unit Tests and Agent PR Gate group runs by workflow, event, and PR number.
When a new run starts for that PR, GitHub cancels the previous pending or
running checks for the same workflow. Different PRs and workflows remain
independent. Always assess checks on the current PR head; a canceled older
run is not a failure of the current revision.

Non-PR runs use their unique run ID as the group key, so every push to `main`
or `develop` retains its validation, including runs still waiting for a
runner. Publishing, release, scheduled hygiene, and Claude review workflows
keep their existing concurrency policies.

## CI image caching and selection

Backend test images, the frontend `nginx-runtime-base` contract image, and the
TraceReview test image use separate GitHub Actions BuildKit cache scopes.
The frontend nginx base uses the upstream Docker Official Image
(`docker.io/library/nginx:alpine`) to avoid the ECR data-limit failure observed
on GitHub runners. Registry metadata requests can still occur on cached builds; caching does not
guarantee availability during a registry outage.

`scripts/testing/ci_image_scope.py` selects the nginx runtime contract from the
complete PR diff or push range. It runs for changes to the frontend Dockerfile,
Docker ignore files, nginx configuration, entrypoint scripts, or its CI/test
machinery. Update its input list when adding runtime-stage build inputs.
Unavailable history runs all image checks. Ordinary UI edits avoid this image
build; backend unit tests still run. Agent PR Gate builds its smoke-test image
only when backend files changed, matching its existing smoke-test selection.

Local nginx contract validation still builds and cleans up its own image:

```bash
bash scripts/testing/frontend_nginx_pdf_limit_contract.sh
```

CI passes `--image PREBUILT_IMAGE` to test the cached, loaded image without
rebuilding it. That mode requires an existing image and leaves cleanup to its
caller.

## TraceReview Backend Tests

TraceReview has an isolated, offline backend suite with its own test-only image
target. From the repository root, run:

```bash
docker compose -f trace_review/docker-compose.yml run --rm --build backend-tests
```

GitHub Actions builds the same `test` target with a dedicated BuildKit Actions
cache, verifies that image is loaded, then runs Compose with `--pull never`
and without `--build` so it reuses the loaded image. The
profiled test service does not join the VPN-facing development backend, load its optional `.env`, or
require real Langfuse credentials. Test dependencies remain outside the
published TraceReview image, which continues to use `backend/Dockerfile.prod`.

This offline gate does not produce deployed or live release evidence, so it
does not alter the AI Curation release validation sequence.

Backend test images keep generated caches outside bind-mounted source trees:
Python bytecode is redirected to `/tmp/agr-ai-curation-python-pycache`, and
pytest uses `/tmp/agr-ai-curation-pytest-cache`. Both locations are local to
the test container, so rootful and rootless runs leave no `__pycache__` or
`.pytest_cache` directories in the checkout. New backend test images must use
the same policy. Host-side pytest runs retain their normal checkout-local cache.

Frontend validation runs on the host Node toolchain:

```bash
cd frontend
npm ci
npm run test -- --run src/path/to/File.test.tsx  # replace with the changed test file
npm run type-check
npm run type-check:config
npm run lint
```

Run the smallest frontend test selection that proves the changed behavior.
The blocking GitHub `Frontend Tests` job owns the complete clean-checkout
suite. Run `npm run test:stable` locally only for documented cross-cutting
risk, not as routine pre-PR validation or review duplication.
GitHub intentionally runs Vitest with its default parallel configuration for
faster broad feedback. The low-concurrency `test:stable` script is a local
diagnostic for concurrency-sensitive failures, not the CI-equivalent command.

`npm run type-check` is `tsc --noEmit` over the whole frontend, and the blocking
`Frontend Type Check` job runs exactly that: any TypeScript error fails it,
including one in a file the change did not touch. (`Frontend Build` is
`vite build`, which strips types without checking them, and vitest does not type
check.) Fix every error the check reports.

Two additional blocking pull request checks run in the `Unit Tests` workflow
from `frontend/` whenever `Unit Tests` triggers on matching paths, and are
awaited by `Agent PR Gate`. `Frontend ESLint` runs `npm run lint` across `src/`
and fails on errors. `Frontend Build Config Type Check` runs
`npm run type-check:config` on the main Vite, cost-dashboard Vite, and Vitest
configuration files.

## Local Curator UI/API Smoke Pilot

The isolated Midscene package in `agent_tests/midscene/` complements the Python
API smoke with four curator-visible journeys. It intentionally keeps natural
language model work to UI actions and semantic visible assertions. Zod-validated
nodes perform document setup and polling, exact graph checks, durable transcript
and flow-run checks, evidence capture, and resource cleanup.

Install and validate the locked package separately from the frontend workspace:

```bash
cd agent_tests/midscene
npm ci
npx playwright install chromium
cd ../..
scripts/testing/agent_ui_smoke.sh --offline
scripts/testing/agent_ui_smoke.sh --preflight-only
scripts/testing/agent_ui_smoke.sh
```

This is a same-host, non-blocking Midscene Test Runner Beta pilot. Run it on
demand on the trusted machine hosting the Docker development stack and target
that stack through loopback; this can be a designated dev server. Do not point
the harness at a remote shared-dev URL, add it to CI, run it on production, or
treat it as release evidence unless the project explicitly promotes it later.
Artifacts live under `file_outputs/temp/agent_ui_smoke/<run-id>/` and are ignored
by Git. `--retain-resources` is debugging-only and cannot produce a passing
verdict. Each verdict includes deduplicated provider token usage and a versioned
GPT-6.1 Sol API-cost estimate. The estimate warning is not a hard provider cap;
run focused direct-OpenAI cases serially and inspect each verdict.

The runner enforces a loopback application origin. It scopes browser API-key
headers to that origin and verifies deletion of generated file rows and storage
objects as part of each cleanup verdict.

For syntax-only Python checks, keep cache artifacts outside the workspace:

```bash
PYTHONPYCACHEPREFIX=/tmp/agr-ai-curation-pycache \
  python3 -m py_compile backend/src/path/to/file.py
```

## Figure Locator Classifier Evaluation

The labeled corpus at
`backend/tests/fixtures/figure_locator/semantic_cases.json` keeps candidate
selection errors separate from semantic-classifier errors and records the
expected persisted annotations and evidence-span outcomes. Run the complete
offline corpus and provider-boundary contract with:

```bash
bash scripts/testing/docker-test-compose.sh run --rm backend-unit-tests \
  bash -lc "python -m pytest \
    tests/unit/pipeline/test_figure_locator_resolution.py \
    tests/unit/lib/openai_agents/test_record_evidence_figure_reference.py \
    -q --tb=short"
```

The offline tests use deterministic structured classifier outputs and require
no provider credentials. To evaluate the configured live GPT-6.1 Sol classifier
against the same semantic expectations, run:

```bash
bash scripts/testing/docker-test-compose.sh run --rm \
  -e OPENAI_API_KEY \
  -e FIGURE_LOCATOR_LLM_MODEL=gpt-6.1-sol \
  -e FIGURE_LOCATOR_LLM_REASONING=low \
  backend-integration-tests \
  bash -lc "cd /app && python scripts/testing/evaluate_figure_locator_classifier.py"
```

The report lists `candidate_misses`, `false_singletons`, `false_omissions`,
`cardinality_mismatches`, and `resolution_status_mismatches` independently. Any
reported mismatch fails the evaluation. This is an opt-in classifier-quality
diagnostic, not a required release gate.

## Domain-Envelope Release Gates

The 0.7.0 domain-envelope gates are recorded in
`backend/tests/fixtures/domain_packs/release_gate_matrix.yaml`. They cover:

- provider-agnostic fixture packs,
- Alliance domain-pack metadata,
- pinned LinkML grounding checks,
- explicit opt-in live curation DB projections,
- one-off legacy migration coverage,
- materialization,
- validation findings and curator review flows,
- export/submission readiness,
- Agent Studio AI Chat tool contracts,
- TraceReview support.

The offline provider-agnostic release gate uses:

```bash
bash scripts/testing/docker-test-compose.sh run --rm backend-unit-tests \
  bash -lc "bash tests/unit/run_ci_unit_tests.sh --suite domain-envelope-release"
```

The path list is `backend/tests/unit/.domain-envelope-release-test-paths`.

The Alliance domain-pack contract gate uses:

```bash
bash scripts/testing/docker-test-compose.sh run --rm backend-contract-tests \
  bash -lc "bash tests/contract/run_ci_contract_core_tests.sh \
    --path-file tests/contract/.alliance-domain-pack-test-paths \
    --suite-label alliance-domain-pack"
```

The path list is `backend/tests/contract/.alliance-domain-pack-test-paths`.

## Guardrail Catalog

Invariant, scan, and smoke guards are catalogued in
`docs/testing/guardrail-catalog.md`. Any new guardrail test should add a catalog
row in the same change, including what it protects, its trace or incident, and
the repo-relative test module or guard file.

The cheap structural catalog check is:

```bash
bash scripts/testing/docker-test-compose.sh run --rm backend-unit-tests \
  bash -lc "python -m pytest tests/unit/test_guardrail_catalog.py -v --tb=short"
```

## Release Gate and Skill Alignment

When adding or changing tests, smoke scripts, evidence runners, or guardrails
that affect dev-release readiness, update the release skill in the same change
or record why it does not apply. In practice, this means checking
`$ai-curation-release`, especially its `references/dev-validation.md`, whenever
the new coverage should be required before production release.

Examples that should trigger a release-skill update:

- a new deployed-backend smoke or live integration gate,
- new required coverage for flows, batch, export/download artifacts, TraceReview,
  Langfuse, ABC Literature, Add Literature, or agent evidence quality,
- new required release evidence JSON or PR evidence marker,
- any change to the order of full backend/frontend gates, deployed smoke,
  agent evidence review, or browser/manual approval.

Keep the skill, this document, `scripts/README.md`, and any release/runbook docs
consistent so future agents run the same release gate humans expect.

## LinkML and Domain-Pack Fixtures

Alliance domain packs pin LinkML provider refs in package metadata. Tests should
use those refs and the schema cache helper rather than guessing field/class
semantics from memory.

Use:

```bash
scripts/testing/cache_agr_curation_schema.sh
```

when a contract test needs the pinned Alliance LinkML cache. Keep generic core
tests provider-neutral. Alliance-specific classes, slots, MOD examples, and AGR
curation database projections belong in Alliance package contract tests.

Fixture packs live under `backend/tests/fixtures/domain_packs/` and
`packages/alliance/domain_packs/*/fixtures/`. They should exercise real
`DomainEnvelope` shapes, including object IDs or pending refs, field paths,
validation findings, evidence metadata, and projection metadata when relevant.

## Live Curation DB Gate

Live curation DB tests are opt-in and must stay out of normal offline unit and
contract runs. The live path list is:

```text
backend/tests/contract/.alliance-live-db-test-paths
```

Run only with explicit enablement:

```bash
bash scripts/testing/docker-test-compose.sh run --rm backend-contract-tests \
  bash -lc "ALLIANCE_LIVE_DB_CONTRACT_TESTS=1 \
    bash tests/contract/run_ci_contract_core_tests.sh \
      --path-file tests/contract/.alliance-live-db-test-paths \
      --suite-label alliance-live-db \
      --require-truthy-env ALLIANCE_LIVE_DB_CONTRACT_TESTS"
```

These tests should prove lookup contract shape, projection metadata, and audit
attempt behavior against read-only curation DB access. They must not become a
hidden dependency of regular PR validation.

## Validation and Curator-Edit Coverage

Domain-envelope tests should cover the implemented contract, not design notes:

- `DomainEnvelope` schema validation for object refs, field paths, findings, and
  history.
- `DomainPackMetadata` validation for object definitions, field definitions,
  schema refs, fixture packs, and metadata references.
- `DomainPackValidationRegistry` handling of active/under-development validator
  bindings, default-enabled attachment policy, export-blocking policy, and
  explicit flow replacement/skip locks.
- `run_domain_envelope_structural_checks()` behavior for required fields,
  `dispatch_active_validator_bindings()` behavior for active bindings, and
  `append_validation_findings_to_envelope()` stable finding IDs.
- `lookup_attempts` as an audit trail, including transient attempts that may
  exist even when the top-level lookup status succeeds after retry.
- unresolved validation findings, lookup attempts, curator messages, protected
  fields, and stale revision rejection.
- Materialized review rows as projections over persisted envelope objects.
- Export/submission readiness blockers and expected envelope revision checks.
- Agent Studio AI Chat validation inspection: domain-envelope state, domain-pack
  validation plans, validator-agent prompt inspection, review rows, and
  export/submission readiness should stay covered by prompt/tool policy tests.

## Changelog and Docs Validation

For docs-only changes, run at least:

```bash
git diff --check
```

If frontend changelog source files change, run a targeted frontend validation:

```bash
cd frontend
npm run type-check
```

Run the focused tests for any runtime UI components affected by the change.
Expand to `npm run test:stable` only when a documented cross-cutting or
concurrency-sensitive risk requires it.

Run the broader harness hygiene check when a docs change needs repository-wide
link validation:

```bash
./scripts/maintenance/harness_hygiene.sh
```

The harness includes a Markdown link check and a required-doc presence check.

### Saved-flow catalog evolution

Before releasing catalog removals, renames, or binding changes, run the
[saved-flow catalog regression gate](guides/SAVED_FLOW_CATALOG_GATE.md).
It is included in Backend Unit Tests and uses immutable historical selection
fixtures, explicit repair checks, and API/strict-validation/execution-preparation
coverage without live model calls.
