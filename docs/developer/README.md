# Developer Documentation

Documentation for the AI Curation Platform developers.

> Scope: These guides are primarily for repository contributors and package
> maintainers. Standard installs should customize agents, tools, and defaults
> through `~/.agr_ai_curation/runtime/packages/` and
> `~/.agr_ai_curation/runtime/config/`, not by editing repo `config/` or
> `backend/src/` paths directly. For the public runtime contract, see
> [docs/deployment/modular-packages.md](../deployment/modular-packages.md).

## Directory Structure

| Directory | Purpose |
|-----------|---------|
| `api/` | API reference documentation |
| `guides/` | Developer guides and how-tos |
| `integrations/` | External service integration contracts and verification notes |
| `traces/` | Langfuse trace analysis tools |

## Quick Navigation

See [Result inspection across chat and flows](guides/RESULT_INSPECTION.md) for saved-result views and authorization.

### Getting Started

Start here for new developers:

1. **[CONFIG_DRIVEN_ARCHITECTURE.md](guides/CONFIG_DRIVEN_ARCHITECTURE.md)** -- Repository architecture and package-aware runtime loading
2. **[ADDING_NEW_AGENT.md](guides/ADDING_NEW_AGENT.md)** -- How to add an agent bundle, with separate notes for runtime packages vs source checkouts
3. **[ADDING_NEW_TOOL.md](guides/ADDING_NEW_TOOL.md)** -- How to add a tool, with separate notes for package-owned exports vs runtime internals
4. **[DOMAIN_ENVELOPES.md](guides/DOMAIN_ENVELOPES.md)** -- 0.7.0 domain-envelope/domain-pack source-of-truth, validation, curator review, export, and submission contracts
5. **[GENE_EXPRESSION_0_7_0.md](guides/GENE_EXPRESSION_0_7_0.md)** -- Gene Expression 0.7.0 release contract, pinned LinkML policy, fixtures, validation behavior, export shape, and non-Alliance domain-pack walkthrough
6. **[TEST_STRATEGY.md](TEST_STRATEGY.md)** -- Docker-first validation strategy and domain-envelope release gates
7. **[DEVELOPMENT_DOCTRINE.md](guides/DEVELOPMENT_DOCTRINE.md)** -- Forward-only development rules for fallbacks, compatibility, and migrations
8. **[AGENTS_DEVELOPMENT_GUIDE.md](guides/AGENTS_DEVELOPMENT_GUIDE.md)** -- Comprehensive agent/runtime architecture reference
9. **[UPLOAD_RUNTIME_CONTRACT.md](guides/UPLOAD_RUNTIME_CONTRACT.md)** -- Upload runtime contract (status/cancellation/rollback/idempotency; implementation in ALL-23)
10. **[SENTRY_OBSERVABILITY.md](guides/SENTRY_OBSERVABILITY.md)** -- Backend Sentry initialization, redaction, reporting facades, and dev smoke procedure
11. **[BATCH_CRASH_RECOVERY.md](guides/BATCH_CRASH_RECOVERY.md)** -- Durable worker leases, startup recovery, and idempotent document resume policy
12. **[BENCHMARK_PERSISTENCE.md](guides/BENCHMARK_PERSISTENCE.md)** -- Durable benchmark jobs, lineage, lifecycle constraints, result storage, pagination, and replay
13. **[BENCHMARK_CATALOG.md](guides/BENCHMARK_CATALOG.md)** -- Curator-consistent read-only catalog discovery, suite pagination and normalized plan preview
14. **[UI_UX_STANDARD.md](guides/UI_UX_STANDARD.md)** -- Frontend theme tokens, 3-role chip/badge/metadata taxonomy, chrome budgets, action hierarchy, and dark/light accessibility rules

### Developer Guides

| Guide | Description |
|-------|-------------|
| [UI_UX_STANDARD.md](guides/UI_UX_STANDARD.md) | Canonical frontend UI/UX standard: theme tokens, 3-role chip/metadata taxonomy, pane chrome budgets, CTA hierarchy, and dark/light parity |
| [VALIDATION_REVIEW_ENGINE.md](guides/VALIDATION_REVIEW_ENGINE.md) | Shared explicit-review protocol, durable budgets, recovery and runtime adapter contract |
| [ADMIN_COST_SITE.md](guides/ADMIN_COST_SITE.md) | Admin-only cost explorer, shared versioned valuation, bounded reports and Docker setup |
| [DEVELOPMENT_DOCTRINE.md](guides/DEVELOPMENT_DOCTRINE.md) | Forward-only development policy: remove fallbacks, avoid compatibility shims, prefer explicit migrations |
| [CONFIG_DRIVEN_ARCHITECTURE.md](guides/CONFIG_DRIVEN_ARCHITECTURE.md) | Full architecture guide for repo contributors -- package loading, database runtime, loaders, deployment |
| [DOMAIN_ENVELOPES.md](guides/DOMAIN_ENVELOPES.md) | Domain-envelope architecture: source of truth, field paths, structural checks, validator dispatch, lookup attempts, curator review, materialization, export/submission, and Agent Studio metadata |
| [VALIDATION_HISTORY.md](guides/VALIDATION_HISTORY.md) | Immutable validation baseline/attempt contracts, retirement, exact readers, and coordinated cutover |
| [AGENT_HISTORY_AND_CONTEXT.md](guides/AGENT_HISTORY_AND_CONTEXT.md) | Exact retained history, versioned object reads, model context checkpoints and cost measurements |
| [AGENT_CONTEXT_CONTINUATION.md](guides/AGENT_CONTEXT_CONTINUATION.md) | Native Responses compaction, durable working context, coverage and recovery limitations |
| [EXTRACTION_FANOUT.md](guides/EXTRACTION_FANOUT.md) | Builder extraction that plans first and writes records with parallel writers: settings, phases, failures and observability |
| [CHAT_OUTPUT_REPORTS.md](guides/CHAT_OUTPUT_REPORTS.md) | Program-rendered chat reports with independent source-backed tables, validation and delivery limits |
| [COMPACT_VALIDATOR_DECISIONS.md](guides/COMPACT_VALIDATOR_DECISIONS.md) | Model-owned scientific decisions, runtime-owned source facts and canonical validator assembly |
| [SAVED_FLOW_CATALOG_GATE.md](guides/SAVED_FLOW_CATALOG_GATE.md) | Historical saved-flow fixtures and catalog-change regression gate |
| [GENERIC_PROFILE_REVISIONS.md](guides/GENERIC_PROFILE_REVISIONS.md) | Closed generic profile contracts, immutable executable custom-agent revisions, output transitions, authorization, and migration |
| [CURATION_WINDOW_LAYOUT.md](guides/CURATION_WINDOW_LAYOUT.md) | Configurable Curation window column order and exact-match row hide rules on Curation Handoff steps |
| [GENE_EXPRESSION_0_7_0.md](guides/GENE_EXPRESSION_0_7_0.md) | Gene Expression 0.7.0 release contract: LinkML pin, fixtures, validation behavior, export handoff, known limitations, and non-Alliance domain-pack pattern |
| [TEST_STRATEGY.md](TEST_STRATEGY.md) | Docker-first test commands plus domain-envelope contract, LinkML, live DB, fixture, and release-gate expectations |
| [ADDING_NEW_AGENT.md](guides/ADDING_NEW_AGENT.md) | Add agent bundles for runtime packages or source-checkout shipped-package maintenance |
| [ADDING_NEW_TOOL.md](guides/ADDING_NEW_TOOL.md) | Add package-owned tools or maintain Alliance Defaults tool catalogs/runtime tool plumbing |
| [AGENTS_DEVELOPMENT_GUIDE.md](guides/AGENTS_DEVELOPMENT_GUIDE.md) | Comprehensive reference: unified agents table, dynamic supervisor, tool bindings, prompt management |
| [DOCKER_CLI_REMOVAL_VERIFICATION.md](guides/DOCKER_CLI_REMOVAL_VERIFICATION.md) | 2026-03-24 backend audit for Docker CLI/socket hardening and remaining Docker references |
| [DEV_RELEASE_SMOKE_STRATEGY.md](DEV_RELEASE_SMOKE_STRATEGY.md) | Verbose source of truth for the deep dev release smoke gate: API coverage, gaps, evidence, rollout plan |
| [2026-04-13-chat-curation-evidence-alignment-plan.md](../design/2026-04-13-chat-curation-evidence-alignment-plan.md) | Deep-dive plan for aligning chat and curation PDF evidence navigation before the production hotfix |
| [PDF_EVIDENCE_CONSISTENCY_STRATEGY.md](PDF_EVIDENCE_CONSISTENCY_STRATEGY.md) | Deep-dive architecture strategy for replacing split Home/Curation PDF viewers with one persistent route-level PDF.js host |
| [PDF_HIGHLIGHT_VERIFICATION.md](guides/PDF_HIGHLIGHT_VERIFICATION.md) | Verification checklist and diagnostics for PDF chunk highlighting bugs |
| [PDF_JOB_RECOVERY.md](guides/PDF_JOB_RECOVERY.md) | Read-only PDF-job SSE snapshots and bounded, viewer-independent stale recovery |
| [PAPER_FILES_MIGRATION.md](guides/PAPER_FILES_MIGRATION.md) | Papers and their files: the 0.12.0 migration, the one-time fill step, and the read-only piece-number check |
| [PDF_NO_JOB_ORPHAN_REPAIR.md](guides/PDF_NO_JOB_ORPHAN_REPAIR.md) | Manual dry-run and bounded application procedure for historical pending PDF documents without durable jobs |
| [SENTRY_OBSERVABILITY.md](guides/SENTRY_OBSERVABILITY.md) | Backend Sentry operating model: initialization, redaction, reporting facades, CloudWatch/Langfuse boundaries, and dev smoke testing |
| [MODEL_REQUEST_MEASUREMENT_MATRIX.md](guides/MODEL_REQUEST_MEASUREMENT_MATRIX.md) | Per-request model input measurement: runtime entry paths, measurement points, provider field limits, and the regression guard |
| [LANGFUSE_V4_MIGRATION.md](guides/LANGFUSE_V4_MIGRATION.md) | One-time operator procedure for rehearsing and migrating the controlled dev and production Langfuse deployments to v4 |
| [WEAVIATE_BACKUPS.md](guides/WEAVIATE_BACKUPS.md) | Native filesystem backup configuration, create/status workflow, isolated restore requirements, legacy non-multitenant collection migration, and disaster-recovery limitations |
| [UPLOAD_RUNTIME_CONTRACT.md](guides/UPLOAD_RUNTIME_CONTRACT.md) | Upload runtime behavioral contract: status precedence, cancellation, rollback matrix, and idempotency expectations (implementation tracked in ALL-23) |
| [BATCH_DISCOVERY_API.md](guides/BATCH_DISCOVERY_API.md) | Bounded history/terminal summaries, observed-ID reconciliation, cursor coverage, and detail query evidence |
| [BATCH_CRASH_RECOVERY.md](guides/BATCH_CRASH_RECOVERY.md) | Durable batch worker leases, startup scan behavior, stale processing policy, and counter invariants |
| [BENCHMARK_HARNESS.md](guides/BENCHMARK_HARNESS.md) | Execution-only suite v2, frozen sources, asynchronous lifecycle API, worker telemetry, and CLI |
| [BENCHMARK_SUITE_V2.md](guides/BENCHMARK_SUITE_V2.md) | Strict execution-only suite v2 schema, route slots, frozen plans, and stable digests |
| [BENCHMARK_PERSISTENCE.md](guides/BENCHMARK_PERSISTENCE.md) | PostgreSQL benchmark job, cell, invocation, event, lineage, and immutable result contracts |
| [BENCHMARK_SNAPSHOT_HANDOFF.md](guides/BENCHMARK_SNAPSHOT_HANDOFF.md) | Workspace snapshot export, configured destination discovery, handoff feedback and manual JSON recovery |
| [BENCHMARK_FLOW_IMPORT.md](guides/BENCHMARK_FLOW_IMPORT.md) | Curators import their own AI Curation flows into the benchmark: signed export routes, resolver import routes, configuration and answers |
| [ABC Literature API Contract Verification](integrations/abc_literature/api_contract_verification.md) | Verified Literature OpenAPI hostnames, endpoint allowlist, forbidden endpoints, and fixture-backed live-check procedure |
| [ABC Literature Conversion Handoff](integrations/abc_literature/conversion_handoff.md) | Boundary between AI Curation, ABC Literature conversion_request, nXML/TEI behavior, and local PDFX fallback |
| [ABC Literature Import Lifecycle](integrations/abc_literature/import_lifecycle.md) | Provider-neutral ABC import lifecycle, conversion polling/status mapping, failures, cancellation, and timeout behavior |
| [ABC Literature Release Configuration](integrations/abc_literature/release_config.md) | Env/config, health/readiness, smoke evidence, and disable procedure for the ABC Literature document-source integration |

### API Reference

- **[API_USAGE.md](api/API_USAGE.md)** -- Complete HTTP reference with streaming, auth, and workflows

### Trace Analysis

- **[TRACE_REVIEW_API.md](traces/TRACE_REVIEW_API.md)** -- Trace review service API documentation
- **[TRACE_REVIEW_SPECIFICATION.md](traces/TRACE_REVIEW_SPECIFICATION.md)** -- Trace review system specification

## Configuration Reference

For configuration files, see:

| File | Description |
|------|-------------|
| [config/README.md](../../config/README.md) | Configuration directory overview |
| [config/agents/README.md](../../config/agents/README.md) | Agent configuration reference |
| [config/models.yaml](../../config/models.yaml) | Model catalog (curator-selectable LLMs) |
| [config/groups.yaml.example](../../config/groups.yaml.example) | Group/Cognito mapping template |
| [config/connections.yaml.example](../../config/connections.yaml.example) | External connections template |
| [Connection health monitoring](guides/CONNECTION_HEALTH_MONITORING.md) | Aggregate freshness, process ownership, invalidation, and fresh diagnostic routes |

## Common Tasks

### Add a New Agent

Choose the path that matches your goal:

- Standard install or org customization: create a runtime package under `~/.agr_ai_curation/runtime/packages/<package>/agents/<agent>/` and install that package.
- Repository package maintenance: use the template under `config/agents/_examples/basic_agent`, then add the canonical bundle directly to `packages/core/agents/` or `packages/alliance/agents/` and declare it in that package manifest.
- UI-only customization: create custom agents in Agent Studio with no file changes.

See [ADDING_NEW_AGENT.md](guides/ADDING_NEW_AGENT.md) and
[config/agents/README.md](../../config/agents/README.md) for details.

### Add a New Tool

Choose the path that matches your goal:

- Standard install or org customization: add Python code plus `tools/bindings.yaml` to a runtime package under `~/.agr_ai_curation/runtime/packages/<package>/`.
- Repository package maintenance: update the shipped tool sources in `packages/alliance/python/src/...` and `packages/alliance/tools/bindings.yaml`.
- Runtime-internal development: only edit `backend/src/...` when the runtime itself needs new loader, resolver, or execution behavior.
- Dependency-backed tools are not agent-ready until the upstream dependency is
  released or pinned, backend and package runtime dependencies are aligned, the
  package tool wrapper is exported, consuming agent prompts/schemas are updated,
  and tests cover the end-to-end path.

See [ADDING_NEW_TOOL.md](guides/ADDING_NEW_TOOL.md) and
[backend/tools/README.md](../../backend/tools/README.md) for details.

### Add or Change an Operational Limit

Every operational limit MUST be env-configurable (with its current value as the
default) and documented in `.env.example`. A hardcoded **operational** limit is
a review-blocking defect.

"Operational limit" covers agent/validator `max_turns`, tool-call budgets, batch
sizes, parallelism and database pool caps, list/page/section caps, bulk/result
caps, retry counts, timeouts, and feature kill switches. Character or byte
limits that bound model context or cost, payload or buffer size, or safety are
operational even when the field is called a preview.

Keep pure display formatting, UI previews, and log-snippet widths as documented
module-level code constants. Trace each consumer to distinguish display-only
truncation from an operational budget. Pure internal plumbing waits (e.g. a
50 ms queue poll) are also exempt.

- For an operational limit in `backend/src/...`, add a getter in
  `backend/src/lib/openai_agents/config.py` using the existing environment
  helpers.
- Isolated package code (`packages/alliance/python/src/...`) runs in the
  `package_runner` subprocess (which inherits the parent env) and cannot import
  backend `config.py` — read `os.getenv("SAME_VAR_NAME", str(default))` directly,
  reusing the same env var name as any backend twin so one setting tunes both.
- Keep the current value as the default (surfacing a limit is not a behavior
  change), and add an entry under the `# Operational limits` section of
  `.env.example` describing what it controls, the consequence of changing it, and
  the default.

Canonical rule: [AGENTS.md](../../AGENTS.md) section 7. Reference implementation:
the 0.7.4 limits pass (`config.py` getters + the `.env.example` `# Operational
limits` section).

### Keep Project-Agnostic Tests Neutral

This repository ships both a project-agnostic runtime core and bundled Alliance
defaults. Generic runtime tests should prove that loaders, registries, tool
binding discovery, and runtime validation work for packages that are not
`agr.alliance`. Use neutral package and fixture values such as `org.custom`,
`demo_agent`, `demo_search_tool`, `DEMO`, and `curator@example.test`.

Generic tests should not rely on Alliance-only values such as `agr.alliance`,
`agr_curation_query`, `alliance_api_call`, Alliance hostnames,
Alliance-specific curator email domains, or MOD group codes like `FB`, `WB`,
`MGI`, `RGD`, `SGD`, `ZFIN`, or `HGNC`.

Alliance defaults are still first-class shipped package coverage because this
repository includes `packages/alliance`. Tests may assert Alliance specialist
agents, AGR curation database tools, MOD prefixes, real biological fixture IDs,
and Alliance API hosts when they explicitly cover shipped Alliance package
contracts, prompt/tool policy, biological curation fixtures, frontend rendering
of bundled defaults, or current auth/deployment fixtures.

The synthetic non-Alliance package fixture lives at
`backend/tests/unit/lib/packages/fixtures/org_custom_runtime/`. It includes a
neutral agent, prompt, schema, group rule, tool binding, and curation adapter
export. `backend/tests/unit/lib/packages/test_project_agnostic_runtime_guardrails.py`
scans backend and frontend test files for Alliance-specific literals; new
generic/core test files should stay off that allowlist.

### Work with Domain Envelopes

For new domain-pack curation runs, `DomainEnvelope` is the semantic source of
truth. Workspace candidates, draft fields, frontend review rows, export payloads,
and submission payloads are projections over persisted envelope objects at an
expected revision. Do not add new behavior that treats prep candidates,
normalized payloads, or materialized review rows as a parallel semantic store.

Use domain-pack metadata for curatable object definitions, field paths, schema
refs, validator bindings, field/export readiness policy, validator flow
replacement/skip policy, workspace display, and export/submission behavior.
Shared runtime code must stay provider-agnostic; Alliance LinkML, curation DB
projections, and package-specific adapters belong in `packages/alliance/`.

For Agent Studio validation questions, AI Chat should inspect the domain-envelope
state, domain-pack validation plan, validator-agent prompt via `get_prompt` when
the plan supplies an agent ID, review rows, and export/submission readiness
instead of inferring behavior from static docs or legacy projection payloads.

Agent Studio AI Chat resolves the default OpenAI model and reasoning policy from
the canonical model catalog. The shipped catalog selects `gpt-6.1-sol` with
`medium` reasoning; do not add a second Agent Studio model override.

See [DOMAIN_ENVELOPES.md](guides/DOMAIN_ENVELOPES.md) for the full contract.

### Configure Groups

```bash
# Copy template
cp config/groups.yaml.example config/groups.yaml

# Edit to map your identity provider groups
# to internal group IDs
```

### Configure External Connections

```bash
# Copy template
cp config/connections.yaml.example config/connections.yaml

# Edit to configure databases, APIs, caches
```

## Architecture Overview

The system uses a **config-driven, database-backed architecture** where:

1. **Package-backed YAML defines initial state** -- Agent metadata, prompts, and group rules come from bundles under `~/.agr_ai_curation/runtime/packages/*/agents/`. The source checkout uses the same package-owned trees; `config/agents/` is loaded only because source Compose explicitly mounts it as `/runtime/config/agents`.
2. **Database is runtime authority** -- The unified `agents` table stores all agent records (system + custom)
3. **Dynamic discovery** -- The supervisor queries the database for enabled agents and builds streaming tools at runtime
4. **Declarative tool bindings** -- Package `tools/bindings.yaml` exports are normalized into `TOOL_BINDINGS` with explicit context requirements
5. **Domain packs define curation semantics** -- Extraction agents produce persisted domain envelopes; validation, review rows, export, and submission are driven by package metadata and envelope revisions
6. **No hardcoded agent files** -- All 16 original Python agent files have been replaced by generic construction from database rows

```text
~/.agr_ai_curation/runtime/packages/org-custom/
  package.yaml
  agents/
    my_agent/
      agent.yaml        # Agent definition
      prompt.yaml       # Instructions
      schema.py         # Output schema
      group_rules/      # Org-specific behavior
  tools/
    bindings.yaml       # Tool exports for the merged runtime registry

          |
          | Runtime loaders + seed/update flow populate:
          v

agents table            # Unified database (runtime authority)
  (system agents from package-backed YAML + custom agents from UI)

          |
          | get_agent_by_id() reads from DB
          v

Runtime Agent           # OpenAI Agents SDK Agent instance
  (tools resolved via TOOL_BINDINGS)
  (group rules injected from prompt cache)
  (output schema resolved from schema discovery)
```

For shipped-package maintenance in this repository, edit canonical bundles
directly under `packages/core/agents/` or `packages/alliance/agents/` and update
the owning manifest. `config/agents/supervisor/` is an intentional
source-development override, not a shipped mirror. When the specialist catalog
changes in a way that affects routing or handoff style, review that override too.

See [CONFIG_DRIVEN_ARCHITECTURE.md](guides/CONFIG_DRIVEN_ARCHITECTURE.md) and [AGENTS_DEVELOPMENT_GUIDE.md](guides/AGENTS_DEVELOPMENT_GUIDE.md) for the complete reference.

### Workshop shared discovery API

`GET /api/agent-studio/custom-agents` defaults to `scope=owned` for owner
management. Discovery clients use `scope=visible` to include project-shared
custom agents, optionally filtering by `template_source`. Both lists apply
current authenticated group restrictions. `GET /api/agent-studio/custom-agents/{id}`
uses the same visibility boundary for detail reads. Responses include `user_id`,
`visibility`, and `project_id`; clients must compare `user_id` with the authenticated
user before offering editing. Update, delete, revert, version history, and Workshop
test-session routes remain owner-only. Existing catalog run, clone, and share
routes retain their authorization policies.

`GET /api/agent-studio/tool-ideas` returns owned requests plus requests assigned
to any project the viewer currently belongs to. Unassigned requests are visible
only to their requester. Owned responses retain their full fields; teammate
summaries contain `id`, `user_id`, `project_id`, `title`, `description`, `status`,
`created_at`, and `updated_at`. They omit `opus_conversation`, `developer_notes`,
and `resulting_tool_key`. Consumers must treat these as summaries, without opening
another curator's conversation. Runtime package tools and document access are
unchanged.
